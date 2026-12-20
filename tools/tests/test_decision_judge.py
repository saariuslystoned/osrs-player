"""Unit and replay tests for tools.decision_judge (strictly offline, zero credentials)."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from tools.decision_judge import (
    DecisionJudge,
    OracleDecideClient,
    apply_confidence_gate,
    build_openai_decisions_payload,
    build_osrs_template,
    compute_calibration_metrics,
    filter_legal_candidates,
    find_oracle_bin,
    resolve_route,
)


class DecisionJudgeTests(unittest.TestCase):
    def test_route_resolution_and_security_guards(self) -> None:
        r = resolve_route("auto", env={"OSRS_JUDGE_DISABLED": "1", "OPENAI_API_KEY": "sk-test"})
        self.assertEqual(r.provider, "none")
        self.assertEqual(r.reason, "disabled")

        # Oracle Decide broker priority when available (no keys in shell!)
        r_oracle = resolve_route(
            "auto",
            env={"OSRS_ORACLE_DISABLED": "0", "OSRS_ORACLE_BIN": "/bin/sh"},
            oracle_status_fn=lambda p: {"ok": True, "openai_ready": True, "jev_ready": True, "default_model": "gpt-6-luna", "fallback_model": "jev-1.13.0"},
        )
        self.assertEqual(r_oracle.provider, "oracle_decide")
        self.assertEqual(r_oracle.key_source, "oracle-broker")

        r_bad = resolve_route("kev", env={"TYPESAFE_BASE_URL": "https://evil.example.com"})
        self.assertEqual(r_bad.provider, "none")
        self.assertEqual(r_bad.reason, "non_loopback_typesafe_base_url")

        r_kev = resolve_route(
            "auto",
            env={"TYPESAFE_BASE_URL": "http://127.0.0.1:8080", "OPENAI_API_KEY": "sk-test", "OSRS_ORACLE_DISABLED": "1"},
        )
        self.assertEqual(r_kev.provider, "kev_local")
        self.assertEqual(r_kev.endpoint, "http://127.0.0.1:8080/v1/systemone")

        r_vis = resolve_route(
            "auto",
            require_vision=True,
            env={"TYPESAFE_BASE_URL": "http://127.0.0.1:8080", "OPENAI_API_KEY": "sk-test"},
        )
        self.assertEqual(r_vis.provider, "openai_decisions")
        self.assertTrue(r_vis.supports_vision)
        self.assertNotIn("sk-test", repr(r_vis))
        self.assertNotIn("sk-test", json.dumps(r_vis.public_info()))

    def test_oracle_decide_broker_single_and_persistent_ndjson(self) -> None:
        class FakeOracleClient:
            def __init__(self):
                self.calls = []

            def decide(self, req, *, timeout_s=6.0):
                self.calls.append(req)
                return {
                    "ok": True,
                    "provider": "jev",
                    "fallback_from": "openai",
                    "model": "jev-1.13.0",
                    "elapsed_ms": 42,
                    "cost_usd": 0.00012,
                    "usage": {"input": 300, "cachedInput": 50, "output": 20},
                    "answers": {
                        "dialogue_choice": {
                            "type": "choice",
                            "choice": "opt_1",
                            "confidence": 0.92,
                            "probabilities": {"opt_1": 0.92, "abstain": 0.08},
                        }
                    },
                }

            def close(self):
                pass

        fake_client = FakeOracleClient()
        with tempfile.TemporaryDirectory() as td:
            cal_log = Path(td) / "cal.jsonl"
            judge = DecisionJudge(
                provider="auto",
                oracle_client=fake_client,
                oracle_status_fn=lambda p: {"ok": True, "openai_ready": True, "jev_ready": True, "default_model": "gpt-6-luna", "fallback_model": "jev-1.13.0"},
                calibration_log=cal_log,
                env={"OSRS_ORACLE_BIN": "/bin/sh"},
            )
            out = judge.evaluate_template(
                "dialogue_select",
                {"goal": "Start quest", "dialogue": {"options": [{"key": 1, "text": "Sure"}]}},
            )
            self.assertEqual(out["status"], "ok")
            self.assertEqual(out["provenance"]["provider"], "oracle_decide")
            self.assertEqual(out["provenance"]["sub_provider"], "jev")
            self.assertEqual(out["provenance"]["fallback_from"], "openai")
            self.assertEqual(out["gate"]["gated_action"], "opt_1")
            self.assertTrue(out["gate"]["should_execute"])
            self.assertEqual(len(fake_client.calls), 1)
            self.assertEqual(fake_client.calls[0]["caller"], "osrs-player")
            lines = cal_log.read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(lines), 1)
            self.assertEqual(json.loads(lines[0])["sub_provider"], "jev")

    def test_oracle_decide_persistent_serve_dry_run(self) -> None:
        obin = find_oracle_bin()
        if obin is None:
            self.skipTest("decision-oracle decide binary not present")
        client = OracleDecideClient(obin, persistent=True, dry_run=True)
        try:
            req = {
                "state": {"goal": "dry-run serve test"},
                "questions": {"q1": {"type": "choice", "instructions": "Pick one", "criteria": {"a": "A", "abstain": "Abstain"}}},
                "provider": "auto",
                "caller": "osrs-player",
            }
            r1 = client.decide(req)
            r2 = client.decide(req)
            self.assertTrue(r1["ok"] and r1["dry_run"])
            self.assertTrue(r2["ok"] and r2["dry_run"])
            self.assertEqual(r1["id"], "osrs-1")
            self.assertEqual(r2["id"], "osrs-2")
        finally:
            client.close()

    def test_legal_filter_prevents_prayer_lv9_fatal_trap(self) -> None:
        state = {
            "player": {"hp": 5, "max_hp": 11, "prayer": 9, "prayer_level": 9},
            "inventory_food": [{"name": "Trout", "qty": 2}],
        }
        criteria = {
            "toggle_protect_melee": "Turn on Protect from Melee",
            "eat_trout": "Eat Trout",
            "continue_attack": "Keep attacking",
        }
        legal, stripped = filter_legal_candidates(state, criteria)
        self.assertNotIn("toggle_protect_melee", legal)
        self.assertIn("toggle_protect_melee", stripped)
        self.assertIn("eat_trout", legal)
        self.assertIn("abstain", legal)

        state_43 = {"player": {"prayer": 15, "prayer_level": 43}}
        legal43, stripped43 = filter_legal_candidates(state_43, criteria)
        self.assertIn("toggle_protect_melee", legal43)
        self.assertEqual(stripped43, {})

        state_0pts = {"player": {"prayer": 0, "prayer_level": 43}}
        legal0, stripped0 = filter_legal_candidates(state_0pts, criteria)
        self.assertNotIn("toggle_protect_melee", legal0)
        self.assertEqual(stripped0["toggle_protect_melee"], "prayer_points_depleted")

    def test_legal_filter_blocks_stale_or_overbudget_ge_confirm(self) -> None:
        stale_state = {"rpc_stale_ms": 14500, "ge": {"setup": None}, "budget_cap": 2_800_000}
        legal, stripped = filter_legal_candidates(stale_state, {"confirm_offer": "Click Confirm", "edit_price": "Edit"})
        self.assertNotIn("confirm_offer", legal)
        self.assertIn("stale_rpc", stripped["confirm_offer"])

        over_budget = {
            "rpc_stale_ms": 50,
            "ge": {"setup": {"offer_price": 3_500_000, "offer_qty": 1}},
            "budget_cap": 2_800_000,
        }
        legal2, stripped2 = filter_legal_candidates(over_budget, {"confirm_ge_offer": "Confirm"})
        self.assertNotIn("confirm_ge_offer", legal2)
        self.assertIn("exceeds_cap", stripped2["confirm_ge_offer"])

    def test_confidence_and_high_stakes_gates(self) -> None:
        g = apply_confidence_gate({"choice": "abstain", "confidence": 0.99})
        self.assertTrue(g["escalate"])
        self.assertFalse(g["should_execute"])

        g_low = apply_confidence_gate({"choice": "use_bank_search", "confidence": 0.74})
        self.assertTrue(g_low["escalate"])

        g_ok = apply_confidence_gate({"choice": "use_bank_search", "confidence": 0.86})
        self.assertTrue(g_ok["should_execute"])
        self.assertEqual(g_ok["gated_action"], "use_bank_search")

        g_hs_low = apply_confidence_gate({"choice": "confirm_offer", "confidence": 0.88})
        self.assertTrue(g_hs_low["escalate"])
        g_hs_noguard = apply_confidence_gate(
            {"choice": "confirm_offer", "confidence": 0.98}, deterministic_guard_ok=False
        )
        self.assertTrue(g_hs_noguard["escalate"])
        g_hs_ok = apply_confidence_gate({"choice": "confirm_offer", "confidence": 0.96}, deterministic_guard_ok=True)
        self.assertTrue(g_hs_ok["should_execute"])

    def test_openai_decisions_wire_and_multimodal_image(self) -> None:
        captured = {}

        def fake_post(url: str, headers: dict, body: bytes, timeout_s: float):
            captured["url"] = url
            captured["body"] = json.loads(body.decode("utf-8"))
            resp = {
                "model": "gpt-6-luna",
                "answers": [
                    {"name": "visual_state_matches", "type": "predicate", "probability": 0.94},
                    {
                        "name": "visual_action",
                        "type": "choice",
                        "choice": "proceed_expected_control",
                        "confidence": 0.92,
                        "probabilities": {
                            "proceed_expected_control": 0.94,
                            "close_blocking_modal": 0.04,
                            "abstain": 0.02,
                        },
                    },
                ],
                "usage": {"input_tokens": 812, "output_tokens": 0},
            }
            return 200, json.dumps(resp).encode("utf-8")

        with tempfile.TemporaryDirectory() as td:
            img = Path(td) / "crop.png"
            img.write_bytes(b"\x89PNG\r\n\x1a\nfakepng")
            cal_log = Path(td) / "cal.jsonl"
            judge = DecisionJudge(
                provider="openai",
                http_post=fake_post,
                env={"OPENAI_API_KEY": "sk-unit-test"},
                calibration_log=cal_log,
            )
            out = judge.evaluate_template("widget_visual_check", {"goal": "Verify Shop 300 stock"}, image_path=img)
            self.assertEqual(out["status"], "ok")
            self.assertEqual(out["provenance"]["provider"], "openai_decisions")
            self.assertEqual(out["gate"]["gated_action"], "proceed_expected_control")
            self.assertTrue(out["gate"]["should_execute"])
            self.assertIsInstance(captured["body"]["input"], list)
            self.assertIn("data:image/png;base64,", captured["body"]["input"][0]["content"][1]["image_url"])
            lines = cal_log.read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(lines), 1)
            self.assertNotIn("sk-unit-test", lines[0])
            self.assertEqual(cal_log.stat().st_mode & 0o777, 0o600)

    def test_typesafe_jev_wire_and_credential_echo_rejection(self) -> None:
        def fake_jev_ok(url: str, headers: dict, body: bytes, timeout_s: float):
            payload = json.loads(body.decode("utf-8"))
            self.assertEqual(payload["questions"]["action_succeeded"]["type"], "noul")
            resp = {
                "model": "jev-1.13.0",
                "answers": {
                    "action_succeeded": {"type": "noul", "noul": 0.08},
                    "next_action": {
                        "type": "choice",
                        "choice": "retry_exact_box",
                        "confidence": 0.91,
                        "probabilities": {
                            "continue_plan": 0.02,
                            "retry_exact_box": 0.93,
                            "reobserve_state": 0.04,
                            "abstain": 0.01,
                        },
                    },
                },
                "usage": {"input_tokens": 550, "output_tokens": 70},
            }
            return 200, json.dumps(resp).encode("utf-8")

        judge = DecisionJudge(provider="jev", http_post=fake_jev_ok, env={"TYPESAFE_API_KEY": "ts-secret-123"})
        out = judge.evaluate_template("verify_post_action", {"goal": "Open price prompt", "state_changed": False})
        self.assertEqual(out["status"], "ok")
        self.assertEqual(out["gate"]["gated_action"], "retry_exact_box")

        def fake_echo(url: str, headers: dict, body: bytes, timeout_s: float):
            return 200, b'{"error":"bad key ts-secret-123"}'

        judge_echo = DecisionJudge(provider="jev", http_post=fake_echo, env={"TYPESAFE_API_KEY": "ts-secret-123"})
        out_echo = judge_echo.evaluate_template("verify_post_action", {"goal": "x"})
        self.assertEqual(out_echo["status"], "unavailable")
        self.assertEqual(out_echo["reason"], "credential_echo_rejected")
        self.assertTrue(out_echo["gate"]["escalate"])

    def test_all_nine_templates_and_calibration_metrics(self) -> None:
        sample_state = {
            "goal": "Test",
            "visible_rows": [{"idx": 0, "name": "Monk's robe", "item_id": 542}],
            "dialogue": {"options": [{"key": 1, "text": "Yes"}]},
        }
        for tpl in (
            "verify_post_action",
            "stuck_loop_triage",
            "ge_search_disambiguate",
            "ge_reprice_or_limit",
            "dialogue_select",
            "door_obstacle_triage",
            "bank_withdraw_triage",
            "random_event_triage",
            "widget_visual_check",
        ):
            qs, _ = build_osrs_template(tpl, sample_state)
            payload = build_openai_decisions_payload(sample_state, qs)
            self.assertGreaterEqual(len(payload["questions"]), 1)

        metrics = compute_calibration_metrics(
            [
                {"verified_correct": True, "prob_pred": 0.95, "confidence": 0.93},
                {"verified_correct": True, "prob_pred": 0.85, "confidence": 0.82},
                {"verified_correct": False, "prob_pred": 0.60, "confidence": 0.55},
            ]
        )
        self.assertEqual(metrics["n_labeled"], 3)
        self.assertAlmostEqual(metrics["accuracy"], 0.6667, places=3)
        self.assertEqual(metrics["thresholds"]["0.80"]["accuracy"], 1.0)

    def test_cp1_oracle_bridge_allowlist_and_fallback_resolution(self) -> None:
        import os
        import subprocess
        from decision_judge import ORACLE_CP1_BRIDGE

        self.assertTrue(ORACLE_CP1_BRIDGE.is_file())
        self.assertTrue(os.access(ORACLE_CP1_BRIDGE, os.X_OK))
        res_syntax = subprocess.run(["sh", "-n", str(ORACLE_CP1_BRIDGE)], capture_output=True, text=True)
        self.assertEqual(res_syntax.returncode, 0, res_syntax.stderr)

        # Reject non-decide commands and disallowed flags (zero command injection)
        bad_cmd = subprocess.run([str(ORACLE_CP1_BRIDGE), "sh", "-c", "id"], capture_output=True, text=True)
        self.assertEqual(bad_cmd.returncode, 2)
        bad_flag = subprocess.run([str(ORACLE_CP1_BRIDGE), "decide", "--exec=id"], capture_output=True, text=True)
        self.assertEqual(bad_flag.returncode, 2)

        # When local decision-oracle is unready and OSRS_ORACLE_CP1=1, resolve_route falls back cleanly to osrs-judge-bridge!
        probed: list[str] = []

        def fake_status(p: Path):
            probed.append(p.name)
            if p.name == "osrs-judge-bridge":
                return {
                    "ok": True,
                    "openai_ready": True,
                    "jev_ready": True,
                    "default_model": "gpt-6-luna",
                    "fallback_model": "jev-1.13.0",
                }
            return {"ok": True, "openai_ready": False, "jev_ready": False}

        route = resolve_route("auto", env={"OSRS_ORACLE_CP1": "1"}, oracle_status_fn=fake_status)
        self.assertEqual(route.provider, "oracle_decide")
        self.assertEqual(route.key_source, "osrs-judge-bridge")
        self.assertEqual(route.model, "gpt-6-luna")
        self.assertIn("osrs-judge-bridge", probed)


if __name__ == "__main__":
    unittest.main()
