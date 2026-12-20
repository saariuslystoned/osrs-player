"""Unit tests for combat_guard 210s (3.5 min) AFK keepalive & CUA lock mtime tracking."""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from contextlib import nullcontext
from pathlib import Path
from typing import Any, Dict, List

_TOOLS_DIR = Path(__file__).resolve().parents[1]
if str(_TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(_TOOLS_DIR))

import combat_guard  # noqa: E402
import cua_backend  # noqa: E402


def _afk_snap(
    *,
    logged_in: bool = True,
    hp: int = 27,
    max_hp: int = 34,
    prayer: int = 30,
    dialogue_open: bool = False,
    bank_open: bool = False,
    input_prompt_open: bool = False,
) -> Dict[str, Any]:
    snap: Dict[str, Any] = {
        "logged_in": logged_in,
        "stale_ms": 50,
        "tick": 259500,
        "active_tab": 3,
        "player": {
            "tile": [1791, 3468, 0],
            "hp": hp,
            "max_hp": max_hp,
            "prayer": prayer,
            "max_prayer": 43,
            "combat_level": 42,
            "run_energy": 10000,
            "is_running": False,
            "in_combat": False,
        },
        "combat": {"in_combat": False, "attackers": []},
        "inventory": [
            {"slot": 0, "id": 7946, "name": "Monkfish", "qty": 1, "noted": False, "actions": ["Eat"], "slot_box": [563, 213, 36, 32]},
        ],
    }
    if dialogue_open:
        snap["dialogue"] = {"open": True}
    if bank_open:
        snap["bank"] = {"open": True}
    if input_prompt_open:
        snap["ui_modals"] = {"input_prompt_open": True}
    return snap


class TestAfkKeepalive(unittest.TestCase):
    def test_evaluate_guard_action_keepalive_threshold_and_guards(self) -> None:
        snap = _afk_snap()
        # Below 210s -> idle
        dec_low = combat_guard.evaluate_guard_action(snap, idle_input_s=209.9, keepalive_idle_s=210.0)
        self.assertEqual(dec_low["action"], "none")

        # At/above 210s -> priority 5 press_key
        dec_hit = combat_guard.evaluate_guard_action(snap, idle_input_s=210.0, keepalive_idle_s=210.0, keepalive_key="left")
        self.assertEqual(dec_hit["action"], "afk_keepalive")
        self.assertEqual(dec_hit["priority"], 5)
        self.assertEqual(dec_hit["steps"], [{"action": "press_key", "key": "left"}])

        # Disabled with keepalive_idle_s=0
        dec_off = combat_guard.evaluate_guard_action(snap, idle_input_s=500.0, keepalive_idle_s=0.0)
        self.assertEqual(dec_off["action"], "none")

        # Suppressed during dialogue, bank, or input prompt
        for label, s in (
            ("dialogue", _afk_snap(dialogue_open=True)),
            ("bank", _afk_snap(bank_open=True)),
            ("input_prompt", _afk_snap(input_prompt_open=True)),
        ):
            d = combat_guard.evaluate_guard_action(s, idle_input_s=300.0, keepalive_idle_s=210.0)
            self.assertNotEqual(d["action"], "afk_keepalive", label)

        # Survival eat strictly beats keepalive
        dec_eat = combat_guard.evaluate_guard_action(_afk_snap(hp=7), idle_input_s=300.0, keepalive_idle_s=210.0)
        self.assertEqual(dec_eat["action"], "eat_food")

    def test_guard_alternates_left_right_and_respects_lock_mtime_and_login_reset(self) -> None:
        now_s = [1000.0]
        lock_mtime: List[float | None] = [None]
        logged_in = [True]
        dispatched: List[List[Dict[str, Any]]] = []

        class FakeRpc:
            def snapshot(self) -> Dict[str, Any]:
                return _afk_snap(logged_in=logged_in[0])

            def prayer(self) -> Dict[str, Any]:
                return {"prayer_points": 30, "prayer_max": 43, "active_prayers": [], "quick_prayer_active": False}

            def entities(self, radius: int = 15) -> Dict[str, Any]:
                return {"npcs": []}

            def varbits(self, ids: List[int]) -> Dict[str, Any]:
                return {"varbits": {"4102": 16384}}

        class FakeCua:
            def last_input_lock_mtime(self) -> float | None:
                return lock_mtime[0]

            def acquire_input_lock(self, *, priority: str = "normal"):
                return nullcontext()

            def run_steps(self, steps, **kwargs):
                dispatched.append(list(steps))
                return {"ok": True}

        guard = combat_guard.CombatGuard(
            live=True,
            keepalive_idle_s=210.0,
            rpc=FakeRpc(),
            cua=FakeCua(),
            clock=lambda: now_s[0],
            wall_ms=lambda: int(now_s[0] * 1000),
        )

        # Poll 1 on login: initializes timer, does NOT fire keepalive
        r1 = guard.poll_once()
        self.assertEqual(r1["status"], "idle")

        # Advance 150s, then external player click touches lock mtime at t=1150 -> resets idle clock
        now_s[0] = 1150.0
        lock_mtime[0] = 1150.0
        self.assertEqual(guard.poll_once()["status"], "idle")

        # Advance to t=1300 (only 150s since external click) -> still idle
        now_s[0] = 1300.0
        self.assertEqual(guard.poll_once()["status"], "idle")

        # Advance to t=1365 (215s since external click) -> fires 'left' keepalive!
        now_s[0] = 1365.0
        r_left = guard.poll_once()
        self.assertEqual(r_left["status"], "executed")
        self.assertEqual(r_left["action"], "afk_keepalive")
        self.assertEqual(dispatched[-1], [{"action": "press_key", "key": "left"}])

        # Advance another 215s -> fires 'right' keepalive (net-neutral camera!)
        now_s[0] = 1580.0
        r_right = guard.poll_once()
        self.assertEqual(r_right["status"], "executed")
        self.assertEqual(dispatched[-1], [{"action": "press_key", "key": "right"}])

        # Logout resets timer; fresh login 500s later does NOT immediately fire keepalive
        logged_in[0] = False
        now_s[0] = 1600.0
        self.assertEqual(guard.poll_once()["status"], "skipped")
        logged_in[0] = True
        now_s[0] = 2200.0
        self.assertEqual(guard.poll_once()["status"], "idle")

    def test_acquire_input_lock_updates_mtime(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            lp = Path(tmp) / "cua.lock"
            lp.write_text("", encoding="ascii")
            old_ts = 1_700_000_000.0
            os.utime(lp, (old_ts, old_ts))
            self.assertAlmostEqual(cua_backend.last_input_lock_mtime(lp) or 0.0, old_ts, places=1)
            with cua_backend.acquire_input_lock(lock_path=lp, timeout_s=1.0):
                pass
            new_mt = cua_backend.last_input_lock_mtime(lp)
            self.assertIsNotNone(new_mt)
            assert new_mt is not None
            self.assertGreater(new_mt, old_ts + 1000.0)


if __name__ == "__main__":
    unittest.main()
