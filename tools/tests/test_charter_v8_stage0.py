#!/usr/bin/env python3
"""Charter v8.10 Stage 0 (`A -> B` Deterministic Baseline) unit & fault-injection tests.

Covers:
  1. Persisted cursor-based terminal receipts (`job_receipts`, zero lost wakeups,
     non-cancelling timeout on `await_job`, `list_receipts_since`).
  2. Tier A survival suspend/re-bind (`SUSPENDED_TIER_A -> RUNNING -> COMPLETED`)
     vs Tier B epoch-jump abort during suspension (`ABORTED_EPOCH_JUMP`).
  3. Compiled `ui_generation`-fenced `interact` runner & option-text-hash `dialogue_modal`.
  4. Atomic versioned `ledger_bundle` observation + inventory/vitals delta.
  5. Stage-0 per-turn telemetry classification & >=95% tagging summary.
"""
from __future__ import annotations

import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Any, Dict, List

_TOOLS_DIR = Path(__file__).resolve().parents[1]
if str(_TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(_TOOLS_DIR))

import ledger_bundle  # noqa: E402
import live_runners  # noqa: E402
import tactical_runners  # noqa: E402
import turn_telemetry  # noqa: E402


class _MockRpc:
    def __init__(self, *, tick: int = 100, hp: int = 37, tile: List[int] | None = None) -> None:
        self._tick = tick
        self._hp = hp
        self._tile = tile or [3200, 3200, 0]

    def snapshot(self) -> Dict[str, Any]:
        return {
            "logged_in": True,
            "tick": self._tick,
            "player": {"hp": self._hp, "max_hp": 37, "prayer": 43, "max_prayer": 43, "tile": list(self._tile)},
            "combat": {"in_combat": False, "attackers": []},
            "inventory": [
                {"name": "Monkfish", "quantity": 5, "actions": ["Eat", "Drop"]},
                {"name": "Prayer potion(4)", "quantity": 2, "actions": ["Drink", "Drop"]},
            ],
            "dialogue": {"open": False},
            "bank": {"open": False},
        }


class TestStage0CursorReceiptsAndAwait(unittest.TestCase):
    def test_await_replays_persisted_receipt_if_job_finished_before_subscribe(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            mgr = tactical_runners.TacticalJobManager(Path(tmp) / "jobs.sqlite3", async_execution=False)
            job = mgr.start_job(
                "interact",
                {"steps": [{"op": "use_object", "target": "Door"}]},
                idempotency_key="stage0-replay-1",
                fencing_epoch=1,
            )
            self.assertEqual(job.status, tactical_runners.STATUS_COMPLETED)

            # Await AFTER job already terminated -> zero lost wakeup, returns persisted receipt!
            awaited = mgr.await_job(job.job_id, since_cursor=0, timeout_s=2.0)
            self.assertTrue(awaited["ok"])
            self.assertTrue(awaited["terminal"])
            self.assertFalse(awaited["timed_out"])
            self.assertTrue(awaited["replayed_from_receipt"])
            self.assertGreaterEqual(awaited["cursor_id"], 1)

            receipts = mgr.list_receipts_since(0)
            self.assertEqual(len(receipts), 1)
            self.assertEqual(receipts[0]["job_id"], job.job_id)
            self.assertEqual(mgr.list_receipts_since(awaited["cursor_id"]), [])

    def test_await_timeout_returns_non_terminal_without_cancelling_job(self) -> None:
        gate = threading.Event()

        def _slow_exec(ctx: tactical_runners.RunnerContext) -> Dict[str, Any]:
            gate.wait(2.0)
            ctx.dispatch_step("finish", lambda: {"done": True})
            return {"kind": "walk", "status": "completed"}

        with tempfile.TemporaryDirectory() as tmp:
            mgr = tactical_runners.TacticalJobManager(
                Path(tmp) / "jobs.sqlite3",
                executors={"walk": _slow_exec},
                async_execution=True,
            )
            job = mgr.start_job("walk", {"goal_tile": [3200, 3200, 0]}, idempotency_key="stage0-timeout-1", fencing_epoch=1)
            res_to = mgr.await_job(job.job_id, timeout_s=0.12)
            self.assertFalse(res_to["terminal"])
            self.assertTrue(res_to["timed_out"])
            self.assertFalse(res_to["cancelled"])
            # Job must STILL be active (never cancelled on timeout!)
            self.assertIn(res_to["job"]["status"], tactical_runners.ACTIVE_STATES)

            gate.set()
            res_done = mgr.await_job(job.job_id, timeout_s=3.0)
            self.assertTrue(res_done["terminal"])
            self.assertEqual(res_done["job"]["status"], tactical_runners.STATUS_COMPLETED)


class TestStage0TierASuspendRebind(unittest.TestCase):
    def test_tier_a_survival_suspends_and_rebinds_combat_runner_without_cancelling(self) -> None:
        survival_state: Dict[str, Any] = {"active": False, "tier": None}
        steps_ran: List[int] = []

        def _combat_exec(ctx: tactical_runners.RunnerContext) -> Dict[str, Any]:
            for i in range(1, 4):
                if i == 2:
                    survival_state["active"] = True
                    survival_state["tier"] = "A"
                    # Release Tier A after 120ms (simulated eat/pray tick)
                    threading.Timer(0.12, lambda: survival_state.update({"active": False, "tier": None})).start()
                ctx.dispatch_step(f"slice_{i}", lambda idx=i: {"slice": idx})
                steps_ran.append(i)
            return {"kind": "combat", "status": "completed", "slices": len(steps_ran)}

        with tempfile.TemporaryDirectory() as tmp:
            mgr = tactical_runners.TacticalJobManager(
                Path(tmp) / "jobs.sqlite3",
                survival_state_provider=lambda: survival_state,
                executors={"combat": _combat_exec},
                async_execution=True,
            )
            job = mgr.start_job("combat", {"target_name": "Dagannoth mother"}, idempotency_key="stage0-tiera-1", fencing_epoch=1)
            res = mgr.await_job(job.job_id, timeout_s=5.0)
            self.assertTrue(res["terminal"])
            self.assertEqual(res["job"]["status"], tactical_runners.STATUS_COMPLETED)
            self.assertGreaterEqual(res["job"]["tier_a_suspensions"], 1)
            self.assertEqual(steps_ran, [1, 2, 3])

    def test_tier_b_epoch_jump_during_tier_a_suspension_aborts_cleanly(self) -> None:
        survival_state: Dict[str, Any] = {"active": True, "tier": "A"}
        epoch_box = [1]

        def _combat_exec(ctx: tactical_runners.RunnerContext) -> Dict[str, Any]:
            ctx.dispatch_step("slice_1", lambda: {"slice": 1})
            return {"kind": "combat", "status": "completed"}

        with tempfile.TemporaryDirectory() as tmp:
            mgr = tactical_runners.TacticalJobManager(
                Path(tmp) / "jobs.sqlite3",
                initial_epoch=1,
                epoch_provider=lambda: epoch_box[0],
                survival_state_provider=lambda: survival_state,
                executors={"combat": _combat_exec},
                async_execution=True,
            )

            def _escalate_tier_b() -> None:
                epoch_box[0] = 2
                survival_state.update({"active": False, "tier": "B"})

            threading.Timer(0.12, _escalate_tier_b).start()
            job = mgr.start_job("combat", {"target_name": "Dagannoth mother"}, idempotency_key="stage0-tierb-1", fencing_epoch=1)
            res = mgr.await_job(job.job_id, timeout_s=5.0)
            self.assertTrue(res["terminal"])
            self.assertEqual(res["job"]["status"], tactical_runners.STATUS_ABORTED_EPOCH_JUMP)


class TestStage0CompiledRunnersBundleAndTelemetry(unittest.TestCase):
    def test_compiled_interact_and_option_hash_dialogue_runners_attach_ledger_bundle(self) -> None:
        rpc = _MockRpc(tick=410, hp=35, tile=[2515, 4645, 0])
        calls: List[Dict[str, Any]] = []

        def _fake_fast(mode: str, **kwargs: Any) -> Dict[str, Any]:
            calls.append({"fn": "fast_step", "mode": mode, **kwargs})
            return {"status": "completed", "mode": mode}

        def _fake_use_obj(**kwargs: Any) -> Dict[str, Any]:
            calls.append({"fn": "use_object", "object_name": kwargs.get("object_name"), "verb": kwargs.get("verb")})
            return {"ok": True, "status": "completed"}

        def _fake_click_npc(**kwargs: Any) -> Dict[str, Any]:
            calls.append({"fn": "click_npc", "name": kwargs.get("name"), "verb": kwargs.get("verb")})
            return {"ok": True, "status": "completed"}

        def _fake_use_item(item: str, obj: str, **kwargs: Any) -> Dict[str, Any]:
            calls.append({"fn": "use_item_on_object", "item": item, "obj": obj})
            return {"ok": True, "status": "completed"}

        def _fake_key(key_name: str) -> Dict[str, Any]:
            calls.append({"fn": "key", "key": key_name})
            return {"ok": True, "status": "completed"}

        executors = live_runners.build_live_executors(
            rpc=rpc,
            fast_step_fn=_fake_fast,
            use_object_fn=_fake_use_obj,
            click_npc_fn=_fake_click_npc,
            use_item_fn=_fake_use_item,
            key_fn=_fake_key,
        )
        with tempfile.TemporaryDirectory() as tmp:
            mgr = tactical_runners.TacticalJobManager(Path(tmp) / "jobs.sqlite3", executors=executors, async_execution=False)
            j_int = mgr.start_job(
                "interact",
                {
                    "steps": [
                        {"op": "use_object", "object_name": "Strange door", "action": "Open"},
                        {"op": "use_item_on_object", "item": "Knife", "object_name": "Fireplace"},
                        {"op": "click_npc", "npc_name": "Jossik", "action": "Talk-to"},
                        {"op": "key", "key": "space"},
                        {"op": "dialogue", "choices": ["Yes"]},
                    ]
                },
                idempotency_key="stage0-interact-1",
                fencing_epoch=1,
            )
            self.assertEqual(j_int.status, tactical_runners.STATUS_COMPLETED)
            self.assertEqual(j_int.result["steps_executed"], 5)
            self.assertEqual(
                [c["fn"] for c in calls],
                ["use_object", "use_item_on_object", "click_npc", "key", "fast_step"],
            )
            # Fixed delta: unchanged inventory must produce empty inv_added & inv_removed!
            self.assertEqual(j_int.result["ledger_bundle"]["delta"]["inv_added"], {})
            self.assertEqual(j_int.result["ledger_bundle"]["delta"]["inv_removed"], {})

            # Test group-229 Space-key fallback when dialogue escalates with dialogue.open=True & 0 options
            dlg_open_box = [True]

            class _Group229Rpc(_MockRpc):
                def snapshot(self) -> Dict[str, Any]:
                    s = super().snapshot()
                    s["dialogue"] = {"open": dlg_open_box[0], "options": []}
                    return s

            def _escalating_fast(mode: str, **kwargs: Any) -> Dict[str, Any]:
                return {"status": "escalated", "mode": mode}

            def _close_on_space(key_name: str) -> Dict[str, Any]:
                dlg_open_box[0] = False
                return {"ok": True, "status": "completed", "key": key_name}

            execs_229 = live_runners.build_live_executors(
                rpc=_Group229Rpc(tick=415, hp=35),
                fast_step_fn=_escalating_fast,
                key_fn=_close_on_space,
            )
            mgr2 = tactical_runners.TacticalJobManager(Path(tmp) / "jobs2.sqlite3", executors=execs_229, async_execution=False)
            j_dlg = mgr2.start_job(
                "dialogue_modal",
                {"mode": "dialogue", "choices": ["Yes, take me there", "Continue"]},
                idempotency_key="stage0-dlg-1",
                fencing_epoch=1,
            )
            self.assertEqual(j_dlg.status, tactical_runners.STATUS_COMPLETED)
            self.assertEqual(j_dlg.result["space_fallbacks"], 1)
            self.assertEqual(
                j_dlg.result["option_text_hashes"],
                [ledger_bundle.option_text_hash("Yes, take me there"), ledger_bundle.option_text_hash("Continue")],
            )
            self.assertEqual(j_dlg.result["ledger_bundle"]["hp"], 35)

    def test_ledger_bundle_delta_and_stage0_telemetry_summary(self) -> None:
        b1 = ledger_bundle.build_ledger_bundle(
            _MockRpc(tick=100, hp=37, tile=[3200, 3200, 0]).snapshot(),
            fencing_epoch=3,
            ui_generation=7,
            ledger_version=42,
        )
        snap2 = _MockRpc(tick=104, hp=29, tile=[3205, 3200, 0]).snapshot()
        snap2["inventory"] = [
            {"name": "Monkfish", "quantity": 4, "actions": ["Eat", "Drop"]},
            {"name": "Prayer potion(4)", "quantity": 2, "actions": ["Drink", "Drop"]},
            {"name": "Coins", "quantity": 500, "actions": ["Drop"]},
        ]
        b2 = ledger_bundle.build_ledger_bundle(
            snap2,
            prev_bundle=b1,
            entities={
                "npcs": [{"name": "Banker", "distance": 1}],
                "objects": [{"name": "Grand Exchange booth", "actions": ["Bank", "Examine"], "distance": 1}],
            },
            fencing_epoch=3,
            ui_generation=8,
            ledger_version=43,
        )
        self.assertEqual(b2["delta"]["tick_delta"], 4)
        self.assertTrue(b2["delta"]["tile_changed"])
        self.assertEqual(b2["delta"]["hp_delta"], -8)
        self.assertEqual(b2["delta"]["inv_removed"], {"Monkfish": 1})
        self.assertEqual(b2["delta"]["inv_added"], {"Coins": 500})
        line = ledger_bundle.format_bundle_line(b2)
        self.assertIn("[LEDGER_BUNDLE v=43 t=104 ep=3 ui=8", line)
        self.assertIn("npcs=Banker@1", line)
        self.assertIn("objs=Grand Exchange booth(Bank)@1", line)

        with tempfile.TemporaryDirectory() as tmp:
            logp = Path(tmp) / "stage0.jsonl"
            turn_telemetry.record_turn_telemetry(source="rs", args=["runner", "start", "--live"], elapsed_ms=120.0, verified_progress=True, log_path=logp)
            turn_telemetry.record_turn_telemetry(source="rs", args=["runner", "await", "--live", "job_1"], elapsed_ms=4200.0, verified_progress=True, log_path=logp)
            turn_telemetry.record_turn_telemetry(source="terminal", args=["entities"], elapsed_ms=45.0, log_path=logp)
            turn_telemetry.record_turn_telemetry(source="game_image", args=[], elapsed_ms=300.0, log_path=logp)
            summary = turn_telemetry.summarize_stage0_telemetry(logp, arm="B")
            self.assertEqual(summary["total_turns"], 4)
            self.assertEqual(summary["tagged_pct"], 100.0)
            self.assertEqual(summary["verified_progress_turns"], 2)


if __name__ == "__main__":
    unittest.main()
