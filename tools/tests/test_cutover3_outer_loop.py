#!/usr/bin/env python3
"""Cutover 3 tests: Charter v5 Outer-Loop Autonomous Driver (`autonomous_driver.py`)."""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any, Dict, List

_TOOLS_DIR = Path(__file__).resolve().parent.parent
if str(_TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(_TOOLS_DIR))

import autonomous_driver as drv  # noqa: E402
import ledger_reconciler  # noqa: E402
import live_runners  # noqa: E402
import state_ledger  # noqa: E402
import strategist_supervisor as sup  # noqa: E402
import tactical_runners as tr  # noqa: E402


class FakeDriverRpc:
    def __init__(self, snap: Dict[str, Any], *, vars_payload: Dict[str, Any] | None = None, quests: Any = None) -> None:
        self._snap = dict(snap)
        self._vars = vars_payload if vars_payload is not None else {"varbits": {"276": 5}, "varps": {"365": 3}}
        self._quests = quests if quests is not None else {"quests": [{"name": "Monkey Madness I", "state": "IN_PROGRESS"}]}

    def snapshot(self) -> Dict[str, Any]:
        return dict(self._snap)

    def equipment(self) -> Dict[str, Any]:
        return {"equipment": {}}

    def get(self, endpoint: str) -> Any:
        if endpoint.startswith("/v1/vars"):
            return self._vars
        if endpoint == "/v1/quests":
            return self._quests
        return {}


class TestCutover3AutonomousDriver(unittest.TestCase):
    def test_clear_objective_runs_locally_with_zero_llm_calls(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            snap = {
                "logged_in": True,
                "tick": 9000,
                "player": {"tile": [3164, 3487, 0], "hp": 36, "max_hp": 36, "prayer": 43, "max_prayer": 43},
                "inventory": [{"name": "Coins", "qty": 50000}],
                "combat": {"in_combat": False, "attackers": []},
            }
            rpc = FakeDriverRpc(snap)
            ledger = state_ledger.StateLedger(tmp_p / "ledger.sqlite")
            rec = ledger_reconciler.LedgerReconciler(ledger, summary_path=tmp_p / "summary.json")
            fast_calls: List[str] = []

            executors = live_runners.build_live_executors(
                rpc=rpc,
                ledger=ledger,
                fast_step_fn=lambda mode, **kw: (fast_calls.append(mode) or {"status": "completed", "mode": mode}),
            )
            mgr = tr.TacticalJobManager(
                db_path=tmp_p / "jobs.sqlite",
                initial_epoch=1,
                executors=executors,
                async_execution=False,
            )
            cloud_calls: List[sup.SupervisorDecision] = []

            def objectives(l: state_ledger.StateLedger, s: Any) -> List[Dict[str, Any]]:
                return [
                    {
                        "id": "restock_karambwans",
                        "kind": "bank_ge",
                        "runner_kind": "bank_ge",
                        "plan_version": l.get_domain_version("plan"),
                        "admissible": True,
                        "spec": {"loadout": "Cooked karambwan:12,Prayer potion(4):3"},
                    }
                ]

            driver = drv.AutonomousDriver(
                mode="exception-only",
                rpc=rpc,
                ledger=ledger,
                reconciler=rec,
                job_manager=mgr,
                objective_provider=objectives,
                cloud_handler=lambda d: (cloud_calls.append(d) or {"ok": True}),
                fixture_dir=tmp_p / "fixtures",
                driver_state_path=tmp_p / "driver_state.json",
                supervisor_status_path=tmp_p / "status.json",
            )
            out = driver.step_once()
            self.assertTrue(out["ok"])
            self.assertEqual(out["action"], "dispatch_runner")
            self.assertFalse(out["cloud_escalation"])
            self.assertEqual(out["llm_calls"], 0)
            self.assertEqual(cloud_calls, [])
            self.assertEqual(fast_calls, ["bank"])
            self.assertTrue((tmp_p / "driver_state.json").is_file())

    def test_unexpected_modal_and_novel_ui_escalate_and_record_replay_fixtures(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            modal_snap = {
                "logged_in": True,
                "tick": 9100,
                "player": {"tile": [3304, 3117, 0], "hp": 36},
                "inventory": [],
                "modal": {"open": True, "blocking": True, "title": "Shantay Pass Warning", "kind": "warning"},
                "combat": {"in_combat": False, "attackers": []},
            }
            rpc = FakeDriverRpc(modal_snap)
            ledger = state_ledger.StateLedger(tmp_p / "ledger.sqlite")
            rec = ledger_reconciler.LedgerReconciler(ledger, summary_path=None)
            mgr = tr.TacticalJobManager(db_path=tmp_p / "jobs.sqlite", initial_epoch=1, async_execution=False)
            escalations: List[sup.SupervisorDecision] = []

            driver = drv.AutonomousDriver(
                mode="exception-only",
                rpc=rpc,
                ledger=ledger,
                reconciler=rec,
                job_manager=mgr,
                cloud_handler=lambda d: (escalations.append(d) or {"ok": True, "handled": d.exception_kind}),
                fixture_dir=tmp_p / "fixtures",
                driver_state_path=tmp_p / "driver_state.json",
                supervisor_status_path=tmp_p / "status.json",
            )
            out_modal = driver.step_once()
            self.assertEqual(out_modal["action"], "escalate_strategist")
            self.assertTrue(out_modal["cloud_escalation"])
            self.assertEqual(out_modal["exception_kind"], sup.EXC_INTERRUPTED_MODAL)
            self.assertFalse(out_modal["allow_game_image"])
            self.assertEqual(len(escalations), 1)
            self.assertIsNotNone(out_modal["fixture_path"])
            self.assertTrue(Path(out_modal["fixture_path"]).is_file())

            # Now simulate NOVEL_UNMAPPED_UI -> ONLY exception where allow_game_image is True!
            rpc._snap = {
                "logged_in": True,
                "tick": 9105,
                "player": {"tile": [3304, 3117, 0], "hp": 36},
                "inventory": [],
                "unmapped_ui": True,
                "unmapped_ui_reason": "unknown_puzzle_widget_999",
                "combat": {"in_combat": False, "attackers": []},
            }
            out_ui = driver.step_once()
            self.assertEqual(out_ui["exception_kind"], sup.EXC_NOVEL_UNMAPPED_UI)
            self.assertTrue(out_ui["allow_game_image"])
            self.assertEqual(len(escalations), 2)
            self.assertTrue(Path(out_ui["fixture_path"]).is_file())

    def test_supervisor_draining_pauses_driver_cleanly(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            status_path = tmp_p / "status.json"
            status_path.write_text(json.dumps({"state": "DRAINING"}), encoding="utf-8")
            rpc = FakeDriverRpc({"logged_in": True, "tick": 9200, "player": {"tile": [3164, 3487, 0], "hp": 36}})
            ledger = state_ledger.StateLedger(tmp_p / "ledger.sqlite")
            mgr = tr.TacticalJobManager(db_path=tmp_p / "jobs.sqlite", initial_epoch=1, async_execution=False)

            driver = drv.AutonomousDriver(
                mode="exception-only",
                rpc=rpc,
                ledger=ledger,
                job_manager=mgr,
                fixture_dir=tmp_p / "fixtures",
                driver_state_path=tmp_p / "driver_state.json",
                supervisor_status_path=status_path,
            )
            out = driver.step_once()
            self.assertEqual(out["action"], "paused_supervisor_drain")
            self.assertFalse(out["cloud_escalation"])
            self.assertEqual(out["llm_calls"], 0)


if __name__ == "__main__":
    unittest.main()
