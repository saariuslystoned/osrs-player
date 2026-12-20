"""Fault-injection replay & invariant tests for Phase 1 Core.

Covers every Phase 1 Charter & Promotion Gate invariant:
  1. Zero stale-owner HID dispatches on paused-owner resumption after emergency takeover
     (and concurrent cross-thread flock + epoch fencing races).
  2. Linearizable emergency failover: SIGKILL + confirmed exit required before flock + epoch bump
     (fail-closed when stalled PID refuses to exit).
  3. Zero duplicate non-idempotent effects across delayed ticks (+1 vs +2, GE settle ticks),
     interrupted withdraw/ge_offer/cast, unchanged telemetry -> UNKNOWN, and authoritative
     NOT_APPLIED retry.
  4. Atomic P0 Esc+click bundle gated on geometry_epoch + held-button release on preemption.
  5. SSE GameTickClock with 900 ms HTTP poll freeze fallback.
  6. cua_backend epoch/geometry compatibility shim.
  7. combat_guard fail-closed overworld aggression, EncounterProfile, sticky NPC HP across
     (-1, -1) hitbar fade until death/despawn, and heartbeat-loss emergency failover hook.
  8. session_supervisor DRAINING max(last_attacker_tick, last_hitsplat_tick,
     last_outgoing_attack_tick) >= 17 clear ticks, non-aggro safe tile, hard drain deadline
     P0 escape teleport escalation marking pending intents UNKNOWN, and transactional
     geometry_epoch bump on RECOVERING relaunch.
  9. reflex_daemon --shadow-only / OSRS_REFLEX_SHADOW_ONLY=1 / freeze_v7 zero HID authority
     with intact global fail-closed death latch and DPO shadow logging.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import signal
import sys
import tempfile
import threading
import unittest
from unittest import mock

TOOLS_DIR = Path(__file__).resolve().parent.parent
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import actuator_kernel as ak  # noqa: E402
import combat_guard as cg  # noqa: E402
import cua_backend as cb  # noqa: E402
import reflex_daemon as rd  # noqa: E402
import reflex_fastpath as rf  # noqa: E402
import session_supervisor as ss  # noqa: E402


class _FakeClock:
    def __init__(self, t: float = 1_800_000_000.0) -> None:
        self.t = float(t)

    def __call__(self) -> float:
        return self.t

    def advance(self, dt: float) -> float:
        self.t += float(dt)
        return self.t


class TestFencedActuatorKernelAndFailover(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.lock_path = self.root / "actuator.lock"
        self.epoch_path = self.root / "actuator-epoch.json"
        self.journal_path = self.root / "intents.sqlite3"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_zero_stale_owner_dispatches_on_paused_owner_resumption_after_emergency_takeover(self) -> None:
        """Promotion Gate invariant: 0 stale-owner HID dispatches after emergency failover."""
        clock = _FakeClock(1000.0)
        alive_pids: set[int] = {1001, 2002}
        killed: list[tuple[int, int]] = []
        released: list[tuple[str, ...]] = []
        hid_log: list[dict[str, object]] = []

        def is_alive(pid: int) -> bool:
            return pid in alive_pids

        def kill_pid(pid: int, sig: int) -> None:
            killed.append((pid, sig))
            if sig == signal.SIGKILL:
                alive_pids.discard(pid)

        # Primary Actuator (PID 1001) claims ownership and holds left mouse button.
        actuator = ak.ActuatorKernel(
            lock_path=self.lock_path,
            epoch_path=self.epoch_path,
            heartbeat_ttl_s=2.0,
            clock=clock,
            mono_clock=clock,
            sleeper=lambda dt: clock.advance(dt),
            pid_fn=lambda: 1001,
            is_pid_alive_fn=is_alive,
            kill_pid_fn=kill_pid,
            release_buttons_fn=lambda btns: released.append(tuple(btns)),
        )
        owner_state = actuator.claim_ownership(priority=ak.Priority.P2, owner_role="actuator")
        stale_epoch = owner_state.fencing_epoch
        actuator.set_held_buttons(["mouse_left", "shift"], expected_epoch=stale_epoch)

        # Simulate Actuator hang/pause: clock advances past heartbeat_ttl_s.
        clock.advance(5.0)
        self.assertTrue(actuator.is_heartbeat_stale())

        # Sole emergency second holder (combat_guard, PID 2002) executes linearizable failover.
        guard_kernel = ak.ActuatorKernel(
            lock_path=self.lock_path,
            epoch_path=self.epoch_path,
            heartbeat_ttl_s=2.0,
            clock=clock,
            mono_clock=clock,
            sleeper=lambda dt: clock.advance(dt),
            pid_fn=lambda: 2002,
            is_pid_alive_fn=is_alive,
            kill_pid_fn=kill_pid,
            release_buttons_fn=lambda btns: released.append(tuple(btns)),
        )
        fo = guard_kernel.emergency_failover_takeover(
            caller_role="combat_guard",
            reason="actuator_heartbeat_lost",
            require_stale_heartbeat=True,
        )
        self.assertTrue(fo.ok)
        self.assertTrue(fo.killed_pid)
        self.assertEqual(fo.previous_pid, 1001)
        self.assertEqual(fo.new_owner_pid, 2002)
        self.assertEqual(fo.new_epoch, stale_epoch + 1)
        self.assertEqual(killed, [(1001, signal.SIGKILL)])
        self.assertEqual(released, [("mouse_left", "shift")])

        # combat_guard emits direct P0 HID under the new epoch.
        guard_kernel.dispatch_fenced(
            lambda lease: hid_log.append({"owner": "combat_guard", "epoch": lease.fencing_epoch}),
            expected_epoch=fo.new_epoch,
            priority=ak.Priority.P0,
        )

        # Fault injection: paused old owner resumes and tries to dispatch HID with stale_epoch!
        stale_dispatches = 0
        with self.assertRaises(ak.StaleEpochError) as ctx:
            actuator.dispatch_fenced(
                lambda lease: hid_log.append({"owner": "stale_actuator", "epoch": lease.fencing_epoch}),
                expected_epoch=stale_epoch,
                priority=ak.Priority.P2,
            )
        self.assertEqual(ctx.exception.expected_epoch, stale_epoch)
        self.assertEqual(ctx.exception.actual_epoch, fo.new_epoch)
        stale_dispatches = sum(1 for row in hid_log if row["owner"] == "stale_actuator")
        self.assertEqual(stale_dispatches, 0)
        self.assertEqual(len(hid_log), 1)
        self.assertEqual(hid_log[0]["owner"], "combat_guard")

    def test_emergency_failover_fails_closed_if_stalled_pid_refuses_to_exit(self) -> None:
        clock = _FakeClock(2000.0)
        # Immortal PID 4444 stays alive even after SIGKILL.
        immortal = {4444, 5555}
        k1 = ak.ActuatorKernel(
            lock_path=self.lock_path,
            epoch_path=self.epoch_path,
            clock=clock,
            mono_clock=clock,
            sleeper=lambda dt: clock.advance(dt),
            pid_fn=lambda: 4444,
            is_pid_alive_fn=lambda p: p in immortal,
            kill_pid_fn=lambda p, s: None,
        )
        st = k1.claim_ownership(priority=ak.Priority.P2, owner_role="actuator")
        clock.advance(5.0)

        k2 = ak.ActuatorKernel(
            lock_path=self.lock_path,
            epoch_path=self.epoch_path,
            clock=clock,
            mono_clock=clock,
            sleeper=lambda dt: clock.advance(dt),
            pid_fn=lambda: 5555,
            is_pid_alive_fn=lambda p: p in immortal,
            kill_pid_fn=lambda p, s: None,
        )
        with self.assertRaises(ak.FailoverError):
            k2.emergency_failover_takeover(kill_grace_s=0.1)
        # Epoch must NOT have advanced and ownership must NOT have flipped.
        self.assertEqual(k2.get_fencing_epoch(), st.fencing_epoch)
        self.assertEqual(k2.read_state().owner_pid, 4444)

    def test_concurrent_threads_zero_toctou_stale_hid_dispatches(self) -> None:
        """Concurrent threads racing preemption vs dispatch produce 0 stale-epoch HID dispatches."""
        kernel = ak.ActuatorKernel(lock_path=self.lock_path, epoch_path=self.epoch_path)
        st0 = kernel.claim_ownership(priority=ak.Priority.P2, owner_role="runner")
        start_epoch = st0.fencing_epoch
        violations: list[str] = []
        dispatched_epochs: list[int] = []
        barrier = threading.Barrier(4)
        mu = threading.Lock()

        def preemptor() -> None:
            barrier.wait()
            for i in range(10):
                kernel.preempt(ak.Priority.P0, owner_role="guard", reason=f"preempt_{i}")

        def stale_worker() -> None:
            barrier.wait()
            for _ in range(15):
                try:
                    kernel.dispatch_fenced(
                        lambda lease: self._verify_epoch_inside_lock(kernel, lease, start_epoch, violations, dispatched_epochs, mu),
                        expected_epoch=start_epoch,
                        priority=ak.Priority.P2,
                    )
                except ak.StaleEpochError:
                    pass

        threads = [
            threading.Thread(target=preemptor),
            threading.Thread(target=stale_worker),
            threading.Thread(target=stale_worker),
            threading.Thread(target=stale_worker),
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10.0)
        self.assertEqual(violations, [])
        self.assertGreaterEqual(kernel.get_fencing_epoch(), start_epoch + 10)

    @staticmethod
    def _verify_epoch_inside_lock(
        kernel: ak.ActuatorKernel,
        lease: ak.FencedLease,
        expected: int,
        violations: list[str],
        dispatched_epochs: list[int],
        mu: threading.Lock,
    ) -> None:
        actual = kernel.read_state().fencing_epoch
        with mu:
            dispatched_epochs.append(actual)
            if actual != expected or lease.fencing_epoch != expected:
                violations.append(f"stale_dispatch: expected={expected} lease={lease.fencing_epoch} actual={actual}")

    def test_atomic_p0_esc_plus_click_bundle_and_geometry_epoch_gate(self) -> None:
        released: list[tuple[str, ...]] = []
        bundles: list[tuple[list[dict[str, object]], int, int]] = []
        kernel = ak.ActuatorKernel(
            lock_path=self.lock_path,
            epoch_path=self.epoch_path,
            release_buttons_fn=lambda btns: released.append(tuple(btns)),
        )
        st = kernel.claim_ownership(priority=ak.Priority.P2, owner_role="runner")
        kernel.set_held_buttons(["mouse_right"], expected_epoch=st.fencing_epoch)
        geo0 = kernel.get_geometry_epoch()

        res = kernel.dispatch_p0_bundle(
            [{"action": "click_box", "box": [600, 250, 32, 32]}],
            expected_geometry_epoch=geo0,
            dispatch_fn=lambda steps, ep, geo: bundles.append((steps, ep, geo)) or {"ok": True},
        )
        self.assertTrue(res.ok)
        self.assertEqual(res.fencing_epoch, st.fencing_epoch + 1)
        self.assertEqual(res.geometry_epoch, geo0)
        self.assertEqual(released, [("mouse_right",)])
        # Esc clear prepended atomically before the blind P0 click.
        self.assertEqual(len(res.bundle_steps), 2)
        self.assertEqual(res.bundle_steps[0], {"action": "press_key", "key": "escape"})
        self.assertEqual(res.bundle_steps[1]["action"], "click_box")
        self.assertEqual(len(bundles), 1)

        # Bump geometry_epoch (e.g. window refresh/relaunch) -> stale geometry rejected with 0 HID!
        geo1 = kernel.bump_geometry_epoch("relaunch")
        self.assertEqual(geo1, geo0 + 1)
        with self.assertRaises(ak.GeometryEpochMismatchError):
            kernel.dispatch_p0_bundle(
                [{"action": "click_box", "box": [600, 250, 32, 32]}],
                expected_geometry_epoch=geo0,
                dispatch_fn=lambda steps, ep, geo: bundles.append((steps, ep, geo)) or {"ok": True},
            )
        self.assertEqual(len(bundles), 1)


class TestNonIdempotentIntentJournalReconciliation(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.kernel = ak.ActuatorKernel(
            lock_path=self.root / "actuator.lock",
            epoch_path=self.root / "actuator-epoch.json",
        )
        self.journal = ak.IntentJournal(self.root / "intents.sqlite3")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_zero_duplicate_effects_across_delayed_ticks_and_unknown_reconciliation(self) -> None:
        """Delayed ticks (+0, +1 vs +2) and unchanged telemetry NEVER trigger blind retry."""
        st = self.kernel.claim_ownership(priority=ak.Priority.P2, owner_role="runner")
        server_effects = {"withdraw": 0, "ge_offer": 0, "cast": 0}

        # 1. Withdraw dispatched at tick 100; OS click executes and server applies lazily at tick 102.
        rec, _ = ak.dispatch_non_idempotent_intent(
            self.kernel,
            self.journal,
            intent_id="withdraw-shark-100",
            kind=ak.IntentKind.WITHDRAW,
            dispatch_tick=100,
            expected_epoch=st.fencing_epoch,
            dispatch_fn=lambda _lease: server_effects.__setitem__("withdraw", server_effects["withdraw"] + 1),
            payload={"item": "Shark", "qty": 10},
        )
        self.assertEqual(rec.status, ak.IntentStatus.PENDING)
        self.assertTrue(rec.dispatched_to_os)
        self.assertEqual(server_effects["withdraw"], 1)

        # Duplicate dispatch while PENDING is refused!
        with self.assertRaises(ak.ActuatorError):
            ak.dispatch_non_idempotent_intent(
                self.kernel,
                self.journal,
                intent_id="withdraw-shark-100",
                kind=ak.IntentKind.WITHDRAW,
                dispatch_tick=101,
                expected_epoch=st.fencing_epoch,
                dispatch_fn=lambda _lease: server_effects.__setitem__("withdraw", server_effects["withdraw"] + 1),
            )
        self.assertEqual(server_effects["withdraw"], 1)

        # Tick +0 and +1: MUST stay PENDING with can_auto_retry=False!
        r0 = self.journal.reconcile_intent("withdraw-shark-100", current_tick=100, not_applied_evidence="early")
        r1 = self.journal.reconcile_intent("withdraw-shark-100", current_tick=101, not_applied_evidence="early")
        self.assertEqual((r0.status, r0.ready, r0.can_auto_retry), ("PENDING", False, False))
        self.assertEqual((r1.status, r1.ready, r1.can_auto_retry), ("PENDING", False, False))

        # Tick +2 with authoritative applied evidence -> APPLIED, can_auto_retry=False!
        r2 = self.journal.reconcile_intent(
            "withdraw-shark-100",
            current_tick=102,
            applied_evidence={"inventory_shark_delta": +10},
        )
        self.assertEqual(r2.status, "APPLIED")
        self.assertTrue(r2.ready)
        self.assertFalse(r2.can_auto_retry)
        self.assertEqual(server_effects["withdraw"], 1)

        # 2. GE offer requires dispatch_tick + 2 + ge_settle_ticks (2) = +4!
        ak.dispatch_non_idempotent_intent(
            self.kernel,
            self.journal,
            intent_id="ge-buy-bond-200",
            kind=ak.IntentKind.GE_OFFER,
            dispatch_tick=200,
            expected_epoch=st.fencing_epoch,
            dispatch_fn=lambda _lease: server_effects.__setitem__("ge_offer", server_effects["ge_offer"] + 1),
            payload={"item": "Lobster", "qty": 100},
        )
        for early_tick in (200, 201, 202, 203):
            rr = self.journal.reconcile_intent("ge-buy-bond-200", current_tick=early_tick)
            self.assertFalse(rr.ready, f"tick={early_tick}")
            self.assertFalse(rr.can_auto_retry, f"tick={early_tick}")

        # At tick 204 with ONLY unchanged telemetry -> UNKNOWN, can_auto_retry=False (0 blind retry!).
        r_ge = self.journal.reconcile_intent(
            "ge-buy-bond-200",
            current_tick=204,
            not_applied_evidence="slots_looked_same",
            telemetry_unchanged_only=True,
        )
        self.assertEqual(r_ge.status, "UNKNOWN")
        self.assertTrue(r_ge.ready)
        self.assertFalse(r_ge.can_auto_retry)
        with self.assertRaises(ak.ActuatorError):
            ak.dispatch_non_idempotent_intent(
                self.kernel,
                self.journal,
                intent_id="ge-buy-bond-200",
                kind=ak.IntentKind.GE_OFFER,
                dispatch_tick=205,
                expected_epoch=st.fencing_epoch,
                dispatch_fn=lambda _lease: server_effects.__setitem__("ge_offer", server_effects["ge_offer"] + 1),
            )
        self.assertEqual(server_effects["ge_offer"], 1)

        # 3. Cast fenced BEFORE OS click -> authoritative NOT_APPLIED -> can_auto_retry=True -> single effect!
        old_epoch = st.fencing_epoch
        new_state = self.kernel.preempt(ak.Priority.P0, owner_role="guard", reason="p0_eat")
        with self.assertRaises(ak.StaleEpochError):
            ak.dispatch_non_idempotent_intent(
                self.kernel,
                self.journal,
                intent_id="cast-varrock-tele-300",
                kind=ak.IntentKind.CAST,
                dispatch_tick=300,
                expected_epoch=old_epoch,
                dispatch_fn=lambda _lease: server_effects.__setitem__("cast", server_effects["cast"] + 1),
            )
        self.assertEqual(server_effects["cast"], 0)
        rec_cast = self.journal.get("cast-varrock-tele-300")
        assert rec_cast is not None
        self.assertFalse(rec_cast.dispatched_to_os)

        r_cast = self.journal.reconcile_intent(
            "cast-varrock-tele-300",
            current_tick=302,
            not_applied_evidence="fenced_before_os_dispatch",
        )
        self.assertEqual(r_cast.status, "NOT_APPLIED")
        self.assertTrue(r_cast.can_auto_retry)

        # Now retry with fresh epoch -> succeeds cleanly with exact total effect = 1!
        ak.dispatch_non_idempotent_intent(
            self.kernel,
            self.journal,
            intent_id="cast-varrock-tele-300",
            kind=ak.IntentKind.CAST,
            dispatch_tick=303,
            expected_epoch=new_state.fencing_epoch,
            dispatch_fn=lambda _lease: server_effects.__setitem__("cast", server_effects["cast"] + 1),
        )
        self.assertEqual(server_effects["cast"], 1)


class TestGameTickClockSSEAndCuaShim(unittest.TestCase):
    def test_sse_stream_advances_and_falls_back_to_http_on_900ms_freeze(self) -> None:
        clock = _FakeClock(10.0)
        http_polls = {"n": 0}
        http_tick = {"t": 500}

        def sse_events():
            yield {"event": "tick", "tick": 500}
            yield {"event": "tick", "tick": 501}
            # Non-tick keepalive while stalled >= 900 ms
            yield {"event": "ping"}

        def http_poll():
            http_polls["n"] += 1
            http_tick["t"] = 502
            return {"tick": http_tick["t"]}

        gtc = ak.GameTickClock(
            http_poll_fn=http_poll,
            sse_stream_fn=sse_events,
            freeze_timeout_ms=900.0,
            clock=clock,
            sleeper=lambda dt: clock.advance(dt),
        )
        self.assertEqual(gtc.poll_tick(), 500)
        self.assertEqual(http_polls["n"], 0)
        clock.advance(0.6)
        self.assertEqual(gtc.poll_tick(), 501)
        self.assertEqual(http_polls["n"], 0)
        self.assertFalse(gtc.freeze_fallback_active)

        # Stall 0.95s (>= 900 ms) with only a ping frame -> triggers HTTP poll freeze fallback!
        clock.advance(0.95)
        self.assertEqual(gtc.poll_tick(), 502)
        self.assertEqual(http_polls["n"], 1)
        self.assertTrue(gtc.freeze_fallback_active)

    def test_parse_sse_tick_lines(self) -> None:
        lines = [
            ": keepalive\n",
            "event: tick\n",
            'data: {"tick": 1234}\n',
            "\n",
            "data: 1235\n",
            "\n",
        ]
        parsed = list(ak.parse_sse_tick_lines(lines))
        self.assertEqual(parsed, [{"tick": 1234, "event": "tick"}, {"event": "tick", "tick": 1235}])

    def test_cua_backend_epoch_and_geometry_compat_shim(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            lock_p = Path(td) / "input.lock"
            epoch_p = Path(td) / "epoch.json"
            cache_p = Path(td) / "frame.json"
            cache_p.write_text('{"pid": 1}', encoding="utf-8")

            ep0 = cb.get_fencing_epoch(epoch_path=epoch_p)
            geo0 = cb.get_geometry_epoch(epoch_path=epoch_p)
            ep1 = cb.bump_fencing_epoch(reason="test_bump", lock_path=lock_p, epoch_path=epoch_p)
            self.assertEqual(ep1, ep0 + 1)

            with cb.acquire_fenced_lock(
                expected_epoch=ep1,
                expected_geometry_epoch=geo0,
                lock_path=lock_p,
                epoch_path=epoch_p,
            ) as lease:
                self.assertEqual(lease.fencing_epoch, ep1)
                self.assertEqual(lease.geometry_epoch, geo0)

            with self.assertRaises(ak.StaleEpochError):
                with cb.acquire_fenced_lock(expected_epoch=ep0, lock_path=lock_p, epoch_path=epoch_p):
                    pass

            geo1 = cb._invalidate_frame_cache(cache_path=cache_p, epoch_path=epoch_p)
            self.assertEqual(geo1, geo0 + 1)
            self.assertFalse(cache_p.exists())
            self.assertEqual(cb.get_geometry_epoch(epoch_path=epoch_p), geo0 + 1)


class TestCombatGuardFailClosedStickyHpAndFailover(unittest.TestCase):
    @staticmethod
    def _overworld_snap(*, tick: int = 1000, combat_level: int = 40, in_combat: bool = False) -> dict:
        return {
            "logged_in": True,
            "tick": tick,
            "stale_ms": 100,
            "active_tab": 3,
            "player": {
                "name": "SaariTest",
                "hp": 35,
                "max_hp": 35,
                "prayer": 35,
                "max_prayer": 43,
                "combat_level": combat_level,
                "tile": [2750, 2750, 0],
            },
            "combat": {"in_combat": in_combat, "attackers": [], "recent_hitsplats": []},
            "inventory": [],
            "window": {"stretched": False, "canvas_size": [765, 503]},
        }

    def test_fail_closed_unknown_overworld_npc_aggression_and_encounter_profile(self) -> None:
        prayer_off = {"active_prayers": [], "quick_prayer_active": False, "quick_prayer_orb_box": [519, 80, 49, 26]}
        snap = self._overworld_snap(combat_level=40)

        # 1. Unknown attackable NPC meeting 2*npc_lvl + 1 >= player_combat (2*25+1 = 51 >= 40) -> ARMS!
        unknown_npc = {"id": 9991, "index": 12, "name": "Unlisted Swamp Ravager", "combat_level": 25, "distance": 4, "actions": ["Attack"]}
        dec = cg.evaluate_guard_action(snap, prayer_off, quick_prayer_varbit=16384, nearby_npcs=[unknown_npc])
        self.assertTrue(dec["prox_armed"])
        self.assertEqual(dec["action"], "enable_quick_prayer")

        # 2. Same unknown NPC when player combat level exceeds 2*lvl + 1 (80 > 51) -> does NOT arm.
        snap_high = self._overworld_snap(combat_level=80)
        dec_high = cg.evaluate_guard_action(snap_high, prayer_off, quick_prayer_varbit=16384, nearby_npcs=[unknown_npc])
        self.assertFalse(dec_high["prox_armed"])
        self.assertEqual(dec_high["action"], "none")

        # 3. Explicitly non-aggressive NPC stays passive unless actively interacting with player.
        guard_npc = {"id": 300, "index": 5, "name": "Guard", "combat_level": 21, "distance": 2, "actions": ["Attack"]}
        dec_safe = cg.evaluate_guard_action(snap, prayer_off, quick_prayer_varbit=16384, nearby_npcs=[guard_npc])
        self.assertFalse(dec_safe["prox_armed"])
        guard_interacting = {**guard_npc, "interacting": "SaariTest"}
        dec_inter = cg.evaluate_guard_action(snap, prayer_off, quick_prayer_varbit=16384, nearby_npcs=[guard_interacting])
        self.assertEqual(dec_inter["action"], "enable_quick_prayer")

        # 4. EncounterProfile overrides combat-level tolerance and selects protection style!
        prof = cg.EncounterProfile(
            name="Ape Atoll Ambush",
            hostile_npc_names=frozenset({"Unlisted Swamp Ravager"}),
            prayer="magic",
            max_hit=24,
        )
        prayer_book = {
            **prayer_off,
            "prayer_tab_open": True,
            "prayers": [{"name": "Protect from Magic", "active": False, "box": [600, 300, 32, 32]}],
        }
        dec_prof = cg.evaluate_guard_action(
            snap_high,
            prayer_book,
            quick_prayer_varbit=16384,
            nearby_npcs=[unknown_npc],
            encounter_profile=prof,
        )
        self.assertEqual(dec_prof["action"], "switch_boss_prayer")
        self.assertEqual(dec_prof["desired_prayer"], "magic")

        # 5. Recent hitsplat with in_combat=False arms fail-closed!
        snap_splat = self._overworld_snap(tick=1010, combat_level=80, in_combat=False)
        snap_splat["combat"]["recent_hitsplats"] = [{"tick": 1009, "amount": 5, "type": 16}]
        dec_splat = cg.evaluate_guard_action(snap_splat, prayer_off, quick_prayer_varbit=16384, nearby_npcs=[])
        self.assertEqual(dec_splat["action"], "enable_quick_prayer")

    def test_sticky_npc_hp_persists_across_faded_hitbar_until_death_or_despawn(self) -> None:
        sticky: dict[tuple[int, int], dict] = {}
        # Tick 100: NPC (index=42, id=3129) observed at 18/30 HP; sibling (index=43, id=3129) at 27/30.
        cg.update_sticky_npc_hp(
            sticky,
            [
                {"index": 42, "id": 3129, "name": "Black demon", "health_ratio": 18, "health_scale": 30},
                {"index": 43, "id": 3129, "name": "Black demon", "health_ratio": 27, "health_scale": 30},
            ],
            current_tick=100,
            now_ts=10.0,
        )
        self.assertEqual(sticky[(42, 3129)]["health_ratio"], 18)
        self.assertEqual(sticky[(42, 3129)]["hp_pct"], 0.6)
        self.assertFalse(sticky[(42, 3129)]["hitbar_faded"])
        self.assertEqual(sticky[(43, 3129)]["health_ratio"], 27)

        # Tick 104: hitbar fades (-1 / -1) -> sticky HP persists with original last_valid_tick!
        cg.update_sticky_npc_hp(
            sticky,
            [
                {"index": 42, "id": 3129, "name": "Black demon", "health_ratio": -1, "health_scale": -1},
                {"index": 43, "id": 3129, "name": "Black demon", "health_ratio": -1, "health_scale": -1},
            ],
            current_tick=104,
            now_ts=12.4,
        )
        self.assertEqual(sticky[(42, 3129)]["health_ratio"], 18)
        self.assertEqual(sticky[(42, 3129)]["health_scale"], 30)
        self.assertEqual(sticky[(42, 3129)]["last_valid_tick"], 100)
        self.assertEqual(sticky[(42, 3129)]["last_seen_tick"], 104)
        self.assertTrue(sticky[(42, 3129)]["hitbar_faded"])

        # Tick 105: instance 42 dies (health_ratio=0), instance 43 despawns (absent from list).
        cg.update_sticky_npc_hp(
            sticky,
            [{"index": 42, "id": 3129, "name": "Black demon", "health_ratio": 0, "health_scale": 30}],
            current_tick=105,
            now_ts=13.0,
        )
        self.assertNotIn((42, 3129), sticky)
        self.assertNotIn((43, 3129), sticky)

    def test_combat_guard_live_heartbeat_loss_triggers_emergency_failover_before_p0_bundle(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            clock = _FakeClock(500.0)
            alive = {7001, 7002}
            killed: list[int] = []
            dispatched: list[list[dict]] = []

            def kill_fn(pid: int, sig: int) -> None:
                killed.append(pid)
                alive.discard(pid)

            primary = ak.ActuatorKernel(
                lock_path=Path(td) / "act.lock",
                epoch_path=Path(td) / "epoch.json",
                heartbeat_ttl_s=1.0,
                clock=clock,
                mono_clock=clock,
                sleeper=lambda dt: clock.advance(dt),
                pid_fn=lambda: 7001,
                is_pid_alive_fn=lambda p: p in alive,
                kill_pid_fn=kill_fn,
            )
            st0 = primary.claim_ownership(priority=ak.Priority.P2, owner_role="actuator")
            clock.advance(4.0)  # Heartbeat lost!

            guard_kernel = ak.ActuatorKernel(
                lock_path=Path(td) / "act.lock",
                epoch_path=Path(td) / "epoch.json",
                heartbeat_ttl_s=1.0,
                clock=clock,
                mono_clock=clock,
                sleeper=lambda dt: clock.advance(dt),
                pid_fn=lambda: 7002,
                is_pid_alive_fn=lambda p: p in alive,
                kill_pid_fn=kill_fn,
            )

            snap = self._overworld_snap(tick=2000, in_combat=True)
            snap["player"]["hp"] = 5
            snap["inventory"] = [{"slot": 0, "id": 385, "name": "Shark", "actions": ["Eat"], "slot_box": [565, 215, 32, 32]}]

            class _Rpc:
                def snapshot(self):
                    return snap
                def prayer(self):
                    return {"active_prayers": [], "quick_prayer_active": False, "quick_prayer_orb_box": [519, 80, 49, 26]}
                def varbits(self, ids):
                    return {"varbits": {"4102": 16384}}
                def entities(self, radius=15):
                    return {"npcs": []}

            class _Cua:
                def run_steps(self, steps, **kw):
                    dispatched.append(list(steps))
                    return {"ok": True}

            guard = cg.CombatGuard(
                live=True,
                hp_floor=9,
                rpc=_Rpc(),
                cua=_Cua(),
                actuator_kernel_instance=guard_kernel,
                clock=clock,
                wall_ms=lambda: int(clock.t * 1000),
            )
            res = guard.poll_once()
            self.assertEqual(res["status"], "executed")
            self.assertEqual(res["action"], "eat_food")
            self.assertEqual(killed, [7001])
            self.assertIsNotNone(guard.last_failover)
            self.assertGreater(guard_kernel.get_fencing_epoch(), st0.fencing_epoch)
            # Atomic P0 bundle prepended Esc clear before Shark click!
            self.assertEqual(dispatched[0][0], {"action": "press_key", "key": "escape"})
            self.assertEqual(dispatched[0][1]["action"], "click_box")


class TestSessionSupervisorDrainAndRecoveringGeometry(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.state_path = self.root / "schedule_state.json"
        self.lock_path = self.root / "supervisor.lock"
        self.ckpt_path = self.root / "CHECKPOINT.md"
        self.ckpt_path.write_text("# ckpt\n", encoding="utf-8")
        self.kernel = ak.ActuatorKernel(
            lock_path=self.root / "act.lock",
            epoch_path=self.root / "epoch.json",
        )
        self.journal = ak.IntentJournal(self.root / "intents.sqlite3")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _base_snap(self, *, tick: int, logged_in: bool = True, tile=None, combat=None, nearby_npcs=None) -> dict:
        out = {
            "logged_in": logged_in,
            "tick": tick,
            "player": {"tile": tile or [3200, 3200, 0], "combat_level": 40},
            "combat": combat or {"in_combat": False},
            "bank": {"open": False},
            "dialogue": {"open": False},
            "window": {"canvas_size": [765, 503]},
            "widgets": {"orbs": {"quick_prayer": [519, 80, 49, 26]} if logged_in else {}},
            "inventory": [
                {"slot": 0, "id": 8007, "name": "Varrock teleport", "actions": ["Break"], "slot_box": [565, 215, 32, 32]}
            ],
        }
        if nearby_npcs is not None:
            out["nearby_npcs"] = nearby_npcs
        return out

    def test_draining_max_combat_tick_17_clear_and_non_aggro_tile(self) -> None:
        # Test each of the 3 combat tick sources independently: attacker, hitsplat, outgoing attack!
        for field_name in ("last_attacker_tick", "last_hitsplat_tick", "last_outgoing_attack_tick"):
            snap_blocked = self._base_snap(tick=1016, combat={"in_combat": False, field_name: 1000})
            safe, reason = ss.is_safe_logout_snapshot(snap_blocked)
            self.assertFalse(safe, field_name)
            self.assertIn("combat_logout_timer_16_lt_17", reason)

            snap_ok = self._base_snap(tick=1017, combat={"in_combat": False, field_name: 1000})
            safe2, reason2 = ss.is_safe_logout_snapshot(snap_ok)
            self.assertTrue(safe2, f"{field_name}: {reason2}")

        # Mixed ticks -> keyed off max(1000, 1005, 1010) = 1010!
        mixed = self._base_snap(
            tick=1026,
            combat={
                "in_combat": False,
                "last_attacker_tick": 1000,
                "last_hitsplat_tick": 1005,
                "last_outgoing_attack_tick": 1010,
            },
        )
        safe_m, _ = ss.is_safe_logout_snapshot(mixed)
        self.assertFalse(safe_m)
        mixed["tick"] = 1027
        safe_m2, _ = ss.is_safe_logout_snapshot(mixed)
        self.assertTrue(safe_m2)

        # Aggro / hostile nearby NPC blocks safe logout even after 17 clear ticks!
        hostile_nearby = self._base_snap(
            tick=1050,
            combat={"in_combat": False, "last_attacker_tick": 1000},
            nearby_npcs=[{"name": "Unlisted Swamp Ravager", "combat_level": 30, "distance": 4, "actions": ["Attack"]}],
        )
        safe_h, why_h = ss.is_safe_logout_snapshot(hostile_nearby)
        self.assertFalse(safe_h)
        self.assertIn("aggro_hostile_nearby", why_h)

    def test_draining_hard_deadline_escalates_to_p0_escape_marks_intents_unknown_then_logs_out(self) -> None:
        clock = _FakeClock(1_800_000_000.0)
        st0 = self.kernel.claim_ownership(priority=ak.Priority.P2, owner_role="runner")
        # Pending non-idempotent P2 withdraw intent in flight!
        self.journal.record_pre_dispatch(
            "p2-withdraw-in-flight",
            ak.IntentKind.WITHDRAW,
            dispatch_tick=500,
            fencing_epoch=st0.fencing_epoch,
        )

        drain_by = clock.t + 60.0
        ss.write_schedule_state_atomic(
            self.state_path,
            {
                "version": 1,
                "state": ss.STATE_DRAINING,
                "heartbeat_ts": clock.t,
                "login_ts": clock.t - 3600.0,
                "drain_at_ts": clock.t - 10.0,
                "drain_by_ts": drain_by,
                "logout_by_ts": None,
                "wake_ts": None,
                "resume_by_ts": None,
                "block_index": 0,
                "block_idx": 0,
                "session_id": "sess-1",
                "reason": "play_block_complete",
            },
        )

        # Character stuck in dungeon in combat until hard drain deadline hits!
        state_holder = {
            "snap": self._base_snap(tick=500, tile=[2550, 9900, 0], combat={"in_combat": True, "last_attacker_tick": 500}),
            "running": True,
            "escapes": 0,
            "logouts": 0,
        }

        class _Rpc:
            def get(self, ep: str):
                return dict(state_holder["snap"])

        def fake_escape(s, r):
            state_holder["escapes"] += 1
            state_holder["running"] = False
            # Teleport lands at safe Lumbridge overworld tile!
            state_holder["snap"] = self._base_snap(tick=502, tile=[3222, 3218, 0], combat={"in_combat": False})
            return {"ok": True, "item": "Varrock teleport"}

        def fake_logout(s, r):
            state_holder["logouts"] += 1
            return {"ok": True}

        cfg = ss.SupervisorConfig(
            state_path=self.state_path,
            lock_path=self.lock_path,
            checkpoint_path=self.ckpt_path,
            omp_sessions_dir=self.root / "omp",
            require_checkpoint_flush=False,
        )
        sup = ss.SessionSupervisor(
            cfg,
            rpc=_Rpc(),
            clock=clock,
            logout_fn=fake_logout,
            escape_teleport_fn=fake_escape,
            actuator_kernel_instance=self.kernel,
            intent_journal=self.journal,
            is_player_running_fn=lambda: state_holder["running"],
            stop_player_fn=lambda: state_holder.__setitem__("running", False),
        )
        sup.bootstrap(state_holder["snap"])

        # Advance past hard drain_by deadline -> P0 escape teleport + pending intent marked UNKNOWN!
        clock.t = drain_by + 1.0
        out = sup.step()
        self.assertEqual(out["state"], ss.STATE_DRAINING)
        self.assertTrue(out["drain_p0_escalated"])
        self.assertEqual(out["unknown_intents_marked"], 1)
        self.assertEqual(state_holder["escapes"], 1)
        self.assertGreater(self.kernel.get_fencing_epoch(), st0.fencing_epoch)

        intent_after = self.journal.get("p2-withdraw-in-flight")
        assert intent_after is not None
        self.assertEqual(intent_after.status, ak.IntentStatus.UNKNOWN)
        self.assertFalse(intent_after.can_auto_retry)

        # Wait >= 17 ticks clear after tick 500 (tick 517..524 = 8 safe advancing ticks) -> logout!
        for t in range(517, 525):
            state_holder["snap"] = self._base_snap(tick=t, tile=[3222, 3218, 0], combat={"in_combat": False})
            sup.step()
        self.assertEqual(state_holder["logouts"], 1)

        # Confirm logged_in=False x2 -> ON_BREAK!
        state_holder["snap"] = self._base_snap(tick=525, logged_in=False)
        self.assertEqual(sup.step()["state"], ss.STATE_DRAINING)
        self.assertEqual(sup.step()["state"], ss.STATE_ON_BREAK)

    def test_recovering_relaunch_bumps_geometry_epoch_and_invalidates_cache(self) -> None:
        clock = _FakeClock(1_800_000_000.0)
        geo0 = self.kernel.get_geometry_epoch()
        ss.write_schedule_state_atomic(
            self.state_path,
            {
                "version": 1,
                "state": ss.STATE_RECOVERING,
                "heartbeat_ts": clock.t,
                "login_ts": None,
                "drain_at_ts": None,
                "drain_by_ts": None,
                "logout_by_ts": None,
                "wake_ts": None,
                "resume_by_ts": None,
                "recovery_cause": "system_update",
                "recovery_attempt": 0,
                "recovery_started_ts": clock.t - 200.0,
                "next_recovery_ts": clock.t - 1.0,
                "block_index": 0,
                "block_idx": 0,
                "reason": "recovering",
            },
        )
        snap_out = self._base_snap(tick=100, logged_in=False)
        snap_in = self._base_snap(tick=105, logged_in=True)
        holder = {"snap": snap_out}

        class _Rpc:
            def get(self, ep: str):
                return dict(holder["snap"])

        def fake_relaunch(_rpc):
            return {"ok": True, "reason": "jagex_launcher_relaunched", "snap": snap_out}

        def fake_resume(s, r):
            holder["snap"] = snap_in
            return {"ok": True, "reason": "reconnected"}

        cfg = ss.SupervisorConfig(
            state_path=self.state_path,
            lock_path=self.lock_path,
            checkpoint_path=self.ckpt_path,
            omp_sessions_dir=self.root / "omp",
            auto_recover_outages=True,
        )
        sup = ss.SessionSupervisor(
            cfg,
            rpc=_Rpc(),
            clock=clock,
            resume_fn=fake_resume,
            relaunch_fn=fake_relaunch,
            actuator_kernel_instance=self.kernel,
            is_player_running_fn=lambda: False,
        )
        with mock.patch.object(cb, "_invalidate_frame_cache") as mock_inv:
            out = sup.step()
            self.assertEqual(out["state"], ss.STATE_ACTIVE)
            mock_inv.assert_called_once()
        self.assertEqual(self.kernel.get_geometry_epoch(), geo0 + 1)
        self.assertEqual(out["geometry_epoch"], geo0 + 1)


class TestReflexDaemonShadowOnlyFreezeV7(unittest.TestCase):
    def test_shadow_only_and_env_revoke_hid_mutations_keep_death_latch_and_dpo(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            dpo_path = Path(td) / "daemon_dpo.jsonl"
            executed: list[str] = []

            class _TrackedDaemon(rd.ReflexDaemonState):
                def _execute_followup(self, label: str):
                    executed.append(label)
                    return super()._execute_followup(label)

            # 1. CLI policy: --shadow-only overrides --allow-hid-mutations -> False!
            args = rd.build_arg_parser().parse_args(["--shadow-only", "--allow-hid-mutations"])
            pol = rd.resolve_cli_policy(args)
            self.assertTrue(pol["shadow_only"])
            self.assertTrue(pol["freeze_v7"])
            self.assertFalse(pol["allow_hid_mutations"])
            self.assertEqual(pol["mode"], "shadow")

            # 2. Env OSRS_REFLEX_SHADOW_ONLY=1 forces shadow_only & allow_hid_mutations=False.
            with mock.patch.dict(os.environ, {"OSRS_REFLEX_SHADOW_ONLY": "1"}):
                args_env = rd.build_arg_parser().parse_args(["--allow-hid-mutations"])
                pol_env = rd.resolve_cli_policy(args_env)
                self.assertTrue(pol_env["shadow_only"])
                self.assertFalse(pol_env["allow_hid_mutations"])

            # 3. Default freeze_v7 CLI policy has allow_hid_mutations=False!
            with mock.patch.dict(os.environ, {"OSRS_REFLEX_SHADOW_ONLY": ""}):
                args_def = rd.build_arg_parser().parse_args([])
                pol_def = rd.resolve_cli_policy(args_def)
                self.assertTrue(pol_def["freeze_v7"])
                self.assertFalse(pol_def["allow_hid_mutations"])

            # 4. freeze_v7 blocks HID UI clicks even with tau_ui=0.50, logs DPO, and trips death latch!
            dlg_snap = {
                "logged_in": True,
                "tick": 100,
                "player": {"x": 3200, "y": 3200, "plane": 0, "hp": 30, "max_hp": 30},
                "combat": {"in_combat": False, "attackers": []},
                "dialogue": {"open": True, "options": []},
                "bank": {"open": False},
                "ge": {"open": False},
                "ui_modals": {},
                "inventory": [],
            }
            st = _TrackedDaemon(
                scorer=lambda g, cands: (next((i for i, c in enumerate(cands) if c["label"] == rf.LABEL_DIALOGUE_STEP), 0), 0.99),
                mode="active",
                tau_ui=0.50,
                tau_mutating=0.50,
                freeze_v7=True,
                allow_hid_mutations=False,
                dpo_path=dpo_path,
            )
            out = st.handle_after_tool({"source": "rs", "args": ["verified-click"], "intent": "Talk", "snap": dlg_snap, "fresh_snap": dlg_snap})
            self.assertEqual(executed, [])
            self.assertFalse(out["hid_authority"])
            self.assertEqual(st.frozen_hid_blocks, 1)
            rows = [json.loads(line) for line in dpo_path.read_text(encoding="utf-8").splitlines()]
            self.assertTrue(any(r.get("gate0_reason") == "policy_freeze_v7_no_hid" for r in rows))

            # 5. Shadow-only mode still latches global fail-closed death breaker!
            dead_snap = {**dlg_snap, "player": {"x": 3200, "y": 3200, "plane": 0, "hp": 0, "max_hp": 30}}
            st_shadow = _TrackedDaemon(
                scorer=lambda g, cands: (0, 0.99),
                shadow_only=True,
                dpo_path=Path(td) / "shadow_dpo.jsonl",
            )
            out_dead = st_shadow.handle_after_tool({"source": "rs", "args": ["verified-click"], "intent": "Fight", "snap": dead_snap})
            self.assertTrue(out_dead["breaker_tripped"])
            self.assertEqual(st_shadow.breaker.deaths, 1)
            self.assertFalse(out_dead["hid_authority"])
            self.assertEqual(executed, [])


if __name__ == "__main__":
    unittest.main()
