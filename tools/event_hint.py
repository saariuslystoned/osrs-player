"""Recognize nearby optional random events and surface exact recommended handling."""
import os
import sys
import time
from pathlib import Path

from wait_outcome import TERMINAL

_XP_LAMP_EVENTS = frozenset({"genie", "dunce", "count check"})
_QUICK_REWARD_EVENTS = frozenset({"sandwich lady", "quiz master"})


def classify(actors):
    dismissible = [a for a in actors if "Dismiss" in (a.get("actions") or [])]
    if not dismissible:
        return None
    for a in dismissible:
        name = str(a.get("name") or "")
        low = name.strip().casefold()
        if low in _XP_LAMP_EVENTS:
            return {
                "event": name,
                "target": name,
                "id": a.get("id"),
                "index": a.get("index"),
                "tile": a.get("tile"),
                "recommended_action": "talk_for_xp_lamp",
                "lamp_rule": "Use lamp/book IMMEDIATELY (unbankable): Agility now, Slayer once Slayer >= 50.",
                "ownership": "confirm addressed overhead or dialogue",
            }
    for a in dismissible:
        name = str(a.get("name") or "")
        low = name.strip().casefold()
        if low in _QUICK_REWARD_EVENTS:
            return {
                "event": name,
                "target": name,
                "id": a.get("id"),
                "index": a.get("index"),
                "tile": a.get("tile"),
                "recommended_action": "talk_if_safe_else_dismiss",
                "note": "Sandwich lady: read exact snack requested in dialogue and click it; Quiz Master: answer odd-one-out for Mystery box.",
                "ownership": "confirm addressed overhead or dialogue",
            }
    crowns = [a for a in actors if a.get("id") == 5431 and a.get("name") == "Frog"
              and "Talk-to" in (a.get("actions") or [])]
    if len(crowns) == 1 and any(a.get("name") == "Frog" for a in dismissible):
        a = crowns[0]
        return {"event": "Kiss the frog", "target": a["name"], "id": a["id"], "index": a["index"],
                "tile": a["tile"], "recommended_action": "dismiss_or_kiss",
                "ownership": "confirm addressed overhead or dialogue"}
    return {
        "event": "nearby dismissible NPC",
        "names": sorted({a.get("name") or "unknown" for a in dismissible}),
        "recommended_action": "dismiss",
        "ownership": "unverified",
    }


def nearby_event():
    cli = Path(os.environ.get("OSRS_TERMINAL_BIN", str(TERMINAL)))
    sys.path.insert(0, str(cli.resolve().parent.parent / "src"))
    try:
        from osrs_terminal.rpc_client import RuneLiteRpcClient
        scene = RuneLiteRpcClient(timeout=0.35).entities(radius=8)
        if scene.get("logged_in") and 0 <= time.time()*1000 - scene.get("ts_ms", 0) <= 1500:
            return classify(scene.get("npcs") or [])
    except (ImportError, OSError, ValueError):
        pass
    return None
