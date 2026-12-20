from __future__ import annotations

import unittest

from tools.door_guard import clear_blocking_doors_to_tile
from tools.fast_step import _run_walk_steps


def door(tile, box=(10, 10, 20, 30), name="Door"):
    return {"id": tile[0], "name": name, "tile": list(tile), "actions": ["Open"], "clickbox": list(box), "in_viewport": True}


class PolicyCDoorTests(unittest.TestCase):
    def run_guard(self, plans, *, chats=None, dialogues=None):
        calls, idx = [], [0]
        chats = chats or [{} for _ in range(max(2, len(plans) + 1))]
        dialogues = dialogues or [{} for _ in range(max(2, len(plans) + 1))]
        if len(chats) < len(plans) + 1:
            chats = chats + [{}] * (len(plans) + 1 - len(chats))
        if len(dialogues) < len(plans) + 1:
            dialogues = dialogues + [{}] * (len(plans) + 1 - len(dialogues))

        def planner(_dest):
            result = plans[min(idx[0], len(plans) - 1)]
            idx[0] += 1
            return result

        def reader():
            n = min(len(calls), len(chats) - 1)
            return {"recent_chat": chats[n].get("recent_chat", []), "dialogue": dialogues[n]}

        return clear_blocking_doors_to_tile(
            [3200, 3200, 0], next_hop=planner, reader=reader,
            click=lambda box, snap: calls.append(box), sleeper=lambda _: None,
        ), calls

    def test_clear_path_clicks_target_directly(self):
        result, calls = self.run_guard([{"status": "queue_next_hop"}])
        self.assertEqual(result["status"], "clear_or_counter")
        self.assertEqual(calls, [])

    def test_counter_is_not_misclassified_as_door(self):
        result, calls = self.run_guard([{"status": "obstacle", "obstacle": {"name": "Bank counter", "actions": ["Bank"]}}])
        self.assertEqual(result["status"], "clear_or_counter")
        self.assertEqual(calls, [])

    def test_one_door_is_opened_before_target(self):
        d = door((3199, 3200, 0))
        result, calls = self.run_guard([
            {"status": "obstacle", "obstacle": d, "blocking_doors": [d]},
            {"status": "queue_next_hop"},
        ])
        self.assertEqual(result["status"], "clear_or_counter")
        self.assertEqual(result["doors_opened"], 1)
        self.assertEqual(len(calls), 1)

    def test_two_consecutive_doors_are_opened(self):
        d1, d2 = door((3199, 3200, 0)), door((3198, 3200, 0))
        result, calls = self.run_guard([
            {"status": "obstacle", "obstacle": d1},
            {"status": "obstacle", "obstacle": d2},
            {"status": "queue_next_hop"},
        ])
        self.assertEqual(result["status"], "clear_or_counter")
        self.assertEqual(result["doors_opened"], 2)
        self.assertEqual(len(calls), 2)

    def test_locked_chat_and_dialogue_bail_without_retry_loop(self):
        d = door((3199, 3200, 0))
        result, calls = self.run_guard(
            [{"status": "obstacle", "obstacle": d}],
            chats=[{}, {"recent_chat": [{"text": "The door is locked."}]}],
        )
        self.assertEqual(result["status"], "door_locked_or_dialogue")
        self.assertEqual(len(calls), 1)

        result, calls = self.run_guard(
            [{"status": "obstacle", "obstacle": d}],
            dialogues=[{}, {"open": True}],
        )
        self.assertEqual(result["status"], "door_locked_or_dialogue")
        self.assertEqual(len(calls), 1)

    def test_same_door_after_one_click_bails(self):
        d = door((3199, 3200, 0))
        result, calls = self.run_guard([
            {"status": "obstacle", "obstacle": d},
            {"status": "obstacle", "obstacle": d},
        ])
        self.assertEqual(result["status"], "door_locked_or_dialogue")
        self.assertEqual(len(calls), 1)


class DeadMinimapClickTests(unittest.TestCase):
    def test_dead_minimap_click_is_not_repeated(self):
        snap = {
            "logged_in": True, "tick": 1,
            "player": {"tile": [3200, 3200, 0], "destination": None, "dest_remaining": None},
            "window": {"canvas_size": [765, 503]},
        }
        plans = [{
            "status": "queue_next_hop", "dest": [3210, 3200, 0],
            "waypoint": [3205, 3200, 0],
            "projection": {"on_minimap": True, "minimap_point": [600, 100]},
            "blocking_doors": [],
        }]
        clicks = []
        out = _run_walk_steps(
            max_steps=3, dry_run=False, reader=lambda: snap,
            dispatcher=lambda target, before: clicks.append(target.canvas_box),
            batch_dispatcher=None, t0=0.0,
            opts={"dest": "3210,3200,0", "hop_planner": lambda *_a, **_k: plans[0],
                  "clock": lambda: 10.0, "sleeper": lambda _: None, "time_budget_s": 22},
        )
        self.assertEqual(out["status"], "minimap_click_unwalkable")
        self.assertEqual(clicks, [(598, 98, 4, 4)])


if __name__ == "__main__":
    unittest.main()
