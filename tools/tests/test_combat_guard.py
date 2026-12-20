"""Offline unit tests for tools.combat_guard, vitals alerts, fcntl lock, and Sprint A #8 fast_step guards."""

from __future__ import annotations

import fcntl
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from tools import combat_guard, cua_backend
from tools.fast_step import _bank_menu_withdraw_box, run_fast_steps
from tools.verified_click import ClickTarget, extract_vitals_alert, verified_click


def _combat_snap(
    *,
    tick: int = 3300,
    logged_in: bool = True,
    stale_ms: int = 12,
    hp: int = 11,
    max_hp: int = 11,
    prayer: int = 14,
    max_prayer: int = 43,
    in_combat: bool = True,
    attackers=None,
    inventory=None,
    equipment=None,
    active_tab: int = 3,
    bank_open: bool = False,
    ge_open: bool = False,
):
    return {
        "logged_in": logged_in,
        "stale_ms": stale_ms,
        "tick": tick,
        "ts_ms": time.time_ns() // 1_000_000,
        "window": {
            "stretched": False,
            "canvas_size": [765, 503],
            "window_bounds": [100, 50, 765, 503],
            "canvas_origin_in_window": [0, 28],
        },
        "player": {
            "tile": [2516, 9580, 0],
            "hp": hp,
            "max_hp": max_hp,
            "prayer": prayer,
            "max_prayer": max_prayer,
        },
        "combat": {
            "in_combat": in_combat,
            "attackers": (
                [{"id": 3049, "name": "Hobgoblin", "combat_level": 28}]
                if (attackers is None and in_combat)
                else list(attackers or [])
            ),
        },
        "active_tab": active_tab,
        "tabs": {"inventory": [626, 168, 33, 36], "prayer": [692, 168, 33, 36]},
        "inventory": list(inventory if inventory is not None else [
            {"slot": 1, "id": 7946, "name": "Monkfish", "qty": 1, "noted": False, "actions": ["Eat", "Drop"], "slot_box": [605, 213, 36, 32]},
            {"slot": 2, "id": 2434, "name": "Prayer potion(4)", "qty": 1, "noted": False, "actions": ["Drink", "Drop"], "slot_box": [647, 213, 36, 32]},
            {"slot": 3, "id": 143, "name": "Prayer potion(1)", "qty": 1, "noted": False, "actions": ["Drink", "Drop"], "slot_box": [689, 213, 36, 32]},
            {"slot": 4, "id": 141, "name": "Prayer potion(2)", "qty": 1, "noted": False, "actions": ["Drink", "Drop"], "slot_box": [563, 249, 36, 32]},
        ]),
        "equipment": list(equipment or []),
        "bank": {"open": bank_open},
        "ge": {"open": ge_open},
        "dialogue": {"open": False, "kind": "closed", "dialogue_hash": None},
        "menu": {"open": False, "entries": []},
        "recent_chat": [],
        "last_selection": None,
    }


def _prayer_state(*, protect_melee: bool = True, quick_active: bool = True, prayer: int = 14):
    return {
        "logged_in": True,
        "prayer_points": prayer,
        "prayer_max": 43,
        "quick_prayer_active": quick_active,
        "quick_prayer_orb_box": [519, 80, 49, 26],
        "active_prayers": ["PROTECT_FROM_MELEE"] if protect_melee else [],
        "prayers": [{"name": "Protect from Melee", "active": protect_melee}],
    }


class CombatGuardTests(unittest.TestCase):
    def test_prayer_orb_click_box_uses_right_center(self) -> None:
        self.assertEqual(
            combat_guard._prayer_orb_click_box([519, 80, 49, 26]),
            [546, 80, 17, 26],
        )

    def test_overworld_proximity_uses_aggressive_allowlist_and_aggression_level(self) -> None:
        prayer_off = {"active_prayers": [], "quick_prayer_active": False,
                      "quick_prayer_orb_box": [519, 80, 49, 26]}
        snap = _combat_snap(hp=14, max_hp=14, prayer=35, in_combat=False, attackers=[])
        snap["player"]["tile"] = [3200, 3200, 0]
        for name in ("Citizen", "Thief", "Mourner"):
            dec = combat_guard.evaluate_guard_action(
                snap, prayer_off, quick_prayer_varbit=16384,
                nearby_npcs=[{"name": name, "combat_level": 50, "distance": 2, "actions": ["Attack"]}],
            )
            self.assertFalse(dec["prox_armed"], name)
        for name in ("Dark wizard", "Khazard trooper"):
            dec = combat_guard.evaluate_guard_action(
                snap, prayer_off, quick_prayer_varbit=16384,
                nearby_npcs=[{"name": name, "combat_level": 50, "distance": 2, "actions": ["Attack"]}],
            )
            self.assertTrue(dec["prox_armed"], name)

        snap["player"]["combat_level"] = 102
        dec = combat_guard.evaluate_guard_action(
            snap, prayer_off, quick_prayer_varbit=16384,
            nearby_npcs=[{"name": "Dark wizard", "combat_level": 50, "distance": 2, "actions": ["Attack"]}],
        )
        self.assertFalse(dec["prox_armed"])  # 102 > 2*50+1

    def test_in_combat_arms_without_nearby_npc_on_first_tick(self) -> None:
        snap = _combat_snap(hp=14, max_hp=14, prayer=35, in_combat=True, attackers=[])
        snap["player"]["tile"] = [3200, 3200, 0]
        dec = combat_guard.evaluate_guard_action(
            snap,
            {"active_prayers": [], "quick_prayer_active": False,
             "quick_prayer_orb_box": [519, 80, 49, 26]},
            quick_prayer_varbit=16384,
            nearby_npcs=[],
        )
        self.assertEqual(dec["action"], "enable_quick_prayer")

    def test_monte_carlo_calibrated_defaults(self) -> None:
        self.assertEqual(combat_guard.DEFAULT_POLL_MS, 300)
        self.assertEqual(combat_guard.DEFAULT_PRAY_FLOOR, 18)
        self.assertEqual(combat_guard.DEFAULT_HP_FLOOR, 9)
        self.assertEqual(combat_guard.DEFAULT_COOLDOWN_MS, 1800)

    def test_priority_1_eat_beats_prayer_and_opens_inventory_tab_if_closed(self) -> None:
        snap = _combat_snap(hp=6, max_hp=11, prayer=10, active_tab=5)  # Prayer tab open, HP & Prayer both critical
        dec = combat_guard.evaluate_guard_action(snap, _prayer_state(protect_melee=False, quick_active=False))
        self.assertEqual(dec["action"], "eat_food")
        self.assertEqual(dec["priority"], 1)
        self.assertEqual(dec["target_item"]["name"], "Monkfish")
        self.assertTrue(dec["would_open_inventory_tab"])
        self.assertEqual(
            dec["steps"],
            [
                {"action": "click_box", "box": [626, 168, 33, 36]},
                {"action": "click_box", "box": [605, 213, 36, 32]},
            ],
        )

    def test_priority_2_drinks_lowest_dose_prayer_potion_first(self) -> None:
        snap = _combat_snap(hp=11, max_hp=11, prayer=14, active_tab=3)
        dec = combat_guard.evaluate_guard_action(snap, _prayer_state(protect_melee=True, quick_active=True))
        self.assertEqual(dec["action"], "drink_prayer")
        self.assertEqual(dec["priority"], 2)
        self.assertEqual(dec["target_item"]["name"], "Prayer potion(1)")
        self.assertEqual(dec["target_item"]["dose"], 1)
        self.assertEqual(dec["steps"], [{"action": "click_box", "box": [689, 213, 36, 32]}])

        # With (1) gone, selects (2) before (4) and skips noted potions.
        snap2 = _combat_snap(
            hp=11,
            max_hp=11,
            prayer=14,
            inventory=[
                {"slot": 0, "id": 144, "name": "Prayer potion(1)", "qty": 5, "noted": True, "actions": ["Drop"], "slot_box": [563, 213, 36, 32]},
                {"slot": 2, "id": 2434, "name": "Prayer potion(4)", "qty": 1, "noted": False, "actions": ["Drink"], "slot_box": [647, 213, 36, 32]},
                {"slot": 4, "id": 3028, "name": "Super restore(2)", "qty": 1, "noted": False, "actions": ["Drink"], "slot_box": [563, 249, 36, 32]},
            ],
        )
        dec2 = combat_guard.evaluate_guard_action(snap2, _prayer_state(protect_melee=True))
        self.assertEqual(dec2["target_item"]["name"], "Super restore(2)")

    def test_auto_stamina_triggers_at_45_percent_while_moving(self) -> None:
        snap = _combat_snap(
            hp=11, max_hp=11, prayer=35, in_combat=False,
            attackers=[], inventory=[
                {"slot": 5, "id": 12631, "name": "Stamina potion(4)", "qty": 1,
                 "noted": False, "actions": ["Drink"], "slot_box": [605, 285, 36, 32]},
            ],
        )
        snap["player"].update({"run_energy": 4500, "is_running": True})
        dec = combat_guard.evaluate_guard_action(snap, _prayer_state(protect_melee=False, quick_active=False))
        self.assertEqual(dec["action"], "drink_stamina")
        self.assertEqual(dec["target_item"]["name"], "Stamina potion(4)")
        self.assertIn("action=drink_stamina", dec["reason"])

    def test_auto_stamina_holds_during_dialogue(self) -> None:
        snap = _combat_snap(
            hp=11, max_hp=11, prayer=35, in_combat=False,
            attackers=[], inventory=[
                {"slot": 5, "id": 12631, "name": "Stamina potion(4)", "qty": 1,
                 "noted": False, "actions": ["Drink"], "slot_box": [605, 285, 36, 32]},
            ],
        )
        snap["player"].update({"run_energy": 4500, "is_running": True})
        snap["dialogue"] = {"open": True}
        dec = combat_guard.evaluate_guard_action(snap, _prayer_state(protect_melee=False, quick_active=False))
        self.assertNotEqual(dec["action"], "drink_stamina")

    def test_auto_stamina_respects_cooldown(self) -> None:
        snap = _combat_snap(
            hp=11, max_hp=11, prayer=35, in_combat=False,
            attackers=[], inventory=[
                {"slot": 5, "id": 12631, "name": "Stamina potion(4)", "qty": 1,
                 "noted": False, "actions": ["Drink"], "slot_box": [605, 285, 36, 32]},
            ],
        )
        snap["player"].update({"run_energy": 4500, "is_running": True})
        dec = combat_guard.evaluate_guard_action(
            snap, _prayer_state(protect_melee=False, quick_active=False),
            stamina_cooldown_active=True,
        )
        self.assertNotEqual(dec["action"], "drink_stamina")

    def test_auto_stamina_skips_stationary_bank_checkpoint(self) -> None:
        snap = _combat_snap(
            hp=11, max_hp=11, prayer=35, in_combat=False,
            attackers=[], inventory=[
                {"slot": 5, "id": 12631, "name": "Stamina potion(4)", "qty": 1,
                 "noted": False, "actions": ["Drink"], "slot_box": [605, 285, 36, 32]},
            ], bank_open=True,
        )
        snap["player"].update({"run_energy": 4500, "is_running": False, "is_idle": True, "idle_ticks": 11})
        dec = combat_guard.evaluate_guard_action(snap, _prayer_state(protect_melee=False, quick_active=False))
        self.assertEqual(dec["action"], "skip")

    def test_auto_stamina_prefers_lowest_stamina_dose_before_super_energy(self) -> None:
        snap = _combat_snap(
            hp=11, max_hp=11, prayer=35, in_combat=False,
            attackers=[], inventory=[
                {"slot": 5, "id": 3016, "name": "Super energy(1)", "qty": 1,
                 "noted": False, "actions": ["Drink"], "slot_box": [605, 285, 36, 32]},
                {"slot": 6, "id": 12631, "name": "Stamina potion(2)", "qty": 1,
                 "noted": False, "actions": ["Drink"], "slot_box": [647, 285, 36, 32]},
                {"slot": 7, "id": 12625, "name": "Stamina potion(1)", "qty": 1,
                 "noted": False, "actions": ["Drink"], "slot_box": [689, 285, 36, 32]},
            ],
        )
        snap["player"].update({"run_energy": 45, "is_running": True})
        dec = combat_guard.evaluate_guard_action(snap, _prayer_state(protect_melee=False, quick_active=False))
        self.assertEqual(dec["action"], "drink_stamina")
        self.assertEqual(dec["target_item"]["name"], "Stamina potion(1)")

    def test_priority_3_enables_quick_prayer_when_protect_melee_drops_in_combat(self) -> None:
        snap = _combat_snap(hp=11, max_hp=11, prayer=25, in_combat=True)
        dec = combat_guard.evaluate_guard_action(snap, _prayer_state(protect_melee=False, quick_active=False, prayer=25))
        self.assertEqual(dec["action"], "enable_quick_prayer")
        self.assertEqual(dec["priority"], 3)
        self.assertEqual(dec["target_box"], [546, 80, 17, 26])

    def test_smart_overworld_vs_dungeon_and_combat_prayer_sipping(self) -> None:
        # 1. T3++ drink-when-armed (default True): when Protect Melee IS actively armed on overworld,
        # sip before bleeding to 0/43 (fixes the safe_overworld_prayer_drain bleed-to-0 bug!).
        overworld = _combat_snap(hp=11, max_hp=11, prayer=14, in_combat=False, attackers=[])
        overworld["player"]["tile"] = [2520, 3496, 0]
        dec_t3 = combat_guard.evaluate_guard_action(
            overworld,
            _prayer_state(protect_melee=True, quick_active=True, prayer=14),
            quick_prayer_varbit=16384,
        )
        self.assertEqual(dec_t3["action"], "drink_prayer")
        self.assertFalse(dec_t3["in_dungeon"])

        # 1b. Legacy opt-out (drink_when_armed=False) preserves safe_overworld_prayer_drain skip.
        dec_ow = combat_guard.evaluate_guard_action(
            overworld,
            _prayer_state(protect_melee=True, quick_active=True, prayer=14),
            drink_when_armed=False,
        )
        self.assertEqual(dec_ow["action"], "none")
        self.assertEqual(dec_ow["reason"], "safe_overworld_prayer_drain")

        # 2. Underground / dungeon (y >= 6400, in_combat=False) with protect prayer ON -> DOES drink!
        dungeon = _combat_snap(hp=11, max_hp=11, prayer=14, in_combat=False, attackers=[])
        dungeon["player"]["tile"] = [2575, 9865, 0]
        dec_dg = combat_guard.evaluate_guard_action(dungeon, _prayer_state(protect_melee=True, quick_active=True, prayer=14))
        self.assertEqual(dec_dg["action"], "drink_prayer")
        self.assertTrue(dec_dg["in_dungeon"])

        # 3. Overworld IN combat -> DOES drink!
        ow_combat = _combat_snap(hp=11, max_hp=11, prayer=14, in_combat=True)
        ow_combat["player"]["tile"] = [2520, 3496, 0]
        dec_c = combat_guard.evaluate_guard_action(ow_combat, _prayer_state(protect_melee=True, quick_active=True, prayer=14))
        self.assertEqual(dec_c["action"], "drink_prayer")

        # 4. Explicit --always-drink-when-active overrides drink_when_armed=False.
        dec_force = combat_guard.evaluate_guard_action(
            overworld,
            _prayer_state(protect_melee=True, quick_active=True, prayer=14),
            drink_when_armed=False,
            always_drink_when_active=True,
        )
        self.assertEqual(dec_force["action"], "drink_prayer")

    def test_varbit_4102_zero_guard_never_clicks_unconfigured_orb(self) -> None:
        snap = _combat_snap(hp=11, max_hp=11, prayer=30, in_combat=True)
        # Varbit 4102 == 0 -> refuses orb click and emits structured warning!
        dec = combat_guard.evaluate_guard_action(
            snap,
            _prayer_state(protect_melee=False, quick_active=False, prayer=30),
            quick_prayer_varbit=0,
        )
        self.assertEqual(dec["action"], "none")
        self.assertEqual(dec["reason"], "quick_prayers_unconfigured")
        self.assertTrue(dec["quick_prayers_unconfigured"])
        self.assertIn("QUICK_PRAYERS_UNCONFIGURED", dec["advisory_alert"])

        # Varbit 4102 missing when require_varbit_4102=True -> fails closed!
        dec_missing = combat_guard.evaluate_guard_action(
            snap,
            _prayer_state(protect_melee=False, quick_active=False, prayer=30),
            quick_prayer_varbit=None,
            require_varbit_4102=True,
        )
        self.assertEqual(dec_missing["action"], "none")
        self.assertEqual(dec_missing["reason"], "quick_prayers_unconfigured")

        # Varbit 4102 == 16384 (Protect from Melee) -> enables orb cleanly!
        dec_ok = combat_guard.evaluate_guard_action(
            snap,
            _prayer_state(protect_melee=False, quick_active=False, prayer=30),
            quick_prayer_varbit=16384,
            require_varbit_4102=True,
        )
        self.assertEqual(dec_ok["action"], "enable_quick_prayer")
        self.assertEqual(dec_ok["target_box"], [546, 80, 17, 26])

    def test_t3pp_dungeon_sticky_and_overworld_proximity_arm_and_5tick_auto_off(self) -> None:
        # 1. Dungeon (y >= 6400, not boss room): Fix #2 allows safe auto-OFF
        # after >=10 safe ticks when nearest hostile > 14 (0 hostiles = 999).
        dungeon = _combat_snap(hp=11, max_hp=11, prayer=35, in_combat=False, attackers=[])
        dungeon["player"]["tile"] = [2575, 9865, 0]
        dec_dg = combat_guard.evaluate_guard_action(
            dungeon,
            _prayer_state(protect_melee=True, quick_active=True, prayer=35),
            quick_prayer_varbit=16384,
            nearby_npcs=[],
            safe_ticks=10,
        )
        self.assertEqual(dec_dg["action"], "disable_quick_prayer")
        self.assertTrue(dec_dg["sticky_zone"])
        self.assertTrue(dec_dg["in_dungeon"])
        # Boss-room sticky still never auto-OFFs underground.
        dec_boss = combat_guard.evaluate_guard_action(
            dungeon,
            _prayer_state(protect_melee=True, quick_active=True, prayer=35),
            quick_prayer_varbit=16384,
            nearby_npcs=[],
            safe_ticks=10,
            boss_room=True,
        )
        self.assertEqual(dec_boss["action"], "none")
        self.assertTrue(dec_boss["in_boss_room"])

        # 2. Overworld hostile NPC within R=7 (Khazard Trooper lvl 25 @ dist=6) -> pre-arms quick-prayer!
        overworld = _combat_snap(hp=11, max_hp=11, prayer=35, in_combat=False, attackers=[])
        overworld["player"]["tile"] = [2530, 3250, 0]
        trooper = {"id": 200, "name": "Khazard Trooper", "combat_level": 25, "distance": 6, "actions": ["Attack"]}
        gnome_passive = {"id": 6095, "name": "Gnome", "combat_level": 1, "distance": 2, "actions": ["Talk-to", "Attack", "Pickpocket"]}
        dec_arm = combat_guard.evaluate_guard_action(
            overworld,
            _prayer_state(protect_melee=False, quick_active=False, prayer=35),
            quick_prayer_varbit=16384,
            nearby_npcs=[gnome_passive, trooper],
        )
        self.assertEqual(dec_arm["action"], "enable_quick_prayer")
        self.assertIn("prox_hostile_6_le_7", dec_arm["reason"])

        # Passive low-level Gnome alone at dist=2 does NOT arm quick-prayer!
        dec_passive = combat_guard.evaluate_guard_action(
            overworld,
            _prayer_state(protect_melee=False, quick_active=False, prayer=35),
            quick_prayer_varbit=16384,
            nearby_npcs=[gnome_passive],
        )
        self.assertEqual(dec_passive["action"], "none")

        # 3. Overworld hysteresis + N=10 consecutive safe ticks in stateful CombatGuard:
        # Hostile at dist=8 (inside R+H=9 hysteresis band) keeps prayer ON; once >9 for 10 distinct ticks -> auto-OFF!
        now = [100.0]
        state = {"tick": 5000, "npcs": [{"name": "Khazard Trooper", "combat_level": 25, "distance": 8, "actions": ["Attack"]}], "qp_on": True}
        dispatched = []

        class T3Rpc:
            def snapshot(self):
                s = _combat_snap(tick=state["tick"], hp=11, max_hp=11, prayer=35, in_combat=False, attackers=[])
                s["player"]["tile"] = [2530, 3250, 0]
                return s

            def prayer(self):
                return _prayer_state(protect_melee=state["qp_on"], quick_active=state["qp_on"], prayer=35)

            def get(self, ep):
                if ep.startswith("/v1/varbits"):
                    return {"varbits": {"4102": 16384, "4103": 1 if state["qp_on"] else 0}}
                if ep.startswith("/v1/entities"):
                    return {"npcs": list(state["npcs"])}
                raise AssertionError(f"unexpected endpoint {ep}")

        class T3Cua:
            @staticmethod
            def acquire_input_lock():
                return cua_backend.acquire_input_lock()

            @staticmethod
            def run_steps(steps, **kw):
                dispatched.append(steps)
                state["qp_on"] = not state["qp_on"]
                return {"backend": "cua", "step_count": len(steps)}

        guard = combat_guard.CombatGuard(live=True, rpc=T3Rpc(), cua=T3Cua(), clock=lambda: now[0])
        # Dist=8 <= 9 hysteresis -> stays idle, safe_ticks=0
        r0 = guard.poll_once()
        self.assertEqual(r0["status"], "idle")
        self.assertEqual(r0["safe_ticks"], 0)

        # Clear hostiles (> 9) -> ticks 1..9 stay idle, tick 10 fires disable_quick_prayer!
        state["npcs"] = []
        for step in range(1, 10):
            state["tick"] += 1
            now[0] += 0.6
            r = guard.poll_once()
            self.assertEqual(r["status"], "idle")
            self.assertEqual(r["safe_ticks"], step)
            self.assertEqual(len(dispatched), 0)

        state["tick"] += 1
        now[0] += 0.6
        r5 = guard.poll_once()
        self.assertEqual(r5["status"], "executed")
        self.assertEqual(r5["action"], "disable_quick_prayer")
        self.assertEqual(len(dispatched), 1)
        self.assertEqual(dispatched[0], [{"action": "click_box", "box": [546, 80, 17, 26]}])

    def test_prayer_doses_seconds_telemetry_and_opt_in_emergency_tele(self) -> None:
        # Stocked inventory: (4) + (1) + (2) = 7 doses; 14 prayer * 4.0 = 56.0s.
        stocked = _combat_snap(hp=11, max_hp=11, prayer=14, in_combat=True)
        dec_s = combat_guard.evaluate_guard_action(stocked, _prayer_state(protect_melee=True, prayer=14))
        self.assertEqual(dec_s["prayer_doses_remaining"], 7)
        self.assertEqual(dec_s["prayer_seconds_left"], 56.0)
        self.assertIsNone(dec_s["advisory_alert"])

        # 0 doses + prayer <= 6 in dungeon with Varrock teleport tab:
        # Default emergency_tele_pray=0 -> advisory alert ONLY, NO teleport click!
        zero_doses = _combat_snap(
            hp=11,
            max_hp=11,
            prayer=5,
            in_combat=True,
            inventory=[
                {"slot": 0, "id": 8007, "name": "Varrock teleport", "qty": 1, "noted": False, "actions": ["Break", "Drop"], "slot_box": [563, 213, 36, 32]},
            ],
        )
        dec_adv = combat_guard.evaluate_guard_action(zero_doses, _prayer_state(protect_melee=True, prayer=5))
        self.assertEqual(dec_adv["prayer_doses_remaining"], 0)
        self.assertEqual(dec_adv["prayer_seconds_left"], 20.0)
        self.assertEqual(dec_adv["advisory_alert"], "CRITICAL_0_DOSES_PRAYER_LOW")
        self.assertEqual(dec_adv["action"], "none")

        # Opt-in --emergency-tele-pray 6 -> Priority 0 clicks Varrock teleport tab!
        dec_tele = combat_guard.evaluate_guard_action(
            zero_doses,
            _prayer_state(protect_melee=True, prayer=5),
            emergency_tele_pray=6,
        )
        self.assertEqual(dec_tele["action"], "emergency_teleport")
        self.assertEqual(dec_tele["priority"], 0)
        self.assertEqual(dec_tele["target_item"]["name"], "Varrock teleport")
        self.assertEqual(dec_tele["steps"], [{"action": "click_box", "box": [563, 213, 36, 32]}])

    def test_safety_guards_skip_bank_ge_stale_and_logged_out(self) -> None:
        for label, kwargs in (
            ("not_logged_in", {"logged_in": False}),
            ("bank_open", {"bank_open": True}),
            ("ge_open", {"ge_open": True}),
            ("stale", {"stale_ms": 2000}),
        ):
            snap = _combat_snap(hp=4, max_hp=11, prayer=5, **kwargs)
            dec = combat_guard.evaluate_guard_action(snap, _prayer_state(protect_melee=False, quick_active=False))
            self.assertEqual(dec["action"], "skip", label)

    def test_three_tick_cooldown_prevents_double_drink_and_dry_run_never_clicks(self) -> None:
        now = [100.0]
        dispatched = []

        class FakeRpc:
            def snapshot(self):
                return _combat_snap(hp=11, max_hp=11, prayer=12)

            def prayer(self):
                return _prayer_state(protect_melee=True, quick_active=True, prayer=12)

        class FakeCua:
            @staticmethod
            def acquire_input_lock():
                return cua_backend.acquire_input_lock()

            @staticmethod
            def run_steps(steps, **kwargs):
                dispatched.append(steps)
                return {"backend": "cua", "step_count": len(steps)}

        # Dry-run never dispatches.
        dry_guard = combat_guard.CombatGuard(live=False, rpc=FakeRpc(), cua=FakeCua(), clock=lambda: now[0])
        r_dry = dry_guard.poll_once()
        self.assertEqual(r_dry["status"], "dry_run")
        self.assertEqual(r_dry["action"], "drink_prayer")
        self.assertEqual(len(dispatched), 0)

        # Live dispatches once, holds 1800ms cooldown, then fires again after cooldown expires.
        live_guard = combat_guard.CombatGuard(live=True, cooldown_ms=1800, rpc=FakeRpc(), cua=FakeCua(), clock=lambda: now[0])
        r1 = live_guard.poll_once()
        self.assertEqual(r1["status"], "executed")
        self.assertEqual(len(dispatched), 1)

        now[0] += 0.6  # 600ms (1 tick) -> still in cooldown
        r2 = live_guard.poll_once()
        self.assertEqual(r2["status"], "cooldown")
        self.assertEqual(len(dispatched), 1)

        now[0] += 1.3  # 1900ms total -> cooldown elapsed
        r3 = live_guard.poll_once()
        self.assertEqual(r3["status"], "executed")
        self.assertEqual(len(dispatched), 2)

    def test_vitals_alert_in_verified_click_and_fast_step(self) -> None:
        # Healthy out-of-combat -> no vitals block emitted.
        safe = _combat_snap(hp=11, max_hp=11, prayer=35, in_combat=False, attackers=[])
        self.assertIsNone(extract_vitals_alert(safe))

        # Low prayer & low HP in combat -> explicit alerts included in verified_click & fast_step.
        danger_b = _combat_snap(tick=4000, hp=6, max_hp=11, prayer=12, in_combat=True)
        danger_a = _combat_snap(tick=4001, hp=6, max_hp=11, prayer=12, in_combat=True)
        snaps = iter([danger_b, danger_a])
        vc_out = verified_click(
            ClickTarget(canvas_box=(100, 100, 20, 20), label="test"),
            ["tick_advance"],
            reader=lambda: next(snaps),
            dispatcher=lambda t, b: {"ok": True},
        )
        self.assertEqual(vc_out["status"], "verified")
        self.assertIn("vitals", vc_out)
        self.assertIn("LOW_HP_EAT_NOW", vc_out["vitals"]["alert"])
        self.assertIn("LOW_PRAYER_DRINK_POTION_NOW", vc_out["vitals"]["alert"])
        self.assertEqual(vc_out["vitals"]["attackers"], ["Hobgoblin (lvl 28)"])

        fs_out = run_fast_steps(
            "poh",
            max_steps=1,
            planners={"poh": lambda *a, **kw: {"status": "closed"}},
            reader=lambda: danger_b,
            judge=None,
        )
        self.assertIn("vitals", fs_out)
        self.assertIn("LOW_PRAYER_DRINK_POTION_NOW", fs_out["vitals"]["alert"])

    def test_fcntl_input_lock_serializes_concurrent_open_fds_and_supports_reentrancy(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            lock_file = Path(td) / "test-cua.lock"
            # Re-entrant acquisition in same thread must not deadlock.
            with cua_backend.acquire_input_lock(lock_path=lock_file, timeout_s=0.5):
                with cua_backend.acquire_input_lock(lock_path=lock_file, timeout_s=0.5):
                    pass

            # External flock holder blocks acquire_input_lock until released or timeout.
            holder_fd = os.open(str(lock_file), os.O_CREAT | os.O_RDWR, 0o600)
            try:
                fcntl.flock(holder_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                with self.assertRaises(TimeoutError):
                    with cua_backend.acquire_input_lock(lock_path=lock_file, timeout_s=0.08):
                        pass

                events = []

                def release_later():
                    time.sleep(0.08)
                    events.append("released")
                    fcntl.flock(holder_fd, fcntl.LOCK_UN)

                t = threading.Thread(target=release_later)
                t.start()
                with cua_backend.acquire_input_lock(lock_path=lock_file, timeout_s=1.0):
                    events.append("acquired")
                t.join()
                self.assertEqual(events, ["released", "acquired"])
            finally:
                try:
                    fcntl.flock(holder_fd, fcntl.LOCK_UN)
                except OSError:
                    pass
                os.close(holder_fd)

    def test_closed_inventory_tab_opens_tab_for_prayer_potion_and_cooldown_1200ms(self) -> None:
        # Exact Fight Arena regression (t=14338): inv_open=False -> slot_box=None while holding 3 doses!
        inv_no_boxes = [
            {"slot": 10, "id": 139, "name": "Prayer potion(3)", "qty": 1, "noted": False, "actions": ["Drink"], "slot_box": None},
        ]
        snap = _combat_snap(hp=12, max_hp=12, prayer=14, in_combat=False, attackers=[], active_tab=5, inventory=inv_no_boxes)
        snap["tabs"] = {}  # Force fallback [627, 168, 33, 36]
        prayer_st = {"active_prayers": ["PROTECT_FROM_MELEE"], "quick_prayer_active": True, "quick_prayer_orb_box": [519, 80, 49, 26]}
        dec = combat_guard.evaluate_guard_action(snap, prayer_st, quick_prayer_varbit=16384)
        self.assertEqual(dec["action"], "open_inventory_tab")
        self.assertEqual(dec["priority"], 2)
        self.assertEqual(dec["target_box"], [627, 168, 33, 36])
        self.assertEqual(dec["steps"], [{"action": "click_box", "box": [627, 168, 33, 36]}])

        # Also test widgets.tabs.inventory override + combat pre-open at pray=21 <= pray_floor+4 (22)
        snap_pre = _combat_snap(hp=12, max_hp=12, prayer=21, in_combat=True, active_tab=5, inventory=inv_no_boxes)
        snap_pre["widgets"] = {"tabs": {"inventory": [628, 169, 32, 35]}}
        dec_pre = combat_guard.evaluate_guard_action(snap_pre, prayer_st, quick_prayer_varbit=16384)
        self.assertEqual(dec_pre["action"], "open_inventory_tab")
        self.assertEqual(dec_pre["target_box"], [628, 169, 32, 35])
        self.assertIn("preopen_inv_combat_prayer_21", dec_pre["reason"])

        # Verify CombatGuard enforces 1200ms cooldown on inventory_tab bucket (not 1800ms)
        now = [100.0]
        dispatched: list = []

        class _FakeCua:
            def acquire_input_lock(self):
                from contextlib import nullcontext
                return nullcontext()

            def run_steps(self, steps, **kw):
                dispatched.append(steps)
                return {"ok": True}

        class _FakeRpc:
            def snapshot(self):
                return snap

            def prayer(self):
                return prayer_st

            def varbits(self, ids):
                return {"varbits": {"4102": 16384, "4103": 1}}

            def entities(self, radius=12):
                return {"npcs": []}

        guard = combat_guard.CombatGuard(live=True, rpc=_FakeRpc(), cua=_FakeCua(), clock=lambda: now[0], wall_ms=lambda: int(snap["ts_ms"]))
        r1 = guard.poll_once()
        self.assertEqual(r1["status"], "executed")
        self.assertEqual(r1["action"], "open_inventory_tab")
        self.assertEqual(len(dispatched), 1)
        now[0] += 0.9  # 900ms < 1200ms -> cooldown
        r2 = guard.poll_once()
        self.assertEqual(r2["status"], "cooldown")
        now[0] += 0.4  # 1300ms >= 1200ms -> fires again cleanly
        r3 = guard.poll_once()
        self.assertEqual(r3["status"], "executed")
        self.assertEqual(len(dispatched), 2)

    def test_closed_inventory_tab_opens_tab_for_food_when_hp_low(self) -> None:
        inv_no_boxes = [
            {"slot": 4, "id": 7946, "name": "Monkfish", "qty": 1, "noted": False, "actions": ["Eat"], "slot_box": None},
        ]
        snap = _combat_snap(hp=8, max_hp=11, prayer=35, in_combat=True, active_tab=5, inventory=inv_no_boxes)
        snap["widgets"] = {"tabs": {"inventory": [627, 168, 33, 36]}}
        dec = combat_guard.evaluate_guard_action(snap, {"active_prayers": ["PROTECT_FROM_MELEE"]}, quick_prayer_varbit=16384)
        self.assertEqual(dec["action"], "open_inventory_tab")
        self.assertEqual(dec["priority"], 1)
        self.assertEqual(dec["target_box"], [627, 168, 33, 36])
        self.assertIn("open_inv_for_food_hp_8", dec["reason"])

    def test_f4_safe_tower_caged_lesser_demon_and_non_aggressive_npcs_filtered(self) -> None:
        prayer_off = {"active_prayers": [], "quick_prayer_active": False, "quick_prayer_orb_box": [519, 80, 49, 26]}
        # 1. Wizards' Tower plane-2 caged Lesser demon + Wizard + Guard + Mounted terrorbird gnome -> NEVER arms!
        snap_tower = _combat_snap(hp=13, max_hp=13, prayer=24, in_combat=False, attackers=[], inventory=[])
        snap_tower["player"]["tile"] = [3109, 3161, 2]
        tower_npcs = [
            {"name": "Lesser demon", "combat_level": 82, "actions": ["Attack"], "tile": [3110, 3162, 2], "distance": 1},
            {"name": "Wizard", "combat_level": 9, "actions": ["Attack"], "tile": [3108, 3161, 2], "distance": 1},
            {"name": "Mounted terrorbird gnome", "combat_level": 31, "actions": ["Attack"], "tile": [3107, 3160, 2], "distance": 2},
            {"name": "Guard", "combat_level": 21, "actions": ["Attack"], "tile": [3106, 3160, 2], "distance": 3},
            {"name": "Tortoise", "combat_level": 79, "actions": ["Attack"], "tile": [3106, 3159, 2], "distance": 3},
        ]
        dec_tower = combat_guard.evaluate_guard_action(
            snap_tower,
            prayer_off,
            quick_prayer_varbit=16384,
            nearby_npcs=tower_npcs,
        )
        self.assertEqual(dec_tower["action"], "none")
        self.assertFalse(dec_tower["prox_armed"])
        self.assertEqual(dec_tower["nearest_hostile_dist"], 999)

        # 2. Uncaged Lesser demon in Karamja Volcano (plane 0, y >= 6400) IS still treated as hostile!
        snap_volcano = _combat_snap(hp=25, max_hp=25, prayer=30, in_combat=False, attackers=[])
        snap_volcano["player"]["tile"] = [2835, 9560, 0]
        dec_volcano = combat_guard.evaluate_guard_action(
            snap_volcano,
            prayer_off,
            quick_prayer_varbit=16384,
            nearby_npcs=[{"name": "Lesser demon", "combat_level": 82, "actions": ["Attack"], "tile": [2838, 9560, 0], "distance": 3}],
        )
        self.assertEqual(dec_volcano["action"], "enable_quick_prayer")
        self.assertTrue(dec_volcano["prox_armed"])

    def test_f4_zero_dose_reserve_skips_only_when_prayer_le_8_and_not_in_combat(self) -> None:
        prayer_off = {"active_prayers": [], "quick_prayer_active": False, "quick_prayer_orb_box": [519, 80, 49, 26]}
        ogre = [{"name": "Ogre", "combat_level": 63, "actions": ["Attack"], "tile": [2595, 3160, 0], "distance": 5}]

        # 0 doses, prayer=19 > 8, !in_combat -> MUST STILL pre-arm (protects 13 HP grave runs!)
        snap_19 = _combat_snap(hp=13, max_hp=13, prayer=19, in_combat=False, attackers=[], inventory=[])
        snap_19["player"]["tile"] = [2590, 3160, 0]
        dec_19 = combat_guard.evaluate_guard_action(snap_19, prayer_off, quick_prayer_varbit=16384, nearby_npcs=ogre)
        self.assertEqual(dec_19["action"], "enable_quick_prayer")
        self.assertTrue(dec_19["prox_armed"])

        # 0 doses, prayer=8 <= 8, !in_combat -> skips proximity pre-arm to preserve emergency reserve!
        snap_8 = _combat_snap(hp=13, max_hp=13, prayer=8, in_combat=False, attackers=[], inventory=[])
        snap_8["player"]["tile"] = [2590, 3160, 0]
        dec_8 = combat_guard.evaluate_guard_action(snap_8, prayer_off, quick_prayer_varbit=16384, nearby_npcs=ogre)
        self.assertEqual(dec_8["action"], "none")
        self.assertFalse(dec_8["prox_armed"])

        # 0 doses, prayer=8 <= 8, IN COMBAT -> MUST STILL arm immediately!
        snap_8_combat = _combat_snap(hp=13, max_hp=13, prayer=8, in_combat=True, inventory=[])
        snap_8_combat["player"]["tile"] = [2590, 3160, 0]
        dec_8_combat = combat_guard.evaluate_guard_action(snap_8_combat, prayer_off, quick_prayer_varbit=16384, nearby_npcs=ogre)
        self.assertEqual(dec_8_combat["action"], "enable_quick_prayer")

    def test_market_guard_and_bank_open_do_not_prox_arm(self) -> None:
        prayer_off = {"active_prayers": [], "quick_prayer_active": False, "quick_prayer_orb_box": [519, 80, 49, 26]}
        # 1. Town/market guards and bankers do NOT prox-arm
        snap_market = _combat_snap(hp=14, max_hp=14, prayer=35, in_combat=False, attackers=[])
        town_npcs = [
            {"name": "Market Guard", "combat_level": 20, "actions": ["Attack"], "tile": [3092, 3245, 0], "distance": 2},
            {"name": "Varrock Guard", "combat_level": 21, "actions": ["Attack"], "tile": [3210, 3428, 0], "distance": 3},
            {"name": "Falador Guard", "combat_level": 21, "actions": ["Attack"], "tile": [2965, 3380, 0], "distance": 3},
            {"name": "Ardougne Guard", "combat_level": 21, "actions": ["Attack"], "tile": [2655, 3305, 0], "distance": 3},
            {"name": "Edgeville Guard", "combat_level": 21, "actions": ["Attack"], "tile": [3094, 3490, 0], "distance": 3},
            {"name": "Camelot Guard", "combat_level": 21, "actions": ["Attack"], "tile": [2757, 3477, 0], "distance": 3},
            {"name": "Banker", "combat_level": 10, "actions": ["Attack"], "tile": [3092, 3244, 0], "distance": 1},
        ]
        dec_market = combat_guard.evaluate_guard_action(snap_market, prayer_off, quick_prayer_varbit=16384, nearby_npcs=town_npcs)
        self.assertEqual(dec_market["action"], "none")
        self.assertFalse(dec_market["prox_armed"])

        # 2. Aggressive Khazard guard & Fortress guard MUST STILL prox-arm!
        for agg_name in ("Khazard guard", "Fortress guard"):
            dec_agg = combat_guard.evaluate_guard_action(
                snap_market,
                prayer_off,
                quick_prayer_varbit=16384,
                nearby_npcs=[{"name": agg_name, "combat_level": 23, "actions": ["Attack"], "tile": [2600, 3160, 0], "distance": 4}],
            )
            self.assertEqual(dec_agg["action"], "enable_quick_prayer", agg_name)
            self.assertTrue(dec_agg["prox_armed"], agg_name)

        # 3. bank_open == True and !in_combat NEVER prox-arms even with hostile NPC nearby
        snap_bank = _combat_snap(hp=14, max_hp=14, prayer=35, in_combat=False, attackers=[])
        snap_bank["bank"] = {"open": True}
        dec_bank = combat_guard.evaluate_guard_action(
            snap_bank,
            prayer_off,
            quick_prayer_varbit=16384,
            nearby_npcs=[{"name": "Khazard guard", "combat_level": 23, "actions": ["Attack"], "tile": [2600, 3160, 0], "distance": 2}],
        )
        self.assertEqual(dec_bank["action"], "skip")
        self.assertFalse(dec_bank["prox_armed"])

    def test_disarm_default_is_10_ticks(self) -> None:
        self.assertEqual(combat_guard.QP_DISARM_SAFE_TICKS, 10)
        self.assertEqual(combat_guard.CombatGuard().disarm_safe_ticks, 10)
        # 5 safe ticks no longer auto-OFFs on overworld (orb-flap fix).
        overworld = _combat_snap(hp=11, max_hp=11, prayer=35, in_combat=False, attackers=[])
        overworld["player"]["tile"] = [2530, 3250, 0]
        dec_5 = combat_guard.evaluate_guard_action(
            overworld,
            _prayer_state(protect_melee=True, quick_active=True, prayer=35),
            quick_prayer_varbit=16384,
            nearby_npcs=[],
            safe_ticks=5,
        )
        self.assertEqual(dec_5["action"], "none")
        dec_10 = combat_guard.evaluate_guard_action(
            overworld,
            _prayer_state(protect_melee=True, quick_active=True, prayer=35),
            quick_prayer_varbit=16384,
            nearby_npcs=[],
            safe_ticks=10,
        )
        self.assertEqual(dec_10["action"], "disable_quick_prayer")

    def test_dungeon_safe_auto_off_requires_10_ticks_and_dist_gt_14(self) -> None:
        dungeon = _combat_snap(hp=11, max_hp=11, prayer=35, in_combat=False, attackers=[])
        dungeon["player"]["tile"] = [2575, 9865, 0]
        far = [{"name": "Khazard Trooper", "combat_level": 25, "actions": ["Attack"], "distance": 20}]
        near_band = [{"name": "Khazard Trooper", "combat_level": 25, "actions": ["Attack"], "distance": 14}]
        qp_on = _prayer_state(protect_melee=True, quick_active=True, prayer=35)
        # 9 ticks -> still on.
        dec_9 = combat_guard.evaluate_guard_action(dungeon, qp_on, quick_prayer_varbit=16384, nearby_npcs=far, safe_ticks=9)
        self.assertEqual(dec_9["action"], "none")
        # 10 ticks, dist > 14 -> auto-OFF.
        dec_10 = combat_guard.evaluate_guard_action(dungeon, qp_on, quick_prayer_varbit=16384, nearby_npcs=far, safe_ticks=10)
        self.assertEqual(dec_10["action"], "disable_quick_prayer")
        self.assertIn("dungeon_safe", dec_10["reason"])
        # dist == 14 is not > 14 -> stays on.
        dec_14 = combat_guard.evaluate_guard_action(dungeon, qp_on, quick_prayer_varbit=16384, nearby_npcs=near_band, safe_ticks=10)
        self.assertEqual(dec_14["action"], "none")
        # In-combat never auto-OFFs underground.
        dungeon_combat = _combat_snap(hp=11, max_hp=11, prayer=35, in_combat=True)
        dungeon_combat["player"]["tile"] = [2575, 9865, 0]
        dec_combat = combat_guard.evaluate_guard_action(dungeon_combat, qp_on, quick_prayer_varbit=16384, nearby_npcs=far, safe_ticks=10)
        self.assertNotEqual(dec_combat["action"], "disable_quick_prayer")
        self.assertEqual(dec_combat["action"], "none")

    def test_dungeon_instant_rearm_when_hostile_le_7_or_in_combat(self) -> None:
        dungeon = _combat_snap(hp=11, max_hp=11, prayer=35, in_combat=False, attackers=[])
        dungeon["player"]["tile"] = [2575, 9865, 0]
        qp_off = _prayer_state(protect_melee=False, quick_active=False, prayer=35)
        close = [{"name": "Khazard Trooper", "combat_level": 25, "actions": ["Attack"], "distance": 6}]
        dec_close = combat_guard.evaluate_guard_action(dungeon, qp_off, quick_prayer_varbit=16384, nearby_npcs=close, safe_ticks=0)
        self.assertEqual(dec_close["action"], "enable_quick_prayer")
        self.assertTrue(dec_close["prox_armed"])
        dungeon_combat = _combat_snap(hp=11, max_hp=11, prayer=35, in_combat=True)
        dungeon_combat["player"]["tile"] = [2575, 9865, 0]
        dec_combat = combat_guard.evaluate_guard_action(dungeon_combat, qp_off, quick_prayer_varbit=16384, nearby_npcs=[], safe_ticks=0)
        self.assertEqual(dec_combat["action"], "enable_quick_prayer")

    def test_vitals_alert_gated_when_logged_out_or_zero_max_hp(self) -> None:
        logged_out = _combat_snap(hp=0, max_hp=0, prayer=0, logged_in=False, in_combat=False, attackers=[])
        dec_out = combat_guard.evaluate_guard_action(logged_out, _prayer_state(protect_melee=False, quick_active=False, prayer=0))
        self.assertEqual(dec_out["action"], "skip")
        self.assertIsNone(dec_out["vitals"]["alert"])
        self.assertNotIn("LOW_HP", str(dec_out["vitals"].get("alert")))
        # logged_in True but max_hp == 0 still gates (no false LOW_HP).
        zero_max = _combat_snap(hp=0, max_hp=0, prayer=0, logged_in=True, in_combat=True, inventory=[])
        dec_zero = combat_guard.evaluate_guard_action(zero_max, _prayer_state(protect_melee=False, quick_active=False, prayer=0))
        self.assertIsNone(dec_zero["vitals"]["alert"])
        # A real low-HP logged-in snapshot still alerts.
        danger = _combat_snap(hp=6, max_hp=11, prayer=12, in_combat=True)
        dec_danger = combat_guard.evaluate_guard_action(danger, _prayer_state(protect_melee=True, prayer=12))
        self.assertIn("LOW_HP", str(dec_danger["vitals"]["alert"]))


class SprintAEightFastStepTests(unittest.TestCase):
    def test_exact_quantity_bank_menu_guard_never_falls_back_to_withdraw_1_or_all(self) -> None:
        snap = {
            "menu": {
                "open": True,
                "entries": [
                    {"option": "Withdraw-1", "target": "Monkfish", "row_box": [10, 100, 180, 15]},
                    {"option": "Withdraw-All", "target": "Monkfish", "row_box": [10, 130, 180, 15]},
                ],
            }
        }
        # Exact qty=5 or qty=3 is NOT offered (and no Withdraw-X) -> must return None, never Withdraw-1/All!
        self.assertIsNone(_bank_menu_withdraw_box(snap, "Monkfish", "5"))
        self.assertIsNone(_bank_menu_withdraw_box(snap, "Monkfish", "3"))
        # Exact qty=1 or qty=all DOES match strictly.
        self.assertEqual(_bank_menu_withdraw_box(snap, "Monkfish", "1"), (10, 100, 180, 15))
        self.assertEqual(_bank_menu_withdraw_box(snap, "Monkfish", "all"), (10, 130, 180, 15))

    def test_tier0_equip_loadout_batches_items_and_verifies_observed_equipment(self) -> None:
        inv = [
            {"slot": 0, "id": 544, "name": "Monk's robe top", "qty": 1, "noted": False, "actions": ["Wear"], "slot_box": [563, 213, 36, 32]},
            {"slot": 1, "id": 542, "name": "Monk's robe", "qty": 1, "noted": False, "actions": ["Wear"], "slot_box": [605, 213, 36, 32]},
            {"slot": 2, "id": 1712, "name": "Amulet of glory(4)", "qty": 1, "noted": False, "actions": ["Wear"], "slot_box": [647, 213, 36, 32]},
        ]
        s_before = _combat_snap(hp=11, prayer=35, in_combat=False, attackers=[], active_tab=5, inventory=inv, equipment=[])
        s_after = _combat_snap(
            tick=3302,
            hp=11,
            prayer=35,
            in_combat=False,
            attackers=[],
            active_tab=3,
            inventory=[],
            equipment=[
                {"slot": "body", "name": "Monk's robe top"},
                {"slot": "legs", "name": "Monk's robe"},
                {"slot": "amulet", "name": "Amulet of glory(4)"},
            ],
        )
        # Dry-run plans tab click + 3 item clicks with zero dispatch.
        dry = run_fast_steps("equip", items="Monk's robe top,Monk's robe,Amulet of glory", dry_run=True, reader=lambda: s_before)
        self.assertEqual(dry["status"], "dry_run")
        self.assertEqual(len(dry["next_plan"]["steps"]), 4)  # inv tab + 3 items

        # Live batch dispatches all 4 steps in ONE call and finishes completed once observed equipped.
        snaps = [s_before, s_after]
        idx = [0]
        batches = []

        def fake_batch(steps):
            batches.append(steps)
            idx[0] = 1
            return {"backend": "cua", "step_count": len(steps)}

        res = run_fast_steps(
            "equip",
            items="Monk's robe top,Monk's robe,Amulet of glory",
            reader=lambda: snaps[min(idx[0], len(snaps) - 1)],
            batch_dispatcher=fake_batch,
        )
        self.assertEqual(res["status"], "completed")
        self.assertEqual(len(batches), 1)
        self.assertEqual(len(batches[0]), 4)
        self.assertEqual(res["plan"]["status"], "done")

    def test_dialogue_holds_prayer_drink_even_with_attackers_until_prayer_6(self) -> None:
        # Mercenary Captain facing player during Tourist Trap dialogue sets attackers non-empty.
        # At prayer=18 (>6) with dialogue open, combat_guard MUST hold drink_prayer so it never cancels dialogue.
        snap_18 = _combat_snap(
            hp=26, max_hp=26, prayer=18, in_combat=True,
            attackers=["Mercenary Captain (lvl 47)"],
        )
        snap_18["dialogue"] = {"open": True, "kind": "continue"}
        dec_18 = combat_guard.evaluate_guard_action(
            snap_18, _prayer_state(protect_melee=True, quick_active=True, prayer=18), pray_floor=18,
        )
        self.assertEqual(dec_18["action"], "none")

        # At prayer=3 (<=3), safety overrides dialogue hold and drinks immediately.
        snap_3 = _combat_snap(
            hp=26, max_hp=26, prayer=3, in_combat=True,
            attackers=["Mercenary Captain (lvl 47)"],
        )
        snap_3["dialogue"] = {"open": True, "kind": "continue"}
        dec_3 = combat_guard.evaluate_guard_action(
            snap_3, _prayer_state(protect_melee=True, quick_active=True, prayer=3), pray_floor=18,
        )
        self.assertEqual(dec_3["action"], "drink_prayer")

        # Transition flicker (_dialogue_recent=True) also holds at prayer=18.
        snap_flicker = _combat_snap(
            hp=26, max_hp=26, prayer=18, in_combat=True,
            attackers=["Mercenary Captain (lvl 47)"],
        )
        snap_flicker["_dialogue_recent"] = True
        dec_f = combat_guard.evaluate_guard_action(
            snap_flicker, _prayer_state(protect_melee=True, quick_active=True, prayer=18), pray_floor=18,
        )
        self.assertEqual(dec_f["action"], "none")

    def test_verified_click_fast_fails_after_3_no_delta_polls(self) -> None:
        t = [0.0]
        def fake_clock() -> float:
            return t[0]
        def fake_sleep(dt: float) -> None:
            t[0] += dt
        snap = _combat_snap(tick=5000, hp=26, max_hp=26, prayer=40, in_combat=False, attackers=[])
        snap["player"]["is_idle"] = True
        snap["player"]["dest_remaining"] = 0
        snap["player"]["animation"] = -1
        out = verified_click(
            ClickTarget(canvas_box=(100, 100, 20, 20), label="miss"),
            ["menu_open"],
            timeout_s=5.0,
            poll_interval_s=0.25,
            reader=lambda: snap,
            dispatcher=lambda tgt, b: {"ok": True},
            clock=fake_clock,
            sleeper=fake_sleep,
        )
        self.assertEqual(out["status"], "unverified")
        self.assertEqual(out.get("reason"), "no_state_delta_3polls")
        self.assertLess(t[0], 2.0)


class ContingencyShadowTests(unittest.TestCase):
    _SHADOW_KEYS = {"verdict", "variable", "severity", "ticks_to_lethal", "nearest_restore"}

    def _dry_guard(self, snap):
        now = [100.0]
        dispatched: list = []

        class _Rpc:
            def snapshot(self):
                return snap

            def prayer(self):
                return _prayer_state(protect_melee=True, quick_active=True, prayer=12)

            def varbits(self, ids):
                return {"varbits": {"4102": 16384, "4103": 1}}

            def entities(self, radius=12):
                return {"npcs": []}

        class _Cua:
            def acquire_input_lock(self):
                from contextlib import nullcontext
                return nullcontext()

            def run_steps(self, steps, **kw):
                dispatched.append(steps)
                return {"ok": True}

        guard = combat_guard.CombatGuard(live=False, rpc=_Rpc(), cua=_Cua(), clock=lambda: now[0])
        return guard, dispatched

    def test_poll_once_attaches_compact_shadow(self) -> None:
        snap = _combat_snap(hp=11, max_hp=11, prayer=12)
        guard, dispatched = self._dry_guard(snap)
        result = guard.poll_once()
        self.assertEqual(result["status"], "dry_run")
        self.assertEqual(result["action"], "drink_prayer")
        self.assertEqual(len(dispatched), 0)
        self.assertIn("contingency_shadow", result)
        shadow = result["contingency_shadow"]
        self.assertEqual(set(shadow.keys()), self._SHADOW_KEYS)
        self.assertIsNotNone(shadow["verdict"])
        self.assertIsNotNone(shadow["variable"])
        self.assertTrue(0 <= shadow["severity"] <= 100)

    def test_shadow_never_alters_guard_decision(self) -> None:
        snap = _combat_snap(hp=11, max_hp=11, prayer=12)
        fake_primary = {
            "primary": {
                "verdict": "EMERGENCY_TELE", "variable": "prayer", "severity": 100,
                "p_survive_without_action": 0.05, "ticks_to_lethal": 3,
                "reason": "patched", "recommended_action": "teleport_out",
                "nearest_restore": "W330 PoH via House tab",
            },
            "all": {}, "verdicts": [],
        }
        with mock.patch.object(
            combat_guard.contingency, "evaluate_contingencies", return_value=fake_primary
        ):
            guard, dispatched = self._dry_guard(snap)
            result = guard.poll_once()
        # Even an EMERGENCY shadow must not change the live guard action.
        self.assertEqual(result["action"], "drink_prayer")
        self.assertEqual(result["status"], "dry_run")
        self.assertEqual(len(dispatched), 0)
        self.assertEqual(result["contingency_shadow"]["verdict"], "EMERGENCY_TELE")
        self.assertEqual(result["contingency_shadow"]["variable"], "prayer")
        self.assertEqual(result["contingency_shadow"]["ticks_to_lethal"], 3)

    def test_shadow_never_throws(self) -> None:
        snap = _combat_snap(hp=11, max_hp=11, prayer=12)
        with mock.patch.object(
            combat_guard.contingency, "evaluate_contingencies",
            side_effect=RuntimeError("boom"),
        ):
            guard, dispatched = self._dry_guard(snap)
            result = guard.poll_once()  # must not raise
        self.assertEqual(result["action"], "drink_prayer")

        self.assertEqual(result["status"], "dry_run")
        self.assertEqual(result["contingency_shadow"]["verdict"], "SHADOW_UNAVAILABLE")
        self.assertEqual(set(result["contingency_shadow"].keys()), self._SHADOW_KEYS)

    def test_evaluate_guard_action_itself_has_no_shadow(self) -> None:
        # Shadow is a poll-dict concern only; the pure decision fn stays unchanged.
        snap = _combat_snap(hp=11, max_hp=11, prayer=12)
        dec = combat_guard.evaluate_guard_action(
            snap, _prayer_state(protect_melee=True, quick_active=True, prayer=12)
        )
        self.assertNotIn("contingency_shadow", dec)

    def test_poll_once_suppresses_emergency_shadow_on_skipped_ticks(self) -> None:
        # Even a mocked EMERGENCY contingency must not attach on skip ticks.
        fake_primary = {
            "primary": {
                "verdict": "EMERGENCY_TELE", "variable": "prayer", "severity": 100,
                "p_survive_without_action": 0.05, "ticks_to_lethal": 3,
                "reason": "patched", "recommended_action": "teleport_out",
                "nearest_restore": "W330 PoH via House tab",
            },
            "all": {}, "verdicts": [],
        }
        for label, kwargs in (
            ("not_logged_in", {"logged_in": False, "hp": 0, "max_hp": 0, "prayer": 0}),
            ("bank_open", {"bank_open": True, "hp": 11, "max_hp": 11, "prayer": 12}),
        ):
            snap = _combat_snap(**kwargs)
            with mock.patch.object(
                combat_guard.contingency, "evaluate_contingencies", return_value=fake_primary
            ):
                guard, _ = self._dry_guard(snap)
                result = guard.poll_once()
            self.assertEqual(result["action"], "skip", label)
            self.assertNotEqual(result["contingency_shadow"]["verdict"], "EMERGENCY_TELE", label)
            self.assertEqual(result["contingency_shadow"]["verdict"], "CONTINUE_SAFE", label)
            self.assertEqual(result["contingency_shadow"]["severity"], 0, label)

    def test_poll_once_logged_out_shadow_is_not_emergency_tele(self) -> None:
        # Unmocked: a logged-out shell with 0 doses must shadow CONTINUE_SAFE.
        snap = _combat_snap(hp=0, max_hp=0, prayer=0, logged_in=False, in_combat=False, attackers=[], inventory=[])
        guard, _ = self._dry_guard(snap)
        result = guard.poll_once()
        self.assertEqual(result["action"], "skip")
        self.assertNotEqual(result["contingency_shadow"]["verdict"], "EMERGENCY_TELE")
        self.assertEqual(result["contingency_shadow"]["verdict"], "CONTINUE_SAFE")


class TestSafespotAndCagedAttackerGuard(unittest.TestCase):
    def test_wizards_tower_caged_lesser_demon_attacker_does_not_arm_or_drink(self) -> None:
        # Mirrors exact live RuneLite RPC payload from Wizards' Tower plane 2 safespot.
        snap = _combat_snap(
            hp=31,
            max_hp=31,
            prayer=12,
            in_combat=True,
            attackers=[{"id": 2005, "name": "Lesser demon", "combat_level": 82, "tile": [3111, 3157, 2]}],
        )
        snap["tick"] = 105519
        snap["player"]["tile"] = [3111, 3159, 2]
        snap["combat"]["recent_hitsplats"] = [{"tick": 100066, "amount": 1, "type": 16}]
        npcs = [{"name": "Lesser demon", "combat_level": 82, "distance": 2, "tile": [3111, 3157, 2], "actions": ["Attack"]}]
        dec = combat_guard.evaluate_guard_action(
            snap,
            _prayer_state(protect_melee=False, quick_active=False, prayer=12),
            nearby_npcs=npcs,
            quick_prayer_varbit=16384,
            require_varbit_4102=True,
        )
        self.assertEqual(dec["action"], "none")
        self.assertFalse(dec["prox_armed"])

    def test_overworld_stationary_safespot_hold_and_instant_wakeup(self) -> None:
        import json as _json
        snap = _combat_snap(
            hp=31,
            max_hp=31,
            prayer=12,
            in_combat=True,
            attackers=[{"id": 2095, "name": "Ogre", "combat_level": 53, "tile": [2500, 3103, 0]}],
        )
        snap["tick"] = 2000
        snap["player"]["tile"] = [2500, 3100, 0]
        snap["combat"]["recent_hitsplats"] = []
        npcs = [{"name": "Ogre", "combat_level": 53, "distance": 3, "tile": [2500, 3103, 0], "actions": ["Attack"]}]

        # Confirmed stationary safespot (>=10 ticks, 0 hitsplats, dist>=2, full HP) -> no arm/drink!
        dec_hold = combat_guard.evaluate_guard_action(
            snap,
            _prayer_state(protect_melee=False, quick_active=False, prayer=12),
            nearby_npcs=npcs,
            quick_prayer_varbit=16384,
            require_varbit_4102=True,
            safespot_ticks=combat_guard.QP_SAFESPOT_HOLD_TICKS,
        )
        self.assertTrue(dec_hold["safespot_hold"])
        self.assertEqual(dec_hold["action"], "none")

        # Instant wakeup when a fresh hitsplat lands (ranged/mage or breach)!
        snap_hit = _json.loads(_json.dumps(snap))
        snap_hit["player"]["prayer"] = 35
        snap_hit["combat"]["recent_hitsplats"] = [{"tick": 1998, "amount": 4, "type": 16}]
        dec_hit = combat_guard.evaluate_guard_action(
            snap_hit,
            _prayer_state(protect_melee=False, quick_active=False, prayer=35),
            nearby_npcs=npcs,
            quick_prayer_varbit=16384,
            require_varbit_4102=True,
            safespot_ticks=combat_guard.QP_SAFESPOT_HOLD_TICKS,
        )
        self.assertFalse(dec_hit["safespot_hold"])
        self.assertEqual(dec_hit["action"], "enable_quick_prayer")

        # Instant wakeup when any hostile closes to melee distance (dist == 1)!
        snap_adj = _json.loads(_json.dumps(snap))
        snap_adj["player"]["prayer"] = 35
        snap_adj["combat"]["attackers"][0]["tile"] = [2500, 3101, 0]
        npcs_adj = [{"name": "Ogre", "combat_level": 53, "distance": 1, "tile": [2500, 3101, 0], "actions": ["Attack"]}]
        dec_adj = combat_guard.evaluate_guard_action(
            snap_adj,
            _prayer_state(protect_melee=False, quick_active=False, prayer=35),
            nearby_npcs=npcs_adj,
            quick_prayer_varbit=16384,
            require_varbit_4102=True,
            safespot_ticks=combat_guard.QP_SAFESPOT_HOLD_TICKS,
        )
        self.assertFalse(dec_adj["safespot_hold"])
        self.assertEqual(dec_adj["action"], "enable_quick_prayer")


if __name__ == "__main__":
    unittest.main()
