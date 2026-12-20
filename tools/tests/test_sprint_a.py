"""Offline regression tests for Sprint A #3 (pi-player compact receipts/compaction, fail-closed decision_judge) and #4 (interact atan2 camera alignment)."""
from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import unittest

TOOLS_DIR = Path(__file__).resolve().parents[1]
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import decision_judge as dj
import interact


class TestFailClosedDecisionJudge(unittest.TestCase):
    """Sprint A #3: Judge abstention / missing creds / low confidence / errors must NEVER fall through."""

    def test_missing_credentials_fails_closed_no_blind_retry(self) -> None:
        judge = dj.DecisionJudge(
            provider="auto",
            env={},
            allow_keychain=False,
            oracle_status_fn=lambda _p: None,
        )
        res = judge.evaluate_template("verify_post_action", {"tick": 100})
        self.assertEqual(res["status"], "unavailable")
        self.assertIsInstance(res["gate"], dict)
        self.assertFalse(res["gate"]["should_execute"])
        self.assertTrue(res["gate"]["escalate"])
        self.assertFalse(res["gate"]["allow_blind_retry"])
        self.assertTrue(res["gate"]["fail_closed"])
        self.assertEqual(res["gate"]["gated_action"], "escalate")
        ok, reason = dj.is_execution_authorized(res, allowed_actions=["continue_plan", "retry_exact_box"])
        self.assertFalse(ok)
        self.assertIn("no_judge_credentials", reason)

    def test_abstention_blocks_execution_and_cancel_retry_fallthrough(self) -> None:
        class AbstainOracle:
            def decide(self, request, *, timeout_s=5.0):
                return {
                    "ok": True,
                    "provider": "openai",
                    "model": "gpt-5-nano",
                    "answers": {
                        "next_action": {
                            "type": "choice",
                            "choice": "abstain",
                            "confidence": 0.99,
                            "probabilities": {
                                "continue_plan": 0.01,
                                "retry_exact_box": 0.0,
                                "reobserve_state": 0.0,
                                "abstain": 0.99,
                            },
                        },
                        "action_succeeded": {"type": "boolean", "probabilityTrue": 0.1},
                    },
                }

        judge = dj.DecisionJudge(
            provider="oracle",
            env={"ORACLE_BIN": str(Path(__file__))},
            oracle_client=AbstainOracle(),
            oracle_status_fn=lambda _p: {"ok": True, "openai_ready": True, "default_model": "gpt-5-nano"},
        )
        res = judge.evaluate_template("verify_post_action", {"tick": 200})
        self.assertEqual(res["status"], "ok")
        self.assertFalse(res["gate"]["should_execute"])
        self.assertTrue(res["gate"]["escalate"])
        self.assertFalse(res["gate"]["allow_blind_retry"])
        self.assertEqual(res["gate"]["reason"], "judge_abstained")
        verdict = dj.require_verified_gate(res, allowed_actions=["continue_plan", "retry_exact_box"])
        self.assertFalse(verdict["should_execute"])
        self.assertFalse(verdict["allow_blind_retry"])
        self.assertEqual(verdict["gated_action"], "escalate")

    def test_low_confidence_and_high_stakes_guard_fail_closed(self) -> None:
        low = dj.apply_confidence_gate({"choice": "retry_exact_box", "confidence": 0.62})
        self.assertFalse(low["should_execute"])
        self.assertTrue(low["escalate"])
        self.assertFalse(low["allow_blind_retry"])

        nan_conf = dj.apply_confidence_gate({"choice": "continue_plan", "confidence": float("nan")})
        self.assertFalse(nan_conf["should_execute"])
        self.assertEqual(nan_conf["reason"], "invalid_confidence")

        hi = dj.apply_confidence_gate(
            {"choice": "confirm_offer", "confidence": 0.99},
            high_stakes=True,
            deterministic_guard_ok=False,
        )
        self.assertFalse(hi["should_execute"])
        self.assertTrue(hi["escalate"])
        self.assertEqual(hi["reason"], "deterministic_guard_failed")

    def test_boolean_only_question_still_gets_fail_closed_gate(self) -> None:
        class BoolOracle:
            def __init__(self, p_true: float) -> None:
                self.p_true = p_true

            def decide(self, request, *, timeout_s=5.0):
                return {
                    "ok": True,
                    "provider": "openai",
                    "model": "gpt-5-nano",
                    "answers": {
                        "safe_to_confirm": {"type": "boolean", "probabilityTrue": self.p_true},
                    },
                }

        qs = {"safe_to_confirm": {"type": "boolean", "instructions": "Confirm GE draft?"}}
        low_judge = dj.DecisionJudge(
            provider="oracle",
            env={"ORACLE_BIN": str(Path(__file__))},
            oracle_client=BoolOracle(0.55),
            oracle_status_fn=lambda _p: {"ok": True, "openai_ready": True, "default_model": "gpt-5-nano"},
        )
        res_low = low_judge.evaluate({"tick": 1}, qs, high_stakes=True)
        self.assertEqual(res_low["status"], "ok")
        self.assertIsNotNone(res_low["gate"])
        self.assertFalse(res_low["gate"]["should_execute"])
        self.assertTrue(res_low["gate"]["escalate"])
        self.assertFalse(res_low["gate"]["allow_blind_retry"])

        hi_judge = dj.DecisionJudge(
            provider="oracle",
            env={"ORACLE_BIN": str(Path(__file__))},
            oracle_client=BoolOracle(0.96),
            oracle_status_fn=lambda _p: {"ok": True, "openai_ready": True, "default_model": "gpt-5-nano"},
        )
        res_hi = hi_judge.evaluate({"tick": 1}, qs, high_stakes=True, deterministic_guard_ok=True)
        self.assertTrue(res_hi["gate"]["should_execute"])
        self.assertFalse(res_hi["gate"]["escalate"])
        ok, act = dj.is_execution_authorized(res_hi, allowed_actions=["proceed"])
        self.assertTrue(ok)
        self.assertEqual(act, "proceed")

    def test_transport_error_and_allowlist_rejection(self) -> None:
        class BrokenOracle:
            def decide(self, request, *, timeout_s=5.0):
                raise RuntimeError("broker down")

        judge = dj.DecisionJudge(
            provider="oracle",
            env={"ORACLE_BIN": str(Path(__file__))},
            oracle_client=BrokenOracle(),
            oracle_status_fn=lambda _p: {"ok": True, "openai_ready": True, "default_model": "gpt-5-nano"},
        )
        res = judge.evaluate_template("verify_post_action", {"tick": 12})
        self.assertEqual(res["status"], "unavailable")
        self.assertEqual(res["reason"], "oracle_transport_error")
        self.assertFalse(res["gate"]["should_execute"])
        self.assertFalse(res["gate"]["allow_blind_retry"])

        # Action outside caller allowlist is also blocked fail-closed.
        fake_ok = {
            "status": "ok",
            "gate": {
                "gated_action": "cancel_and_retry",
                "should_execute": True,
                "escalate": False,
                "allow_blind_retry": False,
            },
        }
        ok, reason = dj.is_execution_authorized(fake_ok, allowed_actions=["continue_plan"])
        self.assertFalse(ok)
        self.assertIn("action_not_in_allowlist", reason)

    def test_filter_legal_candidates_strips_unverified_ge_draft_and_stale_retry(self) -> None:
        state = {
            "rpc_stale_ms": 2500,
            "ge": {"setup": {"selected_item_id": 0, "offer_qty": 10, "offer_price": 500}},
        }
        legal, stripped = dj.filter_legal_candidates(
            state,
            {
                "confirm_offer": "Confirm GE offer",
                "cancel_and_retry": "Cancel offer and retry",
                "reobserve_state": "Re-read RPC",
            },
        )
        self.assertNotIn("confirm_offer", legal)
        self.assertNotIn("cancel_and_retry", legal)
        self.assertIn("reobserve_state", legal)
        self.assertIn("abstain", legal)
        self.assertIn("confirm_offer", stripped)
        self.assertIn("cancel_and_retry", stripped)

        state_unverified = {
            "rpc_stale_ms": 100,
            "ge": {"setup": {"selected_item_id": 536, "offer_qty": 0, "offer_price": 2500}},
        }
        legal2, stripped2 = dj.filter_legal_candidates(state_unverified, {"confirm_offer": "Confirm"})
        self.assertNotIn("confirm_offer", legal2)
        self.assertEqual(stripped2["confirm_offer"], "invalid_ge_offer_qty")

    def test_readiness_probe_is_secret_free(self) -> None:
        probe = dj.readiness_probe(
            provider="auto",
            env={"OPENAI_API_KEY": "sk-test-secret-do-not-leak"},
            allow_keychain=False,
            oracle_status_fn=lambda _p: None,
        )
        self.assertTrue(probe["ready"])
        self.assertTrue(probe["fail_closed_default"])
        self.assertNotIn("sk-test-secret", json.dumps(probe))


class TestDeterministicCameraAlignment(unittest.TestCase):
    """Sprint A #4: Deterministic atan2 camera yaw/pitch alignment in interact.py."""

    def test_compute_target_yaw_cardinals_and_diagonals(self) -> None:
        origin = (2512, 3466, 0)
        self.assertEqual(interact.compute_target_yaw(origin, (2512, 3476, 0)), 0)     # North
        self.assertEqual(interact.compute_target_yaw(origin, (2502, 3466, 0)), 512)   # West
        self.assertEqual(interact.compute_target_yaw(origin, (2512, 3456, 0)), 1024)  # South
        self.assertEqual(interact.compute_target_yaw(origin, (2522, 3466, 0)), 1536)  # East
        self.assertEqual(interact.compute_target_yaw(origin, (2502, 3476, 0)), 256)   # NW
        self.assertEqual(interact.compute_target_yaw(origin, (2522, 3476, 0)), 1792)  # NE
        self.assertEqual(interact.compute_target_yaw(origin, (2502, 3456, 0)), 768)   # SW
        self.assertEqual(interact.compute_target_yaw(origin, (2522, 3456, 0)), 1280)  # SE
        self.assertIsNone(interact.compute_target_yaw(origin, origin))

    def test_shortest_yaw_delta_wraparound(self) -> None:
        self.assertEqual(interact.shortest_yaw_delta(2000, 20), 68)
        self.assertEqual(interact.shortest_yaw_delta(20, 2000), -68)
        self.assertEqual(interact.shortest_yaw_delta(0, 512), 512)
        self.assertEqual(interact.shortest_yaw_delta(0, 1536), -512)
        self.assertEqual(interact.shortest_yaw_delta(1024, 1024), 0)
        self.assertEqual(abs(interact.shortest_yaw_delta(0, 1024)), 1024)

    def test_drag_plan_stays_inside_viewport_and_signs_match_osrs(self) -> None:
        # Facing North (0), target is West (512) -> delta_yaw = +512 -> drag mouse LEFT (-dx_px).
        plan = interact.compute_camera_drag_plan(
            current_yaw=0,
            current_pitch=200,
            player_tile=(2512, 3466, 0),
            target_tile=(2502, 3466, 0),
            target_pitch=300,
            viewport=(4, 4, 512, 334),
            jau_per_px=4.0,
            pitch_per_px=2.0,
        )
        self.assertFalse(plan["already_aligned"])
        self.assertEqual(plan["target_yaw"], 512)
        self.assertEqual(plan["delta_yaw"], 512)
        self.assertEqual(plan["dx_px"], -128)
        self.assertEqual(plan["dy_px"], 50)
        step = plan["cua_step"]
        self.assertEqual(step["action"], "drag")
        self.assertEqual(step["button"], "middle")
        fx, fy = step["from"]
        tx, ty = step["to"]
        self.assertGreaterEqual(min(fx, tx), 28)
        self.assertLessEqual(max(fx, tx), 492)
        self.assertGreaterEqual(min(fy, ty), 28)
        self.assertLessEqual(max(fy, ty), 314)

    def test_drag_plan_already_aligned_is_noop(self) -> None:
        plan = interact.compute_camera_drag_plan(
            current_yaw=1010,
            current_pitch=300,
            player_tile=(2512, 3466, 0),
            target_tile=(2512, 3456, 0),  # South = 1024, diff = +14 <= 64
            target_pitch=305,
        )
        self.assertTrue(plan["already_aligned"])
        self.assertIsNone(plan["cua_step"])

    def test_extract_camera_yaw_pitch_reads_window_field_and_normalizes_pitch(self) -> None:
        snap = {
            "logged_in": True,
            "player": {"tile": [2531, 3482, 0]},
            "window": {
                "viewport": [4, 4, 512, 334],
                "camera_yaw_pitch": [0, 2368],  # Live RuneLite snapshot shape (2368 % 2048 == 320)
            },
        }
        yaw, pitch = interact._extract_camera_yaw_pitch(snap)
        self.assertEqual((yaw, pitch), (0, 320))

    def test_align_camera_to_tile_mocked_single_drag_and_visibility_check(self) -> None:
        snaps = [
            {
                "logged_in": True,
                "tick": 100,
                "player": {"tile": [2512, 3476, 0]},
                "camera_yaw_pitch": [0, 220],  # facing North; Waterfall Rock 1997 is South (1024)
                "window": {"viewport": [4, 4, 512, 334], "canvas_size": [765, 503]},
            },
            {
                "logged_in": True,
                "tick": 101,
                "player": {"tile": [2512, 3476, 0]},
                "camera_yaw_pitch": [1018, 300],
                "window": {"viewport": [4, 4, 512, 334], "canvas_size": [765, 503]},
            },
        ]
        dispatched: list[list[dict]] = []

        class FakeRpc:
            def snapshot(self):
                return snaps.pop(0)

            def entities(self, *, radius=24, tile=None):
                return {
                    "objects": [
                        {"id": 1997, "name": "Rock", "tile": [2512, 3466, 0], "click_box": [240, 160, 24, 24]},
                    ]
                }

        def fake_runner(steps, *, delay_ms=80, rpc=None):
            dispatched.append(steps)
            return {"step_count": len(steps), "tick": 101}

        res = interact.align_camera_to_tile(
            (2512, 3466, 0),
            target_pitch=300,
            target_entity_id=1997,
            target_name="Rock",
            rpc=FakeRpc(),
            step_runner=fake_runner,
        )
        self.assertEqual(len(dispatched), 1)
        self.assertEqual(dispatched[0][0]["action"], "drag")
        self.assertEqual(dispatched[0][0]["button"], "middle")
        self.assertEqual(res["status"], "aligned")
        self.assertTrue(res["aligned"])
        self.assertTrue(res["target_visible"])
        self.assertEqual(res["matched_entities"][0]["id"], 1997)
        self.assertEqual(res["remaining_yaw_error"], 6)


class TestPiPlayerCompactionAndReceipts(unittest.TestCase):
    """Sprint A #3: pi-player.ts compact receipt trimming + 100/120-turn compaction notices."""

    def test_node_check_passes(self) -> None:
        pi_ts = TOOLS_DIR / "pi-player.ts"
        proc = subprocess.run(["node", "--check", str(pi_ts)], capture_output=True, text=True, check=False)
        self.assertEqual(proc.returncode, 0, msg=proc.stderr or proc.stdout)

    def test_compact_receipts_and_turn_counter_thresholds(self) -> None:
        pi_ts = TOOLS_DIR / "pi-player.ts"
        script = r"""
import {readFileSync} from 'node:fs';
const src = readFileSync(process.argv[1], 'utf8');
const modUrl = 'data:text/javascript;base64,' + Buffer.from(src, 'utf8').toString('base64');
const {compactToolOutput, createTurnTracker} = await import(modUrl);

const bloated = JSON.stringify({
  schema: 'osrs.v1',
  version: '0.3.9',
  ts_ms: 1799999999,
  tick: 4201,
  status: 'ok',
  vitals: {hp: 10, max_hp: 10, prayer: 43, combat: false},
  click_box: [240, 160, 24, 24],
  cua_result: {executed: 1, raw_dump: 'x'.repeat(200)},
  raw_controls: [{id: 1}, {id: 2}],
  window: {
    window_bounds: [0, 0, 765, 503],
    canvas_size: [765, 503],
    stretched: false,
  },
  npcs: Array.from({length: 30}, (_, i) => ({
    id: i + 1,
    name: 'Guard',
    animation: -1,
    pose_animation: -1,
    overhead_text: null,
    tile: [3200 + i, 3200, 0],
  })),
  empty_noise: [],
  null_noise: null,
}, null, 2);

const compactedStr = compactToolOutput(bloated, 'terminal');
const compacted = JSON.parse(compactedStr);

const tracker = createTurnTracker({warnTurn: 100, urgentTurn: 120});
for (let i = 0; i < 99; i++) tracker.onTurnStart();
const notice99 = tracker.notice();
tracker.onTurnStart(); // 100
const notice100 = tracker.appendNotice('{"status":"ok"}');
for (let i = 0; i < 20; i++) tracker.onTurnStart(); // 120
const notice120 = tracker.appendNotice('{"status":"ok"}');
tracker.reset();
const noticeReset = tracker.notice();

console.log(JSON.stringify({
  rawLen: bloated.length,
  compactLen: compactedStr.length,
  compacted,
  notice99,
  notice100,
  notice120,
  noticeReset,
}));
"""
        proc = subprocess.run(
            ["node", "--input-type=module", "-e", script, str(pi_ts)],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr or proc.stdout)
        data = json.loads(proc.stdout)
        self.assertLess(data["compactLen"], data["rawLen"] * 0.65)
        c = data["compacted"]
        self.assertEqual(c["tick"], 4201)
        self.assertEqual(c["status"], "ok")
        self.assertEqual(c["click_box"], [240, 160, 24, 24])
        self.assertEqual(c["vitals"]["hp"], 10)
        self.assertNotIn("raw_controls", c)
        self.assertNotIn("schema", c)
        self.assertNotIn("cua_result", c)
        self.assertNotIn("empty_noise", c)
        self.assertNotIn("null_noise", c)
        self.assertEqual(len(c["npcs"]), 26)  # 25 + {_truncated: 5}
        self.assertEqual(c["npcs"][-1], {"_truncated": 5})
        self.assertNotIn("animation", c["npcs"][0])

        self.assertEqual(data["notice99"], "")
        self.assertIn("[COMPACT_DUE turn=100", data["notice100"])
        self.assertIn("[COMPACT_URGENT turn=120", data["notice120"])
        self.assertEqual(data["noticeReset"], "")

    def test_programmatic_auto_compact_cooldown_and_hard_rotate(self) -> None:
        pi_ts = TOOLS_DIR / "pi-player.ts"
        script = r"""
import {readFileSync} from 'node:fs';
const src = readFileSync(process.argv[1], 'utf8');
const modUrl = 'data:text/javascript;base64,' + Buffer.from(src, 'utf8').toString('base64');
const {createTurnTracker, handleTurnEnd, ROTATE_EXIT_CODE} = await import(modUrl);

// 1. Programmatic ctx.compact() fires at turn 115 and resets turn counter cleanly.
const t1 = createTurnTracker({warnTurn: 100, autoCompactTurn: 115, urgentTurn: 120, hardRotateTurn: 125});
let compactCalls = 0;
let lastCompactArg = null;
const ctxOk = {
  getContextUsage: () => ({tokens: 38000}),
  compact: async (arg) => {
    compactCalls += 1;
    lastCompactArg = arg;
    arg.onComplete();
  },
};
for (let i = 0; i < 114; i++) t1.onTurnStart();
const before115 = await handleTurnEnd(t1, ctxOk);
t1.onTurnStart(); // 115
const at115 = await handleTurnEnd(t1, ctxOk);
const afterCompactCount = t1.count;
const afterCompactCompleted = t1.compactionsCompleted;

// 2. If ctx.compact() fails, cooldown prevents retry storm, and hardRotateTurn=125 writes marker & shuts down.
const t2 = createTurnTracker({warnTurn: 100, autoCompactTurn: 115, urgentTurn: 120, hardRotateTurn: 125, compactCooldownTurns: 15});
let failCalls = 0;
let shutdownCalls = 0;
let markerWritten = null;
let exitCode = null;
const ctxFail = {
  getContextUsage: () => ({tokens: 42000}),
  compact: async () => {
    failCalls += 1;
    throw new Error('session busy');
  },
  shutdown: async () => {
    shutdownCalls += 1;
  },
};
for (let i = 0; i < 115; i++) t2.onTurnStart();
const failAt115 = await handleTurnEnd(t2, ctxFail);
for (let i = 0; i < 5; i++) {
  t2.onTurnStart();
  await handleTurnEnd(t2, ctxFail); // turns 116..120 must respect cooldown
}
const failCallsDuringCooldown = failCalls;
for (let i = 0; i < 5; i++) t2.onTurnStart(); // reaches 125
const at125 = await handleTurnEnd(t2, ctxFail, {
  markerPath: '/tmp/fake-rotate.json',
  writeMarker: (p, payload) => { markerWritten = {path: p, payload}; },
  exitFn: (code) => { exitCode = code; },
  shutdownTimeoutMs: 0,
});

console.log(JSON.stringify({
  ROTATE_EXIT_CODE,
  before115,
  at115,
  compactCalls,
  hasCustomInstructions: Boolean(lastCompactArg?.customInstructions),
  afterCompactCount,
  afterCompactCompleted,
  failAt115,
  failCallsDuringCooldown,
  at125,
  shutdownCalls,
  markerWritten,
  rotationTriggered: t2.rotationTriggered,
  exitCode,
}));
"""
        proc = subprocess.run(
            ["node", "--input-type=module", "-e", script, str(pi_ts)],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr or proc.stdout)
        d = json.loads(proc.stdout)
        self.assertEqual(d["ROTATE_EXIT_CODE"], 75)
        self.assertEqual(d["before115"]["action"], "none")
        self.assertEqual(d["at115"]["action"], "auto_compact")
        self.assertTrue(d["at115"]["compacted"])
        self.assertEqual(d["compactCalls"], 1)
        self.assertTrue(d["hasCustomInstructions"])
        self.assertEqual(d["afterCompactCount"], 0)
        self.assertEqual(d["afterCompactCompleted"], 1)

        self.assertEqual(d["failAt115"]["action"], "auto_compact_failed")
        self.assertEqual(d["failCallsDuringCooldown"], 1)
        self.assertEqual(d["at125"]["action"], "hard_rotate")
        self.assertEqual(d["shutdownCalls"], 1)
        self.assertTrue(d["rotationTriggered"])
        self.assertEqual(d["markerWritten"]["payload"]["turns"], 125)
        self.assertEqual(d["markerWritten"]["payload"]["reason"], "hard_rotate_turn")

    def test_pi_player_launcher_auto_rotate_and_compaction_config(self) -> None:
        import importlib.machinery
        import importlib.util
        import tempfile

        launcher_path = TOOLS_DIR.parent / "pi-player"
        loader = importlib.machinery.SourceFileLoader("pi_player_launcher_sprint_a", str(launcher_path))
        spec = importlib.util.spec_from_loader("pi_player_launcher_sprint_a", loader)
        assert spec is not None and spec.loader is not None
        launcher = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(launcher)

        cfg = launcher.resolve_compaction_config(auto_rotate=True, env={})
        self.assertEqual(cfg["auto_compact_turn"], 115)
        self.assertEqual(cfg["hard_rotate_turn"], 125)
        self.assertTrue(cfg["auto_rotate"])

        cfg_small = launcher.resolve_compaction_config(cli_max_turns=80, auto_rotate=True, env={})
        self.assertEqual(cfg_small["hard_rotate_turn"], 80)
        self.assertEqual(cfg_small["auto_compact_turn"], 70)
        self.assertLess(cfg_small["warn_turn"], cfg_small["auto_compact_turn"])

        with tempfile.TemporaryDirectory() as td:
            marker = Path(td) / "rotate.json"
            calls = []
            states = []

            def fake_runner(cmd, *, cwd, env):
                calls.append(env.get("OSRS_PI_ROTATE_MARKER"))
                if len(calls) == 1:
                    # Simulate ctx.shutdown() exiting 0 after writing rotation marker.
                    Path(env["OSRS_PI_ROTATE_MARKER"]).write_text('{"reason":"hard_rotate_turn"}', encoding="utf-8")
                    return 0
                if len(calls) == 2:
                    # Simulate direct ROTATE_EXIT_CODE exit.
                    return launcher.ROTATE_EXIT_CODE
                return 0  # Normal completion on 3rd session.

            outcome = launcher.run_with_auto_rotate(
                ["omp", "--goal", "quest"],
                cwd=Path(td),
                env={},
                marker_path=marker,
                auto_rotate=True,
                max_rotations=5,
                runner=fake_runner,
                status_cb=states.append,
                sleep_fn=lambda _s: None,
            )
            self.assertEqual(len(calls), 3)
            self.assertEqual(outcome["rotations"], 2)
            self.assertEqual(outcome["exit_code"], 0)
            self.assertFalse(marker.exists())
            self.assertEqual(states.count("rotating"), 2)


if __name__ == "__main__":
    unittest.main()
