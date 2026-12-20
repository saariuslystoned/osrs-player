#!/usr/bin/env python3
"""Charter v6.11 Batch 1 tests: strict specs, outcome separation, hid_broker, click_npc clamp, bank_ge & prayer settle."""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any, Dict, List

_TOOLS_DIR = Path(__file__).resolve().parent.parent
if str(_TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(_TOOLS_DIR))

import cua_backend  # noqa: E402
import fast_step  # noqa: E402
import hid_broker  # noqa: E402
import live_runners  # noqa: E402
import tactical_runners as tr  # noqa: E402


class TestCharterV6Batch1(unittest.TestCase):
    def test_strict_combat_spec_aliases_collisions_and_safespot_forbidden(self) -> None:
        # All historical LLM shapes normalize cleanly
        norm = live_runners.normalize_and_validate_spec(
            "combat",
            {"target": "Dagannoth mother", "max_seconds": 90, "spell": "auto", "tier": "bolt", "min_distance": 2},
        )
        self.assertEqual(norm["target_name"], "Dagannoth mother")
        self.assertEqual(norm["max_total_seconds"], 90.0)
        self.assertFalse(norm["prefer_autocast"])  # spell="auto" forces manual spell_on_npc!

        # Legacy safespot_tile normalizes to melee_block_tile on supported bosses
        norm_dm = live_runners.normalize_and_validate_spec(
            "combat",
            {"boss": "Dagannoth mother", "safespot_tile": [2512, 4636, 0], "no_autocast": True},
        )
        self.assertEqual(norm_dm["target_name"], "Dagannoth mother")
        self.assertEqual(norm_dm["melee_block_tile"], [2512, 4636, 0])
        self.assertFalse(norm_dm["prefer_autocast"])

        # Forbidden static safespot on Elvarg & Jungle Demon rejected BEFORE HID!
        for bad_boss in ("Elvarg", "Jungle Demon"):
            with self.assertRaises(live_runners.InvalidSpecError):
                live_runners.normalize_and_validate_spec(
                    "combat", {"target": bad_boss, "safespot_tile": [2840, 9635, 0]}
                )

        # Colliding aliases & unknown keys rejected fail-fast!
        with self.assertRaises(live_runners.InvalidSpecError):
            live_runners.normalize_and_validate_spec("combat", {"target": "Agrith-Naar", "target_name": "Agrith-Naar"})
        with self.assertRaises(live_runners.InvalidSpecError):
            live_runners.normalize_and_validate_spec("combat", {"target": "Agrith-Naar", "bogus_key": 1})
        with self.assertRaises(live_runners.InvalidSpecError):
            live_runners.normalize_and_validate_spec("combat", {"target": 911})  # int must use npc_id!

    def test_walk_forwards_all_6_controls_and_maps_stuck_to_failed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            seen_kwargs: List[Dict[str, Any]] = []

            class FakeRpc:
                def snapshot(self) -> Dict[str, Any]:
                    return {"logged_in": True, "tick": 100, "player": {"tile": [3200, 3200, 0], "hp": 37}}

                def equipment(self) -> Dict[str, Any]:
                    return {"equipment": {}}

                def get(self, ep: str) -> Dict[str, Any]:
                    return {}

            def fake_fast(mode: str, **kw: Any) -> Dict[str, Any]:
                seen_kwargs.append({"mode": mode, **kw})
                return {"status": "stuck", "reason": "walk_oscillation_detected"}

            executors = live_runners.build_live_executors(rpc=FakeRpc(), fast_step_fn=fake_fast)
            mgr = tr.TacticalJobManager(db_path=Path(tmp) / "j.sqlite", initial_epoch=1, executors=executors, async_execution=False)
            rec = mgr.start_job(
                "walk",
                {"dest": [3210, 3210, 0], "max_steps": 12, "hop": 10, "lead": 3, "arrive": 0, "time_budget_s": 18.0, "kite": True, "use_world_graph": False},
                idempotency_key="walk-ctrl-1",
                fencing_epoch=1,
            )
            self.assertEqual(rec.status, tr.STATUS_FAILED)  # NOT COMPLETED!
            self.assertEqual(rec.result["status"], "stuck")
            self.assertEqual(len(seen_kwargs), 1)
            for k, v in [("max_steps", 12), ("hop", 10), ("lead", 3), ("arrive", 0), ("time_budget_s", 18.0), ("kite", True)]:
                self.assertEqual(seen_kwargs[0].get(k), v)

    def test_bank_ge_deposit_all_and_all_loadout_qty(self) -> None:
        # _parse_bank_loadout handles 'all' without ValueError!
        parsed = fast_step._parse_bank_loadout("Willow logs:all,Coins:200")
        self.assertEqual(parsed, [("Willow logs", 28), ("Coins", 200)])

        # bank_ge spec accepts {"mode": "bank", "action": "deposit_all"} cleanly!
        norm = live_runners.normalize_and_validate_spec("bank_ge", {"mode": "bank", "action": "deposit_all"})
        self.assertEqual(norm["action"], "deposit_all")

    def test_canvas_clamp_prevents_click_npc_value_error(self) -> None:
        win = {"canvas_size": [765, 503]}
        # Partially overhanging bottom/right menu row clamps cleanly to clickable interior
        clamped = cua_backend.clamp_box_to_canvas([710, 495, 100, 18], win, min_w=8, min_h=4)
        self.assertEqual(clamped, [710, 495, 55, 8])
        # Completely outside canvas returns None instead of throwing ValueError
        self.assertIsNone(cua_backend.clamp_box_to_canvas([760, 501, 50, 15], win, min_w=8, min_h=4))

    def test_hid_broker_leases_ui_gen_prayer_fence_dirty_bank_ge_and_recovery(self) -> None:
        mono = [10_000]
        store = hid_broker.ControlPlaneStore(":memory:", boot_id="boot-A", mono_clock_ms=lambda: mono[0])

        # Register bank_ge job with baseline
        tok = store.register_job_token(job_id="j_bank_1", kind="bank_ge", fencing_epoch=1, root_baseline={"Coins": 1000})

        # Tier A survival lease increments ui_generation, aborts active bank_ge with ABORTED_UI_PREEMPT & latches dirty gate!
        lease_a = store.acquire_survival_lease(tier="TIER_A", holder_id="combat_guard", holder_pid=1234)
        self.assertEqual(lease_a["fencing_epoch"], 1)
        self.assertEqual(lease_a["ui_generation"], 2)
        self.assertEqual(lease_a["aborted_jobs"], ["j_bank_1"])

        # Runner emit rejected fail-closed while Tier A lease active!
        with self.assertRaises(hid_broker.FencedRejectError):
            store.validate_runner_emit(caller_epoch=1, caller_ui_gen=2)

        # Tier B preempts Tier A immediately for same holder ("combat_guard"), bumping fencing_epoch!
        lease_b = store.acquire_survival_lease(tier="TIER_B", holder_id="combat_guard", holder_pid=1234)
        self.assertEqual(lease_b["fencing_epoch"], 2)
        self.assertTrue(store.release_survival_lease(lease_b["lease_token"]))

        # Stale ui_generation rejected even after lease release!
        with self.assertRaises(hid_broker.FencedRejectError):
            store.validate_runner_emit(caller_epoch=2, caller_ui_gen=1)

        # Fresh bank_ge blocked by dirty latch until linked resume_from_job_id OR reconcile_ack!
        with self.assertRaises(hid_broker.DirtyBankGeError):
            store.register_job_token(job_id="j_bank_fresh", kind="bank_ge", fencing_epoch=2)

        # reconcile_ack rejects before 2s / 3 ticks settled, succeeds after!
        with self.assertRaises(hid_broker.FencedRejectError):
            store.reconcile_ack(job_id="j_bank_1", live_session_id="s1", live_tick=100)
        mono[0] += 2500
        self.assertTrue(store.reconcile_ack(job_id="j_bank_1", live_session_id="s1", live_tick=105))

        # Write-ahead prayer fence prevents double-toggle on timeout/stale RPC!
        ok, why = store.can_click_prayer(desired_prayer="PROTECT_FROM_MISSILES", active_prayers=[], current_tick=500, session_id="s1")
        self.assertTrue(ok)
        store.record_prayer_click_intent(desired_prayer="PROTECT_FROM_MISSILES", current_tick=500, session_id="s1")
        ok2, why2 = store.can_click_prayer(desired_prayer="PROTECT_FROM_MISSILES", active_prayers=[], current_tick=501, session_id="s1")
        self.assertFalse(ok2)
        self.assertIn("waiting_settle", why2)
        # Once confirmed active -> returns False ("already_active"), never double-toggles!
        ok3, why3 = store.can_click_prayer(desired_prayer="PROTECT_FROM_MISSILES", active_prayers=["PROTECT_FROM_MISSILES"], current_tick=501, session_id="s1")
        self.assertFalse(ok3)
        self.assertEqual(why3, "already_active")

        # Startup crash recovery kills leftover same-boot lease holder & executes failover teleport!
        store.acquire_survival_lease(tier="TIER_A", holder_id="combat_guard", holder_pid=9999, holder_start_ts="t99")
        killed: List[int] = []
        rec = store.run_startup_recovery(
            broker_pgid=5555,
            broker_start_ts="t55",
            kill_fn=lambda pid, ts: killed.append(pid),
            failover_teleport_fn=lambda: True,
        )
        self.assertEqual(killed, [9999])
        self.assertTrue(rec["need_failover"])
        self.assertTrue(rec["teleported"])
        self.assertFalse(store.get_state()["failover_pause"])


if __name__ == "__main__":
    unittest.main()
