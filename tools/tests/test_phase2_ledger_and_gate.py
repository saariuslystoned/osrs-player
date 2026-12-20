#!/usr/bin/env python3
"""Unit and replay tests for Phase 2:
  - Authoritative SQLite WAL State Ledger (`tools/state_ledger.py`)
  - Pre-Edge Staged Expedition Admission Gate (`tools/admission_gate.py`)
  - Event-Driven `osrs-twin` Replanner (`tools/twin_replanner.py`)
"""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any, Dict, List

_TOOLS_DIR = Path(__file__).resolve().parent.parent
if str(_TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(_TOOLS_DIR))

import admission_gate  # noqa: E402
import state_ledger  # noqa: E402
import twin_replanner  # noqa: E402


def _make_item(
    name: str,
    *,
    qty: int = 1,
    item_id: int = 1,
    actions: List[str] | None = None,
    noted: bool = False,
) -> Dict[str, Any]:
    out: Dict[str, Any] = {
        "id": item_id,
        "name": name,
        "quantity": qty,
        "noted": noted,
    }
    if actions is not None:
        out["actions"] = actions
    return out


def _base_snapshot(
    *,
    tick: int = 100,
    tile: List[int] | None = None,
    inventory: List[Dict[str, Any]] | None = None,
    equipment: List[Dict[str, Any]] | None = None,
    skills: Dict[str, Any] | None = None,
    varbits: Dict[str, int] | None = None,
    hp: int = 40,
    max_hp: int = 40,
    prayer: int = 43,
    max_prayer: int = 43,
) -> Dict[str, Any]:
    return {
        "logged_in": True,
        "tick": tick,
        "player": {
            "world_point": tile or [3164, 3487, 0],
            "hp": hp,
            "max_hp": max_hp,
            "prayer": prayer,
            "max_prayer": max_prayer,
            "run_energy": 9500,
            "in_combat": False,
        },
        "skills": skills or {
            "Attack": {"level": 45, "xp": 65_000},
            "Strength": {"level": 35, "xp": 23_000},
            "Defence": {"level": 20, "xp": 4_500},
            "Hitpoints": {"level": 40, "xp": 38_000},
            "Prayer": {"level": 43, "xp": 52_485},
            "Magic": {"level": 35, "xp": 23_000},
        },
        "inventory": inventory if inventory is not None else [],
        "equipment": equipment if equipment is not None else [
            {"slot": "weapon", "name": "Rune scimitar", "quantity": 1},
            {"slot": "cape", "name": "Obsidian cape", "quantity": 1},
        ],
        "varbits": varbits or {"4102": 16384, "4103": 0},
    }


class TestPhase2ReplayIncidents(unittest.TestCase):
    """Exact incident replay tests proving Phase 2 blocks historic failure modes."""

    def test_ape_atoll_replay_salmon_no_prayer_no_escape_stale_12m_floor(self) -> None:
        """Ape Atoll replay: Salmon + 0 prayer pots + 0 escape tab + stale 12M GP floor
        MUST be DENIED and divert to survival restock OVERRIDING the stale 12M GP floor!
        """
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "ledger.sqlite3"
            with state_ledger.StateLedger(db) as ledger:
                self.assertEqual(ledger.journal_mode(), "wal")

                # Reconcile live post-Bond account (~1.0M GP liquid) with Salmon only.
                snap = _base_snapshot(
                    tick=500,
                    tile=[2892, 2727, 0],  # Staged safely on Crash Island
                    inventory=[_make_item("Salmon", actions=["Eat"]) for _ in range(12)],
                )
                ledger.reconcile_rpc_snapshot(
                    snap,
                    bank={"liquid_gp": 1_000_000, "items": [_make_item("Coins", qty=1_000_000, item_id=995)]},
                )

                # Seed a stale active plan carrying the old 12M GP working capital floor.
                pv = ledger.get_domain_version("plan")
                saved = ledger.save_plan(
                    "stale_12m_floor_plan",
                    source_plan_version=pv,
                    trigger_event="session_start",
                    objective_queue=[{"objective_id": "quest_monkey_madness_1", "title": "MM1"}],
                    budget_policy={
                        "survival_reserve_gp": 250_000,
                        "working_capital_floor_gp": 12_000_000,
                        "discretionary_spend_gp": 0,
                        "survival_overrides_gp_floor": True,
                    },
                    tick=500,
                )
                self.assertTrue(saved["accepted"])

                decision = admission_gate.evaluate_crossing_admission(
                    "ape_atoll",
                    ledger,
                    current_tick=502,
                    fencing_epoch=7,
                    player_tile=(2892, 2727, 0),  # Crash Island staging
                    crossing_dest_tile=(2755, 2784, 0),  # Ape Atoll island
                    objective_id="quest_monkey_madness_1",
                )

                self.assertFalse(decision.admitted)
                self.assertEqual(decision.action, "divert_restock")
                self.assertEqual(decision.reason, "missing_survival_supplies")
                self.assertTrue(
                    decision.gp_floor_overridden,
                    "Survival restock MUST override the stale 12M GP floor on a 1.0M liquid bank",
                )
                self.assertGreater(decision.estimated_restock_cost_gp, 0)
                self.assertLess(decision.estimated_restock_cost_gp, 1_000_000)

                missing_kinds = {m["kind"] for m in decision.missing_supplies}
                self.assertIn("qualifying_food", missing_kinds)
                self.assertIn("combo_food", missing_kinds)
                self.assertIn("prayer_doses", missing_kinds)
                self.assertIn("one_click_escape", missing_kinds)
                self.assertIn("antipoison", missing_kinds)

                # Once properly restocked, Ape Atoll crossing MUST be admitted without
                # requiring pre-entry live NPC HP telemetry (post-entry binding only).
                stocked_inv = (
                    [_make_item("Monkfish", actions=["Eat"]) for _ in range(10)]
                    + [_make_item("Cooked karambwan", actions=["Eat"]) for _ in range(4)]
                    + [_make_item("Prayer potion(4)", actions=["Drink"]) for _ in range(2)]
                    + [_make_item("Superantipoison(4)", actions=["Drink"])]
                    + [_make_item("Varrock teleport", actions=["Break"])]
                )
                ledger.reconcile_rpc_snapshot(
                    _base_snapshot(tick=520, tile=[2892, 2727, 0], inventory=stocked_inv),
                )
                admitted = admission_gate.evaluate_crossing_admission(
                    "ape_atoll",
                    ledger,
                    current_tick=521,
                    fencing_epoch=7,
                    player_tile=(2892, 2727, 0),
                    crossing_dest_tile=(2755, 2784, 0),
                    objective_id="quest_monkey_madness_1",
                )
                self.assertTrue(admitted.admitted)
                self.assertEqual(admitted.action, "allow_crossing")
                self.assertIn("target_npc_hp", admitted.post_entry_bindings)

    def test_agrith_naar_six_trout_replay_denied(self) -> None:
        """Agrith-Naar 6-trout replay MUST be DENIED even if other supplies are present."""
        with state_ledger.StateLedger(":memory:") as ledger:
            # Bare 6-trout inventory (historic wipe scenario)
            snap = _base_snapshot(
                tick=200,
                tile=[3485, 3090, 0],  # Ruins of Uzer staging
                inventory=[_make_item("Trout", actions=["Eat"]) for _ in range(6)],
            )
            ledger.reconcile_rpc_snapshot(snap, bank={"liquid_gp": 800_000, "items": []})

            dec = admission_gate.evaluate_crossing_admission(
                "agrith_naar",
                ledger,
                current_tick=201,
                fencing_epoch=3,
                player_tile=(3485, 3090, 0),
                crossing_dest_tile=(2730, 4900, 0),
            )
            self.assertFalse(dec.admitted)
            self.assertEqual(dec.action, "divert_restock")
            missing_kinds = {m["kind"] for m in dec.missing_supplies}
            self.assertIn("qualifying_food", missing_kinds)
            self.assertIn("combo_food", missing_kinds)
            self.assertIn("prayer_doses", missing_kinds)
            self.assertIn("one_click_escape", missing_kinds)
            self.assertIn("required_gear", missing_kinds)

            # Even WITH Silverlight + prayer pots + karambwan + escape tab, 6 trout is STILL denied!
            partial_inv = (
                [_make_item("Trout", actions=["Eat"]) for _ in range(6)]
                + [_make_item("Cooked karambwan", actions=["Eat"]) for _ in range(2)]  # only 36 HP
                + [_make_item("Prayer potion(4)", actions=["Drink"]) for _ in range(2)]
                + [_make_item("Varrock teleport", actions=["Break"])]
                + [_make_item("Silverlight", actions=["Wield"])]
            )
            ledger.reconcile_rpc_snapshot(
                _base_snapshot(tick=210, tile=[3485, 3090, 0], inventory=partial_inv),
            )
            dec2 = admission_gate.evaluate_crossing_admission(
                "agrith_naar",
                ledger,
                current_tick=211,
                fencing_epoch=3,
                player_tile=(3485, 3090, 0),
                crossing_dest_tile=(2730, 4900, 0),
            )
            self.assertFalse(dec2.admitted)
            self.assertEqual([m["kind"] for m in dec2.missing_supplies], ["qualifying_food"])


class TestPhase2PerDomainVersioningAndReplanner(unittest.TestCase):
    """Per-domain `plan_version` isolation, Bond shocks, and event-driven replanning."""

    def test_100_benign_ticks_do_not_invalidate_inflight_plan_but_bond_shock_does(self) -> None:
        with state_ledger.StateLedger(":memory:") as ledger:
            # Initial hydration at 12.0M GP liquid
            ledger.reconcile_rpc_snapshot(
                _base_snapshot(tick=1000),
                bank={"liquid_gp": 12_000_000, "items": [_make_item("Coins", qty=12_000_000, item_id=995)]},
            )
            v0 = ledger.get_domain_version("plan")
            self.assertGreaterEqual(v0, 1)

            # Start an async osrs-twin plan stamped with source_plan_version = v0
            inflight_plan = twin_replanner.plan_from_ledger(
                ledger, "session_start", current_tick=1000
            )
            self.assertEqual(inflight_plan.source_plan_version, v0)

            # Execute 100 benign tick/heartbeat/XP-only/position/vitals/consumable/ephemeral-varbit writes
            for i in range(1, 101):
                t = 1000 + i
                if i % 2 == 0:
                    ledger.record_heartbeat(t, player_tile=[3164 + (i % 5), 3487, 0], hp=38, prayer=40)
                else:
                    # Raw XP tick (no level-up), small coin delta (<10% & <50k), ephemeral varbit 276 toggle
                    snap = _base_snapshot(
                        tick=t,
                        tile=[3164 + (i % 5), 3487, 0],
                        hp=35 + (i % 5),
                        prayer=30 + (i % 10),
                        skills={
                            "Attack": {"level": 45, "xp": 65_000 + i * 12},
                            "Strength": {"level": 35, "xp": 23_000 + i * 4},
                            "Defence": {"level": 20, "xp": 4_500},
                            "Hitpoints": {"level": 40, "xp": 38_000 + i * 4},
                            "Prayer": {"level": 43, "xp": 52_485},
                            "Magic": {"level": 35, "xp": 23_000},
                        },
                        inventory=[_make_item("Coins", qty=1_000 + (i % 20) * 100, item_id=995)],
                        varbits={"276": 4 if (i % 2) else 8, "4103": i % 2},
                    )
                    ledger.reconcile_rpc_snapshot(snap)

            # plan_version MUST remain untouched across all 100 benign writes!
            self.assertEqual(ledger.get_domain_version("plan"), v0)
            self.assertGreaterEqual(ledger.get_domain_version("tick"), 100)
            self.assertGreater(ledger.get_domain_version("position"), 50)

            # In-flight plan MUST commit cleanly!
            commit_ok = twin_replanner.commit_plan(ledger, inflight_plan, current_tick=1100)
            self.assertTrue(commit_ok.accepted)
            self.assertEqual(commit_ok.current_plan_version, v0)

            # Draft another in-flight plan at v0, then hit the account with a >10% Bond renewal shock
            # (12.0M -> 1.0M GP).
            stale_plan = twin_replanner.plan_from_ledger(ledger, "ge_fill", current_tick=1101)
            self.assertEqual(stale_plan.source_plan_version, v0)

            res = ledger.reconcile_rpc_snapshot(
                _base_snapshot(tick=1105),
                bank={"liquid_gp": 1_000_000, "items": [_make_item("Coins", qty=1_000_000, item_id=995)]},
            )
            self.assertTrue(res["plan_bumped"])
            v1 = ledger.get_domain_version("plan")
            self.assertEqual(v1, v0 + 1)

            # Stale plan MUST be rejected (both soft result and strict exception mode)
            rejected = twin_replanner.commit_plan(ledger, stale_plan, current_tick=1106)
            self.assertFalse(rejected.accepted)
            self.assertEqual(rejected.reason, "stale_plan_version")
            self.assertEqual(rejected.source_plan_version, v0)
            self.assertEqual(rejected.current_plan_version, v1)

            with self.assertRaises(twin_replanner.PlanStaleError):
                twin_replanner.commit_plan(ledger, stale_plan, current_tick=1106, raise_on_stale=True)

            # Fresh replan on `bank_shock_gt_10pct` adapts budget dynamically to post-Bond 1.0M GP
            fresh_plan = twin_replanner.plan_from_ledger(
                ledger, "bank_shock_gt_10pct", current_tick=1107
            )
            self.assertEqual(fresh_plan.source_plan_version, v1)
            self.assertEqual(fresh_plan.budget_policy.regime, "post_bond_recovery")
            self.assertEqual(fresh_plan.budget_policy.survival_reserve_gp, 250_000)
            self.assertEqual(fresh_plan.budget_policy.working_capital_floor_gp, 500_000)
            self.assertEqual(fresh_plan.budget_policy.discretionary_spend_gp, 250_000)
            self.assertTrue(fresh_plan.budget_policy.survival_overrides_gp_floor)

            commit_fresh = twin_replanner.commit_plan(ledger, fresh_plan, current_tick=1107)
            self.assertTrue(commit_fresh.accepted)

    def test_material_transitions_bump_plan_version(self) -> None:
        """Level-up, quest change, >=50k GP shift, gear swap, reservation, and death/retreat all bump plan_version."""
        with state_ledger.StateLedger(":memory:") as ledger:
            ledger.reconcile_rpc_snapshot(
                _base_snapshot(tick=10),
                bank={"liquid_gp": 10_000_000, "items": []},
                quests={"shadow_of_the_storm": "in_progress"},
            )
            pv = ledger.get_domain_version("plan")

            # 1. Small 10k GP change (<10% and <50k) -> NO bump
            ledger.reconcile_rpc_snapshot(
                _base_snapshot(tick=11),
                bank={"liquid_gp": 9_990_000, "items": []},
            )
            self.assertEqual(ledger.get_domain_version("plan"), pv)

            # 2. >=50k GP change (60k total from 10M baseline, even though 0.6% < 10%) -> BUMP
            ledger.reconcile_rpc_snapshot(
                _base_snapshot(tick=12),
                bank={"liquid_gp": 9_940_000, "items": []},
            )
            pv += 1
            self.assertEqual(ledger.get_domain_version("plan"), pv)

            # 3. Skill level-up -> BUMP
            up_skills = _base_snapshot()["skills"]
            up_skills["Magic"] = {"level": 36, "xp": 25_000}
            ledger.reconcile_rpc_snapshot(_base_snapshot(tick=13, skills=up_skills))
            pv += 1
            self.assertEqual(ledger.get_domain_version("plan"), pv)

            # 4. Quest completion -> BUMP
            ledger.reconcile_rpc_snapshot(
                _base_snapshot(tick=14, skills=up_skills),
                quests={"shadow_of_the_storm": "completed"},
            )
            pv += 1
            self.assertEqual(ledger.get_domain_version("plan"), pv)

            # 5. Gear swap -> BUMP
            ledger.reconcile_rpc_snapshot(
                _base_snapshot(
                    tick=15,
                    skills=up_skills,
                    equipment=[{"slot": "weapon", "name": "Dragon scimitar", "quantity": 1}],
                ),
            )
            pv += 1
            self.assertEqual(ledger.get_domain_version("plan"), pv)

            # 6. Reservation create & release -> BUMP x2
            rid = ledger.create_reservation("quest_mm1", "gp", "coins", 50_000, tick=16)
            pv += 1
            self.assertEqual(ledger.get_domain_version("plan"), pv)
            self.assertEqual(ledger.get_reserved_gp(), 50_000)

            self.assertTrue(ledger.release_reservation(rid, tick=17))
            pv += 1
            self.assertEqual(ledger.get_domain_version("plan"), pv)
            self.assertEqual(ledger.get_reserved_gp(), 0)

            # 7. Retreat & death events -> BUMP x2
            ledger.record_event("retreat", "combat", tick=18, payload={"zone": "ape_atoll"})
            pv += 1
            self.assertEqual(ledger.get_domain_version("plan"), pv)

            ledger.reconcile_rpc_snapshot(
                _base_snapshot(
                    tick=19,
                    skills=up_skills,
                    equipment=[{"slot": "weapon", "name": "Dragon scimitar", "quantity": 1}],
                    hp=0,
                    max_hp=40,
                )
            )
            pv += 1
            self.assertEqual(ledger.get_domain_version("plan"), pv)

    def test_replanner_trigger_gating_and_hysteresis(self) -> None:
        with state_ledger.StateLedger(":memory:") as ledger:
            ledger.reconcile_rpc_snapshot(
                _base_snapshot(tick=100),
                bank={"liquid_gp": 1_000_000, "items": []},
            )
            # Non-milestone triggers are rejected
            for bad in ("tick", "heartbeat", "xp_gain", "position_move", "combat_hit"):
                self.assertFalse(twin_replanner.should_replan(bad))
                with self.assertRaises(twin_replanner.UnsupportedTriggerError):
                    twin_replanner.plan_from_ledger(ledger, bad, current_tick=100)

            cands_round1 = [
                twin_replanner.ObjectiveCandidate("obj_a", "Objective A", "quest", roi_score=100.0),
                twin_replanner.ObjectiveCandidate("obj_b", "Objective B", "quest", roi_score=95.0),
            ]
            p1 = twin_replanner.plan_from_ledger(
                ledger, "session_start", current_tick=100, candidates=cands_round1
            )
            self.assertEqual(p1.objective_queue[0].objective_id, "obj_a")
            self.assertTrue(twin_replanner.commit_plan(ledger, p1, current_tick=100).accepted)

            # Minor noise (+10%, under 15% hysteresis margin) -> MUST NOT thrash to obj_b!
            cands_minor_noise = [
                twin_replanner.ObjectiveCandidate("obj_a", "Objective A", "quest", roi_score=100.0),
                twin_replanner.ObjectiveCandidate("obj_b", "Objective B", "quest", roi_score=110.0),
            ]
            p2 = twin_replanner.plan_from_ledger(
                ledger, "level_up", current_tick=110, candidates=cands_minor_noise, hysteresis_margin=0.15
            )
            self.assertEqual(p2.objective_queue[0].objective_id, "obj_a")
            self.assertEqual(p2.hysteresis_retained_id, "obj_a")
            self.assertTrue(p2.objective_queue[0].hysteresis_retained)

            # Clear advantage (+25%, exceeds 15% hysteresis margin) -> cleanly pivots to obj_b
            cands_major_gain = [
                twin_replanner.ObjectiveCandidate("obj_a", "Objective A", "quest", roi_score=100.0),
                twin_replanner.ObjectiveCandidate("obj_b", "Objective B", "quest", roi_score=125.0),
            ]
            p3 = twin_replanner.plan_from_ledger(
                ledger, "quest_complete", current_tick=120, candidates=cands_major_gain, hysteresis_margin=0.15
            )
            self.assertEqual(p3.objective_queue[0].objective_id, "obj_b")
            self.assertIsNone(p3.hysteresis_retained_id)

            # `retreat` bypasses hysteresis so a marginally higher recovery objective leads immediately
            p4 = twin_replanner.plan_from_ledger(
                ledger, "retreat", current_tick=125, candidates=cands_minor_noise, hysteresis_margin=0.15
            )
            self.assertEqual(p4.objective_queue[0].objective_id, "obj_b")


class TestPhase2PreEdgeStagingPreemptionAndRestockCap(unittest.TestCase):
    """Pre-edge staging, telemetry staleness, preemption re-validation cap, and restock cap."""

    def _stocked_dagannoth_mother_ledger(self, tick: int = 300) -> state_ledger.StateLedger:
        ledger = state_ledger.StateLedger(":memory:")
        inv = (
            [_make_item("Monkfish", actions=["Eat"]) for _ in range(12)]
            + [_make_item("Cooked karambwan", actions=["Eat"]) for _ in range(4)]
            + [_make_item("Prayer potion(4)", actions=["Drink"]) for _ in range(2)]
            + [_make_item("Varrock teleport", actions=["Break"])]
        )
        eq = [{"slot": "weapon", "name": "Staff of air", "quantity": 1}]
        ledger.reconcile_rpc_snapshot(
            _base_snapshot(
                tick=tick,
                tile=[2515, 4645, 0],
                inventory=inv,
                equipment=eq,
                varbits={"276": 4, "4102": 16384},  # Fire Strike autocast set
            ),
            bank={"liquid_gp": 1_000_000, "items": []},
        )
        return ledger

    def test_pre_edge_staging_rejects_unstaged_and_multi_step_walk(self) -> None:
        with self._stocked_dagannoth_mother_ledger(tick=300) as ledger:
            # 1. Player far away at Varrock GE attempting direct crossing -> staging_required
            dec_far = admission_gate.evaluate_crossing_admission(
                "dagannoth_mother",
                ledger,
                current_tick=301,
                fencing_epoch=1,
                player_tile=(3164, 3487, 0),
                crossing_dest_tile=(2515, 4640, 0),
            )
            self.assertFalse(dec_far.admitted)
            self.assertEqual(dec_far.reason, "staging_required")
            self.assertEqual(dec_far.action, "stage_at_edge")

            # 2. Player already inside danger_bounds -> staging_required
            dec_inside = admission_gate.evaluate_crossing_admission(
                "dagannoth_mother",
                ledger,
                current_tick=301,
                fencing_epoch=1,
                player_tile=(2515, 4638, 0),
                crossing_dest_tile=(2515, 4636, 0),
            )
            self.assertFalse(dec_inside.admitted)
            self.assertEqual(dec_inside.reason, "staging_required")

            # 3. Player inside staging bounds but attempting a >6-tile multi-step crossing -> staging_required
            dec_long = admission_gate.evaluate_crossing_admission(
                "dagannoth_mother",
                ledger,
                current_tick=301,
                fencing_epoch=1,
                player_tile=(2515, 4655, 0),
                crossing_dest_tile=(2515, 4635, 0),
            )
            self.assertFalse(dec_long.admitted)
            self.assertEqual(dec_long.reason, "staging_required")

            # 4. Properly staged outside door within crossing step -> ADMITTED
            dec_ok = admission_gate.evaluate_crossing_admission(
                "dagannoth_mother",
                ledger,
                current_tick=301,
                fencing_epoch=1,
                player_tile=(2515, 4644, 0),
                crossing_dest_tile=(2515, 4640, 0),
            )
            self.assertTrue(dec_ok.admitted)
            self.assertEqual(dec_ok.action, "allow_crossing")

    def test_stale_telemetry_and_missing_autocast_varbit_fail_closed(self) -> None:
        with self._stocked_dagannoth_mother_ledger(tick=300) as ledger:
            # Age = 6 ticks (> max_telemetry_age_ticks=5) -> stale_or_unknown_telemetry
            dec_stale = admission_gate.evaluate_crossing_admission(
                "dagannoth_mother",
                ledger,
                current_tick=306,
                fencing_epoch=1,
                player_tile=(2515, 4644, 0),
                crossing_dest_tile=(2515, 4640, 0),
            )
            self.assertFalse(dec_stale.admitted)
            self.assertEqual(dec_stale.reason, "stale_or_unknown_telemetry")
            self.assertEqual(dec_stale.action, "refresh_telemetry")

            # Fresh tick (310) but varbit 276 == 0 (autocast unset) -> DENIED
            ledger.reconcile_rpc_snapshot(
                _base_snapshot(
                    tick=310,
                    tile=[2515, 4644, 0],
                    inventory=ledger.get_fact_value("inventory", "items"),
                    equipment=ledger.get_fact_value("equipment", "items"),
                    varbits={"276": 0},
                )
            )
            dec_no_cast = admission_gate.evaluate_crossing_admission(
                "dagannoth_mother",
                ledger,
                current_tick=311,
                fencing_epoch=1,
                player_tile=(2515, 4644, 0),
                crossing_dest_tile=(2515, 4640, 0),
            )
            self.assertFalse(dec_no_cast.admitted)
            self.assertEqual(dec_no_cast.action, "divert_restock")
            self.assertEqual([m["kind"] for m in dec_no_cast.missing_supplies], ["autocast_varbit_276"])

    def test_preemption_revalidation_succeeds_up_to_cap_then_fails_closed(self) -> None:
        with self._stocked_dagannoth_mother_ledger(tick=400) as ledger:
            reval = 0
            epoch = 10
            # Up to max_revalidations=3 preemptions re-validate cleanly
            for _ in range(3):
                prev_epoch = epoch
                epoch += 1
                dec = admission_gate.evaluate_crossing_admission(
                    "dagannoth_mother",
                    ledger,
                    current_tick=402,
                    fencing_epoch=epoch,
                    prev_admission_epoch=prev_epoch,
                    revalidation_count=reval,
                    max_revalidations=3,
                    player_tile=(2515, 4644, 0),
                    crossing_dest_tile=(2515, 4640, 0),
                )
                self.assertTrue(dec.admitted)
                reval = dec.revalidation_count
            self.assertEqual(reval, 3)

            # 4th preemption exceeds cap (4 > 3) -> fails closed against starvation
            dec_cap = admission_gate.evaluate_crossing_admission(
                "dagannoth_mother",
                ledger,
                current_tick=402,
                fencing_epoch=epoch + 1,
                prev_admission_epoch=epoch,
                revalidation_count=reval,
                max_revalidations=3,
                player_tile=(2515, 4644, 0),
                crossing_dest_tile=(2515, 4640, 0),
            )
            self.assertFalse(dec_cap.admitted)
            self.assertEqual(dec_cap.reason, "revalidation_cap_exceeded")
            self.assertEqual(dec_cap.action, "mark_inadmissible_escalate")

    def test_bounded_restock_retry_cap_prevents_bank_drain(self) -> None:
        with state_ledger.StateLedger(":memory:") as ledger:
            ledger.reconcile_rpc_snapshot(
                _base_snapshot(tick=600, tile=[2892, 2727, 0], inventory=[]),
                bank={"liquid_gp": 1_000_000, "items": []},
            )
            obj_id = "quest_monkey_madness_1"

            # Attempt 1 (prior=0) -> divert_restock
            d1 = admission_gate.evaluate_crossing_admission(
                "ape_atoll",
                ledger,
                current_tick=601,
                fencing_epoch=1,
                player_tile=(2892, 2727, 0),
                crossing_dest_tile=(2755, 2784, 0),
                objective_id=obj_id,
                max_restock_attempts=2,
            )
            self.assertFalse(d1.admitted)
            self.assertEqual(d1.action, "divert_restock")
            admission_gate.record_restock_attempt(
                ledger, obj_id, tick=601, contract_id="ape_atoll", missing_supplies=d1.missing_supplies
            )

            # Attempt 2 (prior=1) -> divert_restock
            d2 = admission_gate.evaluate_crossing_admission(
                "ape_atoll",
                ledger,
                current_tick=602,
                fencing_epoch=1,
                player_tile=(2892, 2727, 0),
                crossing_dest_tile=(2755, 2784, 0),
                objective_id=obj_id,
                max_restock_attempts=2,
            )
            self.assertFalse(d2.admitted)
            self.assertEqual(d2.action, "divert_restock")
            admission_gate.record_restock_attempt(
                ledger, obj_id, tick=602, contract_id="ape_atoll", missing_supplies=d2.missing_supplies
            )

            # Attempt 3 (> max_restock_attempts=2) -> mark_inadmissible_escalate!
            d3 = admission_gate.evaluate_crossing_admission(
                "ape_atoll",
                ledger,
                current_tick=603,
                fencing_epoch=1,
                player_tile=(2892, 2727, 0),
                crossing_dest_tile=(2755, 2784, 0),
                objective_id=obj_id,
                max_restock_attempts=2,
            )
            self.assertFalse(d3.admitted)
            self.assertEqual(d3.action, "mark_inadmissible_escalate")
            self.assertEqual(d3.reason, "restock_attempts_exhausted")

            # Mark inadmissible in ledger -> replanner drops it from queue
            twin_replanner.mark_objective_inadmissible(
                ledger, obj_id, reason=d3.reason, tick=603
            )
            plan = twin_replanner.plan_from_ledger(ledger, "retreat", current_tick=604)
            queued_ids = [o.objective_id for o in plan.objective_queue]
            self.assertNotIn(obj_id, queued_ids)

    def test_genuinely_unaffordable_survival_restock_escalates(self) -> None:
        with state_ledger.StateLedger(":memory:") as ledger:
            ledger.reconcile_rpc_snapshot(
                _base_snapshot(tick=700, tile=[2892, 2727, 0], inventory=[]),
                bank={"liquid_gp": 500, "items": []},
            )
            dec = admission_gate.evaluate_crossing_admission(
                "ape_atoll",
                ledger,
                current_tick=701,
                fencing_epoch=1,
                player_tile=(2892, 2727, 0),
                crossing_dest_tile=(2755, 2784, 0),
            )
            self.assertFalse(dec.admitted)
            self.assertEqual(dec.action, "mark_inadmissible_escalate")
            self.assertEqual(dec.reason, "insufficient_liquid_gp_for_survival")


class TestPhase2ContractsViewAndCLI(unittest.TestCase):
    """Contract registry completeness, crossing inference, view renderer, and CLI."""

    def test_all_required_encounter_contracts_present_and_inferable(self) -> None:
        expected = {
            "ape_atoll",
            "dagannoth_mother",
            "agrith_naar",
            "jungle_demon",
            "chronozon",
            "kamil",
            "damis",
            "fareed",
            "dessous",
            "elvarg",
            "generic_dungeon",
            "wilderness",
        }
        self.assertTrue(expected.issubset(set(admission_gate.ENCOUNTER_CONTRACTS.keys())))
        for cid in expected:
            c = admission_gate.ENCOUNTER_CONTRACTS[cid]
            self.assertGreaterEqual(c.danger_tier, 1)
            self.assertEqual(c.max_telemetry_age_ticks, 5)
            self.assertTrue(c.live_target_npc_hp_binds_post_entry)

        self.assertEqual(
            admission_gate.infer_contract_for_crossing((3100, 3520, 0), (3100, 3523, 0)),
            "wilderness",
        )
        self.assertEqual(
            admission_gate.infer_contract_for_crossing((3100, 3400, 0), (3100, 9800, 0)),
            "generic_dungeon",
        )
        self.assertEqual(
            admission_gate.infer_contract_for_crossing((2892, 2727, 0), (2755, 2784, 0)),
            "ape_atoll",
        )

    def test_checkpoint_view_and_cli_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            db_path = tmp_path / "state.sqlite3"
            snap_path = tmp_path / "snap.json"
            bank_path = tmp_path / "bank.json"
            md_path = tmp_path / "CHECKPOINT_VIEW.md"

            snap_path.write_text(json.dumps(_base_snapshot(tick=900)), encoding="utf-8")
            bank_path.write_text(json.dumps({"liquid_gp": 1_000_000, "items": []}), encoding="utf-8")

            script = str(_TOOLS_DIR / "state_ledger.py")

            r_rec = subprocess.run(
                [sys.executable, script, "--db", str(db_path), "reconcile", "--snapshot", str(snap_path), "--bank", str(bank_path)],
                capture_output=True,
                text=True,
                check=True,
            )
            rec_data = json.loads(r_rec.stdout)
            self.assertEqual(rec_data["tick"], 900)
            self.assertTrue(rec_data["plan_bumped"])
            self.assertEqual(rec_data["liquidity"]["total_liquid_gp"], 1_000_000)

            r_status = subprocess.run(
                [sys.executable, script, "--db", str(db_path), "status"],
                capture_output=True,
                text=True,
                check=True,
            )
            status_data = json.loads(r_status.stdout)
            self.assertEqual(status_data["journal_mode"], "wal")
            self.assertEqual(status_data["current_tick"], 900)

            subprocess.run(
                [sys.executable, script, "--db", str(db_path), "render", "--out", str(md_path)],
                capture_output=True,
                text=True,
                check=True,
            )
            rendered = md_path.read_text(encoding="utf-8")
            self.assertIn("NON-AUTHORITATIVE", rendered)
            self.assertIn("1,000,000", rendered)
            self.assertIn("Last Observed Tick", rendered)

    def test_budget_policy_conservation_and_food_edge_cases(self) -> None:
        # Budget buckets always conserve available GP with survival prioritized first
        for liquid in (0, 100_000, 400_000, 1_000_000, 5_000_000, 25_000_000):
            with state_ledger.StateLedger(":memory:") as ledger:
                ledger.reconcile_rpc_snapshot(
                    _base_snapshot(tick=10),
                    bank={"liquid_gp": liquid, "items": []},
                )
                bp = twin_replanner.compute_budget_policy(ledger)
                self.assertEqual(
                    bp.survival_reserve_gp + bp.working_capital_floor_gp + bp.discretionary_spend_gp,
                    bp.available_liquid_gp,
                )
                self.assertTrue(bp.survival_overrides_gp_floor)

        # Noted, raw, poison, and rock-cake items NEVER count as food; longest food key wins
        self.assertEqual(admission_gate._item_heal_value(_make_item("Shark", noted=True)), 0)
        self.assertEqual(admission_gate._item_heal_value(_make_item("Raw shark")), 0)
        self.assertEqual(admission_gate._item_heal_value(_make_item("Poison karambwan")), 0)
        self.assertEqual(admission_gate._item_heal_value(_make_item("Dwarven rock cake")), 0)
        self.assertEqual(admission_gate._item_heal_value(_make_item("Tuna potato (special)")), 22)


if __name__ == "__main__":
    unittest.main()
