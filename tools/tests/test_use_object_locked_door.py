"""Regression tests for locked-door chat classification in tools/use_object.py."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

TOOLS_DIR = Path(__file__).resolve().parents[1]
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import use_object as uo  # noqa: E402


class UseObjectLockedDoorTests(unittest.TestCase):
    def test_recent_locked_door_chat_matches_securely_closed_and_locked_phrases(self) -> None:
        snap = {
            "tick": 81058,
            "recent_chat": [
                {"tick": 81040, "type": "GAMEMESSAGE", "text": "You drink the beer."},
                {"tick": 81056, "type": "GAMEMESSAGE", "text": "This door is securely closed."},
            ],
        }
        self.assertEqual(uo._recent_locked_door_chat(snap, 81055), "This door is securely closed.")
        # Stale chat before selection_tick must be ignored
        self.assertIsNone(uo._recent_locked_door_chat(snap, 81057))

        for msg in ("It's locked.", "This door is locked.", "The gate won't budge.", "It is firmly shut."):
            s2 = {"tick": 100, "recent_chat": [{"tick": 100, "text": msg}]}
            self.assertEqual(uo._recent_locked_door_chat(s2, 100), msg)

        # Normal non-locked chat returns None
        s_ok = {"tick": 100, "recent_chat": [{"tick": 100, "text": "You open the door."}]}
        self.assertIsNone(uo._recent_locked_door_chat(s_ok, 100))


if __name__ == "__main__":
    unittest.main()
