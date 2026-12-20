"""Regression tests for game_type CUA fallback, use_object RPC path, and cua_backend key hold expansion."""

from __future__ import annotations

import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from tools import cua_backend, game_type, use_object


def _fresh_snap(
    *,
    tick: int = 1000,
    tile=(2520, 3496, 0),
    menu_open: bool = False,
    menu_entries=None,
    bank_open: bool = False,
    bank_coins: int = 50000,
    inv_coins: int = 1000,
    prompt=None,
    last_selection=None,
):
    return {
        "logged_in": True,
        "world": 330,
        "tick": tick,
        "ts_ms": time.time_ns() // 1_000_000,
        "stale_ms": 10,
        "window": {
            "stretched": False,
            "canvas_size": [765, 503],
            "window_bounds": [100, 50, 765, 503],
            "canvas_origin_in_window": [0, 28],
        },
        "player": {"tile": list(tile), "dest_remaining": 0, "animation": -1, "is_idle": True},
        "inventory": [{"id": 995, "qty": inv_coins}],
        "bank": {"open": bank_open, "items": [{"id": 995, "qty": bank_coins}]},
        "input_prompt": prompt or {"open": False, "input_type": 0, "title": "", "value": ""},
        "menu": {"open": menu_open, "entries": list(menu_entries or [])},
        "dialogue": {"open": False, "kind": "closed", "dialogue_hash": None},
        "recent_chat": [],
        "last_selection": last_selection,
    }


class GameTypeFallbackTests(unittest.TestCase):
    def test_falls_back_to_cua_run_steps_when_typing_plugin_absent(self) -> None:
        calls = []

        class FakeRpc:
            def snapshot(self):
                return {**_fresh_snap(tick=420), "input_prompt": {"open": True, "input_type": 11, "title": "Show items whose names contain the following text:"}}

        class FakeCua:
            @staticmethod
            def run_steps(steps, **kwargs):
                calls.append((steps, kwargs))
                return {"backend": "cua", "tick": 421, "step_count": len(steps)}

        with tempfile.TemporaryDirectory() as tmp:
            res = game_type.execute("Dragon bones", profile_dir=Path(tmp), rpc=FakeRpc(), cua=FakeCua())

        self.assertEqual(res["status"], "verified")
        self.assertEqual(res["backend"], "cua")
        self.assertFalse(res["submitted"])
        self.assertEqual(res["typed"], "Dragon bones")
        self.assertEqual(len(calls), 1)
        expected_steps = [
            {"action": "press_key", "key": "space" if ch == " " else ch.lower()}
            for ch in "Dragon bones"
        ]
        self.assertEqual(calls[0][0], expected_steps)
        self.assertTrue(calls[0][1]["foreground_fallback"])
        self.assertEqual(calls[0][1]["delay_ms"], 75)

    def test_cua_fallback_honors_bank_amount_and_enter_and_plugin_override(self) -> None:
        calls = []

        class FakeRpc:
            def __init__(self, snaps):
                self._snaps = list(snaps)

            def snapshot(self):
                return self._snaps.pop(0) if len(self._snaps) > 1 else self._snaps[0]

        class FakeCua:
            @staticmethod
            def run_steps(steps, **kwargs):
                calls.append((steps, kwargs))
                return {"backend": "cua", "tick": 425, "step_count": len(steps)}

        with tempfile.TemporaryDirectory() as tmp:
            # Explicit plugin override preserves legacy failure when plugin absent.
            with patch.dict(os.environ, {"OSRS_GAME_TYPE_BACKEND": "plugin"}):
                with self.assertRaisesRegex(ValueError, "typing plugin is not loaded"):
                    game_type.execute("hello", profile_dir=Path(tmp), rpc=FakeRpc([_fresh_snap()]), cua=FakeCua())

            # Undo without plugin fails clearly.
            with self.assertRaisesRegex(ValueError, "Undo requires"):
                game_type.execute("", undo=True, profile_dir=Path(tmp), rpc=FakeRpc([_fresh_snap()]), cua=FakeCua())

            # Bank amount staged -> submits via press_key return and verifies withdrawal.
            before = _fresh_snap(
                tick=424,
                bank_open=True,
                bank_coins=50000,
                inv_coins=1000,
                prompt={"open": True, "input_type": 7, "title": "Enter amount:", "value": "5000"},
                last_selection={"option": "Withdraw-X", "target": "Coins"},
            )
            after = _fresh_snap(tick=426, bank_open=True, bank_coins=45000, inv_coins=6000)
            res = game_type.execute(
                "5000",
                enter_title="Enter amount:",
                withdraw_coins=True,
                profile_dir=Path(tmp),
                rpc=FakeRpc([before, after]),
                cua=FakeCua(),
            )
            self.assertEqual(res["status"], "withdrawal_verified")
            self.assertEqual(res["inventory_gain"], 5000)
            self.assertEqual(res["bank_decrease"], 5000)
            self.assertEqual(calls[-1][0], [{"action": "press_key", "key": "return"}])


class UseObjectRpcTests(unittest.TestCase):
    def test_name_query_filters_actions_before_distance(self) -> None:
        scene = {
            "objects": [
                {"id": 1, "name": "Door", "distance": 1, "actions": ["Close"], "clickbox": [10, 10, 20, 20]},
                {"id": 2, "name": "Door", "distance": 3, "actions": ["Open"], "clickbox": [40, 10, 20, 20]},
                {"id": 3, "name": "Staircase", "distance": 2,
                 "actions": ["Climb", "Climb-up", "Climb-down"], "clickbox": [70, 10, 20, 20]},
            ]
        }
        door, _ = use_object.find_visible_object_by_query(scene, "Door", [765, 503], verb="Open")
        stairs, _ = use_object.find_visible_object_by_query(
            scene, "Staircase", [765, 503], verb="Climb-down",
        )
        self.assertEqual(door["id"], 2)
        self.assertEqual(stairs["id"], 3)

    def test_secondary_object_action_requires_immediate_menu(self) -> None:
        staircase = {"actions": ["Climb", "Climb-up", "Climb-down"]}
        self.assertFalse(use_object._object_verb_is_primary(staircase, "Climb-down"))
        self.assertTrue(use_object._object_verb_is_primary(staircase, "Climb"))

    def test_resolves_live_rpc_clickbox_opens_menu_and_verifies_selection(self) -> None:
        gate_entry = {"option": "Open", "target": "Gate", "id": 1560, "row_box": [310, 220, 90, 15]}
        snaps = iter([
            _fresh_snap(tick=500, menu_open=False),  # initial precheck
            _fresh_snap(tick=500, menu_open=False),  # verified_click right-click before
            _fresh_snap(tick=501, menu_open=True, menu_entries=[gate_entry]),  # right-click poll verified
            _fresh_snap(tick=501, menu_open=True, menu_entries=[gate_entry]),  # post-right-click menu lookup
            _fresh_snap(tick=501, menu_open=True, menu_entries=[gate_entry]),  # verified_click left-click before
            _fresh_snap(
                tick=502,
                menu_open=False,
                tile=(2520, 3495, 0),
                last_selection={"option": "Open", "target": "Gate", "tick": 502},
            ),  # left-click poll verified
            _fresh_snap(tick=502, menu_open=False, tile=(2520, 3495, 0)),  # final read
        ])
        dispatched = []

        class FakeRpc:
            def snapshot(self):
                return next(snaps)

            def entities(self, *, radius=24, tile=None):
                return {
                    "logged_in": True,
                    "objects": [
                        {
                            "id": 1560,
                            "name": "Gate",
                            "tile": [2520, 3496, 0],
                            "actions": ["Open"],
                            "clickbox": [300, 180, 40, 30],
                            "canvas_point": [320, 195],
                            "in_viewport": True,
                        }
                    ],
                }

        def fake_dispatch(target, snap):
            dispatched.append((target.button, target.canvas_box))
            return {"backend": "cua", "effect": "dispatched"}

        res = use_object.use_object_rpc(
            1560, [2520, 3496, 0], "Open", rpc=FakeRpc(), dispatcher=fake_dispatch
        )
        self.assertEqual(res["status"], "verified")
        self.assertEqual(res["backend"], "rpc+cua")
        self.assertEqual(res["clickbox"], [300, 180, 40, 30])
        self.assertEqual(dispatched, [("right", (300, 180, 40, 30)), ("left", (310, 220, 90, 15))])

    def test_clamps_edge_clickbox_and_verifies_plane_transition(self) -> None:
        stair_entry = {"option": "Climb-up", "target": "Staircase", "id": 16671, "row_box": [20, 40, 110, 15]}
        snaps = iter([
            _fresh_snap(tick=600, tile=(3205, 3209, 0), menu_open=True, menu_entries=[stair_entry]),
            _fresh_snap(tick=600, tile=(3205, 3209, 0), menu_open=True, menu_entries=[stair_entry]),
            _fresh_snap(tick=602, tile=(3205, 3209, 1), menu_open=False),
            _fresh_snap(tick=602, tile=(3205, 3209, 1), menu_open=False),
        ])

        class FakeRpc:
            def snapshot(self):
                return next(snaps)

            def entities(self, *, radius=24, tile=None):
                return {
                    "logged_in": True,
                    "objects": [
                        {
                            "id": 16671,
                            "name": "Staircase",
                            "tile": [3205, 3209, 0],
                            "actions": ["Climb-up"],
                            "clickbox": [-4, 10, 30, 40],  # slightly past left edge
                        }
                    ],
                }

        res = use_object.use_object_rpc(
            16671,
            [3205, 3209, 0],
            "Climb-up",
            expect_plane=1,
            rpc=FakeRpc(),
            dispatcher=lambda t, s: {"backend": "cua"},
        )
        self.assertEqual(res["status"], "verified_plane")
        self.assertEqual(res["actual_tile"], [3205, 3209, 1])
        self.assertEqual(res["clickbox"], [0, 10, 26, 40])

    def test_missing_object_or_unavailable_rpc_raises_clear_error(self) -> None:
        class EmptyRpc:
            def snapshot(self):
                return _fresh_snap(tick=700)

            def entities(self, *, radius=24, tile=None):
                return {"logged_in": True, "objects": []}

        with self.assertRaisesRegex(ValueError, "not found in live RPC scene"):
            use_object.use_object_rpc(9999, [2520, 3496, 0], "Open", rpc=EmptyRpc())

    def test_rs_pointer_movement_delta_verifies_minimap_clicks(self) -> None:
        import rs_pointer

        before = {
            "player": {"tile": [2509, 3169, 0], "destination": None, "dest_remaining": None, "is_running": True},
        }
        after = {
            "player": {"tile": [2513, 3187, 0], "destination": [2502, 3188, 0], "dest_remaining": 11, "is_running": True},
        }
        delta = rs_pointer._movement_delta(before, after)
        self.assertEqual(delta["player_tile"], [2513, 3187, 0])
        self.assertEqual(delta["player_destination"], [2502, 3188, 0])
        self.assertEqual(delta["dest_remaining"], 11)
        self.assertTrue(delta["tile_moved"])
        self.assertTrue(delta["destination_changed"])
        self.assertTrue(delta["movement_verified"])

        # Stationary click with new minimap destination still verifies movement
        after_dest_only = {
            "player": {"tile": [2509, 3169, 0], "destination": [2502, 3188, 0], "dest_remaining": 19, "is_running": True},
        }
        delta2 = rs_pointer._movement_delta(before, after_dest_only)
        self.assertFalse(delta2["tile_moved"])
        self.assertTrue(delta2["destination_changed"])
        self.assertTrue(delta2["movement_verified"])

    def test_d4_resolve_object_clickboxes_pca_and_lt3_fallback(self) -> None:
        # <3 hull_points falls back cleanly to resolve_object_clickbox with thickness 99.0
        boxes_fb, minor_fb = use_object.resolve_object_clickboxes(
            {"hull_points": [[200, 150], [202, 152]], "clickbox": [195, 145, 20, 30]},
            [765, 503],
        )
        self.assertEqual(len(boxes_fb), 1)
        self.assertEqual(minor_fb, 99.0)

        # Thin vertical WallObject door (4px wide x 50px tall) -> 5 PCA boxes along Y, minor ~4.0px < 6.0
        thin_hull = [[250, 125], [254, 125], [254, 175], [250, 175]]
        boxes, minor = use_object.resolve_object_clickboxes({"hull_points": thin_hull}, [765, 503])
        self.assertEqual(len(boxes), 5)
        self.assertLess(minor, 6.0)
        ys = [b[1] for b in boxes]
        self.assertGreater(max(ys) - min(ys), 30)  # spans +/-40% of 50px major axis

    def test_d4_edge_on_yaw_nudge_and_5point_probe_fallback(self) -> None:
        thin_hull = [[250, 125], [253, 125], [253, 175], [250, 175]]  # 3px edge-on
        wide_hull = [[240, 125], [262, 125], [262, 175], [240, 175]]  # 22px after 35 deg yaw nudge
        walk_only_menu = [{"option": "Walk here", "target": "", "id": 0, "row_box": [240, 160, 80, 15]}, {"option": "Cancel", "target": "", "id": 0, "row_box": [240, 175, 80, 15]}]
        open_door_menu = [{"option": "Open", "target": "Door", "id": 2861, "row_box": [240, 160, 80, 15]}]

        nudges = [0]
        ent_calls = [0]
        dispatched = []
        # Sequence: initial(closed) -> probe1 right-click(Walk here) -> cancel left-click(closed) -> probe2 right-click(Open Door) -> select Open(verified)
        snaps = [
            _fresh_snap(tick=900, tile=(2900, 3473, 0), menu_open=False),
            _fresh_snap(tick=900, tile=(2900, 3473, 0), menu_open=False),
            _fresh_snap(tick=901, tile=(2900, 3473, 0), menu_open=True, menu_entries=walk_only_menu),
            _fresh_snap(tick=901, tile=(2900, 3473, 0), menu_open=True, menu_entries=walk_only_menu),
            _fresh_snap(tick=901, tile=(2900, 3473, 0), menu_open=True, menu_entries=walk_only_menu),
            _fresh_snap(tick=902, tile=(2900, 3473, 0), menu_open=False),
            _fresh_snap(tick=902, tile=(2900, 3473, 0), menu_open=False),
            _fresh_snap(tick=902, tile=(2900, 3473, 0), menu_open=False),
            _fresh_snap(tick=903, tile=(2900, 3473, 0), menu_open=True, menu_entries=open_door_menu),
            _fresh_snap(tick=903, tile=(2900, 3473, 0), menu_open=True, menu_entries=open_door_menu),
            _fresh_snap(tick=903, tile=(2900, 3473, 0), menu_open=True, menu_entries=open_door_menu),
            _fresh_snap(tick=904, tile=(2901, 3473, 0), menu_open=False),
            _fresh_snap(tick=904, tile=(2901, 3473, 0), menu_open=False),
        ]
        s_idx = [0]

        class DoorRpc:
            def snapshot(self):
                i = min(s_idx[0], len(snaps) - 1)
                s_idx[0] += 1
                return snaps[i]

            def entities(self, *, radius=32, tile=None):
                ent_calls[0] += 1
                hull = thin_hull if nudges[0] == 0 else wide_hull
                return {
                    "logged_in": True,
                    "objects": [{"id": 2861, "name": "Door", "tile": [2901, 3473, 0], "actions": ["Open"], "hull_points": hull}],
                }

        res = use_object.use_object_rpc(
            2861,
            [2901, 3473, 0],
            "Open",
            rpc=DoorRpc(),
            yaw_nudger=lambda: nudges.__setitem__(0, nudges[0] + 1),
            dispatcher=lambda t, s: (dispatched.append((t.button, t.label, t.canvas_box)) or {"backend": "cua"}),
        )
        self.assertEqual(res["status"], "verified")
        self.assertTrue(res["yaw_nudged"])
        self.assertEqual(nudges[0], 1)
        self.assertEqual(ent_calls[0], 2)  # Initial + 1 re-fetch after yaw nudge
        self.assertEqual(res["probe_attempts"], 2)  # 1st centroid missed -> 2nd PCA point hit Open Door!
        right_boxes = [b for btn, _, b in dispatched if btn == "right"]
        self.assertEqual(len(right_boxes), 2)
        self.assertNotEqual(right_boxes[0], right_boxes[1])

    def test_use_item_on_object_dry_run_and_happy_path(self) -> None:
        rope_inv = [{"slot": 4, "id": 954, "name": "Rope", "qty": 1, "noted": False, "actions": ["Use", "Drop"], "slot_box": [563, 249, 36, 32]}]
        rock_obj = {"id": 1997, "name": "Rock", "tile": [2512, 3468, 0], "distance": 4, "actions": [], "clickbox": [240, 210, 30, 24]}
        use_rock_entry = {"option": "Use", "target": "Rope -> Rock", "id": 1997, "row_box": [220, 230, 140, 15]}

        # 1. Dry-run plans item + object with zero dispatches.
        class DryRpc:
            def snapshot(self):
                s = _fresh_snap(tick=800)
                s["inventory"] = rope_inv
                s["active_tab"] = 3
                return s

            def entities(self, *, radius=20, tile=None):
                return {"logged_in": True, "objects": [rock_obj]}

        dry = use_object.use_item_on_object_rpc("Rope", "1997", dry_run=True, rpc=DryRpc())
        self.assertEqual(dry["status"], "dry_run")
        self.assertEqual(dry["item"]["slot_box"], [563, 249, 36, 32])
        self.assertEqual(dry["object"]["id"], 1997)
        self.assertEqual(dry["object"]["clickbox"], [240, 210, 30, 24])

        # 2. Live happy path: left-click default Use Rope -> right-click Rock -> left-click Use Rope -> Rock.
        s0 = {**_fresh_snap(tick=801), "inventory": rope_inv, "active_tab": 3}
        s_sel = {**_fresh_snap(tick=802, last_selection={"option": "Use", "target": "Rope", "tick": 802}), "inventory": rope_inv, "active_tab": 3}
        s_menu = {**_fresh_snap(tick=803, menu_open=True, menu_entries=[use_rock_entry]), "inventory": rope_inv, "active_tab": 3}
        s_done = {**_fresh_snap(tick=805, tile=(2512, 3466, 0), menu_open=False), "inventory": rope_inv, "active_tab": 3}
        snaps = iter([s0, s0, s_sel, s_sel, s_menu, s_menu, s_menu, s_done])
        dispatched = []

        class LiveRpc:
            def snapshot(self):
                return next(snaps)

            def entities(self, *, radius=20, tile=None):
                return {"logged_in": True, "objects": [rock_obj]}

        res = use_object.use_item_on_object_rpc(
            "Rope",
            "Rock",
            until=["tile_moved"],
            rpc=LiveRpc(),
            dispatcher=lambda t, s: dispatched.append((t.button, t.canvas_box)) or {"backend": "cua"},
        )
        self.assertEqual(res["status"], "verified")
        self.assertEqual(res["matched_predicate"], "tile_moved")
        self.assertEqual(
            dispatched,
            [
                ("left", (563, 249, 36, 32)),
                ("right", (240, 210, 30, 24)),
                ("left", (220, 230, 140, 15)),
            ],
        )

    def test_dynamic_use_verb_skips_static_actions_and_targets_hull_points_centroid(self) -> None:
        # Real Waterfall Rock 1996 scenario: static actions=["Swim to"], irregular hull_points inside wider clickbox.
        rock_obj = {
            "id": 1996,
            "name": "Rock",
            "tile": [2512, 3468, 0],
            "distance": 4,
            "actions": ["Swim to"],
            "clickbox": [24, 103, 39, 34],
            "hull_points": [[30, 108], [44, 108], [44, 127], [30, 127]],
            "canvas_point": [37, 118],
            "in_viewport": True,
        }
        use_entry = {"option": "Use", "target": "Rope -> Rock", "id": 1996, "row_box": [18, 130, 130, 15]}
        snaps = iter([
            _fresh_snap(tick=900, menu_open=False),
            _fresh_snap(tick=900, menu_open=False),
            _fresh_snap(tick=901, menu_open=True, menu_entries=[use_entry]),
            _fresh_snap(tick=901, menu_open=True, menu_entries=[use_entry]),
            _fresh_snap(tick=901, menu_open=True, menu_entries=[use_entry]),
            _fresh_snap(tick=902, menu_open=False, tile=(2512, 3466, 0), last_selection={"option": "Use", "target": "Rope -> Rock", "tick": 902}),
            _fresh_snap(tick=902, menu_open=False, tile=(2512, 3466, 0)),
        ])
        dispatched = []

        class RockRpc:
            def snapshot(self):
                return next(snaps)

            def entities(self, *, radius=24, tile=None):
                return {"logged_in": True, "objects": [rock_obj]}

        res = use_object.use_object_rpc(
            1996,
            [2512, 3468, 0],
            "Use",
            rpc=RockRpc(),
            dispatcher=lambda t, s: dispatched.append((t.button, t.canvas_box)) or {"backend": "cua"},
        )
        # Centroid of (30..44, 108..127) is (37, 118) -> [35, 116, 4, 4], NOT wider clickbox [24, 103, 39, 34]!
        self.assertEqual(res["status"], "verified")
        self.assertEqual(res["clickbox"], [35, 116, 4, 4])
        self.assertEqual(dispatched, [("right", (35, 116, 4, 4)), ("left", (18, 130, 130, 15))])

        # use_item_on_object dry-run also uses the hull_points centroid!
        class DryRockRpc:
            def snapshot(self):
                s = _fresh_snap(tick=905)
                s["inventory"] = [{"slot": 4, "id": 954, "name": "Rope", "qty": 1, "noted": False, "actions": ["Use"], "slot_box": [563, 249, 36, 32]}]
                return s

            def entities(self, *, radius=20, tile=None):
                return {"logged_in": True, "objects": [rock_obj]}

        dry = use_object.use_item_on_object_rpc("Rope", "1996", dry_run=True, rpc=DryRockRpc())
        self.assertEqual(dry["object"]["clickbox"], [35, 116, 4, 4])

    def test_pi_player_ts_allows_use_item_on_object_and_rs_routes_it(self) -> None:
        import subprocess
        tools_dir = Path(__file__).resolve().parent.parent
        pi_ts = tools_dir / "pi-player.ts"
        rs_bin = tools_dir.parent / "rs"
        proc = subprocess.run(
            [
                "node",
                "--input-type=module",
                "-e",
                "import {readFileSync} from 'node:fs';"
                "const src = readFileSync(process.argv[1], 'utf8');"
                "const mod = await import('data:text/javascript;base64,' + Buffer.from(src).toString('base64'));"
                "console.log(JSON.stringify(mod.RS_COMMANDS));",
                str(pi_ts),
            ],
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertIn("use-item-on-object", proc.stdout)
        self.assertIn('elif cmd == "use-item-on-object":', rs_bin.read_text(encoding="utf-8"))


class CuaBackendKeyHoldTests(unittest.TestCase):
    def test_key_hold_ms_and_duration_ms_expand_bounded_and_normalize_arrows(self) -> None:
        win = {"stretched": False, "canvas_size": [765, 503], "canvas_origin_in_window": [0, 28]}
        frame = {"bounds": [0, 0, 765, 503], "screenshot_width": 765, "screenshot_height": 503}

        # Plain 1-tap preserves single press_key and normalizes ArrowUp -> up.
        single = cua_backend.build_cua_steps([{"action": "key", "key": "ArrowUp"}], win, frame)
        self.assertEqual(single, [{"tool": "press_key", "args": {"key": "up", "post_action_wait": "none"}}])

        # duration_ms=1500 expands into repeated pulses (>1, <=32).
        held_dur = cua_backend.build_cua_steps(
            [{"action": "key", "key": "ArrowUp", "duration_ms": 1500}], win, frame
        )
        self.assertGreaterEqual(len(held_dur), 10)
        self.assertLessEqual(len(held_dur), 32)
        self.assertTrue(all(s == {"tool": "press_key", "args": {"key": "up", "post_action_wait": "none"}} for s in held_dur))

        # hold_ms=1800 with uppercase UP expands too.
        held_ms = cua_backend.build_cua_steps(
            [{"action": "press_key", "key": "UP", "hold_ms": 1800}], win, frame
        )
        self.assertGreater(len(held_ms), len(held_dur))
        self.assertTrue(all(s["args"]["key"] == "up" for s in held_ms))

        # Large duration_ms never overflows the 64-step limit and preserves trailing steps.
        mixed = [{"action": "key", "key": "ArrowLeft", "duration_ms": 20000}] * 3 + [
            {"action": "key", "key": "Enter"}
        ]
        out = cua_backend.build_cua_steps(mixed, win, frame)
        self.assertLessEqual(len(out), 64)
        self.assertEqual(out[-1], {"tool": "press_key", "args": {"key": "return", "post_action_wait": "none"}})

    def test_scroll_and_drag_from_to_shorthand(self) -> None:
        win = {"stretched": False, "canvas_size": [765, 503], "canvas_origin_in_window": [0, 28]}
        frame = {"bounds": [0, 0, 765, 503], "screenshot_width": 765, "screenshot_height": 503}

        # Scroll defaults to 3D viewport center and maps direction + amount / delta_y / clicks cleanly.
        steps = cua_backend.build_cua_steps(
            [
                {"action": "scroll", "direction": "down", "amount": 8},
                {"action": "scroll", "delta_y": -12, "box": [200, 150, 20, 20]},
                {"action": "scroll", "clicks": 6, "x": 300, "y": 200},
                {"action": "scroll", "direction": "out", "dy": 99, "x": 100, "y": 100, "space": "window"},
            ],
            win,
            frame,
        )
        self.assertEqual(
            steps[0],
            {"tool": "scroll", "args": {"direction": "down", "amount": 8, "x": 256, "y": 196, "post_action_wait": "none"}},
        )
        self.assertEqual(
            steps[1],
            {"tool": "scroll", "args": {"direction": "down", "amount": 12, "x": 210, "y": 188, "post_action_wait": "none"}},
        )
        self.assertEqual(
            steps[2],
            {"tool": "scroll", "args": {"direction": "up", "amount": 6, "x": 300, "y": 228, "post_action_wait": "none"}},
        )
        self.assertEqual(
            steps[3],
            {"tool": "scroll", "args": {"direction": "down", "amount": 50, "x": 100, "y": 100, "post_action_wait": "none"}},
        )

        # Drag accepts from/to shorthand in both default canvas space and window space.
        drags = cua_backend.build_cua_steps(
            [
                {"action": "drag", "button": "middle", "from": [300, 200], "to": [180, 200]},
                {"action": "drag", "button": "middle", "from": [300, 200], "to": [180, 200], "space": "window"},
            ],
            win,
            frame,
        )
        self.assertEqual(drags[0]["tool"], "drag")
        self.assertEqual(drags[0]["args"]["button"], "middle")
        self.assertEqual((drags[0]["args"]["from_x"], drags[0]["args"]["from_y"]), (300, 228))
        self.assertEqual((drags[0]["args"]["to_x"], drags[0]["args"]["to_y"]), (180, 228))
        self.assertEqual((drags[1]["args"]["from_x"], drags[1]["args"]["from_y"]), (300, 200))
        self.assertEqual((drags[1]["args"]["to_x"], drags[1]["args"]["to_y"]), (180, 200))

    def test_cua_stale_pid_and_window_id_not_found_recovery(self) -> None:
        import json as _json
        with tempfile.TemporaryDirectory() as td:
            cache = Path(td) / "frame.json"
            dead_frame = {
                "pid": 83923,
                "window_id": 257,
                "bounds": [40, 40, 1038, 531],
                "screenshot_width": 1038,
                "screenshot_height": 531,
                "capture_id": "cap-old",
                "session": cua_backend._cua_session(),
            }
            cache.write_text(_json.dumps(dead_frame), encoding="utf-8")

            calls = []

            def fake_call(tool, args=None, **kw):
                calls.append((tool, args))
                if tool == "list_windows":
                    return {
                        "windows": [{
                            "pid": 52764,
                            "window_id": 2636,
                            "layer": 0,
                            "is_on_screen": True,
                            "title": "RuneLite Development",
                            "bounds": {"x": 40, "y": 40, "width": 1038, "height": 531},
                        }]
                    }
                if tool == "get_window_state":
                    return {"screenshot_width": 1038, "screenshot_height": 531, "capture_id": "cap-new"}
                raise AssertionError(f"unexpected tool {tool}")

            # 1. Dead cached PID with identical bounds must be invalidated and re-resolved via list_windows.
            with patch.object(cua_backend, "_pid_alive", side_effect=lambda p: int(p) == 52764), \
                 patch.object(cua_backend, "call", side_effect=fake_call):
                frame = cua_backend.resolve_runelite_window(
                    {"window": {"window_bounds": [40, 40, 1038, 531]}},
                    cache_path=cache,
                )
            self.assertEqual((frame["pid"], frame["window_id"]), (52764, 2636))
            self.assertEqual([c[0] for c in calls], ["list_windows", "get_window_state"])

            # 2. click() receiving window_id_not_found invalidates cache, re-resolves window, and retries cleanly.
            seen_clicks = []

            def fake_dispatch(pid, wid, x, y, **kw):
                seen_clicks.append((pid, wid))
                if len(seen_clicks) == 1:
                    raise ValueError('cua-driver run_steps failed: {"code":"window_id_not_found"}')
                return {"ok": True, "effect": "dispatched"}

            with patch.object(cua_backend, "_dispatch_click_once", side_effect=fake_dispatch), \
                 patch.object(cua_backend, "_invalidate_frame_cache") as mock_inv, \
                 patch.object(cua_backend, "resolve_runelite_window", return_value={"pid": 52764, "window_id": 2636}):
                res = cua_backend.click(83923, 257, 120, 140)
            self.assertEqual(res["effect"], "dispatched")
            mock_inv.assert_called_once()
            self.assertEqual(seen_clicks, [(83923, 257), (52764, 2636)])

    def test_rpc_client_401_reloads_discovery_token(self) -> None:
        import json as _json
        from http.server import BaseHTTPRequestHandler, HTTPServer
        import threading

        active_token = ["tok-v1"]
        seen_auth = []

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                auth = self.headers.get("Authorization", "")
                seen_auth.append(auth)
                if auth != f"Bearer {active_token[0]}":
                    self.send_response(401)
                    self.end_headers()
                    self.wfile.write(b'{"error":"unauthorized"}')
                    return
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b'{"logged_in":true,"tick":999}')

            def log_message(self, fmt, *args):
                return

        srv = HTTPServer(("127.0.0.1", 0), Handler)
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            with tempfile.TemporaryDirectory() as td:
                disc = Path(td) / "osrs-terminal-rpc.json"
                disc.write_text(_json.dumps({"port": port, "token": "tok-v1"}), encoding="utf-8")
                client = cua_backend.RpcHttpClient(discovery_path=disc, timeout=1.0)
                r1 = client.snapshot()
                self.assertEqual(r1["tick"], 999)

                # Simulate RuneLite restart rotating bearer token on disk -> 401 triggers reload + retry!
                active_token[0] = "tok-v2"
                disc.write_text(_json.dumps({"port": port, "token": "tok-v2"}), encoding="utf-8")
                r2 = client.snapshot()
                self.assertEqual(r2["tick"], 999)
                self.assertEqual(seen_auth, ["Bearer tok-v1", "Bearer tok-v1", "Bearer tok-v2"])
        finally:
            srv.shutdown()
            srv.server_close()

    def test_use_object_adaptive_auto_walk_radii_and_chaining(self) -> None:
        # Overworld: R=10 (dist 8 -> direct click, dist 14 -> auto-walk).
        self.assertEqual(use_object._should_auto_walk_first([3200, 3200, 0], [3208, 3200, 0]), (False, 8, 10))
        self.assertEqual(use_object._should_auto_walk_first([3200, 3200, 0], [3214, 3200, 0]), (True, 14, 10))
        # Dungeon/Cave (y >= 6400): R=4 (dist 8 -> auto-walk first!).
        self.assertEqual(use_object._should_auto_walk_first([3280, 9430, 0], [3288, 9435, 0]), (True, 8, 4))
        self.assertEqual(use_object._should_auto_walk_first([3280, 9430, 0], [3284, 9432, 0]), (False, 4, 4))

        # Live chain proof inside use_object_rpc in Tourist Trap mine (dist 12 > R=4):
        gate_obj = {
            "id": 2673, "name": "Gate", "tile": [3292, 9435, 0], "actions": ["Open"],
            "clickbox": [240, 150, 20, 20],
        }
        entry = {"option": "Open", "target": "Gate", "id": 2673, "row_box": [200, 160, 120, 15]}
        snaps = iter([
            _fresh_snap(tick=100, tile=(3280, 9435, 0)),  # before walk (dist=12 in mine)
            _fresh_snap(tick=104, tile=(3290, 9435, 0)),  # after auto-walk
            _fresh_snap(tick=104, tile=(3290, 9435, 0)),
            _fresh_snap(tick=105, tile=(3290, 9435, 0), menu_open=True, menu_entries=[entry]),
            _fresh_snap(tick=105, tile=(3290, 9435, 0), menu_open=True, menu_entries=[entry]),
            _fresh_snap(tick=105, tile=(3290, 9435, 0), menu_open=True, menu_entries=[entry]),
            _fresh_snap(tick=106, tile=(3291, 9435, 0), last_selection={"option": "Open", "target": "Gate", "tick": 106}),
            _fresh_snap(tick=106, tile=(3291, 9435, 0)),
        ])
        walk_calls = []

        class MineRpc:
            def snapshot(self):
                return next(snaps)
            def entities(self, *, radius=32, tile=None):
                return {"logged_in": True, "objects": [gate_obj]}

        res = use_object.use_object_rpc(
            2673, [3292, 9435, 0], "Open",
            rpc=MineRpc(),
            dispatcher=lambda t, s: {"backend": "cua"},
            walker=lambda tile, arrive_radius=3: walk_calls.append((list(tile), arrive_radius)) or {"status": "completed"},
        )
        self.assertEqual(res["status"], "verified")
        self.assertTrue(res["auto_walked"])
        self.assertEqual(walk_calls, [([3292, 9435, 0], 3)])


class HybridPolicyDTests(unittest.TestCase):
    def _hover_snap(self, opt, tgt, **kw):
        s = _fresh_snap(**kw)
        s["hover_option"] = opt
        s["hover_target"] = tgt
        s["first_action"] = {"option": opt, "target": tgt}
        return s

    def test_hover_confirms_target_helper(self) -> None:
        seen = []
        self.assertTrue(use_object._hover_confirms_target(
            (300, 180, 40, 30),
            lambda: self._hover_snap("Open", "Gate"),
            lambda x, y: seen.append((x, y)),
            "Open", "Gate",
        ))
        self.assertEqual(seen, [(320, 195)])  # box center
        self.assertFalse(use_object._hover_confirms_target(
            (300, 180, 40, 30),
            lambda: self._hover_snap("Walk here", ""),
            lambda x, y: None,
            "Open", "Gate",
        ))

    def test_hover_confirm_left_click_primary_verb(self) -> None:
        gate = {"id": 1560, "name": "Gate", "tile": [2520, 3496, 0], "actions": ["Open"], "clickbox": [300, 180, 40, 30]}
        snaps = iter([
            _fresh_snap(tick=500, menu_open=False),  # initial precheck
            self._hover_snap("Open", "Gate", tick=500),  # hover tooltip
            _fresh_snap(tick=500, menu_open=False),  # verified_click before
            _fresh_snap(tick=502, menu_open=False, tile=(2520, 3495, 0), last_selection={"option": "Open", "target": "Gate", "tick": 502}),  # poll verified
            _fresh_snap(tick=502, menu_open=False, tile=(2520, 3495, 0)),  # final read
        ])
        hovered, dispatched = [], []

        class GateRpc:
            def snapshot(self):
                return next(snaps)

            def entities(self, *, radius=24, tile=None):
                return {"logged_in": True, "objects": [gate]}

        res = use_object.use_object_rpc(
            1560, [2520, 3496, 0], "Open",
            rpc=GateRpc(), hover_fn=lambda x, y: hovered.append((x, y)),
            dispatcher=lambda t, s: dispatched.append((t.button, t.canvas_box)) or {"backend": "cua"},
        )
        self.assertEqual(res["status"], "verified")
        self.assertTrue(res["hover_confirmed"])
        self.assertFalse(res["pitch_nudged"])
        self.assertEqual(dispatched, [("left", (300, 180, 40, 30))])  # single left-click, no right-click menu
        self.assertEqual(hovered, [(320, 195)])

    def test_two_probe_cap_pitch_up_on_walk_here(self) -> None:
        # 5 PCA boxes from a tall hull; first 2 hovers say Walk here -> pitch-up+nudge+refetch -> 3rd hover confirms primary.
        hull = [[250, 125], [258, 125], [258, 215], [250, 215]]  # 8px wide, minor >= 6 so no edge-on yaw path
        door = {"id": 2861, "name": "Door", "tile": [2901, 3473, 0], "actions": ["Open"], "hull_points": hull}
        snaps = iter([
            _fresh_snap(tick=900, tile=(2900, 3473, 0), menu_open=False),  # initial
            self._hover_snap("Walk here", "", tick=900, tile=(2900, 3473, 0)),  # probe 1 hover
            self._hover_snap("Walk here", "", tick=900, tile=(2900, 3473, 0)),  # probe 2 hover
            self._hover_snap("Open", "Door", tick=901, tile=(2900, 3473, 0)),  # fresh probe hover
            _fresh_snap(tick=901, tile=(2900, 3473, 0), menu_open=False),  # verified_click before
            _fresh_snap(tick=902, tile=(2901, 3473, 0), menu_open=False, last_selection={"option": "Open", "target": "Door", "tick": 902}),  # poll verified
            _fresh_snap(tick=902, tile=(2901, 3473, 0), menu_open=False),  # final read
        ])
        nudges, hovered, dispatched, ent_calls = [], [], [], [0]

        class DoorRpc:
            def snapshot(self):
                return next(snaps)

            def entities(self, *, radius=32, tile=None):
                ent_calls[0] += 1
                return {"logged_in": True, "objects": [door]}

        res = use_object.use_object_rpc(
            2861, [2901, 3473, 0], "Open",
            rpc=DoorRpc(),
            hover_fn=lambda x, y: hovered.append((x, y)),
            camera_nudger=lambda: nudges.append(True),
            dispatcher=lambda t, s: dispatched.append((t.button, t.canvas_box)) or {"backend": "cua"},
        )
        self.assertEqual(res["status"], "verified")
        self.assertTrue(res["pitch_nudged"])
        self.assertEqual(len(nudges), 1)  # exactly 1 pitch-up + yaw nudge
        self.assertEqual(ent_calls[0], 2)  # initial + 1 re-fetch
        self.assertEqual(res["probe_attempts"], 3)  # 2 capped misses + 1 fresh hit
        self.assertEqual([(b, list(box)) for b, box in dispatched], [("left", res["clickbox"])])  # no blind right-clicks on Walk here
        self.assertEqual(len(hovered), 3)

    def test_find_matching_menu_row_safe_verb_alias(self) -> None:
        crate = {"option": "Inspect", "target": "Crate", "id": 12345, "row_box": [10, 20, 90, 15]}
        snap = {"menu": {"open": True, "entries": [crate]}}
        self.assertEqual(use_object.find_matching_menu_row(snap, 12345, "Crate", "Search"), crate)
        # Reverse alias direction also accepted.
        self.assertEqual(use_object.find_matching_menu_row(
            {"menu": {"open": True, "entries": [{"option": "Search", "target": "Crate", "id": 12345, "row_box": [10, 20, 90, 15]}]}},
            12345, "Crate", "Inspect",
        )["option"], "Search")
        # Unrelated verbs still rejected; wrong id still rejected.
        self.assertIsNone(use_object.find_matching_menu_row(snap, 12345, "Crate", "Attack"))
        self.assertIsNone(use_object.find_matching_menu_row(snap, 9999, "Crate", "Search"))


if __name__ == "__main__":
    unittest.main()
