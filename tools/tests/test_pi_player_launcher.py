"""Unit tests for HYBRID_A activity routing and service_tier overrides in `pi-player`."""

from __future__ import annotations

import importlib.machinery
import importlib.util
import subprocess
import unittest
from pathlib import Path

_LAUNCHER_PATH = Path(__file__).resolve().parents[2] / "pi-player"
_LOADER = importlib.machinery.SourceFileLoader("pi_player_launcher", str(_LAUNCHER_PATH))
_SPEC = importlib.util.spec_from_loader("pi_player_launcher", _LOADER)
assert _SPEC is not None and _SPEC.loader is not None
launcher = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(launcher)


class PiPlayerLauncherTests(unittest.TestCase):
    def test_game_call_schema_allowlist_and_warm_start_helper(self) -> None:
        pi_ts = _LAUNCHER_PATH.parent / "tools" / "pi-player.ts"
        source = pi_ts.read_text()
        self.assertIn("export const GAME_CALL_SOURCES = ['rs', 'terminal', 'pointer', 'handoff', 'roadmap']", source)
        self.assertIn("export function validateGameCall(source, args)", source)
        self.assertIn("export async function buildCompactionWarmStartDigest", source)
        self.assertIn("WARM_START_DIGEST", source)
        node_check = subprocess.run(["node", "--check", str(pi_ts)], capture_output=True, text=True)
        self.assertEqual(node_check.returncode, 0, msg=node_check.stderr)
        behavior = subprocess.run(
            [
                "node", "--input-type=module", "-e",
                f"""import('{pi_ts.as_uri()}').then(m => {{
                    if (m.GAME_CALL_SOURCES.join(',') !== 'rs,terminal,pointer,handoff,roadmap') process.exit(1);
                    if (!m.validateGameCall('invalid', [])) process.exit(2);
                    if (!m.validateGameCall('handoff', ['bad'])) process.exit(3);
                    if (m.validateGameCall('handoff', ['osrs-play'])) process.exit(4);
                }}).catch(() => process.exit(5));""",
            ],
            capture_output=True,
            text=True,
        )
        self.assertEqual(behavior.returncode, 0, msg=behavior.stderr)

    def test_hybrid_a_routine_vs_quest_defaults(self) -> None:
        routine = launcher.resolve_launch_profile("ge-shopping", env={})
        self.assertEqual(routine["model"], "openai-codex/gpt-6-luna")
        self.assertEqual(routine["thinking"], "low")
        self.assertEqual(routine["service_tier"], "standard")
        self.assertIsNone(routine["omp_service_tier"])

        quest = launcher.resolve_launch_profile("play", env={})
        self.assertEqual(quest["model"], "openai-codex/gpt-6.1-sol")
        self.assertEqual(quest["thinking"], "medium")
        self.assertEqual(quest["service_tier"], "fast")
        self.assertEqual(quest["omp_service_tier"], "priority")

    def test_cli_overrides_beat_env_and_defaults(self) -> None:
        env = {"OSRS_PI_MODEL": "openai-codex/gpt-6.2-sol", "OSRS_PI_THINKING": "high", "OSRS_PI_SERVICE_TIER": "ultrafast"}
        from_env = launcher.resolve_launch_profile("prayer", env=env)
        self.assertEqual(from_env["model"], "openai-codex/gpt-6.2-sol")
        self.assertEqual(from_env["thinking"], "high")
        self.assertEqual(from_env["service_tier"], "ultrafast")
        self.assertEqual(from_env["omp_service_tier"], "ultrafast")

        from_cli = launcher.resolve_launch_profile(
            "prayer",
            cli_model="openai-codex/gpt-6-luna",
            cli_thinking="low",
            cli_service_tier="standard",
            env=env,
        )
        self.assertEqual(from_cli["model"], "openai-codex/gpt-6-luna")
        self.assertEqual(from_cli["thinking"], "low")
        self.assertIsNone(from_cli["omp_service_tier"])

    def test_build_command_omits_service_tier_on_standard_and_passes_priority_on_fast(self) -> None:
        root = _LAUNCHER_PATH.parent
        runs = Path("/tmp/runs")
        routine_prof = launcher.resolve_launch_profile("movement", env={})
        cmd_routine = launcher.build_command(
            root, runs, activity="movement", task="walk", prompt="sys",
            goal_mode=True, check_mode=False, is_tty=True, profile=routine_prof,
        )
        self.assertNotIn("--service-tier", cmd_routine)
        self.assertIn("openai-codex/gpt-6-luna", cmd_routine)

        quest_prof = launcher.resolve_launch_profile("quest", env={})
        cmd_quest = launcher.build_command(
            root, runs, activity="quest", task="waterfall", prompt="sys",
            goal_mode=True, check_mode=False, is_tty=True, profile=quest_prof,
        )
        idx = cmd_quest.index("--service-tier")
        self.assertEqual(cmd_quest[idx + 1], "priority")


if __name__ == "__main__":
    unittest.main()
