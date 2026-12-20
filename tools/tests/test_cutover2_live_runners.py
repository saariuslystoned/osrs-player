#!/usr/bin/env python3
"""Cutover 2 tests: live async tactical runners (`walk`, `bank_ge`, `combat`, `dialogue_modal`)."""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any, Dict, List

_TOOLS_DIR = Path(__file__).resolve().parent.parent
if str(_TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(_TOOLS_DIR))

import live_runners  # noqa: E402
import state_ledger  # noqa: E402
import tactical_runners as tr  # noqa: E402
import world_graph as wg  # noqa: E402


class FakeLiveRpc:
    def __init__(self, snap: Dict[str, Any], equipment: Any = None, quests: Any = None) -> None:
        self._snap = dict(snap)
        self._equipment = equipment if equipment is not None else {"equipment": {}}
        self._quests = quests if quests is not None else {"quests": []}

    def snapshot(self) -> Dict[str, Any]:
        return dict(self._snap)

    def equipment(self) -> Any:
        return self._equipment

    def get(self, endpoint: str) -> Any:
        if endpoint == "/v1/quests":
            return self._quests
        if endpoint == "/v1/equipment":
            return self._equipment
        return {}


class TestCutover2LiveRunners(unittest.TestCase):
    def test_walk_runner_stages_and_blocks_unprepared_ape_atoll_with_zero_crossing_clicks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fast_calls: List[Dict[str, Any]] = []
            # Unprepared player on Crash Island staging tile targeting Ape Atoll
            snap = {
                "logged_in": True,
                "tick": 5000,
                "player": {"tile": [2893, 2726, 0], "hp": 36, "max_hp": 36, "prayer": 43, "max_prayer": 43},
                "inventory": [
                    {"name": "Salmon", "qty": 1, "actions": ["Eat"]},
                ],
                "bank_cache": {"items": [{"id": 995, "name": "Coins", "qty": 1_000_000}]},
                "combat": {"in_combat": False, "attackers": []},
            }
            rpc = FakeLiveRpc(snap)
            ledger = state_ledger.StateLedger(Path(tmp) / "ledger.sqlite")

            # Synthetic 1-edge graph with danger_tier=2 crossing into Ape Atoll
            graph = wg.WorldGraph(
                edges=[
                    wg.TransitionContract(
                        edge_id="crash_island_to_ape_atoll",
                        kind="CHARTER_BOAT",
                        src_tile=(2893, 2726, 0),
                        dst_tile=(2784, 2716, 0),
                        danger_tier=2,
                        pre_edge_staging_tile=(2893, 2726, 0),
                        requirements={},
                        cost_ticks=6,
                        interaction={"target": "Waydar", "contract_id": "ape_atoll"},
                    )
                ],
                landmarks={"crash_island": (2893, 2726, 0), "ape_atoll": (2784, 2716, 0)},
            )

            def fake_fast_step(mode: str, **kwargs: Any) -> Dict[str, Any]:
                fast_calls.append({"mode": mode, **kwargs})
                return {"status": "completed", "mode": mode}

            executors = live_runners.build_live_executors(
                rpc=rpc,
                ledger=ledger,
                world_graph_obj=graph,
                fast_step_fn=fake_fast_step,
            )
            mgr = tr.TacticalJobManager(
                db_path=Path(tmp) / "jobs.sqlite",
                initial_epoch=1,
                executors=executors,
                async_execution=False,
            )
            rec = mgr.start_job(
                "walk",
                {"dest": [2784, 2716, 0]},
                idempotency_key="walk-ape-unprepared-1",
                fencing_epoch=1,
            )
            # Charter v6 outcome separation: admission_denied MUST NOT masquerade as COMPLETED!
            self.assertEqual(rec.status, tr.STATUS_FAILED)
            self.assertIsNotNone(rec.result)
            self.assertEqual(rec.result["status"], "admission_denied")
            self.assertTrue(rec.result["restock_needed"])
            self.assertEqual(rec.result["contract_id"], "ape_atoll")
            # Zero fast_step calls dispatched across the hazardous edge!
            self.assertEqual(fast_calls, [])

            # Now kit the player properly -> crossing executes cleanly!
            rpc._snap["inventory"] = (
                [{"name": "Cooked karambwan", "qty": 1, "actions": ["Eat"]} for _ in range(12)]
                + [{"name": "Prayer potion(4)", "qty": 1, "actions": ["Drink"]} for _ in range(3)]
                + [{"name": "Superantipoison(4)", "qty": 1, "actions": ["Drink"]}]
                + [{"name": "Varrock teleport", "qty": 2, "actions": ["Break"]}]
            )
            rec_ok = mgr.start_job(
                "walk",
                {"dest": [2784, 2716, 0]},
                idempotency_key="walk-ape-kitted-1",
                fencing_epoch=1,
            )
            self.assertEqual(rec_ok.status, tr.STATUS_COMPLETED)
            self.assertEqual(rec_ok.result["status"], "completed")
            self.assertEqual(len(fast_calls), 1)
            self.assertEqual(fast_calls[0]["mode"], "travel")

    def test_combat_runner_multi_slice_and_p0_epoch_jump_abort(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rpc = FakeLiveRpc({"logged_in": True, "tick": 6000, "player": {"tile": [2515, 4645, 0], "hp": 36}})
            slice_count = 0

            def fake_combat(**kwargs: Any) -> Dict[str, Any]:
                nonlocal slice_count
                slice_count += 1
                if slice_count < 3:
                    return {"status": "time_budget_reached", "casts_confirmed": 4}
                return {"status": "target_dead", "reason": "target_dead", "casts_confirmed": 2}

            executors = live_runners.build_live_executors(rpc=rpc, combat_fn=fake_combat)
            mgr = tr.TacticalJobManager(
                db_path=Path(tmp) / "jobs.sqlite",
                initial_epoch=2,
                executors=executors,
                async_execution=False,
            )
            rec = mgr.start_job(
                "combat",
                {"spell": "Water Blast", "target_name": "Dagannoth mother", "max_total_seconds": 90, "slice_seconds": 20},
                idempotency_key="boss-dm-1",
                fencing_epoch=2,
            )
            self.assertEqual(rec.status, tr.STATUS_COMPLETED)
            self.assertEqual(rec.result["status"], "target_dead")
            self.assertEqual(rec.result["slices_completed"], 3)
            self.assertEqual(rec.result["total_casts"], 10)

            # Now simulate P0 emergency teleport bumping epoch mid-boss-fight!
            live_epoch = [2]
            slices_before_abort = [0]

            def fake_combat_with_p0(**kwargs: Any) -> Dict[str, Any]:
                slices_before_abort[0] += 1
                if slices_before_abort[0] == 1:
                    # P0 guard emergency-teleports during slice 1 -> epoch bumps to 3!
                    live_epoch[0] = 3
                return {"status": "time_budget_reached", "casts_confirmed": 3}

            executors_p0 = live_runners.build_live_executors(rpc=rpc, combat_fn=fake_combat_with_p0)
            mgr_p0 = tr.TacticalJobManager(
                db_path=Path(tmp) / "jobs_p0.sqlite",
                initial_epoch=2,
                epoch_provider=lambda: live_epoch[0],
                executors=executors_p0,
                async_execution=False,
            )
            rec_abort = mgr_p0.start_job(
                "combat",
                {"spell": "Water Blast", "target_name": "Dagannoth mother", "max_total_seconds": 90, "slice_seconds": 20},
                idempotency_key="boss-dm-p0-abort",
                fencing_epoch=2,
            )
            self.assertEqual(rec_abort.status, tr.STATUS_ABORTED_EPOCH_JUMP)
            self.assertEqual(rec_abort.aborted_at_epoch, 3)
            self.assertEqual(slices_before_abort[0], 1)  # Never dispatched slice 2 after P0 jump!

    def test_bank_ge_runner_and_modal_interrupt(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rpc = FakeLiveRpc({"logged_in": True, "tick": 7000, "player": {"tile": [3164, 3487, 0], "hp": 36}})
            calls: List[Dict[str, Any]] = []

            def fake_fast_step(mode: str, **kwargs: Any) -> Dict[str, Any]:
                calls.append({"mode": mode, **kwargs})
                return {"status": "completed", "mode": mode}

            executors = live_runners.build_live_executors(rpc=rpc, fast_step_fn=fake_fast_step)
            mgr = tr.TacticalJobManager(
                db_path=Path(tmp) / "jobs_ge.sqlite",
                initial_epoch=1,
                executors=executors,
                async_execution=False,
            )
            rec = mgr.start_job(
                "bank_ge",
                {
                    "operations": [
                        {"mode": "ge", "action": "buy", "item": "Cooked karambwan", "qty": 30, "price": 750},
                        {"mode": "bank", "loadout": "Cooked karambwan:12,Prayer potion(4):3"},
                    ]
                },
                idempotency_key="restock-ape-1",
                fencing_epoch=1,
            )
            self.assertEqual(rec.status, tr.STATUS_COMPLETED)
            self.assertEqual(rec.result["operations_completed"], 2)
            self.assertEqual([c["mode"] for c in calls], ["ge", "bank"])

            # Unexpected blocking modal interrupts before dispatch!
            modal_telemetry = {
                "logged_in": True,
                "tick": 7005,
                "modal": {"open": True, "blocking": True, "title": "Wilderness Warning", "kind": "warning"},
            }
            mgr_modal = tr.TacticalJobManager(
                db_path=Path(tmp) / "jobs_modal.sqlite",
                initial_epoch=1,
                telemetry_provider=lambda: modal_telemetry,
                executors=executors,
                async_execution=False,
            )
            rec_m = mgr_modal.start_job(
                "bank_ge",
                {"loadout": "Cooked karambwan:12"},
                idempotency_key="restock-modal-1",
                fencing_epoch=1,
            )
            self.assertEqual(rec_m.status, tr.STATUS_INTERRUPTED_MODAL)
            self.assertIsNotNone(rec_m.modal_payload)

    def test_cross_process_db_cancel_stops_recorded_worker(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "jobs_cancel.sqlite"
            mgr_submit = tr.TacticalJobManager(db_path=db, initial_epoch=1, async_execution=False)
            rec = mgr_submit.start_job(
                "combat",
                {"target_name": "Goblin", "max_steps": 3},
                idempotency_key="cancel-test-1",
                fencing_epoch=1,
                spawn_worker=False,
            )
            self.assertEqual(rec.status, tr.STATUS_PENDING)
            # Another process cancels the job before worker executes
            mgr_cancel = tr.TacticalJobManager(db_path=db, initial_epoch=1, async_execution=False)
            cancelled = mgr_cancel.cancel_job(rec.job_id, reason="operator_stop")
            self.assertEqual(cancelled.status, tr.STATUS_CANCELLED)
            # Worker picks up job and observes terminal/cancelled state without dispatching
            mgr_worker = tr.TacticalJobManager(db_path=db, initial_epoch=1, async_execution=False)
            final = mgr_worker.run_recorded_job(rec.job_id)
            self.assertEqual(final.status, tr.STATUS_CANCELLED)
            self.assertEqual(final.steps_completed, 0)


if __name__ == "__main__":
    unittest.main()
