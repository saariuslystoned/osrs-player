#!/usr/bin/env python3
"""Cutover 1 tests: live SQLite ledger reconciler + mechanical Admission Gate in fast_step."""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any, Dict

_TOOLS_DIR = Path(__file__).resolve().parent.parent
if str(_TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(_TOOLS_DIR))

import fast_step  # noqa: E402
import ledger_reconciler  # noqa: E402
import state_ledger  # noqa: E402


class FakeRpc:
    def __init__(self, *, tick: int = 1000, bank_coins: int = 1_005_392) -> None:
        self.tick = tick
        self.bank_coins = bank_coins

    def snapshot(self) -> Dict[str, Any]:
        return {
            "logged_in": True,
            "tick": self.tick,
            "world": 330,
            "player": {"tile": [2656, 3351, 0], "hp": 36, "max_hp": 36, "prayer": 43, "max_prayer": 43},
            "skills": {"Attack": {"level": 47}, "Prayer": {"level": 43}, "Magic": {"level": 56}, "Farming": {"level": 50}},
            "inventory": [
                {"name": "Coins", "qty": 25000, "noted": False},
                {"name": "Varrock teleport", "qty": 2, "actions": ["Break"]},
            ],
            "bank": {"open": True},
            "combat": {"in_combat": False, "attackers": [], "autocast_spell": 5},
        }

    def equipment(self) -> Dict[str, Any]:
        return {"equipment": {"weapon": {"name": "Dramen staff"}}}

    def get(self, endpoint: str) -> Dict[str, Any]:
        if endpoint.startswith("/v1/vars"):
            return {"session_id": "test-sess", "varbits": {"276": 5, "4102": 16384}, "varps": {"365": 3}}
        if endpoint == "/v1/quests":
            return {
                "schema": "osrs-terminal.rpc.v1",
                "tick": self.tick,
                "ts_ms": self.tick * 600,
                "logged_in": True,
                "quests": [{"name": "Lost City", "state": "FINISHED"}, {"name": "Monkey Madness I", "state": "IN_PROGRESS"}],
                "summary": {"quest_points": 61},
            }
        if endpoint == "/v1/bank":
            return {"open": True, "visible_items": [{"id": 995, "name": "Coins", "qty": self.bank_coins}]}
        return {}


class TestCutover1LiveLedgerAndAdmissionGate(unittest.TestCase):
    def test_ledger_reconciler_populates_wal_commits_plan_and_writes_summary(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "state_ledger.sqlite"
            summary = Path(tmp) / "ledger_live_summary.json"
            ledger = state_ledger.StateLedger(db)
            rec = ledger_reconciler.LedgerReconciler(ledger, summary_path=summary)
            rpc = FakeRpc(tick=1000, bank_coins=1_005_392)

            out1 = rec.poll_once(rpc)
            self.assertTrue(out1["ok"])
            self.assertEqual(out1["status"], "reconciled")
            self.assertTrue(out1["plan_committed"])
            self.assertTrue(summary.is_file())
            payload = json.loads(summary.read_text(encoding="utf-8"))
            self.assertEqual(payload["tick"], 1000)
            self.assertIn("budget_policy", payload)
            self.assertLessEqual(payload["budget_policy"]["working_capital_floor_gp"], 500_000)

            # Benign tick advances (including /v1/quests envelope polls!) do NOT bump plan_version
            for i in range(1, 13):
                rpc.tick = 1000 + i * 2
                out_benign = rec.poll_once(rpc)
                self.assertEqual(out_benign["plan_version"], out1["plan_version"])
                self.assertFalse(out_benign["plan_committed"])

            # >10% bank shock DOES bump plan_version and re-commit plan
            rpc.tick = 1010
            rpc.bank_coins = 600_000
            out3 = rec.poll_once(rpc)
            self.assertGreater(out3["plan_version"], out1["plan_version"])
            self.assertTrue(out3["plan_committed"])

    def test_p1_p2_p3_bank_close_search_fairy_dials_and_logout_summary(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "state_ledger.sqlite"
            summary = Path(tmp) / "ledger_live_summary.json"
            ledger = state_ledger.StateLedger(db)
            rec = ledger_reconciler.LedgerReconciler(ledger, summary_path=summary)

            class RichRpc(FakeRpc):
                def __init__(self) -> None:
                    super().__init__(tick=2000, bank_coins=1_005_585)
                    self.logged_in = True
                    self.bank_open = True
                    self.bank_search = False
                    self.dials = (0, 0, 0)

                def snapshot(self) -> Dict[str, Any]:
                    s = super().snapshot()
                    s["logged_in"] = self.logged_in
                    s["bank"] = {"open": self.bank_open}
                    return s

                def get(self, endpoint: str) -> Dict[str, Any]:
                    if endpoint.startswith("/v1/vars"):
                        return {
                            "session_id": "test-sess",
                            "varbits": {
                                "276": 5,
                                "3985": self.dials[0],
                                "3986": self.dials[1],
                                "3987": self.dials[2],
                            },
                            "varps": {"365": 3},
                        }
                    if endpoint == "/v1/bank":
                        if not self.bank_open:
                            return {"open": False, "visible_items": [], "total_items": 0}
                        if self.bank_search:
                            return {
                                "open": True,
                                "total_items": 250,
                                "input_prompt": {"open": True, "value": "stamina"},
                                "visible_items": [{"id": 12625, "name": "Stamina potion(4)", "qty": 3}],
                            }
                        return {
                            "open": True,
                            "total_items": 2,
                            "visible_items": [{"id": 995, "name": "Coins", "qty": self.bank_coins}],
                        }
                    return super().get(endpoint)

            rpc = RichRpc()
            out1 = rec.poll_once(rpc)
            pv1 = out1["plan_version"]
            self.assertEqual(out1["budget_policy"]["total_liquid_gp"], 1_005_585 + 25_000)

            # P1a: Bank search hides Coins in visible_items -> must preserve bank GP & NOT bump plan_version
            rpc.tick = 2005
            rpc.bank_search = True
            out_search = rec.poll_once(rpc)
            self.assertEqual(out_search["plan_version"], pv1)
            self.assertEqual(out_search["budget_policy"]["total_liquid_gp"], 1_005_585 + 25_000)

            # P1b: Bank closes -> must preserve bank GP & NOT drop to emergency_low_gp
            rpc.tick = 2010
            rpc.bank_open = False
            out_closed = rec.poll_once(rpc)
            self.assertEqual(out_closed["plan_version"], pv1)
            self.assertEqual(out_closed["budget_policy"]["total_liquid_gp"], 1_005_585 + 25_000)
            self.assertEqual(out_closed["budget_policy"]["regime"], "post_bond_recovery")

            # P2: Turning Fairy Ring dials (3985, 3986, 3987) must NOT bump plan_version
            rpc.tick = 2015
            rpc.dials = (2, 1, 3)
            out_dials = rec.poll_once(rpc)
            self.assertEqual(out_dials["plan_version"], pv1)

            # P3a: Logout / ON_BREAK updates ledger_live_summary.json with logged_in=False while preserving GP
            rpc.tick = 2020
            rpc.logged_in = False
            out_out = rec.poll_once(rpc)
            self.assertEqual(out_out["status"], "not_logged_in")
            sum_doc = json.loads(summary.read_text(encoding="utf-8"))
            self.assertFalse(sum_doc["logged_in"])
            self.assertEqual(sum_doc["budget_policy"]["total_liquid_gp"], 1_005_585 + 25_000)

    def test_p3b_rooftop_agility_fall_does_not_arm_protect_melee_but_empty_npc_list_stays_failsafe(self) -> None:
        import combat_guard  # noqa: E402

        base_snap = {
            "logged_in": True,
            "tick": 19922,
            "player": {"tile": [3210, 3414, 0], "hp": 32, "max_hp": 36, "prayer": 43, "max_prayer": 43},
            "combat": {"in_combat": True, "attackers": []},
            "prayers": {"quick_prayers_active": False, "active": []},
            "hud": {"quick_prayer_orb_box": [519, 80, 49, 26]},
            "varbits": {"4102": 16384},
            "inventory": [],
        }
        prayer_off = {
            "active_prayers": [],
            "quick_prayer_active": False,
            "quick_prayer_orb_box": [519, 80, 49, 26],
        }
        # Populated town NPCs with zero hostiles (Varrock rooftop fall damage): suppress Protect Melee!
        town_npcs = [{"name": "Stray dog", "tile": [3212, 3415, 0], "actions": ["Shoo-away"]}]
        dec_fall = combat_guard.evaluate_guard_action(
            base_snap, prayer_off, quick_prayer_varbit=16384, nearby_npcs=town_npcs
        )
        self.assertEqual(dec_fall["action"], "none")

        # Empty NPC list (first-tick RPC race) MUST remain 100% fail-safe and arm Quick-Prayer!
        dec_failsafe = combat_guard.evaluate_guard_action(
            base_snap, prayer_off, quick_prayer_varbit=16384, nearby_npcs=[]
        )
        self.assertEqual(dec_failsafe["action"], "enable_quick_prayer")

    def test_fast_step_walk_mechanically_blocks_unprepared_ape_atoll_entry_and_allows_kitted_entry(self) -> None:
        clicks = []
        # 1. Unprepared Ape Atoll entry (Salmon + 0 Prayer pots + 0 escape tab, staged on Crash Island)
        unprepared_snap = {
            "logged_in": True,
            "tick": 33500,
            "stale_ms": 50,
            "player": {"tile": [2893, 2726, 0], "hp": 36, "max_hp": 36, "prayer": 43, "max_prayer": 43},
            "inventory": [
                {"name": "Salmon", "qty": 1, "actions": ["Eat"]},
                {"name": "Salmon", "qty": 1, "actions": ["Eat"]},
                {"name": "Superantipoison(4)", "qty": 1, "actions": ["Drink"]},
            ],
            "bank_cache": {"items": [{"id": 995, "name": "Coins", "qty": 1_005_000}]},
            "combat": {"in_combat": False, "attackers": []},
        }
        res_block = fast_step._run_walk_steps(
            max_steps=3,
            dry_run=False,
            reader=lambda: unprepared_snap,
            dispatcher=lambda t, s: (clicks.append(t) or {"ok": True}),
            batch_dispatcher=None,
            t0=0.0,
            opts={
                "dest": "2784,2716,0",
                "hop_planner": lambda *a, **kw: {"status": "arrived"},
                "entities_reader": lambda: [],
                "sleeper": lambda _: None,
            },
        )
        self.assertEqual(res_block["status"], "admission_denied")
        self.assertEqual(res_block["contract_id"], "ape_atoll")
        self.assertEqual(res_block["action"], "divert_restock")
        self.assertEqual(clicks, [])  # 0 clicks sent!

        # 2. Properly kitted Ape Atoll entry passes admission cleanly!
        kitted_inv = (
            [{"name": "Cooked karambwan", "qty": 1, "actions": ["Eat"]} for _ in range(12)]
            + [{"name": "Prayer potion(4)", "qty": 1, "actions": ["Drink"]} for _ in range(3)]
            + [{"name": "Superantipoison(4)", "qty": 1, "actions": ["Drink"]}]
            + [{"name": "Varrock teleport", "qty": 2, "actions": ["Break"]}]
        )
        kitted_snap = {
            **unprepared_snap,
            "inventory": kitted_inv,
        }
        res_ok = fast_step._run_walk_steps(
            max_steps=2,
            dry_run=False,
            reader=lambda: kitted_snap,
            dispatcher=lambda t, s: {"ok": True},
            batch_dispatcher=None,
            t0=0.0,
            opts={
                "dest": "2784,2716,0",
                "hop_planner": lambda *a, **kw: {"status": "arrived"},
                "entities_reader": lambda: [],
                "sleeper": lambda _: None,
            },
        )
        self.assertNotEqual(res_ok.get("status"), "admission_denied")

        # 3. Already INSIDE Ape Atoll walking to another tile / exit is NEVER trapped!
        inside_snap = {
            **unprepared_snap,
            "player": {"tile": [2785, 2716, 0], "hp": 36, "max_hp": 36, "prayer": 43, "max_prayer": 43},
        }
        res_inside = fast_step._run_walk_steps(
            max_steps=2,
            dry_run=False,
            reader=lambda: inside_snap,
            dispatcher=lambda t, s: {"ok": True},
            batch_dispatcher=None,
            t0=0.0,
            opts={
                "dest": "2784,2716,0",
                "hop_planner": lambda *a, **kw: {"status": "arrived"},
                "entities_reader": lambda: [],
                "sleeper": lambda _: None,
            },
        )
        self.assertNotEqual(res_inside.get("status"), "admission_denied")


if __name__ == "__main__":
    unittest.main()
