#!/usr/bin/env python3
"""Unit tests for tools/click_npc.py (M4c moving-NPC tracker)."""
from __future__ import annotations

from pathlib import Path
import sys
import unittest

TOOLS_DIR = Path(__file__).resolve().parent.parent
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import click_npc  # noqa: E402


class FakeClock:
    def __init__(self, start: float = 100.0):
        self.t = start

    def now(self) -> float:
        return self.t

    def sleep(self, dt: float) -> None:
        self.t += dt


class FakeRpc:
    def __init__(self, snaps, entities_seq, menus=None):
        self.snaps = list(snaps)
        self.entities_seq = list(entities_seq)
        self.menus = list(menus or [])
        self.s_idx = 0
        self.e_idx = 0
        self.m_idx = 0

    def snapshot(self):
        out = self.snaps[min(self.s_idx, len(self.snaps) - 1)]
        self.s_idx += 1
        return out

    def entities(self, radius=16):
        out = self.entities_seq[min(self.e_idx, len(self.entities_seq) - 1)]
        self.e_idx += 1
        return out

    def menu(self):
        out = self.menus[min(self.m_idx, len(self.menus) - 1)] if self.menus else {"open": False}
        self.m_idx += 1
        return out


class TestClickNpc(unittest.TestCase):
    def test_action_filter_prefers_same_name_npc_with_requested_verb(self):
        npcs = [
            {"index": 2542, "name": "H.A.M. Member", "in_viewport": True,
             "distance": 1, "actions": ["Talk-to"], "clickbox": [100, 100, 20, 20]},
            {"index": 2540, "name": "H.A.M. Member", "in_viewport": True,
             "distance": 3, "actions": ["Pickpocket"], "clickbox": [140, 100, 20, 20]},
        ]
        picked = click_npc.select_npc(npcs, name="H.A.M. Member", verb="Pickpocket")
        self.assertEqual(picked["index"], 2540)

    def test_explicit_incompatible_index_fails_closed_by_default_and_supports_opt_in_fallback(self):
        npcs = [
            {"index": 2542, "name": "H.A.M. Member", "in_viewport": True,
             "distance": 1, "actions": ["Talk-to"], "clickbox": [100, 100, 20, 20]},
            {"index": 2540, "name": "H.A.M. Member", "in_viewport": True,
             "distance": 3, "actions": ["Pickpocket"], "clickbox": [140, 100, 20, 20]},
        ]
        # Charter v12: default fail-closed (never silently substitute another NPC).
        self.assertIsNone(
            click_npc.select_npc(npcs, name="H.A.M. Member", verb="Pickpocket", index=2542)
        )
        # Opt-in fallback explicitly allowed when caller passes allow_index_fallback=True.
        picked = click_npc.select_npc(
            npcs, name="H.A.M. Member", verb="Pickpocket", index=2542, allow_index_fallback=True,
        )
        self.assertEqual(picked["index"], 2540)

    def test_primary_action_is_left_click_and_secondary_action_is_menu_on_attempt_one(self):
        banker = {"index": 1, "name": "Banker", "in_viewport": True, "distance": 2,
                  "actions": ["Talk-to", "Bank", "Collect"], "clickbox": [240, 160, 20, 30]}
        ham = {"index": 2540, "name": "H.A.M. Member", "in_viewport": True, "distance": 3,
               "actions": ["Pickpocket"], "clickbox": [240, 160, 20, 30]}
        snap = {"window": {"viewport": [4, 4, 512, 334]}, "last_selection": {"ts_ms": 1}}
        clk = FakeClock()

        banker_res = click_npc.click_npc(
            name="Banker", verb="Bank", dry_run=True,
            rpc=FakeRpc([snap], [{"npcs": [banker]}]),
            sleep_fn=clk.sleep, clock_fn=clk.now,
        )
        ham_res = click_npc.click_npc(
            name="H.A.M. Member", verb="Pickpocket", dry_run=True,
            rpc=FakeRpc([snap], [{"npcs": [ham]}]),
            sleep_fn=clk.sleep, clock_fn=clk.now,
        )
        self.assertEqual((banker_res["attempts"], banker_res["dispatch"]), (1, "right_drag_menu"))
        self.assertEqual((ham_res["attempts"], ham_res["dispatch"]), (1, "left_click"))

    def test_indexed_wrong_action_returns_clean_error_without_retry(self):
        npc = {"index": 2542, "name": "H.A.M. Member", "in_viewport": True, "distance": 1,
               "actions": ["Talk-to"], "clickbox": [100, 100, 20, 20]}
        snap = {"window": {"viewport": [4, 4, 512, 334]}, "last_selection": {"ts_ms": 1}}
        result = click_npc.click_npc(
            name="H.A.M. Member", verb="Pickpocket", index=2542, rpc=FakeRpc([snap], [{"npcs": [npc]}]),
        )
        self.assertFalse(result["ok"])
        self.assertEqual(result["attempts"], 1)
        self.assertEqual(result["error"], "verb_not_in_npc_actions")
        self.assertEqual(result["npc_actions"], ["Talk-to"])

    def test_edge_margin_centers_before_click(self):
        clk = FakeClock()
        npc = {"index": 4, "name": "Cow", "in_viewport": True, "is_moving": False,
               "distance": 2, "actions": ["Talk-to"], "clickbox": [490, 280, 20, 30]}
        snap0 = {"tick": 10, "window": {"viewport": [4, 4, 512, 334]}, "last_selection": {"ts_ms": 1}}
        snap1 = {"tick": 10, "window": {"viewport": [4, 4, 512, 334]},
                 "last_selection": {"ts_ms": 2, "option": "Talk-to", "target": "Cow"}}
        calls = []
        centered = {**npc, "clickbox": [250, 140, 20, 30]}
        rpc = FakeRpc([snap0, snap1], [{"npcs": [npc]}, {"npcs": [centered]}])
        result = click_npc.click_npc(
            name="Cow", verb="Talk-to", rpc=rpc,
            runner=lambda steps, **kw: calls.append(steps),
            sleep_fn=clk.sleep, clock_fn=clk.now,
        )
        self.assertTrue(result["ok"])
        self.assertEqual(calls[0][0]["button"], "middle")
        self.assertEqual(calls[-1][0]["action"], "click_box")
        self.assertNotEqual(result["aim_px"], [500, 295])

    def test_distance_first_nearest_sorting(self):
        npcs = [
            {"index": 1, "name": "Cow", "in_viewport": True, "is_moving": True, "distance": 2,
             "actions": ["Attack"], "clickbox": [100, 100, 30, 30]},
            {"index": 2, "name": "Cow", "in_viewport": True, "is_moving": False, "distance": 6,
             "actions": ["Attack"], "clickbox": [200, 100, 30, 30]},
            {"index": 3, "name": "Cow", "in_viewport": True, "is_moving": False, "distance": 4,
             "actions": ["Attack"], "clickbox": [250, 120, 30, 30]},
        ]
        # Charter v12: strictly nearest NPC always wins over farther stationary NPCs.
        picked = click_npc.select_npc(npcs, name="cow", verb="attack")
        self.assertEqual(picked["index"], 1)
        # Exact-distance tie breaks in favor of stationary NPC.
        tied = [
            {"index": 10, "name": "Cow", "in_viewport": True, "is_moving": True, "distance": 2,
             "actions": ["Attack"], "clickbox": [100, 100, 30, 30]},
            {"index": 11, "name": "Cow", "in_viewport": True, "is_moving": False, "distance": 2,
             "actions": ["Attack"], "clickbox": [150, 100, 30, 30]},
        ]
        self.assertEqual(click_npc.select_npc(tied, name="cow", verb="attack")["index"], 11)

    def test_velocity_lead_projection_and_clamp(self):
        # Moderate velocity: 8px in 0.08s = 100 px/s -> 195ms lead = +19.5px (<= 0.95*30=28.5px)
        ax, ay = click_npc.project_lead_aim((200.0, 150.0), (208.0, 150.0), 0.08, 195.0, 30.0, 24.0, [4, 4, 512, 334])
        self.assertEqual((ax, ay), (228, 150))

        # Huge teleport/spike velocity: clamped strictly to <= 0.95 * max(bw, bh) = 19px AND inside viewport
        ax2, ay2 = click_npc.project_lead_aim((490.0, 150.0), (508.0, 150.0), 0.08, 195.0, 20.0, 20.0, [4, 4, 512, 334])
        self.assertEqual(ax2, 513)  # viewport right edge 4 + 512 - 3 = 513
        ax3, _ = click_npc.project_lead_aim((100.0, 150.0), (150.0, 150.0), 0.08, 195.0, 20.0, 20.0, [4, 4, 512, 334])
        self.assertEqual(ax3, 169)  # 150 + round(0.95 * 20) = 169

    def test_moving_npc_tick_sync_uses_fresh_hull_without_linear_lead(self):
        clk = FakeClock()
        npc_t0 = {"index": 42, "name": "Lady Servil", "in_viewport": True, "is_moving": True, "distance": 5,
                  "actions": ["Talk-to"], "clickbox": [185, 138, 30, 24]}  # center 200,150
        npc_t1 = {"index": 42, "name": "Lady Servil", "in_viewport": True, "is_moving": True, "distance": 5,
                  "actions": ["Talk-to"], "clickbox": [193, 138, 30, 24]}  # center 208,150 (+8px in 80ms)
        snap0 = {"window": {"viewport": [4, 4, 512, 334]}, "last_selection": {"ts_ms": 10}, "dialogue": {"open": False}}
        snap1 = {"window": {"viewport": [4, 4, 512, 334]}, "last_selection": {"ts_ms": 20, "option": "Talk-to", "target": "<col=ffff00>Lady Servil"}, "dialogue": {"open": False}}

        # Dry-run checks lead calculation without dispatching CUA
        rpc_dry = FakeRpc([snap0], [{"npcs": [npc_t0]}, {"npcs": [npc_t1]}])
        res_dry = click_npc.click_npc(name="Lady Servil", verb="Talk-to", dry_run=True, rpc=rpc_dry,
                                      sleep_fn=clk.sleep, clock_fn=clk.now)
        self.assertTrue(res_dry["ok"])
        self.assertFalse(res_dry["lead_applied"])
        self.assertEqual(res_dry["aim_px"], [200, 150])
        self.assertEqual(res_dry["dispatch"], "left_click")

        # Live left-click dispatch verifies on last_selection
        dispatched = []
        rpc_live = FakeRpc([snap0, snap1], [{"npcs": [npc_t0]}, {"npcs": [npc_t1]}])
        res = click_npc.click_npc(
            name="Lady Servil", verb="Talk-to", rpc=rpc_live,
            runner=lambda steps, **kw: dispatched.append((steps, kw)),
            sleep_fn=clk.sleep, clock_fn=clk.now,
        )
        self.assertTrue(res["ok"])
        self.assertEqual(res["verified_by"], "last_selection")
        self.assertEqual(len(dispatched), 1)
        self.assertEqual(dispatched[0][0][0]["action"], "click_box")
        self.assertTrue(dispatched[0][1]["foreground_fallback"])

    def test_right_click_1px_drag_menu_selection_and_retry_loop(self):
        clk = FakeClock()
        npc = {"index": 7, "name": "Guard", "in_viewport": True, "is_moving": False, "distance": 3,
               "actions": ["Talk-to", "Pickpocket"], "clickbox": [240, 160, 20, 30]}
        snap0 = {"window": {"viewport": [4, 4, 512, 334]}, "last_selection": {"ts_ms": 100}}
        snap_ok = {"window": {"viewport": [4, 4, 512, 334]}, "last_selection": {"ts_ms": 200, "option": "Pickpocket", "target": "Guard"}}
        # Attempt 1: menu fails to open; Attempt 2: menu opens with Pickpocket row -> verified!
        menus = [
            {"source": "rpc", "menu": {"open": False, "entries": []}},
            {"source": "rpc", "menu": {"open": False, "entries": []}},
            {"source": "rpc", "menu": {"open": False, "entries": []}},
            {"source": "rpc", "menu": {"open": False, "entries": []}},
            {"source": "rpc", "menu": {"open": False, "entries": []}},
            {"source": "rpc", "menu": {"open": False, "entries": []}},
            {"source": "rpc", "menu": {"open": False, "entries": []}},
            {"source": "rpc", "menu": {"open": False, "entries": []}},
            {"source": "rpc", "menu": {"open": False, "entries": []}},
            {"source": "rpc", "menu": {"open": False, "entries": []}},
            {"source": "rpc", "menu": {"open": True, "entries": [{"option": "Pickpocket", "target": "<col=ffff00>Guard", "row_box": [220, 200, 110, 15]}]}},
        ]
        rpc = FakeRpc([snap0, snap0, snap_ok], [{"npcs": [npc]}], menus=menus)
        calls = []
        res = click_npc.click_npc(
            name="Guard", verb="Pickpocket", max_tries=3, rpc=rpc,
            runner=lambda steps, **kw: calls.append(steps[0]),
            sleep_fn=clk.sleep, clock_fn=clk.now,
        )
        self.assertTrue(res["ok"])
        self.assertEqual(res["attempts"], 2)
        self.assertEqual(res["verified_by"], "last_selection")
        # Attempt 1 sent right-drag, Attempt 2 sent right-drag + left click on menu row_box
        self.assertEqual(calls[0]["action"], "drag")
        self.assertEqual(calls[0]["button"], "right")
        self.assertEqual(calls[0]["duration_ms"], 80)
        self.assertEqual(calls[-1], {"action": "click_box", "box": [220, 200, 110, 15]})

    def test_retry_uses_frozen_context_menu_even_when_first_action_matches(self):
        clk = FakeClock()
        npc = {"index": 8, "name": "Guard", "in_viewport": True, "is_moving": False,
               "distance": 3, "actions": ["Talk-to"], "clickbox": [240, 160, 20, 30],
               "overlap": True}
        before = {"window": {"viewport": [4, 4, 512, 334]}, "last_selection": {"ts_ms": 1}}
        after = {"window": {"viewport": [4, 4, 512, 334]},
                 "last_selection": {"ts_ms": 2, "option": "Talk-to", "target": "Guard"}}
        menu = {"open": True, "entries": [{"option": "Talk-to", "target": "Guard",
                                            "row_box": [220, 200, 110, 15]}]}
        rpc = FakeRpc([before, after], [{"npcs": [npc]}], menus=[menu])
        calls = []
        result = click_npc.click_npc(
            name="Guard", verb="Talk-to", max_tries=2, rpc=rpc,
            runner=lambda steps, **kw: calls.append(steps),
            sleep_fn=clk.sleep, clock_fn=clk.now,
        )
        self.assertTrue(result["ok"])
        self.assertEqual(calls[0][0]["button"], "right")
        self.assertEqual(calls[-1][0]["box"], [220, 200, 110, 15])


class TestHybridPolicyD(unittest.TestCase):
    def _hover_snap(self, opt, tgt):
        return {"window": {"viewport": [4, 4, 512, 334]}, "first_action": {"option": opt, "target": tgt},
                "hover_option": opt, "hover_target": tgt, "last_selection": {"ts_ms": 10}, "dialogue": {"open": False}}

    def test_idle_npc_hover_confirms_before_click(self):
        clk = FakeClock()
        npc = {"index": 9, "name": "Bob", "in_viewport": True, "is_moving": False, "distance": 3,
               "actions": ["Talk-to"], "clickbox": [240, 160, 20, 30]}  # center 250,175
        snap0 = {"window": {"viewport": [4, 4, 512, 334]}, "last_selection": {"ts_ms": 10}}
        snap_ok = {"window": {"viewport": [4, 4, 512, 334]}, "last_selection": {"ts_ms": 20, "option": "Talk-to", "target": "Bob"}}
        rpc = FakeRpc([snap0, self._hover_snap("Talk-to", "Bob"), snap_ok], [{"npcs": [npc]}])
        hovered, dispatched = [], []
        res = click_npc.click_npc(
            name="Bob", verb="Talk-to", rpc=rpc,
            runner=lambda steps, **kw: dispatched.append(steps[0]),
            hover_fn=lambda x, y: hovered.append((x, y)),
            sleep_fn=clk.sleep, clock_fn=clk.now,
        )
        self.assertTrue(res["ok"])
        self.assertEqual(res["verified_by"], "last_selection")
        self.assertEqual(hovered, [(250, 175)])  # hover ran once before the click
        self.assertEqual(len(dispatched), 1)
        self.assertEqual(dispatched[0]["action"], "click_box")

    def test_moving_npc_zero_hover_lag(self):
        clk = FakeClock()
        npc_t0 = {"index": 42, "name": "Lady Servil", "in_viewport": True, "is_moving": True, "distance": 5,
                  "actions": ["Talk-to"], "clickbox": [185, 138, 30, 24]}  # center 200,150
        npc_t1 = {"index": 42, "name": "Lady Servil", "in_viewport": True, "is_moving": True, "distance": 5,
                  "actions": ["Talk-to"], "clickbox": [193, 138, 30, 24]}  # center 208,150
        snap0 = {"window": {"viewport": [4, 4, 512, 334]}, "last_selection": {"ts_ms": 10}}
        snap_ok = {"window": {"viewport": [4, 4, 512, 334]}, "last_selection": {"ts_ms": 20, "option": "Talk-to", "target": "Lady Servil"}}
        rpc = FakeRpc([snap0, snap_ok], [{"npcs": [npc_t0]}, {"npcs": [npc_t1]}])
        hovered, dispatched = [], []
        res = click_npc.click_npc(
            name="Lady Servil", verb="Talk-to", rpc=rpc,
            runner=lambda steps, **kw: dispatched.append(steps[0]),
            hover_fn=lambda x, y: hovered.append((x, y)),
            sleep_fn=clk.sleep, clock_fn=clk.now,
        )
        self.assertTrue(res["ok"])
        self.assertFalse(res["lead_applied"])  # tick sync never extrapolates pixels
        self.assertEqual(hovered, [])  # ZERO hover calls for moving NPCs
        self.assertEqual(len(dispatched), 1)

    def test_idle_npc_walk_here_skips_blind_click(self):
        clk = FakeClock()
        npc = {"index": 9, "name": "Bob", "in_viewport": True, "is_moving": False, "distance": 3,
               "actions": ["Talk-to"], "clickbox": [240, 160, 20, 30]}
        snap0 = {"window": {"viewport": [4, 4, 512, 334]}, "last_selection": {"ts_ms": 10}}
        rpc = FakeRpc([snap0, self._hover_snap("Walk here", "")], [{"npcs": [npc]}])
        hovered, dispatched = [], []
        res = click_npc.click_npc(
            name="Bob", verb="Talk-to", max_tries=1, rpc=rpc,
            runner=lambda steps, **kw: dispatched.append(steps[0]),
            hover_fn=lambda x, y: hovered.append((x, y)),
            sleep_fn=clk.sleep, clock_fn=clk.now,
        )
        self.assertFalse(res["ok"])
        self.assertEqual(res["error"], "hover_mismatch")
        self.assertEqual(len(hovered), 1)
        self.assertEqual(dispatched, [])  # no blind click dispatched

    def test_hover_confirms_target_helper(self):
        self.assertTrue(click_npc._hover_confirms_target(
            [240, 158, 4, 4], lambda: self._hover_snap("Talk-to", "Bob"), lambda x, y: None, "Talk-to", "Bob"))
        self.assertFalse(click_npc._hover_confirms_target(
            [240, 158, 4, 4], lambda: self._hover_snap("Walk here", ""), lambda x, y: None, "Talk-to", "Bob"))

    def test_door_guard_triggers_at_distance_one_and_resolves_osrs_terminal_src(self):
        import door_guard
        door_guard._ensure_osrs_terminal_src()
        clk = FakeClock()
        npc = {"index": 13399, "name": "King Narnode Shareen", "in_viewport": True, "is_moving": False,
               "distance": 1, "tile": [2464, 3497, 0], "actions": ["Talk-to"], "clickbox": [240, 160, 20, 30]}
        snap0 = {"tick": 100, "player": {"tile": [2464, 3498, 0]}, "window": {"viewport": [4, 4, 512, 334]},
                 "last_selection": {"ts_ms": 1, "tick": 99}, "dialogue": {"open": False}}
        snap1 = {"tick": 101, "player": {"tile": [2464, 3498, 0]}, "window": {"viewport": [4, 4, 512, 334]},
                 "last_selection": {"ts_ms": 2, "tick": 101, "option": "Talk-to", "target": "King Narnode Shareen"},
                 "dialogue": {"open": True, "kind": "npc", "speaker": "King Narnode Shareen", "text": "Hello."}}
        door_calls = []

        def fake_next_hop(dest):
            door_calls.append(dest)
            if len(door_calls) == 1:
                return {"status": "obstacle", "obstacle": {"id": 1967, "name": "Tree Door", "tile": [2464, 3492, 0], "actions": ["Open"], "clickbox": [200, 150, 20, 30], "in_viewport": True}}
            return {"status": "queue_next_hop"}

        dispatched = []
        res = click_npc.click_npc(
            name="King Narnode Shareen", verb="Talk-to", rpc=FakeRpc([snap0, snap0, snap0, snap1], [{"npcs": [npc]}]),
            runner=lambda steps, **kw: dispatched.append(steps[0]),
            next_hop=fake_next_hop, sleep_fn=clk.sleep, clock_fn=clk.now,
        )
        self.assertTrue(res["ok"], res)
        self.assertGreaterEqual(len(door_calls), 2)
        self.assertEqual(dispatched[0]["box"], [200, 150, 20, 30])

    def test_talk_to_walk_settle_catches_cant_reach_and_allows_chat_only(self):
        # 1. Unreachable NPC behind wall/door: last_selection fires at tick 101, "I can't reach that!" lands at tick 102
        clk = FakeClock()
        npc = {"index": 13399, "name": "King Narnode Shareen", "in_viewport": True, "is_moving": False,
               "distance": 4, "tile": [2464, 3497, 0], "actions": ["Talk-to"], "clickbox": [240, 160, 20, 30]}
        s0 = {"tick": 100, "player": {"tile": [2466, 3488, 0], "dest_remaining": 0}, "window": {"viewport": [4, 4, 512, 334]},
              "last_selection": {"ts_ms": 1, "tick": 99}, "dialogue": {"open": False}, "recent_chat": []}
        s1 = {"tick": 101, "player": {"tile": [2466, 3490, 0], "dest_remaining": 2}, "window": {"viewport": [4, 4, 512, 334]},
              "last_selection": {"ts_ms": 2, "tick": 101, "option": "Talk-to", "target": "King Narnode Shareen"},
              "dialogue": {"open": False}, "recent_chat": []}
        s2 = {"tick": 102, "player": {"tile": [2466, 3491, 0], "dest_remaining": 0}, "window": {"viewport": [4, 4, 512, 334]},
              "last_selection": {"ts_ms": 2, "tick": 101, "option": "Talk-to", "target": "King Narnode Shareen"},
              "dialogue": {"open": False}, "recent_chat": [{"tick": 102, "text": "I can't reach that!"}]}
        res_bad = click_npc.click_npc(
            name="King Narnode Shareen", verb="Talk-to", auto_open=False,
            rpc=FakeRpc([s0, s1, s2], [{"npcs": [npc]}]),
            runner=lambda steps, **kw: None, sleep_fn=clk.sleep, clock_fn=clk.now,
        )
        self.assertFalse(res_bad["ok"])
        self.assertEqual(res_bad["error"], "unreachable_npc")

        # 2. Rare chat-only Talk-to NPC (no dialogue widget, no cant_reach): settles cleanly after 2 stationary ticks -> ok=True
        clk2 = FakeClock()
        c0 = {"tick": 200, "player": {"tile": [3200, 3200, 0], "dest_remaining": 0}, "window": {"viewport": [4, 4, 512, 334]},
              "last_selection": {"ts_ms": 1, "tick": 199}, "dialogue": {"open": False}, "recent_chat": []}
        c1 = {"tick": 201, "player": {"tile": [3200, 3200, 0], "dest_remaining": 0}, "window": {"viewport": [4, 4, 512, 334]},
              "last_selection": {"ts_ms": 2, "tick": 201, "option": "Talk-to", "target": "Town Crier"},
              "dialogue": {"open": False}, "recent_chat": []}
        c2 = {**c1, "tick": 202}
        npc_c = {**npc, "name": "Town Crier", "distance": 1, "tile": [3201, 3200, 0]}
        res_chat = click_npc.click_npc(
            name="Town Crier", verb="Talk-to", auto_open=False,
            rpc=FakeRpc([c0, c1, c2], [{"npcs": [npc_c]}]),
            runner=lambda steps, **kw: None, sleep_fn=clk2.sleep, clock_fn=clk2.now,
        )
        self.assertTrue(res_chat["ok"], res_chat)


if __name__ == "__main__":
    unittest.main()
