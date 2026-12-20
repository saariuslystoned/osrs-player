"""Track a single intended doorway crossing using observed player tiles."""
import json
from pathlib import Path
import sqlite3
import tempfile
import time

DIRECTIONS = {"north": (0, 1), "south": (0, -1), "east": (1, 0), "west": (-1, 0)}
INTENT = Path(__file__).resolve().parent.parent / ".codex" / "doorway-intent.json"


def samples(stream):
    while line := stream.readline():
        if not line.endswith(b"\n"):
            break
        if b'"sample"' in line:
            row = json.loads(line)
            if row.get("event") == "sample":
                yield row


def usable(row, plane):
    tile = row.get("player_tile") or []
    return row.get("logged_in") and row.get("player_world_view") == 0 and len(tile) == 3 and tile[2] == plane


def arm(trace, door, direction):
    with trace.open("rb") as stream:
        size = stream.seek(0, 2)
        stream.seek(max(0, size - 262144))
        if stream.tell():
            stream.readline()
        start = None
        for row in samples(stream):
            start = row
            offset = stream.tell()
    if not start or not usable(start, door[2]) or not 0 <= time.time()*1000 - start["ts_ms"] <= 2000:
        raise ValueError("Fresh player tile on the doorway plane required")
    intent = {"trace": trace.name, "door": list(door), "direction": direction, "offset": offset,
              "start": {k: start[k] for k in ("player_tile", "tick", "ts_ms")}}
    INTENT.parent.mkdir(exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", dir=INTENT.parent, delete=False) as out:
        json.dump(intent, out)
        path = Path(out.name)
    path.replace(INTENT)
    return intent


def evaluate(intent, rows):
    door = intent["door"]
    dx, dy = DIRECTIONS[intent["direction"]]

    def position(tile):
        x, y = tile[0]-door[0], tile[1]-door[1]
        return x*dx + y*dy, x*dy - y*dx

    prev = intent["start"]
    last_move_tick = prev["tick"]
    passed = False
    returned = False
    for row in rows:
        if not usable(row, door[2]) or row["tick"] < prev["tick"]:
            return {"status": "observation_interrupted"}
        before, after = prev["player_tile"], row["player_tile"]
        a, u = position(before)
        b, v = position(after)
        if before != after:
            last_move_tick = row["tick"]
        continuous = (0 <= row["ts_ms"] - prev["ts_ms"] <= 1600 and row["tick"] - prev["tick"] <= 2
                      and max(abs(after[i]-before[i]) for i in (0, 1)) <= 2)
        if continuous and a <= 0 < b and u == v == 0:
            passed, returned = True, False
        if passed and b <= 0:
            passed, returned = False, True
        prev = row

    side, _ = position(prev["player_tile"])
    stationary = prev["tick"] - last_move_tick
    if passed:
        status = "crossed"
    elif returned:
        status = "back_on_start_side"
    elif side > 0:
        status = "far_side_crossing_unobserved"
    elif stationary >= 4:
        status = "stalled_before_crossing"
    else:
        status = "approaching"
    return {"status": status, "door": door, "direction": intent["direction"], "player_tile": prev["player_tile"],
            "tick": prev["tick"], "stationary_ticks": stationary}


def current(trace, intent=None):
    if intent is None:
        if not INTENT.exists():
            return None
        intent = json.loads(INTENT.read_text())
    if intent["trace"] != trace.name or time.time()*1000 - intent["start"]["ts_ms"] > 120000:
        return None
    with trace.open("rb") as stream:
        stream.seek(intent["offset"])
        return evaluate(intent, samples(stream))


def stalled_at_door(trace, report, atlas):
    """Surface the current door verb when the character stops beside the hovered placement."""
    entity = report.get("first_menu_entity") or {}
    door = entity.get("world_tile")
    tile = report.get("player_tile")
    if (entity.get("kind") != "object" or entity.get("option") not in ("Open", "Close") or entity.get("world_view") != 0
            or not door or not tile or door[2] != tile[2]
            or max(abs(tile[i]-door[i]) for i in (0, 1)) > 2 or not atlas.is_file()):
        return None
    with trace.open("rb") as stream:
        size = stream.seek(0, 2)
        stream.seek(max(0, size-262144))
        if stream.tell():
            stream.readline()
        first = last = None
        for row in samples(stream):
            if (not usable(row, tile[2]) or row["player_tile"] != tile or
                    (last and row["ts_ms"] - last["ts_ms"] > 1600)):
                first = last = None
            if usable(row, tile[2]) and row["player_tile"] == tile:
                first = first or row
                last = row
    if not last or last["tick"] != report["tick"] or last["tick"]-first["tick"] < 4:
        return None
    try:
        with sqlite3.connect(atlas.resolve().as_uri()+"?mode=ro", uri=True) as conn:
            known = conn.execute("SELECT name FROM locs WHERE id=? AND is_door_or_gate",
                                 (entity["id"],)).fetchone()
    except sqlite3.Error:
        return None
    if known:
        return {"name": known[0], "id": entity["id"], "tile": door, "live_verb": entity["option"],
                "stationary_ticks_observed": last["tick"]-first["tick"],
                "hint": ("If this is your exit, select Open, then walk to a tile beyond it and verify the crossing."
                         if entity["option"] == "Open" else
                         "The door is open and Close is the default here. Choose a ground tile farther through the doorway or the named Walk here row, then verify the crossing.")}
