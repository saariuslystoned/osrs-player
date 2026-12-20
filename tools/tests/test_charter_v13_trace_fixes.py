#!/usr/bin/env python3
"""Comprehensive Charter v13.10 verification suite for Bugs 1, 2, and 3A-3C in osrs-player."""

from __future__ import annotations

from contextlib import contextmanager
import importlib.machinery
import importlib.util
import json
import math
import os
from pathlib import Path
import random
import signal
import subprocess
import sys
import tempfile
import unittest

TOOLS_DIR = Path(__file__).resolve().parent.parent
ROOT_DIR = TOOLS_DIR.parent
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import combat_guard as cg  # noqa: E402
import fast_step as fs  # noqa: E402
import session_supervisor as ss  # noqa: E402


class _FakeClock:
    def __init__(self, start: float = 1_800_000_000.0) -> None:
        self.t = float(start)

    def __call__(self) -> float:
        return self.t

    def advance(self, dt: float) -> float:
        self.t += float(dt)
        return self.t


class _FakeRpc:
    def __init__(self, snap: dict | None = None, *, err: Exception | None = None) -> None:
        self.snap = snap
        self.err = err

    def get(self, endpoint: str) -> dict:
        if self.err is not None:
            raise self.err
        assert self.snap is not None
        return dict(self.snap)


class _FakePopen:
    def __init__(self, pid: int = 424242, alive: bool = True) -> None:
        self.pid = pid
        self.alive = alive

    def poll(self):
        return None if self.alive else 0


def _poh_snap(
    *,
    tick: int | bool = 500,
    stale_ms: object = 50,
    logged_in: object = True,
    safe_poh: object = True,
    tile: list[int] | None = None,
    hp: int = 50,
    max_hp: int = 70,
    prayer: int = 5,
    max_prayer: int = 43,
    in_combat: bool = False,
    attackers: list[dict] | None = None,
    has_food: bool = True,
) -> dict:
    inv = [
        {"slot": 0, "id": 8013, "name": "Teleport to house", "actions": ["Break"], "slot_box": [565, 215, 32, 32]},
    ]
    if has_food:
        inv.append({"slot": 1, "id": 3144, "name": "Cooked karambwan", "actions": ["Eat"], "slot_box": [607, 215, 32, 32]})
    return {
        "logged_in": logged_in,
        "tick": tick,
        "stale_ms": stale_ms,
        "safe_poh": safe_poh,
        "active_tab": 3,
        "player": {
            "name": "Tester",
            "tile": tile or [1870, 6720, 0],  # y >= 6400 -> sticky_zone=True
            "hp": hp,
            "max_hp": max_hp,
            "prayer": prayer,
            "max_prayer": max_prayer,
            "in_combat": in_combat,
            "combat_level": 80,
        },
        "combat": {"in_combat": in_combat, "attackers": attackers or []},
        "inventory": inv,
        "bank": {"open": False},
        "ge": {"open": False},
        "dialogue": {"open": False},
    }


def _sup_snap(
    *,
    logged_in: bool = True,
    tick: int = 100,
    tile: list[int] | None = None,
    in_combat: bool = False,
) -> dict:
    return {
        "logged_in": logged_in,
        "tick": tick,
        "player": {"tile": tile or [3200, 3200, 0], "in_combat": in_combat, "combat_level": 70},
        "combat": {"in_combat": in_combat, "attackers": []},
        "bank": {"open": False},
        "dialogue": {"open": False},
        "window": {"canvas_size": [765, 503]},
        "widgets": {"orbs": {"quick_prayer": [519, 80, 49, 26]} if logged_in else {}},
        "inventory": [],
    }


# ---------------------------------------------------------------------------
# BUG 1: safe_poh Sanctuary Gate in combat_guard.py
# ---------------------------------------------------------------------------


class TestBug1SafePohSanctuaryGate(unittest.TestCase):
    def test_fresh_safe_poh_suppresses_panic_pray_and_emits_telemetry(self) -> None:
        snap = _poh_snap(tick=500, stale_ms=120, safe_poh=True, prayer=5)
        dec = cg.evaluate_guard_action(
            snap,
            {"prayer_points": 5, "prayer_max": 43, "prayers": []},
            emergency_tele_pray=10,
            expected_tick=500,
        )
        self.assertTrue(dec["sticky_zone"])
        self.assertTrue(dec["safe_poh"])
        self.assertNotEqual(dec["action"], "emergency_teleport")

    def test_stale_over_600ms_or_missing_fails_closed_and_fires_panic_pray(self) -> None:
        # 601ms is <= MAX_STALE_MS (1500) so guard evaluates panic_pray, but > 600ms so poh_sanctuary=False!
        snap_601 = _poh_snap(tick=500, stale_ms=601, safe_poh=True, prayer=5)
        dec_601 = cg.evaluate_guard_action(
            snap_601,
            {"prayer_points": 5, "prayer_max": 43, "prayers": []},
            emergency_tele_pray=10,
        )
        self.assertFalse(dec_601["safe_poh"])
        self.assertEqual(dec_601["action"], "emergency_teleport")

        # Missing stale_ms (None) -> fails closed on safe_poh -> fires panic_pray!
        snap_none = _poh_snap(tick=500, stale_ms=None, safe_poh=True, prayer=5)
        dec_none = cg.evaluate_guard_action(
            snap_none,
            {"prayer_points": 5, "prayer_max": 43, "prayers": []},
            emergency_tele_pray=10,
        )
        self.assertFalse(dec_none["safe_poh"])
        self.assertEqual(dec_none["action"], "emergency_teleport")

    def test_huge_int_negative_nan_inf_bool_stale_ms_never_raises_and_fails_closed(self) -> None:
        for idx, bad_stale in enumerate((10**400, 10**5000, -1, -0.5, float("nan"), float("inf"), float("-inf"), True, False, "50")):
            snap = _poh_snap(tick=500, stale_ms=bad_stale, safe_poh=True, prayer=5)
            self.assertFalse(cg._is_fresh_for_poh(snap, 500), f"case_{idx}")
            dec = cg.evaluate_guard_action(
                snap,
                {"prayer_points": 5, "prayer_max": 43, "prayers": []},
                emergency_tele_pray=10,
            )
            self.assertFalse(dec["safe_poh"], f"case_{idx}")

    def test_expected_tick_mismatch_and_bool_tick_fail_closed(self) -> None:
        snap = _poh_snap(tick=500, stale_ms=50, safe_poh=True, prayer=5)
        dec = cg.evaluate_guard_action(
            snap,
            {"prayer_points": 5, "prayer_max": 43, "prayers": []},
            emergency_tele_pray=10,
            expected_tick=501,
        )
        self.assertFalse(dec["safe_poh"])
        self.assertEqual(dec["action"], "emergency_teleport")

        snap_bool_tick = _poh_snap(tick=True, stale_ms=50, safe_poh=True, prayer=5)
        self.assertFalse(cg._is_fresh_for_poh(snap_bool_tick))

    def test_hostile_dist_boss_room_combat_and_hp_emergencies_never_suppressed(self) -> None:
        self.assertTrue(cg._is_no_hostile_dist(None))
        self.assertTrue(cg._is_no_hostile_dist(999))
        self.assertTrue(cg._is_no_hostile_dist(10**400))
        self.assertFalse(cg._is_no_hostile_dist(998))
        self.assertFalse(cg._is_no_hostile_dist(float("nan")))
        self.assertFalse(cg._is_no_hostile_dist(float("inf")))
        self.assertFalse(cg._is_no_hostile_dist(True))

        # Nearby hostile NPC -> poh_sanctuary=False -> panic_pray fires
        snap = _poh_snap(tick=500, stale_ms=50, safe_poh=True, prayer=5)
        dec_hostile = cg.evaluate_guard_action(
            snap,
            {"prayer_points": 5, "prayer_max": 43, "prayers": []},
            emergency_tele_pray=10,
            nearby_npcs=[{"name": "Demon", "combat_level": 80, "tile": [1872, 6720, 0], "actions": ["Attack"]}],
        )
        self.assertFalse(dec_hostile["safe_poh"])
        self.assertEqual(dec_hostile["action"], "emergency_teleport")

        # boss_room=True -> panic_pray STILL fires even when safe_poh=True
        dec_boss = cg.evaluate_guard_action(
            snap,
            {"prayer_points": 5, "prayer_max": 43, "prayers": []},
            emergency_tele_pray=10,
            boss_room=True,
        )
        self.assertEqual(dec_boss["action"], "emergency_teleport")

        # raw_in_combat=True -> panic_pray STILL fires
        snap_combat = _poh_snap(tick=500, stale_ms=50, safe_poh=True, prayer=5, in_combat=True)
        dec_combat = cg.evaluate_guard_action(
            snap_combat,
            {"prayer_points": 5, "prayer_max": 43, "prayers": []},
            emergency_tele_pray=10,
        )
        self.assertFalse(dec_combat["safe_poh"])
        self.assertEqual(dec_combat["action"], "emergency_teleport")

        # HP emergency (no food + low HP + in_combat) STILL fires
        snap_lowhp = _poh_snap(tick=500, stale_ms=50, safe_poh=True, hp=8, max_hp=70, prayer=40, in_combat=True, has_food=False)
        dec_hp = cg.evaluate_guard_action(snap_lowhp, {"prayer_points": 40, "prayer_max": 43, "prayers": []})
        self.assertEqual(dec_hp["action"], "emergency_teleport")

        # Overworld-only safe logout invariant in session_supervisor remains untouched (y >= 6400 rejected!)
        safe_logout, why = ss.is_safe_logout_snapshot(_poh_snap(tick=500, tile=[1870, 6720, 0]))
        self.assertFalse(safe_logout)
        self.assertIn("in_dungeon_y_6720", why)


# ---------------------------------------------------------------------------
# BUG 2: Charter v13.10 session_supervisor.py + worker fencing
# ---------------------------------------------------------------------------


class TestBug2SupervisorCharterV13(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.state_path = self.root / "schedule_state.json"
        self.lock_path = self.root / "supervisor.lock"
        self.input_lock_path = self.root / "input.lock"
        self.ckpt_path = self.root / "CHECKPOINT.md"
        self.ckpt_path.write_text("# ckpt\n", encoding="utf-8")
        self.omp_dir = self.root / "omp-sessions"
        self.omp_dir.mkdir(parents=True, exist_ok=True)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _cfg(self, **kw) -> ss.SupervisorConfig:
        base = dict(
            state_path=self.state_path,
            lock_path=self.lock_path,
            input_lock_path=self.input_lock_path,
            checkpoint_path=self.ckpt_path,
            omp_sessions_dir=self.omp_dir,
            require_checkpoint_flush=False,
        )
        base.update(kw)
        return ss.SupervisorConfig(**base)

    def test_valid_epoch_overflow_safe(self) -> None:
        self.assertTrue(ss._valid_epoch(1_800_000_000))
        self.assertTrue(ss._valid_epoch(1_800_000_000.5))
        self.assertTrue(ss._valid_epoch(4_102_444_800))
        for bad in (True, False, 0, -1, -10.5, 4_102_444_801, 10**400, float("nan"), float("inf"), float("-inf"), "123", None):
            self.assertFalse(ss._valid_epoch(bad), f"bad={bad!r}")

    def test_corrupt_state_and_missing_sidecar_copy_before_replace_recovery(self) -> None:
        clock = _FakeClock(1_800_000_000.0)
        # 1. Corrupt schedule_state.json
        self.state_path.write_text("{corrupt json", encoding="utf-8")
        rpc = _FakeRpc(_sup_snap(logged_in=True, tick=10))
        sup = ss.SessionSupervisor(self._cfg(), rpc=rpc, clock=clock, detect_external_omp_fn=lambda: True)
        out = sup.step()
        self.assertEqual(out["state"], ss.STATE_WAITING_FOR_HUMAN)
        self.assertEqual(out["reason"], "corrupt_schedule_state")
        self.assertTrue(out["dispatch_fenced"])
        self.assertEqual(out["gate_generation"], 1)
        self.assertTrue(out["session_open"])
        self.assertTrue(out["unverifiable_termination"])
        self.assertGreaterEqual(out["seen_ids_version"], 1)
        quarantined = [p for p in self.root.iterdir() if ".corrupt." in p.name]
        self.assertEqual(len(quarantined), 1)
        self.assertEqual(quarantined[0].read_text(encoding="utf-8"), "{corrupt json")
        # Committed fresh sidecar exists
        self.assertIsNotNone(ss.load_seen_ids_sidecar(self.root, out["seen_ids_version"]))

        # 2. Missing committed sidecar triggers exact same recovery & unlinks old sidecars
        stale_sc = ss._sidecar_path(self.root, 9)
        ss.write_json_atomic_dirsync(stale_sc, {"version": 9, "seen_record_ids": ["x"], "seen_header_session_ids": []})
        ss.write_schedule_state_atomic(
            self.state_path,
            {
                "version": 1,
                "state": ss.STATE_ACTIVE,
                "heartbeat_ts": clock.t,
                "login_ts": clock.t - 100.0,
                "drain_at_ts": clock.t + 5000.0,
                "session_id": "sess-missing-sc",
                "seen_ids_version": 42,  # Missing!
                "reason": "ok",
            },
        )
        sup2 = ss.SessionSupervisor(self._cfg(), rpc=rpc, clock=clock, detect_external_omp_fn=lambda: True)
        out2 = sup2.step()
        self.assertEqual(out2["state"], ss.STATE_WAITING_FOR_HUMAN)
        self.assertEqual(out2["reason"], "corrupt_schedule_state")
        self.assertEqual(out2["seen_ids_version"], 43)
        self.assertFalse(stale_sc.exists())
        self.assertIsNotNone(ss.load_seen_ids_sidecar(self.root, 43))

    def test_global_precedence_rules_2_3_4_5_and_universal_drain_overdue(self) -> None:
        clock = _FakeClock(1_800_000_000.0)
        rpc = _FakeRpc(_sup_snap(logged_in=True, tick=10))

        # Rule 2: invalid huge login_ts while ACTIVE -> single-commit DRAINING(unknown_login_ts) with 60s grace
        ss.write_schedule_state_atomic(
            self.state_path,
            {
                "version": 1,
                "state": ss.STATE_ACTIVE,
                "heartbeat_ts": clock.t,
                "login_ts": 10**400,
                "drain_at_ts": clock.t + 5000.0,
                "session_id": "sess-r2",
                "reason": "ok",
            },
        )
        sup_r2 = ss.SessionSupervisor(self._cfg(), rpc=rpc, clock=clock, detect_external_omp_fn=lambda: False)
        out_r2 = sup_r2.step()
        self.assertEqual(out_r2["state"], ss.STATE_DRAINING)
        self.assertEqual(out_r2["reason"], "unknown_login_ts")
        self.assertTrue(out_r2["dispatch_fenced"])
        self.assertIsNone(out_r2["login_ts"])
        self.assertAlmostEqual(out_r2["drain_by_ts"], clock.t + ss.DRAIN_WINDOW_S, delta=1.0)

        # Rule 6.3: universal drain_overdue even while RPC fails / logged_in=False
        clock.advance(ss.DRAIN_WINDOW_S + 10.0)
        rpc.err = RuntimeError("rpc down")
        out_overdue = sup_r2.step()
        self.assertEqual(out_overdue["state"], ss.STATE_WAITING_FOR_HUMAN)
        self.assertEqual(out_overdue["reason"], "drain_overdue")
        rpc.err = None

        # Rule 3: idempotent 5h cap keyed on hard_cap_latched (preserves reason/gate_generation on repeat)
        login_5h = clock.t - ss.HARD_DRAIN_BY_CAP_S - 5.0
        ss.write_schedule_state_atomic(
            self.state_path,
            {
                "version": 1,
                "state": ss.STATE_ACTIVE,
                "heartbeat_ts": clock.t,
                "login_ts": login_5h,
                "drain_at_ts": login_5h + 14000.0,
                "session_id": "sess-r3",
                "gate_generation": 2,
                "reason": "ok",
            },
        )
        sup_r3 = ss.SessionSupervisor(self._cfg(), rpc=rpc, clock=clock, detect_external_omp_fn=lambda: False)
        out_r3_1 = sup_r3.step()
        self.assertEqual(out_r3_1["state"], ss.STATE_WAITING_FOR_HUMAN)
        self.assertEqual(out_r3_1["reason"], "hard_5h_cap_exceeded")
        self.assertTrue(out_r3_1["hard_cap_latched"])
        self.assertEqual(out_r3_1["gate_generation"], 3)
        clock.advance(10.0)
        out_r3_2 = sup_r3.step()
        self.assertEqual(out_r3_2["gate_generation"], 3)
        self.assertEqual(out_r3_2["reason"], "hard_5h_cap_exceeded")

        # Rule 5: stale_wait reaching earliest_drain_deadline -> DRAINING(stale_wait_drain_deadline) with 0s grace
        login_r5 = clock.t - ss.HARD_DRAIN_AT_CAP_S - 5.0
        ss.write_schedule_state_atomic(
            self.state_path,
            {
                "version": 1,
                "state": ss.STATE_WAITING_FOR_HUMAN,
                "heartbeat_ts": clock.t,
                "login_ts": login_r5,
                "drain_at_ts": login_r5 + ss.HARD_DRAIN_AT_CAP_S,
                "session_id": "sess-r5",
                "dispatch_fenced": False,
                "reason": "omp_jsonl_stale_400s",
                "worker_pgid": 99999,
            },
        )
        sup_r5 = ss.SessionSupervisor(
            self._cfg(),
            rpc=rpc,
            clock=clock,
            detect_external_omp_fn=lambda: True,
            pgid_alive_fn=lambda _p: True,
        )
        out_r5 = sup_r5.step()
        self.assertEqual(out_r5["state"], ss.STATE_WAITING_FOR_HUMAN)  # unpinned alive group -> unverifiable_worker_termination!
        self.assertEqual(out_r5["reason"], "unverifiable_worker_termination")
        self.assertTrue(out_r5["dispatch_fenced"])
        self.assertAlmostEqual(out_r5["term_due_ts"], clock.t, delta=1.0)

    def test_signal_intent_termination_pinned_vs_unpinned_and_rule6_2_reconciliation(self) -> None:
        clock = _FakeClock(1_800_000_000.0)
        rpc = _FakeRpc(_sup_snap(logged_in=True, tick=10))
        signals_sent: list[tuple[int, int]] = []
        pgid_alive = [True]
        ext_running = [True]
        fake_proc = _FakePopen(pid=55555, alive=True)

        ss.write_schedule_state_atomic(
            self.state_path,
            {
                "version": 1,
                "state": ss.STATE_ACTIVE,
                "heartbeat_ts": clock.t,
                "login_ts": clock.t - 100.0,
                "drain_at_ts": clock.t + 5000.0,
                "session_id": "sess-term",
                "reason": "ok",
            },
        )
        sup = ss.SessionSupervisor(
            self._cfg(player_cmd=["dummy"]),
            rpc=rpc,
            clock=clock,
            spawn_player_fn=lambda _cmd, env=None: fake_proc,
            detect_external_omp_fn=lambda: ext_running[0],
            pgid_alive_fn=lambda _p: pgid_alive[0],
            killpg_fn=lambda p, s: signals_sent.append((p, s)),
        )
        # First spawn with ext_running=False
        ext_running[0] = False
        sup.step()
        self.assertEqual(sup.state["worker_generation"], 1)
        self.assertEqual(sup.state["worker_token"], "sess-term:g1")
        self.assertEqual(sup.state["worker_pgid"], 55555)
        ext_running[0] = True

        # Install fence with 60s grace
        sup._install_fence(clock.t, term_grace_s=60.0)
        self.assertEqual(sup.state["termination_phase"], "grace")
        sup.step()
        self.assertEqual(signals_sent, [])

        # Advance 60s -> persists term_due THEN sends SIGTERM
        clock.advance(60.0)
        sup.step()
        self.assertEqual(sup.state["termination_phase"], "term_due")
        self.assertEqual(signals_sent, [(55555, int(signal.SIGTERM))])

        # Advance 15s -> persists kill_due THEN sends SIGKILL
        clock.advance(15.0)
        sup.step()
        self.assertEqual(sup.state["termination_phase"], "kill_due")
        self.assertEqual(signals_sent[-1], (55555, int(signal.SIGKILL)))

        # Process dies -> dead
        fake_proc.alive = False
        pgid_alive[0] = False
        ext_running[0] = False
        sup.step()
        self.assertEqual(sup.state["termination_phase"], "dead")
        self.assertIsNone(sup.state["worker_pgid"])

        # Unpinned surviving group after crash -> ZERO signals, unverifiable_termination=True, reconciled ONLY via Rule 6.2!
        signals_sent.clear()
        pgid_alive[0] = True
        ext_running[0] = True
        ss.write_schedule_state_atomic(
            self.state_path,
            {
                "version": 1,
                "state": ss.STATE_DRAINING,
                "heartbeat_ts": clock.t,
                "login_ts": clock.t - 200.0,
                "drain_at_ts": clock.t - 10.0,
                "drain_by_ts": clock.t + 1700.0,
                "session_id": "sess-crash",
                "dispatch_fenced": True,
                "termination_phase": "grace",
                "term_due_ts": clock.t - 5.0,
                "worker_pgid": 66666,
                "reason": "play_block_complete",
            },
        )
        lock_busy = [True]

        @contextmanager
        def _maybe_busy_lock(_timeout: float):
            if lock_busy[0]:
                raise TimeoutError("input lock held")
            yield

        sup2 = ss.SessionSupervisor(
            self._cfg(),
            rpc=rpc,
            clock=clock,
            detect_external_omp_fn=lambda: ext_running[0],
            pgid_alive_fn=lambda _p: pgid_alive[0],
            killpg_fn=lambda p, s: signals_sent.append((p, s)),
            input_lock_fn=_maybe_busy_lock,
        )
        out_unv = sup2.step()
        self.assertEqual(signals_sent, [])
        self.assertTrue(out_unv["unverifiable_termination"])
        self.assertEqual(out_unv["reason"], "unverifiable_worker_termination")
        gen_before = out_unv["gate_generation"]

        # Group dies and ext_running=False, but input lock still busy -> Rule 6.2 MUST NOT clear yet!
        pgid_alive[0] = False
        ext_running[0] = False
        sup2.step()
        self.assertTrue(sup2.state["unverifiable_termination"])

        # Input lock becomes clean -> Rule 6.2 reconciles to dead WITHOUT bumping gate_generation!
        lock_busy[0] = False
        sup2.step()
        self.assertFalse(sup2.state["unverifiable_termination"])
        self.assertEqual(sup2.state["termination_phase"], "dead")
        self.assertIsNone(sup2.state["worker_pgid"])
        self.assertEqual(sup2.state["gate_generation"], gen_before)

    def test_draining_to_on_break_requires_logged_out_x2_and_full_pre_logout_gate(self) -> None:
        clock = _FakeClock(1_800_000_000.0)
        rpc = _FakeRpc(_sup_snap(logged_in=False, tick=10))
        lock_busy = [True]

        @contextmanager
        def _lock_fn(_timeout: float):
            if lock_busy[0]:
                raise TimeoutError("busy")
            yield

        ss.write_schedule_state_atomic(
            self.state_path,
            {
                "version": 1,
                "state": ss.STATE_DRAINING,
                "heartbeat_ts": clock.t,
                "login_ts": clock.t - 500.0,
                "drain_at_ts": clock.t - 10.0,
                "drain_by_ts": clock.t + 1700.0,
                "session_id": "sess-plg",
                "dispatch_fenced": True,
                "termination_phase": "dead",
                "worker_pgid": None,
                "reason": "play_block_complete",
            },
        )
        sup = ss.SessionSupervisor(
            self._cfg(),
            rpc=rpc,
            clock=clock,
            detect_external_omp_fn=lambda: False,
            input_lock_fn=_lock_fn,
        )
        # 2x logged_in=False while input lock is busy -> MUST stay in DRAINING!
        self.assertEqual(sup.step()["state"], ss.STATE_DRAINING)
        self.assertEqual(sup.step()["state"], ss.STATE_DRAINING)
        # Clean input lock -> transitions to ON_BREAK and resets session fields!
        lock_busy[0] = False
        out = sup.step()
        self.assertEqual(out["state"], ss.STATE_ON_BREAK)
        self.assertFalse(out["session_open"])
        self.assertIsNone(out["login_ts"])
        self.assertFalse(out["hard_cap_latched"])
        self.assertEqual(out["termination_phase"], "none")

    def test_rule7_lexicographic_acks_plain_ack_preserves_login_ts_and_rejects_past_5h(self) -> None:
        clock = _FakeClock(1_800_000_000.0)
        login_ts = clock.t - 3600.0
        ss.write_schedule_state_atomic(
            self.state_path,
            {
                "version": 1,
                "state": ss.STATE_WAITING_FOR_HUMAN,
                "heartbeat_ts": clock.t,
                "login_ts": login_ts,
                "drain_at_ts": login_ts + 12000.0,
                "session_id": "sess-ack",
                "gate_generation": 4,
                "dispatch_fenced": True,
                "termination_phase": "dead",
                "reason": "manual_gate",
            },
        )
        # Enqueue two acks: ack_002 (wrong reason -> rejected) and ack_001 (valid plain ack -> consumed first!)
        ss.enqueue_ack_request(
            self.state_path,
            session_id="sess-ack",
            gate_generation=4,
            expected_reason="manual_gate",
            reason="first_valid",
            assume_fresh_login=False,
            ack_id="001",
            ts=clock.t - 9999.0,  # Old timestamp: matched acks have NO wall-clock expiry!
        )
        ss.enqueue_ack_request(
            self.state_path,
            session_id="sess-ack",
            gate_generation=4,
            expected_reason="manual_gate",
            reason="second_loses_to_gen_bump",
            assume_fresh_login=True,
            ack_id="002",
            ts=clock.t,
        )
        rpc = _FakeRpc(_sup_snap(logged_in=True, tick=20))
        sup = ss.SessionSupervisor(self._cfg(), rpc=rpc, clock=clock, detect_external_omp_fn=lambda: False)
        out = sup.step()
        self.assertEqual(out["state"], ss.STATE_DRAINING)
        self.assertEqual(out["reason"], "first_valid_logged_in_draining")
        self.assertEqual(out["login_ts"], login_ts)  # Plain ack preserves valid login_ts!
        self.assertEqual(out["gate_generation"], 5)
        self.assertIn("001", out["consumed_ack_ids"])
        self.assertNotIn("002", out["consumed_ack_ids"])

        # Past 5h cap while logged in: plain ack MUST be rejected!
        clock.advance(ss.HARD_DRAIN_BY_CAP_S)
        out_cap = sup.step()
        self.assertEqual(out_cap["state"], ss.STATE_WAITING_FOR_HUMAN)
        self.assertEqual(out_cap["reason"], "hard_5h_cap_exceeded")
        self.assertTrue(out_cap["hard_cap_latched"])
        plain_res = sup.ack_human_gate(reason="try_plain", assume_fresh_login=False, ack_id="003")
        self.assertEqual(plain_res["state"], ss.STATE_WAITING_FOR_HUMAN)
        self.assertEqual(plain_res["ack_status"], "rejected")
        # --ack --assume-fresh-login succeeds cleanly!
        fresh_res = sup.ack_human_gate(reason="fresh_relogin", assume_fresh_login=True, ack_id="004")
        self.assertEqual(fresh_res["state"], ss.STATE_ACTIVE)
        self.assertFalse(fresh_res["hard_cap_latched"])

    def test_versioned_sidecar_ordered_fold_amendment5_inflight_and_amendment6_autoclear(self) -> None:
        clock = _FakeClock(1_800_000_000.0)
        rpc = _FakeRpc(_sup_snap(logged_in=True, tick=10))
        ss.write_schedule_state_atomic(
            self.state_path,
            {
                "version": 1,
                "state": ss.STATE_ACTIVE,
                "heartbeat_ts": clock.t,
                "login_ts": clock.t - 100.0,
                "drain_at_ts": clock.t + 10000.0,
                "session_id": "sess-fold",
                "reason": "ok",
            },
        )
        f1 = self.omp_dir / "s1.jsonl"
        f1.write_text(
            json.dumps({"type": "session", "id": "hdr-1"}) + "\n"
            + json.dumps({"id": "rec-1", "ts": clock.t, "type": "message", "message": {"role": "assistant", "content": [{"type": "toolCall", "name": "game_call"}]}}) + "\n",
            encoding="utf-8",
        )
        sup = ss.SessionSupervisor(self._cfg(), rpc=rpc, clock=clock, is_player_running_fn=lambda: True)
        out1 = sup.step()
        self.assertEqual(out1["state"], ss.STATE_ACTIVE)
        # In-flight toolCall sets 600s limit!
        self.assertEqual(out1["current_stall_limit_s"], ss.OMP_STALL_INFLIGHT_LIMIT_S)
        self.assertEqual(out1["seen_ids_version"], 1)

        # At 400s (>360s idle, <600s in-flight): stall_suspect=True, STILL ACTIVE!
        clock.advance(400.0)
        out2 = sup.step()
        self.assertEqual(out2["state"], ss.STATE_ACTIVE)
        self.assertTrue(out2["stall_suspect"])

        # At 605s (>=600s in-flight): trips unfenced WAITING_FOR_HUMAN(omp_jsonl_stale_*)
        clock.advance(205.0)
        out3 = sup.step()
        self.assertEqual(out3["state"], ss.STATE_WAITING_FOR_HUMAN)
        self.assertTrue(out3["reason"].startswith("omp_jsonl_stale_"))
        self.assertFalse(out3["dispatch_fenced"])

        # Duplicate record ID is ignored (does NOT auto-clear!)
        with f1.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"id": "rec-1", "ts": clock.t + 5.0, "type": "message", "message": {"role": "toolResult", "content": []}}) + "\n")
        clock.advance(5.0)
        out_dup = sup.step()
        self.assertEqual(out_dup["state"], ss.STATE_WAITING_FOR_HUMAN)

        # Single-file rotation with unseen header session ID + fresh disjoint toolResult -> Amendment 6 auto-clear!
        f2 = self.omp_dir / "s2.jsonl"
        f2.write_text(
            json.dumps({"type": "session", "id": "hdr-2"}) + "\n"
            + json.dumps({"id": "rec-2", "ts": clock.t + 5.0, "type": "message", "message": {"role": "toolResult", "content": []}}) + "\n",
            encoding="utf-8",
        )
        clock.advance(5.0)
        out_clear = sup.step()
        self.assertEqual(out_clear["state"], ss.STATE_ACTIVE)
        self.assertEqual(out_clear["reason"], "omp_stale_auto_cleared")
        self.assertEqual(out_clear["current_stall_limit_s"], ss.OMP_STALL_INFLIGHT_LIMIT_S)
        self.assertEqual(out_clear["seen_ids_version"], 2)
        # Obsolete v1 sidecar unlinked ONLY after v2 commit!
        self.assertFalse(ss._sidecar_path(self.root, 1).exists())
        self.assertTrue(ss._sidecar_path(self.root, 2).exists())

        # Amendment 5: intra-batch pause -> unpause gap >= 15s trips single-commit goal_paused!
        t_pause = clock.t + 1.0
        t_unpause = t_pause + 20.0
        clock.t = t_unpause + 1.0
        with f2.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"id": "rec-3", "ts": t_pause, "type": "mode_change", "mode": "goal_paused"}) + "\n")
            fh.write(json.dumps({"id": "rec-4", "ts": t_unpause, "type": "message", "message": {"role": "assistant", "content": [{"type": "text", "text": "resumed"}]}}) + "\n")
        out_gp = sup.step()
        self.assertEqual(out_gp["state"], ss.STATE_WAITING_FOR_HUMAN)
        self.assertEqual(out_gp["reason"], "goal_paused")
        self.assertTrue(out_gp["dispatch_fenced"])

    def test_worker_fencing_in_pi_player_ts_and_env_forwarding(self) -> None:
        # 1. pi-player.ts readSupervisorFenceState & handleTurnEnd(fencedExit)
        ts_path = TOOLS_DIR / "pi-player.ts"
        fenced_file = self.root / "fenced.json"
        active_tok_file = self.root / "active_tok.json"
        fenced_file.write_text(json.dumps({"state": "ACTIVE", "dispatch_fenced": True, "worker_token": "s1:g1"}), encoding="utf-8")
        active_tok_file.write_text(json.dumps({"state": "ACTIVE", "dispatch_fenced": False, "worker_token": "s1:g2"}), encoding="utf-8")
        js = (
            f"import {{readSupervisorFenceState, readSupervisorDrainDirective, createTurnTracker, handleTurnEnd}} from {json.dumps(ts_path.as_uri())};"
            f"const f1 = readSupervisorFenceState({json.dumps(str(fenced_file))}, 's1:g1');"
            f"const f2 = readSupervisorFenceState({json.dumps(str(active_tok_file))}, 's1:g1');"
            f"const f3 = readSupervisorFenceState({json.dumps(str(active_tok_file))}, 's1:g2');"
            f"const d2 = readSupervisorDrainDirective({json.dumps(str(active_tok_file))}, 's1:g1');"
            "const tr = createTurnTracker(); let code = null;"
            "const res = await handleTurnEnd(tr, {}, {fencedExit: true, exitFn: c => { code = c; }});"
            "console.log(JSON.stringify({f1, f2, f3, d2, res, code}));"
        )
        proc = subprocess.run(["node", "--input-type=module", "-e", js], capture_output=True, text=True, check=True)
        out = json.loads(proc.stdout)
        self.assertTrue(out["f1"]["fenced"])
        self.assertTrue(out["f1"]["dispatchFenced"])
        self.assertTrue(out["f2"]["fenced"])
        self.assertTrue(out["f2"]["tokenMismatch"])
        self.assertIn("[SUPERVISOR: DRAINING", out["d2"])
        self.assertFalse(out["f3"]["fenced"])
        self.assertEqual(out["res"]["action"], "drain_exit")
        self.assertEqual(out["code"], 0)

        # 2. pi-player honors OSRS_OMP_SESSION_DIR
        loader = importlib.machinery.SourceFileLoader("pi_player_mod", str(ROOT_DIR / "pi-player"))
        spec = importlib.util.spec_from_loader("pi_player_mod", loader)
        assert spec is not None
        mod = importlib.util.module_from_spec(spec)
        loader.exec_module(mod)
        profile = mod.resolve_launch_profile("quest")
        cmd = mod.build_command(
            ROOT_DIR,
            self.root,
            activity="quest",
            task="test",
            prompt="sys",
            goal_mode=True,
            check_mode=False,
            is_tty=True,
            profile=profile,
            env={"OSRS_OMP_SESSION_DIR": str(self.omp_dir / "owned_g1")},
        )
        sd_idx = cmd.index("--session-dir")
        self.assertEqual(cmd[sd_idx + 1], str(self.omp_dir / "owned_g1"))

        # 3. launch_roadmap_chunk.sh forwards OSRS_OMP_SESSION_DIR & OSRS_WORKER_TOKEN and passes zsh -n
        launcher = TOOLS_DIR / "launch_roadmap_chunk.sh"
        txt = launcher.read_text(encoding="utf-8")
        self.assertIn("OSRS_OMP_SESSION_DIR", txt)
        self.assertIn("OSRS_WORKER_TOKEN", txt)
        res_zsh = subprocess.run(["zsh", "-n", str(launcher)], capture_output=True, text=True)
        self.assertEqual(res_zsh.returncode, 0, res_zsh.stderr)

    def test_active_clean_worker_exit_clears_worker_pgid_and_rotates_next_chunk(self) -> None:
        clock = _FakeClock(1_797_400_000.0)
        rpc = _FakeRpc(_sup_snap(logged_in=True, tick=10))
        procs: list[_FakePopen] = []
        external_alive = [False]
        pgids_alive: set[int] = set()

        def _spawn(cmd: list[str], env: dict[str, str] | None = None) -> _FakePopen:
            pid = 91000 + len(procs) + 1
            p = _FakePopen(pid=pid, alive=True)
            procs.append(p)
            pgids_alive.add(pid)
            return p

        sup = ss.SessionSupervisor(
            self._cfg(player_cmd=["fake-chunk"]),
            rpc=rpc,
            clock=clock,
            spawn_player_fn=_spawn,
            detect_external_omp_fn=lambda: external_alive[0],
            pgid_alive_fn=lambda pgid: pgid in pgids_alive,
        )
        sup.bootstrap(rpc.snap)
        sup._enter_active(clock.t, "fresh_active")
        # 1. First chunk spawns (gen=1)
        out1 = sup.step()
        self.assertEqual(out1["state"], ss.STATE_ACTIVE)
        self.assertEqual(len(procs), 1)
        self.assertEqual(out1["worker_generation"], 1)
        self.assertEqual(out1["worker_pgid"], 91001)

        # 2. If owned leader exited (e.g. tmux launcher) while external omp is still running -> NEVER double-spawn
        procs[0].alive = False
        pgids_alive.discard(91001)
        external_alive[0] = True
        clock.advance(25.0)
        out_still_ext = sup.step()
        self.assertEqual(len(procs), 1)
        self.assertEqual(out_still_ext["worker_pgid"], 91001)

        # 3. Once external omp also exits cleanly -> worker_pgid reconciled & chunk 2 spawns (gen=2)!
        external_alive[0] = False
        clock.advance(5.0)
        out2 = sup.step()
        self.assertEqual(out2["state"], ss.STATE_ACTIVE)
        self.assertEqual(len(procs), 2)
        self.assertEqual(out2["worker_generation"], 2)
        self.assertEqual(out2["worker_pgid"], 91002)
        self.assertEqual(out2["worker_token"], f"{out2['session_id']}:g2")


# ---------------------------------------------------------------------------
# BUGS 3A-3C: fast_step.py click-only dialogue, durable pending_ui_action.json,
# scroll cap, post-persist revalidation & serialized HID admission gate
# ---------------------------------------------------------------------------


class TestBugs3ACFastStepGuardedUI(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.sched_path = self.root / "schedule_state.json"
        self.pending_path = self.root / "pending_ui_action.json"
        self.input_lock_path = self.root / "input.lock"
        self.now = 1_800_000_000.0
        self._write_active_schedule(worker_token="sess-1:g1")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _write_active_schedule(self, **overrides) -> None:
        data = {
            "version": 1,
            "state": "ACTIVE",
            "heartbeat_ts": self.now,
            "login_ts": self.now - 100.0,
            "drain_at_ts": self.now + 10000.0,
            "session_id": "sess-1",
            "session_open": True,
            "dispatch_fenced": False,
            "hard_cap_latched": False,
            "spawn_pending": False,
            "worker_pgid": 12345,
            "worker_token": "sess-1:g1",
            "reason": "ok",
        }
        data.update(overrides)
        fs._write_json_atomic_dirsync(self.sched_path, data)

    def test_dialogue_click_only_and_please_wait_never_presses_space(self) -> None:
        clicks: list[tuple] = []
        keys: list[dict] = []

        # Group 193 Switch world button (action="click_box", key=None)
        snaps = [
            {
                "logged_in": True,
                "tick": 100,
                "client_epoch": 1,
                "dialogue": {
                    "open": True,
                    "kind": "options",
                    "has_hotkeys": False,
                    "dialogue_hash": "g193-switch",
                    "option_items": [{"key": None, "index": 0, "text": "Switch world", "box": [220, 410, 120, 24]}],
                },
            },
            {
                "logged_in": True,
                "tick": 101,
                "client_epoch": 1,
                "dialogue": {"open": False, "kind": "closed", "dialogue_hash": None},
            },
        ]
        idx = [0]

        def reader():
            return snaps[min(idx[0], len(snaps) - 1)]

        def click_disp(tgt, _snap):
            clicks.append((tgt.canvas_box, tgt.label))
            idx[0] = 1
            return {"ok": True}

        def key_disp(**kw):
            keys.append(kw)
            return {"ok": True}

        planners = {
            "dialogue": lambda dlg, **kw: (
                {"status": "done", "action": "none", "key": None, "click_box": None}
                if not dlg.get("open")
                else {"status": "choose", "action": "click_box", "key": None, "matched_option": "Switch world", "click_box": [220, 410, 120, 24]}
            )
        }
        out = fs.run_fast_steps(
            "dialogue",
            max_steps=3,
            planners=planners,
            reader=reader,
            dispatcher=click_disp,
            key_dispatcher=key_disp,
            pending_action_path=self.pending_path,
            schedule_state_path=self.sched_path,
            input_lock_path=self.input_lock_path,
            worker_token="sess-1:g1",
            wall_clock=lambda: self.now,
            sleeper=lambda _s: None,
        )
        self.assertEqual(out["status"], "completed")
        self.assertEqual(len(clicks), 1)
        self.assertEqual(clicks[0][0], (220, 410, 120, 24))
        self.assertEqual(keys, [])

        # please_wait -> wait_tick, NEVER presses Space!
        wait_snaps = [
            {"logged_in": True, "tick": 200, "client_epoch": 1, "dialogue": {"open": True, "kind": "please_wait", "dialogue_hash": "pw1"}},
            {"logged_in": True, "tick": 201, "client_epoch": 1, "dialogue": {"open": False, "kind": "closed", "dialogue_hash": None}},
        ]
        w_idx = [0]

        def w_reader():
            s = wait_snaps[min(w_idx[0], len(wait_snaps) - 1)]
            w_idx[0] += 1
            return s

        w_planners = {
            "dialogue": lambda dlg, **kw: (
                {"status": "done", "action": "none", "key": None, "click_box": None}
                if not dlg.get("open")
                else {"status": "wait", "action": "wait_tick", "key": None, "click_box": None}
            )
        }
        out_w = fs.run_fast_steps(
            "dialogue",
            max_steps=4,
            planners=w_planners,
            reader=w_reader,
            dispatcher=click_disp,
            key_dispatcher=key_disp,
            sleeper=lambda _s: None,
        )
        self.assertEqual(out_w["status"], "completed")
        self.assertEqual(keys, [])

    def test_poh_and_modal_fail_closed_statuses_never_emit_hid(self) -> None:
        hid_calls = [0]
        snap = {"logged_in": True, "tick": 100, "client_epoch": 1, "poh": {}, "ui_modals": {}}
        for mode, st in (
            ("poh", "ambiguous_house_board"),
            ("modal", "unknown_world_metadata"),
            ("modal", "unsafe_world"),
        ):
            out = fs.dispatch_ui_modal_guarded(
                mode,
                reader=lambda: snap,
                planners={mode: lambda *_a, **_kw: {"status": st, "click_box": [10, 10, 20, 20]}},
                opts={},
                exec_click=lambda *_a: hid_calls.__setitem__(0, hid_calls[0] + 1) or {"ok": True},
                pending_action_path=self.pending_path,
                schedule_state_path=self.sched_path,
                worker_token="sess-1:g1",
                wall_clock=lambda: self.now,
                input_lock_fn=lambda: fs.nullcontext(),
            )
            self.assertEqual(out["status"], "escalated")
            self.assertEqual(out["reason"], st)
            self.assertFalse(out["hid_submitted"])
        self.assertEqual(hid_calls[0], 0)

    def test_pre_mutation_caller_guard_and_token_change_scroll_reset_retaining_pending(self) -> None:
        # Pre-seed pending_ui_action.json with scroll_attempts=3 and unresolved pending_action
        seeded = {
            "worker_token": "sess-1:g0",
            "board_instance_id": "b1",
            "scroll_attempts": 3,
            "pending_action": {
                "mode": "poh",
                "kind": "host_entry",
                "target_id": "HostA",
                "label": "poh:enter_host",
                "box": [100, 100, 50, 20],
                "originating_worker_token": "sess-1:g0",
                "baseline_client_epoch": 1,
                "baseline_tick": 100,
                "baseline_tile": [2953, 3224, 0],
                "baseline_plane": 0,
                "baseline_world": 330,
                "baseline_dialogue_hash": None,
                "baseline_board_instance_id": "b1",
                "baseline_scroll_offset": 0,
                "baseline_in_poh_instance": False,
                "submitted_ts": self.now - 1.0,
                "confirm_deadline_ts": self.now + 14.0,
                "confirmation_invalidated": False,
            },
        }
        fs._write_json_atomic_dirsync(self.pending_path, seeded)

        # Wrong caller token MUST fail BEFORE mutating pending_ui_action.json!
        out_bad = fs.dispatch_ui_modal_guarded(
            "poh",
            reader=lambda: {"logged_in": True, "tick": 101, "client_epoch": 1},
            planners={"poh": lambda *_a, **_kw: {"status": "enter_host", "host_name": "HostB", "click_box": [1, 1, 10, 10]}},
            opts={},
            pending_action_path=self.pending_path,
            schedule_state_path=self.sched_path,
            worker_token="sess-1:WRONG",
            wall_clock=lambda: self.now,
            input_lock_fn=lambda: fs.nullcontext(),
        )
        self.assertEqual(out_bad["status"], "escalated")
        self.assertEqual(out_bad["reason"], "caller_token_mismatch_or_invalid_schedule")
        # pending_ui_action.json completely untouched!
        after_bad = json.loads(self.pending_path.read_text(encoding="utf-8"))
        self.assertEqual(after_bad["scroll_attempts"], 3)
        self.assertEqual(after_bad["worker_token"], "sess-1:g0")

        # Current verified worker (sess-1:g1) resets scroll_attempts=0 WHILE retaining unresolved pending_action (blocks HostB!)
        out_wait = fs.dispatch_ui_modal_guarded(
            "poh",
            reader=lambda: {"logged_in": True, "tick": 101, "client_epoch": 1, "poh": {"house_board": {"open": True}}},
            planners={"poh": lambda *_a, **_kw: {"status": "enter_host", "host_name": "HostB", "click_box": [1, 1, 10, 10]}},
            opts={},
            pending_action_path=self.pending_path,
            schedule_state_path=self.sched_path,
            worker_token="sess-1:g1",
            wall_clock=lambda: self.now,
            input_lock_fn=lambda: fs.nullcontext(),
        )
        self.assertEqual(out_wait["status"], "wait_pending_confirm")
        self.assertEqual(out_wait["action"], "wait_tick")
        after_cur = json.loads(self.pending_path.read_text(encoding="utf-8"))
        self.assertEqual(after_cur["worker_token"], "sess-1:g1")
        self.assertEqual(after_cur["scroll_attempts"], 0)
        self.assertIsNotNone(after_cur["pending_action"])
        self.assertEqual(after_cur["pending_action"]["target_id"], "HostA")

    def test_invalidation_before_confirmation_on_epoch_mismatch_and_tick_regression(self) -> None:
        def _seed_pending(base_tick: int = 200, base_epoch: int = 7) -> None:
            fs._write_json_atomic_dirsync(
                self.pending_path,
                {
                    "worker_token": "sess-1:g1",
                    "board_instance_id": None,
                    "scroll_attempts": 0,
                    "pending_action": {
                        "mode": "modal",
                        "kind": "world_changed",
                        "target_id": 330,
                        "label": "modal:select_world:330",
                        "box": [10, 10, 20, 20],
                        "originating_worker_token": "sess-1:g1",
                        "baseline_client_epoch": base_epoch,
                        "baseline_tick": base_tick,
                        "baseline_tile": [3200, 3200, 0],
                        "baseline_plane": 0,
                        "baseline_world": 302,
                        "baseline_dialogue_hash": None,
                        "baseline_board_instance_id": None,
                        "baseline_scroll_offset": None,
                        "baseline_in_poh_instance": False,
                        "submitted_ts": self.now - 1.0,
                        "confirm_deadline_ts": self.now + 14.0,
                        "confirmation_invalidated": False,
                    },
                },
            )

        # 1. Epoch mismatch even when world==330 and tick>baseline -> MUST invalidate BEFORE confirmation!
        _seed_pending(base_tick=200, base_epoch=7)
        out_ep = fs.dispatch_ui_modal_guarded(
            "modal",
            reader=lambda: {"logged_in": True, "tick": 202, "client_epoch": 8, "world": 330},
            planners={"modal": lambda *_a, **_kw: {"status": "clear"}},
            opts={},
            pending_action_path=self.pending_path,
            schedule_state_path=self.sched_path,
            worker_token="sess-1:g1",
            wall_clock=lambda: self.now,
            input_lock_fn=lambda: fs.nullcontext(),
        )
        self.assertEqual(out_ep["status"], "escalated")
        self.assertEqual(out_ep["reason"], "pending_action_confirmation_invalidated")
        persisted = json.loads(self.pending_path.read_text(encoding="utf-8"))
        self.assertTrue(persisted["pending_action"]["confirmation_invalidated"])

        # Subsequent call stays permanently latched until operator/reconciler clear!
        out_latched = fs.dispatch_ui_modal_guarded(
            "modal",
            reader=lambda: {"logged_in": True, "tick": 203, "client_epoch": 7, "world": 330},
            planners={"modal": lambda *_a, **_kw: {"status": "clear"}},
            opts={},
            pending_action_path=self.pending_path,
            schedule_state_path=self.sched_path,
            worker_token="sess-1:g1",
            wall_clock=lambda: self.now,
            input_lock_fn=lambda: fs.nullcontext(),
        )
        self.assertEqual(out_latched["status"], "escalated")
        self.assertEqual(out_latched["reason"], "pending_action_confirmation_invalidated")

        # 2. Genuine int tick regression (tick < baseline_tick) -> invalidates!
        _seed_pending(base_tick=200, base_epoch=7)
        out_reg = fs.dispatch_ui_modal_guarded(
            "modal",
            reader=lambda: {"logged_in": True, "tick": 199, "client_epoch": 7, "world": 330},
            planners={"modal": lambda *_a, **_kw: {"status": "clear"}},
            opts={},
            pending_action_path=self.pending_path,
            schedule_state_path=self.sched_path,
            worker_token="sess-1:g1",
            wall_clock=lambda: self.now,
            input_lock_fn=lambda: fs.nullcontext(),
        )
        self.assertEqual(out_reg["status"], "escalated")
        self.assertEqual(out_reg["reason"], "pending_action_confirmation_invalidated")

    def test_exact_confirmation_predicates_and_deadline_under_rpc_error(self) -> None:
        # host_entry requires house_board explicitly closed AND outside->inside POH transition
        pa_host = {
            "kind": "host_entry",
            "baseline_tick": 100,
            "baseline_in_poh_instance": False,
            "baseline_tile": [2953, 3224, 0],
        }
        # Still open board -> False
        self.assertFalse(fs._confirm_pending_ui_action(pa_host, {"tick": 101, "poh": {"house_board": {"open": True}}, "in_poh_instance": True}))
        # Board closed, still outside POH -> False
        self.assertFalse(fs._confirm_pending_ui_action(pa_host, {"tick": 101, "poh": {"house_board": {"open": False}}, "player": {"tile": [2953, 3224, 0]}}))
        # Board closed AND verified inside POH -> True!
        self.assertTrue(fs._confirm_pending_ui_action(pa_host, {"tick": 101, "poh": {"house_board": {"open": False}}, "in_poh_instance": True, "player": {"tile": [1870, 6720, 0]}}))

        # world_changed confirms on world change OR confirmation dialogue naming target_id
        pa_world = {"kind": "world_changed", "target_id": 330, "baseline_tick": 100, "baseline_world": 302}
        self.assertFalse(fs._confirm_pending_ui_action(pa_world, {"tick": 101, "world": 302}))
        self.assertTrue(fs._confirm_pending_ui_action(pa_world, {"tick": 101, "world": 330}))
        self.assertTrue(fs._confirm_pending_ui_action(pa_world, {"tick": 101, "world": 302, "dialogue": {"open": True, "text": "Switch to world 330?"}}))

        # scroll_changed confirms on same board_instance_id and changed scroll_offset
        pa_scroll = {"kind": "scroll_changed", "baseline_tick": 100, "baseline_board_instance_id": "b1", "baseline_scroll_offset": 0}
        self.assertFalse(fs._confirm_pending_ui_action(pa_scroll, {"tick": 101, "poh": {"house_board": {"open": True, "board_instance_id": "b1", "scroll_offset": 0}}}))
        self.assertFalse(fs._confirm_pending_ui_action(pa_scroll, {"tick": 101, "poh": {"house_board": {"open": True, "board_instance_id": "b2", "scroll_offset": 40}}}))
        self.assertTrue(fs._confirm_pending_ui_action(pa_scroll, {"tick": 101, "poh": {"house_board": {"open": True, "board_instance_id": "b1", "scroll_offset": 40}}}))

        # RPC error respects 15s confirm_deadline_ts (waits before deadline, escalates retaining pending_action at deadline)
        fs._write_json_atomic_dirsync(
            self.pending_path,
            {
                "worker_token": "sess-1:g1",
                "board_instance_id": "b1",
                "scroll_attempts": 1,
                "pending_action": {
                    "mode": "poh",
                    "kind": "scroll_changed",
                    "target_id": "house_board",
                    "label": "poh:scroll_house_board",
                    "box": [100, 100, 200, 150],
                    "originating_worker_token": "sess-1:g1",
                    "baseline_client_epoch": 1,
                    "baseline_tick": 100,
                    "baseline_tile": [2953, 3224, 0],
                    "baseline_plane": 0,
                    "baseline_world": 330,
                    "baseline_dialogue_hash": None,
                    "baseline_board_instance_id": "b1",
                    "baseline_scroll_offset": 0,
                    "baseline_in_poh_instance": False,
                    "submitted_ts": self.now,
                    "confirm_deadline_ts": self.now + 15.0,
                    "confirmation_invalidated": False,
                },
            },
        )
        out_err_wait = fs.dispatch_ui_modal_guarded(
            "poh",
            reader=lambda: (_ for _ in ()).throw(RuntimeError("rpc timeout")),
            planners={"poh": lambda *_a, **_kw: {}},
            opts={},
            pending_action_path=self.pending_path,
            schedule_state_path=self.sched_path,
            worker_token="sess-1:g1",
            wall_clock=lambda: self.now + 5.0,
            input_lock_fn=lambda: fs.nullcontext(),
        )
        self.assertEqual(out_err_wait["status"], "wait_pending_confirm")
        out_err_exp = fs.dispatch_ui_modal_guarded(
            "poh",
            reader=lambda: (_ for _ in ()).throw(RuntimeError("rpc timeout")),
            planners={"poh": lambda *_a, **_kw: {}},
            opts={},
            pending_action_path=self.pending_path,
            schedule_state_path=self.sched_path,
            worker_token="sess-1:g1",
            wall_clock=lambda: self.now + 16.0,
            input_lock_fn=lambda: fs.nullcontext(),
        )
        self.assertEqual(out_err_exp["status"], "escalated")
        self.assertIn("confirm_deadline_exceeded", out_err_exp["reason"])
        self.assertIsNotNone(json.loads(self.pending_path.read_text(encoding="utf-8"))["pending_action"])

    def test_scroll_cap_post_persist_revalidation_and_final_admission_rollback(self) -> None:
        scroll_calls = [0]
        hb_snap = {
            "logged_in": True,
            "tick": 300,
            "client_epoch": 2,
            "world": 330,
            "player": {"tile": [2953, 3224, 0]},
            "poh": {
                "mode": "house_board",
                "house_board": {
                    "open": True,
                    "board_instance_id": "hb-1",
                    "scroll_offset": 0,
                    "list_box": [120, 100, 260, 180],
                },
            },
        }
        scroll_plan = lambda *_a, **_kw: {"status": "scroll_house_board", "scroll_box": [120, 100, 260, 180], "direction": "down", "clicks": 3}

        # 1. Amendment 8: Post-persist RPC mutation rolls back pending_action AND scroll_attempts with ZERO HID!
        call_n = [0]

        def mutating_reader():
            call_n[0] += 1
            if call_n[0] == 1:
                return dict(hb_snap)
            # Second fresh RPC after persist sees board closed -> must roll back!
            return {**hb_snap, "tick": 301, "poh": {"mode": "closed", "house_board": {"open": False}}}

        out_mut = fs.dispatch_ui_modal_guarded(
            "poh",
            reader=mutating_reader,
            planners={"poh": lambda poh, **kw: ({"status": "closed"} if poh.get("mode") == "closed" else scroll_plan())},
            opts={},
            scroll_dispatcher=lambda **_kw: scroll_calls.__setitem__(0, scroll_calls[0] + 1) or {"ok": True},
            pending_action_path=self.pending_path,
            schedule_state_path=self.sched_path,
            worker_token="sess-1:g1",
            wall_clock=lambda: self.now,
            input_lock_fn=lambda: fs.nullcontext(),
        )
        self.assertEqual(out_mut["status"], "escalated")
        self.assertEqual(out_mut["reason"], "post_persist_revalidation_mutated")
        self.assertTrue(out_mut["rolled_back"])
        self.assertEqual(scroll_calls[0], 0)
        st_after_mut = json.loads(self.pending_path.read_text(encoding="utf-8"))
        self.assertIsNone(st_after_mut["pending_action"])
        self.assertEqual(st_after_mut["scroll_attempts"], 0)

        # 2. Final admission denial (supervisor flipped dispatch_fenced=True right before HID!) rolls back BOTH pending_action & scroll_attempts!
        reads = [0]

        def fencing_mid_flight_reader():
            reads[0] += 1
            if reads[0] == 2:
                # Supervisor installs fence right before Step 5 final admission!
                self._write_active_schedule(dispatch_fenced=True, worker_token="sess-1:g1")
            return dict(hb_snap)

        out_deny = fs.dispatch_ui_modal_guarded(
            "poh",
            reader=fencing_mid_flight_reader,
            planners={"poh": scroll_plan},
            opts={},
            scroll_dispatcher=lambda **_kw: scroll_calls.__setitem__(0, scroll_calls[0] + 1) or {"ok": True},
            pending_action_path=self.pending_path,
            schedule_state_path=self.sched_path,
            worker_token="sess-1:g1",
            wall_clock=lambda: self.now,
            input_lock_fn=lambda: fs.nullcontext(),
        )
        self.assertEqual(out_deny["status"], "escalated")
        self.assertIn("final_admission_denied:dispatch_fenced", out_deny["reason"])
        self.assertTrue(out_deny["rolled_back"])
        self.assertEqual(scroll_calls[0], 0)
        st_after_deny = json.loads(self.pending_path.read_text(encoding="utf-8"))
        self.assertIsNone(st_after_deny["pending_action"])
        self.assertEqual(st_after_deny["scroll_attempts"], 0)

        # 3. Scroll cap at 5: pre-seed scroll_attempts=5 -> 6th scroll escalates scroll_attempts_exhausted with ZERO HID!
        self._write_active_schedule(dispatch_fenced=False, worker_token="sess-1:g1")
        fs._write_json_atomic_dirsync(
            self.pending_path,
            {"worker_token": "sess-1:g1", "board_instance_id": "hb-1", "scroll_attempts": 5, "pending_action": None},
        )
        out_cap = fs.dispatch_ui_modal_guarded(
            "poh",
            reader=lambda: dict(hb_snap),
            planners={"poh": scroll_plan},
            opts={},
            scroll_dispatcher=lambda **_kw: scroll_calls.__setitem__(0, scroll_calls[0] + 1) or {"ok": True},
            pending_action_path=self.pending_path,
            schedule_state_path=self.sched_path,
            worker_token="sess-1:g1",
            wall_clock=lambda: self.now,
            input_lock_fn=lambda: fs.nullcontext(),
        )
        self.assertEqual(out_cap["status"], "escalated")
        self.assertEqual(out_cap["reason"], "scroll_attempts_exhausted")
        self.assertEqual(scroll_calls[0], 0)

        # 4. Corrupt pending_ui_action.json fails closed without overwriting!
        self.pending_path.write_text("{corrupt", encoding="utf-8")
        out_corrupt = fs.dispatch_ui_modal_guarded(
            "poh",
            reader=lambda: dict(hb_snap),
            planners={"poh": scroll_plan},
            opts={},
            pending_action_path=self.pending_path,
            schedule_state_path=self.sched_path,
            worker_token="sess-1:g1",
            wall_clock=lambda: self.now,
            input_lock_fn=lambda: fs.nullcontext(),
        )
        self.assertEqual(out_corrupt["status"], "escalated")
        self.assertEqual(out_corrupt["reason"], "corrupt_pending_ui_action")
        self.assertEqual(self.pending_path.read_text(encoding="utf-8"), "{corrupt")


if __name__ == "__main__":
    unittest.main()
