"""Offline unit tests for tools.contingency (deterministic, read-only)."""

from __future__ import annotations

import time
import unittest

from tools import contingency
from tools.contingency import (
    CONTINUE_SAFE,
    CONSUME_NOW,
    DETOUR_RESTORE,
    EMERGENCY_TELE,
    RETREAT_RESTOCK,
    evaluate_contingencies,
    evaluate_desert,
    evaluate_escape,
    evaluate_hp_food,
    evaluate_poison,
    evaluate_prayer,
    evaluate_run,
)

CANONICAL_KEYS = {
    "verdict", "variable", "severity", "p_survive_without_action",
    "ticks_to_lethal", "reason", "recommended_action", "nearest_restore",
}


def assert_canonical(test, v: dict) -> None:
    test.assertEqual(set(v.keys()), CANONICAL_KEYS)
    test.assertIn(v["verdict"], {CONTINUE_SAFE, CONSUME_NOW, DETOUR_RESTORE, RETREAT_RESTOCK, EMERGENCY_TELE})
    test.assertTrue(0 <= v["severity"] <= 100)
    test.assertTrue(0.0 <= v["p_survive_without_action"] <= 1.0)


class TestCanonicalShape(unittest.TestCase):
    def test_all_evaluators_return_canonical_shape(self):
        snap = {
            "prayer": 30, "max_prayer": 99, "prayer_doses": 2, "protect_active": True,
            "hp": 80, "max_hp": 99, "food_total_heal": 40, "food_count": 2,
            "in_combat": False, "poison_damage": 0, "antipoison_doses": 1,
            "in_desert": False, "waterskin_sips": 4, "has_knife_for_cactus": True,
            "run_energy": 9000, "stamina_doses": 1, "weight_kg": 0.0,
            "remaining_walk_tiles": 10, "escape_teles": 3, "free_inv_slots": 10,
            "ammo_or_rune_casts_left": 50, "required_free_slots": 2,
        }
        res = evaluate_contingencies(snap)
        self.assertIn("primary", res)
        self.assertIn("all", res)
        self.assertIn("verdicts", res)
        self.assertEqual(set(res["all"].keys()), {"prayer", "hp_food", "poison", "desert", "run", "escape"})
        for v in res["all"].values():
            assert_canonical(self, v)
        self.assertEqual(res["primary"], res["verdicts"][0])
        # verdicts sorted by severity desc.
        sevs = [v["severity"] for v in res["verdicts"]]
        self.assertEqual(sevs, sorted(sevs, reverse=True))

    def test_empty_snapshot_is_deterministic(self):
        r1 = evaluate_contingencies({})
        r2 = evaluate_contingencies({})
        self.assertEqual(r1, r2)
        # Empty telemetry has no combat task or nearby hostile, so the 0-dose
        # prayer verdict is safe wandering (never a doomsday tele).
        self.assertEqual(r1["all"]["prayer"]["verdict"], CONTINUE_SAFE)

    def test_healthy_snapshot_continues(self):
        snap = {"prayer": 90, "max_prayer": 99, "prayer_doses": 3, "hp": 95, "max_hp": 99,
                "food_total_heal": 40, "food_count": 2, "run_energy": 9000,
                "remaining_walk_tiles": 5, "escape_teles": 4, "free_inv_slots": 10}
        res = evaluate_contingencies(snap)
        self.assertEqual(res["primary"]["verdict"], CONTINUE_SAFE)

    def test_deterministic_repeated_calls(self):
        snap = {"prayer": 5, "prayer_doses": 0, "hp": 30, "max_hp": 99, "food_total_heal": 10,
                "in_combat": True, "poison_damage": 3, "in_desert": True,
                "waterskin_sips": 0, "run_energy": 100, "remaining_walk_tiles": 500,
                "escape_teles": 0, "free_inv_slots": 0, "required_free_slots": 5}
        npcs = [{"name": "Boss", "max_hit": 25, "aggressive": True}]
        ctx = {"requires_combat": True, "is_boss": True}
        self.assertEqual(
            evaluate_contingencies(snap, nearby_npcs=npcs, task_context=ctx),
            evaluate_contingencies(snap, nearby_npcs=npcs, task_context=ctx),
        )

    def test_fast_per_evaluation(self):
        snap = {"prayer": 25, "prayer_doses": 2, "hp": 80, "max_hp": 99}
        contingency.evaluate_contingencies(snap)
        t0 = time.perf_counter()
        n = 2000
        for _ in range(n):
            contingency.evaluate_contingencies(snap)
        per_ms = (time.perf_counter() - t0) / n * 1000
        self.assertLess(per_ms, 1.0, f"per-eval {per_ms:.3f}ms exceeds 1ms budget")

    def test_never_mutates_inputs(self):
        snap = {"prayer": 0, "prayer_doses": 0, "hp": 50, "max_hp": 99}
        npcs = [{"name": "Boss", "max_hit": 30, "aggressive": True}]
        res = evaluate_contingencies(snap, nearby_npcs=npcs, task_context={"requires_combat": True})
        self.assertEqual(snap, {"prayer": 0, "prayer_doses": 0, "hp": 50, "max_hp": 99})
        self.assertEqual(npcs, [{"name": "Boss", "max_hit": 30, "aggressive": True}])
        self.assertIn("primary", res)


class TestPrayer(unittest.TestCase):
    def test_ana_mine_safe_continue_zero_prayer_zero_doses(self):
        snap = {"prayer": 0, "prayer_doses": 0, "hp": 90, "max_hp": 99}
        npcs = [{"name": "Guard", "max_hit": 0, "aggressive": False},
                {"name": "Camel", "max_hit": 0, "aggressive": False}]
        ctx = {"is_safe_area": True}
        v = evaluate_prayer(snap, nearby_npcs=npcs, task_context=ctx)
        assert_canonical(self, v)
        self.assertEqual(v["verdict"], CONTINUE_SAFE)
        self.assertEqual(v["variable"], "prayer")
        self.assertEqual(v["p_survive_without_action"], 1.0)
        # Aggregator must not override the safe prayer verdict with a retreat.
        res = evaluate_contingencies(snap, nearby_npcs=npcs, task_context=ctx)
        self.assertEqual(res["all"]["prayer"]["verdict"], CONTINUE_SAFE)

    def test_safe_area_alias_key(self):
        v = evaluate_prayer({"prayer": 0, "prayer_doses": 0},
                            nearby_npcs=[], task_context={"safe_quest_area": True})
        self.assertEqual(v["verdict"], CONTINUE_SAFE)

    def test_lethal_boss_zero_dose_emergency_tele(self):
        snap = {"prayer": 0, "prayer_doses": 0, "hp": 50, "max_hp": 99, "in_combat": True}
        npcs = [{"name": "Khazard Warlord", "max_hit": 35, "aggressive": True}]
        v = evaluate_prayer(snap, nearby_npcs=npcs, task_context={"requires_combat": True})
        self.assertEqual(v["verdict"], EMERGENCY_TELE)
        self.assertEqual(v["severity"], 100)
        self.assertEqual(v["nearest_restore"], "W330 PoH via House tab")
        self.assertIsNotNone(v["ticks_to_lethal"])

    def test_zero_dose_no_threat_detours_to_monastery(self):
        v = evaluate_prayer({"prayer": 0, "prayer_doses": 0, "hp": 90, "max_hp": 99},
                            task_context={"requires_combat": True})
        self.assertEqual(v["verdict"], DETOUR_RESTORE)
        self.assertEqual(v["nearest_restore"], "Monastery")

    def test_zero_dose_safe_wandering_continues(self):
        # No combat task and no nearby aggressive hostile: safe wandering
        # with 0 doses continues instead of detouring/tele-ing (Fix #1).
        v = evaluate_prayer({"prayer": 0, "prayer_doses": 0, "hp": 90, "max_hp": 99})
        self.assertEqual(v["verdict"], CONTINUE_SAFE)
        self.assertNotEqual(v["verdict"], EMERGENCY_TELE)

    def test_low_prayer_with_dose_consume_now(self):
        v = evaluate_prayer({"prayer": 3, "prayer_doses": 2, "max_prayer": 99, "hp": 90},
                            nearby_npcs=[{"name": "Hobgoblin", "max_hit": 12, "aggressive": True}],
                            task_context={"requires_combat": True})
        self.assertEqual(v["verdict"], CONSUME_NOW)

    def test_no_doses_low_prayer_detour(self):
        v = evaluate_prayer({"prayer": 30, "max_prayer": 99, "prayer_doses": 0, "hp": 90},
                            nearby_npcs=[{"name": "Hobgoblin", "max_hit": 12, "aggressive": True}],
                            task_context={"requires_combat": True})
        self.assertEqual(v["verdict"], DETOUR_RESTORE)

    def test_healthy_prayer_continues(self):
        snap = {"prayer": 90, "max_prayer": 99, "prayer_doses": 3, "protect_active": True,
                "hp": 90, "max_hp": 99}
        v = evaluate_prayer(snap, nearby_npcs=[{"name": "Hobgoblin", "max_hit": 12, "aggressive": True}],
                            task_context={"requires_combat": True})
        self.assertEqual(v["verdict"], CONTINUE_SAFE)

    def test_protect_active_does_not_save_zero_prayer(self):
        v = evaluate_prayer({"prayer": 0, "prayer_doses": 0, "protect_active": True, "hp": 90, "in_combat": True},
                            nearby_npcs=[{"name": "Boss", "max_hit": 30, "aggressive": True}],
                            task_context={"requires_combat": True})
        self.assertEqual(v["verdict"], EMERGENCY_TELE)


class TestNotLoggedInAndLethalGate(unittest.TestCase):
    """High-ROI Fix Batch #1: logged-out gate + lethal-threat prayer gate."""

    def test_logged_out_flag_returns_continue_severity0(self):
        snap = {"logged_in": False, "prayer": 0, "prayer_doses": 0, "hp": 0, "max_hp": 0, "in_combat": True}
        v = evaluate_prayer(snap, nearby_npcs=[{"name": "Boss", "max_hit": 30, "aggressive": True}])
        assert_canonical(self, v)
        self.assertEqual(v["verdict"], CONTINUE_SAFE)
        self.assertEqual(v["severity"], 0)
        self.assertEqual(v["reason"], "not_logged_in")
        # Aggregator also never teles while logged out.
        res = evaluate_contingencies(snap, nearby_npcs=[{"name": "Boss", "max_hit": 30, "aggressive": True}])
        self.assertEqual(res["primary"]["verdict"], CONTINUE_SAFE)
        self.assertEqual(res["primary"]["severity"], 0)
        self.assertEqual(res["primary"]["reason"], "not_logged_in")

    def test_zero_max_hp_returns_continue_severity0(self):
        snap = {"prayer": 0, "prayer_doses": 0, "hp": 0, "max_hp": 0, "in_combat": True}
        v = evaluate_prayer(snap, nearby_npcs=[{"name": "Boss", "max_hit": 30, "aggressive": True}])
        self.assertEqual(v["verdict"], CONTINUE_SAFE)
        self.assertEqual(v["severity"], 0)
        self.assertEqual(v["reason"], "not_logged_in")

    def test_out_of_combat_distant_hostile_never_tele(self):
        snap = {"prayer": 0, "prayer_doses": 0, "hp": 90, "max_hp": 99, "in_combat": False}
        npcs = [{"name": "Hobgoblin", "max_hit": 30, "aggressive": True, "dist": 15}]
        # No combat task -> safe wandering continues.
        v = evaluate_prayer(snap, nearby_npcs=npcs)
        self.assertEqual(v["verdict"], CONTINUE_SAFE)
        self.assertNotEqual(v["verdict"], EMERGENCY_TELE)
        # Combat task explicitly requested -> detour, still never tele.
        v2 = evaluate_prayer(snap, nearby_npcs=npcs, task_context={"requires_combat": True})
        self.assertEqual(v2["verdict"], DETOUR_RESTORE)
        self.assertNotEqual(v2["verdict"], EMERGENCY_TELE)

    def test_close_hostile_non_lethal_hit_never_tele(self):
        # Hostile at 5 tiles but max_hit (10) < hp (90): nearby yet not
        # lethal, so restore-before-engaging, never emergency tele.
        snap = {"prayer": 0, "prayer_doses": 0, "hp": 90, "max_hp": 99, "in_combat": False}
        npcs = [{"name": "Goblin", "max_hit": 10, "aggressive": True, "dist": 5}]
        v = evaluate_prayer(snap, nearby_npcs=npcs, task_context={"requires_combat": True})
        self.assertEqual(v["verdict"], DETOUR_RESTORE)
        self.assertNotEqual(v["verdict"], EMERGENCY_TELE)

    def test_close_hostile_lethal_hit_emergency_without_in_combat(self):
        # Hostile at 5 tiles with max_hit >= hp is a lethal threat even
        # before in_combat flips True.
        snap = {"prayer": 0, "prayer_doses": 0, "hp": 50, "max_hp": 99, "in_combat": False}
        npcs = [{"name": "Boss", "max_hit": 60, "aggressive": True, "dist": 5}]
        v = evaluate_prayer(snap, nearby_npcs=npcs)
        self.assertEqual(v["verdict"], EMERGENCY_TELE)

    def test_distance_alias_distance_counts_as_close(self):
        snap = {"prayer": 0, "prayer_doses": 0, "hp": 50, "max_hp": 99, "in_combat": False}
        npcs = [{"name": "Boss", "max_hit": 60, "aggressive": True, "distance": 6}]
        v = evaluate_prayer(snap, nearby_npcs=npcs)
        self.assertEqual(v["verdict"], EMERGENCY_TELE)


class TestHpFood(unittest.TestCase):
    def test_one_hit_ko_emergency_tele(self):
        snap = {"hp": 20, "max_hp": 99, "food_total_heal": 10, "food_count": 1, "in_combat": True}
        v = evaluate_hp_food(snap, nearby_npcs=[{"name": "Boss", "max_hit": 35, "aggressive": True}])
        self.assertEqual(v["verdict"], EMERGENCY_TELE)
        self.assertEqual(v["ticks_to_lethal"], 1)

    def test_ko_next_hit_but_food_covers_consume_now(self):
        snap = {"hp": 25, "max_hp": 99, "food_total_heal": 40, "food_count": 3, "in_combat": True}
        v = evaluate_hp_food(snap, nearby_npcs=[{"name": "Boss", "max_hit": 30, "aggressive": True}])
        self.assertEqual(v["verdict"], CONSUME_NOW)
        self.assertEqual(v["recommended_action"], "eat_food")

    def test_chip_budget_critical_consume_now(self):
        snap = {"hp": 40, "max_hp": 99, "food_total_heal": 5, "food_count": 1, "in_combat": True}
        v = evaluate_hp_food(snap, nearby_npcs=[{"name": "Goblin", "max_hit": 15, "aggressive": True}])
        self.assertEqual(v["verdict"], CONSUME_NOW)
        self.assertEqual(v["ticks_to_lethal"], 3)

    def test_out_of_combat_low_hp_eat(self):
        v = evaluate_hp_food({"hp": 10, "max_hp": 99, "food_total_heal": 60, "food_count": 4})
        self.assertEqual(v["verdict"], CONSUME_NOW)

    def test_out_of_combat_low_hp_no_food_continues(self):
        # Tuned: stable out-of-combat HP with no food eats at the next shop.
        v = evaluate_hp_food({"hp": 30, "max_hp": 99, "food_total_heal": 0, "food_count": 0})
        self.assertEqual(v["verdict"], CONTINUE_SAFE)
        self.assertEqual(v["nearest_restore"], "bank")

    def test_healthy_hp_continues(self):
        self.assertEqual(evaluate_hp_food({"hp": 95, "max_hp": 99, "food_total_heal": 40, "food_count": 2})["verdict"],
                         CONTINUE_SAFE)

    def test_zero_hp_emergency(self):
        v = evaluate_hp_food({"hp": 0, "max_hp": 99, "food_total_heal": 0, "food_count": 0})
        self.assertEqual(v["verdict"], EMERGENCY_TELE)
        self.assertEqual(v["ticks_to_lethal"], 0)


class TestPoison(unittest.TestCase):
    def test_no_poison_continues(self):
        v = evaluate_poison({"poison_damage": 0, "hp": 90})
        self.assertEqual(v["verdict"], CONTINUE_SAFE)
        self.assertIsNone(v["ticks_to_lethal"])

    def test_poison_with_antipoison_consume_now(self):
        v = evaluate_poison({"poison_damage": 3, "antipoison_doses": 2, "hp": 90, "food_total_heal": 20})
        self.assertEqual(v["verdict"], CONSUME_NOW)
        self.assertEqual(v["ticks_to_lethal"], 36)

    def test_poison_countdown_critical_emergency(self):
        # (20 + 10) // 5 = 6 ticks to lethal.
        v = evaluate_poison({"poison_damage": 5, "antipoison_doses": 0, "hp": 20, "food_total_heal": 10})
        self.assertEqual(v["verdict"], EMERGENCY_TELE)
        self.assertEqual(v["ticks_to_lethal"], 6)
        self.assertEqual(v["nearest_restore"], "Ferox Enclave via Ring of Dueling")

    def test_poison_countdown_detour_pool(self):
        # (30 + 20) // 2 = 25 ticks -> detour band (<=25 tuned).
        v = evaluate_poison({"poison_damage": 2, "antipoison_doses": 0, "hp": 30, "food_total_heal": 20})
        self.assertEqual(v["verdict"], DETOUR_RESTORE)
        self.assertEqual(v["ticks_to_lethal"], 25)
        self.assertEqual(v["nearest_restore"], "Ferox Enclave via Ring of Dueling")

    def test_poison_long_countdown_consume_now(self):
        # (60 + 20) // 2 = 40 ticks -> tuned in-place antidote-soon, not a detour.
        v = evaluate_poison({"poison_damage": 2, "antipoison_doses": 0, "hp": 60, "food_total_heal": 20})
        self.assertEqual(v["verdict"], CONSUME_NOW)
        self.assertEqual(v["recommended_action"], "buy_antidote_soon")

    def test_poison_exact_ticks_formula(self):
        v = evaluate_poison({"poison_damage": 2, "antipoison_doses": 0, "hp": 61, "food_total_heal": 21})
        self.assertEqual(v["ticks_to_lethal"], 41)


class TestDesert(unittest.TestCase):
    def test_not_in_desert_continues(self):
        self.assertEqual(evaluate_desert({"in_desert": False})["verdict"], CONTINUE_SAFE)

    def test_desert_with_sips_continues(self):
        v = evaluate_desert({"in_desert": True, "waterskin_sips": 6, "hp": 90,
                             "food_total_heal": 40, "has_knife_for_cactus": False})
        self.assertEqual(v["verdict"], CONTINUE_SAFE)
        self.assertIsNotNone(v["ticks_to_lethal"])

    def test_desert_no_sips_with_knife_detours_to_cactus(self):
        # Tuned: only a tight budget (<=300 ticks) detours; healthy budgets ride out.
        v = evaluate_desert({"in_desert": True, "waterskin_sips": 0, "hp": 30,
                             "food_total_heal": 10, "has_knife_for_cactus": True})
        self.assertEqual(v["verdict"], DETOUR_RESTORE)
        self.assertEqual(v["nearest_restore"], "Shantay cactus")
        self.assertEqual(v["recommended_action"], "detour_shantay_cactus")

    def test_desert_healthy_budget_no_sips_continues(self):
        # (80+40)*5 = 600 ticks of budget is healthy: no detour even with 0 sips.
        v = evaluate_desert({"in_desert": True, "waterskin_sips": 0, "hp": 80,
                             "food_total_heal": 40, "has_knife_for_cactus": True})
        self.assertEqual(v["verdict"], CONTINUE_SAFE)

    def test_desert_no_sips_no_knife_low_hp_emergency(self):
        v = evaluate_desert({"in_desert": True, "waterskin_sips": 0, "hp": 5,
                             "food_total_heal": 0, "has_knife_for_cactus": False})
        self.assertEqual(v["verdict"], EMERGENCY_TELE)
        self.assertEqual(v["ticks_to_lethal"], 25)
        self.assertEqual(v["nearest_restore"], "W330 PoH via House tab")

    def test_desert_no_sips_no_knife_moderate_hp_detours(self):
        # Tuned: (30+10)*5 = 200 ticks is a tight budget -> detour (not emergency).
        v = evaluate_desert({"in_desert": True, "waterskin_sips": 0, "hp": 30,
                             "food_total_heal": 10, "has_knife_for_cactus": False})
        self.assertEqual(v["verdict"], DETOUR_RESTORE)
        self.assertGreater(v["ticks_to_lethal"], 30)
        self.assertLessEqual(v["ticks_to_lethal"], 300)

    def test_desert_no_sips_no_knife_healthy_budget_continues(self):
        v = evaluate_desert({"in_desert": True, "waterskin_sips": 0, "hp": 80,
                             "food_total_heal": 40, "has_knife_for_cactus": False})
        self.assertEqual(v["verdict"], CONTINUE_SAFE)
        self.assertGreater(v["ticks_to_lethal"], 300)

    def test_desert_ticks_formula(self):
        # 2 sips*15 + (50+10)*5 = 30 + 300 = 330.
        v = evaluate_desert({"in_desert": True, "waterskin_sips": 2, "hp": 50,
                             "food_total_heal": 10, "has_knife_for_cactus": False})
        self.assertEqual(v["ticks_to_lethal"], 330)


class TestRun(unittest.TestCase):
    def test_post_2025_drain_formula_and_weight_clamp(self):
        self.assertEqual(contingency.drain_per_tick(0), 54)
        self.assertEqual(contingency.drain_per_tick(64), 115)
        self.assertEqual(contingency.drain_per_tick(100), 115)
        self.assertEqual(contingency.drain_per_tick(0, stamina_active=True), 16)

    def test_post_2025_regen_formula_and_agility_scaling(self):
        self.assertEqual(contingency.regen_per_tick(1), 15)
        self.assertEqual(contingency.regen_per_tick(26), 17)
        self.assertEqual(contingency.regen_per_tick(99), 24)
        self.assertEqual(contingency.regen_per_tick(26, graceful=True), 22)
        self.assertGreater(contingency.drain_per_tick(0, agility=1),
                           contingency.drain_per_tick(0, agility=99))

    def test_stamina_effective_gain_includes_instant_and_reduction_window(self):
        v = evaluate_run({
            "run_energy": 0, "stamina_doses": 1, "weight_kg": 0.0,
            "remaining_walk_tiles": 400,
        })
        # 200 ticks * 54 drain, with one dose saving 70% for the full window,
        # plus the exact 2000-point instant restore, leaves only a small gap.
        self.assertEqual(v["verdict"], CONSUME_NOW)
        self.assertEqual(contingency.STAMINA_INSTANT_RESTORE, 2000)

    def test_no_walk_continues(self):
        self.assertEqual(evaluate_run({"remaining_walk_tiles": 0})["verdict"], CONTINUE_SAFE)

    def test_run_budget_covers_path_continues(self):
        v = evaluate_run({"run_energy": 9000, "stamina_doses": 0, "weight_kg": 0.0,
                          "remaining_walk_tiles": 100})
        self.assertEqual(v["verdict"], CONTINUE_SAFE)

    def test_run_shortfall_with_stamina_consume_now(self):
        v = evaluate_run({"run_energy": 500, "stamina_doses": 2, "weight_kg": 0.0,
                          "remaining_walk_tiles": 800})
        self.assertEqual(v["verdict"], CONSUME_NOW)
        self.assertEqual(v["recommended_action"], "drink_stamina")

    def test_run_shortfall_detour_poh(self):
        # Tuned: shortfalls only detour while engaged (deep gap).
        v = evaluate_run({"run_energy": 500, "stamina_doses": 0, "weight_kg": 0.0,
                          "remaining_walk_tiles": 800, "in_combat": True})
        self.assertEqual(v["verdict"], DETOUR_RESTORE)
        self.assertEqual(v["nearest_restore"], "W330 PoH via House tab")

    def test_run_shortfall_out_of_combat_continues(self):
        v = evaluate_run({"run_energy": 500, "stamina_doses": 0, "weight_kg": 0.0,
                          "remaining_walk_tiles": 800})
        self.assertEqual(v["verdict"], CONTINUE_SAFE)

    def test_overweight_retreat_restock(self):
        v = evaluate_run({"run_energy": 500, "stamina_doses": 0, "weight_kg": 25.0,
                          "remaining_walk_tiles": 800, "in_combat": True})
        self.assertEqual(v["verdict"], RETREAT_RESTOCK)
        self.assertEqual(v["nearest_restore"], "bank")

    def test_overweight_out_of_combat_continues(self):
        v = evaluate_run({"run_energy": 500, "stamina_doses": 0, "weight_kg": 25.0,
                          "remaining_walk_tiles": 800})
        self.assertEqual(v["verdict"], CONTINUE_SAFE)

    def test_weighted_cost_increases_shortfall(self):
        light = evaluate_run({"run_energy": 2000, "stamina_doses": 0, "weight_kg": 0.0,
                              "remaining_walk_tiles": 100})
        heavy = evaluate_run({"run_energy": 2000, "stamina_doses": 0, "weight_kg": 30.0,
                              "remaining_walk_tiles": 100})
        self.assertGreaterEqual(heavy["severity"], light["severity"])


class TestEscape(unittest.TestCase):
    def test_no_telemetry_continues(self):
        self.assertEqual(evaluate_escape({})["verdict"], CONTINUE_SAFE)

    def test_boss_zero_escape_retreat(self):
        # Engaged boss with 0 teles retreats; pre-engage is a CONTINUE errand.
        v = evaluate_escape({"escape_teles": 0, "free_inv_slots": 10, "in_combat": True},
                            task_context={"is_boss": True})
        self.assertEqual(v["verdict"], RETREAT_RESTOCK)
        self.assertEqual(v["nearest_restore"], "bank")

    def test_boss_zero_escape_preengage_continues(self):
        v = evaluate_escape({"escape_teles": 0, "free_inv_slots": 10},
                            task_context={"is_boss": True})
        self.assertEqual(v["verdict"], CONTINUE_SAFE)

    def test_combat_zero_escape_retreat(self):
        v = evaluate_escape({"escape_teles": 0, "in_combat": True},
                            task_context={"requires_combat": True})
        self.assertEqual(v["verdict"], RETREAT_RESTOCK)

    def test_full_bag_blocks_pickup(self):
        # Tuned: full bag is an in-place drop-junk CONSUME, not a retreat.
        v = evaluate_escape({"escape_teles": 2, "free_inv_slots": 1, "required_free_slots": 3},
                            task_context={"needs_pickup": True})
        self.assertEqual(v["verdict"], CONSUME_NOW)
        self.assertEqual(v["recommended_action"], "drop_junk_free_slots")

    def test_zero_ammo_boss_retreat(self):
        v = evaluate_escape({"escape_teles": 2, "free_inv_slots": 10, "ammo_or_rune_casts_left": 0,
                             "in_combat": True},
                            task_context={"is_boss": True})
        self.assertEqual(v["verdict"], RETREAT_RESTOCK)

    def test_zero_ammo_no_boss_detours(self):
        v = evaluate_escape({"escape_teles": 2, "free_inv_slots": 10, "ammo_or_rune_casts_left": 0,
                             "in_combat": True})
        self.assertEqual(v["verdict"], DETOUR_RESTORE)

    def test_zero_ammo_noncombat_continues(self):
        v = evaluate_escape({"escape_teles": 2, "free_inv_slots": 10, "ammo_or_rune_casts_left": 0})
        self.assertEqual(v["verdict"], CONTINUE_SAFE)

    def test_healthy_escape_continues(self):
        v = evaluate_escape({"escape_teles": 4, "free_inv_slots": 8, "required_free_slots": 2,
                             "ammo_or_rune_casts_left": 100},
                            task_context={"is_boss": True})
        self.assertEqual(v["verdict"], CONTINUE_SAFE)

    def test_single_tele_before_boss_continues(self):
        # Tuned: 1 tele is still an escape; no nag-detour.
        v = evaluate_escape({"escape_teles": 1, "free_inv_slots": 8},
                            task_context={"is_boss": True})
        self.assertEqual(v["verdict"], CONTINUE_SAFE)


class TestAggregation(unittest.TestCase):
    def test_priority_highest_severity_wins(self):
        snap = {"prayer": 90, "max_prayer": 99, "prayer_doses": 3, "hp": 20, "max_hp": 99,
                "food_total_heal": 0, "food_count": 0, "in_combat": True}
        res = evaluate_contingencies(snap, nearby_npcs=[{"name": "Boss", "max_hit": 30, "aggressive": True}])
        self.assertEqual(res["primary"]["variable"], "hp_food")
        self.assertEqual(res["primary"]["verdict"], EMERGENCY_TELE)

    def test_all_six_present_with_mixed_verdicts(self):
        snap = {"prayer": 3, "prayer_doses": 1, "max_prayer": 99, "hp": 70, "max_hp": 99,
                "food_total_heal": 20, "in_desert": True, "waterskin_sips": 5,
                "poison_damage": 2, "antipoison_doses": 1,
                "run_energy": 8000, "remaining_walk_tiles": 50,
                "escape_teles": 5, "free_inv_slots": 10}
        res = evaluate_contingencies(snap)
        self.assertEqual(len(res["verdicts"]), 6)
        self.assertEqual(len(res["all"]), 6)

    def test_tie_break_is_deterministic(self):
        snap = {"prayer": 90, "max_prayer": 99, "prayer_doses": 3, "hp": 90, "max_hp": 99}
        a = evaluate_contingencies(snap)["primary"]["variable"]
        b = evaluate_contingencies(snap)["primary"]["variable"]
        self.assertEqual(a, b)


if __name__ == "__main__":
    unittest.main()
