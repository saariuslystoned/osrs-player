"""Unit and real-OMP-replay tests for tools.verified_click (strictly offline)."""

from __future__ import annotations

import json
import unittest
from unittest.mock import patch

from tools import cua_backend
from tools.decision_judge import DecisionJudge
from tools.verified_click import (
    ClickTarget,
    _cli,
    build_cua_run_steps,
    cua_dispatcher,
    evaluate_predicate,
    project_canvas_box_to_pixels,
    summarize_delta,
    validate_predicates,
    verified_click,
)


def _snap(
    *,
    tick: int = 2771,
    logged_in: bool = True,
    stale_ms: int = 20,
    stretched: bool = False,
    prompt_open: bool = False,
    ge_open: bool = True,
    ge_mode: str = "setup_buy",
    offer_price: int = 2800,
    slot_state: str = "EMPTY",
    qty_sold: int = 0,
    menu_open: bool = False,
    bank_open: bool = False,
    tile=(3163, 3487, 0),
    chat=None,
):
    return {
        "tick": tick,
        "logged_in": logged_in,
        "stale_ms": stale_ms,
        "window": {
            "stretched": stretched,
            "canvas_size": [765, 503],
            "window_bounds": [100, 50, 765, 503],
            "canvas_origin_in_window": [0, 28],
        },
        "player": {"x": tile[0], "y": tile[1], "plane": tile[2]},
        "input_prompt": {"open": True, "title": "Set a price:"} if prompt_open else None,
        "ge": {
            "open": ge_open,
            "mode": ge_mode,
            "setup": {"active": True, "offer_type": "buy", "selected_item_id": 20220, "offer_qty": 1, "offer_price": offer_price},
            "slots": [{"slot": 0, "state": slot_state, "item_id": 20220, "qty_sold": qty_sold, "price": offer_price}],
        },
        "bank": {"open": bank_open},
        "menu": {"open": menu_open},
        "dialogue": {"open": False, "kind": None, "dialogue_hash": None},
        "inventory": [{"id": 995, "qty": 100000}],
        "recent_chat": list(chat or []),
        "last_selection": None,
    }


class VerifiedClickTests(unittest.TestCase):
    def test_canvas_box_projection_and_window_move_guard(self) -> None:
        win = {"window_bounds": [100, 50, 765, 503], "canvas_origin_in_window": [0, 28]}
        geom = {"logical_bounds": [[100, 50], [765, 503]], "image_size_pixels": {"width": 1530, "height": 1006}}
        px, py = project_canvas_box_to_pixels((250, 200, 20, 20), win, geom)
        self.assertEqual((px, py), (520, 476))

        moved_geom = {"logical_bounds": [[120, 50], [765, 503]], "image_size_pixels": {"width": 1530, "height": 1006}}
        with self.assertRaises(ValueError):
            project_canvas_box_to_pixels((250, 200, 20, 20), win, moved_geom)

    def test_build_cua_run_steps_3click_combat_batch(self) -> None:
        win = {"window_bounds": [100, 50, 765, 503], "canvas_origin_in_window": [0, 28]}
        batch = build_cua_run_steps(
            [
                ClickTarget(canvas_box=(580, 260, 24, 24), label="protect_melee"),
                ClickTarget(canvas_box=(610, 310, 32, 32), label="eat_shark"),
                ClickTarget(canvas_box=(540, 120, 26, 26), label="spec_orb"),
            ],
            win,
            pid=4242,
            window_id=9001,
        )
        self.assertEqual(batch["schema"], "cua_driver.run_steps.v1")
        self.assertEqual(len(batch["steps"]), 3)
        self.assertEqual((batch["steps"][0]["x"], batch["steps"][0]["y"]), (692, 350))
        self.assertEqual(batch["steps"][1]["action"], "click")

    def test_cua_dispatcher_uses_cua_backend(self) -> None:
        snap = _snap()
        frame = {"pid": 25411, "window_id": 51077, "bounds": [100, 50, 765, 503], "screenshot_width": 765, "screenshot_height": 503}
        with patch.object(cua_backend, "is_available", return_value=True), \
             patch.object(cua_backend, "resolve_runelite_window", return_value=frame), \
             patch.object(cua_backend, "click", return_value={"effect": "unverifiable"}) as mock_click:
            res = cua_dispatcher(ClickTarget(button="right", canvas_box=(100, 100, 20, 20), label="ge_btn"), snap)
        self.assertEqual(res["backend"], "cua")
        mock_click.assert_called_once_with(25411, 51077, 110, 138, button="right")

    def test_predicates_and_compact_delta(self) -> None:
        b = _snap(tick=2796, slot_state="EMPTY", qty_sold=0, chat=["Welcome to Old School RuneScape."])
        a = _snap(tick=2800, slot_state="BOUGHT", qty_sold=1, prompt_open=True, tile=(3164, 3487, 1), chat=["Welcome to Old School RuneScape.", "The door is locked."])
        self.assertTrue(evaluate_predicate("prompt_open", b, a))
        self.assertTrue(evaluate_predicate("ge_filled", b, a))
        self.assertTrue(evaluate_predicate("ge_slot_changed", b, a))
        self.assertTrue(evaluate_predicate("tile_moved", b, a))
        self.assertTrue(evaluate_predicate("plane_changed", b, a))
        self.assertTrue(evaluate_predicate("chat=door is locked", b, a))
        delta = summarize_delta(b, a)
        self.assertTrue(delta["state_changed"])
        self.assertIn("ge", delta["changed_fields"])
        self.assertIn("input_prompt", delta["changed_fields"])

    def test_precheck_aborts_on_stale_or_logged_out_or_stretched(self) -> None:
        tgt = ClickTarget(canvas_box=(250, 200, 20, 20), label="price_box")
        out_stale = verified_click(tgt, ["prompt_open"], reader=lambda: _snap(stale_ms=5000), dry_run=True)
        self.assertEqual(out_stale["status"], "aborted_precheck")
        self.assertIn("stale_rpc", out_stale["reason"])

        out_str = verified_click(tgt, ["prompt_open"], reader=lambda: _snap(stretched=True), dry_run=True)
        self.assertEqual(out_str["status"], "aborted_precheck")
        self.assertEqual(out_str["reason"], "window_stretched")

    def test_happy_path_verifies_deterministically_with_zero_judge_calls(self) -> None:
        snaps = iter([_snap(tick=2771, prompt_open=False), _snap(tick=2772, prompt_open=False), _snap(tick=2773, prompt_open=True)])
        dispatched = []
        now = [0.0]

        def fake_clock():
            return now[0]

        def fake_sleep(dt):
            now[0] += dt

        judge_called = [False]

        def fail_if_called(*args, **kwargs):
            judge_called[0] = True
            raise AssertionError("Judge must not be called on verified happy path")

        judge = DecisionJudge(provider="openai", http_post=fail_if_called, env={"OPENAI_API_KEY": "sk-test"})
        out = verified_click(
            ClickTarget(canvas_box=(255, 205, 16, 16), label="ge_price_box"),
            ["prompt_open"],
            reader=lambda: next(snaps),
            dispatcher=lambda t, b: dispatched.append(t.label) or {"dispatched": True},
            judge=judge,
            clock=fake_clock,
            sleeper=fake_sleep,
            timeout_s=2.0,
        )
        self.assertEqual(out["status"], "verified")
        self.assertEqual(out["matched_predicate"], "prompt_open")
        self.assertFalse(out["judge_invoked"])
        self.assertFalse(judge_called[0])
        self.assertEqual(dispatched, ["ge_price_box"])

    def test_omp_replay_unverified_click_invokes_tier1_judge_and_stuck_escalation(self) -> None:
        now = [0.0]

        def fake_clock():
            return now[0]

        def fake_sleep(dt):
            now[0] += dt

        def fake_openai_verify(url, headers, body, timeout_s):
            return 200, json.dumps(
                {
                    "model": "gpt-6-luna",
                    "answers": [
                        {"name": "action_succeeded", "type": "predicate", "probability": 0.06},
                        {
                            "name": "next_action",
                            "type": "choice",
                            "choice": "retry_exact_box",
                            "confidence": 0.91,
                            "probabilities": {
                                "continue_plan": 0.01,
                                "retry_exact_box": 0.93,
                                "reobserve_state": 0.05,
                                "abstain": 0.01,
                            },
                        },
                    ],
                    "usage": {"input_tokens": 410, "output_tokens": 0},
                }
            ).encode("utf-8")

        judge1 = DecisionJudge(provider="openai", http_post=fake_openai_verify, env={"OPENAI_API_KEY": "sk-test"})
        out1 = verified_click(
            ClickTarget(canvas_box=(255, 205, 16, 16), label="ge_price_box"),
            ["prompt_open"],
            reader=lambda: _snap(tick=2774, prompt_open=False),
            dispatcher=lambda t, b: {"dispatched": True},
            judge=judge1,
            clock=fake_clock,
            sleeper=fake_sleep,
            timeout_s=0.3,
        )
        self.assertEqual(out1["status"], "unverified")
        self.assertTrue(out1["judge_invoked"])
        self.assertEqual(out1["judge_template"], "verify_post_action")
        self.assertEqual(out1["judge"]["gate"]["gated_action"], "retry_exact_box")

        now[0] = 0.0

        def fake_openai_stuck(url, headers, body, timeout_s):
            return 200, json.dumps(
                {
                    "model": "gpt-6-luna",
                    "answers": [
                        {"name": "stuck_severity", "type": "score", "score": 2.2, "confidence": 0.95, "probabilities": [0, 0, 0.8, 0.2]},
                        {
                            "name": "recovery_action",
                            "type": "choice",
                            "choice": "use_direct_rpc_box",
                            "confidence": 0.96,
                            "probabilities": {
                                "use_direct_rpc_box": 0.97,
                                "reposition_camera_or_tile": 0.01,
                                "retry_once": 0.01,
                                "abstain": 0.01,
                            },
                        },
                    ],
                    "usage": {"input_tokens": 480, "output_tokens": 0},
                }
            ).encode("utf-8")

        judge2 = DecisionJudge(provider="openai", http_post=fake_openai_stuck, env={"OPENAI_API_KEY": "sk-test"})
        out2 = verified_click(
            ClickTarget(button="right", canvas_box=(418, 88, 68, 20), label="collect_btn"),
            ["menu_open"],
            history=[{"cmd": "right", "status": "unverified"}, {"cmd": "menu-row", "status": "error"}],
            reader=lambda: _snap(tick=2810, menu_open=False),
            dispatcher=lambda t, b: {"dispatched": True},
            judge=judge2,
            clock=fake_clock,
            sleeper=fake_sleep,
            timeout_s=0.3,
        )
        self.assertEqual(out2["status"], "unverified")
        self.assertEqual(out2["judge_template"], "stuck_loop_triage")
        self.assertEqual(out2["judge"]["gate"]["gated_action"], "use_direct_rpc_box")

    def test_raw_rpc_player_tile_origin_and_new_predicates(self) -> None:
        raw_b = {
            "logged_in": True,
            "stale_ms": 5,
            "tick": 6100,
            "window": {"stretched": False, "canvas_size": [765, 503], "window_bounds": [333, 33, 1038, 531], "origin": [0, 28]},
            "player": {"tile": [2952, 3220, 0], "dest_remaining": 0, "animation": -1, "is_idle": True},
            "inventory": [],
            "menu": {"open": False},
            "dialogue": {"open": False, "kind": "closed", "dialogue_hash": None},
            "recent_chat": [],
            "last_selection": None,
        }
        raw_a = {
            **raw_b,
            "tick": 6105,
            "player": {"tile": [11101, 2011, 1], "dest_remaining": 4, "animation": 3705, "is_idle": False},
        }
        self.assertTrue(evaluate_predicate("tile_moved", raw_b, raw_a))
        self.assertTrue(evaluate_predicate("player_tile_changed", raw_b, raw_a))
        self.assertTrue(evaluate_predicate("plane_changed", raw_b, raw_a))
        self.assertTrue(evaluate_predicate("moving", raw_b, raw_a))
        self.assertFalse(evaluate_predicate("idle", raw_b, raw_a))
        self.assertTrue(evaluate_predicate("idle", raw_a, raw_b))

        delta = summarize_delta(raw_b, raw_a)
        self.assertEqual(delta["after_rpc"]["player_tile"], (11101, 2011, 1))
        self.assertIn("player_tile", delta["changed_fields"])

        px, py = cua_backend.canvas_box_to_cua_xy(
            [180, 127, 12, 12],
            raw_b["window"],
            {"bounds": [333, 33, 1038, 531], "screenshot_width": 1366, "screenshot_height": 699},
        )
        self.assertEqual((px, py), (245, 212))
        batch = build_cua_run_steps([ClickTarget(canvas_box=(10, 10, 4, 4))], raw_b["window"], pid=1, window_id=2)
        self.assertEqual((batch["steps"][0]["x"], batch["steps"][0]["y"]), (345, 73))

    def test_preclick_predicate_validation_and_cua_unavailable_reason(self) -> None:
        dispatched = []
        with self.assertRaises(ValueError):
            validate_predicates(["not_a_predicate"])
        with self.assertRaises(ValueError):
            verified_click(
                ClickTarget(canvas_box=(10, 10, 10, 10)),
                ["not_a_predicate"],
                reader=lambda: _snap(),
                dispatcher=lambda t, b: dispatched.append(True) or {},
            )
        self.assertEqual(dispatched, [])

        import io
        from contextlib import redirect_stdout
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = _cli(["--box", "10,10,10,10", "--until", "bad_pred", "--dry-run"])
        self.assertEqual(rc, 2)
        err_json = json.loads(buf.getvalue())
        self.assertEqual(err_json["status"], "invalid_args")
        self.assertIn("tile_moved", err_json["valid_predicates"])

        with patch.object(cua_backend, "is_available", return_value=False), \
             patch.object(cua_backend, "availability_detail", return_value=(False, "timeout_4.0s")):
            dry = verified_click(
                ClickTarget(canvas_box=(10, 10, 10, 10)),
                ["menu_open"],
                reader=lambda: _snap(),
                dry_run=True,
            )
        self.assertEqual(dry["backend"], "peekaboo")
        self.assertEqual(dry["cua_unavailable_reason"], "timeout_4.0s")

    def test_cua_session_warm_retry_foreground_default_and_run_steps_errors(self) -> None:
        import os, tempfile
        from pathlib import Path
        from tools import rs_pointer

        # 1. Persistent session + run_steps click routing + foreground_fallback + auto-retry on window_never_read
        calls = []

        def fake_call(tool, args=None, *, timeout=12.0, screenshot_out=None):
            calls.append((tool, dict(args or {})))
            if tool == "run_steps" and len([c for c in calls if c[0] == "run_steps"]) == 1:
                raise ValueError('cua-driver run_steps failed: {"code":"screenshot_context_missing","reason":"window_never_read"}')
            if tool == "get_window_state":
                return {"screenshot_width": 1366, "screenshot_height": 699, "capture_id": "cap_warm_1", "window_bounds": {"x": 333, "y": 33, "width": 1038, "height": 531}}
            return {
                "executed": 1,
                "failed_step": None,
                "ok": True,
                "steps": [{"index": 0, "ok": True, "message": "Sent, effect not verified: Posted click at screen-point (759,339)."}],
            }

        with tempfile.TemporaryDirectory() as td_cache, \
             patch.object(cua_backend, "DEFAULT_FRAME_CACHE", Path(td_cache) / "frame.json"), \
             patch.dict(os.environ, {}, clear=False):
            os.environ.pop("OSRS_CUA_DELIVERY_MODE", None)
            os.environ.pop("OSRS_CUA_NO_FOCUS", None)
            self.assertEqual(cua_backend.default_delivery_mode(), "foreground")
            with patch.object(cua_backend, "call", side_effect=fake_call):
                res = cua_backend.click(25411, 51077, 805, 282, button="left")
        self.assertEqual(res["effect"], "unverifiable")
        self.assertEqual([c[0] for c in calls], ["run_steps", "get_window_state", "run_steps"])
        self.assertEqual(calls[0][1]["delivery_mode"], "foreground")
        self.assertIs(calls[0][1]["foreground_fallback"], True)
        self.assertEqual(calls[0][1]["delay_ms"], 0)
        self.assertEqual(calls[0][1]["steps"], [{"tool": "click", "args": {"x": 805, "y": 282, "button": "left", "post_action_wait": "none"}}])
        self.assertEqual(calls[0][1]["session"], "osrs-player")
        self.assertEqual(calls[1][1]["session"], "osrs-player")

        # 1b. right / double / right-drag / background click dispatch shape via run_steps
        btn_calls = []
        with patch.object(cua_backend, "call", side_effect=lambda t, a=None, **kw: btn_calls.append((t, a)) or {"ok": True, "executed": 1, "steps": [{"ok": True, "message": "dispatched"}]}):
            r_right = cua_backend.click(25411, 51077, 562, 357, button="right", delivery_mode="foreground")
            r_double = cua_backend.click(25411, 51077, 562, 357, button="double", delivery_mode="background")
            r_drag = cua_backend.click(25411, 51077, 562, 357, button="right-drag", delivery_mode="foreground")
        self.assertEqual(r_right["effect"], "dispatched")
        self.assertEqual(r_double["effect"], "dispatched")
        self.assertEqual(r_drag["effect"], "dispatched")
        self.assertEqual(btn_calls[0][1]["steps"][0], {
            "tool": "drag",
            "args": {"button": "right", "from_x": 562, "from_y": 357, "to_x": 563, "to_y": 357, "steps": 2, "duration_ms": 80},
        })
        self.assertIs(btn_calls[0][1]["foreground_fallback"], True)
        self.assertEqual(btn_calls[1][1]["steps"][0]["tool"], "double_click")
        self.assertNotIn("foreground_fallback", btn_calls[1][1])
        self.assertEqual(btn_calls[2][1]["steps"][0]["tool"], "drag")

        # 1b-2. build_cua_steps also routes right clicks via 1px right-drag and clamps at right edge
        batch_steps = cua_backend.build_cua_steps(
            [
                {"action": "click_box", "box": [563, 213, 36, 32], "button": "right"},
                {"action": "right_click", "x": 1037, "y": 300, "space": "window"},
            ],
            {"canvas_size": [765, 503], "stretched": False, "origin": [0, 28]},
            {"bounds": [332, 68, 1038, 531], "screenshot_width": 1366, "screenshot_height": 699},
        )
        self.assertEqual(batch_steps[0]["tool"], "drag")
        self.assertEqual(batch_steps[0]["args"]["button"], "right")
        self.assertEqual(batch_steps[0]["args"]["duration_ms"], 80)
        self.assertEqual(batch_steps[1]["tool"], "drag")
        self.assertLess(batch_steps[1]["args"]["to_x"], 1366)

        # 1c. menu_open predicate rejects unchanged stale open menu and accepts newly changed menu
        stale_menu = {"open": True, "box": [322, 271, 211, 187], "entries": [{"option": "Cancel", "target": ""}]}
        fresh_menu = {"open": True, "box": [327, 244, 201, 187], "entries": [{"option": "Withdraw-1", "target": "Monkfish"}]}
        self.assertFalse(evaluate_predicate("menu_open", {**_snap(), "menu": stale_menu}, {**_snap(), "menu": stale_menu}))
        self.assertTrue(evaluate_predicate("menu_open", {**_snap(), "menu": stale_menu}, {**_snap(), "menu": fresh_menu}))
        self.assertTrue(evaluate_predicate("menu_open", _snap(menu_open=False), {**_snap(), "menu": fresh_menu}))

        # 2. resolve_runelite_window warms when capture_id or session missing
        with tempfile.TemporaryDirectory() as td:
            cache_p = Path(td) / "frame.json"
            cache_p.write_text(json.dumps({"pid": 25411, "window_id": 51077, "bounds": [333, 33, 1038, 531], "screenshot_width": 1366, "screenshot_height": 699}))
            with patch.object(cua_backend, "call", side_effect=[
                {"windows": [{"layer": 0, "is_on_screen": True, "title": "RuneLite - test", "pid": 25411, "window_id": 51077, "bounds": {"x": 333, "y": 33, "width": 1038, "height": 531}}]},
                {"screenshot_width": 1366, "screenshot_height": 699, "capture_id": "cap_warm_2"},
            ]):
                warmed = cua_backend.resolve_runelite_window({"window": {"window_bounds": [333, 33, 1038, 531]}}, cache_path=cache_p)
            self.assertEqual(warmed["capture_id"], "cap_warm_2")
            self.assertEqual(warmed["session"], "osrs-player")

        # 3. Non-truncated run_steps error extraction
        long_obs = "x" * 400
        err_msg = cua_backend._format_cua_error(
            "run_steps",
            json.dumps({"executed": 1, "failed_step": 0, "observation": {"huge": long_obs}, "steps": [{"ok": False, "code": "screenshot_context_missing", "reason": "window_never_read"}]}),
        )
        self.assertIn("window_never_read", err_msg)
        self.assertIn("failed_step", err_msg)

        # 4. verified_click cua_dispatcher gracefully falls back on CUA runtime error (zero traceback)
        with patch.object(cua_backend, "is_available", return_value=True), \
             patch.object(cua_backend, "resolve_runelite_window", return_value={"pid": 25411, "window_id": 51077, "bounds": [100, 50, 765, 503], "screenshot_width": 765, "screenshot_height": 503}), \
             patch.object(cua_backend, "click", side_effect=ValueError("cua-driver click failed: window_never_read")), \
             patch.object(rs_pointer, "window", return_value=(25411, 51077)), \
             patch.object(rs_pointer, "observe", return_value=(Path("/tmp/r.json"), {"geometry": {"logical_bounds": [[100, 50], [765, 503]], "image_size_pixels": {"width": 765, "height": 503}}})), \
             patch.object(rs_pointer, "dispatch", return_value="dispatched_unverified"):
            fb = cua_dispatcher(ClickTarget(canvas_box=(100, 100, 20, 20), label="quest_tab"), _snap())
        self.assertEqual(fb["backend"], "peekaboo")
        self.assertIn("window_never_read", fb["cua_unavailable_reason"])

        # 5. rs_pointer click-box shorthand parsing & identical menu row disambiguation & 180ms default delay
        self.assertEqual(rs_pointer._parse_click_box_args(["593,168,38,36"]), ("left", [593, 168, 38, 36]))
        self.assertEqual(rs_pointer._parse_click_box_args(["right", "593,168,38,36"]), ("right", [593, 168, 38, 36]))
        self.assertEqual(rs_pointer._parse_click_box_args(["left", "593", "168", "38", "36"]), ("left", [593, 168, 38, 36]))

        dup_booths = [
            {"option": "Bank", "target": "<col=ffff>Bank booth</col>", "row_box": [128, 190, 186, 15]},
            {"option": "Bank", "target": "<col=ffff>Bank booth</col>", "row_box": [128, 220, 186, 15]},
        ]
        chosen = rs_pointer._select_menu_match(dup_booths, "Bank Bank booth")
        self.assertEqual(chosen["row_box"], [128, 190, 186, 15])
        with self.assertRaises(ValueError):
            rs_pointer._select_menu_match([
                {"option": "Bank", "target": "Bank booth", "row_box": [1, 1, 10, 10]},
                {"option": "Bank", "target": "Banker", "row_box": [1, 20, 10, 10]},
            ], "Bank")

        import inspect
        self.assertEqual(inspect.signature(cua_backend.run_steps).parameters["delay_ms"].default, 180)
        self.assertEqual(inspect.signature(rs_pointer.batch_steps).parameters["delay_ms"].default, 180)

    def test_extract_vitals_prayer_doses_and_seconds_left_critical_alert(self) -> None:
        from verified_click import count_prayer_doses, extract_vitals_alert

        # Counts unnoted Prayer potion & Super restore doses; skips noted potions.
        inv_snap = _snap()
        inv_snap["inventory"] = [
            {"id": 2434, "name": "Prayer potion(4)", "qty": 1, "noted": False},
            {"id": 141, "name": "Prayer potion(2)", "qty": 1, "noted": False},
            {"id": 3026, "name": "Super restore(3)", "qty": 1, "noted": False},
            {"id": 2435, "name": "Prayer potion(4)", "qty": 10, "noted": True},
            {"id": 7946, "name": "Monkfish", "qty": 1, "noted": False},
        ]
        self.assertEqual(count_prayer_doses(inv_snap), 9)

        # Prayer <= 24 out of combat still includes prayer_doses_remaining & prayer_seconds_left.
        snap_24 = {
            **_snap(),
            "player": {"tile": [3165, 3487, 0], "hp": 11, "max_hp": 11, "prayer": 24, "max_prayer": 43},
            "combat": {"in_combat": False, "attackers": []},
            "inventory": [{"id": 2434, "name": "Prayer potion(4)", "qty": 1}],
        }
        v24 = extract_vitals_alert(snap_24)
        self.assertIsNotNone(v24)
        self.assertEqual(v24["prayer_doses_remaining"], 4)
        self.assertEqual(v24["prayer_seconds_left"], 91)  # round(24 * 3.8)
        self.assertIsNone(v24["alert"])

        # 0 doses + prayer <= 20 in combat -> CRITICAL_0_DOSES_{secs}S_PRAYER_LEFT_FINISH_OR_TELEPORT_NOW.
        snap_crit_combat = {
            **_snap(),
            "player": {"tile": [2575, 3440, 0], "hp": 11, "max_hp": 11, "prayer": 14, "max_prayer": 43},
            "combat": {"in_combat": True, "attackers": [{"name": "Moss giant", "combat_level": 42}]},
            "inventory": [{"id": 7946, "name": "Monkfish", "qty": 1}],
        }
        vc = extract_vitals_alert(snap_crit_combat)
        self.assertIsNotNone(vc)
        self.assertEqual(vc["prayer_doses_remaining"], 0)
        self.assertEqual(vc["prayer_seconds_left"], 53)  # round(14 * 3.8)
        self.assertIn("CRITICAL_0_DOSES_53S_PRAYER_LEFT_FINISH_OR_TELEPORT_NOW", vc["alert"])

        # 0 doses + prayer <= 20 inside dungeon/underground (player_y >= 6400) even out of combat -> CRITICAL alert!
        snap_crit_dungeon = {
            **_snap(),
            "player": {"tile": [2575, 9890, 0], "hp": 11, "max_hp": 11, "prayer": 19, "max_prayer": 43},
            "combat": {"in_combat": False, "attackers": []},
            "inventory": [],
        }
        vd = extract_vitals_alert(snap_crit_dungeon)
        self.assertIsNotNone(vd)
        self.assertEqual(vd["prayer_doses_remaining"], 0)
        self.assertEqual(vd["prayer_seconds_left"], 72)  # round(19 * 3.8)
        self.assertIn("CRITICAL_0_DOSES_72S_PRAYER_LEFT_FINISH_OR_TELEPORT_NOW", vd["alert"])

        # Healthy out of combat with prayer > 24 -> None (no bloat).
        snap_safe = {
            **_snap(),
            "player": {"tile": [3165, 3487, 0], "hp": 11, "max_hp": 11, "prayer": 30, "max_prayer": 43},
            "combat": {"in_combat": False, "attackers": []},
            "inventory": [],
        }
        self.assertIsNone(extract_vitals_alert(snap_safe))

    def test_dedup_bank_batch_steps_live_trout_replay_and_invariants(self) -> None:
        # Exact replay of live L870 batch: Quantity:All + 21 Trout/Burnt fish slots + Search + RAW.
        slots = [
            [647, 249, 36, 32], [689, 249, 36, 32],
            [563, 285, 36, 32], [605, 285, 36, 32], [689, 285, 36, 32],
            [563, 321, 36, 32], [605, 321, 36, 32], [647, 321, 36, 32], [689, 321, 36, 32],
            [563, 357, 36, 32], [605, 357, 36, 32], [647, 357, 36, 32], [689, 357, 36, 32],
            [563, 393, 36, 32], [605, 393, 36, 32], [647, 393, 36, 32], [689, 393, 36, 32],
            [563, 429, 36, 32], [605, 429, 36, 32], [647, 429, 36, 32], [689, 429, 36, 32],
        ]
        inv = [
            {"slot": i + 6, "id": 333 if i % 2 == 0 else 343, "name": "Trout" if i % 2 == 0 else "Burnt fish", "slot_box": b}
            for i, b in enumerate(slots)
        ]
        snap = {
            "bank": {"open": True, "withdraw_mode": "1", "controls": {"deposit_inventory_box": [424, 294, 36, 36]}},
            "inventory": inv,
        }
        steps = (
            [{"action": "click_box", "box": [251, 294, 36, 36]}]
            + [{"action": "click_box", "box": b} for b in slots]
            + [{"action": "click_box", "box": [294, 294, 46, 36]}, {"action": "key", "key": "R"}, {"action": "key", "key": "A"}, {"action": "key", "key": "W"}]
        )
        kept, dropped = cua_backend.dedup_bank_batch_steps(steps, snap)
        self.assertEqual(dropped, 19)  # 21 slots -> 2 unique items (1 Trout + 1 Burnt fish)
        self.assertEqual(len(kept), 7)  # Qty:All + 1 Trout + 1 Burnt fish + Search + R, A, W

        # Non-All mode (withdraw_mode="1") keeps distinct slot clicks untouched!
        steps_one = [{"action": "click_box", "box": slots[0]}, {"action": "click_box", "box": slots[2]}]
        kept_one, dropped_one = cua_backend.dedup_bank_batch_steps(steps_one, snap)
        self.assertEqual((len(kept_one), dropped_one), (2, 0))

        # Already-empty inventory slot while Bank open is skipped.
        empty_steps = [{"action": "click_box", "box": [563, 213, 36, 32]}]
        kept_emp, dropped_emp = cua_backend.dedup_bank_batch_steps(empty_steps, snap)
        self.assertEqual((len(kept_emp), dropped_emp), (0, 1))

        # Bank closed leaves all clicks untouched (e.g. dropping/cooking).
        snap_closed = {"bank": {"open": False}, "inventory": inv}
        kept_cl, dropped_cl = cua_backend.dedup_bank_batch_steps(steps, snap_closed)
        self.assertEqual((len(kept_cl), dropped_cl), (len(steps), 0))

        # Live RuneLite returns slot_box=None while Bank is open (widget 15:3 overlays 149:0).
        # Must synthesize slot boxes from slot index 0..27 and NEVER drop valid item deposits!
        inv_null_box = [
            {"slot": 0, "id": 11109, "name": "Skills necklace(2)", "slot_box": None},
            {"slot": 2, "id": 5341, "name": "Rake", "slot_box": None},
            {"slot": 4, "id": 333, "name": "Trout", "slot_box": None},
            {"slot": 5, "id": 333, "name": "Trout", "slot_box": None},
        ]
        snap_null = {"bank": {"open": True, "withdraw_mode": "1"}, "inventory": inv_null_box}
        dep_clicks = [
            {"action": "click_box", "box": [563, 213, 36, 32]},  # slot 0 (Skills necklace)
            {"action": "click_box", "box": [647, 213, 36, 32]},  # slot 2 (Rake)
            {"action": "click_box", "box": [563, 249, 36, 32]},  # slot 4 (Trout)
        ]
        kept_null, dropped_null = cua_backend.dedup_bank_batch_steps(dep_clicks, snap_null)
        self.assertEqual((len(kept_null), dropped_null), (3, 0))
        # In Quantity:All mode with slot_box=None, duplicate Trout slot 5 IS deduped while slot 4 stays!
        snap_null_all = {"bank": {"open": True, "withdraw_mode": "all"}, "inventory": inv_null_box}
        dep_dup = [
            {"action": "click_box", "box": [563, 249, 36, 32]},  # slot 4 (Trout)
            {"action": "click_box", "box": [605, 249, 36, 32]},  # slot 5 (Trout dup)
        ]
        kept_dup, dropped_dup = cua_backend.dedup_bank_batch_steps(dep_dup, snap_null_all)
        self.assertEqual((len(kept_dup), dropped_dup), (1, 1))

    def test_cli_judge_defaults_off_for_micro_loops(self) -> None:
        from pathlib import Path
        root = Path(__file__).resolve().parents[1]
        for fname in ("verified_click.py", "fast_step.py"):
            src = (root / fname).read_text(encoding="utf-8")
            self.assertIn(
                'parser.add_argument("--judge", choices=["off", "auto", "oracle", "openai", "jev", "kev"], default="off")',
                src,
                fname,
            )


if __name__ == "__main__":
    unittest.main()
