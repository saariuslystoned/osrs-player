#!/usr/bin/env python3
"""Unit tests for A1 (0ms open-only compact dialogue attach) & P2+ (click_npc walk-in-progress grace + inv_delta + Dismiss)."""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

_TOOLS = Path(__file__).resolve().parent.parent
if str(_TOOLS) not in sys.path:
    sys.path.insert(0, str(_TOOLS))

import click_npc  # noqa: E402


class FakeClock:
    def __init__(self, start: float = 100.0) -> None:
        self.t = start

    def now(self) -> float:
        return self.t

    def sleep(self, dt: float) -> None:
        self.t += max(0.0, float(dt))


class FakeRpc:
    def __init__(self, snapshots: list[dict], entities_seq: list[dict]) -> None:
        self._snaps = list(snapshots)
        self._ents = list(entities_seq)
        self.s_idx = 0
        self.e_idx = 0

    def snapshot(self) -> dict:
        s = self._snaps[min(self.s_idx, len(self._snaps) - 1)]
        self.s_idx += 1
        return dict(s)

    def entities(self, **kwargs) -> dict:
        e = self._ents[min(self.e_idx, len(self._ents) - 1)]
        self.e_idx += 1
        return dict(e)

    def menu(self) -> dict:
        return {"open": False, "entries": []}


class TestA1AndP2Plus(unittest.TestCase):
    def test_compact_dialogue_only_when_open_and_bounded(self) -> None:
        self.assertIsNone(click_npc.compact_dialogue_if_open({"tick": 1, "dialogue": {"open": False}}))
        long_txt = "A" * 300
        res = click_npc.compact_dialogue_if_open({
            "tick": 42,
            "dialogue": {"open": True, "speaker": "<b>Shantay</b>", "text": long_txt, "options": [{"text": "Yes"}, "No"]},
        })
        self.assertIsNotNone(res)
        assert res is not None
        self.assertEqual(res["speaker"], "Shantay")
        self.assertEqual(len(res["text"]), 180)
        self.assertEqual(res["options"], ["Yes", "No"])
        self.assertEqual(res["tick"], 42)

    def test_walk_in_progress_suppresses_retry_and_attaches_dialogue(self) -> None:
        """NPC 8 tiles away takes ~2.5s to reach (>1.20s): must NOT double-click, verifies on arrival, attaches dialogue."""
        clk = FakeClock()
        # Generate moving snapshots for ~2.0s (40 polls * 0.05s), then dialogue opens!
        snaps = [
            {"tick": 10, "window": {"viewport": [4, 4, 512, 334]}, "player": {"tile": [3200, 3200, 0], "is_running": True, "dest_remaining": 0}, "dialogue": {"open": False}},
        ]
        # 36 polls moving toward NPC (1.8s elapsed > 1.20s base deadline!)
        for i in range(1, 37):
            snaps.append({
                "tick": 10 + i // 10,
                "window": {"viewport": [4, 4, 512, 334]},
                "player": {"tile": [3200 + i // 6, 3200, 0], "is_running": True, "dest_remaining": max(1, 8 - i // 6)},
                "dialogue": {"open": False},
            })
        # Arrival: dialogue opens
        snaps.append({
            "tick": 15,
            "window": {"viewport": [4, 4, 512, 334]},
            "player": {"tile": [3207, 3200, 0], "is_running": True, "dest_remaining": 0},
            "dialogue": {"open": True, "speaker": "Elena", "text": "Hello adventurer!", "options": ["Continue"]},
        })
        ent = {
            "npcs": [{
                "index": 77, "name": "Elena", "in_viewport": True, "is_moving": False,
                "distance": 8, "actions": ["Talk-to"], "clickbox": [240, 160, 24, 30], "tile": [3208, 3200, 0],
            }]
        }
        clicks = []
        res = click_npc.click_npc(
            name="Elena",
            verb="Talk-to",
            rpc=FakeRpc(snaps, [ent]),
            runner=lambda st, **kw: clicks.append(st) or {"ok": True},
            sleep_fn=clk.sleep,
            clock_fn=clk.now,
            auto_open=False,
            no_edge_center=True,
        )
        self.assertTrue(res["ok"])
        self.assertEqual(res["attempts"], 1)
        self.assertEqual(len(clicks), 1)  # Zero double-click!
        self.assertEqual(res["verified_by"], "dialogue_open")
        self.assertEqual(res["dialogue"]["speaker"], "Elena")

    def test_buy_pass_verifies_via_inv_delta_and_dismiss_via_exact_index(self) -> None:
        before = {"inventory": [{"id": 995, "qty": 100}]}
        after = {"inventory": [{"id": 995, "qty": 95}, {"id": 1854, "qty": 1}]}
        self.assertEqual(click_npc._verified_reason(before, after, "Buy-pass", "Shantay"), "inv_delta")

        # Dismiss requires exact npc_index gone
        still_there = {"npcs": [{"index": 55, "name": "Genie"}]}
        gone = {"npcs": [{"index": 99, "name": "Other"}]}
        self.assertIsNone(click_npc._verified_reason({}, {}, "Dismiss", "Genie", npc_index=55, entities_after=still_there))
        self.assertEqual(click_npc._verified_reason({}, {}, "Dismiss", "Genie", npc_index=55, entities_after=gone), "npc_dismissed")


if __name__ == "__main__":
    unittest.main()
