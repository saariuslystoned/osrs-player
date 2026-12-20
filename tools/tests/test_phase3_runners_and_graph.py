#!/usr/bin/env python3
"""Fault-injection, replay, and routing tests for Phase 3.

Covers:
1. `tools/tactical_runners.py`:
   - Durable SQLite WAL registry across reconnects for all 4 runner kinds.
   - Lost ack BEFORE durable acceptance vs lost ack AFTER durable acceptance -> 0 duplicate jobs.
   - Concurrent duplicate `start_job` race -> 0 duplicate jobs.
   - P0 teleport `fencing_epoch` jump immediately aborts in-flight `combat` & `walk` jobs
     and enforces 0 stale-epoch dispatches upon paused-worker resumption.
   - Global unexpected blocking modal interrupts runners cleanly into `INTERRUPTED_MODAL`
     with exact modal payload (without blind-clicking through it).
2. `tools/world_graph.py`, `tools/build_world_graph.py`, `data/world_graph.json`:
   - Deterministic offline graph compilation + RuneLite `transports.tsv` import.
   - Schema invariants (`danger_tier >= 1` requires `pre_edge_staging_tile`).
   - Flagship routes:
     * Ardougne Monastery -> Shantay Pass (emits staging + `WARNING_MODAL_GATE` expecting "Proceed regardless")
     * Varrock Bank -> Asyff Fancy Dress Shop (avoids east-wall dead-end; routes through street DOOR)
     * Ardougne Monastery -> Ape Atoll (inserts `PRE_EDGE_STAGING_STOP` on Crash Island before `danger_tier=2`)
     * Lighthouse / Dagannoth Mother ladder (`danger_tier=2` staging)
     * Uzer / Agrith-Naar portal (`danger_tier=2` staging)
     * Southern Digsite gate -> Digsite Barge -> Fossil Island
     * Dwarf Cannon camp south gate
     * W330 PoH hub multi-modal routing
   - Requirements (skills/quests/items/varbits) and Layer-1 `live_blocked_edges` fusion.
"""
from __future__ import annotations

import json
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from typing import Any

TOOLS_DIR = Path(__file__).resolve().parents[1]
REPO_ROOT = TOOLS_DIR.parent
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import build_world_graph
import tactical_runners as tr
import world_graph as wg


class TestTacticalRunnersIdempotencyAndFencing(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmpdir.name) / "tactical_jobs.sqlite3"

    def tearDown(self) -> None:
        self._tmpdir.cleanup()

    def test_all_four_runner_kinds_complete_and_persist_across_reconnect(self) -> None:
        mgr = tr.TacticalJobManager(db_path=self.db_path, initial_epoch=1)
        specs = {
            "combat": {"target_name": "Dagannoth mother", "max_steps": 2},
            "walk": {"waypoints": [[3253, 3420, 0], [3276, 3398, 0]]},
            "bank_ge": {"operations": [{"op": "withdraw", "item": "Shark", "qty": 10}]},
            "dialogue_modal": {"choices": ["Yes, take me there", "Continue"]},
        }
        job_ids: dict[str, str] = {}
        for kind, spec in specs.items():
            rec = mgr.start_job(kind, spec, idempotency_key=f"key-{kind}", fencing_epoch=1)
            done = mgr.wait_for_job(rec.job_id, timeout=5.0)
            self.assertEqual(done.status, tr.STATUS_COMPLETED)
            self.assertGreaterEqual(done.steps_completed, 1)
            self.assertIsNotNone(done.result)
            job_ids[kind] = done.job_id

        # Reconnect fresh manager to verify SQLite WAL durability
        reconnected = tr.TacticalJobManager(db_path=self.db_path)
        for kind, jid in job_ids.items():
            polled = reconnected.poll_job(jid)
            self.assertEqual(polled.status, tr.STATUS_COMPLETED)
            self.assertEqual(polled.kind, kind)
            self.assertEqual(polled.execution_count, 1)

        with self.assertRaises(tr.UnsupportedRunnerKindError):
            mgr.start_job("illegal_kind", {}, idempotency_key="bad-kind", fencing_epoch=1)

    def test_lost_ack_before_acceptance_reconciles_and_creates_zero_duplicates(self) -> None:
        invocations = 0
        inv_lock = threading.Lock()

        def counting_walk(ctx: tr.RunnerContext) -> dict[str, Any]:
            nonlocal invocations
            with inv_lock:
                invocations += 1
            ctx.dispatch_step("step_1", lambda: {"moved": True})
            return {"ok": True}

        mgr = tr.TacticalJobManager(
            db_path=self.db_path,
            initial_epoch=3,
            executors={"walk": counting_walk},
        )
        key = "walk-shantay-pre-accept-timeout"

        def fail_before_accept(ikey: str) -> None:
            raise tr.SubmissionTimeoutError(ikey, "lost request before durable commit")

        receipt = mgr.submit_job(
            "walk",
            {"waypoints": [[3303, 3122, 0]]},
            idempotency_key=key,
            fencing_epoch=3,
            on_before_accept=fail_before_accept,
        )
        self.assertEqual(receipt.outcome, tr.STATUS_UNKNOWN)
        self.assertIsNone(receipt.job)
        self.assertEqual(len(mgr.list_jobs()), 0)
        self.assertEqual(invocations, 0)

        # Reconcile UNKNOWN submission -> NOT_ACCEPTED, safe to resubmit
        rec = mgr.reconcile_submission_timeout(key)
        self.assertEqual(rec.outcome, tr.RECONCILE_NOT_ACCEPTED)
        self.assertFalse(rec.exists)
        self.assertTrue(rec.safe_to_resubmit)
        self.assertIsNone(rec.job)

        # Resubmit with the exact same idempotency_key -> succeeds cleanly once
        job = mgr.start_job(
            "walk",
            {"waypoints": [[3303, 3122, 0]]},
            idempotency_key=key,
            fencing_epoch=3,
        )
        done = mgr.wait_for_job(job.job_id, timeout=5.0)
        self.assertEqual(done.status, tr.STATUS_COMPLETED)
        self.assertFalse(job.deduplicated)
        self.assertEqual(len(mgr.list_jobs()), 1)
        self.assertEqual(invocations, 1)

    def test_lost_ack_after_acceptance_reconciles_and_creates_zero_duplicates(self) -> None:
        invocations = 0
        inv_lock = threading.Lock()

        def counting_bank(ctx: tr.RunnerContext) -> dict[str, Any]:
            nonlocal invocations
            with inv_lock:
                invocations += 1
            ctx.dispatch_step("withdraw_food", lambda: {"item": "Shark", "qty": 12})
            return {"withdrawn": 12}

        mgr = tr.TacticalJobManager(
            db_path=self.db_path,
            initial_epoch=4,
            executors={"bank_ge": counting_bank},
        )
        key = "bank-withdraw-post-accept-timeout"

        def fail_after_accept(record: tr.JobRecord) -> None:
            raise tr.SubmissionTimeoutError(record.idempotency_key, "lost ack after durable commit")

        receipt = mgr.submit_job(
            "bank_ge",
            {"operations": [{"op": "withdraw", "item": "Shark", "qty": 12}]},
            idempotency_key=key,
            fencing_epoch=4,
            on_after_accept=fail_after_accept,
        )
        self.assertEqual(receipt.outcome, tr.STATUS_UNKNOWN)
        self.assertIsNone(receipt.job)

        # Reconcile UNKNOWN submission -> ACCEPTED!
        reconciled = mgr.reconcile_submission_timeout(key)
        self.assertEqual(reconciled.outcome, tr.RECONCILE_ACCEPTED)
        self.assertTrue(reconciled.exists)
        self.assertFalse(reconciled.safe_to_resubmit)
        self.assertIsNotNone(reconciled.job)
        original_job_id = reconciled.job.job_id

        # Calling start_job again with same idempotency_key returns existing handle, 0 duplicates!
        retry_handle = mgr.start_job(
            "bank_ge",
            {"operations": [{"op": "withdraw", "item": "Shark", "qty": 12}]},
            idempotency_key=key,
            fencing_epoch=4,
        )
        self.assertTrue(retry_handle.deduplicated)
        self.assertEqual(retry_handle.job_id, original_job_id)

        done = mgr.wait_for_job(original_job_id, timeout=5.0)
        self.assertEqual(done.status, tr.STATUS_COMPLETED)
        self.assertEqual(len(mgr.list_jobs()), 1)
        self.assertEqual(invocations, 1)

        # Reusing same idempotency_key with different spec must fail closed
        with self.assertRaises(tr.IdempotencyConflictError):
            mgr.start_job(
                "bank_ge",
                {"operations": [{"op": "withdraw", "item": "Shark", "qty": 20}]},
                idempotency_key=key,
                fencing_epoch=4,
            )

    def test_concurrent_duplicate_start_job_race_spawns_single_job(self) -> None:
        invocations = 0
        inv_lock = threading.Lock()
        barrier = threading.Barrier(8)

        def counting_combat(ctx: tr.RunnerContext) -> dict[str, Any]:
            nonlocal invocations
            with inv_lock:
                invocations += 1
            ctx.dispatch_step("hit_1", lambda: {"dmg": 12})
            return {"ok": True}

        mgr = tr.TacticalJobManager(
            db_path=self.db_path,
            initial_epoch=2,
            executors={"combat": counting_combat},
        )
        handles: list[tr.JobRecord] = []
        handles_lock = threading.Lock()

        def racer() -> None:
            barrier.wait()
            rec = mgr.start_job(
                "combat",
                {"target_name": "Agrith Naar", "max_steps": 1},
                idempotency_key="race-same-key",
                fencing_epoch=2,
            )
            with handles_lock:
                handles.append(rec)

        threads = [threading.Thread(target=racer) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=5.0)

        self.assertEqual(len(handles), 8)
        unique_ids = {h.job_id for h in handles}
        self.assertEqual(len(unique_ids), 1)
        done = mgr.wait_for_job(next(iter(unique_ids)), timeout=5.0)
        self.assertEqual(done.status, tr.STATUS_COMPLETED)
        self.assertEqual(len(mgr.list_jobs()), 1)
        self.assertEqual(invocations, 1)

    def test_p0_epoch_jump_aborts_inflight_combat_and_walk_with_zero_stale_dispatches(self) -> None:
        combat_entered = threading.Event()
        walk_entered = threading.Event()
        release_paused_workers = threading.Event()

        stale_dispatches: list[tuple[str, int]] = []
        current_epoch_box = {"epoch": 10}

        def paused_combat(ctx: tr.RunnerContext) -> dict[str, Any]:
            ctx.dispatch_step("pre_jump_attack", lambda: {"hit": 1})
            combat_entered.set()
            # Simulate paused worker resuming AFTER P0 teleport epoch jump
            release_paused_workers.wait(timeout=5.0)
            ctx.dispatch_step(
                "must_never_run_after_jump",
                lambda: stale_dispatches.append(("combat", current_epoch_box["epoch"])) or {},
            )
            return {"completed": True}

        def paused_walk(ctx: tr.RunnerContext) -> dict[str, Any]:
            ctx.dispatch_step("pre_jump_step", lambda: {"tile": [2509, 3639, 0]})
            walk_entered.set()
            release_paused_workers.wait(timeout=5.0)
            ctx.dispatch_step(
                "must_never_walk_after_jump",
                lambda: stale_dispatches.append(("walk", current_epoch_box["epoch"])) or {},
            )
            return {"completed": True}

        mgr = tr.TacticalJobManager(
            db_path=self.db_path,
            initial_epoch=10,
            epoch_provider=lambda: current_epoch_box["epoch"],
            executors={"combat": paused_combat, "walk": paused_walk},
        )

        combat_job = mgr.start_job(
            "combat",
            {"target_name": "Dagannoth mother"},
            idempotency_key="combat-epoch-10",
            fencing_epoch=10,
        )
        walk_job = mgr.start_job(
            "walk",
            {"waypoints": [[2509, 3639, 0], [2515, 4629, 0]]},
            idempotency_key="walk-epoch-10",
            fencing_epoch=10,
        )

        self.assertTrue(combat_entered.wait(timeout=5.0))
        self.assertTrue(walk_entered.wait(timeout=5.0))

        # P0 emergency teleport jumps fencing_epoch 10 -> 11
        current_epoch_box["epoch"] = 11
        aborted = mgr.notify_epoch_jump(11, reason="p0_emergency_teleport")
        self.assertEqual({r.job_id for r in aborted}, {combat_job.job_id, walk_job.job_id})
        for r in aborted:
            self.assertEqual(r.status, tr.STATUS_ABORTED_EPOCH_JUMP)
            self.assertEqual(r.aborted_at_epoch, 11)

        # Resume paused workers -> MUST execute 0 stale dispatches
        release_paused_workers.set()
        final_combat = mgr.wait_for_job(combat_job.job_id, timeout=5.0)
        final_walk = mgr.wait_for_job(walk_job.job_id, timeout=5.0)

        self.assertEqual(final_combat.status, tr.STATUS_ABORTED_EPOCH_JUMP)
        self.assertEqual(final_walk.status, tr.STATUS_ABORTED_EPOCH_JUMP)
        self.assertEqual(stale_dispatches, [])
        self.assertEqual(len(mgr.get_dispatch_log(combat_job.job_id)), 1)
        self.assertEqual(len(mgr.get_dispatch_log(walk_job.job_id)), 1)

        # Attempting to start a new job under stale epoch 10 fails closed
        with self.assertRaises(tr.StaleEpochError):
            mgr.start_job("walk", {"waypoints": [[3200, 3200, 0]]}, idempotency_key="stale-10", fencing_epoch=10)

    def test_unexpected_modal_triggers_global_interrupted_modal_without_blind_click(self) -> None:
        step1_done = threading.Event()
        proceed_to_step2 = threading.Event()
        dispatched_steps: list[str] = []

        telemetry_state: dict[str, Any] = {"tick": 100, "modal": None}
        unexpected_modal = {
            "open": True,
            "kind": "WARNING_MODAL",
            "title": "Wilderness Ditch Warning",
            "text": "Are you sure you want to enter the Wilderness?",
            "options": ["Yes, enter the Wilderness", "No, stay safe"],
            "widget_id": 475,
        }

        def walk_with_modal_check(ctx: tr.RunnerContext) -> dict[str, Any]:
            ctx.dispatch_step("step_1", lambda: dispatched_steps.append("step_1") or {"ok": True}, tick=100)
            step1_done.set()
            proceed_to_step2.wait(timeout=5.0)
            # Telemetry now has an unexpected modal: step_2 MUST NOT dispatch!
            ctx.dispatch_step("step_2_must_not_run", lambda: dispatched_steps.append("step_2") or {"ok": True}, tick=101)
            return {"ok": True}

        mgr = tr.TacticalJobManager(
            db_path=self.db_path,
            initial_epoch=1,
            telemetry_provider=lambda: telemetry_state,
            executors={"walk": walk_with_modal_check},
        )
        job = mgr.start_job(
            "walk",
            {"waypoints": [[3100, 3520, 0], [3100, 3525, 0]]},
            idempotency_key="walk-unexpected-modal",
            fencing_epoch=1,
        )
        self.assertTrue(step1_done.wait(timeout=5.0))

        # Inject unexpected blocking modal into live telemetry before step 2
        telemetry_state["tick"] = 101
        telemetry_state["modal"] = unexpected_modal
        proceed_to_step2.set()

        final = mgr.wait_for_job(job.job_id, timeout=5.0)
        self.assertEqual(final.status, tr.STATUS_INTERRUPTED_MODAL)
        self.assertEqual(dispatched_steps, ["step_1"])
        self.assertIsNotNone(final.modal_payload)
        self.assertEqual(final.modal_payload["title"], "Wilderness Ditch Warning")
        self.assertEqual(final.modal_payload["options"], ["Yes, enter the Wilderness", "No, stay safe"])
        self.assertEqual(final.modal_payload["widget_id"], 475)

    def test_contracted_expected_modal_does_not_falsely_interrupt(self) -> None:
        desert_modal = {
            "tick": 200,
            "modal": {
                "open": True,
                "kind": "WARNING_MODAL",
                "title": "Desert Warning",
                "text": "The desert is very dangerous.",
                "options": ["Proceed regardless", "Stay here"],
            },
        }
        mgr = tr.TacticalJobManager(
            db_path=self.db_path,
            initial_epoch=1,
            telemetry_provider=lambda: desert_modal,
            async_execution=False,
        )
        rec = mgr.start_job(
            "dialogue_modal",
            {
                "choices": ["Proceed regardless"],
                "expected_modal": {
                    "title": "Desert Warning",
                    "confirm_option": "Proceed regardless",
                },
            },
            idempotency_key="shantay-expected-modal",
            fencing_epoch=1,
        )
        self.assertEqual(rec.status, tr.STATUS_COMPLETED)

    def test_cancel_job_cancels_active_and_preserves_terminal_status(self) -> None:
        started = threading.Event()
        release = threading.Event()

        def blocking_walk(ctx: tr.RunnerContext) -> dict[str, Any]:
            started.set()
            ctx.sleep(5.0)
            release.wait(timeout=5.0)
            return {"ok": True}

        mgr = tr.TacticalJobManager(
            db_path=self.db_path,
            initial_epoch=1,
            executors={"walk": blocking_walk},
        )
        job = mgr.start_job("walk", {"waypoints": [[3200, 3200, 0]]}, idempotency_key="cancel-me", fencing_epoch=1)
        self.assertTrue(started.wait(timeout=5.0))
        cancelled = mgr.cancel_job("cancel-me", reason="strategist_replan")
        self.assertEqual(cancelled.status, tr.STATUS_CANCELLED)
        self.assertEqual(cancelled.abort_reason, "strategist_replan")
        release.set()
        final = mgr.wait_for_job(job.job_id, timeout=5.0)
        self.assertEqual(final.status, tr.STATUS_CANCELLED)


class TestWorldGraphAndRouting(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.graph_path = REPO_ROOT / "data" / "world_graph.json"
        cls.graph = wg.WorldGraph.load(cls.graph_path)

    def test_committed_world_graph_matches_deterministic_builder_and_invariants(self) -> None:
        rebuilt = build_world_graph.build_world_graph()
        committed_dict = json.loads(self.graph_path.read_text(encoding="utf-8"))
        self.assertEqual(committed_dict, rebuilt.to_dict())

        # Every hazardous edge MUST declare a pre_edge_staging_tile
        hazardous = [e for e in self.graph.edges if e.danger_tier >= 1]
        self.assertGreaterEqual(len(hazardous), 4)
        for edge in hazardous:
            self.assertIsNotNone(edge.pre_edge_staging_tile, f"{edge.edge_id} missing staging tile")

        # Constructing a hazardous edge without staging tile MUST fail closed
        with self.assertRaises(ValueError):
            wg.TransitionContract(
                edge_id="bad_hazardous_edge",
                kind="STAIRS",
                src_tile=(2509, 3639, 0),
                dst_tile=(2515, 4629, 0),
                danger_tier=2,
                pre_edge_staging_tile=None,
                requirements={},
                interaction={"target_name": "Iron ladder", "action": "Climb-down"},
                cost_ticks=4,
            )

        # Verify all 12 required Fairy Rings, 4 Spirit Trees, and W330 PoH hub features exist
        for code in ("ALP", "DKR", "BIP", "CIQ", "DIS", "DJR", "CKS", "AJR", "BIQ", "AKQ", "BLR", "CIP"):
            self.assertIn(f"fairy_ring_{code.lower()}", self.graph.landmarks)
            self.assertIn(f"poh_fairy_ring_to_{code.lower()}", self.graph.edges_by_id)

        for st in ("grand_exchange", "tree_gnome_village", "gnome_stronghold", "battlefield_of_khazard"):
            self.assertIn(f"spirit_tree_{st}", self.graph.landmarks)
            self.assertIn(f"poh_spirit_tree_to_{st}", self.graph.edges_by_id)

        self.assertIn("w330_poh_ornate_pool_drink", self.graph.edges_by_id)
        self.assertIn("poh_jewellery_box_al_kharid", self.graph.edges_by_id)
        self.assertIn("poh_portal_nexus_varrock", self.graph.edges_by_id)
        self.assertIn("digsite_barge_to_fossil_island", self.graph.edges_by_id)

    def test_route_ardougne_monastery_to_shantay_pass_emits_warning_modal_gate(self) -> None:
        plan = wg.plan_global_route(
            "ardougne_monastery",
            (3304, 3115, 0),
            graph=self.graph,
            state_caps={"items": ["shantay_pass", "amulet_of_glory"]},
        )
        self.assertTrue(plan.found)
        self.assertEqual(plan.max_danger_tier_crossed, 1)
        self.assertIn((3303, 3122, 0), plan.staging_stops)

        # Find WARNING_MODAL_GATE step and verify immediate preceding PRE_EDGE_STAGING_STOP
        gate_indices = [
            i for i, s in enumerate(plan.steps)
            if s.step_type == wg.STEP_TRANSITION and s.edge_id == "shantay_pass_enter_desert"
        ]
        self.assertEqual(len(gate_indices), 1)
        idx = gate_indices[0]
        self.assertGreater(idx, 0)

        staging_step = plan.steps[idx - 1]
        self.assertEqual(staging_step.step_type, wg.STEP_PRE_EDGE_STAGING_STOP)
        self.assertEqual(staging_step.dst_tile, (3303, 3122, 0))

        gate_step = plan.steps[idx]
        self.assertEqual(gate_step.kind, "WARNING_MODAL_GATE")
        self.assertEqual(gate_step.src_tile, (3303, 3122, 0))
        self.assertEqual(gate_step.dst_tile, (3304, 3115, 0))
        assert gate_step.contract is not None
        self.assertEqual(
            gate_step.contract.interaction["expected_modal"]["confirm_option"],
            "Proceed regardless",
        )

        # Without shantay_pass (and without desert_amulet_4 or fairy rings), must fail closed
        denied = wg.plan_global_route(
            "ardougne_monastery",
            (3304, 3115, 0),
            graph=self.graph,
            state_caps={"items": ["amulet_of_glory"]},
        )
        self.assertFalse(denied.found)

    def test_route_varrock_bank_to_asyff_avoids_east_wall_dead_end(self) -> None:
        for start in ("varrock_west_bank", "varrock_east_bank", "varrock_east_wall_deadend"):
            plan = wg.plan_global_route(start, "asyff_fancy_dress_shop", graph=self.graph)
            self.assertTrue(plan.found, f"Failed routing from {start} to Asyff")

            door_steps = [
                s for s in plan.steps
                if s.step_type == wg.STEP_TRANSITION and s.edge_id == "varrock_fancy_dress_shop_door_enter"
            ]
            self.assertEqual(len(door_steps), 1, f"{start} must enter via west street door")
            self.assertEqual(door_steps[0].kind, "DOOR")
            self.assertEqual(door_steps[0].src_tile, (3276, 3398, 0))
            self.assertEqual(door_steps[0].dst_tile, (3279, 3398, 0))

            # Every WALK step must NOT cross any static wall barrier
            for step in plan.steps:
                if step.step_type == wg.STEP_WALK and step.src_tile is not None:
                    self.assertFalse(
                        self.graph.path_crosses_barrier(step.src_tile, step.dst_tile),
                        f"Walk step {step.src_tile} -> {step.dst_tile} clipped a wall barrier!",
                    )

        # If Asyff's door is live-blocked (Layer 1 locked), router refuses to clip through walls
        blocked_plan = wg.plan_global_route(
            "varrock_east_bank",
            "asyff_fancy_dress_shop",
            graph=self.graph,
            live_blocked_edges={"varrock_fancy_dress_shop_door_enter"},
        )
        self.assertFalse(blocked_plan.found)
        self.assertTrue(any("varrock_fancy_dress_shop_door_enter:live_blocked" in r for r in blocked_plan.blocked_reasons))

    def test_route_monastery_to_ape_atoll_inserts_crash_island_staging_stop(self) -> None:
        caps = {"quests": ["tree_gnome_village", "monkey_madness_i_started"]}
        plan = wg.plan_global_route(
            "ardougne_monastery",
            "ape_atoll_landing",
            graph=self.graph,
            state_caps=caps,
            max_danger_tier=2,
        )
        self.assertTrue(plan.found)
        self.assertEqual(plan.max_danger_tier_crossed, 2)
        self.assertEqual(plan.staging_stops, [(2894, 2727, 0)])

        boat_indices = [
            i for i, s in enumerate(plan.steps)
            if s.step_type == wg.STEP_TRANSITION and s.edge_id == "crash_island_to_ape_atoll"
        ]
        self.assertEqual(len(boat_indices), 1)
        idx = boat_indices[0]
        self.assertGreater(idx, 0)

        staging = plan.steps[idx - 1]
        self.assertEqual(staging.step_type, wg.STEP_PRE_EDGE_STAGING_STOP)
        self.assertEqual(staging.dst_tile, (2894, 2727, 0))
        self.assertEqual(staging.danger_tier, 2)
        self.assertEqual(staging.edge_id, "crash_island_to_ape_atoll")

        # Enforcing max_danger_tier=1 blocks Ape Atoll crossing
        capped = wg.plan_global_route(
            "ardougne_monastery",
            "ape_atoll_landing",
            graph=self.graph,
            state_caps=caps,
            max_danger_tier=1,
        )
        self.assertFalse(capped.found)

    def test_lighthouse_dagannoth_and_uzer_agrith_naar_enforce_danger_tier2_staging(self) -> None:
        # 1. Lighthouse / Dagannoth Mother via W330 PoH Fairy Ring ALP
        lh_plan = wg.plan_global_route(
            "ardougne_monastery",
            "dagannoth_mother_cavern",
            graph=self.graph,
            state_caps={
                "quests": ["fairytale_ii_started", "horror_from_the_deep_started"],
                "items": ["house_teleport_tab", "dramen_staff"],
            },
            max_danger_tier=2,
        )
        self.assertTrue(lh_plan.found)
        self.assertEqual(lh_plan.max_danger_tier_crossed, 2)
        self.assertIn((2509, 3639, 0), lh_plan.staging_stops)
        self.assertTrue(any(s.edge_id == "lighthouse_dagannoth_ladder_down" for s in lh_plan.steps))

        # 2. Uzer / Agrith-Naar boss chamber
        uzer_plan = wg.plan_global_route(
            "ardougne_monastery",
            "uzer_agrith_naar_chamber",
            graph=self.graph,
            state_caps={
                "quests": ["shadow_of_the_storm_started"],
                "items": ["amulet_of_glory", "shantay_pass", "darklight"],
            },
            max_danger_tier=2,
        )
        self.assertTrue(uzer_plan.found)
        self.assertEqual(uzer_plan.max_danger_tier_crossed, 2)
        self.assertIn((3303, 3122, 0), uzer_plan.staging_stops)  # Shantay Pass tier 1
        self.assertIn((3488, 3090, 0), uzer_plan.staging_stops)  # Uzer portal tier 2

    def test_digsite_south_gate_fossil_island_and_dwarf_cannon_gate_and_live_reroute(self) -> None:
        # Digsite South Gate -> Digsite Barge -> Fossil Island
        fossil_plan = wg.plan_global_route(
            "varrock_east_bank",
            "fossil_island_camp",
            graph=self.graph,
            state_caps={"quests": ["bone_voyage"]},
        )
        self.assertTrue(fossil_plan.found)
        edge_ids = [s.edge_id for s in fossil_plan.steps if s.edge_id]
        self.assertIn("digsite_south_gate_enter", edge_ids)
        self.assertIn("digsite_barge_to_fossil_island", edge_ids)

        # Dwarf Cannon camp south gate
        cannon_plan = wg.plan_global_route("fishing_guild", "dwarf_cannon_camp", graph=self.graph)
        self.assertTrue(cannon_plan.found)
        self.assertTrue(any(s.edge_id == "dwarf_cannon_south_gate_enter" for s in cannon_plan.steps))

        # Live blocked edge forces alternate transport seamlessly
        rerouted = wg.plan_global_route(
            "ardougne_monastery",
            (3304, 3115, 0),
            graph=self.graph,
            state_caps={"items": ["shantay_pass", "amulet_of_glory", "ring_of_dueling"]},
            live_blocked_edges={"tp_glory_al_kharid"},
        )
        self.assertTrue(rerouted.found)
        used_ids = {s.edge_id for s in rerouted.steps if s.edge_id}
        self.assertNotIn("tp_glory_al_kharid", used_ids)
        self.assertIn("tp_ring_of_dueling_emirs_arena", used_ids)
        self.assertIn("shantay_pass_enter_desert", used_ids)

    def test_varbit_and_skill_requirements_and_runelite_transports_tsv_import(self) -> None:
        # Varbit + skill gating on custom edge
        custom_edge = wg.TransitionContract(
            edge_id="custom_varbit_shortcut",
            kind="SHORTCUT",
            src_tile=(3000, 3000, 0),
            dst_tile=(3000, 3200, 0),
            danger_tier=0,
            pre_edge_staging_tile=None,
            requirements={"skills": {"agility": 50}, "varbits": {"276": {"eq": 1}}},
            interaction={"target_name": "Crevice", "action": "Squeeze-through"},
            cost_ticks=3,
        )
        small_graph = wg.WorldGraph(edges=[custom_edge])
        self.assertFalse(
            wg.plan_global_route(
                (3000, 3000, 0),
                (3000, 3200, 0),
                graph=small_graph,
                state_caps={"skills": {"agility": 49}, "varbits": {"276": 1}},
            ).found
        )
        self.assertFalse(
            wg.plan_global_route(
                (3000, 3000, 0),
                (3000, 3200, 0),
                graph=small_graph,
                state_caps={"skills": {"agility": 50}, "varbits": {"276": 0}},
            ).found
        )
        self.assertTrue(
            wg.plan_global_route(
                (3000, 3000, 0),
                (3000, 3200, 0),
                graph=small_graph,
                state_caps={"skills": {"agility": 50}, "varbits": {"276": 1}},
            ).found
        )

        # RuneLite Shortest Path transports.tsv import test
        tsv_sample = (
            "# Sample RuneLite Shortest Path transports.tsv\n"
            "Origin\tDestination\tAction\tObject name\tQuests\tSkill levels\tItems\tDuration\tDisplay info\n"
            "3137 3516 0\t3142 3513 0\tClimb-into\tUnderwall tunnel\t\t21 Agility\t\t6\tGE Agility Shortcut\n"
            "2884 3397 0\t2884 9798 0\tClimb-down\tLadder\t\t\t\t4\tTaverley Dungeon Ladder\n"
        )
        with tempfile.TemporaryDirectory() as td:
            tsv_path = Path(td) / "transports.tsv"
            tsv_path.write_text(tsv_sample, encoding="utf-8")
            merged = build_world_graph.build_world_graph(transports_tsv=tsv_path)
            self.assertEqual(merged.metadata["imported_tsv_edge_count"], 2)

            # Verify GE Agility Shortcut imported with Agility 21 requirement
            ge_edges = [e for e in merged.edges if "underwall_tunnel" in e.edge_id]
            self.assertEqual(len(ge_edges), 1)
            self.assertEqual(ge_edges[0].kind, "SHORTCUT")
            self.assertEqual(ge_edges[0].requirements.get("skills"), {"agility": 21})

            # Verify dungeon ladder (y >= 6400) automatically gets danger_tier=1 & pre_edge_staging_tile
            tav_edges = [e for e in merged.edges if e.dst_tile == (2884, 9798, 0)]
            self.assertEqual(len(tav_edges), 1)
            self.assertEqual(tav_edges[0].danger_tier, 1)
            self.assertEqual(tav_edges[0].pre_edge_staging_tile, (2884, 3397, 0))


if __name__ == "__main__":
    unittest.main()
