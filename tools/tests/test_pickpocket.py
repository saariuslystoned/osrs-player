#!/usr/bin/env python3
"""Unit tests for tools/pickpocket.py (Tier-0 deterministic pickpocketing loop)."""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

_TOOLS = Path(__file__).resolve().parent.parent
if str(_TOOLS) not in sys.path:
    sys.path.insert(0, str(_TOOLS))

import pickpocket  # noqa: E402


class FakeClock:
    def __init__(self, start: float = 100.0) -> None:
        self.t = start

    def now(self) -> float:
        return self.t

    def sleep(self, dt: float) -> None:
        self.t += max(0.0, float(dt))


class FakeTickClock:
    def wait_for_safe_window(self, min_remaining_ms: float = 240.0) -> float:
        return 0.0


class FakeRPC:
    def __init__(
        self,
        *,
        players: list[dict],
        inventories: list[dict],
        npcs: list[dict],
        menu_entries: list[dict] | None = None,
    ) -> None:
        self._players = list(players)
        self._invs = list(inventories)
        self._npcs = list(npcs)
        self._menu_entries = menu_entries or []
        self.p_idx = 0
        self.i_idx = 0

    def player(self) -> dict:
        idx = min(self.p_idx, len(self._players) - 1)
        self.p_idx += 1
        return dict(self._players[idx])

    def inventory(self) -> dict:
        idx = min(self.i_idx, len(self._invs) - 1)
        self.i_idx += 1
        return dict(self._invs[idx])

    def entities(self, **kwargs) -> dict:
        return {"viewport": [4, 4, 512, 334], "npcs": list(self._npcs)}

    def menu(self) -> dict:
        return {"open": bool(self._menu_entries), "entries": list(self._menu_entries)}


class TestPickpocket(unittest.TestCase):
    def test_left_click_spam_stops_on_until_item(self) -> None:
        clk = FakeClock()
        steps_log: list[list[dict]] = []

        def run_steps(steps, **kwargs):
            steps_log.append(steps)
            return {"ok": True}

        rpc = FakeRPC(
            players=[
                {"world_point": [3160, 9620, 0], "hp": 28, "max_hp": 28, "thieving_level": 19, "thieving_xp": 4000},
                {"world_point": [3160, 9620, 0], "hp": 28, "max_hp": 28, "thieving_level": 19, "thieving_xp": 4000},
                {"world_point": [3160, 9620, 0], "hp": 28, "max_hp": 28, "thieving_level": 19, "thieving_xp": 4018},
                {"world_point": [3160, 9620, 0], "hp": 28, "max_hp": 28, "thieving_level": 19, "thieving_xp": 4018},
            ],
            inventories=[
                {"items": [{"name": "Monkfish", "slot_box": [560, 220, 32, 32]}]},
                {"items": [{"name": "Monkfish", "slot_box": [560, 220, 32, 32]}, {"name": "Rusty sword", "slot_box": [600, 220, 32, 32]}]},
            ],
            npcs=[
                {"id": 2542, "index": 1, "name": "H.A.M. Guard", "in_viewport": True, "actions": ["Talk-to"], "clickbox": [200, 150, 24, 30], "distance": 1},
                {"id": 2540, "index": 2, "name": "H.A.M. Member", "in_viewport": True, "actions": ["Pickpocket", "Talk-to"], "clickbox": [220, 160, 24, 30], "distance": 2},
            ],
        )
        res = pickpocket.pickpocket_loop(
            name="H.A.M. Member",
            until_item="Rusty sword",
            max_attempts=10,
            rpc=rpc,
            run_steps=run_steps,
            sleep_fn=clk.sleep,
            clock_fn=clk.now,
            tick_clock=FakeTickClock(),
        )
        self.assertTrue(res["ok"])
        self.assertEqual(res["reason"], "until_item_reached")
        self.assertEqual(res["mode"], "left_click_spam")
        self.assertEqual(res["attempts"], 1)
        self.assertEqual(res["successes"], 1)
        self.assertEqual(len(steps_log), 1)
        self.assertNotIn("button", steps_log[0][0])  # left-click

    def test_stun_uses_zero_tick_pouch_and_food(self) -> None:
        clk = FakeClock()
        steps_log: list[list[dict]] = []

        def run_steps(steps, **kwargs):
            steps_log.append(steps)
            return {"ok": True}

        rpc = FakeRPC(
            players=[
                {"world_point": [2655, 3285, 0], "hp": 16, "max_hp": 40, "thieving_level": 55},
                {"world_point": [2655, 3285, 0], "hp": 16, "max_hp": 40, "thieving_level": 55},
                {"world_point": [2655, 3285, 0], "hp": 13, "max_hp": 40, "thieving_level": 55, "graphic": 245},
                {"world_point": [2655, 3285, 0], "hp": 29, "max_hp": 40, "thieving_level": 55},
                {"world_point": [2655, 3285, 0], "hp": 29, "max_hp": 40, "thieving_level": 55},
            ],
            inventories=[
                {
                    "items": [
                        {"name": "Coin pouch", "quantity": 5, "slot_box": [560, 220, 32, 32]},
                        {"name": "Monkfish", "slot_box": [600, 220, 32, 32]},
                    ]
                },
                {
                    "items": [
                        {"name": "Coin pouch", "quantity": 5, "slot_box": [560, 220, 32, 32]},
                        {"name": "Monkfish", "slot_box": [600, 220, 32, 32]},
                    ]
                },
                {"items": []},
            ],
            npcs=[
                {"id": 3297, "index": 7, "name": "Knight of Ardougne", "in_viewport": True, "actions": ["Pickpocket", "Attack"], "clickbox": [250, 170, 24, 34], "distance": 1},
            ],
        )
        res = pickpocket.pickpocket_loop(
            name="Knight of Ardougne",
            max_attempts=1,
            min_hp=12,
            rpc=rpc,
            run_steps=run_steps,
            sleep_fn=clk.sleep,
            clock_fn=clk.now,
            tick_clock=FakeTickClock(),
        )
        self.assertTrue(res["ok"])
        self.assertEqual(res["stuns"], 1)
        self.assertEqual(res["pouches_opened"], 1)
        self.assertEqual(res["food_eaten"], 1)
        self.assertEqual(len(steps_log), 3)  # pickpocket + pouch + food

    def test_right_click_fallback_and_level_error_exclusion(self) -> None:
        clk = FakeClock()
        steps_log: list[list[dict]] = []

        def run_steps(steps, **kwargs):
            steps_log.append(steps)
            return {"ok": True}

        rpc = FakeRPC(
            players=[
                {"world_point": [3160, 9620, 0], "hp": 28, "max_hp": 28, "thieving_level": 19, "chat": []},
                {"world_point": [3160, 9620, 0], "hp": 28, "max_hp": 28, "thieving_level": 19, "chat": []},
                {"world_point": [3160, 9620, 0], "hp": 28, "max_hp": 28, "thieving_level": 19, "chat": [{"text": "You need a Thieving level of 20 to pick this H.A.M. member's pocket."}]},
                {"world_point": [3160, 9620, 0], "hp": 28, "max_hp": 28, "thieving_level": 19, "chat": [{"text": "You need a Thieving level of 20 to pick this H.A.M. member's pocket."}]},
                {"world_point": [3160, 9620, 0], "hp": 28, "max_hp": 28, "thieving_level": 19, "chat": [{"text": "You need a Thieving level of 20 to pick this H.A.M. member's pocket."}]},
            ],
            inventories=[{"items": []}],
            npcs=[
                {"id": 2541, "index": 3, "name": "H.A.M. Member", "in_viewport": True, "actions": ["Talk-to", "Pickpocket"], "clickbox": [220, 160, 24, 30], "distance": 1},
            ],
            menu_entries=[
                {"option": "Pickpocket", "target": "H.A.M. Member", "row_box": [220, 195, 110, 15]},
            ],
        )
        res = pickpocket.pickpocket_loop(
            name="H.A.M. Member",
            max_attempts=5,
            rpc=rpc,
            run_steps=run_steps,
            sleep_fn=clk.sleep,
            clock_fn=clk.now,
            tick_clock=FakeTickClock(),
        )
        # First attempt excludes id 2541 due to Lv 20 error, second loop sees no remaining pickpocket NPC!
        self.assertFalse(res["ok"])
        self.assertEqual(res["reason"], "no_pickpocket_npc_in_viewport")
        self.assertEqual(res["mode"], "right_click_fallback")

    def test_kickout_teleport_stops_cleanly(self) -> None:
        clk = FakeClock()
        rpc = FakeRPC(
            players=[
                {"world_point": [3160, 9620, 0], "hp": 28, "max_hp": 28, "thieving_level": 19},
                {"world_point": [3185, 3240, 0], "hp": 26, "max_hp": 28, "thieving_level": 19},
            ],
            inventories=[{"items": []}],
            npcs=[],
        )
        res = pickpocket.pickpocket_loop(
            name="H.A.M. Member",
            max_attempts=5,
            rpc=rpc,
            run_steps=lambda s, **k: {"ok": True},
            sleep_fn=clk.sleep,
            clock_fn=clk.now,
            tick_clock=FakeTickClock(),
        )
        self.assertFalse(res["ok"])
        self.assertEqual(res["reason"], "teleported_or_kicked_out")

    def test_default_rpc_uses_cua_backend_rpc_http_client(self) -> None:
        from unittest import mock

        clk = FakeClock()
        fake_rpc = FakeRPC(
            players=[{"world_point": [3220, 3220, 0], "hp": 33, "max_hp": 33, "thieving_level": 27}],
            inventories=[{"items": []}],
            npcs=[],
        )
        with mock.patch.object(pickpocket.cua_backend, "RpcHttpClient", return_value=fake_rpc) as ctor:
            res = pickpocket.pickpocket_loop(
                name="Warrior woman",
                max_attempts=1,
                rpc=None,
                run_steps=lambda s, **k: {"ok": True},
                sleep_fn=clk.sleep,
                clock_fn=clk.now,
                tick_clock=FakeTickClock(),
            )
        ctor.assert_called_once_with()
        self.assertEqual(res["reason"], "no_pickpocket_npc_in_viewport")

    def test_real_tick_clock_constructs_and_gates_without_type_error(self) -> None:
        clk = FakeClock()
        steps_log: list[list[dict]] = []

        rpc = FakeRPC(
            players=[
                {"tick": 100, "world_point": [3160, 9620, 0], "hp": 28, "max_hp": 28, "thieving_level": 19, "thieving_xp": 4000},
                {"tick": 100, "world_point": [3160, 9620, 0], "hp": 28, "max_hp": 28, "thieving_level": 19, "thieving_xp": 4000},
                {"tick": 101, "world_point": [3160, 9620, 0], "hp": 28, "max_hp": 28, "thieving_level": 19, "thieving_xp": 4018},
            ],
            inventories=[
                {"items": [{"name": "Monkfish", "slot_box": [560, 220, 32, 32]}]},
                {"items": [{"name": "Monkfish", "slot_box": [560, 220, 32, 32]}, {"name": "Rusty sword", "slot_box": [600, 220, 32, 32]}]},
            ],
            npcs=[
                {"id": 2540, "index": 2, "name": "H.A.M. Member", "in_viewport": True, "actions": ["Pickpocket", "Talk-to"], "clickbox": [220, 160, 24, 30], "distance": 2},
            ],
        )
        # Passing tick_clock=None exercises the real TickClock() constructor & wait_phase_gate()!
        res = pickpocket.pickpocket_loop(
            name="H.A.M. Member",
            until_item="Rusty sword",
            max_attempts=3,
            rpc=rpc,
            run_steps=lambda s, **k: (steps_log.append(s) or {"ok": True}),
            sleep_fn=clk.sleep,
            clock_fn=clk.now,
            tick_clock=None,
        )
        self.assertTrue(res["ok"])
        self.assertEqual(res["reason"], "until_item_reached")
        self.assertEqual(len(steps_log), 1)

        # Verify RpcHttpClient exposes the exact methods pickpocket & combat_t0 invoke.
        cli = pickpocket.cua_backend.RpcHttpClient()
        for attr in ("player", "inventory", "entities", "project", "menu"):
            self.assertTrue(callable(getattr(cli, attr, None)), f"RpcHttpClient missing {attr}()")


if __name__ == "__main__":
    unittest.main()
