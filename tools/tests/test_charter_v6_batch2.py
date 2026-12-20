#!/usr/bin/env python3
"""Charter v6.11 Batch 2 unit & fault-injection tests.

Covers:
  - Hard-disabling passive `safespot_hold` on ALL BOSS_PROFILES & allow_prayer_drop=False
  - 2-tick dist==2 hysteresis on Dagannoth Mother melee->missiles jitter (immediate on dist<=1 & entry)
  - Admission gate pre-wall checks for Elvarg (equipped Anti-dragon shield, 1H weapon, antifire)
  - DagannothMotherStateMachine (PRECHECK -> ARM -> ROUTE -> VERIFY -> HOLD / KITE_FALLBACK -> RETREAT)
  - JungleDemonStateMachine (PRECHECK -> ARM_PRE_SIGIL -> BRIDGE_WAIT -> FINISH -> RETREAT)
  - ElvargStateMachine (PRECHECK -> ARM -> MELEE_ENGAGE -> RETREAT + static safespot rejection)
  - combat_t0.run_cast_loop & live_runners.live_combat_executor Batch 2 integration
"""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any, Dict, List

_TOOLS_DIR = Path(__file__).resolve().parents[1]
if str(_TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(_TOOLS_DIR))

import admission_gate  # noqa: E402
import boss_state_machines as bsm  # noqa: E402
import combat_guard  # noqa: E402
import combat_t0  # noqa: E402
import live_runners  # noqa: E402
import state_ledger  # noqa: E402
import tactical_runners  # noqa: E402


def _inv_basic(prayer_pots: int = 3, antifire_pots: int = 0) -> List[Dict[str, Any]]:
    inv: List[Dict[str, Any]] = [
        {"name": "Monkfish", "quantity": 12, "actions": ["Eat", "Drop"]},
        {"name": "Cooked karambwan", "quantity": 4, "actions": ["Eat", "Drop"]},
        {"name": "Varrock teleport", "quantity": 2, "actions": ["Break", "Drop"]},
    ]
    for _ in range(prayer_pots):
        inv.append({"name": "Prayer potion(4)", "quantity": 1, "actions": ["Drink", "Drop"]})
    for _ in range(antifire_pots):
        inv.append({"name": "Antifire potion(4)", "quantity": 1, "actions": ["Drink", "Drop"]})
    return inv


class TestBatch2CombatGuardBossProfiles(unittest.TestCase):
    def test_all_boss_profiles_forbid_prayer_drop_and_only_dagannoth_mother_supports_melee_block(self) -> None:
        for name, prof in combat_guard.BOSS_PROFILES.items():
            self.assertFalse(prof.get("allow_prayer_drop", True), f"{name} must set allow_prayer_drop=False")
            if name == "dagannoth mother":
                self.assertTrue(prof.get("safespot_supported"))
                self.assertEqual(prof.get("mandatory_entry_prayer"), "missiles")
                self.assertEqual(prof.get("dist_boundary_hysteresis_ticks"), 2)
            else:
                self.assertFalse(prof.get("safespot_supported", True), f"{name} must set safespot_supported=False")

        elv = combat_guard.BOSS_PROFILES["elvarg"]
        self.assertTrue(elv["require_antifire"])
        self.assertTrue(elv["forbid_two_handed"])
        self.assertFalse(elv["autonomous_enabled"])
        self.assertIn("anti-dragon shield", elv["require_equipped"])

    def test_passive_safespot_hold_hard_disabled_for_all_bosses_even_on_overworld(self) -> None:
        for boss_name, active_pray in (
            ("Dagannoth mother", "PROTECT_FROM_MISSILES"),
            ("Jungle Demon", "PROTECT_FROM_MAGIC"),
            ("Agrith-Naar", "PROTECT_FROM_MAGIC"),
            ("Elvarg", "PROTECT_FROM_MELEE"),
        ):
            snap = {
                "logged_in": True,
                "tick": 500,
                "player": {"hp": 37, "max_hp": 37, "prayer": 40, "max_prayer": 43, "tile": [3200, 3200, 0]},
                "combat": {
                    "in_combat": True,
                    "attackers": [{"name": boss_name, "tile": [3205, 3200, 0], "distance": 5}],
                },
                "inventory": _inv_basic(),
            }
            pstate = {"prayer": 40, "active_prayers": [active_pray], "quick_prayer_active": True}
            dec = combat_guard.evaluate_guard_action(
                snap,
                pstate,
                safespot_ticks=25,  # Well above QP_SAFESPOT_HOLD_TICKS=10
                safe_ticks=25,
                quick_prayer_varbit=16384,
            )
            self.assertFalse(dec["safespot_hold"], f"safespot_hold MUST be False for {boss_name}")
            self.assertNotEqual(dec["action"], "disable_quick_prayer", f"Never drop prayer on {boss_name}")

    def test_dagannoth_mother_dist2_hysteresis_holds_jitter_but_melee_and_entry_are_immediate(self) -> None:
        # Mother SW=[2514, 4638, 0] (3x3 covers y=4638..4640).
        # Player at [2514, 4642, 0] -> exact edge_dist == 2.
        snap_d2 = {
            "logged_in": True,
            "tick": 100,
            "player": {"hp": 35, "max_hp": 37, "prayer": 30, "max_prayer": 43, "tile": [2514, 4642, 0]},
            "combat": {
                "in_combat": True,
                "attackers": [{"id": 985, "name": "Dagannoth mother", "tile": [2514, 4638, 0]}],
            },
            "inventory": _inv_basic(),
        }
        pstate_melee = {
            "prayer_points": 30,
            "prayer_max": 43,
            "active_prayers": ["PROTECT_FROM_MELEE"],
            "prayer_tab_open": True,
            "prayer_tab_box": [693, 168, 33, 36],
            "quick_prayer_active": False,
            "prayers": [
                {"name": "Protect from Magic", "active": False, "box": [560, 290, 32, 32]},
                {"name": "Protect from Missiles", "active": False, "box": [596, 290, 32, 32]},
                {"name": "Protect from Melee", "active": True, "box": [632, 290, 32, 32]},
            ],
        }
        # Tick 1 at dist==2 while melee already active -> hold melee (anti-jitter hysteresis)
        dec_t1 = combat_guard.evaluate_guard_action(
            snap_d2,
            pstate_melee,
            prev_boss_prayer="melee",
            dist_boundary_ticks=1,
        )
        self.assertEqual(dec_t1["desired_boss_prayer"], "melee")

        # Tick 2 at dist==2 -> hysteresis satisfied, switch cleanly to missiles!
        dec_t2 = combat_guard.evaluate_guard_action(
            snap_d2,
            pstate_melee,
            prev_boss_prayer="melee",
            dist_boundary_ticks=2,
        )
        self.assertEqual(dec_t2["desired_boss_prayer"], "missiles")
        self.assertEqual(dec_t2["action"], "switch_boss_prayer")

        # Initial entry with NO protection prayer active at dist==2 -> IMMEDIATELY arm missiles (0 delay!)
        pstate_none = {
            **pstate_melee,
            "active_prayers": [],
            "prayers": [
                {"name": "Protect from Magic", "active": False, "box": [560, 290, 32, 32]},
                {"name": "Protect from Missiles", "active": False, "box": [596, 290, 32, 32]},
                {"name": "Protect from Melee", "active": False, "box": [632, 290, 32, 32]},
            ],
        }
        dec_entry = combat_guard.evaluate_guard_action(
            snap_d2,
            pstate_none,
            prev_boss_prayer="melee",
            dist_boundary_ticks=0,
        )
        self.assertEqual(dec_entry["desired_boss_prayer"], "missiles")
        self.assertEqual(dec_entry["action"], "switch_boss_prayer")

        # Moving into melee range (edge_dist == 1) -> IMMEDIATELY switch missiles -> melee (0 delay!)
        snap_d1 = {**snap_d2, "player": {**snap_d2["player"], "tile": [2514, 4641, 0]}}
        pstate_missiles = {
            **pstate_melee,
            "active_prayers": ["PROTECT_FROM_MISSILES"],
            "prayers": [
                {"name": "Protect from Magic", "active": False, "box": [560, 290, 32, 32]},
                {"name": "Protect from Missiles", "active": True, "box": [596, 290, 32, 32]},
                {"name": "Protect from Melee", "active": False, "box": [632, 290, 32, 32]},
            ],
        }
        dec_d1 = combat_guard.evaluate_guard_action(
            snap_d1,
            pstate_missiles,
            prev_boss_prayer="missiles",
            dist_boundary_ticks=0,
        )
        self.assertEqual(dec_d1["desired_boss_prayer"], "melee")
        self.assertEqual(dec_d1["action"], "switch_boss_prayer")


class TestBatch2ElvargAdmissionGate(unittest.TestCase):
    def _make_elvarg_ledger(
        self,
        *,
        equipment: List[Dict[str, Any]],
        inventory: List[Dict[str, Any]],
        tick: int = 200,
    ) -> state_ledger.StateLedger:
        ledger = state_ledger.StateLedger(":memory:")
        ledger.reconcile_rpc_snapshot(
            {
                "logged_in": True,
                "tick": tick,
                "player": {"hp": 37, "max_hp": 37, "prayer": 43, "max_prayer": 43, "tile": [2844, 9636, 0]},
                "inventory": inventory,
                "equipment": equipment,
            },
            source="test",
        )
        return ledger

    def test_elvarg_gate_blocks_unequipped_shield_2h_weapon_and_missing_antifire(self) -> None:
        # Shield only in inventory (NOT equipped) + 2H weapon + no antifire -> MUST block!
        inv = _inv_basic(prayer_pots=2, antifire_pots=0) + [{"name": "Anti-dragon shield", "quantity": 1}]
        eq = [{"name": "Rune 2h sword", "slot": "weapon"}]
        with self._make_elvarg_ledger(equipment=eq, inventory=inv) as ledger:
            dec = admission_gate.evaluate_crossing_admission(
                "elvarg",
                ledger,
                current_tick=201,
                fencing_epoch=1,
                player_tile=(2844, 9636, 0),
                crossing_dest_tile=(2846, 9636, 0),
            )
            self.assertFalse(dec.admitted)
            kinds = {m["kind"] for m in dec.missing_supplies}
            self.assertIn("antifire", kinds)
            self.assertIn("required_equipped_gear", kinds)
            self.assertIn("two_handed_weapon_forbidden", kinds)

    def test_elvarg_gate_admits_valid_1h_shield_and_antifire_loadout(self) -> None:
        inv = _inv_basic(prayer_pots=2, antifire_pots=1)
        eq = [
            {"name": "Rune scimitar", "slot": "weapon"},
            {"name": "Anti-dragon shield", "slot": "shield"},
        ]
        with self._make_elvarg_ledger(equipment=eq, inventory=inv) as ledger:
            dec = admission_gate.evaluate_crossing_admission(
                "elvarg",
                ledger,
                current_tick=201,
                fencing_epoch=1,
                player_tile=(2844, 9636, 0),
                crossing_dest_tile=(2846, 9636, 0),
            )
            self.assertTrue(dec.admitted, f"Expected Elvarg admission, got {dec}")


class TestBatch2BossStateMachines(unittest.TestCase):
    def test_atlas_safespot_forbidden_for_size3_and_size5_bosses(self) -> None:
        self.assertTrue(bsm.atlas_safespot_allowed_for_boss(1))
        self.assertTrue(bsm.atlas_safespot_allowed_for_boss(2))
        self.assertFalse(bsm.atlas_safespot_allowed_for_boss(3))
        self.assertFalse(bsm.atlas_safespot_allowed_for_boss(4))
        self.assertFalse(bsm.atlas_safespot_allowed_for_boss(5))

    def test_dagannoth_mother_sm_arm_hull_route_hold_and_6_phases(self) -> None:
        inv = _inv_basic(prayer_pots=2)
        sm = bsm.DagannothMotherStateMachine(
            melee_block_tile=(2515, 4633, 0),
            melee_block_verified=True,
            spell_tier="Bolt",
        )
        # 1. PRECHECK rejects Atlas safe_1x1 on size-3 boss
        d_bad = sm.step(
            in_chamber=False,
            player_tile=(2515, 4645, 0),
            boss_tile=None,
            inventory=inv,
            atlas_safespot_source="safe_1x1",
        )
        self.assertEqual(d_bad.action, "block_precheck")

        # 2. PRECHECK passes -> ARM blocks ladder descent until Protect from Missiles settled!
        d_arm = sm.step(
            in_chamber=False,
            player_tile=(2515, 4645, 0),
            boss_tile=None,
            active_prayers=[],
            inventory=inv,
        )
        self.assertEqual(d_arm.state, "ARM")
        self.assertEqual(d_arm.action, "arm_prayer")
        self.assertTrue(d_arm.details["block_entry"])

        # 3. Missiles settled -> descend ladder
        d_desc = sm.step(
            in_chamber=False,
            player_tile=(2515, 4645, 0),
            boss_tile=None,
            active_prayers=["PROTECT_FROM_MISSILES"],
            inventory=inv,
        )
        self.assertEqual(d_desc.action, "descend_ladder")

        # 4. Inside chamber: 3x3 boss hull at SW=(2514, 4636, 0) (covers x=2514..2516, y=4636..4638)
        # blocks direct ray from (2515, 4640) -> (2515, 4633), so ROUTE routes via kite_anchor!
        d_route1 = sm.step(
            in_chamber=True,
            player_tile=(2515, 4640, 0),
            boss_tile=(2514, 4636, 0),
            active_prayers=["PROTECT_FROM_MISSILES"],
            inventory=inv,
            now_mono=10.0,
        )
        self.assertEqual(d_route1.state, "ROUTE")
        self.assertEqual(d_route1.reason, "hull_blocks_direct_lure_ray_route_via_kite_anchor")

        # 5. Player arrives on melee_block_tile -> VERIFY -> HOLD with kite_anchors disabled!
        # Test all 6 exact phase IDs + LoS/range walk-off guard
        expected_phases = {
            983: ("spell_on_npc", "Wind Bolt"),
            984: ("spell_on_npc", "Water Bolt"),
            986: ("spell_on_npc", "Earth Bolt"),
            985: ("spell_on_npc", "Fire Bolt"),
            988: ("wait_protected", None),  # Orange=Melee -> skip at 37 HP
            987: ("wait_protected", None),  # Green=Ranged -> wait protected
        }
        for npc_id, (exp_act, exp_spell) in expected_phases.items():
            d_hold = sm.step(
                in_chamber=True,
                player_tile=(2515, 4633, 0),
                boss_tile=(2514, 4637, 0),  # edge_dist = 4 (safe & in range)
                boss_npc_id=npc_id,
                active_prayers=["PROTECT_FROM_MISSILES"],
                inventory=inv,
                has_los=True,
                telemetry_age_ticks=0,
                now_mono=11.0,
            )
            self.assertEqual(d_hold.state, "HOLD")
            self.assertEqual(d_hold.action, exp_act, f"NPC {npc_id} phase mismatch")
            self.assertTrue(d_hold.details.get("kite_anchors_disabled"))
            self.assertFalse(d_hold.details.get("prefer_autocast"))
            if exp_spell:
                self.assertEqual(d_hold.details.get("spell"), exp_spell)

        # 6. Out-of-LoS or out-of-range in HOLD -> blocks cast so server never auto-walks player off tile!
        d_nolos = sm.step(
            in_chamber=True,
            player_tile=(2515, 4633, 0),
            boss_tile=(2514, 4637, 0),
            boss_npc_id=985,
            active_prayers=["PROTECT_FROM_MISSILES"],
            inventory=inv,
            has_los=False,
            telemetry_age_ticks=0,
            now_mono=12.0,
        )
        self.assertEqual(d_nolos.action, "wait_hold_cast_blocked")

    def test_dagannoth_mother_sm_route_cap_falls_back_to_kite_anchors(self) -> None:
        inv = _inv_basic(prayer_pots=2)
        sm = bsm.DagannothMotherStateMachine(melee_block_tile=(2515, 4633, 0), melee_block_verified=True)
        sm.state = "ROUTE"
        # Attempt 1 & 2 fail to reach tile -> 3rd step MUST fall back to KITE_FALLBACK!
        sm.step(in_chamber=True, player_tile=(2520, 4640, 0), boss_tile=(2514, 4636, 0), active_prayers=["PROTECT_FROM_MISSILES"], inventory=inv, now_mono=0.0)
        sm.step(in_chamber=True, player_tile=(2520, 4640, 0), boss_tile=(2514, 4636, 0), active_prayers=["PROTECT_FROM_MISSILES"], inventory=inv, now_mono=1.0)
        d3 = sm.step(in_chamber=True, player_tile=(2520, 4640, 0), boss_tile=(2514, 4636, 0), boss_npc_id=985, active_prayers=["PROTECT_FROM_MISSILES"], inventory=inv, now_mono=2.0)
        self.assertEqual(d3.state, "KITE_FALLBACK")

    def test_jungle_demon_sm_pre_sigil_bridge_wait_regen_and_finish(self) -> None:
        # Static melee_block_tile MUST be rejected unconditionally
        with self.assertRaises(ValueError):
            bsm.JungleDemonStateMachine(melee_block_tile=(2715, 4574, 0))

        # PRECHECK blocks < 8 prayer doses (<180s reserve)
        sm_low = bsm.JungleDemonStateMachine()
        d_low = sm_low.step(in_arena=False, player_tile=(2465, 3495, 0), boss_tile=None, boss_hp_pct=100.0, inventory=_inv_basic(prayer_pots=1))
        self.assertEqual(d_low.action, "block_precheck")

        inv = _inv_basic(prayer_pots=3)
        sm = bsm.JungleDemonStateMachine()
        # ARM_PRE_SIGIL blocks 10th squad sigil until Protect from Magic is settled
        d1 = sm.step(in_arena=False, player_tile=(2465, 3495, 0), boss_tile=None, boss_hp_pct=100.0, active_prayers=[], inventory=inv)
        self.assertEqual(d1.state, "ARM_PRE_SIGIL")
        self.assertEqual(d1.action, "arm_prayer")
        self.assertTrue(d1.details["block_sigil_teleport"])

        # Protect Magic settled -> activate 10th squad sigil
        d2 = sm.step(in_arena=False, player_tile=(2465, 3495, 0), boss_tile=None, boss_hp_pct=100.0, active_prayers=["PROTECT_FROM_MAGIC"], inventory=inv)
        self.assertEqual(d2.action, "activate_10th_squad_sigil")

        # Inside arena within magic range (edge_dist <= 10) -> withdraw across bridge
        d3 = sm.step(in_arena=True, player_tile=(2715, 4574, 0), boss_tile=(2713, 4580, 0), boss_hp_pct=60.0, active_prayers=["PROTECT_FROM_MAGIC"], inventory=inv)
        self.assertEqual(d3.state, "BRIDGE_WAIT")
        self.assertEqual(d3.action, "walk_tile")

        # Out of magic range (edge_dist > 10) while HP=25% -> wait for Gnomes
        d4 = sm.step(in_arena=True, player_tile=(2715, 4565, 0), boss_tile=(2713, 4580, 0), boss_hp_pct=25.0, active_prayers=["PROTECT_FROM_MAGIC"], inventory=inv)
        self.assertEqual(d4.action, "wait_gnomes_weaken")

        # Demon < 15% HP but prayer=8 (< 10) -> sip prayer potion before stepping in!
        d5 = sm.step(in_arena=True, player_tile=(2715, 4565, 0), boss_tile=(2713, 4580, 0), boss_hp_pct=12.0, active_prayers=["PROTECT_FROM_MAGIC"], prayer=8, inventory=inv)
        self.assertEqual(d5.action, "drink_prayer_potion")

        # Demon < 15% HP, prayer=35, Protect Magic settled -> transition to FINISH and step into cast range
        d6 = sm.step(in_arena=True, player_tile=(2715, 4565, 0), boss_tile=(2713, 4580, 0), boss_hp_pct=12.0, active_prayers=["PROTECT_FROM_MAGIC"], prayer=35, inventory=inv)
        self.assertEqual(d6.state, "FINISH")
        self.assertEqual(d6.action, "walk_tile")

        # In cast range outside 5x5 melee hull -> cast finishing blow!
        d7 = sm.step(in_arena=True, player_tile=(2715, 4574, 0), boss_tile=(2713, 4580, 0), boss_hp_pct=10.0, active_prayers=["PROTECT_FROM_MAGIC"], prayer=34, inventory=inv)
        self.assertEqual(d7.action, "cast_finishing_blow")

        # Bounded regen recovery: if demon regens >= 20% HP -> withdraw back to BRIDGE_WAIT!
        d8 = sm.step(in_arena=True, player_tile=(2715, 4574, 0), boss_tile=(2713, 4580, 0), boss_hp_pct=22.0, active_prayers=["PROTECT_FROM_MAGIC"], prayer=33, inventory=inv)
        self.assertEqual(d8.state, "BRIDGE_WAIT")
        self.assertEqual(d8.reason, "boss_regenerated_withdraw_to_bridge_hold")

    def test_elvarg_sm_pre_wall_gate_safespot_reject_and_antifire_retreat(self) -> None:
        # Static safespot FORBIDDEN unconditionally
        with self.assertRaises(ValueError):
            bsm.ElvargStateMachine(melee_block_tile=(2855, 9636, 0))

        sm = bsm.ElvargStateMachine()
        # Missing equipped shield + 2H weapon + no antifire -> hard PRECHECK block
        d_blk = sm.step(
            in_lair=False,
            player_tile=(2844, 9636, 0),
            boss_tile=None,
            equipment=[{"name": "Rune 2h sword"}],
            inventory=_inv_basic(prayer_pots=2, antifire_pots=0),
        )
        self.assertEqual(d_blk.action, "block_precheck")
        self.assertIn("equipped_anti_dragon_shield", d_blk.details["missing"])

        eq_ok = [{"name": "Rune scimitar"}, {"name": "Anti-dragon shield"}]
        inv_ok = _inv_basic(prayer_pots=2, antifire_pots=1)
        # Valid loadout -> ARM requires antifire drink + Protect from Melee before wall
        d_af = sm.step(in_lair=False, player_tile=(2844, 9636, 0), boss_tile=None, antifire_remaining_s=0.0, equipment=eq_ok, inventory=inv_ok)
        self.assertEqual(d_af.state, "ARM")
        self.assertEqual(d_af.action, "drink_antifire")

        d_pr = sm.step(in_lair=False, player_tile=(2844, 9636, 0), boss_tile=None, antifire_remaining_s=300.0, active_prayers=[], equipment=eq_ok, inventory=inv_ok)
        self.assertEqual(d_pr.action, "arm_prayer")

        d_wall = sm.step(in_lair=False, player_tile=(2844, 9636, 0), boss_tile=None, antifire_remaining_s=300.0, active_prayers=["PROTECT_FROM_MELEE"], equipment=eq_ok, inventory=inv_ok)
        self.assertEqual(d_wall.action, "climb_over_wall")

        # Inside lair -> MELEE_ENGAGE
        d_eng = sm.step(in_lair=True, player_tile=(2850, 9636, 0), boss_tile=(2851, 9635, 0), antifire_remaining_s=280.0, active_prayers=["PROTECT_FROM_MELEE"], equipment=eq_ok, inventory=inv_ok)
        self.assertEqual(d_eng.state, "MELEE_ENGAGE")
        self.assertEqual(d_eng.action, "melee_attack_npc")

        # Antifire <= 15s with doses left -> renew antifire
        d_ren = sm.step(in_lair=True, player_tile=(2850, 9636, 0), boss_tile=(2851, 9635, 0), antifire_remaining_s=10.0, active_prayers=["PROTECT_FROM_MELEE"], equipment=eq_ok, inventory=inv_ok)
        self.assertEqual(d_ren.action, "drink_antifire")

        # Antifire <= 15s with ZERO doses -> bounded RETREAT immediately!
        d_ret = sm.step(in_lair=True, player_tile=(2850, 9636, 0), boss_tile=(2851, 9635, 0), antifire_remaining_s=10.0, active_prayers=["PROTECT_FROM_MELEE"], equipment=eq_ok, inventory=_inv_basic(prayer_pots=2, antifire_pots=0))
        self.assertEqual(d_ret.state, "RETREAT")
        self.assertEqual(d_ret.action, "emergency_retreat")


class TestBatch2RunnerAndCombatT0Integration(unittest.TestCase):
    def test_combat_t0_rejects_melee_block_tile_on_elvarg_and_blocks_unsafe_hold_casts(self) -> None:
        out_elv = combat_t0.run_cast_loop(
            "Fire Blast",
            target_name="Elvarg",
            melee_block_tile=(2855, 9636, 0),
            max_seconds=5.0,
        )
        self.assertFalse(out_elv["ok"])
        self.assertEqual(out_elv["status"], "invalid_spec_safespot_forbidden")

        # Dagannoth Mother on melee_block_tile with has_los=False -> hold_casts_blocked >= 1, 0 casts, 0 kites!
        now = [0.0]

        class _NoLosRpc:
            def prayer(self) -> Dict[str, Any]:
                return {"prayer": 40, "active_prayers": ["PROTECT_FROM_MISSILES"]}

            def snapshot(self) -> Dict[str, Any]:
                return {
                    "logged_in": True,
                    "tick": int(now[0] * 2) + 10,
                    "player": {"hp": 37, "max_hp": 37, "prayer": 40, "tile": [2515, 4633, 0]},
                    "inventory": _inv_basic(prayer_pots=2) + [{"name": "Chaos rune", "quantity": 200}],
                }

            def entities(self, radius: int = 16) -> Dict[str, Any]:
                return {
                    "viewport": [4, 4, 512, 334],
                    "npcs": [{
                        "id": 985,
                        "name": "Dagannoth mother",
                        "tile": [2514, 4637, 0],
                        "size": 3,
                        "has_los": False,
                        "clickbox": [260, 120, 40, 40],
                    }],
                }

            def spells(self) -> Dict[str, Any]:
                return {
                    "magic_level": 50,
                    "magic_boosted": 50,
                    "spells": [{"name": "Fire Bolt", "box": [570, 250, 24, 24], "castable": True}],
                }

        def _sleep(dt: float) -> None:
            now[0] += dt

        out_hold = combat_t0.run_cast_loop(
            "auto",
            target_name="Dagannoth mother",
            melee_block_tile=(2515, 4633, 0),
            max_seconds=2.0,
            poll_s=0.5,
            rpc=_NoLosRpc(),
            clock=lambda: now[0],
            sleeper=_sleep,
        )
        self.assertTrue(out_hold["hold_active"])
        self.assertFalse(out_hold["autocast_mode"])
        self.assertEqual(out_hold["casts"], 0)
        self.assertEqual(out_hold["kites"], 0)
        self.assertGreaterEqual(out_hold["hold_casts_blocked"], 1)

    def test_live_runners_blocks_agrith_safespot_and_elvarg_without_equipped_shield(self) -> None:
        with self.assertRaises(live_runners.InvalidSpecError):
            live_runners.normalize_and_validate_spec(
                "combat",
                {"boss": "Agrith-Naar", "spell": "Water Blast", "safespot_tile": [2730, 4900, 0]},
            )

        combat_called = [False]

        class _NoShieldElvargRpc:
            def snapshot(self) -> Dict[str, Any]:
                return {
                    "logged_in": True,
                    "tick": 100,
                    "player": {"hp": 37, "max_hp": 37, "prayer": 43, "tile": [2844, 9636, 0]},
                    "inventory": _inv_basic(prayer_pots=2, antifire_pots=1),
                }

            def equipment(self) -> Dict[str, Any]:
                return {"equipment": [{"name": "Rune scimitar", "slot": "weapon"}]}

        def _fake_combat(**kwargs: Any) -> Dict[str, Any]:
            combat_called[0] = True
            return {"ok": True, "status": "completed", "casts": 1}

        executors = live_runners.build_live_executors(rpc=_NoShieldElvargRpc(), combat_fn=_fake_combat)
        with tempfile.TemporaryDirectory() as tmp:
            mgr = tactical_runners.TacticalJobManager(Path(tmp) / "jobs.sqlite3", executors=executors, async_execution=False)
            job = mgr.start_job(
                kind="combat",
                spec={"boss": "Elvarg", "spell": "Fire Blast"},
                fencing_epoch=1,
                idempotency_key="elvarg-no-shield-test",
            )
            self.assertEqual(job.status, tactical_runners.STATUS_FAILED)
            self.assertFalse(combat_called[0], "Elvarg without equipped Anti-dragon shield must execute 0 combat HID!")
            self.assertEqual((job.result or {}).get("status"), "admission_denied")


if __name__ == "__main__":
    unittest.main()
