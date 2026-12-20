#!/usr/bin/env python3
"""Unit tests for Phase 4: Quest/Diary DAG, Deterministic Puzzle Solvers, and Exception Strategist."""
from __future__ import annotations

import json
from pathlib import Path
import sys
import tempfile
import unittest

TOOLS_DIR = Path(__file__).resolve().parent.parent
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import build_quest_dag  # noqa: E402
import puzzle_solvers  # noqa: E402
import quest_dag  # noqa: E402
import strategist_supervisor  # noqa: E402


class TestQuestDAGAndReconciliation(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.dag = quest_dag.QuestDAG.load(quest_dag.DEFAULT_DAG_PATH)

    def test_seed_dag_validates_and_contains_all_strategy_c_entries(self) -> None:
        self.assertEqual(self.dag.validate(), [])
        expected_names = {
            "Monkey Madness I",
            "Horror from the Deep",
            "Shadow of the Storm",
            "Eagles' Peak",
            "Dwarf Cannon",
            "Clock Tower",
            "Tower of Life",
            "Fairytale II - Cure a Queen",
            "Desert Treasure I",
            "Recipe for Disaster - Another Cook's Quest",
            "Recipe for Disaster - Mountain Dwarf",
            "Recipe for Disaster - Wartface & Bentnoze",
            "Recipe for Disaster - Pirate Pete",
            "Recipe for Disaster - Lumbridge Guide",
            "Recipe for Disaster - Evil Dave",
            "Recipe for Disaster - Skrach Uglogwee",
            "Recipe for Disaster - Sir Amik Varze",
            "Recipe for Disaster - King Awowogei",
            "Recipe for Disaster - Culinaromancer",
            "Animal Magnetism",
            "Death to the Dorgeshuun",
            "Big Chompy Bird Hunting",
            "The Feud",
            "Watchtower",
            "Bone Voyage",
            "Lumbridge & Draynor Medium Diary",
            "Ardougne Medium Diary",
            "Varrock Hard Diary",
        }
        loaded_names = {e.name for e in self.dag.list_entries()}
        missing = expected_names - loaded_names
        self.assertEqual(missing, set(), f"Missing Strategy C entries: {missing}")

        diaries = {e.name for e in self.dag.list_entries(kind="diary")}
        self.assertIn("Lumbridge & Draynor Medium Diary", diaries)
        self.assertIn("Ardougne Medium Diary", diaries)
        self.assertIn("Varrock Hard Diary", diaries)

    def test_topological_order_and_prereq_checks(self) -> None:
        order = self.dag.topological_order()
        self.assertLess(order.index("the_grand_tree"), order.index("monkey_madness_i"))
        self.assertLess(order.index("lost_city"), order.index("fairytale_i_growing_pains"))
        self.assertLess(
            order.index("fairytale_i_growing_pains"),
            order.index("fairytale_ii_cure_a_queen"),
        )
        self.assertLess(order.index("the_dig_site"), order.index("bone_voyage"))
        self.assertLess(order.index("rfd_start"), order.index("rfd_king_awowogei"))
        self.assertLess(order.index("rfd_king_awowogei"), order.index("rfd_culinaromancer"))

        check_fail = self.dag.check_prerequisites(
            "monkey_madness_i",
            completed_quests=["The Grand Tree"],
            skills={"prayer": 30},
        )
        self.assertFalse(check_fail.admissible)
        self.assertIn("tree_gnome_village", check_fail.missing_quests)
        self.assertEqual(check_fail.missing_skills, {"prayer": (30, 43)})

        check_pass = self.dag.check_prerequisites(
            "monkey_madness_i",
            completed_quests={
                "The Grand Tree": "FINISHED",
                "tree_gnome_village": "FINISHED",
            },
            skills={"prayer": 43},
        )
        self.assertTrue(check_pass.admissible)
        self.assertEqual(check_pass.missing_quests, ())
        self.assertEqual(check_pass.missing_skills, {})

    def test_monkey_madness_varp_365_zero_while_in_progress_returns_varbit_conflict(self) -> None:
        """Real live MM1 bug: varp 365 == 0 while IN_PROGRESS MUST NEVER reset to stage 0."""
        res = quest_dag.resolve_quest_stage(
            "Monkey Madness I",
            vars_map={"varp:365": 0},
            quest_states={"Monkey Madness I": "IN_PROGRESS"},
            inventory_names=["Prayer potion(4)", "Cooked karambwan"],
            player_tile=(3222, 3218, 0),
            dag=self.dag,
        )
        self.assertEqual(res.status, "VARBIT_CONFLICT_UNKNOWN")
        self.assertIsNone(res.stage_id)
        self.assertIsNone(res.stage)
        self.assertEqual(res.var_type, "varp")
        self.assertEqual(res.var_id, 365)
        self.assertEqual(res.raw_var, 0)
        self.assertTrue(any(c["kind"] == "zero_var_in_progress_conflict" for c in res.conflicts))

    def test_monkey_madness_varp_365_zero_with_ape_atoll_or_sigil_conflict(self) -> None:
        """Even without quest_states, Ape Atoll / Crash Island / talisman / sigil block stage-0 reset."""
        # Ape Atoll surface tile
        res_ape = quest_dag.resolve_quest_stage(
            "monkey_madness_i",
            vars_map={"varp": {365: 0}},
            quest_states={},
            inventory_names=["Superantipoison(4)"],
            player_tile=(2760, 2770, 0),
            dag=self.dag,
        )
        self.assertEqual(res_ape.status, "VARBIT_CONFLICT_UNKNOWN")
        self.assertTrue(any(c["kind"] == "in_progress_zone" for c in res_ape.conflicts))

        # Crash Island tile
        res_crash = quest_dag.resolve_quest_stage(
            "monkey_madness_i",
            vars_map={365: 0},
            quest_states={},
            inventory_names=[],
            player_tile={"x": 2905, "y": 2720, "plane": 0},
            dag=self.dag,
        )
        self.assertEqual(res_crash.status, "VARBIT_CONFLICT_UNKNOWN")
        self.assertIn("crash_island_to_ape_atoll", res_crash.candidate_stage_ids)

        # Holding Monkey talisman / 10th squad sigil
        res_item = quest_dag.resolve_quest_stage(
            "Monkey Madness I",
            vars_map={"varp:365": 0},
            quest_states={},
            inventory_names=["Monkey talisman", "10th squad sigil"],
            player_tile=(3164, 3487, 0),
            dag=self.dag,
        )
        self.assertEqual(res_item.status, "VARBIT_CONFLICT_UNKNOWN")
        self.assertTrue(any(c["kind"] == "in_progress_inventory_items" for c in res_item.conflicts))
        self.assertIn("defeat_jungle_demon", res_item.candidate_stage_ids)

    def test_monkey_madness_genuinely_not_started_and_late_stage_resolve_cleanly(self) -> None:
        res0 = quest_dag.resolve_quest_stage(
            "Monkey Madness I",
            vars_map={"varp:365": 0},
            quest_states={"Monkey Madness I": "NOT_STARTED"},
            inventory_names=["Teleport to house"],
            player_tile=(2465, 3496, 0),
            dag=self.dag,
        )
        self.assertEqual(res0.status, "RESOLVED")
        self.assertEqual(res0.stage_id, "start_narnode")

        res7 = quest_dag.resolve_quest_stage(
            "Monkey Madness I",
            vars_map={"varp:365": 7},
            quest_states={"Monkey Madness I": "IN_PROGRESS"},
            inventory_names=["10th squad sigil", "Prayer potion(4)", "Cooked karambwan"],
            player_tile=(2715, 9160, 1),
            dag=self.dag,
        )
        self.assertEqual(res7.status, "RESOLVED")
        self.assertEqual(res7.stage_id, "defeat_jungle_demon")
        self.assertEqual(res7.encounter_contract["danger_tier"], 3)

    def test_dwarf_cannon_fences_done_with_dwarf_remains_reports_to_lawgof_before_crate(self) -> None:
        """Dwarf Cannon: fences done + Dwarf remains in inv -> report to Captain Lawgof before crate search."""
        for varp_val in (2, 3, 4):
            res = quest_dag.resolve_quest_stage(
                "Dwarf Cannon",
                vars_map={"varp:0": varp_val},
                quest_states={"Dwarf Cannon": "IN_PROGRESS"},
                inventory_names=["Hammer", "Dwarf remains"],
                player_tile=(2570, 3443, 0),
                dag=self.dag,
            )
            self.assertEqual(res.status, "RESOLVED", f"Failed at varp 0 == {varp_val}")
            self.assertEqual(res.stage_id, "return_dwarf_remains")
            assert res.stage is not None
            self.assertEqual(res.stage.target_npc_or_object, "Captain Lawgof")
            self.assertEqual(res.stage.next_stage_id, "search_goblin_cave_crate")

        # Without Dwarf remains at varp 3 -> climb watchtower first
        res_tower = quest_dag.resolve_quest_stage(
            "Dwarf Cannon",
            vars_map={"varp:0": 3},
            quest_states={"Dwarf Cannon": "IN_PROGRESS"},
            inventory_names=["Hammer"],
            player_tile=(2567, 3459, 0),
            dag=self.dag,
        )
        self.assertEqual(res_tower.status, "RESOLVED")
        self.assertEqual(res_tower.stage_id, "check_watchtower")

        # After handing remains to Lawgof (varp 4 or 5, remains gone) -> search goblin cave crate
        res_crate = quest_dag.resolve_quest_stage(
            "Dwarf Cannon",
            vars_map={"varp:0": 5},
            quest_states={"Dwarf Cannon": "IN_PROGRESS"},
            inventory_names=["Hammer"],
            player_tile=(2571, 9850, 0),
            dag=self.dag,
        )
        self.assertEqual(res_crate.status, "RESOLVED")
        self.assertEqual(res_crate.stage_id, "search_goblin_cave_crate")
        assert res_crate.stage is not None
        self.assertEqual(res_crate.stage.target_npc_or_object, "Crate")

        # Complete at varp 11
        res_done = quest_dag.resolve_quest_stage(
            "Dwarf Cannon",
            vars_map={"varp:0": 11},
            quest_states={"Dwarf Cannon": "FINISHED"},
            inventory_names=[],
            player_tile=(2567, 3459, 0),
            dag=self.dag,
        )
        self.assertEqual(res_done.status, "COMPLETE")

    def test_runelite_quest_helper_metadata_importer_json_and_java(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            # 1. JSON export import
            json_src = td_path / "runelite_export.json"
            json_src.write_text(
                json.dumps(
                    [
                        {
                            "name": "Waterfall Quest",
                            "var_type": "varp",
                            "var_id": 65,
                            "complete_value": 10,
                        }
                    ]
                ),
                encoding="utf-8",
            )
            # 2. Java QuestHelper source import
            java_dir = td_path / "java_helpers"
            java_dir.mkdir()
            (java_dir / "FremennikTrials.java").write_text(
                """
                public class FremennikTrials extends BasicQuestHelper {
                    Requirement r = new VarplayerRequirement(347, 10);
                }
                """,
                encoding="utf-8",
            )
            dag = build_quest_dag.build_dag(runelite_sources=[json_src, java_dir])
            self.assertEqual(dag.validate(), [])
            self.assertIsNotNone(dag.get("waterfall_quest"))
            self.assertIsNotNone(dag.get("fremennik_trials"))
            self.assertEqual(dag.get("fremennik_trials").var_id, 347)


class TestDeterministicPuzzleSolvers(unittest.TestCase):
    def test_tower_of_life_pipe_machine_bfs_solver_all_five_piece_types(self) -> None:
        scrambled_pieces = [
            {"piece_id": "p_cap", "piece_type": "valve_cap", "current_slot": None, "current_rotation": 270},
            {"piece_id": "p_t", "piece_type": "t_junction", "current_slot": None, "current_rotation": 90},
            {"piece_id": "p_straight", "piece_type": "straight", "current_slot": None, "current_rotation": 90},
            {"piece_id": "p_cross", "piece_type": "cross", "current_slot": None, "current_rotation": 0},
            {"piece_id": "p_elbow", "piece_type": "elbow", "current_slot": None, "current_rotation": 0},
        ]
        sol = puzzle_solvers.solve_tower_of_life_pipes(scrambled_pieces)
        self.assertTrue(sol.solved, sol.summary)
        self.assertGreater(len(sol.steps), 5)
        self.assertEqual(sol.steps[-1].action, "confirm_pipe_machine")

        # Independently verify the returned assignment has zero leaks & full inlet->outlet flow
        assignments = {
            sid: (info["piece_type"], info["rotation"])
            for sid, info in sol.metadata["assignments"].items()
        }
        ok, reason = puzzle_solvers.verify_tower_of_life_solution(
            puzzle_solvers.DEFAULT_TOWER_OF_LIFE_BOARD, assignments
        )
        self.assertTrue(ok, reason)
        self.assertEqual(reason, "valid_zero_leak_flow")

        # Determinism check: identical input produces identical step sequence
        sol2 = puzzle_solvers.solve_puzzle(
            "tower_of_life_pipes", {"pieces": scrambled_pieces}
        )
        self.assertEqual(sol.to_dict(), sol2.to_dict())

    def test_tower_of_life_skips_already_correct_pieces_and_detects_unsolvable(self) -> None:
        # Place 4 of 5 pieces already correctly, leave only elbow rotated wrongly
        almost_done = [
            {"piece_id": "p0", "piece_type": "straight", "current_slot": "S0", "current_rotation": 0},
            {"piece_id": "p1", "piece_type": "cross", "current_slot": "S1", "current_rotation": 0},
            {"piece_id": "p2", "piece_type": "elbow", "current_slot": "S2", "current_rotation": 90},
            {"piece_id": "p3", "piece_type": "t_junction", "current_slot": "S3", "current_rotation": 270},
            {"piece_id": "p4", "piece_type": "valve_cap", "current_slot": "S4", "current_rotation": 90},
        ]
        sol = puzzle_solvers.solve_tower_of_life_pipes(almost_done)
        self.assertTrue(sol.solved)
        # Should only touch p2 (select + 1 rotate_cw) + confirm_pipe_machine = 3 steps!
        self.assertEqual([s.action for s in sol.steps], ["select_piece", "rotate_cw", "confirm_pipe_machine"])

        unsolvable = [
            {"piece_id": f"c{i}", "piece_type": "valve_cap", "current_slot": None, "current_rotation": 0}
            for i in range(5)
        ]
        bad = puzzle_solvers.solve_tower_of_life_pipes(unsolvable)
        self.assertFalse(bad.solved)

    def test_clock_tower_remaining_three_cogs_with_bucket_cooling_and_poison(self) -> None:
        """Clock Tower: 1 cog already installed ('red'), plan remaining 3 (black, white, blue)."""
        sol = puzzle_solvers.plan_clock_tower_cogs(
            installed_cogs=["red"],
            inventory_names=["Bucket of water", "Monkfish"],
            equipped_names=["Boots of lightness"],
            rat_poison_applied=False,
        )
        self.assertTrue(sol.solved)
        self.assertEqual(sol.metadata["installed_cogs"], ["red"])
        self.assertEqual(sol.metadata["remaining_cogs"], ["black", "white", "blue"])
        self.assertEqual(sol.metadata["cooling_method"], "bucket_of_water")
        self.assertTrue(sol.metadata["poison_path_needed"])

        # Verify red cog is NOT touched
        targets = [s.target for s in sol.steps]
        self.assertNotIn("Red cog", targets)
        self.assertNotIn("Red clock spindle", targets)

        # Verify Bucket of water cooling step precedes picking up Black cog
        cool_idx = next(
            i for i, s in enumerate(sol.steps)
            if s.action == "use_item_on_object" and s.target == "Black cog"
            and s.parameters.get("item") == "Bucket of water"
        )
        pickup_black_idx = next(
            i for i, s in enumerate(sol.steps)
            if s.action == "pickup_ground_item" and s.target == "Black cog"
        )
        self.assertLess(cool_idx, pickup_black_idx)

        # Verify Rat poison -> Food trough precedes picking up White cog
        poison_idx = next(
            i for i, s in enumerate(sol.steps)
            if s.action == "use_item_on_object" and s.target == "Food trough"
        )
        pickup_white_idx = next(
            i for i, s in enumerate(sol.steps)
            if s.action == "pickup_ground_item" and s.target == "White cog"
        )
        self.assertLess(poison_idx, pickup_white_idx)

        # Ends with Brother Kojo
        self.assertEqual(sol.steps[-1].action, "talk_to_npc")
        self.assertEqual(sol.steps[-1].target, "Brother Kojo")

    def test_clock_tower_ice_gloves_and_carried_cog_priority(self) -> None:
        sol = puzzle_solvers.solve_puzzle(
            "clock_tower_cogs",
            {
                "installed_cogs": ["red"],
                "inventory_names": ["Blue cog", "Ice gloves"],
                "rat_poison_applied": True,
            },
        )
        self.assertTrue(sol.solved)
        # Must install carried Blue cog FIRST before fetching Black/White!
        self.assertEqual(sol.metadata["carried_cog"], "blue")
        self.assertEqual(sol.metadata["remaining_cogs"][0], "blue")
        self.assertEqual(sol.metadata["cooling_method"], "equip_ice_gloves")
        self.assertFalse(sol.metadata["poison_path_needed"])
        # No bucket cooling step when Ice gloves are present
        self.assertFalse(
            any(s.parameters.get("item") == "Bucket of water" for s in sol.steps)
        )

    def test_generic_solvers_fairy_ring_light_box_and_slider(self) -> None:
        # Fairy Ring: A-I-P -> D-K-R (D is 1 CCW from A, K is 2 from I, R is 2 from P)
        fr = puzzle_solvers.solve_puzzle(
            "fairy_ring_router", {"target_code": "DKR", "current_dials": ("A", "I", "P")}
        )
        self.assertTrue(fr.solved)
        self.assertEqual(fr.steps[0].action, "rotate_ccw")
        self.assertEqual(fr.steps[0].parameters["new_letter"], "D")
        self.assertEqual(fr.steps[-1].action, "confirm_teleport")

        # Light-Box: 4 lights, solvable GF(2) toggle instance (B ^ C = {0, 2, 3})
        initial = [0, 1, 0, 0]
        masks = {"A": [0, 2], "B": [1, 3], "C": [0, 1, 2], "D": [2, 3]}
        lb = puzzle_solvers.solve_puzzle(
            "light_box", {"initial_lights": initial, "button_masks": masks}
        )
        self.assertTrue(lb.solved)
        # Apply returned buttons and verify every light ends ON (1)
        state = list(initial)
        for btn in lb.metadata["buttons"]:
            for idx in masks[btn]:
                state[idx] ^= 1
        self.assertEqual(state, [1, 1, 1, 1])

        # Unsolvable Light-Box instance cleanly returns solved=False
        lb_unsolvable = puzzle_solvers.solve_puzzle(
            "light_box",
            {"initial_lights": [0, 1, 0, 0], "button_masks": {"A": [0, 2], "B": [1, 3]}},
        )
        self.assertFalse(lb_unsolvable.solved)

        # Sliding Puzzle: solvable 3x3 & unsolvable parity check
        solvable_3x3 = [
            [1, 2, 3],
            [4, 5, 6],
            [0, 7, 8],
        ]
        sl = puzzle_solvers.solve_puzzle("sliding_puzzle", {"board": solvable_3x3})
        self.assertTrue(sl.solved)
        self.assertEqual(len(sl.steps), 2)
        self.assertEqual([s.parameters["tile_value"] for s in sl.steps], [7, 8])

        unsolvable_3x3 = [
            [1, 2, 3],
            [4, 5, 6],
            [8, 7, 0],
        ]
        sl_bad = puzzle_solvers.solve_puzzle("sliding_puzzle", {"board": unsolvable_3x3})
        self.assertFalse(sl_bad.solved)
        self.assertEqual(sl_bad.metadata.get("reason"), "unsolvable_parity")


class TestExceptionDrivenStrategistSupervisor(unittest.TestCase):
    def test_routine_clear_state_dispatches_runner_with_zero_cloud_calls(self) -> None:
        dag = quest_dag.QuestDAG.load(quest_dag.DEFAULT_DAG_PATH)
        qres = quest_dag.resolve_quest_stage(
            "Dwarf Cannon",
            vars_map={"varp:0": 3},
            quest_states={"Dwarf Cannon": "IN_PROGRESS"},
            inventory_names=["Hammer", "Dwarf remains"],
            player_tile=(2570, 3443, 0),
            dag=dag,
        )
        decision = strategist_supervisor.next_supervisor_decision(
            ledger_view={"plan_version": 42, "fencing_epoch": 7, "tick": 1005},
            objective_queue=[
                {"id": "dwarf_cannon", "kind": "quest", "plan_version": 42, "admissible": True}
            ],
            active_job_status=None,
            quest_resolution=qres,
        )
        self.assertEqual(decision.action, "dispatch_runner")
        self.assertFalse(decision.cloud_escalation)
        self.assertEqual(decision.llm_calls, 0)
        self.assertFalse(decision.allow_game_image)
        assert decision.runner_dispatch is not None
        self.assertEqual(decision.runner_dispatch["stage_id"], "return_dwarf_remains")
        self.assertEqual(decision.runner_dispatch["target_npc_or_object"], "Captain Lawgof")
        self.assertTrue(decision.runner_dispatch["idempotency_key"].startswith("p4_dwarf_cannon_"))

        # Healthy running job -> poll_runner with 0 LLM calls
        poll = strategist_supervisor.next_supervisor_decision(
            ledger_view={"plan_version": 42, "fencing_epoch": 7, "tick": 1006},
            objective_queue=[{"id": "dwarf_cannon", "plan_version": 42, "admissible": True}],
            active_job_status={"job_id": "job-1", "status": "RUNNING", "runner_kind": "quest_stage_runner"},
            quest_resolution=qres,
        )
        self.assertEqual(poll.action, "poll_runner")
        self.assertFalse(poll.cloud_escalation)
        self.assertEqual(poll.llm_calls, 0)

        # Puzzle stage dispatches deterministic puzzle_solver_runner locally with 0 LLM calls
        tol_res = quest_dag.resolve_quest_stage(
            "Tower of Life",
            vars_map={"varbit:3337": 6},
            quest_states={"Tower of Life": "IN_PROGRESS"},
            inventory_names=["Hammer", "Saw"],
            player_tile=(2649, 3220, 1),
            dag=dag,
        )
        self.assertEqual(tol_res.status, "RESOLVED")
        tol_dec = strategist_supervisor.next_supervisor_decision(
            ledger_view={"plan_version": 42, "fencing_epoch": 7, "tick": 1007},
            objective_queue=[{"id": "tower_of_life", "plan_version": 42, "admissible": True}],
            active_job_status=None,
            quest_resolution=tol_res,
        )
        self.assertEqual(tol_dec.action, "dispatch_runner")
        self.assertEqual(tol_dec.llm_calls, 0)
        assert tol_dec.runner_dispatch is not None
        self.assertEqual(tol_dec.runner_dispatch["runner_kind"], "puzzle_solver_runner")
        self.assertEqual(tol_dec.runner_dispatch["puzzle_solver"], "tower_of_life_pipes")

    def test_varbit_conflict_and_interrupted_modal_escalate_and_write_deterministic_fixtures(self) -> None:
        dag = quest_dag.QuestDAG.load(quest_dag.DEFAULT_DAG_PATH)
        mm_conflict = quest_dag.resolve_quest_stage(
            "Monkey Madness I",
            vars_map={"varp:365": 0},
            quest_states={"Monkey Madness I": "IN_PROGRESS"},
            inventory_names=["Monkey talisman"],
            player_tile=(2760, 2770, 0),
            dag=dag,
        )
        self.assertEqual(mm_conflict.status, "VARBIT_CONFLICT_UNKNOWN")

        with tempfile.TemporaryDirectory() as td:
            # 1. VARBIT_CONFLICT_UNKNOWN escalation + automatic deterministic fixture
            d_conflict = strategist_supervisor.next_supervisor_decision(
                ledger_view={"plan_version": 12, "fencing_epoch": 3, "tick": 500},
                objective_queue=[{"id": "monkey_madness_i", "plan_version": 12, "admissible": True}],
                active_job_status=None,
                quest_resolution=mm_conflict,
                strategist_model="gpt-6.3-astra",
                fixture_dir=td,
            )
            self.assertEqual(d_conflict.action, "escalate_strategist")
            self.assertTrue(d_conflict.cloud_escalation)
            self.assertEqual(d_conflict.exception_kind, "VARBIT_CONFLICT_UNKNOWN")
            self.assertFalse(d_conflict.allow_game_image)
            self.assertIsNotNone(d_conflict.fixture_path)

            fixture_p = Path(d_conflict.fixture_path)
            self.assertTrue(fixture_p.exists())
            first_bytes = fixture_p.read_bytes()

            # Re-running writes identical deterministic fixture path & bytes
            d_conflict_2 = strategist_supervisor.next_supervisor_decision(
                ledger_view={"plan_version": 12, "fencing_epoch": 3, "tick": 500},
                objective_queue=[{"id": "monkey_madness_i", "plan_version": 12, "admissible": True}],
                active_job_status=None,
                quest_resolution=mm_conflict,
                strategist_model="gpt-6.3-astra",
                fixture_dir=td,
            )
            self.assertEqual(d_conflict_2.fixture_path, d_conflict.fixture_path)
            self.assertEqual(fixture_p.read_bytes(), first_bytes)

            # Replay fixture verifies cleanly
            ok, replayed, _ = strategist_supervisor.replay_transition_fixture(fixture_p)
            self.assertTrue(ok)
            self.assertEqual(replayed.exception_kind, "VARBIT_CONFLICT_UNKNOWN")

            # 2. INTERRUPTED_MODAL escalation (allow_game_image MUST be False)
            d_modal = strategist_supervisor.next_supervisor_decision(
                ledger_view={"plan_version": 12, "fencing_epoch": 3, "tick": 505},
                objective_queue=[{"id": "clock_tower", "plan_version": 12, "admissible": True}],
                active_job_status={
                    "job_id": "job-99",
                    "status": "INTERRUPTED_MODAL",
                    "runner_kind": "walk",
                    "reason": "Wilderness/dungeon warning modal appeared unexpectedly",
                },
                quest_resolution=None,
                fixture_dir=td,
            )
            self.assertEqual(d_modal.action, "escalate_strategist")
            self.assertEqual(d_modal.exception_kind, "INTERRUPTED_MODAL")
            self.assertFalse(d_modal.allow_game_image)
            self.assertIsNotNone(d_modal.fixture_path)
            ok_modal, _, _ = strategist_supervisor.replay_transition_fixture(d_modal.fixture_path)
            self.assertTrue(ok_modal)

            # 3. NOVEL_UNMAPPED_UI is the SOLE exception allowing game_image=True
            d_ui = strategist_supervisor.next_supervisor_decision(
                ledger_view={"plan_version": 12, "fencing_epoch": 3, "tick": 510},
                objective_queue=[{"id": "tower_of_life", "plan_version": 12, "admissible": True}],
                active_job_status={
                    "job_id": "job-101",
                    "status": "NOVEL_UNMAPPED_UI",
                    "runner_kind": "puzzle_solver_runner",
                    "reason": "Unknown widget group 99999 without mapped boxes",
                },
                quest_resolution=None,
                fixture_dir=td,
            )
            self.assertEqual(d_ui.action, "escalate_strategist")
            self.assertEqual(d_ui.exception_kind, "NOVEL_UNMAPPED_UI")
            self.assertTrue(d_ui.allow_game_image)
            assert d_ui.strategist_packet is not None
            self.assertTrue(d_ui.strategist_packet["allow_game_image"])

    def test_objective_inadmissible_and_ambiguous_state_escalations(self) -> None:
        # Stale plan_version rejects objective -> OBJECTIVE_INADMISSIBLE
        d_stale = strategist_supervisor.next_supervisor_decision(
            ledger_view={"plan_version": 99, "fencing_epoch": 4},
            objective_queue=[
                {"id": "desert_treasure_i", "plan_version": 98, "admissible": True}
            ],
            active_job_status=None,
            quest_resolution=None,
        )
        self.assertEqual(d_stale.action, "escalate_strategist")
        self.assertEqual(d_stale.exception_kind, "OBJECTIVE_INADMISSIBLE")
        self.assertFalse(d_stale.allow_game_image)

        # Submission timeout UNKNOWN -> AMBIGUOUS_STATE (never blind retry)
        d_timeout = strategist_supervisor.next_supervisor_decision(
            ledger_view={"plan_version": 99, "fencing_epoch": 4},
            objective_queue=[{"id": "bank_restock", "plan_version": 99, "admissible": True}],
            active_job_status={
                "job_id": "job-bank-7",
                "status": "SUBMISSION_TIMEOUT_UNKNOWN",
                "idempotency_key": "p4_bank_restock_abc123",
            },
            quest_resolution=None,
        )
        self.assertEqual(d_timeout.action, "escalate_strategist")
        self.assertEqual(d_timeout.exception_kind, "AMBIGUOUS_STATE")
        self.assertFalse(d_timeout.allow_game_image)

        # Explicit record_failed_transition_fixture API contract
        with tempfile.TemporaryDirectory() as td:
            p1 = strategist_supervisor.record_failed_transition_fixture(
                td,
                incident_kind="INTERRUPTED_MODAL",
                pre_state={"tick": 1200, "tile": [2568, 3242, 0]},
                intent={"action": "interact", "target": "Ladder"},
                observed_outcome={"modal": "Warning: dangerous area"},
            )
            p2 = strategist_supervisor.record_failed_transition_fixture(
                td,
                incident_kind="INTERRUPTED_MODAL",
                pre_state={"tile": [2568, 3242, 0], "tick": 1200},
                intent={"target": "Ladder", "action": "interact"},
                observed_outcome={"modal": "Warning: dangerous area"},
            )
            self.assertEqual(p1, p2)
            doc = json.loads(p1.read_text(encoding="utf-8"))
            self.assertEqual(doc["incident_kind"], "INTERRUPTED_MODAL")
            self.assertFalse(doc["expected"]["allow_game_image"])


if __name__ == "__main__":
    unittest.main()
