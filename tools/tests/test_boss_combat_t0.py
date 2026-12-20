"""Unit tests for Phase 1 boss combat upgrades (combat_guard + CUA urgent lock + Tier-0 rs pray/cast)."""
from __future__ import annotations

import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Any, Dict, List

_TOOLS_DIR = Path(__file__).resolve().parents[1]
if str(_TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(_TOOLS_DIR))

import combat_guard  # noqa: E402
import combat_t0  # noqa: E402
import cua_backend  # noqa: E402


def _boss_snap(
    *,
    hp: int = 33,
    max_hp: int = 33,
    prayer: int = 35,
    max_prayer: int = 43,
    active_tab: int = 3,
    in_combat: bool = True,
    attackers: List[Dict[str, Any]] | None = None,
    inventory: List[Dict[str, Any]] | None = None,
    run_energy: int = 10000,
    is_running: bool = False,
) -> Dict[str, Any]:
    return {
        "logged_in": True,
        "stale_ms": 50,
        "tick": 1000,
        "active_tab": active_tab,
        "player": {
            "tile": [2515, 4629, 0],
            "hp": hp,
            "max_hp": max_hp,
            "prayer": prayer,
            "max_prayer": max_prayer,
            "combat_level": 42,
            "run_energy": run_energy,
            "is_running": is_running,
            "in_combat": in_combat,
        },
        "combat": {
            "in_combat": in_combat,
            "attackers": attackers if attackers is not None else [],
        },
        "inventory": inventory if inventory is not None else [
            {"slot": 0, "id": 7946, "name": "Monkfish", "qty": 1, "noted": False, "actions": ["Eat", "Drop"], "slot_box": [563, 213, 36, 32]},
            {"slot": 1, "id": 3144, "name": "Cooked karambwan", "qty": 1, "noted": False, "actions": ["Eat", "Drop"], "slot_box": [605, 213, 36, 32]},
            {"slot": 2, "id": 2434, "name": "Prayer potion(4)", "qty": 1, "noted": False, "actions": ["Drink", "Drop"], "slot_box": [647, 213, 36, 32]},
            {"slot": 3, "id": 8007, "name": "Varrock teleport", "qty": 1, "noted": False, "actions": ["Break", "Drop"], "slot_box": [689, 213, 36, 32]},
        ],
        "widgets": {
            "tabs": {
                "inventory": [627, 168, 33, 36],
                "prayer": [693, 168, 33, 36],
                "magic": [726, 168, 33, 36],
            }
        },
    }


def _prayer_payload(
    *,
    active: List[str] | None = None,
    quick_active: bool = False,
    tab_open: bool = True,
    prayer: int = 35,
    include_boxes: bool = True,
) -> Dict[str, Any]:
    active_list = list(active or [])
    prayers: List[Dict[str, Any]] = []
    if include_boxes:
        prayers = [
            {"name": "Protect from Magic", "active": "PROTECT_FROM_MAGIC" in active_list, "box": [560, 290, 32, 32]},
            {"name": "Protect from Missiles", "active": "PROTECT_FROM_MISSILES" in active_list, "box": [596, 290, 32, 32]},
            {"name": "Protect from Melee", "active": "PROTECT_FROM_MELEE" in active_list, "box": [632, 290, 32, 32]},
        ]
    return {
        "prayer_points": prayer,
        "prayer_max": 43,
        "prayer_tab_open": tab_open,
        "prayer_tab_box": [693, 168, 33, 36],
        "quick_prayer_active": quick_active,
        "quick_prayer_orb_box": [520, 82, 56, 30],
        "active_prayers": active_list,
        "prayers": prayers,
    }


class TestBossCombatGuardUpgrades(unittest.TestCase):
    def test_quick_prayer_never_overwrites_active_missiles_or_magic(self) -> None:
        """Regression for combat_guard.py:891 (`not protect_melee` -> `not protect_any`)."""
        for style_enum, boss_name in (
            ("PROTECT_FROM_MISSILES", "Dagannoth mother"),
            ("PROTECT_FROM_MAGIC", "Jungle demon"),
        ):
            snap = _boss_snap(
                hp=33, max_hp=33, prayer=35,
                attackers=[{"id": 983, "name": boss_name, "distance": 4}],
            )
            pstate = _prayer_payload(active=[style_enum], quick_active=False)
            dec = combat_guard.evaluate_guard_action(
                snap, pstate, quick_prayer_varbit=16384, require_varbit_4102=True,
            )
            self.assertEqual(dec["action"], "none", f"Overwrote {style_enum} with {dec}")

    def test_prayer_and_overhead_beat_stamina_in_combat(self) -> None:
        """Regression for priority inversion: stamina must never preempt prayer or overheads."""
        inv = [
            {"slot": 0, "id": 12631, "name": "Stamina potion(4)", "qty": 1, "noted": False, "actions": ["Drink"], "slot_box": [563, 213, 36, 32]},
            {"slot": 1, "id": 2434, "name": "Prayer potion(4)", "qty": 1, "noted": False, "actions": ["Drink"], "slot_box": [605, 213, 36, 32]},
        ]
        snap = _boss_snap(hp=33, max_hp=33, prayer=12, inventory=inv, run_energy=3000, is_running=True)
        dec_drink = combat_guard.evaluate_guard_action(
            snap, _prayer_payload(active=["PROTECT_FROM_MELEE"], quick_active=True, prayer=12),
            quick_prayer_varbit=16384,
        )
        self.assertEqual(dec_drink["action"], "drink_prayer")

        snap_arm = _boss_snap(hp=33, max_hp=33, prayer=35, inventory=inv, run_energy=3000, is_running=True)
        dec_arm = combat_guard.evaluate_guard_action(
            snap_arm, _prayer_payload(active=[], quick_active=False, prayer=35),
            quick_prayer_varbit=16384,
        )
        self.assertEqual(dec_arm["action"], "enable_quick_prayer")

    def test_boss_auto_overhead_switches_to_missiles_and_magic(self) -> None:
        # Dagannoth Mother with Melee active -> switches to Protect from Missiles
        snap_dm = _boss_snap(
            hp=33, max_hp=33, prayer=35,
            attackers=[{"id": 983, "name": "Dagannoth mother", "distance": 5}],
        )
        dec_dm = combat_guard.evaluate_guard_action(
            snap_dm, _prayer_payload(active=["PROTECT_FROM_MELEE"], quick_active=True, tab_open=False),
            quick_prayer_varbit=16384,
        )
        self.assertEqual(dec_dm["action"], "switch_boss_prayer")
        self.assertEqual(dec_dm["desired_prayer"], "missiles")
        self.assertEqual(len(dec_dm["steps"]), 2)
        self.assertEqual(dec_dm["steps"][1]["box"], [596, 290, 32, 32])

        # Tab closed and widget boxes not yet visible -> opens prayer tab first
        dec_open = combat_guard.evaluate_guard_action(
            snap_dm, _prayer_payload(active=["PROTECT_FROM_MELEE"], quick_active=True, tab_open=False, include_boxes=False),
            quick_prayer_varbit=16384,
        )
        self.assertEqual(dec_open["action"], "open_prayer_tab")
        self.assertEqual(dec_open["desired_prayer"], "missiles")

        # Jungle Demon -> Protect from Magic
        snap_jd = _boss_snap(
            hp=33, max_hp=33, prayer=35,
            attackers=[{"id": 1443, "name": "Jungle demon", "distance": 6}],
        )
        dec_jd = combat_guard.evaluate_guard_action(
            snap_jd, _prayer_payload(active=[], quick_active=False, tab_open=True),
            quick_prayer_varbit=16384,
        )
        self.assertEqual(dec_jd["action"], "switch_boss_prayer")
        self.assertEqual(dec_jd["desired_prayer"], "magic")
        self.assertEqual(dec_jd["steps"], [{"action": "click_box", "box": [560, 290, 32, 32]}])

        # Kamil remote -> Magic; Kamil adjacent -> Melee via QP
        snap_k_far = _boss_snap(
            hp=55, max_hp=55, prayer=35,
            attackers=[{"id": 3458, "name": "Kamil", "distance": 4}],
        )
        dec_k_far = combat_guard.evaluate_guard_action(
            snap_k_far, _prayer_payload(active=["PROTECT_FROM_MELEE"], quick_active=True, tab_open=True),
            quick_prayer_varbit=16384,
        )
        self.assertEqual(dec_k_far["action"], "switch_boss_prayer")
        self.assertEqual(dec_k_far["desired_prayer"], "magic")

    def test_dynamic_hp_floor_and_same_tick_karambwan_combo_eat(self) -> None:
        # Elvarg (chip_max=10): hp=16 > flat 9, <= dynamic floor -> eats + combo-eats Karambwan!
        snap = _boss_snap(
            hp=15, max_hp=33, prayer=35,
            attackers=[{"id": 6349, "name": "Elvarg", "distance": 1}],
        )
        dec = combat_guard.evaluate_guard_action(
            snap, _prayer_payload(active=["PROTECT_FROM_MELEE"], quick_active=True),
            hp_floor=9,
        )
        self.assertEqual(dec["action"], "eat_food")
        self.assertGreaterEqual(dec["effective_hp_floor"], 16)
        self.assertEqual(dec["target_item"]["name"], "Monkfish")
        self.assertEqual(dec["combo_item"]["name"], "Cooked karambwan")
        self.assertEqual(len(dec["steps"]), 2)
        self.assertEqual(dec["steps"][0]["box"], [563, 213, 36, 32])
        self.assertEqual(dec["steps"][1]["box"], [605, 213, 36, 32])

    def test_damis_adaptive_low_pray_floor(self) -> None:
        """Damis proportional drain: hold sipping at pray=15, sip at pray=8."""
        snap_15 = _boss_snap(
            hp=55, max_hp=55, prayer=15,
            attackers=[{"id": 683, "name": "Damis", "distance": 1}],
        )
        dec_15 = combat_guard.evaluate_guard_action(
            snap_15, _prayer_payload(active=["PROTECT_FROM_MELEE"], quick_active=True, prayer=15),
            pray_floor=18,
        )
        self.assertEqual(dec_15["effective_pray_floor"], 8)
        self.assertEqual(dec_15["action"], "none")

        snap_8 = _boss_snap(
            hp=55, max_hp=55, prayer=8,
            attackers=[{"id": 683, "name": "Damis", "distance": 1}],
        )
        dec_8 = combat_guard.evaluate_guard_action(
            snap_8, _prayer_payload(active=["PROTECT_FROM_MELEE"], quick_active=True, prayer=8),
            pray_floor=18,
        )
        self.assertEqual(dec_8["action"], "drink_prayer")

    def test_emergency_tele_when_no_food_and_low_hp(self) -> None:
        inv_no_food = [
            {"slot": 3, "id": 8007, "name": "Varrock teleport", "qty": 1, "noted": False, "actions": ["Break", "Drop"], "slot_box": [689, 213, 36, 32]},
        ]
        snap = _boss_snap(
            hp=12, max_hp=33, prayer=25, inventory=inv_no_food,
            attackers=[{"id": 983, "name": "Dagannoth mother", "distance": 5}],
        )
        dec = combat_guard.evaluate_guard_action(
            snap, _prayer_payload(active=["PROTECT_FROM_MELEE"], quick_active=True),
            emergency_tele_pray=0,
            emergency_tele_low_hp=True,
        )
        self.assertEqual(dec["action"], "emergency_teleport")
        self.assertEqual(dec["priority"], 0)
        self.assertIn("no_food", dec["reason"])

        # Closed inventory tab with slot_box=None opens inventory tab at priority 0!
        inv_closed = [
            {"slot": 3, "id": 8007, "name": "Varrock teleport", "qty": 1, "noted": False, "actions": ["Break", "Drop"], "slot_box": None},
        ]
        snap_closed = _boss_snap(
            hp=12, max_hp=33, prayer=25, active_tab=5, inventory=inv_closed,
            attackers=[{"id": 983, "name": "Dagannoth mother", "distance": 5}],
        )
        dec_closed = combat_guard.evaluate_guard_action(
            snap_closed, _prayer_payload(active=["PROTECT_FROM_MELEE"], quick_active=True, tab_open=True),
            emergency_tele_pray=0,
            emergency_tele_low_hp=True,
        )
        self.assertEqual(dec_closed["action"], "open_inventory_tab")
        self.assertEqual(dec_closed["priority"], 0)

    def test_urgent_input_lock_preempts_normal_caller(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            lock_path = Path(tmp) / "cua.lock"
            sentinel = cua_backend.urgent_lock_sentinel_path(lock_path)
            sentinel.write_text("12345\n", encoding="ascii")
            order: List[str] = []

            def normal_worker() -> None:
                with cua_backend.acquire_input_lock(lock_path=lock_path, timeout_s=1.5, priority="normal"):
                    order.append("normal")

            t = threading.Thread(target=normal_worker)
            t.start()
            time.sleep(0.06)
            # Normal worker must still be yielding while sentinel is active!
            self.assertEqual(order, [])
            with cua_backend.acquire_input_lock(lock_path=lock_path, timeout_s=1.0, priority="urgent"):
                order.append("urgent")
            t.join(timeout=2.0)
            self.assertEqual(order, ["urgent", "normal"])
            self.assertFalse(sentinel.exists())


class TestTier0PrayAndCast(unittest.TestCase):
    def test_run_pray_activates_and_retries_dropped_click(self) -> None:
        clicks: List[List[Dict[str, Any]]] = []
        state = {"active": ["PROTECT_FROM_MELEE"], "tab_open": False, "polls": 0}

        class FakeRpc:
            def prayer(self) -> Dict[str, Any]:
                state["polls"] += 1
                return _prayer_payload(active=state["active"], tab_open=state["tab_open"], prayer=30)

        class FakeCua:
            def acquire_input_lock(self, *, priority: str = "normal"):
                from contextlib import nullcontext
                self.last_priority = priority
                return nullcontext()

            def run_steps(self, steps, **kwargs):
                clicks.append(list(steps))
                state["tab_open"] = True
                # Simulate first click dropped, second succeeds!
                if len(clicks) >= 2:
                    state["active"] = ["PROTECT_FROM_MISSILES"]
                return {"ok": True}

        fcua = FakeCua()
        out = combat_t0.run_pray("missiles", rpc=FakeRpc(), cua=fcua, sleeper=lambda _: None)
        self.assertTrue(out["ok"])
        self.assertEqual(out["status"], "activated")
        self.assertEqual(out["attempts"], 2)
        self.assertEqual(fcua.last_priority, "urgent")

    def test_resolve_dagannoth_mother_all_verified_npc_ids(self) -> None:
        expected = {
            980: ("resolved", "Wind Bolt"),
            983: ("resolved", "Wind Bolt"),
            984: ("resolved", "Water Bolt"),
            985: ("resolved", "Fire Bolt"),
            986: ("resolved", "Earth Bolt"),
            987: ("phase_requires_ranged", None),
            988: ("phase_requires_melee", None),
        }
        for nid, (st, sp) in expected.items():
            res = combat_t0.resolve_dagannoth_mother_spell(
                [{"id": nid, "name": "Dagannoth mother", "hull_box": [240, 140, 48, 48]}],
                magic_level=36,
            )
            self.assertEqual(res["status"], st, f"npc_id={nid}")
            self.assertEqual(res.get("spell"), sp, f"npc_id={nid}")

        # Higher magic level automatically scales to Blast
        res_blast = combat_t0.resolve_dagannoth_mother_spell(
            [{"id": 985, "name": "Dagannoth mother"}], magic_level=55,
        )
        self.assertEqual(res_blast["spell"], "Fire Blast")

    def test_run_cast_auto_clicks_spell_and_target_npc(self) -> None:
        dispatched: List[List[Dict[str, Any]]] = []

        class FakeRpc:
            def spells(self) -> Dict[str, Any]:
                return {
                    "magic_level": 36,
                    "magic_tab_open": True,
                    "magic_tab_box": [726, 168, 33, 36],
                    "spells": [
                        {"name": "Fire Bolt", "box": [600, 250, 24, 24]},
                        {"name": "Earth Bolt", "box": [570, 250, 24, 24]},
                    ],
                }

            def entities(self, radius: int = 16) -> Dict[str, Any]:
                return {
                    "npcs": [{"id": 985, "name": "Dagannoth mother", "hull_box": [260, 160, 40, 40]}],
                }

        class FakeCua:
            def acquire_input_lock(self, *, priority: str = "normal"):
                from contextlib import nullcontext
                return nullcontext()

            def run_steps(self, steps, **kwargs):
                dispatched.append(list(steps))
                return {"ok": True}

        out = combat_t0.run_cast("auto", rpc=FakeRpc(), cua=FakeCua(), sleeper=lambda _: None)
        self.assertTrue(out["ok"])
        self.assertEqual(out["status"], "cast_on_target")
        self.assertEqual(out["spell"], "Fire Bolt")
        self.assertEqual(out["steps_clicked"], 2)
        self.assertEqual(dispatched[0][0]["box"], [600, 250, 24, 24])
        self.assertEqual(dispatched[1][0]["box"], [260, 160, 40, 40])

    def test_pi_player_allowlist_exposes_pray_and_cast(self) -> None:
        src = (_TOOLS_DIR / "pi-player.ts").read_text(encoding="utf-8")
        marker = "export const RS_COMMANDS = ["
        start = src.index(marker)
        end = src.index("];", start)
        block = src[start:end]
        self.assertIn("'pray'", block)
        self.assertIn("'cast'", block)

    def test_npc_click_box_supports_real_osrs_terminal_fields(self) -> None:
        # Real osrs-terminal /v1/entities schema uses hull_points (preferred), clickbox, canvas_point, in_viewport.
        live_npc = {
            "id": 988,
            "name": "Dagannoth mother",
            "clickbox": [262, 103, 94, 76],
            "canvas_point": [309, 141],
            "hull_points": [[294, 147], [294, 131], [281, 141], [280, 158], [328, 160]],
            "in_viewport": True,
        }
        # Prefers hull_points centroid [289, 141, 12, 12] to avoid clicking empty bounding-box corners!
        self.assertEqual(combat_t0._npc_click_box(live_npc), [289, 141, 12, 12])

        # Falls back cleanly to clickbox when hull_points absent, then canvas_point.
        cb_only = {"id": 988, "clickbox": [262, 103, 94, 76], "in_viewport": True}
        self.assertEqual(combat_t0._npc_click_box(cb_only), [262, 103, 94, 76])

        hull_only = {"id": 985, "hull_points": [[200, 100], [220, 120]], "in_viewport": True}
        self.assertEqual(combat_t0._npc_click_box(hull_only), [204, 104, 12, 12])

        canvas_only = {"id": 985, "canvas_point": [300, 150], "in_viewport": True}
        self.assertEqual(combat_t0._npc_click_box(canvas_only), [296, 146, 8, 8])

        # Never clicks off-viewport targets.
        offscreen = {"id": 985, "clickbox": [262, 103, 94, 76], "in_viewport": False}
        self.assertIsNone(combat_t0._npc_click_box(offscreen))

    def test_run_cast_fails_closed_when_target_off_viewport_without_dangling_spell(self) -> None:
        dispatched: List[List[Dict[str, Any]]] = []

        class FakeRpc:
            def spells(self) -> Dict[str, Any]:
                return {
                    "magic_level": 47,
                    "magic_tab_open": True,
                    "spells": [{"name": "Wind Bolt", "box": [600, 250, 24, 24]}],
                }

            def entities(self, radius: int = 16) -> Dict[str, Any]:
                return {
                    "npcs": [{"id": 983, "name": "Dagannoth mother", "clickbox": [260, 160, 40, 40], "in_viewport": False}],
                }

        class FakeCua:
            def acquire_input_lock(self, *, priority: str = "normal"):
                from contextlib import nullcontext
                return nullcontext()

            def run_steps(self, steps, **kwargs):
                dispatched.append(list(steps))
                return {"ok": True}

        out = combat_t0.run_cast("Wind Bolt", target_name="Dagannoth mother", rpc=FakeRpc(), cua=FakeCua(), sleeper=lambda _: None)
        self.assertFalse(out["ok"])
        self.assertEqual(out["status"], "target_not_in_viewport")
        self.assertEqual(dispatched, [])

    def test_resolve_dagannoth_mother_spell_respects_inventory_catalytic_runes(self) -> None:
        # Magic 47 unlocks Blast (41), but without Death runes in inventory it must fall back to Bolt (Chaos runes).
        inv = [
            {"name": "Chaos rune", "qty": 1200},
            {"name": "Mind rune", "qty": 1800},
            {"name": "Air rune", "qty": 600},
        ]
        res = combat_t0.resolve_dagannoth_mother_spell(
            [{"id": 983, "name": "Dagannoth mother", "clickbox": [260, 140, 40, 40]}],
            magic_level=47,
            inventory=inv,
        )
        self.assertEqual(res["status"], "resolved")
        self.assertEqual(res["spell"], "Wind Bolt")

        # With Death runes present, Magic 47 selects Blast.
        inv_death = inv + [{"name": "Death rune", "qty": 200}]
        res2 = combat_t0.resolve_dagannoth_mother_spell(
            [{"id": 983, "name": "Dagannoth mother", "clickbox": [260, 140, 40, 40]}],
            magic_level=47,
            inventory=inv_death,
        )
        self.assertEqual(res2["spell"], "Wind Blast")

    def test_run_cast_loop_kites_swaps_phases_waits_melee_and_detects_boss_kill(self) -> None:
        now = [0.0]
        dispatched: List[List[Dict[str, Any]]] = []
        # Scripted tick timeline simulating a full Dagannoth Mother kill:
        # tick 10: adjacent (dist=1) -> must kite via minimap_point!
        # tick 11: safe dist=5, phase 983 (Wind) -> casts Wind Bolt
        # tick 12: phase 988 (Melee) -> waits safely without wasting runes
        # tick 13: phase 985 (Fire) -> immediately casts Fire Bolt on phase flip
        # tick 18: phase 985 (Fire, cooldown +5) -> casts Fire Bolt again
        # ticks 19..22: boss absent (defeated!) -> returns boss_defeated!
        timeline = [
            {"tick": 10, "ptile": [2519, 4635, 0], "boss": {"id": 983, "tile": [2520, 4635, 0], "clickbox": [262, 103, 94, 76], "in_viewport": True}},
            {"tick": 11, "ptile": [2514, 4640, 0], "boss": {"id": 983, "tile": [2520, 4635, 0], "clickbox": [262, 103, 94, 76], "in_viewport": True}},
            {"tick": 12, "ptile": [2514, 4640, 0], "boss": {"id": 988, "tile": [2520, 4635, 0], "clickbox": [262, 103, 94, 76], "in_viewport": True}},
            {"tick": 13, "ptile": [2514, 4640, 0], "boss": {"id": 985, "tile": [2520, 4635, 0], "clickbox": [262, 103, 94, 76], "in_viewport": True}},
            {"tick": 18, "ptile": [2514, 4640, 0], "boss": {"id": 985, "tile": [2520, 4635, 0], "clickbox": [262, 103, 94, 76], "in_viewport": True}},
            {"tick": 19, "ptile": [2514, 4640, 0], "boss": None},
            {"tick": 20, "ptile": [2514, 4640, 0], "boss": None},
            {"tick": 21, "ptile": [2514, 4640, 0], "boss": None},
            {"tick": 22, "ptile": [2514, 4640, 0], "boss": None},
        ]
        idx = [0]

        def _cur() -> Dict[str, Any]:
            return timeline[min(idx[0], len(timeline) - 1)]

        class FakeRpc:
            def prayer(self) -> Dict[str, Any]:
                return _prayer_payload(active=["PROTECT_FROM_MISSILES"], tab_open=False, prayer=35)

            def player(self) -> Dict[str, Any]:
                row = _cur()
                return {
                    "logged_in": True,
                    "tick": row["tick"],
                    "player": {"tile": row["ptile"], "hp": 36, "max_hp": 36, "prayer": 35, "max_prayer": 43},
                }

            def inventory(self) -> Dict[str, Any]:
                return {"inventory": [{"name": "Chaos rune", "qty": 500}, {"name": "Monkfish", "qty": 14}]}

            def entities(self, radius: int = 16) -> Dict[str, Any]:
                boss = _cur()["boss"]
                if boss is None:
                    return {"npcs": [], "viewport": [4, 4, 512, 334]}
                return {"npcs": [{"name": "Dagannoth mother", **boss}], "viewport": [4, 4, 512, 334]}

            def spells(self) -> Dict[str, Any]:
                return {
                    "magic_level": 47,
                    "magic_tab_open": True,
                    "spells": [
                        {"name": "Wind Bolt", "box": [570, 220, 24, 24]},
                        {"name": "Fire Bolt", "box": [600, 250, 24, 24]},
                    ],
                }

            def project(self, tiles: Any) -> Dict[str, Any]:
                return {"projections": [{"tile": list(tiles[0]), "minimap_point": [640, 82], "on_minimap": True, "canvas_point": [180, 120], "in_viewport": True}]}

        class FakeCua:
            def acquire_input_lock(self, *, priority: str = "normal"):
                from contextlib import nullcontext
                return nullcontext()

            def run_steps(self, steps, **kwargs):
                dispatched.append(list(steps))
                return {"ok": True}

        def fake_sleep(dt: float) -> None:
            now[0] += dt
            if dt >= 0.25:
                idx[0] += 1

        out = combat_t0.run_cast_loop(
            "auto",
            target_name="Dagannoth mother",
            max_seconds=60.0,
            min_distance=2,
            rpc=FakeRpc(),
            cua=FakeCua(),
            clock=lambda: now[0],
            sleeper=fake_sleep,
        )
        self.assertTrue(out["ok"])
        self.assertEqual(out["status"], "boss_defeated")
        self.assertEqual(out["kites"], 1)
        self.assertEqual(out["casts"], 3)
        self.assertEqual(out["casts_by_spell"], {"Wind Bolt": 1, "Fire Bolt": 2})
        self.assertEqual(out["non_magic_waits"], 1)
        self.assertEqual(out["phases_seen"], [983, 988, 985])
        # First click was the minimap kite step [637, 79, 6, 6]
        self.assertEqual(dispatched[0][0]["box"], [637, 79, 6, 6])
        # Second + third dispatches were 2-step Wind Bolt box -> Dagannoth clickbox
        self.assertEqual(dispatched[1][0]["box"], [570, 220, 24, 24])
        self.assertEqual(dispatched[2][0]["box"], [262, 103, 94, 76])

    def test_agrith_naar_and_generic_high_level_attacker_raise_hp_floor(self) -> None:
        # 1a. Agrith Naar (3x3 boss): exact Dec 11 trace SW=[13006, 10457] vs player [13006, 10460]
        # -> SW dist=3, TRUE edge_dist=1 (MELEE RANGE!) -> switches to MELEE and raises hp_floor >= 19.
        snap_agrith_adj = {
            "logged_in": True,
            "tick": 166040,
            "active_tab": 3,
            "player": {"hp": 14, "max_hp": 36, "prayer": 33, "max_prayer": 43, "tile": [13006, 10460, 0]},
            "combat": {
                "in_combat": True,
                "attackers": [{"name": "Agrith Naar", "combat_level": 100, "tile": [13006, 10457, 0], "distance": 3}],
            },
            "inventory": [
                {"slot": 0, "id": 7946, "name": "Monkfish", "actions": ["Eat"], "slot_box": [570, 220, 32, 32]},
                {"slot": 1, "id": 8013, "name": "Teleport to house", "actions": ["Break"], "slot_box": [610, 220, 32, 32]},
            ],
        }
        res_adj = combat_guard.evaluate_guard_action(
            snap_agrith_adj,
            _prayer_payload(active=["PROTECT_FROM_MAGIC"], prayer=33),
            hp_floor=9,
            pray_floor=18,
        )
        self.assertEqual(res_adj["active_boss"], "agrith naar")
        self.assertEqual(res_adj["desired_boss_prayer"], "melee")
        self.assertGreaterEqual(res_adj["effective_hp_floor"], 19)
        self.assertEqual(res_adj["action"], "eat_food")

        # 1b. Agrith Naar at safe range [13001, 10463] (edge_dist >= 2) -> desires MAGIC (0 dmg!).
        snap_agrith_far = {
            **snap_agrith_adj,
            "player": {"hp": 34, "max_hp": 36, "prayer": 33, "max_prayer": 43, "tile": [13001, 10463, 0]},
            "combat": {
                "in_combat": True,
                "attackers": [{"name": "Agrith Naar", "combat_level": 100, "tile": [13006, 10457, 0], "distance": 5}],
            },
        }
        res_far = combat_guard.evaluate_guard_action(
            snap_agrith_far,
            _prayer_payload(active=["PROTECT_FROM_MELEE"], prayer=33),
            hp_floor=9,
            pray_floor=18,
        )
        self.assertEqual(res_far["active_boss"], "agrith naar")
        self.assertEqual(res_far["desired_boss_prayer"], "magic")
        self.assertEqual(res_far["action"], "switch_boss_prayer")

        # 2. Unlisted lvl >= 70 quest boss still gets burst-safe hp_floor (>=20 at 36 max HP)
        snap_unknown = {
            "logged_in": True,
            "tick": 151065,
            "active_tab": 3,
            "player": {"hp": 14, "max_hp": 36, "prayer": 33, "max_prayer": 43, "tile": [3000, 3000, 0]},
            "combat": {
                "in_combat": True,
                "attackers": [{"name": "Unlisted Quest Demon", "combat_level": 95, "distance": 1}],
            },
            "inventory": [
                {"slot": 0, "id": 7946, "name": "Monkfish", "actions": ["Eat"], "slot_box": [570, 220, 32, 32]},
            ],
        }
        res_u = combat_guard.evaluate_guard_action(
            snap_unknown,
            _prayer_payload(active=["PROTECT_FROM_MELEE"], prayer=33),
            hp_floor=9,
            pray_floor=18,
        )
        self.assertIsNone(res_u["active_boss"])
        self.assertEqual(res_u["effective_hp_floor"], 20)
        self.assertEqual(res_u["action"], "eat_food")

    def test_dagannoth_mother_3x3_edge_distance_switches_melee_vs_missiles_and_verifies_cast(self) -> None:
        # Live Dec 9 trace exact tiles: Mother SW=[2514, 4638, 0] (3x3 covers y=4638..4640),
        # player at [2514, 4641, 0] -> SW dist=3, TRUE edge_dist=1 (MELEE RANGE!).
        self.assertEqual(
            combat_t0._footprint_edge_dist((2514, 4641, 0), (2514, 4638, 0), npc_size=3),
            1,
        )
        self.assertEqual(
            combat_t0._footprint_edge_dist((2514, 4642, 0), (2514, 4638, 0), npc_size=3),
            2,
        )

        # Adjacent edge_dist=1 -> combat_guard switches from Missiles to MELEE and keeps hp_floor>=19!
        snap_adj = _boss_snap(
            hp=35, max_hp=36, prayer=30,
            attackers=[{"id": 985, "name": "Dagannoth mother", "tile": [2514, 4638, 0], "distance": 3}],
        )
        snap_adj["player"]["tile"] = [2514, 4641, 0]
        dec_adj = combat_guard.evaluate_guard_action(
            snap_adj,
            _prayer_payload(active=["PROTECT_FROM_MISSILES"], prayer=30),
            hp_floor=9,
            pray_floor=18,
        )
        self.assertEqual(dec_adj["desired_boss_prayer"], "melee")
        self.assertEqual(dec_adj["action"], "switch_boss_prayer")
        self.assertGreaterEqual(dec_adj["effective_hp_floor"], 19)

        # Remote edge_dist=2 -> combat_guard switches to MISSILES!
        snap_rem = _boss_snap(
            hp=35, max_hp=36, prayer=30,
            attackers=[{"id": 985, "name": "Dagannoth mother", "tile": [2514, 4638, 0], "distance": 4}],
        )
        snap_rem["player"]["tile"] = [2514, 4642, 0]
        dec_rem = combat_guard.evaluate_guard_action(
            snap_rem,
            _prayer_payload(active=["PROTECT_FROM_MELEE"], prayer=30),
            hp_floor=9,
            pray_floor=18,
        )
        self.assertEqual(dec_rem["desired_boss_prayer"], "missiles")
        self.assertEqual(dec_rem["action"], "switch_boss_prayer")

        # Magic-tab-open inventory has slot_box=None on Monkfish -> _inventory_has_food must return True!
        self.assertTrue(
            combat_t0._inventory_has_food([{"name": "Monkfish", "actions": ["Eat", "Drop"], "slot_box": None}])
        )
        self.assertFalse(
            combat_t0._inventory_has_food([{"name": "Chaos rune", "actions": ["Drop"], "slot_box": None}])
        )

        # run_cast retries on CANCEL and fails honestly with cast_missed_cancel if both clicks CANCEL!
        sels = [
            {"ts_ms": 100, "option": "Eat", "type": "CC_OP"},
            {"ts_ms": 200, "option": "Cancel", "type": "CANCEL"},
            {"ts_ms": 300, "option": "Cancel", "type": "CANCEL"},
        ]
        sel_idx = [0]

        class CancelRpc:
            def spells(self) -> Dict[str, Any]:
                return {"magic_level": 50, "magic_tab_open": True, "spells": [{"name": "Fire Bolt", "box": [600, 250, 24, 24]}]}

            def entities(self, radius: int = 16) -> Dict[str, Any]:
                return {"npcs": [{"id": 985, "name": "Dagannoth mother", "hull_points": [[200, 150], [220, 160]], "clickbox": [180, 130, 80, 70], "in_viewport": True}]}

            def snapshot(self) -> Dict[str, Any]:
                row = sels[min(sel_idx[0], len(sels) - 1)]
                sel_idx[0] += 1
                return {"last_selection": row}

        class DummyCua:
            def acquire_input_lock(self, *, priority: str = "normal"):
                from contextlib import nullcontext
                return nullcontext()

            def run_steps(self, steps, **kwargs):
                return {"ok": True}

        out_cancel = combat_t0.run_cast("Fire Bolt", target_name="Dagannoth mother", rpc=CancelRpc(), cua=DummyCua(), sleeper=lambda _: None)
        self.assertFalse(out_cancel["ok"])
        self.assertEqual(out_cancel["status"], "cast_missed_cancel")
        self.assertEqual(out_cancel["steps_clicked"], 4)

    def test_shared_boss_profiles_dynamic_size_and_magic_tab_preopen_guard(self) -> None:
        # combat_t0 and combat_guard share one boss table (zero drift)
        self.assertIn("agrith_naar", combat_t0.BOSS_PROFILES)
        self.assertEqual(combat_t0.BOSS_PROFILES["agrith_naar"]["npc_size"], 3)
        self.assertEqual(combat_t0.BOSS_PROFILES["agrith_naar"]["preferred_prayer"], "magic")

        # Dynamic RPC `size` overrides table default in detect_active_boss
        name, _prof, dist = combat_guard.detect_active_boss(
            [{"name": "Kamil", "tile": [2800, 3800, 0], "size": 3}],
            None,
            (2800, 3803, 0),
        )
        self.assertEqual(name, "kamil")
        self.assertEqual(dist, 1)

        # Suppress preopen_inv_combat_prayer when Magic tab (6) is open above pray_floor (pray=21 > 18),
        # but STILL open Inventory immediately once pray <= 18!
        snap_magic = _boss_snap(hp=34, max_hp=36, prayer=21, active_tab=6, in_combat=True)
        dec_hold = combat_guard.evaluate_guard_action(
            snap_magic,
            _prayer_payload(active=["PROTECT_FROM_MAGIC"], prayer=21),
            pray_floor=18,
        )
        self.assertEqual(dec_hold["action"], "none")

        snap_magic_low = _boss_snap(hp=34, max_hp=36, prayer=18, active_tab=6, in_combat=True)
        dec_drink = combat_guard.evaluate_guard_action(
            snap_magic_low,
            _prayer_payload(active=["PROTECT_FROM_MAGIC"], prayer=18),
            pray_floor=18,
        )
        self.assertEqual(dec_drink["action"], "drink_prayer")

    def test_run_cast_submenu_auto_back_and_right_drag_menu_fallback(self) -> None:
        dispatched: List[List[Dict[str, Any]]] = []
        moved: List[tuple[int, int]] = []
        in_submenu = [True]
        menu_opened = [False]
        cast_done = [False]

        class SubmenuMenuRpc:
            def spells(self) -> Dict[str, Any]:
                if in_submenu[0]:
                    return {
                        "spellbook": "standard",
                        "magic_level": 55,
                        "magic_tab_open": True,
                        "spells": [
                            {"name": "Lvl-1 Enchant", "box": [622, 237, 40, 40]},
                            {"name": "Lvl-2 Enchant", "box": [690, 237, 40, 40]},
                        ],
                    }
                return {
                    "spellbook": "standard",
                    "magic_level": 55,
                    "magic_tab_open": True,
                    "spells": [
                        {"name": "Wind Strike", "box": [604, 205, 24, 24]},
                        {"name": "Fire Bolt", "box": [708, 253, 24, 24]},
                    ],
                }

            def entities(self, radius: int = 16) -> Dict[str, Any]:
                return {
                    "npcs": [{
                        "id": 911,
                        "name": "Agrith Naar",
                        "hull_points": [[262, 161], [262, 151], [247, 146], [261, 188], [273, 148]],
                        "clickbox": [231, 133, 53, 78],
                        "in_viewport": True,
                    }],
                    "viewport": [4, 4, 512, 334],
                }

            def menu(self) -> Dict[str, Any]:
                if not menu_opened[0]:
                    # Simulate macOS AWT stale hover returning CANCEL on left-click
                    return {
                        "menu": {
                            "open": False,
                            "first_action": "CANCEL",
                            "entries": [{"option": "Cancel", "target": "", "type": "CANCEL"}],
                        }
                    }
                return {
                    "menu": {
                        "open": True,
                        "first_action": "WIDGET_TARGET_ON_NPC",
                        "entries": [
                            {"option": "Cancel", "target": "", "type": "CANCEL", "row_box": [131, 343, 279, 15]},
                            {"option": "Cast", "target": "Fire Bolt -> Agrith Naar (level-100)", "type": "WIDGET_TARGET_ON_NPC", "row_box": [131, 328, 279, 15]},
                        ],
                    }
                }

            def snapshot(self) -> Dict[str, Any]:
                if cast_done[0]:
                    return {"last_selection": {"ts_ms": 500, "option": "Cast", "target": "Fire Bolt -> Agrith Naar", "type": "WIDGET_TARGET_ON_NPC"}}
                return {"last_selection": {"ts_ms": 100, "option": "Walk here", "type": "WALK"}}

        class HoverMenuCua:
            def acquire_input_lock(self, *, priority: str = "normal"):
                from contextlib import nullcontext
                return nullcontext()

            def move_cursor_canvas(self, cx: int, cy: int, rpc_snap=None):
                moved.append((cx, cy))
                return {"ok": True}

            def run_steps(self, steps, **kwargs):
                dispatched.append(list(steps))
                s0 = steps[0]
                if s0.get("box") == combat_t0.DEFAULT_SPELL_SUBMENU_BACK_BOX:
                    in_submenu[0] = False
                elif s0.get("action") == "drag" and s0.get("button") == "right":
                    menu_opened[0] = True
                elif s0.get("box") == [131, 328, 279, 15]:
                    cast_done[0] = True
                return {"ok": True}

        out = combat_t0.run_cast("Fire Bolt", target_name="Agrith Naar", rpc=SubmenuMenuRpc(), cua=HoverMenuCua(), sleeper=lambda _: None)
        self.assertTrue(out["ok"], out)
        self.assertTrue(out["cast_verified"])
        self.assertEqual(len(moved), 1)
        # First click exited Enchant submenu, second selected Fire Bolt, third right-dragged, fourth clicked Cast row
        self.assertEqual(dispatched[0][0]["box"], combat_t0.DEFAULT_SPELL_SUBMENU_BACK_BOX)
        self.assertEqual(dispatched[1][0]["box"], [708, 253, 24, 24])
        self.assertEqual(dispatched[2][0]["action"], "drag")
        self.assertEqual(dispatched[3][0]["box"], [131, 328, 279, 15])

    def test_run_autocast_sets_verifies_attacks_restores_inv_and_rejects_dramen(self) -> None:
        dispatched: List[List[Dict[str, Any]]] = []
        state = {"weapon": "Dramen staff", "autocast_spell": 0}

        class AutoRpc:
            def equipment(self) -> Dict[str, Any]:
                return {"equipment": {"weapon": {"name": state["weapon"]}}}

            def combat(self) -> Dict[str, Any]:
                return {"combat": {"autocast_spell": state["autocast_spell"], "autocast_boxes": [[638, 295, 72, 42], [638, 345, 72, 42]]}}

            def entities(self, radius: int = 16) -> Dict[str, Any]:
                return {"npcs": [{"id": 911, "name": "Agrith Naar", "hull_points": [[260, 160], [264, 164]], "in_viewport": True}], "viewport": [4, 4, 512, 334]}

            def menu(self) -> Dict[str, Any]:
                return {"menu": {"open": False, "first_action": "NPC_FIRST_OPTION", "entries": [{"option": "Attack", "target": "Agrith Naar", "type": "NPC_FIRST_OPTION"}]}}

        class AutoCua:
            def acquire_input_lock(self, *, priority: str = "normal"):
                from contextlib import nullcontext
                return nullcontext()

            def run_steps(self, steps, **kwargs):
                dispatched.append(list(steps))
                if steps[0].get("box") == combat_t0.AUTOCAST_PICKER_BOXES["firebolt"]:
                    state["autocast_spell"] = 8
                return {"ok": True}

        # 1. Dramen staff fails closed with weapon_cannot_autocast
        out_dramen = combat_t0.run_autocast("Fire Bolt", target_name="Agrith Naar", rpc=AutoRpc(), cua=AutoCua(), sleeper=lambda _: None)
        self.assertFalse(out_dramen["ok"])
        self.assertEqual(out_dramen["status"], "weapon_cannot_autocast")
        self.assertEqual(len(dispatched), 0)

        # 2. Staff of fire sets varbit 276=8, clicks Attack, and restores Inventory tab
        state["weapon"] = "Staff of fire"
        out_set = combat_t0.run_autocast("Fire Bolt", target_name="Agrith Naar", rpc=AutoRpc(), cua=AutoCua(), sleeper=lambda _: None)
        self.assertTrue(out_set["ok"], out_set)
        self.assertEqual(out_set["status"], "autocast_attacking")
        self.assertEqual(out_set["autocast_spell_id"], 8)
        self.assertEqual(dispatched[0][0]["box"], combat_t0.DEFAULT_COMBAT_TAB_BOX)
        self.assertEqual(dispatched[1][0]["box"], [638, 345, 72, 42])  # standard (lower y) autocast button
        self.assertEqual(dispatched[2][0]["box"], combat_t0.AUTOCAST_PICKER_BOXES["firebolt"])
        self.assertEqual(dispatched[-1][0]["box"], combat_t0.DEFAULT_INVENTORY_TAB_BOX)

        # 3. Second call when varbit 276 is already 8 skips Combat tab (only 1 Attack click!)
        dispatched.clear()
        out_again = combat_t0.run_autocast("Fire Bolt", target_name="Agrith Naar", rpc=AutoRpc(), cua=AutoCua(), sleeper=lambda _: None)
        self.assertTrue(out_again["ok"])
        self.assertTrue(out_again["already_set"])
        self.assertEqual(len(dispatched), 1)

    def test_run_cast_loop_autocast_first_agrith_3x3_kite_and_sub30s_cap(self) -> None:
        now = [0.0]
        dispatched: List[List[Dict[str, Any]]] = []
        # Tick 10: player at [13006, 10460] vs 3x3 Agrith SW [13006, 10457] -> SW dist=3, edge_dist=1 -> MUST kite!
        # Tick 11: player at [13001, 10463] (edge_dist>=2) -> sets Fire Bolt autocast + clicks Attack once!
        # Tick 16: still interacting -> 0 extra clicks!
        # Ticks 17..20: Agrith defeated!
        timeline = [
            {"tick": 10, "ptile": [13006, 10460, 0], "in_combat": False, "boss": {"id": 911, "tile": [13006, 10457, 0], "distance": 3, "hull_points": [[260, 160]], "in_viewport": True}},
            {"tick": 11, "ptile": [13001, 10463, 0], "in_combat": False, "boss": {"id": 911, "tile": [13006, 10457, 0], "distance": 5, "hull_points": [[260, 160]], "in_viewport": True}},
            {"tick": 16, "ptile": [13001, 10463, 0], "in_combat": True, "boss": {"id": 911, "tile": [13006, 10457, 0], "distance": 5, "hull_points": [[260, 160]], "in_viewport": True}},
            {"tick": 17, "ptile": [13001, 10463, 0], "in_combat": False, "boss": None},
            {"tick": 18, "ptile": [13001, 10463, 0], "in_combat": False, "boss": None},
            {"tick": 19, "ptile": [13001, 10463, 0], "in_combat": False, "boss": None},
            {"tick": 20, "ptile": [13001, 10463, 0], "in_combat": False, "boss": None},
        ]
        idx = [0]
        ac_id = [0]

        def _cur() -> Dict[str, Any]:
            return timeline[min(idx[0], len(timeline) - 1)]

        class AgrithAutoRpc:
            def prayer(self) -> Dict[str, Any]:
                return _prayer_payload(active=["PROTECT_FROM_MAGIC"], tab_open=False, prayer=35)

            def equipment(self) -> Dict[str, Any]:
                return {"equipment": {"weapon": {"name": "Staff of fire"}}}

            def combat(self) -> Dict[str, Any]:
                return {"combat": {"autocast_spell": ac_id[0], "autocast_boxes": [[638, 345, 72, 42]]}}

            def player(self) -> Dict[str, Any]:
                row = _cur()
                return {"logged_in": True, "tick": row["tick"], "player": {"tile": row["ptile"], "hp": 36, "max_hp": 36, "prayer": 35, "max_prayer": 43, "in_combat": row["in_combat"]}}

            def inventory(self) -> Dict[str, Any]:
                return {"inventory": [{"name": "Cooked karambwan", "actions": ["Eat"], "qty": 15}]}

            def entities(self, radius: int = 16) -> Dict[str, Any]:
                boss = _cur()["boss"]
                return {"npcs": ([{"name": "Agrith Naar", **boss}] if boss else []), "viewport": [4, 4, 512, 334]}

            def project(self, tiles: Any) -> Dict[str, Any]:
                return {"projections": [{"tile": list(tiles[0]), "minimap_point": [629, 64], "on_minimap": True}]}

            def menu(self) -> Dict[str, Any]:
                return {"menu": {"open": False, "first_action": "NPC_FIRST_OPTION", "entries": [{"option": "Attack", "target": "Agrith Naar", "type": "NPC_FIRST_OPTION"}]}}

        class AgrithCua:
            def acquire_input_lock(self, *, priority: str = "normal"):
                from contextlib import nullcontext
                return nullcontext()

            def run_steps(self, steps, **kwargs):
                dispatched.append(list(steps))
                if steps[0].get("box") == combat_t0.AUTOCAST_PICKER_BOXES["firebolt"]:
                    ac_id[0] = 8
                return {"ok": True}

        def fake_sleep(dt: float) -> None:
            now[0] += dt
            if dt >= 0.25:
                idx[0] += 1

        out = combat_t0.run_cast_loop(
            "Fire Bolt",
            target_name="Agrith Naar",
            max_seconds=90.0,
            min_distance=2,
            rpc=AgrithAutoRpc(),
            cua=AgrithCua(),
            clock=lambda: now[0],
            sleeper=fake_sleep,
        )
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["status"], "boss_defeated")
        self.assertTrue(out["autocast_mode"])
        self.assertEqual(out["autocast_switches"], 1)
        self.assertEqual(out["kites"], 1)
        self.assertEqual(out["casts"], 1)
        self.assertEqual(out["budget_seconds"], combat_t0.HARD_LOOP_CAP_SECONDS)
        self.assertEqual(out["prayer_armed"], "magic")

    def test_widget_target_spell_select_never_fools_cast_verified(self) -> None:
        # Exact Dec 11 trace bug: clicking spell icon sets option="Cast", type="WIDGET_TARGET" (no "->").
        # MUST NOT count as cast_verified=True! Must trigger right-drag menu fallback -> WIDGET_TARGET_ON_NPC.
        self.assertFalse(combat_t0._selection_is_cast({"option": "Cast", "target": "Earth Bolt", "type": "WIDGET_TARGET"}))
        self.assertTrue(combat_t0._selection_is_cast({"option": "Cast", "target": "Earth Bolt -> Dagannoth mother", "type": "WIDGET_TARGET_ON_NPC"}))

        dispatched: List[List[Dict[str, Any]]] = []
        menu_open = [False]
        cast_landed = [False]

        class WidgetTargetTrapRpc:
            def spells(self) -> Dict[str, Any]:
                return {"spellbook": "standard", "magic_level": 55, "magic_tab_open": True, "spells": [{"name": "Earth Bolt", "box": [630, 253, 24, 24]}]}

            def entities(self, radius: int = 16) -> Dict[str, Any]:
                return {"npcs": [{"id": 986, "name": "Dagannoth mother", "hull_points": [[361, 213]], "in_viewport": True}], "viewport": [4, 4, 512, 334]}

            def menu(self) -> Dict[str, Any]:
                if not menu_open[0]:
                    return {"menu": {"open": False, "first_action": "WIDGET_TARGET_ON_NPC", "entries": [{"option": "Cast", "target": "Earth Bolt -> Dagannoth mother", "type": "WIDGET_TARGET_ON_NPC"}]}}
                return {"menu": {"open": True, "entries": [{"option": "Cast", "target": "Earth Bolt -> Dagannoth mother", "type": "WIDGET_TARGET_ON_NPC", "row_box": [220, 220, 240, 15]}]}}

            def snapshot(self) -> Dict[str, Any]:
                if cast_landed[0]:
                    return {"last_selection": {"ts_ms": 999, "option": "Cast", "target": "Earth Bolt -> Dagannoth mother", "type": "WIDGET_TARGET_ON_NPC"}}
                return {"last_selection": {"ts_ms": 200, "option": "Cast", "target": "Earth Bolt", "type": "WIDGET_TARGET"}}

        class TrapCua:
            def acquire_input_lock(self, *, priority: str = "normal"):
                from contextlib import nullcontext
                return nullcontext()

            def run_steps(self, steps, **kwargs):
                dispatched.append(list(steps))
                if steps[0].get("action") == "drag" and steps[0].get("button") == "right":
                    menu_open[0] = True
                elif steps[0].get("box") == [220, 220, 240, 15]:
                    cast_landed[0] = True
                return {"ok": True}

        out = combat_t0.run_cast("Earth Bolt", target_name="Dagannoth mother", rpc=WidgetTargetTrapRpc(), cua=TrapCua(), sleeper=lambda _: None)
        self.assertTrue(out["ok"], out)
        self.assertTrue(out["cast_verified"])
        self.assertTrue(any(s[0].get("action") == "drag" for s in dispatched))

    def test_autocast_picker_hover_verify_adjusts_row_and_never_clicks_blast(self) -> None:
        # Simulate picker where default y hits Wind Blast (dy=0) and dy=-32 hits Wind Bolt -> must step up & verify!
        hovered_y: List[int] = []
        clicked_boxes: List[List[int]] = []
        ac_id = [0]

        class HoverPickerRpc:
            def equipment(self) -> Dict[str, Any]:
                return {"equipment": {"weapon": {"name": "Staff of water"}}}

            def combat(self) -> Dict[str, Any]:
                return {"combat": {"autocast_spell": ac_id[0], "autocast_boxes": [[638, 345, 72, 42]]}}

            def menu(self) -> Dict[str, Any]:
                cy = hovered_y[-1] if hovered_y else 0
                if cy >= 250:
                    return {"menu": {"entries": [{"option": "Wind Blast", "target": ""}]}}
                return {"menu": {"entries": [{"option": "Wind Bolt", "target": ""}]}}

            def snapshot(self) -> Dict[str, Any]:
                return {"window": {"canvas_size": [765, 503]}}

        class HoverPickerCua:
            def acquire_input_lock(self, *, priority: str = "normal"):
                from contextlib import nullcontext
                return nullcontext()

            def move_cursor_canvas(self, cx: int, cy: int, rpc_snap=None):
                hovered_y.append(cy)
                return {"ok": True}

            def run_steps(self, steps, **kwargs):
                box = steps[0].get("box")
                if box:
                    clicked_boxes.append(list(box))
                    # Clicking the adjusted Wind Bolt row sets varbit 276 = 5!
                    if box[1] < 240 and box[0] == combat_t0.AUTOCAST_PICKER_BOXES["windbolt"][0]:
                        ac_id[0] = 5
                return {"ok": True}

        out = combat_t0.run_autocast("Wind Bolt", rpc=HoverPickerRpc(), cua=HoverPickerCua(), sleeper=lambda _: None)
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["autocast_spell_id"], 5)
        self.assertGreaterEqual(len(hovered_y), 2)

    def test_prayer_switch_beats_eat_above_one_shot_threshold_and_eat_beats_prayer_below(self) -> None:
        # Exact Dec 11 trace (t=5705): hp=27/36 <= dynamic_hp_floor=32, Dagannoth Mother adjacent (edge_dist=1)
        # with Protect from Missiles active -> MUST switch to Protect from Melee FIRST (not spam-eat Karambwans!).
        snap_27 = _boss_snap(
            hp=27, max_hp=36, prayer=32,
            attackers=[{"id": 983, "name": "Dagannoth mother", "tile": [2514, 4634, 0], "distance": 1}],
        )
        snap_27["player"]["tile"] = [2513, 4634, 0]
        dec_27 = combat_guard.evaluate_guard_action(
            snap_27, _prayer_payload(active=["PROTECT_FROM_MISSILES"], prayer=32), hp_floor=9,
        )
        self.assertEqual(dec_27["action"], "switch_boss_prayer")
        self.assertEqual(dec_27["desired_prayer"], "melee")

        # At hp=14/36 <= max_hit+2 (18) -> 1-shot danger, MUST still eat food FIRST!
        snap_14 = _boss_snap(
            hp=14, max_hp=36, prayer=32,
            attackers=[{"id": 983, "name": "Dagannoth mother", "tile": [2514, 4634, 0], "distance": 1}],
        )
        snap_14["player"]["tile"] = [2513, 4634, 0]
        dec_14 = combat_guard.evaluate_guard_action(
            snap_14, _prayer_payload(active=["PROTECT_FROM_MISSILES"], prayer=32), hp_floor=9,
        )
        self.assertEqual(dec_14["action"], "eat_food")

    def test_run_cast_loop_reports_runes_used_and_last_seen_boss_hp_pct(self) -> None:
        now = [0.0]
        idx = [0]
        # Tick 10: boss HP visible 21/30 (70.0%), 200 chaos runes.
        # Tick 15: boss HP visible 9/30 (30.0%), 185 chaos runes (15 spent).
        # Tick 18: boss HP bar temporarily faded (-1/-1), 170 chaos runes (30 spent) -> must retain 30.0%!
        timeline = [
            {"tick": 10, "chaos": 200, "hp_ratio": 21, "hp_scale": 30},
            {"tick": 15, "chaos": 185, "hp_ratio": 9, "hp_scale": 30},
            {"tick": 18, "chaos": 170, "hp_ratio": -1, "hp_scale": -1},
        ]

        def _cur() -> Dict[str, Any]:
            return timeline[min(idx[0], len(timeline) - 1)]

        class TelemetryRpc:
            def prayer(self) -> Dict[str, Any]:
                return _prayer_payload(active=["PROTECT_FROM_MISSILES"], tab_open=False, prayer=35)

            def equipment(self) -> Dict[str, Any]:
                return {"equipment": {"weapon": {"name": "Staff of water"}}}

            def combat(self) -> Dict[str, Any]:
                return {"combat": {"autocast_spell": 5, "autocast_boxes": [[638, 345, 72, 42]]}}

            def player(self) -> Dict[str, Any]:
                row = _cur()
                return {
                    "logged_in": True,
                    "tick": row["tick"],
                    "player": {"tile": [2511, 4634, 0], "hp": 34, "max_hp": 36, "prayer": 35, "max_prayer": 43, "in_combat": True},
                }

            def inventory(self) -> Dict[str, Any]:
                return {
                    "inventory": [
                        {"name": "Chaos rune", "qty": _cur()["chaos"]},
                        {"name": "Cooked karambwan", "actions": ["Eat"], "qty": 5},
                    ],
                }

            def entities(self, radius: int = 16) -> Dict[str, Any]:
                row = _cur()
                return {
                    "npcs": [{
                        "id": 983,
                        "name": "Dagannoth mother",
                        "tile": [2514, 4634, 0],
                        "size": 3,
                        "hull_points": [[300, 160]],
                        "in_viewport": True,
                        "health_ratio": row["hp_ratio"],
                        "health_scale": row["hp_scale"],
                    }],
                    "viewport": [4, 4, 512, 334],
                }

            def spells(self) -> Dict[str, Any]:
                return {"magic_level": 55, "magic_tab_open": False, "spells": [{"name": "Wind Bolt", "box": [600, 250, 24, 24]}]}

            def menu(self) -> Dict[str, Any]:
                return {"menu": {"open": False, "first_action": "NPC_FIRST_OPTION", "entries": [{"option": "Attack", "target": "Dagannoth mother", "type": "NPC_FIRST_OPTION"}]}}

        class TelemetryCua:
            def acquire_input_lock(self, *, priority: str = "normal"):
                from contextlib import nullcontext
                return nullcontext()

            def run_steps(self, steps, **kwargs):
                return {"ok": True}

        def fake_sleep(dt: float) -> None:
            now[0] += dt
            if dt >= 0.25:
                idx[0] += 1

        out = combat_t0.run_cast_loop(
            "auto",
            target_name="Dagannoth mother",
            max_seconds=0.85,
            min_distance=2,
            rpc=TelemetryRpc(),
            cua=TelemetryCua(),
            clock=lambda: now[0],
            sleeper=fake_sleep,
        )
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["status"], "time_budget_reached")
        self.assertEqual(out["runes_used"], {"chaos rune": 30})
        self.assertEqual(out["boss_hp_pct"], 30.0)

    def test_detect_active_boss_normalizes_hyphens_and_underscores(self) -> None:
        for raw_name in ("Agrith-Naar", "Agrith Naar", "agrith_naar"):
            name, prof, dist = combat_guard.detect_active_boss(
                [{"id": 911, "name": raw_name, "tile": [10703, 7771, 0], "size": 3}],
                [],
                [10703, 7776, 0],
            )
            self.assertEqual(name, "agrith naar")
            self.assertIsNotNone(prof)
            self.assertEqual(dist, 3)

    def test_combat_guard_prearms_protect_melee_for_ape_atoll_jungle_spider(self) -> None:
        snap = _boss_snap(hp=36, max_hp=36, prayer=40, attackers=[])
        snap["player"]["tile"] = [2784, 2719, 0]
        snap["combat"]["in_combat"] = False
        spider = {"id": 6267, "name": "Jungle spider", "combat_level": 37, "tile": [2784, 2716, 0], "distance": 3}
        dec = combat_guard.evaluate_guard_action(
            snap,
            _prayer_payload(active=[], quick_active=False, prayer=40),
            nearby_npcs=[spider],
        )
        self.assertTrue(dec["prox_armed"])
        self.assertEqual(dec["action"], "enable_quick_prayer")

    def test_combat_guard_fail_closed_unlisted_overworld_hostile_and_sticky_boss_hp(self) -> None:
        snap = _boss_snap(hp=36, max_hp=36, prayer=40, attackers=[])
        snap["player"]["tile"] = [2784, 2719, 0]
        snap["player"]["combat_level"] = 45
        snap["combat"]["in_combat"] = False
        unlisted = {
            "index": 88,
            "id": 9876,
            "name": "Unlisted Island Stalker",
            "combat_level": 35,
            "actions": ["Attack"],
            "tile": [2784, 2716, 0],
            "distance": 3,
            "health_ratio": 21,
            "health_scale": 30,
        }
        dec = combat_guard.evaluate_guard_action(
            snap,
            _prayer_payload(active=[], quick_active=False, prayer=40),
            nearby_npcs=[unlisted],
        )
        self.assertTrue(dec["prox_armed"])
        self.assertEqual(dec["action"], "enable_quick_prayer")

        # Sticky HP persists across (-1, -1) hitbar fade until death/despawn.
        sticky: dict[tuple[int, int], dict] = {}
        combat_guard.update_sticky_npc_hp(sticky, [unlisted], current_tick=500, now_ts=1.0)
        self.assertEqual(sticky[(88, 9876)]["health_ratio"], 21)
        faded = {**unlisted, "health_ratio": -1, "health_scale": -1}
        combat_guard.update_sticky_npc_hp(sticky, [faded], current_tick=505, now_ts=4.0)
        self.assertEqual(sticky[(88, 9876)]["health_ratio"], 21)
        self.assertEqual(sticky[(88, 9876)]["last_valid_tick"], 500)
        self.assertTrue(sticky[(88, 9876)]["hitbar_faded"])

    def test_combat_guard_suppresses_prayer_on_pickpocket_stun_and_passive_unicorn(self) -> None:
        # Exact Dec 12 live trace (t=7787): failed pickpocket on Farmer (lvl 7) briefly sets attacker + hitsplat.
        # Protect from Melee mitigates 0% of pickpocket stuns -> MUST NOT enable quick prayer!
        snap = _boss_snap(
            hp=33, max_hp=36, prayer=21,
            attackers=[{"id": 11919, "index": 16897, "name": "Farmer", "combat_level": 7, "tile": [2657, 3351, 0]}],
        )
        snap["tick"] = 7787
        snap["player"]["tile"] = [2656, 3351, 0]
        snap["recent_chat"] = [{"tick": 7785, "text": "You fail to pick the farmer's pocket."}]
        farmer_npc = {"id": 11919, "index": 16897, "name": "Farmer", "combat_level": 7, "tile": [2657, 3351, 0], "distance": 1, "actions": ["Attack", "Pickpocket"]}
        dec = combat_guard.evaluate_guard_action(
            snap,
            _prayer_payload(active=[], quick_active=False, prayer=21),
            nearby_npcs=[farmer_npc],
        )
        self.assertTrue(dec["pickpocket_stun_suppressed"])
        self.assertEqual(dec["action"], "none")

        # Low HP during pickpocket stun MUST still eat food!
        snap_low = dict(snap, player={**snap["player"], "hp": 8})
        dec_low = combat_guard.evaluate_guard_action(
            snap_low,
            _prayer_payload(active=[], quick_active=False, prayer=21),
            nearby_npcs=[farmer_npc],
        )
        self.assertEqual(dec_low["action"], "eat_food")

        # Passive Unicorn (lvl 15) in overworld MUST NOT arm quick prayer!
        snap_uni = _boss_snap(hp=36, max_hp=36, prayer=38, attackers=[])
        snap_uni["combat"]["in_combat"] = False
        snap_uni["player"]["in_combat"] = False
        snap_uni["player"]["tile"] = [2650, 3340, 0]
        unicorn = {"id": 2837, "name": "Unicorn", "combat_level": 15, "tile": [2655, 3340, 0], "distance": 5, "actions": ["Attack"]}
        dec_uni = combat_guard.evaluate_guard_action(
            snap_uni,
            _prayer_payload(active=[], quick_active=False, prayer=38),
            nearby_npcs=[unicorn],
        )
        self.assertFalse(dec_uni["prox_armed"])
        self.assertEqual(dec_uni["action"], "none")


if __name__ == "__main__":
    unittest.main()
