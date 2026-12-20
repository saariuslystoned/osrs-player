#!/usr/bin/env python3
"""Unit tests for Roundtable Ship-1 (verified <=16-action bank loadout) & Ship-2 (fast_step door/plane crossing fence)."""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

_TOOLS = Path(__file__).resolve().parent.parent
if str(_TOOLS) not in sys.path:
    sys.path.insert(0, str(_TOOLS))

import fast_step  # noqa: E402


class TestCrossingFence(unittest.TestCase):
    def test_effective_lead_clamps_within_4_tiles_of_door_or_stair(self) -> None:
        pt = (3200, 3200, 0)
        # Same-plane door 4 tiles away -> lead=0
        lead, fenced = fast_step._effective_walk_lead(
            {"next_obstacle": {"kind": "door", "name": "Door", "tile": [3204, 3200, 0]}},
            pt,
            base_lead=5,
        )
        self.assertEqual(lead, 0)
        self.assertTrue(fenced)

        # Plane-changing staircase 3 tiles away -> lead=0
        lead2, fenced2 = fast_step._effective_walk_lead(
            {"next_obstacle": {"kind": "stair", "name": "Staircase", "distance": 3}},
            pt,
            base_lead=5,
        )
        self.assertEqual(lead2, 0)
        self.assertTrue(fenced2)

        # Door 6 tiles away -> normal lookahead preserved
        lead3, fenced3 = fast_step._effective_walk_lead(
            {"next_obstacle": {"kind": "door", "name": "Door", "distance": 6}},
            pt,
            base_lead=5,
        )
        self.assertEqual(lead3, 5)
        self.assertFalse(fenced3)

        # Chest 2 tiles away (non-crossing) -> normal lookahead preserved
        lead4, fenced4 = fast_step._effective_walk_lead(
            {"next_obstacle": {"kind": "object", "name": "Closed chest", "distance": 2}},
            pt,
            base_lead=5,
        )
        self.assertEqual(lead4, 5)
        self.assertFalse(fenced4)

    def test_walk_does_not_early_lead_past_delayed_stair_crossing(self) -> None:
        """Within 4 tiles of a stair, walker must wait until dest_rem==0 (not lead=5)."""
        snaps = [
            {"logged_in": True, "tick": 10, "player": {"world_point": [3200, 3200, 0], "hp": 28, "max_hp": 28, "dest_remaining": 3}, "window": {"canvas_size": [765, 503]}},
            {"logged_in": True, "tick": 11, "player": {"world_point": [3201, 3200, 0], "hp": 28, "max_hp": 28, "dest_remaining": 2}, "window": {"canvas_size": [765, 503]}},
            {"logged_in": True, "tick": 12, "player": {"world_point": [3203, 3200, 0], "hp": 28, "max_hp": 28, "dest_remaining": 0}, "window": {"canvas_size": [765, 503]}},
            {"logged_in": True, "tick": 13, "player": {"world_point": [3203, 3200, 0], "hp": 28, "max_hp": 28, "dest_remaining": 0}, "window": {"canvas_size": [765, 503]}},
        ]
        idx = [0]

        def reader():
            s = snaps[min(idx[0], len(snaps) - 1)]
            idx[0] += 1
            return s

        plan_calls = [0]

        def hop_planner(dest, **kw):
            plan_calls[0] += 1
            if plan_calls[0] == 1:
                return {
                    "status": "queue_next_hop",
                    "dest": [3203, 3200, 1],
                    "next_obstacle": {"kind": "stair", "name": "Staircase", "distance": 3},
                    "projection": {"on_minimap": True, "minimap_point": [640, 80]},
                }
            return {
                "status": "obstacle",
                "dest": [3203, 3200, 1],
                "obstacle": {"kind": "stair", "name": "Staircase", "distance": 1, "in_viewport": True, "click_box": [250, 160, 24, 24]},
            }

        clicks = []
        res = fast_step.run_fast_steps(
            "walk",
            dest="3203,3200,1",
            lead=5,
            max_steps=4,
            reader=reader,
            hop_planner=hop_planner,
            batch_dispatcher=lambda st: clicks.append(st) or {"ok": True},
            sleeper=lambda _: None,
            poll_interval_s=0.05,
        )
        self.assertEqual(res["status"], "obstacle")
        self.assertEqual(res["reason"], "blocked_by_stair")
        # Must NOT have fired a second hop click before reaching dest_rem == 0
        self.assertEqual(len(clicks), 1)
        self.assertEqual(res["history"][0]["stop_reason"], "crossing_fence_stop")


class TestVerifiedBankLoadout(unittest.TestCase):
    def test_deposits_only_unprotected_extras_and_withdraws_exact_delta(self) -> None:
        # Inventory starts with protected Coins, extra Bucket, and 1 Monkfish (wants 4 Monkfish)
        state = {
            "tick": 1,
            "inv": [
                {"id": 995, "name": "Coins", "qty": 500},
                {"id": 1925, "name": "Bucket", "qty": 1},
                {"id": 7946, "name": "Monkfish", "qty": 1},
            ],
        }

        def reader():
            return {"logged_in": True, "tick": state["tick"], "bank": {"open": True}, "inventory": [dict(i) for i in state["inv"]]}

        planned_calls = []

        def fake_bank_planner(bank_state, inv, *, action, item, qty):
            planned_calls.append((action, item, qty))
            return {"status": action, "click_box": [120, 120, 32, 32], "button": "left"}

        def fake_dispatch(tgt, snap):
            state["tick"] += 1
            if "Bucket" in tgt.label:
                state["inv"] = [i for i in state["inv"] if i["name"] != "Bucket"]
            elif "Monkfish" in tgt.label:
                for i in state["inv"]:
                    if i["name"] == "Monkfish":
                        i["qty"] = 4
            return {"ok": True}

        res = fast_step.run_fast_steps(
            "bank",
            loadout="Monkfish:4",
            keep="Coins",
            max_steps=30,  # internally capped at 16
            reader=reader,
            planners={"bank": fake_bank_planner},
            dispatcher=fake_dispatch,
            timeout=0.3,
        )
        self.assertEqual(res["status"], "completed")
        self.assertEqual(res["reason"], "ready_to_leave")
        self.assertEqual(res["retained_protected"], ["Coins"])
        # Never called deposit_all; deposited only Bucket and withdrew missing delta (3) via greedy mode '1' (no X!)
        self.assertEqual(planned_calls, [("deposit", "Bucket", "all"), ("withdraw", "Monkfish", "1")])

    def test_partial_batch_stops_and_reports_remaining_delta_without_replay(self) -> None:
        # Inventory never changes after click -> partial batch must stop and report delta
        snap = {"tick": 1, "bank": {"open": True}, "inventory": [{"name": "Coins", "quantity": 500}, {"name": "Monkfish", "quantity": 1}]}

        calls = [0]

        def fake_bank_planner(bank_state, inv, *, action, item, qty):
            calls[0] += 1
            return {"status": action, "click_box": [120, 120, 32, 32], "button": "left"}

        res = fast_step.run_fast_steps(
            "bank",
            loadout="Monkfish:4",
            keep="Coins",
            reader=lambda: dict(snap),
            planners={"bank": fake_bank_planner},
            dispatcher=lambda tgt, s: {"ok": True},
            timeout=0.05,
        )
        self.assertEqual(res["status"], "escalated")
        self.assertEqual(res["reason"], "partial_loadout_batch")
        self.assertEqual(res["missing_delta"], [{"item": "Monkfish", "qty": 3}])
        self.assertEqual(calls[0], 1)  # Stopped after 1 failed step — zero blind replay!


if __name__ == "__main__":
    unittest.main()
