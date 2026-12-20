"""Unit and fault-injection tests for tools/session_supervisor.py."""

from __future__ import annotations

import json
import os
from pathlib import Path
import random
import subprocess
import sys
import tempfile
import unittest

TOOLS_DIR = Path(__file__).resolve().parent.parent
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import session_supervisor as ss  # noqa: E402


class FakeClock:
    def __init__(self, t: float = 1_795_836_000.0) -> None:
        self.t = float(t)

    def __call__(self) -> float:
        return self.t

    def advance(self, dt: float) -> float:
        self.t += float(dt)
        return self.t


class FakeRpc:
    def __init__(self, snap: dict) -> None:
        self.snap = dict(snap)
        self.calls = 0
        self.raise_err: Exception | None = None

    def get(self, endpoint: str) -> dict:
        self.calls += 1
        if self.raise_err is not None:
            raise self.raise_err
        return dict(self.snap)


def _snap(
    *,
    logged_in: bool = True,
    tick: int = 1000,
    tile: list[int] | None = None,
    in_combat: bool = False,
    bank_open: bool = False,
    dialogue_open: bool = False,
) -> dict:
    return {
        "logged_in": logged_in,
        "tick": tick,
        "player": {"tile": tile if tile is not None else [3200, 3200, 0]},
        "combat": {"in_combat": in_combat},
        "bank": {"open": bank_open},
        "dialogue": {"open": dialogue_open},
        "window": {"canvas_size": [765, 503]},
        "widgets": {"orbs": {"quick_prayer": [519, 80, 49, 26]} if logged_in else {}},
    }


class SessionSupervisorTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.state_path = self.root / "schedule_state.json"
        self.lock_path = self.root / "supervisor.lock"
        self.checkpoint_path = self.root / "CHECKPOINT.md"
        self.checkpoint_path.write_text("# initial\n", encoding="utf-8")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _cfg(self, *, dry_run: bool = False, require_ckpt: bool = True) -> ss.SupervisorConfig:
        return ss.SupervisorConfig(
            state_path=self.state_path,
            lock_path=self.lock_path,
            checkpoint_path=self.checkpoint_path,
            omp_sessions_dir=self.root / "omp-sessions",
            poll_interval_s=0.1,
            heartbeat_interval_s=30.0,
            require_checkpoint_flush=require_ckpt,
            dry_run=dry_run,
        )

    def test_five_block_renewal_distribution_targets_18h_of_24h(self) -> None:
        rng = random.Random(42)
        n_cycles = 2000
        total_play = 0.0
        total_break = 0.0
        for _ in range(n_cycles):
            for idx in range(5):
                p = ss.sample_play_duration_s(rng)
                b = ss.sample_break_duration_s(idx, rng)
                self.assertGreaterEqual(p, ss.PLAY_MIN_S)
                self.assertLessEqual(p, ss.PLAY_MAX_S)
                if idx < 4:
                    self.assertGreaterEqual(b, ss.SHORT_BREAK_MIN_S)
                    self.assertLessEqual(b, ss.SHORT_BREAK_MAX_S)
                else:
                    self.assertGreaterEqual(b, ss.LONG_BREAK_MIN_S)
                    self.assertLessEqual(b, ss.LONG_BREAK_MAX_S)
                total_play += p
                total_break += b
        duty = total_play / (total_play + total_break)
        self.assertAlmostEqual(duty, 0.75, delta=0.015)

    def test_lifetime_flock_prevents_dual_supervisors_and_atomic_write(self) -> None:
        fd = ss.acquire_supervisor_lock(self.lock_path)
        try:
            with self.assertRaises(BlockingIOError):
                ss.acquire_supervisor_lock(self.lock_path)
        finally:
            os.close(fd)

        # Re-acquirable after close + atomic state write leaves no tmp files
        fd2 = ss.acquire_supervisor_lock(self.lock_path)
        os.close(fd2)
        ss.write_schedule_state_atomic(self.state_path, {"version": 1, "state": "ACTIVE"})
        self.assertEqual(json.loads(self.state_path.read_text())["state"], "ACTIVE")
        leftovers = [p for p in self.root.iterdir() if ".tmp." in p.name]
        self.assertEqual(leftovers, [])

    def test_startup_logged_in_unknown_login_ts_enters_draining_immediately(self) -> None:
        clock = FakeClock(1_800_000_000.0)
        rpc = FakeRpc(_snap(logged_in=True, tick=100))
        sup = ss.SessionSupervisor(self._cfg(), rpc=rpc, clock=clock, is_player_running_fn=lambda: True)
        out = sup.step()
        self.assertEqual(out["state"], ss.STATE_DRAINING)
        self.assertEqual(out["reason"], "startup_unknown_login_ts")
        self.assertIsNone(out["login_ts"])
        self.assertAlmostEqual(out["drain_by_ts"], clock.t + ss.DRAIN_WINDOW_S, delta=1.0)

        # Restart with valid persisted ACTIVE + login_ts MUST preserve login_ts untouched!
        saved_login = clock.t - 3600.0
        ss.write_schedule_state_atomic(
            self.state_path,
            {
                "version": 1,
                "state": ss.STATE_ACTIVE,
                "heartbeat_ts": clock.t,
                "login_ts": saved_login,
                "drain_at_ts": saved_login + 12000.0,
                "drain_by_ts": None,
                "logout_by_ts": None,
                "wake_ts": None,
                "resume_by_ts": None,
                "block_index": 2,
                "block_idx": 2,
                "session_id": "sess-prev",
                "reason": "ok",
            },
        )
        sup2 = ss.SessionSupervisor(self._cfg(), rpc=rpc, clock=clock, is_player_running_fn=lambda: True)
        out2 = sup2.step()
        self.assertEqual(out2["state"], ss.STATE_ACTIVE)
        self.assertEqual(out2["login_ts"], saved_login)
        self.assertEqual(out2["block_index"], 2)

    def test_unexpected_logout_while_active_goes_to_waiting_for_human_never_resuming(self) -> None:
        clock = FakeClock(1_800_000_000.0)
        ss.write_schedule_state_atomic(
            self.state_path,
            {
                "version": 1,
                "state": ss.STATE_ACTIVE,
                "heartbeat_ts": clock.t,
                "login_ts": clock.t - 600.0,
                "drain_at_ts": clock.t + 10000.0,
                "drain_by_ts": None,
                "logout_by_ts": None,
                "wake_ts": None,
                "resume_by_ts": None,
                "block_index": 0,
                "block_idx": 0,
                "session_id": "sess-1",
                "reason": "ok",
            },
        )
        resumed = {"calls": 0}
        rpc = FakeRpc(_snap(logged_in=False, tick=100))
        sup = ss.SessionSupervisor(
            self._cfg(),
            rpc=rpc,
            clock=clock,
            resume_fn=lambda s, r: (resumed.__setitem__("calls", resumed["calls"] + 1) or {"ok": True}),
        )
        # First poll starts 15s world-hop debounce; continuous >=15s logout -> WAITING_FOR_HUMAN
        self.assertEqual(sup.step()["state"], ss.STATE_ACTIVE)
        clock.advance(ss.DEFAULT_ACTIVE_LOGOUT_DEBOUNCE_S)
        out = sup.step()
        self.assertEqual(out["state"], ss.STATE_WAITING_FOR_HUMAN)
        self.assertEqual(out["reason"], "unexpected_logout_while_active")
        self.assertEqual(resumed["calls"], 0)

        # Absorbing: subsequent steps stay WAITING_FOR_HUMAN even if restarted!
        clock.advance(600.0)
        sup2 = ss.SessionSupervisor(self._cfg(), rpc=rpc, clock=clock)
        self.assertEqual(sup2.step()["state"], ss.STATE_WAITING_FOR_HUMAN)

    def test_safe_logout_requires_8_safe_advancing_ticks_checkpoint_flush_and_2x_logged_out(self) -> None:
        clock = FakeClock(1_800_000_000.0)
        login_ts = clock.t - 12000.0
        ss.write_schedule_state_atomic(
            self.state_path,
            {
                "version": 1,
                "state": ss.STATE_ACTIVE,
                "heartbeat_ts": clock.t,
                "login_ts": login_ts,
                "drain_at_ts": clock.t - 1.0,
                "drain_by_ts": None,
                "logout_by_ts": None,
                "wake_ts": None,
                "resume_by_ts": None,
                "block_index": 0,
                "block_idx": 0,
                "session_id": "sess-1",
                "reason": "ok",
            },
        )
        player_alive = {"v": True}
        logout_calls = {"n": 0}
        rpc = FakeRpc(_snap(logged_in=True, tick=500, tile=[3200, 3200, 0]))

        def fake_logout(s, r):
            logout_calls["n"] += 1
            return {"ok": True}

        sup = ss.SessionSupervisor(
            self._cfg(),
            rpc=rpc,
            rng=random.Random(7),
            clock=clock,
            logout_fn=fake_logout,
            is_player_running_fn=lambda: player_alive["v"],
        )
        # Transition ACTIVE -> DRAINING, hard cap <= login_ts + 5h00m
        out = sup.step()
        self.assertEqual(out["state"], ss.STATE_DRAINING)
        self.assertLessEqual(out["drain_by_ts"], login_ts + ss.HARD_DRAIN_BY_CAP_S)

        # While omp still running -> no logout click
        for i in range(10):
            rpc.snap["tick"] = 501 + i
            sup.step()
        self.assertEqual(logout_calls["n"], 0)

        # omp stops, but CHECKPOINT.md not flushed yet (mtime < drain_started_ts) -> no logout click
        player_alive["v"] = False
        os.utime(self.checkpoint_path, (clock.t - 500, clock.t - 500))
        for i in range(10):
            rpc.snap["tick"] = 520 + i
            sup.step()
        self.assertEqual(logout_calls["n"], 0)

        # Flush CHECKPOINT.md now
        os.utime(self.checkpoint_path, (clock.t + 1, clock.t + 1))

        # Dungeon y>=6400 or in_combat resets safe tick counter!
        rpc.snap = _snap(logged_in=True, tick=600, tile=[2550, 9900, 0])
        sup.step()
        self.assertEqual(sup._safe_tick_count, 0)

        # 5 safe ticks, then combat at tick 606 resets to 0 AND arms the >=17-tick combat logout timer!
        for i in range(5):
            rpc.snap = _snap(logged_in=True, tick=601 + i, tile=[3200, 3200, 0])
            sup.step()
        self.assertEqual(sup._safe_tick_count, 5)
        rpc.snap = _snap(logged_in=True, tick=606, tile=[3200, 3200, 0], in_combat=True)
        sup.step()
        self.assertEqual(sup._safe_tick_count, 0)

        # Ticks 607..622 (< 17 ticks after tick 606 combat) stay blocked by combat logout timer!
        for t in range(607, 623):
            rpc.snap = _snap(logged_in=True, tick=t, tile=[3200, 3200, 0])
            sup.step()
        self.assertEqual(sup._safe_tick_count, 0)
        self.assertEqual(logout_calls["n"], 0)

        # Repeated same tick at 623 (>= 17 ticks clear) does NOT increment safe tick count past 1
        for _ in range(10):
            rpc.snap = _snap(logged_in=True, tick=623, tile=[3200, 3200, 0])
            sup.step()
        self.assertEqual(sup._safe_tick_count, 1)
        self.assertEqual(logout_calls["n"], 0)

        # 7 more advancing safe ticks (624..630) -> hits 8 -> clicks Logout ONCE!
        for i in range(7):
            rpc.snap = _snap(logged_in=True, tick=624 + i, tile=[3200, 3200, 0])
            sup.step()
        self.assertEqual(logout_calls["n"], 1)
        self.assertIsNotNone(sup.state["logout_by_ts"])
        self.assertEqual(sup.state["state"], ss.STATE_DRAINING)

        # Confirm logged_in=False on 1st read -> STILL DRAINING (needs x2!)
        rpc.snap = _snap(logged_in=False, tick=631)
        out1 = sup.step()
        self.assertEqual(out1["state"], ss.STATE_DRAINING)

        # Confirm logged_in=False on 2nd consecutive read -> ON_BREAK!
        out2 = sup.step()
        self.assertEqual(out2["state"], ss.STATE_ON_BREAK)
        self.assertIsNone(out2["login_ts"])
        self.assertEqual(out2["block_index"], 1)
        self.assertAlmostEqual(out2["resume_by_ts"] - out2["wake_ts"], ss.RESUME_WINDOW_S, delta=0.1)

    def test_resuming_single_attempt_and_fail_closed_mfa_and_human_ack(self) -> None:
        clock = FakeClock(1_800_000_000.0)
        wake_ts = clock.t + 1200.0
        ss.write_schedule_state_atomic(
            self.state_path,
            {
                "version": 1,
                "state": ss.STATE_ON_BREAK,
                "heartbeat_ts": clock.t,
                "login_ts": None,
                "drain_at_ts": None,
                "drain_by_ts": None,
                "logout_by_ts": None,
                "wake_ts": wake_ts,
                "resume_by_ts": wake_ts + ss.RESUME_WINDOW_S,
                "block_index": 3,
                "block_idx": 3,
                "session_id": "sess-prev",
                "reason": "safe_logout_confirmed",
            },
        )
        rpc = FakeRpc(_snap(logged_in=False, tick=700))
        attempts = {"n": 0}

        def mfa_fail(s, r):
            attempts["n"] += 1
            return {"ok": False, "reason": "login_screen_or_mfa_gate"}

        sup = ss.SessionSupervisor(self._cfg(), rpc=rpc, clock=clock, resume_fn=mfa_fail)
        # Advance to wake_ts -> enters RESUMING
        clock.t = wake_ts + 1.0
        out1 = sup.step()
        self.assertEqual(out1["state"], ss.STATE_RESUMING)
        self.assertEqual(out1["resume_by_ts"], wake_ts + ss.RESUME_WINDOW_S)

        # Single attempt fails MFA -> WAITING_FOR_HUMAN immediately, never retries
        out2 = sup.step()
        self.assertEqual(out2["state"], ss.STATE_WAITING_FOR_HUMAN)
        self.assertIn("login_screen_or_mfa_gate", out2["reason"])
        self.assertEqual(attempts["n"], 1)

        # Human --ack unlocks cleanly and successful single-attempt resume sets fresh login_ts
        ack_out = sup.ack_human_gate("bobby_verified")
        self.assertEqual(ack_out["state"], ss.STATE_ON_BREAK)

        spawned = []
        def ok_resume(s, r):
            rpc.snap = _snap(logged_in=True, tick=750)
            return {"ok": True, "reason": "reconnected"}

        sup_ok = ss.SessionSupervisor(
            ss.SupervisorConfig(
                state_path=self.state_path,
                lock_path=self.lock_path,
                checkpoint_path=self.checkpoint_path,
                omp_sessions_dir=self.root / "omp-sessions",
                player_cmd=["./pi-player", "quest", "--max-turns", "125"],
            ),
            rpc=rpc,
            rng=random.Random(11),
            clock=clock,
            resume_fn=ok_resume,
            spawn_player_fn=lambda cmd: spawned.append(cmd),
            is_player_running_fn=lambda: False,
        )
        self.assertEqual(sup_ok.step()["state"], ss.STATE_RESUMING)
        active = sup_ok.step()
        self.assertEqual(active["state"], ss.STATE_ACTIVE)
        self.assertIsNotNone(active["login_ts"])
        self.assertLessEqual(active["drain_at_ts"], active["login_ts"] + ss.HARD_DRAIN_AT_CAP_S)
        self.assertEqual(len(spawned), 1)
        self.assertNotIn("--auto-rotate", spawned[0])

    def test_hard_5h_cap_and_unexpected_login_during_break_escalate_to_human(self) -> None:
        clock = FakeClock(1_800_000_000.0)
        login_ts = clock.t - ss.HARD_DRAIN_BY_CAP_S - 1.0
        ss.write_schedule_state_atomic(
            self.state_path,
            {
                "version": 1,
                "state": ss.STATE_DRAINING,
                "heartbeat_ts": clock.t,
                "login_ts": login_ts,
                "drain_at_ts": login_ts + 14000.0,
                "drain_by_ts": login_ts + ss.HARD_DRAIN_BY_CAP_S,
                "logout_by_ts": None,
                "wake_ts": None,
                "resume_by_ts": None,
                "block_index": 1,
                "block_idx": 1,
                "session_id": "sess-old",
                "reason": "play_block_complete",
            },
        )
        rpc = FakeRpc(_snap(logged_in=True, tick=900, tile=[2550, 9900, 0], in_combat=True))
        sup = ss.SessionSupervisor(self._cfg(), rpc=rpc, clock=clock, is_player_running_fn=lambda: True)
        out = sup.step()
        self.assertEqual(out["state"], ss.STATE_WAITING_FOR_HUMAN)
        self.assertEqual(out["reason"], "hard_5h_cap_exceeded")

        # Unexpected login during ON_BREAK -> WAITING_FOR_HUMAN
        ss.write_schedule_state_atomic(
            self.state_path,
            {
                "version": 1,
                "state": ss.STATE_ON_BREAK,
                "heartbeat_ts": clock.t,
                "login_ts": None,
                "drain_at_ts": None,
                "drain_by_ts": None,
                "logout_by_ts": None,
                "wake_ts": clock.t + 1800.0,
                "resume_by_ts": clock.t + 1980.0,
                "block_index": 2,
                "block_idx": 2,
                "session_id": "sess-old",
                "reason": "safe_logout_confirmed",
            },
        )
        sup_brk = ss.SessionSupervisor(self._cfg(), rpc=rpc, clock=clock)
        out_brk = sup_brk.step()
        self.assertEqual(out_brk["state"], ss.STATE_WAITING_FOR_HUMAN)
        self.assertEqual(out_brk["reason"], "unexpected_login_during_break")

    def test_dry_run_once_never_writes_state_file_and_plist_template_is_valid_xml(self) -> None:
        clock = FakeClock(1_800_000_000.0)
        rpc = FakeRpc(_snap(logged_in=True, tick=100))
        sup = ss.SessionSupervisor(self._cfg(dry_run=True), rpc=rpc, clock=clock)
        out = sup.step()
        self.assertEqual(out["state"], ss.STATE_DRAINING)
        self.assertFalse(self.state_path.exists())

        # Validate launchd plist template exists and parses cleanly via plistlib
        import plistlib

        plist_path = TOOLS_DIR / "com.smoky.osrs-session-supervisor.plist.example"
        self.assertTrue(plist_path.is_file())
        parsed = plistlib.loads(plist_path.read_bytes())
        self.assertEqual(parsed["Label"], "com.smoky.osrs-session-supervisor")
        self.assertTrue(parsed["RunAtLoad"])
        argv_str = " ".join(parsed["ProgramArguments"])
        self.assertIn("session_supervisor.py", argv_str)
        self.assertIn("--player-cmd", argv_str)
        self.assertIn("launch_roadmap_chunk.sh", argv_str)

    def test_external_omp_detection_adopts_running_session_and_spawn_grace(self) -> None:
        from unittest import mock

        clock = FakeClock(1_800_000_000.0)
        ss.write_schedule_state_atomic(
            self.state_path,
            {
                "version": 1,
                "state": ss.STATE_ACTIVE,
                "heartbeat_ts": clock.t,
                "login_ts": clock.t - 600.0,
                "drain_at_ts": clock.t + 10000.0,
                "drain_by_ts": None,
                "logout_by_ts": None,
                "wake_ts": None,
                "resume_by_ts": None,
                "block_index": 0,
                "block_idx": 0,
                "session_id": "sess-ext",
                "reason": "ok",
            },
        )
        rpc = FakeRpc(_snap(logged_in=True, tick=100))
        spawned: list[list[str]] = []
        cfg = ss.SupervisorConfig(
            state_path=self.state_path,
            lock_path=self.lock_path,
            checkpoint_path=self.checkpoint_path,
            omp_sessions_dir=self.root / "omp-sessions",
            player_cmd=["/bin/echo", "chunk"],
        )
        sup = ss.SessionSupervisor(cfg, rpc=rpc, clock=clock, spawn_player_fn=lambda c: spawned.append(c))

        # External omp already running -> adopt it, NEVER double-spawn!
        with mock.patch.object(ss, "detect_external_omp_running", return_value=True):
            sup.step()
            self.assertEqual(len(spawned), 0)

        # External omp exits -> spawns once, then grace period blocks immediate re-spawn
        with mock.patch.object(ss, "detect_external_omp_running", return_value=False):
            sup.step()
            self.assertEqual(len(spawned), 1)
            clock.advance(5.0)
            sup.step()
            self.assertEqual(len(spawned), 1)
            clock.advance(ss.SPAWN_GRACE_S + 1.0)
            sup.step()
            self.assertEqual(len(spawned), 2)

    def test_pi_player_ts_draining_directive_and_chunk_launcher(self) -> None:
        launcher = TOOLS_DIR / "launch_roadmap_chunk.sh"
        self.assertTrue(launcher.is_file())
        self.assertTrue(os.access(launcher, os.X_OK))
        launcher_text = launcher.read_text(encoding="utf-8")
        self.assertNotIn("--auto-rotate", launcher_text.split("./pi-player", 1)[1])
        self.assertIn("osrs-player-live", launcher_text)
        res_zsh = subprocess.run(["zsh", "-n", str(launcher)], capture_output=True, text=True)
        self.assertEqual(res_zsh.returncode, 0, res_zsh.stderr)

        # Verify pi-player.ts readSupervisorDrainDirective handles DRAINING/ACTIVE/missing/corrupt
        ts_path = TOOLS_DIR / "pi-player.ts"
        draining_file = self.root / "drain.json"
        active_file = self.root / "active.json"
        corrupt_file = self.root / "corrupt.json"
        missing_file = self.root / "missing.json"
        draining_file.write_text(json.dumps({"state": "DRAINING"}), encoding="utf-8")
        active_file.write_text(json.dumps({"state": "ACTIVE"}), encoding="utf-8")
        corrupt_file.write_text("{bad json", encoding="utf-8")
        js = (
            f"import {{readSupervisorDrainDirective, SUPERVISOR_DRAINING_DIRECTIVE}} from {json.dumps(ts_path.as_uri())};"
            f"const out = {{"
            f"drain: readSupervisorDrainDirective({json.dumps(str(draining_file))}),"
            f"active: readSupervisorDrainDirective({json.dumps(str(active_file))}),"
            f"corrupt: readSupervisorDrainDirective({json.dumps(str(corrupt_file))}),"
            f"missing: readSupervisorDrainDirective({json.dumps(str(missing_file))}),"
            f"expected: SUPERVISOR_DRAINING_DIRECTIVE"
            f"}}; console.log(JSON.stringify(out));"
        )
        res_node = subprocess.run(["node", "--input-type=module", "-e", js], capture_output=True, text=True, check=True)
        parsed = json.loads(res_node.stdout)
        self.assertEqual(parsed["drain"], parsed["expected"])
        self.assertIn("[SUPERVISOR: DRAINING FOR SCHEDULED BREAK", parsed["drain"])
        self.assertEqual(parsed["active"], "")
        self.assertEqual(parsed["corrupt"], "")
        self.assertEqual(parsed["missing"], "")

    def test_omp_stall_and_goal_paused_watchdog_and_pi_player_goal_paused_exit(self) -> None:
        clock = FakeClock(1_800_000_000.0)
        sessions_dir = self.root / "omp-sessions"
        sessions_dir.mkdir(parents=True, exist_ok=True)
        sess_file = sessions_dir / "2026-11-28T03-00-00-000Z_test.jsonl"

        def _seed_active():
            ss.write_schedule_state_atomic(
                self.state_path,
                {
                    "version": 1,
                    "state": ss.STATE_ACTIVE,
                    "heartbeat_ts": clock.t,
                    "login_ts": clock.t - 600.0,
                    "drain_at_ts": clock.t + 10000.0,
                    "drain_by_ts": None,
                    "logout_by_ts": None,
                    "wake_ts": None,
                    "resume_by_ts": None,
                    "block_index": 0,
                    "block_idx": 0,
                    "session_id": "sess-wd",
                    "reason": "ok",
                },
            )

        # 1. Fresh active JSONL -> stays ACTIVE
        sess_file.write_text(
            json.dumps({"id": "r1", "ts": clock.t - 10.0, "type": "message", "message": {"role": "assistant", "content": [{"type": "text", "text": "walking"}]}}) + "\n",
            encoding="utf-8",
        )
        os.utime(sess_file, (clock.t - 10.0, clock.t - 10.0))
        _seed_active()
        rpc = FakeRpc(_snap(logged_in=True, tick=200))
        sup = ss.SessionSupervisor(self._cfg(), rpc=rpc, clock=clock, is_player_running_fn=lambda: True)
        self.assertEqual(sup.step()["state"], ss.STATE_ACTIVE)

        # 2. Charter v13.10: appended goal_paused record aged >= 15s -> single-commit fenced WAITING_FOR_HUMAN(goal_paused)
        with sess_file.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"id": "r2", "ts": clock.t - 20.0, "type": "mode_change", "mode": "goal_paused"}) + "\n")
        out_pause = sup.step()
        self.assertEqual(out_pause["state"], ss.STATE_WAITING_FOR_HUMAN)
        self.assertEqual(out_pause["reason"], "goal_paused")
        self.assertTrue(out_pause["dispatch_fenced"])

        # 3. Charter v13.10: 200s idle sets stall_suspect=True while staying ACTIVE; 360s idle trips WAITING_FOR_HUMAN(omp_jsonl_stale_*)
        sess_file2 = sessions_dir / "2026-11-28T04-00-00-000Z_test2.jsonl"
        sess_file2.write_text(
            json.dumps({"id": "s1", "ts": clock.t, "type": "message", "message": {"role": "assistant", "content": [{"type": "text", "text": "walking"}]}}) + "\n",
            encoding="utf-8",
        )
        _seed_active()
        sup_stale = ss.SessionSupervisor(self._cfg(), rpc=rpc, clock=clock, is_player_running_fn=lambda: True)
        self.assertEqual(sup_stale.step()["state"], ss.STATE_ACTIVE)
        clock.advance(200.0)
        out_suspect = sup_stale.step()
        self.assertEqual(out_suspect["state"], ss.STATE_ACTIVE)
        self.assertTrue(out_suspect["stall_suspect"])
        clock.advance(165.0)
        out_stale = sup_stale.step()
        self.assertEqual(out_stale["state"], ss.STATE_WAITING_FOR_HUMAN)
        self.assertIn("omp_jsonl_stale_", out_stale["reason"])

        # 4. Verify pi-player.ts handleTurnEnd exits cleanly on goalPaused=true AND raises fast-step timeout to 90s
        ts_path = TOOLS_DIR / "pi-player.ts"
        self.assertIn("args[0] === 'fast-step' ? 90000 : 30000", ts_path.read_text(encoding="utf-8"))
        js = (
            f"import {{createTurnTracker, handleTurnEnd, GOAL_PAUSED_EXIT_CODE}} from {json.dumps(ts_path.as_uri())};"
            "const tracker = createTurnTracker();"
            "let shut = 0; let exitCode = null;"
            "const res = await handleTurnEnd(tracker, {shutdown: () => { shut += 1; }}, {goalPaused: true, shutdownTimeoutMs: 0, exitFn: c => { exitCode = c; }});"
            "const res2 = await handleTurnEnd(tracker, {}, {goalPaused: true, exitFn: c => { exitCode = c; }});"
            "console.log(JSON.stringify({res, res2, shut, exitCode, code: GOAL_PAUSED_EXIT_CODE}));"
        )
        res_node = subprocess.run(["node", "--input-type=module", "-e", js], capture_output=True, text=True, check=True)
        parsed = json.loads(res_node.stdout)
        self.assertEqual(parsed["res"]["action"], "goal_paused_exit")
        self.assertEqual(parsed["shut"], 1)
        self.assertEqual(parsed["res2"]["action"], "goal_paused_exit")
        self.assertEqual(parsed["exitCode"], parsed["code"])
        self.assertEqual(parsed["code"], 76)

    def test_opportunistic_milestone_break_enters_draining_within_45m_window(self) -> None:
        clock = FakeClock(1_800_000_000.0)
        ss.write_schedule_state_atomic(
            self.state_path,
            {
                "version": 1,
                "state": ss.STATE_ACTIVE,
                "heartbeat_ts": clock.t,
                "login_ts": clock.t - 10800.0,
                "drain_at_ts": clock.t + 1800.0,  # 30m remaining <= 45m window
                "drain_by_ts": None,
                "logout_by_ts": None,
                "wake_ts": None,
                "resume_by_ts": None,
                "block_index": 0,
                "block_idx": 0,
                "session_id": "sess-ms1",
                "reason": "ok",
            },
        )
        running = {"v": True}
        spawned: list[list[str]] = []
        rpc = FakeRpc(_snap(logged_in=True, tick=300))
        cfg = ss.SupervisorConfig(
            state_path=self.state_path,
            lock_path=self.lock_path,
            checkpoint_path=self.checkpoint_path,
            omp_sessions_dir=self.root / "omp-sessions",
            milestone_break_window_s=2700.0,
            player_cmd=["/bin/echo", "next-chunk"],
        )
        sup = ss.SessionSupervisor(
            cfg,
            rpc=rpc,
            clock=clock,
            is_player_running_fn=lambda: running["v"],
            spawn_player_fn=lambda c: spawned.append(c),
        )
        # Tick 1: chunk running -> stays ACTIVE
        self.assertEqual(sup.step()["state"], ss.STATE_ACTIVE)
        self.assertEqual(len(spawned), 0)

        # Tick 2: chunk exits cleanly with 30m left -> opportunistic DRAINING, NO new chunk spawned!
        running["v"] = False
        clock.advance(5.0)
        out = sup.step()
        self.assertEqual(out["state"], ss.STATE_DRAINING)
        self.assertEqual(out["reason"], "opportunistic_milestone_break")
        self.assertEqual(len(spawned), 0)

    def test_opportunistic_milestone_break_spawns_next_chunk_when_over_45m_left(self) -> None:
        clock = FakeClock(1_800_000_000.0)
        ss.write_schedule_state_atomic(
            self.state_path,
            {
                "version": 1,
                "state": ss.STATE_ACTIVE,
                "heartbeat_ts": clock.t,
                "login_ts": clock.t - 3600.0,
                "drain_at_ts": clock.t + 5400.0,  # 90m remaining > 45m window
                "drain_by_ts": None,
                "logout_by_ts": None,
                "wake_ts": None,
                "resume_by_ts": None,
                "block_index": 0,
                "block_idx": 0,
                "session_id": "sess-ms2",
                "reason": "ok",
            },
        )
        running = {"v": True}
        spawned: list[list[str]] = []
        rpc = FakeRpc(_snap(logged_in=True, tick=350))
        cfg = ss.SupervisorConfig(
            state_path=self.state_path,
            lock_path=self.lock_path,
            checkpoint_path=self.checkpoint_path,
            omp_sessions_dir=self.root / "omp-sessions",
            milestone_break_window_s=2700.0,
            player_cmd=["/bin/echo", "next-chunk"],
        )
        sup = ss.SessionSupervisor(
            cfg,
            rpc=rpc,
            clock=clock,
            is_player_running_fn=lambda: running["v"],
            spawn_player_fn=lambda c: spawned.append(c),
        )
        self.assertEqual(sup.step()["state"], ss.STATE_ACTIVE)
        running["v"] = False
        clock.advance(5.0)
        out = sup.step()
        self.assertEqual(out["state"], ss.STATE_ACTIVE)
        self.assertEqual(len(spawned), 1)

    def test_world_hop_2s_blip_stays_active_and_real_logout_15s_waits_for_human(self) -> None:
        clock = FakeClock(1_800_000_000.0)
        ss.write_schedule_state_atomic(
            self.state_path,
            {
                "version": 1,
                "state": ss.STATE_ACTIVE,
                "heartbeat_ts": clock.t,
                "login_ts": clock.t - 1000.0,
                "drain_at_ts": clock.t + 10000.0,
                "drain_by_ts": None,
                "logout_by_ts": None,
                "wake_ts": None,
                "resume_by_ts": None,
                "block_index": 0,
                "block_idx": 0,
                "session_id": "sess-hop",
                "reason": "ok",
            },
        )
        rpc = FakeRpc(_snap(logged_in=True, tick=400))
        sup = ss.SessionSupervisor(self._cfg(), rpc=rpc, clock=clock, is_player_running_fn=lambda: True)
        self.assertEqual(sup.step()["state"], ss.STATE_ACTIVE)

        # W321 -> W330 world-hop: 2s logged_in=False blip -> stays ACTIVE, resets when logged_in=True returns!
        rpc.snap = _snap(logged_in=False, tick=401)
        self.assertEqual(sup.step()["state"], ss.STATE_ACTIVE)
        clock.advance(2.0)
        self.assertEqual(sup.step()["state"], ss.STATE_ACTIVE)
        rpc.snap = _snap(logged_in=True, tick=405)
        clock.advance(2.0)
        self.assertEqual(sup.step()["state"], ss.STATE_ACTIVE)
        self.assertIsNone(sup._active_logged_out_since)

        # Real disconnect: continuous >=15s logged_in=False -> WAITING_FOR_HUMAN
        rpc.snap = _snap(logged_in=False, tick=406)
        self.assertEqual(sup.step()["state"], ss.STATE_ACTIVE)
        clock.advance(10.0)
        self.assertEqual(sup.step()["state"], ss.STATE_ACTIVE)
        clock.advance(6.0)
        out = sup.step()
        self.assertEqual(out["state"], ss.STATE_WAITING_FOR_HUMAN)
        self.assertEqual(out["reason"], "unexpected_logout_while_active")

    def test_reactive_jagex_relaunch_recovers_expired_token_and_fails_closed_on_login(self) -> None:
        clock = FakeClock(1_800_000_000.0)
        wake_ts = clock.t + 60.0
        ss.write_schedule_state_atomic(
            self.state_path,
            {
                "version": 1,
                "state": ss.STATE_ON_BREAK,
                "heartbeat_ts": clock.t,
                "login_ts": None,
                "drain_at_ts": None,
                "drain_by_ts": None,
                "logout_by_ts": None,
                "wake_ts": wake_ts,
                "resume_by_ts": wake_ts + ss.RESUME_WINDOW_S,
                "block_index": 2,
                "block_idx": 2,
                "session_id": "sess-prev",
                "reason": "safe_logout_confirmed",
            },
        )
        rpc = FakeRpc(_snap(logged_in=False, tick=800))
        calls = {"resume": 0, "relaunch": 0}

        def resume_then_ok(s, r):
            calls["resume"] += 1
            if calls["resume"] == 1:
                return {"ok": False, "reason": "login_screen_or_mfa_gate"}
            rpc.snap = _snap(logged_in=True, tick=810)
            return {"ok": True, "reason": "reconnected"}

        def ok_relaunch(r):
            calls["relaunch"] += 1
            return {"ok": True, "reason": "jagex_launcher_relaunched", "snap": _snap(logged_in=False, tick=805)}

        sup = ss.SessionSupervisor(
            self._cfg(),
            rpc=rpc,
            clock=clock,
            resume_fn=resume_then_ok,
            relaunch_fn=ok_relaunch,
            is_player_running_fn=lambda: False,
        )
        clock.t = wake_ts + 1.0
        self.assertEqual(sup.step()["state"], ss.STATE_RESUMING)
        active = sup.step()
        self.assertEqual(active["state"], ss.STATE_ACTIVE)
        self.assertEqual(active["reason"], "resumed_after_jagex_relaunch")
        self.assertEqual(calls, {"resume": 2, "relaunch": 1})

        # Fail-closed when Jagex Launcher itself is signed out (LOGIN / MFA screen)
        ss.write_schedule_state_atomic(
            self.state_path,
            {
                "version": 1,
                "state": ss.STATE_ON_BREAK,
                "heartbeat_ts": clock.t,
                "login_ts": None,
                "drain_at_ts": None,
                "drain_by_ts": None,
                "logout_by_ts": None,
                "wake_ts": clock.t,
                "resume_by_ts": clock.t + ss.RESUME_WINDOW_S,
                "block_index": 3,
                "block_idx": 3,
                "session_id": "sess-prev2",
                "reason": "safe_logout_confirmed",
            },
        )
        rpc2 = FakeRpc(_snap(logged_in=False, tick=900))
        fail_calls = {"resume": 0, "relaunch": 0}

        def always_401(s, r):
            fail_calls["resume"] += 1
            return {"ok": False, "reason": "login_screen_or_mfa_gate"}

        def signed_out_launcher(r):
            fail_calls["relaunch"] += 1
            return {"ok": False, "reason": "jagex_launcher_login_or_not_ready"}

        sup2 = ss.SessionSupervisor(
            self._cfg(),
            rpc=rpc2,
            clock=clock,
            resume_fn=always_401,
            relaunch_fn=signed_out_launcher,
        )
        self.assertEqual(sup2.step()["state"], ss.STATE_RESUMING)
        gated = sup2.step()
        self.assertEqual(gated["state"], ss.STATE_WAITING_FOR_HUMAN)
        self.assertEqual(gated["reason"], "relaunch_failed:jagex_launcher_login_or_not_ready")
        self.assertEqual(fail_calls, {"resume": 1, "relaunch": 1})

    def test_draining_stops_lingering_player_only_after_logged_out_confirmed_and_enters_break(self) -> None:
        clock = FakeClock(2_000_000.0)
        ss.write_schedule_state_atomic(
            self.state_path,
            {
                "version": 1,
                "state": ss.STATE_DRAINING,
                "heartbeat_ts": clock.t,
                "login_ts": clock.t - 13_000.0,
                "drain_at_ts": clock.t - 60.0,
                "drain_by_ts": clock.t + 1740.0,
                "block_index": 2,
                "block_idx": 2,
                "session_id": "sess-drain-test",
                "reason": "play_block_complete",
            },
        )
        player_alive = [True]
        stop_calls = [0]

        def stop_player() -> None:
            stop_calls[0] += 1
            player_alive[0] = False

        # While still logged_in=True, supervisor MUST NEVER kill the player process.
        rpc = FakeRpc(_snap(logged_in=True, tick=100))
        sup = ss.SessionSupervisor(
            self._cfg(),
            rpc=rpc,
            clock=clock,
            is_player_running_fn=lambda: player_alive[0],
            stop_player_fn=stop_player,
        )
        st1 = sup.step()
        self.assertEqual(st1["state"], ss.STATE_DRAINING)
        self.assertEqual(stop_calls[0], 0)
        self.assertTrue(player_alive[0])

        # Once logged_in=False x2 is confirmed, supervisor gracefully stops lingering idle player
        # and transitions cleanly into ON_BREAK (instead of stalling to hard_5h_cap_exceeded).
        rpc.snap = _snap(logged_in=False, tick=105)
        clock.advance(2.0)
        self.assertEqual(sup.step()["state"], ss.STATE_DRAINING)
        self.assertEqual(stop_calls[0], 0)  # 1st logged_out read (< logout_confirm_reads=2)

        clock.advance(2.0)
        self.assertEqual(sup.step()["state"], ss.STATE_DRAINING)
        self.assertEqual(stop_calls[0], 1)  # 2nd logged_out read triggers graceful stop
        self.assertFalse(player_alive[0])

        clock.advance(2.0)
        st_break = sup.step()
        self.assertEqual(st_break["state"], ss.STATE_ON_BREAK)
        self.assertEqual(st_break["reason"], "safe_logout_confirmed")
        self.assertIsNotNone(st_break["wake_ts"])

    def test_enter_active_stamps_no_drain_resume_banner_before_spawning_player(self) -> None:
        clock = FakeClock(2_100_000.0)
        self.checkpoint_path.write_text(
            "<!-- AUTO_LIVE_STATE_BEGIN -->\n"
            "> **Live Auto-Checkpoint (old)**: `Varrock`\n"
            "<!-- AUTO_LIVE_STATE_END -->\n\n"
            "# LIVE HANDOFF (old)\nSUPERVISOR DRAINING scheduled break: exit now.\n",
            encoding="utf-8",
        )
        ss.write_schedule_state_atomic(
            self.state_path,
            {
                "version": 1,
                "state": ss.STATE_RESUMING,
                "heartbeat_ts": clock.t,
                "login_ts": None,
                "drain_at_ts": None,
                "drain_by_ts": None,
                "logout_by_ts": None,
                "wake_ts": clock.t - 5.0,
                "resume_by_ts": clock.t + 120.0,
                "block_index": 0,
                "block_idx": 0,
                "session_id": "sess-prev",
                "reason": "waking_from_break",
            },
        )
        seen_checkpoint_at_spawn: list[str] = []

        def fake_spawn(_cmd: list[str]) -> None:
            seen_checkpoint_at_spawn.append(self.checkpoint_path.read_text(encoding="utf-8"))

        cfg = self._cfg()
        cfg.player_cmd = ["/bin/true"]
        rpc = FakeRpc(_snap(logged_in=True, tick=500))
        sup = ss.SessionSupervisor(
            cfg,
            rpc=rpc,
            clock=clock,
            spawn_player_fn=fake_spawn,
            is_player_running_fn=lambda: False,
        )
        st = sup.step()
        self.assertEqual(st["state"], ss.STATE_ACTIVE)
        self.assertEqual(len(seen_checkpoint_at_spawn), 1)
        body = seen_checkpoint_at_spawn[0]
        self.assertIn("ACTIVE SESSION RESUMED", body)
        self.assertIn("NO DRAIN", body)
        self.assertNotIn("Live Auto-Checkpoint (old)", body)
        # Original handoff notes are preserved below the banner
        self.assertIn("# LIVE HANDOFF (old)", body)

    def test_auto_recover_system_update_backoff_relaunch_and_resume(self) -> None:
        clock = FakeClock(2_200_000.0)
        ss.write_schedule_state_atomic(
            self.state_path,
            {
                "version": 1,
                "state": ss.STATE_ACTIVE,
                "heartbeat_ts": clock.t,
                "login_ts": clock.t - 600.0,
                "drain_at_ts": clock.t + 10000.0,
                "drain_by_ts": None,
                "logout_by_ts": None,
                "wake_ts": None,
                "resume_by_ts": None,
                "block_index": 3,
                "block_idx": 3,
                "session_id": "sess-upd",
                "reason": "ok",
            },
        )
        snap_active = _snap(logged_in=True, tick=100)
        snap_active["recent_chat"] = [{"text": "System update in: 0:30"}]
        rpc = FakeRpc(snap_active)
        stopped = {"n": 0}
        relaunches = {"n": 0}
        resumes = {"n": 0}
        spawns = {"n": 0}

        def fake_relaunch(_r):
            relaunches["n"] += 1
            return {"ok": True, "reason": "jagex_launcher_relaunched", "snap": _snap(logged_in=False, tick=101)}

        def fake_resume(_s, _r):
            resumes["n"] += 1
            if resumes["n"] == 1:
                return {"ok": False, "reason": "login_screen_or_mfa_gate"}
            rpc.snap = _snap(logged_in=True, tick=105)
            return {"ok": True, "reason": "reconnected"}

        cfg = self._cfg()
        cfg.auto_recover_outages = True
        cfg.player_cmd = ["/bin/true"]
        sup = ss.SessionSupervisor(
            cfg,
            rpc=rpc,
            clock=clock,
            resume_fn=fake_resume,
            relaunch_fn=fake_relaunch,
            stop_player_fn=lambda: stopped.__setitem__("n", stopped["n"] + 1),
            spawn_player_fn=lambda _c: spawns.__setitem__("n", spawns["n"] + 1),
            is_player_running_fn=lambda: False,
        )
        # Observe live system update warning, then game logs out for >=15s
        self.assertEqual(sup.step()["state"], ss.STATE_ACTIVE)
        spawns["n"] = 0
        rpc.snap = _snap(logged_in=False, tick=101)
        self.assertEqual(sup.step()["state"], ss.STATE_ACTIVE)
        clock.advance(ss.DEFAULT_ACTIVE_LOGOUT_DEBOUNCE_S)
        rec = sup.step()
        self.assertEqual(rec["state"], ss.STATE_RECOVERING)
        self.assertEqual(rec["recovery_cause"], "system_update")
        self.assertEqual(stopped["n"], 1)
        self.assertAlmostEqual(rec["next_recovery_ts"] - clock.t, 180.0, delta=0.5)

        # Wait 180s -> Attempt 1 relaunches post-update RuneLite, worlds still booting -> backoff 180s
        clock.advance(180.0)
        rec1 = sup.step()
        self.assertEqual(rec1["state"], ss.STATE_RECOVERING)
        self.assertEqual(rec1["recovery_attempt"], 1)
        self.assertEqual(relaunches["n"], 1)
        self.assertEqual(resumes["n"], 1)

        # Wait next backoff -> Attempt 2 succeeds -> ACTIVE + spawns player!
        clock.advance(180.0)
        active = sup.step()
        self.assertEqual(active["state"], ss.STATE_ACTIVE)
        self.assertEqual(active["reason"], "recovered_system_update_attempt_2")
        self.assertEqual(relaunches["n"], 2)
        self.assertEqual(resumes["n"], 2)
        self.assertEqual(spawns["n"], 1)

    def test_auto_recover_rpc_dead_and_fail_closed_hard_gate_with_alert(self) -> None:
        clock = FakeClock(2_300_000.0)
        ss.write_schedule_state_atomic(
            self.state_path,
            {
                "version": 1,
                "state": ss.STATE_ACTIVE,
                "heartbeat_ts": clock.t,
                "login_ts": clock.t - 500.0,
                "drain_at_ts": clock.t + 10000.0,
                "drain_by_ts": None,
                "logout_by_ts": None,
                "wake_ts": None,
                "resume_by_ts": None,
                "block_index": 1,
                "block_idx": 1,
                "session_id": "sess-rpc",
                "reason": "ok",
            },
        )
        rpc = FakeRpc(_snap(logged_in=True, tick=200))
        alerts: list[dict[str, object]] = []
        cfg = self._cfg()
        cfg.auto_recover_outages = True
        sup = ss.SessionSupervisor(
            cfg,
            rpc=rpc,
            clock=clock,
            relaunch_fn=lambda _r: {"ok": False, "reason": "jagex_launcher_login_or_not_ready"},
            stop_player_fn=lambda: None,
            human_gate_alert_fn=alerts.append,
        )
        self.assertEqual(sup.step()["state"], ss.STATE_ACTIVE)

        # Simulate hung/dead RuneLite RPC for >= 60s -> enters RECOVERING (cause=rpc_dead)
        rpc.raise_err = OSError("Connection refused")
        self.assertEqual(sup.step()["state"], ss.STATE_ACTIVE)
        clock.advance(ss.DEFAULT_RPC_DEAD_THRESHOLD_S)
        rec = sup.step()
        self.assertEqual(rec["state"], ss.STATE_RECOVERING)
        self.assertEqual(rec["recovery_cause"], "rpc_dead")

        # On retry, Jagex Launcher is signed out -> IMMEDIATE fail-closed WAITING_FOR_HUMAN + alert!
        clock.advance(ss.DEFAULT_RECOVERY_TRANSIENT_INITIAL_S)
        gated = sup.step()
        self.assertEqual(gated["state"], ss.STATE_WAITING_FOR_HUMAN)
        self.assertIn("jagex_launcher_login_or_not_ready", gated["reason"])
        self.assertEqual(len(alerts), 1)
        alert_log = self.state_path.with_name("recovery_alerts.jsonl")
        self.assertTrue(alert_log.is_file())
        self.assertIn("jagex_launcher_login_or_not_ready", alert_log.read_text(encoding="utf-8"))

    def test_auto_recover_hourly_circuit_breaker_and_ack_assume_fresh_login(self) -> None:
        clock = FakeClock(2_400_000.0)
        ss.write_schedule_state_atomic(
            self.state_path,
            {
                "version": 1,
                "state": ss.STATE_ACTIVE,
                "heartbeat_ts": clock.t,
                "login_ts": clock.t - 300.0,
                "drain_at_ts": clock.t + 10000.0,
                "drain_by_ts": None,
                "logout_by_ts": None,
                "wake_ts": None,
                "resume_by_ts": None,
                "block_index": 2,
                "block_idx": 2,
                "recent_recovery_ts": [clock.t - 1200.0, clock.t - 600.0, clock.t - 100.0],
                "session_id": "sess-loop",
                "reason": "ok",
            },
        )
        rpc = FakeRpc(_snap(logged_in=False, tick=300))
        cfg = self._cfg()
        cfg.auto_recover_outages = True
        sup = ss.SessionSupervisor(cfg, rpc=rpc, clock=clock, stop_player_fn=lambda: None)
        self.assertEqual(sup.step()["state"], ss.STATE_ACTIVE)
        clock.advance(ss.DEFAULT_ACTIVE_LOGOUT_DEBOUNCE_S)
        gated = sup.step()
        self.assertEqual(gated["state"], ss.STATE_WAITING_FOR_HUMAN)
        self.assertIn("recovery_loop_cap_3_per_hour", gated["reason"])

        # Manual peek: human is logged in -> --ack --assume-fresh-login goes straight to ACTIVE!
        rpc.snap = _snap(logged_in=True, tick=310)
        out_fresh = sup.ack_human_gate(reason="peek_done", assume_fresh_login=True)
        self.assertEqual(out_fresh["state"], ss.STATE_ACTIVE)
        self.assertEqual(out_fresh["reason"], "peek_done_fresh_login_active")
        self.assertIsNotNone(out_fresh["login_ts"])

        # Charter v13.10 Rule 7: --ack while already ACTIVE is rejected cleanly.
        out_rejected = sup.ack_human_gate(reason="default_ack", assume_fresh_login=False)
        self.assertEqual(out_rejected["state"], ss.STATE_ACTIVE)
        self.assertEqual(out_rejected["ack_status"], "rejected")

        # Re-enter WAITING_FOR_HUMAN -> plain --ack without --assume-fresh-login fails closed into DRAINING.
        sup._transition_human_gate(clock.t, "manual_pause")
        out_default = sup.ack_human_gate(reason="default_ack", assume_fresh_login=False)
        self.assertEqual(out_default["state"], ss.STATE_DRAINING)

    def test_jagex_update_modal_png_detector_and_fail_closed_discrimination(self) -> None:
        import struct
        import zlib

        def _make_png(w: int, h: int, fn) -> bytes:
            raw = bytearray()
            for y in range(h):
                raw.append(0)
                for x in range(w):
                    r, g, b = fn(x, y, w, h)
                    raw.extend((r, g, b))

            def _chunk(ctype: bytes, data: bytes) -> bytes:
                crc = zlib.crc32(ctype + data) & 0xFFFFFFFF
                return struct.pack(">I", len(data)) + ctype + data + struct.pack(">I", crc)

            ihdr = struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)
            return b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", zlib.compress(bytes(raw))) + _chunk(b"IEND", b"")

        # 1. Update modal: dark backdrop + centered gold [Apply & restart] button
        def _update_px(x: int, y: int, w: int, h: int) -> tuple[int, int, int]:
            if 0.41 * w <= x <= 0.59 * w and 0.58 * h <= y <= 0.66 * h:
                return (255, 219, 137)
            return (26, 26, 26)

        update_png = _make_png(500, 320, _update_px)
        self.assertTrue(ss._is_jagex_update_modal_png(update_png))
        self.assertFalse(ss._is_jagex_play_screen_png(update_png))

        # 2. Normal Play screen: gold button top-right -> NOT update modal
        def _play_px(x: int, y: int, w: int, h: int) -> tuple[int, int, int]:
            if 0.76 * w <= x <= 0.94 * w and 0.33 * h <= y <= 0.40 * h:
                return (255, 219, 137)
            return (26, 26, 26)

        play_png = _make_png(500, 320, _play_px)
        self.assertTrue(ss._is_jagex_play_screen_png(play_png))
        self.assertFalse(ss._is_jagex_update_modal_png(play_png))

        # 3. Login/MFA white modal screen -> NEITHER Play nor Update modal (fail-closed!)
        login_png = _make_png(500, 320, lambda x, y, w, h: (240, 240, 240))
        self.assertFalse(ss._is_jagex_play_screen_png(login_png))
        self.assertFalse(ss._is_jagex_update_modal_png(login_png))

    def test_warm_runelite_frame_invalidates_cache_and_retries_on_window_id_not_found(self) -> None:
        from unittest import mock

        stale = {"pid": 21441, "window_id": 175225, "bounds": [14, 33, 1065, 531], "title": "RuneLite"}
        fresh = {"pid": 34540, "window_id": 180001, "bounds": [14, 33, 1065, 531], "title": "RuneLite"}
        invalidated = {"n": 0}
        warm_calls: list[tuple[int, int]] = []

        def fake_resolve(_snap):
            return stale if invalidated["n"] == 0 else fresh

        def fake_warm(pid, wid, bounds, title=""):
            warm_calls.append((pid, wid))
            if wid == 175225:
                raise RuntimeError('cua-driver get_window_state failed: {"code": "window_id_not_found"}')
            return {"pid": pid, "window_id": wid, "bounds": bounds, "title": title}

        with mock.patch.object(ss.cua_backend, "resolve_runelite_window", side_effect=fake_resolve), \
             mock.patch.object(ss.cua_backend, "_warm_window_state", side_effect=fake_warm), \
             mock.patch.object(ss.cua_backend, "_invalidate_frame_cache", side_effect=lambda: invalidated.__setitem__("n", invalidated["n"] + 1)):
            out = ss._warm_runelite_frame({"window": {"window_bounds": [14, 33, 1065, 531]}})

        self.assertEqual(invalidated["n"], 1)
        self.assertEqual(warm_calls, [(21441, 175225), (34540, 180001)])
        self.assertEqual(out["pid"], 34540)
        self.assertEqual(out["window_id"], 180001)


if __name__ == "__main__":
    unittest.main()
