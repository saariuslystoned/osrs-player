"""Offline unit tests for tools.fast_step (Tier-0 deterministic + Tier-1 Judge escalation)."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from tools.decision_judge import DecisionJudge
from tools.fast_step import _walk_safety_interrupt, choose_walk_surface, run_fast_steps


def _base_snap(tick: int = 3000) -> dict:
    return {
        "logged_in": True,
        "stale_ms": 15,
        "tick": tick,
        "window": {"stretched": False, "canvas_size": [765, 503], "window_bounds": [333, 33, 1038, 531], "canvas_origin_in_window": [0, 28]},
        "player": {"x": 3163, "y": 3487, "plane": 0},
        "inventory": [{"id": 995, "qty": 1_850_000}],
        "ge": {"open": True, "mode": "overview", "setup": {}, "slots": []},
        "bank": {"open": False},
        "dialogue": {"open": False, "kind": "closed", "dialogue_hash": None},
        "menu": {"open": False},
        "recent_chat": [],
        "last_selection": None,
    }


class FastStepTests(unittest.TestCase):
    def test_policy_c_prefers_minimap_beyond_six_tiles(self) -> None:
        hop = {
            "remaining_tiles_to_goal": 2,
            "projection": {
                "in_viewport": True, "canvas_point": [200, 150],
                "minimap_point": [642, 82], "viewport": [4, 4, 512, 334],
            },
        }
        self.assertEqual(choose_walk_surface(hop, arrive=0, dist_to_wp=7), "minimap")

    def test_policy_c_exact_tile_uses_canvas_and_context_menu_when_occluded(self) -> None:
        hop = {
            "remaining_tiles_to_goal": 0,
            "projection": {
                "in_viewport": True, "canvas_point": [200, 150],
                "minimap_point": [642, 82], "viewport": [4, 4, 512, 334],
            },
        }
        self.assertEqual(choose_walk_surface(hop, arrive=0, dist_to_wp=2), "canvas_left")
        hop["menu"] = {"entries": [{"option": "Attack", "row_box": [1, 1, 20, 15]}]}
        self.assertEqual(choose_walk_surface(hop, arrive=0, dist_to_wp=2), "canvas_walk_here")
        hop.pop("menu")
        self.assertEqual(
            choose_walk_surface(
                hop, arrive=0, dist_to_wp=2,
                entities=[{"kind": "npc", "clickbox": [190, 140, 25, 25], "actions": ["Talk-to"]}],
            ),
            "canvas_walk_here",
        )

    def test_policy_c_switches_to_canvas_after_stalled_minimap_click(self) -> None:
        hop = {
            "remaining_tiles_to_goal": 6,
            "projection": {
                "in_viewport": True, "canvas_point": [200, 150],
                "minimap_point": [642, 82], "viewport": [4, 4, 512, 334],
            },
        }
        self.assertEqual(choose_walk_surface(hop, arrive=3, dist_to_wp=5, minimap_stalled=True), "canvas_left")

    def test_policy_c_falls_back_when_canvas_projection_is_unusable(self) -> None:
        for projection in (
            {"in_viewport": False, "canvas_point": [200, 150], "minimap_point": [642, 82]},
            {"in_viewport": True, "canvas_point": [700, 450], "minimap_point": [642, 82],
             "viewport": [4, 4, 512, 334]},
        ):
            self.assertEqual(
                choose_walk_surface({"remaining_tiles_to_goal": 0, "projection": projection},
                                    arrive=0, dist_to_wp=2),
                "minimap",
            )

    def test_tier0_dialogue_runs_without_judge_until_done(self) -> None:
        snaps = [
            {**_base_snap(3000), "dialogue": {"open": True, "kind": "continue", "dialogue_hash": "d1", "continue_box": [200, 400, 80, 20]}},
            {**_base_snap(3001), "dialogue": {"open": True, "kind": "continue", "dialogue_hash": "d2", "continue_box": [200, 400, 80, 20]}},
            {**_base_snap(3002), "dialogue": {"open": False, "kind": "closed", "dialogue_hash": None}},
        ]
        idx = [0]

        def reader():
            return snaps[min(idx[0], len(snaps) - 1)]

        def dispatcher(tgt, before):
            idx[0] += 1
            return {"backend": "cua", "clicked": tgt.label}

        judge = DecisionJudge(provider="openai", http_post=lambda *a: (_ for _ in ()).throw(AssertionError("no judge")), env={"OPENAI_API_KEY": "sk-x"})
        out = run_fast_steps("dialogue", max_steps=5, judge=judge, reader=reader, dispatcher=dispatcher)
        self.assertEqual(out["status"], "completed")
        self.assertEqual(out["steps_executed"], 2)
        self.assertEqual(out["judge_calls"], 0)

    def test_ambiguous_dialogue_invokes_judge_and_abstains_cleanly(self) -> None:
        snap = {
            **_base_snap(3010),
            "dialogue": {
                "open": True,
                "kind": "options",
                "dialogue_hash": "opt1",
                "speaker": "Duke Horacio",
                "options": [{"key": 1, "text": "Ask about quest"}, {"key": 2, "text": "Goodbye"}],
            },
        }

        def fake_abstain(url, headers, body, timeout_s):
            return 200, json.dumps({
                "model": "gpt-6-luna",
                "answers": [{
                    "name": "dialogue_choice",
                    "type": "choice",
                    "choice": "abstain",
                    "confidence": 0.91,
                    "probabilities": {"opt_1": 0.05, "opt_2": 0.04, "abstain": 0.91},
                }],
            }).encode("utf-8")

        with tempfile.TemporaryDirectory() as td:
            cal = Path(td) / "cal.jsonl"
            judge = DecisionJudge(provider="openai", http_post=fake_abstain, env={"OPENAI_API_KEY": "sk-x"}, calibration_log=cal)
            out = run_fast_steps("dialogue", max_steps=4, judge=judge, reader=lambda: snap)
            self.assertEqual(out["status"], "escalated")
            self.assertEqual(out["reason"], "judge_abstained")
            self.assertEqual(out["judge_calls"], 1)
            self.assertTrue(cal.is_file())
            self.assertEqual(cal.stat().st_mode & 0o777, 0o600)

    def test_ge_confirm_high_stakes_guard_blocks_mismatch(self) -> None:
        snap = {
            **_base_snap(3020),
            "ge": {
                "open": True,
                "mode": "offer_setup",
                "setup": {"active": True, "offer_type": "buy", "selected_item_id": 20220, "offer_qty": 1, "offer_price": 99999, "confirm_box": [184, 268, 152, 40]},
                "slots": [],
            },
        }
        planners = {
            "ge": lambda *a, **kw: {"status": "confirm", "click_box": [184, 268, 152, 40], "recommended_wait": ["ge_slot_changed"]},
        }
        out = run_fast_steps("ge", action="buy", price=3500, qty=1, planners=planners, reader=lambda: snap, judge=None)
        self.assertEqual(out["status"], "escalated")
        self.assertIn("price_mismatch", out["reason"])

    def test_stuck_score_escalates_cleanly(self) -> None:
        snap = _base_snap(3030)
        planners = {
            "modal": lambda *a, **kw: {"status": "click_play", "click_box": [300, 300, 50, 20], "recommended_wait": ["tick_advance"]},
        }

        def fake_retry(url, headers, body, timeout_s):
            return 200, json.dumps({
                "model": "gpt-6-luna",
                "answers": [
                    {"name": "action_succeeded", "type": "predicate", "probability": 0.05},
                    {"name": "next_action", "type": "choice", "choice": "retry_exact_box", "confidence": 0.90,
                     "probabilities": {"continue_plan": 0.02, "retry_exact_box": 0.90, "reobserve_state": 0.05, "abstain": 0.03}},
                ],
            }).encode("utf-8")

        judge = DecisionJudge(provider="openai", http_post=fake_retry, env={"OPENAI_API_KEY": "sk-x"})
        out = run_fast_steps("modal", max_steps=5, timeout=0.05, planners=planners, reader=lambda: snap, dispatcher=lambda t, b: {"ok": True}, judge=judge)
        self.assertEqual(out["status"], "escalated")
        self.assertGreaterEqual(out["stuck_score"], 2.5)

    def test_closed_modal_with_zero_steps_returns_not_open_not_completed(self) -> None:
        snap = _base_snap(3040)
        planners = {"poh": lambda *a, **kw: {"status": "closed", "mode": "closed", "click_box": None}}
        out = run_fast_steps("poh", max_steps=2, planners=planners, reader=lambda: snap, judge=None)
        self.assertEqual(out["status"], "not_open")
        self.assertEqual(out["reason"], "closed")
        self.assertEqual(out["steps_executed"], 0)

    def test_bank_withdraw_auto_selects_menu_row_on_single_mouse_button(self) -> None:
        s0 = {**_base_snap(3050), "bank": {"open": True}, "inventory": [], "menu": {"open": False, "entries": []}}
        s_menu = {
            **_base_snap(3051),
            "bank": {"open": True},
            "inventory": [],
            "menu": {
                "open": True,
                "entries": [
                    {"option": "Cancel", "target": "", "row_box": [7, 413, 264, 15]},
                    {"option": "Withdraw-1", "target": "Games necklace(8)", "row_box": [7, 263, 264, 15]},
                    {"option": "Withdraw-5", "target": "Games necklace(8)", "row_box": [7, 278, 264, 15]},
                ],
            },
        }
        s_done = {
            **_base_snap(3052),
            "bank": {"open": True},
            "inventory": [{"id": 3853, "qty": 1}],
            "menu": {"open": False, "entries": []},
        }
        state_idx = [0]
        seq = [s0, s_menu, s_done]
        clicks = []

        def reader():
            return seq[min(state_idx[0], len(seq) - 1)]

        def dispatcher(tgt, before):
            clicks.append((tgt.label, tgt.canvas_box))
            state_idx[0] += 1
            return {"backend": "cua"}

        planners = {
            "bank": lambda *a, **kw: {
                "status": "withdraw_item",
                "item_name": "Games necklace(8)",
                "qty": "1",
                "click_box": [121, 227, 36, 32],
                "recommended_wait": ["inv_delta"],
            }
        }
        out = run_fast_steps("bank", max_steps=1, timeout=0.05, action="withdraw", item="Games necklace(8)", qty="1",
                             planners=planners, reader=reader, dispatcher=dispatcher, judge=None)
        self.assertEqual(out["status"], "step_limit_reached")
        self.assertEqual(clicks, [("bank:withdraw_item", (121, 227, 36, 32)), ("bank:menu_withdraw", (7, 263, 264, 15))])
        self.assertTrue(out["history"][-1]["verified"])
        self.assertEqual(out["history"][-1]["status"], "menu_withdraw")

    def test_bank_withdraw_uses_already_open_menu_and_cancels_stale_wrong_menu(self) -> None:
        # Case A: desired item's menu is already open -> clicks matching Withdraw-1 directly
        s_open = {
            **_base_snap(3060),
            "bank": {"open": True},
            "inventory": [],
            "menu": {
                "open": True,
                "entries": [
                    {"option": "Cancel", "target": "", "row_box": [327, 413, 201, 15]},
                    {"option": "Withdraw-1", "target": "Monkfish", "row_box": [327, 263, 201, 15]},
                ],
            },
        }
        s_done = {**_base_snap(3061), "bank": {"open": True}, "inventory": [{"id": 7946, "qty": 1}], "menu": {"open": False, "entries": []}}
        idx = [0]
        seq = [s_open, s_done]
        clicks = []
        planners = {
            "bank": lambda *a, **kw: {"status": "withdraw_item", "item_name": "Monkfish", "qty": "1", "click_box": [409, 227, 36, 32], "recommended_wait": ["inv_delta"]}
        }
        out = run_fast_steps(
            "bank",
            max_steps=1,
            timeout=0.05,
            action="withdraw",
            item="Monkfish",
            qty="1",
            planners=planners,
            reader=lambda: seq[min(idx[0], len(seq) - 1)],
            dispatcher=lambda tgt, b: clicks.append((tgt.label, tgt.canvas_box)) or idx.__setitem__(0, idx[0] + 1) or {"ok": True},
            judge=None,
        )
        self.assertEqual(out["status"], "step_limit_reached")
        self.assertEqual(clicks, [("bank:menu_withdraw", (327, 263, 201, 15))])
        self.assertTrue(out["history"][0]["verified"])

        # Case B: stale Black bead menu is open -> cancels it before clicking Monkfish
        s_stale = {
            **_base_snap(3070),
            "bank": {"open": True},
            "inventory": [],
            "menu": {
                "open": True,
                "entries": [
                    {"option": "Cancel", "target": "", "row_box": [322, 440, 211, 15]},
                    {"option": "Withdraw-1", "target": "Black bead", "row_box": [322, 290, 211, 15]},
                ],
            },
        }
        s_clear = {**_base_snap(3071), "bank": {"open": True}, "inventory": [], "menu": {"open": False, "entries": []}}
        s_done2 = {**_base_snap(3072), "bank": {"open": True}, "inventory": [{"id": 7946, "qty": 1}], "menu": {"open": False, "entries": []}}
        seq2 = [s_stale, s_clear, s_done2]
        idx2 = [0]
        clicks2 = []
        out2 = run_fast_steps(
            "bank",
            max_steps=1,
            timeout=0.05,
            action="withdraw",
            item="Monkfish",
            qty="1",
            planners=planners,
            reader=lambda: seq2[min(idx2[0], len(seq2) - 1)],
            dispatcher=lambda tgt, b: clicks2.append((tgt.label, tgt.canvas_box)) or idx2.__setitem__(0, idx2[0] + 1) or {"ok": True},
            judge=None,
        )
        self.assertEqual(out2["status"], "step_limit_reached")
        self.assertEqual(clicks2, [("bank:menu_cancel", (322, 440, 211, 15)), ("bank:withdraw_item", (409, 227, 36, 32))])
        self.assertTrue(out2["history"][-1]["verified"])

    def test_walk_continuous_lookahead_multi_hop_arrives_while_moving(self) -> None:
        now = [0.0]

        def make_walk_snap(tick, x, y, *, dest_rem=None, idle_ticks=0, hp=11, max_hp=11, prayer=40, inv=None):
            return {
                **_base_snap(tick),
                "player": {
                    "tile": [x, y, 0],
                    "hp": hp,
                    "max_hp": max_hp,
                    "prayer": prayer,
                    "max_prayer": 43,
                    "dest_remaining": dest_rem,
                    "idle_ticks": idle_ticks,
                    "is_idle": idle_ticks > 0,
                },
                "inventory": list(inv or []),
            }

        # Hop 1: start (3200, 3200) -> poll 1 moving (dest_rem=8) -> poll 2 lead reached (dest_rem=4)
        # Hop 2: at (3210, 3200) -> poll 1 arrives at (3220, 3200)
        snaps = [
            make_walk_snap(100, 3200, 3200, dest_rem=0, idle_ticks=1),
            make_walk_snap(101, 3205, 3200, dest_rem=8, idle_ticks=0),
            make_walk_snap(103, 3210, 3200, dest_rem=4, idle_ticks=0),
            make_walk_snap(103, 3210, 3200, dest_rem=4, idle_ticks=0),
            make_walk_snap(106, 3220, 3200, dest_rem=0, idle_ticks=0),
        ]
        idx = [0]
        dispatched = []

        def reader():
            s = snaps[min(idx[0], len(snaps) - 1)]
            idx[0] += 1
            return s

        def hop_planner(dest, **kw):
            x = snaps[max(0, min(idx[0] - 1, len(snaps) - 1))]["player"]["tile"][0]
            return {
                "status": "queue_next_hop",
                "player_tile": [x, 3200, 0],
                "dest": [3220, 3200, 0],
                "waypoint": [min(3220, x + 12), 3200, 0],
                "remaining_tiles_to_goal": 3220 - x,
                "projection": {"on_minimap": True, "minimap_point": [642, 82], "in_viewport": False},
            }

        out = run_fast_steps(
            "walk",
            dest="3220,3200,0",
            hop=14,
            lead=5,
            arrive=3,
            max_steps=10,
            reader=reader,
            hop_planner=hop_planner,
            batch_dispatcher=lambda st: dispatched.append(st) or {"backend": "cua"},
            clock=lambda: now[0],
            sleeper=lambda dt: now.__setitem__(0, now[0] + dt),
        )
        self.assertEqual(out["status"], "completed")
        self.assertEqual(out["reason"], "arrived")
        self.assertEqual(out["hops_executed"], 2)
        self.assertEqual(len(dispatched), 2)
        self.assertEqual(dispatched[0], [{"action": "click_box", "box": [640, 80, 4, 4]}])
        self.assertGreaterEqual(out["moving_ratio"], 0.9)

    def test_walk_halts_cleanly_on_obstacle_safety_interrupt_and_stuck(self) -> None:
        now = [0.0]

        # 1. Obstacle halt returns enriched clickbox from hull_points with zero clicks.
        clicks = []
        s_door = {
            **_base_snap(200),
            "player": {"tile": [2520, 3496, 0], "hp": 11, "max_hp": 11, "prayer": 40, "max_prayer": 43},
        }
        out_obs = run_fast_steps(
            "walk",
            dest="2525,3496,0",
            reader=lambda: s_door,
            hop_planner=lambda d, **kw: {
                "status": "obstacle",
                "player_tile": [2520, 3496, 0],
                "dest": [2525, 3496, 0],
                "obstacle": {
                    "kind": "door",
                    "action": "Open",
                    "id": 1560,
                    "name": "Gate",
                    "tile": [2521, 3496, 0],
                    "hull_points": [[200, 180], [220, 180], [220, 200], [200, 200]],
                },
            },
            batch_dispatcher=lambda st: clicks.append(st) or {},
        )
        self.assertEqual(out_obs["status"], "obstacle")
        self.assertEqual(out_obs["obstacle"]["id"], 1560)
        self.assertEqual(out_obs["obstacle"]["clickbox"], [208, 188, 4, 4])
        self.assertEqual(clicks, [])

        # 2. Safety interrupt fires immediately on low prayer with 0 doses in dungeon (y >= 6400).
        s_danger = {
            **_base_snap(210),
            "player": {"tile": [2575, 9865, 0], "hp": 11, "max_hp": 11, "prayer": 8, "max_prayer": 43},
            "inventory": [],
        }
        out_safe = run_fast_steps(
            "walk",
            dest="2590,9865,0",
            reader=lambda: s_danger,
            hop_planner=lambda d, **kw: (_ for _ in ()).throw(AssertionError("must abort before hopping")),
        )
        self.assertEqual(out_safe["status"], "safety_interrupt")
        self.assertIn("0_doses_dungeon", out_safe["reason"])

        # 2b. Proportional HP threshold: 30/36 HP is safe (old max_hp-3=33 false-interrupted!),
        # while 12/36 HP triggers unless allow_low_hp/kite is enabled.
        s_30hp = {
            **_base_snap(211),
            "player": {"tile": [2514, 3617, 0], "hp": 30, "max_hp": 36, "prayer": 40, "max_prayer": 43},
        }
        self.assertIsNone(_walk_safety_interrupt(s_30hp))

        s_12hp = {
            **_base_snap(212),
            "player": {"tile": [2519, 4635, 0], "hp": 12, "max_hp": 36, "prayer": 33, "max_prayer": 43},
        }
        self.assertEqual(_walk_safety_interrupt(s_12hp), "safety_low_hp_12_le_13")
        self.assertIsNone(_walk_safety_interrupt(s_12hp, allow_low_hp=True))

        # 3. Stuck abort after 2 consecutive hops with zero distance reduction (canvas hop blocked by wall).
        tick = [300]

        def stuck_reader():
            tick[0] += 1
            return {
                **_base_snap(tick[0]),
                "player": {"tile": [3200, 3200, 0], "hp": 11, "max_hp": 11, "prayer": 40, "max_prayer": 43, "dest_remaining": None, "idle_ticks": 3},
            }

        out_stuck = run_fast_steps(
            "walk",
            dest="3230,3200,0",
            reader=stuck_reader,
            hop_planner=lambda d, **kw: {
                "status": "queue_next_hop",
                "player_tile": [3200, 3200, 0],
                "dest": [3230, 3200, 0],
                "waypoint": [3204, 3200, 0],
                "remaining_tiles_to_goal": 30,
                "projection": {"on_minimap": True, "minimap_point": [642, 82], "in_viewport": True, "canvas_point": [340, 220]},
            },
            entities_reader=lambda: [{"id": 1560, "name": "Wall", "tile": [3201, 3200, 0]}],
            batch_dispatcher=lambda st: {"backend": "cua"},
            clock=lambda: now[0],
            sleeper=lambda dt: now.__setitem__(0, now[0] + dt),
        )
        self.assertEqual(out_stuck["status"], "stuck")
        self.assertEqual(out_stuck["hops_executed"], 2)
        self.assertEqual(len(out_stuck["nearby_objects"]), 1)

    def test_walk_from_standstill_waits_for_post_click_tick_before_idle_stopped(self) -> None:
        # Regression: when starting a walk from standstill (idle_ticks >= 2), CUA dispatch crosses a tick
        # boundary so polls==1 sees tick != before_tick while OSRS has not yet processed the click.
        # fast_step must wait for a post-click tick before checking idle_stopped / dead_minimap_click.
        now = [0.0]
        snaps = iter([
            # Pre-hop read (before click)
            {**_base_snap(100), "player": {"tile": [3087, 3496, 0], "hp": 30, "max_hp": 30, "prayer": 40, "max_prayer": 43, "dest_remaining": None, "idle_ticks": 8}},
            # polls=1 (0ms after click): tick crossed during CUA motion, OSRS hasn't processed walk yet
            {**_base_snap(101), "player": {"tile": [3087, 3496, 0], "hp": 30, "max_hp": 30, "prayer": 40, "max_prayer": 43, "dest_remaining": None, "idle_ticks": 9}},
            # polls=2 (250ms after click): same post-click tick
            {**_base_snap(101), "player": {"tile": [3087, 3496, 0], "hp": 30, "max_hp": 30, "prayer": 40, "max_prayer": 43, "dest_remaining": None, "idle_ticks": 9}},
            # polls=3 (500ms after click): OSRS processes click on tick 102 and starts moving!
            {**_base_snap(102), "player": {"tile": [3089, 3495, 0], "hp": 30, "max_hp": 30, "prayer": 40, "max_prayer": 43, "dest_remaining": 4, "idle_ticks": 0, "is_idle": False}},
            # polls=4: arrives within arrive_radius=2
            {**_base_snap(103), "player": {"tile": [3093, 3493, 0], "hp": 30, "max_hp": 30, "prayer": 40, "max_prayer": 43, "dest_remaining": 0, "idle_ticks": 0}},
        ])
        last = [None]

        def reader():
            try:
                last[0] = next(snaps)
            except StopIteration:
                pass
            return last[0]

        clicks = []
        out = run_fast_steps(
            "walk",
            dest="3094,3493,0",
            arrive=2,
            reader=reader,
            hop_planner=lambda d, **kw: {
                "status": "queue_next_hop",
                "player_tile": [3087, 3496, 0],
                "dest": [3094, 3493, 0],
                "waypoint": [3090, 3492, 0],
                "remaining_tiles_to_goal": 7,
                "projection": {"on_minimap": True, "minimap_point": [650, 90], "in_viewport": True, "canvas_point": [339, 250]},
            },
            batch_dispatcher=lambda st: clicks.append(st) or {"backend": "cua"},
            clock=lambda: now[0],
            sleeper=lambda dt: now.__setitem__(0, now[0] + dt),
        )
        self.assertEqual(out["status"], "completed")
        self.assertEqual(out["reason"], "arrived")
        self.assertEqual(len(clicks), 1)

    def test_walk_respects_time_budget_and_returns_clean_partial_json(self) -> None:
        now = [100.0]
        x = [3200]
        tick = [5000]

        def slow_reader():
            tick[0] += 1
            x[0] = min(3280, x[0] + 1)
            return {
                **_base_snap(tick[0]),
                "player": {"tile": [x[0], 3200, 0], "hp": 11, "max_hp": 11, "prayer": 40, "max_prayer": 43, "dest_remaining": 10, "idle_ticks": 0},
            }

        def planner(dest, **kw):
            return {
                "status": "queue_next_hop",
                "player_tile": [x[0], 3200, 0],
                "dest": [3300, 3200, 0],
                "waypoint": [min(3300, x[0] + 12), 3200, 0],
                "remaining_tiles_to_goal": 3300 - x[0],
                "projection": {"on_minimap": True, "minimap_point": [642, 82]},
            }

        out = run_fast_steps(
            "walk",
            dest="3300,3200,0",
            max_steps=20,
            time_budget_s=22.0,
            hop_timeout_s=8.0,
            poll_interval_s=1.0,
            reader=slow_reader,
            hop_planner=planner,
            batch_dispatcher=lambda st: {"backend": "cua"},
            clock=lambda: now[0],
            sleeper=lambda dt: now.__setitem__(0, now[0] + dt),
        )
        self.assertEqual(out["status"], "time_budget_reached")
        self.assertEqual(out["reason"], "walk_time_budget_22s")
        self.assertGreaterEqual(out["hops_executed"], 1)
        self.assertEqual(out["dest_remaining"], 10)
        self.assertGreater(out["player_tile"][0], 3200)
        self.assertLessEqual(out["elapsed_ms"], 23500.0)

    def test_bank_deposit_inventory_alias_normalizes_and_completes_without_crash(self) -> None:
        s0 = {
            **_base_snap(4100),
            "bank": {"open": True, "controls": {"deposit_inventory_box": [440, 300, 32, 32]}},
            "inventory": [{"id": 1601, "name": "Diamond", "qty": 2}],
        }
        s1 = {
            **_base_snap(4101),
            "bank": {"open": True, "controls": {"deposit_inventory_box": [440, 300, 32, 32]}},
            "inventory": [],
        }
        seq = [s0, s1]
        idx = [0]
        clicks = []

        def reader():
            return seq[min(idx[0], len(seq) - 1)]

        def dispatcher(tgt, before):
            clicks.append((tgt.label, tgt.canvas_box))
            idx[0] = 1
            return {"backend": "cua"}

        out = run_fast_steps(
            "bank",
            action="deposit-inventory",
            max_steps=3,
            timeout=0.05,
            reader=reader,
            dispatcher=dispatcher,
            judge=None,
        )
        self.assertEqual(out["status"], "completed")
        self.assertEqual(out["reason"], "done")
        self.assertEqual(clicks, [("bank:deposit_all", (440, 300, 32, 32))])

    def test_bank_withdraw_search_bank_advances_to_type_and_withdraw_under_default_steps(self) -> None:
        controls = {"search_box": [390, 300, 32, 32], "qty_1_box": [232, 313, 24, 24]}
        s_need_search = {
            **_base_snap(4200),
            "bank": {"open": True, "withdraw_mode": "1", "withdraw_as_note": False, "controls": controls, "visible_items": [], "input_prompt": {"open": False}},
            "inventory": [],
        }
        s_prompt_open = {
            **_base_snap(4201),
            "bank": {"open": True, "withdraw_mode": "1", "withdraw_as_note": False, "controls": controls, "visible_items": [], "input_prompt": {"open": True, "title": "Show items:", "value": ""}},
            "inventory": [],
        }
        s_found = {
            **_base_snap(4202),
            "bank": {
                "open": True,
                "withdraw_mode": "1",
                "withdraw_as_note": False,
                "controls": controls,
                "visible_items": [{"id": 11118, "name": "Combat bracelet(6)", "slot": 0, "box": [73, 100, 36, 32]}],
                "input_prompt": {"open": False},
            },
            "inventory": [],
        }
        s_withdrawn = {
            **_base_snap(4203),
            "bank": s_found["bank"],
            "inventory": [{"id": 11118, "name": "Combat bracelet(6)", "qty": 1}],
        }
        stage = [0]
        seq = [s_need_search, s_prompt_open, s_found, s_withdrawn]
        clicks = []
        typed = []

        def reader():
            return seq[min(stage[0], len(seq) - 1)]

        def dispatcher(tgt, before):
            clicks.append((tgt.label, tgt.canvas_box))
            stage[0] += 1
            return {"backend": "cua"}

        def key_disp(*, key=None, text=None, enter=False, snap=None):
            typed.append((text, enter))
            stage[0] = 2
            return {"backend": "cua", "typed": text, "enter": enter}

        out = run_fast_steps(
            "bank",
            action="withdraw",
            item="Combat bracelet(6)",
            qty="1",
            timeout=0.05,
            reader=reader,
            dispatcher=dispatcher,
            key_dispatcher=key_disp,
            judge=None,
        )
        self.assertEqual(out["status"], "completed")
        self.assertEqual(out["reason"], "withdrawn")
        self.assertEqual(clicks, [("bank:search_bank", (390, 300, 32, 32)), ("bank:withdraw_item", (73, 100, 36, 32))])
        self.assertEqual(typed, [("Combat bracelet", True)])

    def test_bank_set_quantity_mode_escalates_on_repeat_instead_of_looping(self) -> None:
        s0 = {**_base_snap(3080), "bank": {"open": True, "withdraw_mode": "1"}, "menu": {"open": False}}
        s1 = {**_base_snap(3081), "bank": {"open": True, "withdraw_mode": "1"}, "menu": {"open": False}, "last_selection": {"option": "Default quantity: 1"}}
        seq = [s0, s1, s0, s1, s0, s1]
        idx = [0]
        planners = {
            "bank": lambda *a, **kw: {"status": "set_quantity_mode", "desired_mode": "x", "click_box": [232, 313, 30, 20], "recommended_wait": ["tick=+1"]}
        }
        out = run_fast_steps(
            "bank",
            max_steps=6,
            timeout=0.05,
            action="withdraw",
            item="Monkfish",
            qty="3",
            planners=planners,
            reader=lambda: seq[min(idx[0], len(seq) - 1)],
            dispatcher=lambda tgt, b: idx.__setitem__(0, idx[0] + 1) or {"ok": True},
            judge=None,
        )
        self.assertEqual(out["status"], "escalated")
        self.assertEqual(out["reason"], "bank_quantity_mode_stuck")
        self.assertLess(out["steps_executed"], 6)

    def test_a4_discrete_press_key_steps_and_tick_advance_predicate(self) -> None:
        from fast_step import _default_predicates, _text_to_discrete_key_steps

        steps = _text_to_discrete_key_steps("Prayer potion(4)", enter=True)
        self.assertTrue(all(s["tool"] == "press_key" for s in steps))
        self.assertEqual(steps[-1]["args"]["key"], "return")
        self.assertIn("space", [s["args"]["key"] for s in steps])
        self.assertIn("shift+9", [s["args"]["key"] for s in steps])
        self.assertIn("shift+0", [s["args"]["key"] for s in steps])

        # tick=+1 / tick=+2 maps to tick_advance (never falls back to any_ui_delta!)
        preds = _default_predicates("ge", {"status": "select_search_result", "recommended_wait": ["tick=+1"]})
        self.assertEqual(preds, ["tick_advance"])
        preds2 = _default_predicates("bank", {"status": "deposit_all", "recommended_wait": ["tick=+2"]})
        self.assertEqual(preds2, ["tick_advance"])

    def test_a4_ge_default_12_steps_inline_auto_collect_and_no_progress_bailout(self) -> None:
        # 1. GE no_empty_slot with ready_slots > 0 clicks collect_to_bank inline instead of escalating!
        s0 = {
            **_base_snap(6000),
            "ge": {
                "open": True,
                "ready_slots": 2,
                "controls": {"collect_to_bank_box": [420, 62, 54, 18]},
                "offers": [{"slot": 0, "state": "BOUGHT", "item_id": 2434}],
            },
        }
        s1 = {**_base_snap(6001), "ge": {"open": True, "ready_slots": 0, "offers": []}}
        seq = [s0, s1, s1]
        idx = [0]
        clicks = []

        def ge_planner(ge_state, **kw):
            if ge_state.get("ready_slots", 0) > 0:
                return {"status": "no_empty_slot", "ready_slots": 2}
            return {"status": "done"}

        out = run_fast_steps(
            "ge",
            action="buy",
            item="Monkfish",
            qty=5,
            timeout=0.05,
            planners={"ge": ge_planner},
            reader=lambda: seq[min(idx[0], len(seq) - 1)],
            dispatcher=lambda tgt, b: (clicks.append((tgt.label, tgt.canvas_box)) or idx.__setitem__(0, idx[0] + 1) or {"ok": True}),
            judge=None,
        )
        self.assertEqual(out["status"], "completed")
        self.assertEqual(clicks, [("ge:auto_collect", (420, 62, 54, 18))])

        # 2. Same-status no-progress early bailout (>=2 identical (status, state_fp))
        np_tick = [6100]
        def np_reader():
            np_tick[0] += 1
            return {**_base_snap(np_tick[0]), "ge": {"open": True, "mode": "setup", "setup": {"selected_item_id": 999}}}
        out_np = run_fast_steps(
            "ge",
            action="buy",
            item="Monkfish",
            qty=5,
            timeout=0.05,
            planners={"ge": lambda *a, **kw: {"status": "choose_item", "click_box": [100, 100, 30, 20], "recommended_wait": ["tick=+1"]}},
            reader=np_reader,
            dispatcher=lambda tgt, b: {"ok": True},
            judge=None,
        )
        self.assertEqual(out_np["status"], "escalated")
        self.assertEqual(out_np["reason"], "no_progress:choose_item")
        self.assertEqual(out_np["steps_executed"], 1)

    def test_a4_bank_deposit_all_early_exits_on_verified_click(self) -> None:
        s0 = {**_base_snap(6200), "bank": {"open": True}, "inventory": [{"id": 1511, "name": "Logs", "qty": 3}]}
        s1 = {**_base_snap(6201), "bank": {"open": True}, "inventory": []}
        seq = [s0, s1]
        idx = [0]
        clicks = []
        out = run_fast_steps(
            "bank",
            action="deposit_all",
            timeout=0.05,
            planners={"bank": lambda *a, **kw: {"status": "deposit_all", "click_box": [440, 300, 32, 32], "recommended_wait": ["tick=+1"]}},
            reader=lambda: seq[min(idx[0], len(seq) - 1)],
            dispatcher=lambda tgt, b: (clicks.append(tgt.label) or idx.__setitem__(0, 1) or {"ok": True}),
            judge=None,
        )
        self.assertEqual(out["status"], "completed")
        self.assertEqual(out["reason"], "done")
        self.assertEqual(len(clicks), 1)

    def test_b3_walk_auto_opens_unlocked_door_and_filters_far_or_chest(self) -> None:
        now = [100.0]
        door_open = [False]
        x = [3200]
        tick = [7000]
        dispatched = []

        def reader():
            tick[0] += 1
            return {
                **_base_snap(tick[0]),
                "player": {"tile": [x[0], 3200, 0], "hp": 11, "max_hp": 11, "prayer": 40, "max_prayer": 43, "dest_remaining": 0, "idle_ticks": 0},
                "recent_chat": [],
            }

        def batch_disp(steps):
            dispatched.append(steps[0]["box"])
            if steps[0]["box"] == [250, 180, 20, 28]:
                door_open[0] = True
            else:
                x[0] = 3212
            return {"backend": "cua"}

        def planner(dest, **kw):
            if not door_open[0]:
                return {
                    "status": "obstacle",
                    "player_tile": [x[0], 3200, 0],
                    "dest": [3212, 3200, 0],
                    "obstacle": {"kind": "door", "id": 1535, "name": "Door", "tile": [3202, 3200, 0], "distance": 2, "click_box": [250, 180, 20, 28]},
                }
            if x[0] < 3210:
                return {
                    "status": "obstacle",
                    "player_tile": [x[0], 3200, 0],
                    "dest": [3212, 3200, 0],
                    "obstacle": {"kind": "door", "id": 999, "name": "Closed chest", "tile": [3214, 3200, 0], "distance": 14, "click_box": [100, 100, 20, 20]},
                    "projection": {"on_minimap": True, "minimap_point": [642, 82]},
                }
            return {"status": "arrived", "player_tile": [x[0], 3200, 0], "dest": [3212, 3200, 0], "remaining_tiles_to_goal": 0}

        out = run_fast_steps(
            "walk",
            dest="3212,3200,0",
            reader=reader,
            hop_planner=planner,
            batch_dispatcher=batch_disp,
            clock=lambda: now[0],
            sleeper=lambda dt: now.__setitem__(0, now[0] + dt),
        )
        self.assertEqual(out["status"], "completed")
        self.assertEqual(dispatched[0], [250, 180, 20, 28])  # auto-opened unlocked door inline
        self.assertTrue(any(h.get("status") == "auto_open_door" for h in out["history"]))

    def test_b3_walk_halts_cleanly_on_locked_door_chat_zero_infinite_loops(self) -> None:
        now = [100.0]
        tick = [7100]
        clicked = [0]

        def reader():
            tick[0] += 1
            chat = [{"text": "The door is locked."}] if clicked[0] > 0 else []
            return {
                **_base_snap(tick[0]),
                "player": {"tile": [2568, 9893, 0], "hp": 11, "max_hp": 11, "prayer": 40, "max_prayer": 43, "dest_remaining": 0, "idle_ticks": 0},
                "recent_chat": chat,
            }

        def batch_disp(steps):
            clicked[0] += 1
            return {"backend": "cua"}

        out = run_fast_steps(
            "walk",
            dest="2555,9893,0",
            reader=reader,
            hop_planner=lambda d, **kw: {
                "status": "obstacle",
                "player_tile": [2568, 9893, 0],
                "dest": [2555, 9893, 0],
                "obstacle": {"kind": "door", "id": 2002, "name": "Large door", "tile": [2567, 9893, 0], "distance": 1, "click_box": [240, 175, 22, 26]},
            },
            batch_dispatcher=batch_disp,
            clock=lambda: now[0],
            sleeper=lambda dt: now.__setitem__(0, now[0] + dt),
        )
        self.assertEqual(out["status"], "obstacle")
        self.assertEqual(out["reason"], "door_locked")
        self.assertEqual(clicked[0], 1)  # Halted immediately on locked chat without looping!


def _real_ge_planner():
    try:
        from tools.fast_step import load_planners

        return load_planners()["ge"]
    except Exception:  # pragma: no cover - osrs-terminal checkout missing
        return None


class _GeSim:
    """Tick-advancing GE simulator reproducing worker-host 2026-12-01 Coal buy latencies.

    Every read advances one tick. Clicks / keys schedule effects `lag` ticks later, matching the
    live trace where the Enter-quantity prompt and the Collect landed 2+ ticks after the click.
    """

    def __init__(self, *, mode="offer_setup", qty=1, price=156, lag=2, slots=None, collect_box=None):
        self.tick = 10770
        self.mode = mode
        self.qty = qty
        self.price = price
        self.prompt = None  # (title, value)
        self.lag = lag
        self.slots = slots or [{"slot": i, "state": "EMPTY", "item_id": 0} for i in range(8)]
        self.collect_box = collect_box
        self.inventory = [{"id": 995, "qty": 3752}]
        self.last_selection = None
        self.ge_open = True
        self.pending = []
        self.clicks = []
        self.keys = []

    def _schedule(self, fn, lag=None):
        self.pending.append((self.tick + (self.lag if lag is None else lag), fn))

    def read(self):
        self.tick += 1
        due = [p for p in self.pending if p[0] <= self.tick]
        self.pending = [p for p in self.pending if p[0] > self.tick]
        for _, fn in due:
            fn()
        ip = {"open": self.prompt is not None, "input_type": 7 if self.prompt else 0,
              "title": self.prompt[0] if self.prompt else "", "value": (self.prompt[1] + "*") if self.prompt else ""}
        ge = {
            "open": self.ge_open,
            "mode": self.mode if self.ge_open else "closed",
            "slots": [dict(s) for s in self.slots],
            "input_prompt": dict(ip),
            "inventory_coins": 3752,
            "setup": {
                "active": self.mode == "offer_setup", "selected_item_id": 453, "selected_item_name": "Coal",
                "offer_type": "buy", "selected_slot": 1, "offer_qty": self.qty, "current_qty": self.qty,
                "offer_price": self.price, "current_price": self.price, "guide_price": 156,
                "total_cost": self.qty * self.price, "qty_input_box": [198, 195, 35, 35],
                "price_input_box": [369, 195, 35, 35], "confirm_box": [184, 268, 152, 40], "back_box": [35, 276, 30, 23],
            } if self.mode == "offer_setup" else {"active": False},
        }
        if self.collect_box:
            ge["collect_to_bank_box"] = list(self.collect_box)
        return {**_base_snap(self.tick), "ge": ge, "input_prompt": dict(ip),
                "inventory": [dict(i) for i in self.inventory], "last_selection": self.last_selection}

    def click(self, tgt, before):
        self.clicks.append(tgt.label)
        if tgt.label == "ge:set_quantity":
            self._schedule(lambda: setattr(self, "prompt", ("How many do you wish to buy?", "")))
        elif tgt.label == "ge:set_price":
            self._schedule(lambda: setattr(self, "prompt", ("Set a price for each item:", "")))
        elif tgt.label == "ge:collect":
            def _collect():
                # Live: last_selection "Collect to inventory" + noted coal land before slot state refresh.
                self.last_selection = {"tick": self.tick, "option": "Collect to inventory", "type": "CC_OP"}
                self.inventory.append({"id": 454, "qty": 8, "noted": True})
                self._schedule(lambda: [s.update(state="EMPTY", item_id=0) for s in self.slots], lag=3)
            self._schedule(_collect)
        return {"backend": "cua"}

    def key(self, *, key=None, text=None, enter=False, snap=None):
        self.keys.append((key, text, enter))
        if text is not None:
            assert self.prompt is not None, "typed text without an open prompt (public chat leak)"
            title = self.prompt[0]
            self.prompt = (title, text)
            if enter:
                def _submit():
                    if "price" in title.lower():
                        self.price = int(text)
                    else:
                        self.qty = int(text)
                    self.prompt = None
                self._schedule(_submit, lag=1)
        elif key and key.lower() in ("enter", "return") and self.prompt is not None:
            title, val = self.prompt
            def _submit_staged():
                if "price" in title.lower():
                    self.price = int(val)
                else:
                    self.qty = int(val)
                self.prompt = None
            self._schedule(_submit_staged, lag=1)
        elif key and key.lower() in ("escape", "esc"):
            def _esc():
                if self.prompt is not None:
                    self.prompt = None
                else:
                    self.ge_open = False
            self._schedule(_esc, lag=1)
        return {"backend": "cua", "key": key, "text": text, "enter": enter}


class FastStepGeRegressionTests(unittest.TestCase):
    """Block 4 (worker-host, 2026-12-01 16:33-16:35Z) single Coal GE purchase: 4 live failures."""

    def setUp(self) -> None:
        self.planner = _real_ge_planner()
        if self.planner is None:
            self.skipTest("osrs-terminal plan_ge_step unavailable")

    def _run(self, sim, **kw):
        return run_fast_steps(
            "ge", planners={"ge": self.planner}, reader=sim.read, dispatcher=sim.click,
            key_dispatcher=sim.key, judge=None, **kw,
        )

    def test_fail1_set_quantity_waits_for_lagging_prompt_then_types_and_submits(self) -> None:
        # Live: click Enter-quantity verified on tick_advance at 10771, prompt opened later ->
        # immediate re-plan saw set_quantity again -> no_progress:set_quantity.
        sim = _GeSim(qty=1, price=156, lag=3)
        out = self._run(sim, action="buy", item="Coal", qty="8", price=450, max_steps=4)
        self.assertNotIn("no_progress", str(out.get("reason")))
        statuses = [h["status"] for h in out["history"]]
        self.assertEqual(statuses, ["set_quantity", "type_quantity", "set_price", "type_price"])
        self.assertTrue(out["history"][0]["settled"])
        self.assertIn((None, "8", True), sim.keys)  # digits + Return committed in one batch
        self.assertIn((None, "450", True), sim.keys)
        self.assertEqual((sim.qty, sim.price), (8, 450))

    def test_fail2_set_price_with_two_steps_types_price_instead_of_no_progress(self) -> None:
        # Live: `--max-steps 2` from qty=8/price=156 -> no_progress:set_price after 1 step.
        sim = _GeSim(qty=8, price=156, lag=2)
        out = self._run(sim, action="buy", item="Coal", qty="8", price=450, max_steps=2)
        self.assertEqual(out["status"], "step_limit_reached")
        self.assertEqual([h["status"] for h in out["history"]], ["set_price", "type_price"])
        self.assertEqual(sim.price, 450)

    def test_fail2b_staged_prompt_cursor_presses_enter_only_without_backspacing(self) -> None:
        # Prompt value "450*" (RPC cursor) == target: press Return only, never clear the staged digits.
        sim = _GeSim(qty=8, price=156, lag=2)
        sim.prompt = ("Set a price for each item:", "450")
        out = self._run(sim, action="buy", item="Coal", qty="8", price=450, max_steps=1)
        self.assertEqual(out["history"][0]["status"], "press_enter_retry")
        self.assertEqual(sim.keys, [("Enter", None, False)])
        sim.read()
        sim.read()
        self.assertEqual(sim.price, 450)

    def test_fail3_collect_completes_on_collect_evidence_despite_slot_refresh_lag(self) -> None:
        # Live: Collect click at 10844 (last_selection 'Collect to inventory' @10845), slot still BOUGHT
        # at 10846 -> no_progress:collect even though 8 noted coal had landed.
        slots = [{"slot": 0, "state": "BOUGHT", "item_id": 453}] + [{"slot": i, "state": "EMPTY", "item_id": 0} for i in range(1, 8)]
        sim = _GeSim(mode="overview", slots=slots, collect_box=[408, 58, 85, 22], lag=1)
        out = self._run(sim, action="collect", max_steps=4)
        self.assertEqual(out["status"], "completed", out)
        self.assertEqual(out["reason"], "collected")
        self.assertTrue(out["evidence"].startswith("selection:Collect"))
        self.assertEqual(sim.clicks, ["ge:collect"])  # exactly one click, no re-click loop

    def test_fail3b_collect_with_nothing_ready_completes_without_clicking(self) -> None:
        sim = _GeSim(mode="overview", collect_box=[408, 58, 85, 22])
        out = self._run(sim, action="collect", max_steps=4)
        self.assertEqual((out["status"], out["reason"]), ("completed", "nothing_to_collect"))
        self.assertEqual(sim.clicks, [])

    def test_fail4_close_action_supported_and_unknown_action_returns_json(self) -> None:
        # Live: `fast-step ge --action close` -> ValueError traceback from plan_ge_step.
        sim = _GeSim(mode="overview")
        out = self._run(sim, action="close", max_steps=3)
        self.assertEqual((out["status"], out["reason"]), ("completed", "ge_closed"))
        self.assertEqual(sim.keys, [("escape", None, False)])
        self.assertTrue(out["history"][0]["verified"])

        # Prompt open: first Escape dismisses prompt, second closes GE.
        sim2 = _GeSim(mode="offer_setup")
        sim2.prompt = ("How many do you wish to buy?", "")
        out2 = self._run(sim2, action="close-ge", max_steps=4)
        self.assertEqual((out2["status"], out2["reason"]), ("completed", "ge_closed"))
        self.assertEqual(len(sim2.keys), 2)

        closed = _GeSim()
        closed.ge_open = False
        out3 = self._run(closed, action="close")
        self.assertEqual((out3["status"], out3["reason"]), ("completed", "already_closed"))

        out4 = self._run(_GeSim(), action="teleport")
        self.assertEqual(out4["status"], "escalated")
        self.assertEqual(out4["reason"], "unsupported_ge_action:teleport")
        self.assertIn("close", out4["valid_actions"])

    def test_fail4_cli_never_emits_raw_traceback(self) -> None:
        import contextlib
        import io
        from unittest import mock

        import tools.fast_step as fs

        buf = io.StringIO()
        with mock.patch.object(fs, "run_fast_steps", side_effect=ValueError("Unsupported GE action 'x'")), \
                contextlib.redirect_stdout(buf):
            rc = fs._cli(["ge", "--action", "x", "--judge", "off"])
        payload = json.loads(buf.getvalue())
        self.assertEqual(rc, 2)
        self.assertEqual(payload["status"], "error")
        self.assertIn("ValueError", payload["reason"])

    def test_typing_refused_without_prompt_escalates_cleanly(self) -> None:
        def refusing_key(**kw):
            raise ValueError("Refusing to type text without an open input_prompt (prevents public chat leak)")

        snap = _GeSim(mode="search").read()
        planners = {"ge": lambda *a, **kw: {"status": "type_search", "text": "Coal", "click_box": None}}
        out = run_fast_steps("ge", action="buy", item="Coal", planners=planners, reader=lambda: snap,
                             key_dispatcher=refusing_key, judge=None)
        self.assertEqual(out["status"], "escalated")
        self.assertEqual(out["reason"], "key_dispatch_refused:type_search")

    def test_bank_loadout_searches_and_withdraws_scrolled_item(self) -> None:
        controls = {"search_box": [294, 294, 46, 36], "qty_1_box": [232, 313, 24, 24]}
        s_need_search = {
            **_base_snap(5100),
            "bank": {"open": True, "withdraw_mode": "1", "withdraw_as_note": False, "controls": controls, "visible_items": [], "input_prompt": {"open": False}},
            "inventory": [],
        }
        s_prompt_open = {
            **_base_snap(5101),
            "bank": {"open": True, "withdraw_mode": "1", "withdraw_as_note": False, "controls": controls, "visible_items": [], "input_prompt": {"open": True, "input_type": 11, "title": "Show items:", "value": ""}},
            "inventory": [],
        }
        s_found = {
            **_base_snap(5102),
            "bank": {
                "open": True,
                "withdraw_mode": "1",
                "withdraw_as_note": False,
                "controls": controls,
                "visible_items": [{"id": 2434, "name": "Prayer potion(4)", "slot": 120, "box": [73, 83, 36, 32]}],
                "input_prompt": {"open": False},
            },
            "inventory": [],
        }
        s_done = {
            **_base_snap(5103),
            "bank": s_found["bank"],
            "inventory": [{"id": 2434, "name": "Prayer potion(4)", "qty": 1}],
        }
        seq = [s_need_search, s_prompt_open, s_found, s_done]
        stage = [0]
        clicks, typed = [], []

        def planner(bank_state, inv_state, **kw):
            if bank_state.get("visible_items"):
                return {"status": "withdraw_item", "click_box": [73, 83, 36, 32], "item_name": "Prayer potion(4)"}
            if (bank_state.get("input_prompt") or {}).get("open"):
                return {"status": "type_bank_search", "query": "Prayer potion(4)", "text": "Prayer potion(4)", "key": "Enter", "click_box": None}
            return {"status": "search_bank", "query": "Prayer potion(4)", "click_box": controls["search_box"]}

        def dispatcher(tgt, before):
            clicks.append((tgt.label, tgt.canvas_box))
            stage[0] += 1
            return {"backend": "cua"}

        def key_disp(*, key=None, text=None, enter=False, snap=None):
            typed.append((text, enter))
            stage[0] = 2
            return {"backend": "cua", "typed": text, "enter": enter}

        out = run_fast_steps(
            "bank",
            loadout="Prayer potion(4):1",
            keep="",
            timeout=0.05,
            planners={"bank": planner},
            reader=lambda: seq[min(stage[0], len(seq) - 1)],
            dispatcher=dispatcher,
            key_dispatcher=key_disp,
            judge=None,
        )
        self.assertEqual((out["status"], out["reason"]), ("completed", "ready_to_leave"))
        self.assertEqual(clicks, [("bank:search_bank:Prayer potion(4)", (294, 294, 46, 36)), ("bank:withdraw_delta:Prayer potion(4)", (73, 83, 36, 32))])
        # Dose parenthetical stripped so macOS Java AWT never types '(' / ')' as '9' / '0'.
        self.assertEqual(typed, [("Prayer potion", True)])

    def test_bank_loadout_already_open_search_prompt_types_without_toggling_off(self) -> None:
        controls = {"search_box": [294, 294, 46, 36]}
        s_prompt_open = {
            **_base_snap(5200),
            "bank": {"open": True, "withdraw_mode": "1", "withdraw_as_note": False, "controls": controls, "visible_items": [], "input_prompt": {"open": True, "input_type": 11, "title": "Show items:", "value": ""}},
            "inventory": [],
        }
        s_found = {
            **_base_snap(5201),
            "bank": {"open": True, "withdraw_mode": "1", "withdraw_as_note": False, "controls": controls, "visible_items": [{"id": 2434, "name": "Prayer potion(4)", "slot": 120, "box": [73, 83, 36, 32]}], "input_prompt": {"open": False}},
            "inventory": [],
        }
        s_done = {
            **_base_snap(5202),
            "bank": s_found["bank"],
            "inventory": [{"id": 2434, "name": "Prayer potion(4)", "qty": 1}],
        }
        seq = [s_prompt_open, s_found, s_done]
        stage = [0]
        clicks, typed = [], []

        # Even if an older planner still returns status="search_bank", loadout must NOT click search_box when prompt is open.
        def legacy_planner(bank_state, inv_state, **kw):
            if bank_state.get("visible_items"):
                return {"status": "withdraw_item", "click_box": [73, 83, 36, 32]}
            return {"status": "search_bank", "query": "Prayer potion(4)", "click_box": controls["search_box"]}

        def dispatcher(tgt, before):
            clicks.append((tgt.label, tgt.canvas_box))
            stage[0] += 1
            return {"backend": "cua"}

        def key_disp(*, key=None, text=None, enter=False, snap=None):
            typed.append((text, enter))
            stage[0] = 1
            return {"backend": "cua", "typed": text, "enter": enter}

        out = run_fast_steps(
            "bank",
            loadout="Prayer potion(4):1",
            keep="",
            timeout=0.05,
            planners={"bank": legacy_planner},
            reader=lambda: seq[min(stage[0], len(seq) - 1)],
            dispatcher=dispatcher,
            key_dispatcher=key_disp,
            judge=None,
        )
        self.assertEqual((out["status"], out["reason"]), ("completed", "ready_to_leave"))
        self.assertEqual(clicks, [("bank:withdraw_delta:Prayer potion(4)", (73, 83, 36, 32))])
        self.assertEqual(typed, [("Prayer potion", True)])

    def test_bank_search_clears_active_filter_on_click1_and_opens_on_click2(self) -> None:
        controls = {"search_box": [294, 294, 46, 36]}
        # Click #1 clears prior filter (prompt stays closed); Click #2 opens fresh search prompt.
        s_filtered = {
            **_base_snap(5300),
            "bank": {"open": True, "withdraw_mode": "1", "withdraw_as_note": False, "controls": controls, "visible_items": [{"id": 5418, "name": "Empty sack", "slot": 0, "box": [73, 83, 36, 32]}], "input_prompt": {"open": False}},
            "inventory": [],
        }
        s_cleared = {
            **_base_snap(5301),
            "bank": {"open": True, "withdraw_mode": "1", "withdraw_as_note": False, "controls": controls, "visible_items": [], "input_prompt": {"open": False}},
            "inventory": [],
        }
        s_prompt_open = {
            **_base_snap(5302),
            "bank": {"open": True, "withdraw_mode": "1", "withdraw_as_note": False, "controls": controls, "visible_items": [], "input_prompt": {"open": True, "input_type": 11, "title": "Show items:", "value": ""}},
            "inventory": [],
        }
        s_found = {
            **_base_snap(5303),
            "bank": {"open": True, "withdraw_mode": "1", "withdraw_as_note": False, "controls": controls, "visible_items": [{"id": 5933, "name": "Willow branch", "slot": 5, "box": [73, 83, 36, 32]}], "input_prompt": {"open": False}},
            "inventory": [],
        }
        s_done = {
            **_base_snap(5304),
            "bank": s_found["bank"],
            "inventory": [{"id": 5933, "name": "Willow branch", "qty": 1}],
        }
        seq = [s_filtered, s_cleared, s_prompt_open, s_found, s_done]
        stage = [0]
        clicks, typed = [], []

        def planner(bank_state, inv_state, **kw):
            vis = bank_state.get("visible_items") or []
            if any(it.get("name") == "Willow branch" for it in vis):
                return {"status": "withdraw_item", "click_box": [73, 83, 36, 32], "item_name": "Willow branch"}
            if (bank_state.get("input_prompt") or {}).get("open"):
                return {"status": "type_bank_search", "query": "Willow branch", "text": "Willow branch", "key": "Enter", "click_box": None}
            return {"status": "search_bank", "query": "Willow branch", "click_box": controls["search_box"]}

        def dispatcher(tgt, before):
            clicks.append((tgt.label, tgt.canvas_box))
            stage[0] += 1
            return {"backend": "cua"}

        def key_disp(*, key=None, text=None, enter=False, snap=None):
            typed.append((text, enter))
            stage[0] = 3
            return {"backend": "cua", "typed": text, "enter": enter}

        out = run_fast_steps(
            "bank",
            action="withdraw",
            item="Willow branch",
            qty="1",
            max_steps=6,
            timeout=0.05,
            planners={"bank": planner},
            reader=lambda: seq[min(stage[0], len(seq) - 1)],
            dispatcher=dispatcher,
            key_dispatcher=key_disp,
            judge=None,
        )
        self.assertEqual((out["status"], out["reason"]), ("completed", "withdrawn"))
        self.assertEqual(
            clicks,
            [
                ("bank:search_bank", (294, 294, 46, 36)),
                ("bank:search_bank", (294, 294, 46, 36)),
                ("bank:withdraw_item", (73, 83, 36, 32)),
            ],
        )
        self.assertEqual(typed, [("Willow branch", True)])

        # Fail-closed if prompt STILL never opens after 2 clicks (never leaks text to public chat!)
        bad_clicks, bad_typed = [], []
        out_fail = run_fast_steps(
            "bank",
            loadout="Willow branch:1",
            keep="",
            timeout=0.05,
            planners={"bank": planner},
            reader=lambda: s_cleared,
            dispatcher=lambda tgt, before: (bad_clicks.append(tgt.label), {"backend": "cua"})[1],
            key_dispatcher=lambda **kw: (bad_typed.append(kw), {"backend": "cua"})[1],
            judge=None,
        )
        self.assertEqual((out_fail["status"], out_fail["reason"]), ("escalated", "bank_search_prompt_not_open"))
        self.assertEqual(len(bad_clicks), 2)
        self.assertEqual(bad_typed, [])

    def test_sanitize_bank_search_query_strips_parentheses(self) -> None:
        from tools.fast_step import _sanitize_bank_search_query
        self.assertEqual(_sanitize_bank_search_query("Prayer potion(4)"), "Prayer potion")
        self.assertEqual(_sanitize_bank_search_query("Ring of dueling(8)"), "Ring of dueling")
        self.assertEqual(_sanitize_bank_search_query("Amulet of glory(6)"), "Amulet of glory")
        self.assertEqual(_sanitize_bank_search_query("Extended stamina potion(4)"), "Extended stamina potion")
        self.assertEqual(_sanitize_bank_search_query("Willow logs"), "Willow logs")

    def test_greedy_bank_withdraw_policy_bucket_sort_and_cached_x(self) -> None:
        from tools.fast_step import _choose_bank_withdraw_qty, _sort_loadout_delta_by_qty_bucket

        # Tiny counts <=4 in mode 1 stay in mode '1' (zero mode switches, zero X!)
        b_m1 = {"withdraw_mode": "1", "withdraw_x_value": 40, "visible_items": [{"name": "Monkfish", "qty": 75}]}
        self.assertEqual(_choose_bank_withdraw_qty(3, b_m1, item="Monkfish"), "1")
        self.assertEqual(_choose_bank_withdraw_qty(4, b_m1, item="Monkfish"), "1")
        self.assertEqual(_choose_bank_withdraw_qty(12, b_m1, item="Monkfish"), "10")
        self.assertEqual(_choose_bank_withdraw_qty(7, b_m1, item="Monkfish"), "5")

        # Exact cached X hit reuses X (0 keyboard); non-cached 40 decomposes via '10' without clobbering X!
        self.assertEqual(_choose_bank_withdraw_qty(40, b_m1, item="Barley seed"), "40")
        b_x30k = {"withdraw_mode": "1", "withdraw_x_value": 30000, "visible_items": [{"name": "Barley seed", "qty": 2000}]}
        self.assertEqual(_choose_bank_withdraw_qty(40, b_x30k, item="Barley seed"), "10")

        # If bank stock <= want_qty, click 'all' in 1 click!
        b_low = {"withdraw_mode": "1", "withdraw_x_value": 40, "visible_items": [{"name": "Death rune", "qty": 80}]}
        self.assertEqual(_choose_bank_withdraw_qty(100, b_low, item="Death rune"), "all")

        # Genuine large custom qty > 40 passes through to configure_x
        self.assertEqual(_choose_bank_withdraw_qty(30000, b_m1, item="Coins"), "30000")

        # Bucket sort groups 1..4 -> 5 -> 6..40 -> cached X -> >40
        delta = [("Monkfish", 12), ("Coins", 30000), ("Chisel", 1), ("Prayer potion", 5), ("Teak logs", 4), ("Barley seed", 40)]
        ordered = _sort_loadout_delta_by_qty_bucket(delta, stored_x=40)
        self.assertEqual([n for n, _ in ordered], ["Chisel", "Teak logs", "Prayer potion", "Monkfish", "Barley seed", "Coins"])

    def test_bank_configure_x_and_verified_type_retries_awt_truncation(self) -> None:
        state = {
            "tick": 500,
            "menu_open": False,
            "prompt_open": False,
            "prompt_val": "",
            "stored_x": 40,
            "inv_coins": 0,
            "type_calls": 0,
        }

        def reader() -> dict:
            return {
                **_base_snap(state["tick"]),
                "bank": {
                    "open": True,
                    "withdraw_mode": "x",
                    "withdraw_x_value": state["stored_x"],
                    "controls": {"qty_x_box": [220, 302, 25, 22]},
                    "visible_items": [{"id": 995, "name": "Coins", "qty": 12000000, "box": [73, 83, 36, 32]}],
                },
                "inventory": [{"id": 995, "name": "Coins", "qty": state["inv_coins"]}] if state["inv_coins"] else [],
                "menu": {
                    "open": state["menu_open"],
                    "entries": [{"option": "Set custom quantity", "row_box": [160, 345, 140, 15]}],
                },
                "input_prompt": {"open": state["prompt_open"], "title": "Enter amount:", "value": state["prompt_val"]},
            }

        def planner(bank_state, inv_state, *, action, item, qty, noted=False):
            if state["prompt_open"]:
                return {"status": "type_x_quantity", "desired_x": 30000}
            if state["stored_x"] != 30000:
                return {"status": "configure_x", "desired_x": 30000, "click_box": [220, 302, 25, 22]}
            return {"status": "withdraw_item", "item_name": "Coins", "qty": "30000", "click_box": [73, 83, 36, 32]}

        def dispatcher(tgt, before):
            state["tick"] += 1
            if tgt.label == "bank:configure_x_rclick":
                state["menu_open"] = True
            elif tgt.label == "bank:configure_x_select":
                state["menu_open"] = False
                state["prompt_open"] = True
            elif "withdraw_item" in tgt.label:
                state["inv_coins"] = 30000
            return {"backend": "cua"}

        def key_disp(*, key=None, text=None, enter=False, snap=None):
            state["tick"] += 1
            if text is not None:
                state["type_calls"] += 1
                # Attempt 1 simulates macOS AWT truncation ('30000' -> '3'); Attempt 2 succeeds!
                state["prompt_val"] = "3*" if state["type_calls"] == 1 else "30000*"
            elif key == "Enter":
                state["prompt_open"] = False
                state["stored_x"] = 30000
            return {"backend": "cua"}

        out = run_fast_steps(
            "bank",
            action="withdraw",
            item="Coins",
            qty="30000",
            max_steps=8,
            timeout=0.2,
            planners={"bank": planner},
            reader=reader,
            dispatcher=dispatcher,
            key_dispatcher=key_disp,
            judge=None,
        )
        self.assertEqual((out["status"], out["reason"]), ("completed", "withdrawn"))
        self.assertEqual(state["type_calls"], 2)
        self.assertEqual(state["stored_x"], 30000)
        self.assertEqual(state["inv_coins"], 30000)

    def test_ge_fast_step_stops_immediately_after_confirm_without_duplicate_draft(self) -> None:
        state = {"tick": 700, "confirmed": False, "clicks": []}

        def reader() -> dict:
            return {
                **_base_snap(state["tick"]),
                "ge": {
                    "open": True,
                    "mode": "overview" if state["confirmed"] else "buy_setup",
                    "setup": {
                        "active": not state["confirmed"],
                        "mode": "buy",
                        "item_id": 2434,
                        "selected_item_id": 2434,
                        "quantity": 12,
                        "offer_qty": 12,
                        "price": 8015,
                        "offer_price": 8015,
                    },
                    "offers": [{"slot": 0, "state": "BUYING", "item_id": 2434}] if state["confirmed"] else [],
                },
            }

        def planner(ge_state, **kw):
            if not state["confirmed"]:
                return {"status": "confirm", "click_box": [240, 260, 80, 24]}
            # If the loop didn't stop on confirm, it would start a duplicate buy draft here!
            return {"status": "open_buy_slot", "click_box": [120, 120, 40, 40]}

        def dispatcher(tgt, before):
            state["clicks"].append(tgt.label)
            state["tick"] += 1
            if tgt.label == "ge:confirm":
                state["confirmed"] = True
            return {"backend": "cua"}

        out = run_fast_steps(
            "ge",
            action="buy",
            item="Prayer potion(4)",
            qty="12",
            price=8015,
            max_steps=8,
            timeout=0.2,
            planners={"ge": planner},
            reader=reader,
            dispatcher=dispatcher,
            judge=None,
        )
        self.assertEqual((out["status"], out["reason"]), ("completed", "offer_posted"))
        self.assertEqual(state["clicks"], ["ge:confirm"])


    def test_shortcut_behind_player_filter_and_walk_oscillation_breaker(self) -> None:
        import fast_step
        # 1. Exact GE Underwall tunnel geometries (CRN-verified: 100% post-exit ignored, 0% approach missed)
        ge_tunnel = {"kind": "shortcut", "name": "Underwall tunnel", "tile": [3138, 3516, 0]}
        self.assertTrue(fast_step._is_shortcut_behind_player(ge_tunnel, (3142, 3513, 0), (3185, 3508, 0)))
        self.assertFalse(fast_step._is_shortcut_behind_player(ge_tunnel, (3130, 3517, 0), (3185, 3508, 0)))
        self.assertFalse(fast_step._is_shortcut_behind_player(ge_tunnel, (3139, 3520, 0), (3185, 3508, 0)))

        # 2. Exact Barbarian Outpost ping-pong oscillation (L1271): [2522,3577] -> [2525,3588] -> [2523,3577]
        # Must abort on hop 3 with `walk_oscillation_detected` instead of running in circles for 22s!
        now = [0.0]
        seq_tiles = [
            (2525, 3571, 0),  # start
            (2522, 3577, 0),  # after hop 1 (dist 59)
            (2525, 3588, 0),  # after hop 2 (dist 47, best=47)
            (2523, 3577, 0),  # after hop 3 (dist 57 >= 47 AND 1 tile from hop 1!) -> OSCILLATION!
        ]
        hop_i = [0]

        def fake_reader():
            t = seq_tiles[min(hop_i[0], len(seq_tiles) - 1)]
            return {
                "logged_in": True,
                "stale_ms": 10,
                "tick": 4580 + hop_i[0] * 6,
                "player": {"tile": list(t), "hp": 36, "max_hp": 36, "dest_remaining": 0},
                "window": {"canvas_size": [765, 503]},
            }

        wps = [(2522, 3577, 0), (2525, 3588, 0), (2523, 3577, 0), (2529, 3587, 0)]

        def fake_planner(dest, **kw):
            wp = wps[min(hop_i[0], len(wps) - 1)]
            return {
                "status": "queue_next_hop",
                "dest": [2509, 3636, 0],
                "waypoint": list(wp),
                "click_box": [640, 80, 4, 4],
            }

        def fake_disp(target, snap):
            hop_i[0] += 1
            return {"ok": True}

        out = fast_step.run_fast_steps(
            "walk",
            max_steps=10,
            dry_run=False,
            reader=fake_reader,
            dispatcher=fake_disp,
            dest="2509,3636,0",
            hop_planner=fake_planner,
            entities_reader=lambda: [],
            clock=lambda: now[0],
            sleeper=lambda dt: now.__setitem__(0, now[0] + dt),
        )
        self.assertEqual(out["status"], "stuck", out)
        self.assertEqual(out["reason"], "walk_oscillation_detected")
        self.assertEqual(out["hops_executed"], 3)


if __name__ == "__main__":
    unittest.main()
