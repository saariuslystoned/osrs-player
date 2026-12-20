"""Offline regressions for state-machine, ledger, combat, GE, and subprocess guards.

These tests are deterministic and never open a game client, socket, or GUI.
"""
from __future__ import annotations

import json
import math
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

TOOLS_DIR = Path(__file__).resolve().parent.parent
ROOT = TOOLS_DIR.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import combat_guard  # noqa: E402
import contingency  # noqa: E402
import decision_judge  # noqa: E402
import ge_batch_buy  # noqa: E402
import ge_live  # noqa: E402
import run_ledger  # noqa: E402
import session_supervisor as ss  # noqa: E402


def _session_row(**overrides):
    row = {
        "run_id": "run1",
        "session_id": "sess_b",
        "finalized": False,
        "source_bytes": 100,
        "start_ts": "2026-11-27T22:00:00Z",
        "end_ts": "2026-11-27T22:01:00Z",
        "harness_sha": "abcdef1",
        "model": "gpt-6.1-sol",
        "turns": 5,
        "game_ticks": 20,
        "cost_usd": 0.1,
        "deaths": 0,
        "guard_interventions": None,
        "vision_calls": 0,
        "verified_clicks": 0,
        "click_attempts": 0,
        "tool_errors": 0,
        "tool_calls": 5,
        "end_qp": None,
        "end_total_level": None,
        "end_total_xp": None,
        "human_assisted": False,
    }
    row.update(overrides)
    return row


def _guard_snap(**overrides):
    snap = {
        "logged_in": True,
        "stale_ms": 12,
        "tick": 3300,
        "ts_ms": time.time_ns() // 1_000_000,
        "window": {"stretched": False, "canvas_size": [765, 503]},
        "player": {
            "tile": [3200, 3200, 0],
            "hp": 40,
            "max_hp": 99,
            "prayer": 40,
            "max_prayer": 43,
        },
        "combat": {"in_combat": False, "attackers": []},
        "active_tab": 3,
        "inventory": [
            {
                "slot": 1,
                "id": 7946,
                "name": "Monkfish",
                "qty": 1,
                "noted": False,
                "actions": ["Eat"],
                "slot_box": [605, 213, 36, 32],
            }
        ],
        "bank": {"open": False},
        "ge": {"open": False},
        "dialogue": {"open": False},
    }
    snap.update(overrides)
    return snap


class DecisionAndLedgerGuards(unittest.TestCase):
    def test_nonfinite_ge_and_prayer_values_are_not_legal(self) -> None:
        legal, stripped = decision_judge.filter_legal_candidates(
            {
                "player": {"prayer_level": float("nan"), "prayer": float("inf"), "food_qty": 0.0},
                "rpc_stale_ms": float("nan"),
                "budget_cap": 100,
                "ge": {"setup": {"selected_item_id": 1, "offer_qty": float("nan"), "offer_price": 10}},
            },
            {
                "toggle_protect_melee": "Turn on Protect from Melee",
                "confirm_offer": "Confirm",
                "eat_food": "Eat",
            },
        )
        self.assertNotIn("toggle_protect_melee", legal)
        self.assertNotIn("confirm_offer", legal)
        self.assertNotIn("eat_food", legal)
        self.assertTrue(stripped["toggle_protect_melee"])
        self.assertIn("stale_rpc", stripped["confirm_offer"])

    def test_infinite_stale_ms_strips_confirm_without_raising(self) -> None:
        legal, stripped = decision_judge.filter_legal_candidates(
            {"rpc_stale_ms": float("inf"), "ge": {"setup": {"offer_qty": 1, "offer_price": 1}}, "budget_cap": 10},
            {"confirm_offer": "Confirm"},
        )
        self.assertNotIn("confirm_offer", legal)
        self.assertIn("stale_rpc", stripped["confirm_offer"])

    def test_nan_budget_and_nan_food_qty_fail_closed(self) -> None:
        legal, stripped = decision_judge.filter_legal_candidates(
            {
                "budget_cap": float("nan"),
                "ge": {"setup": {"offer_qty": 1, "offer_price": 1, "total_cost": float("nan")}},
                "inventory_food": [{"name": "Trout", "qty": float("nan")}],
            },
            {"confirm_offer": "Confirm", "eat_trout": "Eat trout"},
        )
        self.assertNotIn("confirm_offer", legal)
        self.assertNotIn("eat_trout", legal)
        self.assertIn("confirm_offer", stripped)
        self.assertEqual(stripped["eat_trout"], "no_food_in_inventory")

    def test_ledger_rejects_nonfinite_cost_and_non_object_runs(self) -> None:
        with self.assertRaises(ValueError):
            run_ledger.validate_row(_session_row(cost_usd=float("nan")), "session")
        with self.assertRaises(ValueError):
            run_ledger.validate_row(_session_row(cost_usd=float("inf")), "session")
        with tempfile.TemporaryDirectory() as td:
            ledger = Path(td)
            (ledger / "runs.json").write_text("[]\n", encoding="utf-8")
            with self.assertRaises(ValueError):
                run_ledger.upsert_ledger(ledger, [_session_row()])
            self.assertEqual((ledger / "runs.json").read_text(encoding="utf-8"), "[]\n")


class SupervisorAndProcessGuards(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.state_path = self.root / "schedule_state.json"
        self.lock_path = self.root / "supervisor.lock"
        self.checkpoint = self.root / "CHECKPOINT.md"
        self.checkpoint.write_text("# checkpoint\n", encoding="utf-8")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _cfg(self) -> ss.SupervisorConfig:
        return ss.SupervisorConfig(
            state_path=self.state_path,
            lock_path=self.lock_path,
            checkpoint_path=self.checkpoint,
            omp_sessions_dir=self.root / "omp-sessions",
            dry_run=False,
            player_cmd=["/bin/echo", "chunk"],
        )

    def test_probe_failure_does_not_look_idle_or_spawn_a_second_player(self) -> None:
        with mock.patch("session_supervisor.subprocess.run", side_effect=OSError("pgrep missing")):
            self.assertIsNone(ss.detect_external_omp_running())
        failed = subprocess.CompletedProcess(args=["pgrep"], returncode=2)
        with mock.patch("session_supervisor.subprocess.run", return_value=failed):
            self.assertIsNone(ss.detect_external_omp_running())

        clock = type("C", (), {"t": 1_800_000_000.0, "__call__": lambda self: self.t})()
        ss.write_schedule_state_atomic(
            self.state_path,
            {
                "version": 1,
                "state": ss.STATE_ACTIVE,
                "heartbeat_ts": clock.t,
                "login_ts": clock.t - 600.0,
                "drain_at_ts": clock.t + 10_000.0,
                "drain_by_ts": None,
                "logout_by_ts": None,
                "wake_ts": None,
                "resume_by_ts": None,
                "block_index": 0,
                "block_idx": 0,
                "session_id": "sess-probe",
                "reason": "ok",
            },
        )
        spawned: list[list[str]] = []
        rpc = mock.Mock()
        rpc.get.return_value = {"logged_in": True, "tick": 10, "player": {"tile": [3200, 3200, 0]}}
        sup = ss.SessionSupervisor(
            self._cfg(),
            rpc=rpc,
            clock=clock,
            spawn_player_fn=spawned.append,
        )
        with mock.patch.object(ss, "detect_external_omp_running", return_value=None):
            sup.step()
        self.assertEqual(spawned, [])

    def test_corrupt_logged_out_schedule_stays_at_human_gate(self) -> None:
        self.state_path.write_text("{not json", encoding="utf-8")
        clock = lambda: 1_800_000_000.0  # noqa: E731
        rpc = mock.Mock()
        rpc.get.return_value = {"logged_in": False, "tick": 1, "player": {"tile": None}}
        sup = ss.SessionSupervisor(self._cfg(), rpc=rpc, clock=clock)
        out = sup.step()
        self.assertEqual(out["state"], ss.STATE_WAITING_FOR_HUMAN)
        self.assertEqual(out["reason"], "corrupt_schedule_state")

    def test_nonfinite_login_ts_cannot_remain_active(self) -> None:
        payload = {
            "version": 1,
            "state": ss.STATE_ACTIVE,
            "heartbeat_ts": 1_800_000_000.0,
            "login_ts": float("nan"),
            "drain_at_ts": 1_800_010_000.0,
            "drain_by_ts": None,
            "logout_by_ts": None,
            "wake_ts": None,
            "resume_by_ts": None,
            "block_index": 1,
            "block_idx": 1,
            "session_id": "sess-nan",
            "reason": "ok",
        }
        self.state_path.write_text(json.dumps(payload), encoding="utf-8")
        rpc = mock.Mock()
        rpc.get.return_value = {"logged_in": True, "tick": 4, "player": {"tile": [3200, 3200, 0]}}
        sup = ss.SessionSupervisor(self._cfg(), rpc=rpc, clock=lambda: 1_800_000_100.0)
        out = sup.step()
        self.assertEqual(out["state"], ss.STATE_DRAINING)
        self.assertNotEqual(out["state"], ss.STATE_ACTIVE)

    def test_persistent_oracle_times_out_and_close_reaps(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            script = Path(td) / "hang-oracle"
            script.write_text("#!/bin/sh\ntrap '' TERM\nexec sleep 30\n", encoding="utf-8")
            script.chmod(script.stat().st_mode | stat.S_IEXEC)
            client = decision_judge.OracleDecideClient(script, persistent=True)
            holder: dict[str, BaseException] = {}

            def _call() -> None:
                try:
                    client.decide({"questions": {}}, timeout_s=0.2)
                except BaseException as exc:  # noqa: BLE001 - the assertion is the exception type
                    holder["error"] = exc

            worker = threading.Thread(target=_call)
            worker.start()
            worker.join(3.0)
            try:
                self.assertFalse(worker.is_alive(), "persistent oracle serve ignored its timeout")
                self.assertIsInstance(holder.get("error"), TimeoutError)
                self.assertIsNone(client._proc)
            finally:
                worker.join(2.0)
                proc = client._proc
                if proc is not None:
                    proc.kill()
                    proc.wait(timeout=2)

            sleeper = subprocess.Popen(
                ["/bin/sleep", "30"],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
            )
            client._proc = sleeper
            pid = sleeper.pid
            try:
                client.close()
                probed = subprocess.run(
                    ["ps", "-o", "stat=", "-p", str(pid)],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertNotIn("Z", probed.stdout)
                self.assertNotEqual(probed.returncode, 0)
            finally:
                if sleeper.poll() is None:
                    sleeper.kill()
                sleeper.wait(timeout=2)


class CombatContingencyAndExchangeGuards(unittest.TestCase):
    def test_nonfinite_snapshot_age_skips_and_float_hp_still_eats(self) -> None:
        stale = _guard_snap()
        stale["stale_ms"] = float("inf")
        decision = combat_guard.evaluate_guard_action(stale)
        self.assertEqual(decision["action"], "skip")
        self.assertIn("stale", decision["reason"])

        wounded = _guard_snap()
        wounded["player"] = dict(wounded["player"], hp=4.0, max_hp=99)
        eaten = combat_guard.evaluate_guard_action(wounded)
        self.assertEqual(eaten["action"], "eat_food")

        poisoned = _guard_snap()
        poisoned["player"] = dict(poisoned["player"], hp=float("nan"), max_hp=99)
        held = combat_guard.evaluate_guard_action(poisoned)
        self.assertEqual(held["action"], "skip")
        self.assertNotEqual(held["reason"], "vitals_ok")
        self.assertIn("invalid_hp", held["reason"])

    def test_nonfinite_hitpoints_and_max_hit_do_not_continue_as_safe(self) -> None:
        wounded = contingency.evaluate_hp_food(
            {"hp": 10, "max_hp": 99, "in_combat": True, "food_count": 0},
            nearby_npcs=[{"name": "Boss", "aggressive": True, "max_hit": float("nan"), "dist": 1}],
        )
        self.assertNotEqual(wounded["verdict"], contingency.CONTINUE_SAFE)
        self.assertNotEqual(wounded["reason"], "not_logged_in")

        nan_hp = contingency.evaluate_contingencies({"hp": float("nan"), "max_hp": 99, "prayer": 90, "prayer_doses": 4})
        self.assertNotEqual(nan_hp["primary"]["verdict"], contingency.CONTINUE_SAFE)
        self.assertTrue(math.isfinite(contingency.drain_per_tick(float("nan"))))
        self.assertEqual(contingency.drain_per_tick(float("nan")), contingency.drain_per_tick(64))

    def test_exchange_amounts_reject_nonfinite_and_overfill(self) -> None:
        now_ms = time.time_ns() // 1_000_000
        with self.assertRaises(ValueError):
            ge_live.status(
                {
                    "logged_in": True,
                    "ts_ms": now_ms,
                    "tick": 3,
                    "world": 330,
                    "inventory": [{"id": 995, "qty": float("inf")}],
                    "ge_offers": [],
                },
                None,
            )
        with self.assertRaises(ValueError):
            ge_live.offer(0, "BUYING", 4151, 1, 5, 100, 0)
        with self.assertRaises(ValueError):
            ge_batch_buy.check_funds(
                {"bank_gp": 1_000, "reserve_gp": 0},
                {"carried_gp": float("inf")},
                100,
                {"bank": {}},
            )
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "shopping.json"
            with self.assertRaises(ValueError):
                ge_batch_buy.save(path, {"tickets": {"1": float("nan")}})
            self.assertFalse(path.exists())
            leftovers = [p for p in Path(td).iterdir() if p.name != path.name]
            self.assertEqual(leftovers, [])


if __name__ == "__main__":
    unittest.main()
