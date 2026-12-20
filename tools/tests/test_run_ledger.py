#!/usr/bin/env python3
"""Unit tests for tools/run_ledger.py (E2E OSRS Benchmark Ledger)."""
from __future__ import annotations

import json
from pathlib import Path
import sys
import tempfile
import unittest

TOOLS_DIR = Path(__file__).resolve().parent.parent
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import run_ledger  # noqa: E402


def _write_jsonl(path: Path, rows: list[dict]) -> None:
    path.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")


class TestRunLedger(unittest.TestCase):
    def test_tick_reset_immunity_and_death_debounce(self):
        with tempfile.TemporaryDirectory() as td:
            sf = Path(td) / "2026-11-27T22-00-00-000Z_test01.jsonl"
            _write_jsonl(sf, [
                {"type": "message", "timestamp": "2026-11-27T22:00:01Z", "message": {
                    "role": "assistant", "model": "gpt-6.1-sol",
                    "usage": {"cost": {"total": 0.05}},
                    "content": [{"type": "toolCall", "id": "c1", "name": "game_call",
                                 "arguments": {"source": "rs", "args": ["verified-click", "--box", "1,2,3,4"]}}],
                }},
                {"type": "message", "timestamp": "2026-11-27T22:00:02Z", "message": {
                    "role": "toolResult", "toolCallId": "c1", "isError": False,
                    "content": [{"type": "text", "text": json.dumps({"status": "verified", "tick": 1000, "player": {"hp": 11, "max_hp": 11}})}],
                }},
                # Normal +200 ticks, HP drops to 0 (death #1)
                {"type": "message", "timestamp": "2026-11-27T22:02:02Z", "message": {
                    "role": "toolResult", "toolCallId": "c2", "isError": False,
                    "content": [{"type": "text", "text": json.dumps({"tick": 1200, "player": {"hp": 0, "max_hp": 11}})}],
                }},
                # 2 consecutive HP=0 polls within 15 ticks + death chat -> must debounce to STILL 1 death!
                {"type": "message", "timestamp": "2026-11-27T22:02:05Z", "message": {
                    "role": "toolResult", "toolCallId": "c3", "isError": False,
                    "content": [{"type": "text", "text": json.dumps({"tick": 1205, "player": {"hp": 0, "max_hp": 11}, "chat": "Oh dear, you are dead!"})}],
                }},
                # RuneLite restart tick reset (1205 -> 50) -> negative delta ignored! Then +100 ticks (50 -> 150) counted!
                {"type": "message", "timestamp": "2026-11-27T22:04:00Z", "message": {
                    "role": "toolResult", "toolCallId": "c4", "isError": False,
                    "content": [{"type": "text", "text": json.dumps({"tick": 50, "player": {"hp": 11, "max_hp": 11}})}],
                }},
                {"type": "message", "timestamp": "2026-11-27T22:05:00Z", "message": {
                    "role": "toolResult", "toolCallId": "c5", "isError": True,
                    "content": [{"type": "text", "text": json.dumps({"tick": 150, "player": {"hp": 11, "max_hp": 11}})}],
                }},
                # Huge jump >500 ticks (150 -> 9000) ignored! Logout hp=0/max_hp=0 ignored!
                {"type": "message", "timestamp": "2026-11-27T22:06:00Z", "message": {
                    "role": "toolResult", "toolCallId": "c6", "isError": False,
                    "content": [{"type": "text", "text": json.dumps({"tick": 9000, "player": {"hp": 0, "max_hp": 0}})}],
                }},
                {"type": "custom", "customType": "session_exit", "timestamp": "2026-11-27T22:06:05Z"},
            ])
            row, _ = run_ledger.extract_session(sf, "run1", harness_sha="e9f4de6")
            self.assertTrue(row["finalized"])
            # 1000->1200 (+200) + 1200->1205 (+5) + 50->150 (+100) = 305 ticks (reset & >500 jump excluded)
            self.assertEqual(row["game_ticks"], 305)
            self.assertEqual(row["deaths"], 1)
            self.assertEqual(row["verified_clicks"], 1)
            self.assertEqual(row["click_attempts"], 1)
            self.assertEqual(row["tool_errors"], 1)

    def test_monotonic_merge_and_zero_double_counting(self):
        with tempfile.TemporaryDirectory() as td:
            ldir = Path(td) / "ledger"
            full_row = {
                "run_id": "run1", "session_id": "sess_a", "finalized": True, "source_bytes": 5000,
                "start_ts": "2026-11-27T22:00:00Z", "end_ts": "2026-11-27T22:10:00Z",
                "harness_sha": "e9f4de6", "model": "gpt-6.1-sol", "turns": 100, "game_ticks": 900,
                "cost_usd": 2.5, "deaths": 1, "guard_interventions": 4, "vision_calls": 3,
                "verified_clicks": 40, "click_attempts": 50, "tool_errors": 2, "tool_calls": 100,
                "end_qp": 16, "end_total_level": 170, "end_total_xp": 97140, "human_assisted": False,
            }
            truncated_row = dict(full_row, finalized=False, source_bytes=2000, turns=40, cost_usd=1.0,
                                 guard_interventions=None, end_qp=None, human_assisted=True)
            # First upsert full row, then re-upsert truncated row twice -> must NOT shrink or duplicate!
            s1, _ = run_ledger.upsert_ledger(ldir, [full_row])
            s2, _ = run_ledger.upsert_ledger(ldir, [truncated_row])
            s3, _ = run_ledger.upsert_ledger(ldir, [full_row])
            self.assertEqual(len(s2), 1)
            self.assertEqual(len(s3), 1)
            merged = s2[0]
            self.assertTrue(merged["finalized"])          # never flips true -> false
            self.assertEqual(merged["source_bytes"], 5000)
            self.assertEqual(merged["turns"], 100)
            self.assertEqual(merged["guard_interventions"], 4)  # preserved when incoming is None
            self.assertEqual(merged["end_qp"], 16)
            self.assertTrue(merged["human_assisted"])     # monotonic OR

            # Milestones are write-once and never summed into run totals
            ms1 = {
                "run_id": "run1", "milestone_type": "quest", "milestone_key": "waterfall_quest",
                "session_id": "sess_a", "turn_idx": 80, "achieved_ts": "2026-11-27T22:08:00Z",
                "cum_turns": 80, "cum_game_ticks": 700, "cum_cost_usd": 2.0, "cum_deaths": 1,
                "human_assisted": False,
            }
            ms1_dup = dict(ms1, cum_turns=999, cum_cost_usd=99.0)
            _, m_out = run_ledger.upsert_ledger(ldir, [], [ms1, ms1_dup])
            self.assertEqual(len(m_out), 1)
            self.assertEqual(m_out[0]["cum_turns"], 80)  # write-once preserved

            md = run_ledger.render_scoreboard(ldir, Path(td) / "BENCHMARK_SCOREBOARD.md")
            self.assertIn("80.0% (40/50)", md)
            self.assertIn("2.00% (2/100)", md)
            self.assertIn("$2.50", md)

    def test_strict_pii_scalar_enum_allowlist(self):
        base = {
            "run_id": "run1", "session_id": "sess_b", "finalized": False, "source_bytes": 100,
            "start_ts": "2026-11-27T22:00:00Z", "end_ts": "2026-11-27T22:01:00Z",
            "harness_sha": "abcdef1", "model": "gpt-6.1-sol", "turns": 5, "game_ticks": 20,
            "cost_usd": 0.1, "deaths": 0, "guard_interventions": None, "vision_calls": 0,
            "verified_clicks": 0, "click_attempts": 0, "tool_errors": 0, "tool_calls": 5,
            "end_qp": None, "end_total_level": None, "end_total_xp": None, "human_assisted": False,
        }
        # Rejects extra arbitrary prose/RSN fields
        with self.assertRaises(ValueError):
            run_ledger.validate_row({**base, "rsn": "test_player"}, "session")
        # Rejects spaces / prose / tokens in string fields
        with self.assertRaises(ValueError):
            run_ledger.validate_row({**base, "model": "Bearer sk-secret123"}, "session")
        with self.assertRaises(ValueError):
            run_ledger.validate_row({**base, "harness_sha": "not-a-hex-sha!"}, "session")
        # Rejects free-form milestone keys
        ms_bad = {
            "run_id": "run1", "milestone_type": "quest", "milestone_key": "Waterfall Quest!",
            "session_id": "sess_b", "turn_idx": 1, "achieved_ts": "2026-11-27T22:01:00Z",
            "cum_turns": 5, "cum_game_ticks": 20, "cum_cost_usd": 0.1, "cum_deaths": 0,
            "human_assisted": False,
        }
        with self.assertRaises(ValueError):
            run_ledger.validate_row(ms_bad, "milestone")


if __name__ == "__main__":
    unittest.main()
