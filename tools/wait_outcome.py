"""Read player outcomes after a pre-input cursor. All commands are observations."""
import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import time

from crossing import DIRECTIONS, evaluate
from route_evidence import TRACES

TERMINAL = Path.home() / "osrs-terminal/bin/osrs-term"


def terminal_snapshot(mode):
    cli = os.environ.get("OSRS_TERMINAL_BIN", str(TERMINAL))
    source_dir = Path(cli).resolve().parent.parent / "src"
    if mode == "rpc" and (source_dir / "osrs_terminal/rpc_client.py").is_file():
        if str(source_dir) not in sys.path:
            sys.path.insert(0, str(source_dir))
        from osrs_terminal.rpc_client import RuneLiteRpcClient

        try:
            raw = RuneLiteRpcClient(timeout=0.5).snapshot()
        except (OSError, ValueError):
            return {"source": "rpc", "connected": False}
        stamp = raw.get("ts_ms")
        return {"source": "rpc", "connected": True, "logged_in": raw.get("logged_in"),
                "tick": raw.get("tick"), "dialogue": raw.get("dialogue"),
                "stale_ms": time.time_ns() // 1000000 - stamp if isinstance(stamp, int) else None}
    raw = subprocess.check_output([cli, "--mode", mode, "--no-wikisync", "status", "--json"], timeout=4)
    return json.loads(raw)["snapshot"]


def fresh(snapshot, mode):
    age = snapshot.get("stale_ms")
    return (snapshot.get("source") == mode and snapshot.get("connected") and snapshot.get("logged_in")
            and isinstance(age, (int, float)) and 0 <= age <= 2000)


def mark(path):
    with path.open("rb") as stream:
        size = stream.seek(0, 2)
        stream.seek(max(0, size - 262144))
        if stream.tell():
            stream.readline()
        sample = None
        offset = stream.tell()
        while line := stream.readline():
            if not line.endswith(b"\n"):
                break
            offset = stream.tell()
            row = json.loads(line)
            if row.get("event") == "sample":
                sample = row
        if (not sample or not sample.get("logged_in") or sample.get("player_world_view") != 0
                or not sample.get("player_tile") or not 0 <= time.time()*1000-sample["ts_ms"] <= 2000):
            raise ValueError("Fresh top-level player sample required")
        return {"trace": path.name, "offset": offset, "start": {
            key: sample[key] for key in ("tick", "ts_ms", "player_tile")}}


def wait(stream, cursor, args, rpc=terminal_snapshot):
    start = cursor["start"]
    deadline = time.monotonic() + args.timeout
    latest = previous = start
    selected = None
    last_rpc = 0
    stream.seek(cursor["offset"])
    while time.monotonic() <= deadline:
        pos = stream.tell()
        line = stream.readline()
        if not line.endswith(b"\n"):
            stream.seek(pos)
            if selected is not None and time.monotonic() - last_rpc >= 0.3:
                last_rpc = time.monotonic()
                snap = rpc("rpc")
                if not fresh(snap, "rpc"):
                    return {"status": "selected_dialogue_unobserved", "selection_tick": selected}
                dlg = snap.get("dialogue") or {}
                if (snap["tick"] >= selected and dlg.get("open")
                        and (dlg.get("speaker") or "").casefold() == args.speaker.casefold()):
                    return {"status": "dialogue_visible", "speaker": dlg["speaker"], "tick": snap["tick"],
                            "selection_tick": selected}
            time.sleep(0.04)
            continue
        row = json.loads(line)
        if row.get("logged_in") is False or row.get("tick", start["tick"]) < start["tick"]:
            return {"status": "observation_interrupted"}
        if args.npc and row.get("event") == "menu_selected":
            actor = row.get("npc") or {}
            if (row.get("option") != "Talk-to" or [actor.get("id"), actor.get("index")] != args.npc
                    or actor.get("world_view") != 0):
                return {"status": "different_selection", "action": row.get("action_type"), "tick": row["tick"]}
            selected = row["tick"]
            if not args.speaker:
                return {"status": "selected_talk", "selection_tick": selected}
        if row.get("event") != "sample":
            continue
        tile = row.get("player_tile")
        if not tile or row.get("player_world_view") != 0:
            return {"status": "observation_interrupted"}
        latest = {key: row[key] for key in ("tick", "ts_ms", "player_tile")}
        if args.tile and tile == args.tile:
            status = "tile_observed"
        elif args.plane is not None and start["player_tile"][2] != args.plane and tile[2] == args.plane:
            status = "plane_changed"
        elif args.door:
            door = list(map(int, args.door[:3]))
            result = evaluate({"door": door, "direction": args.door[3], "start": previous}, [row])
            status = "crossed" if previous["player_tile"][2] == door[2] and result["status"] == "crossed" else None
        else:
            status = None
        if status:
            return {"status": status, **latest}
        previous = latest
    return {"status": "pending", "last_observed": latest, "selection_tick": selected}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("mark")
    sub.add_parser("sense")
    sub.add_parser("dialogue")
    outcome = sub.add_parser("wait")
    outcome.add_argument("cursor", help="Quoted JSON from ./rs mark before the input")
    outcomes = outcome.add_mutually_exclusive_group(required=True)
    outcomes.add_argument("--tile", nargs=3, type=int)
    outcomes.add_argument("--plane", type=int, choices=range(4))
    outcomes.add_argument("--door", nargs=4, metavar=("X","Y","PLANE","DIRECTION"))
    outcomes.add_argument("--npc", nargs=2, type=int, metavar=("ID","INDEX"))
    outcome.add_argument("--speaker", help="After a matching Talk-to receipt, check the named dialogue using RPC")
    outcome.add_argument("--timeout", type=float, default=6)
    args = parser.parse_args()
    if args.command == "dialogue":
        snap = terminal_snapshot("rpc")
        if not fresh(snap, "rpc") or not isinstance(snap.get("dialogue"), dict):
            return {"status": "dialogue_unobserved", "source": "rpc"}
        return {"status": "observed", "source": "rpc", "tick": snap["tick"],
                "age_ms": snap["stale_ms"], "dialogue": snap["dialogue"]}
    if args.command == "sense":
        snap = terminal_snapshot("live-trace")
        if not fresh(snap, "live-trace"):
            return {"status": "live_observation_unavailable", "source": snap.get("source")}
        p = snap["player"]
        return {"status": "observed", "source": snap["source"], "age_ms": snap["stale_ms"], "tick": snap["tick"],
                "tile": [p.get(k) for k in ("x","y","plane")]}
    traces = Path(os.environ.get("OSRS_OUTCOME_TRACE_DIR", str(TRACES)))
    path = max(traces.glob("npc-target-*.jsonl"), key=lambda p: p.stat().st_mtime_ns, default=None)
    if path is None:
        return {"status": "trace_unavailable"}
    if args.command == "mark":
        return mark(path)
    if not 0 < args.timeout <= 60 or args.speaker and not args.npc:
        parser.error("Expected timeout in (0,60] and --npc with --speaker")
    if args.door:
        list(map(int, args.door[:3]))
        if args.door[3] not in DIRECTIONS:
            parser.error("Expected north, south, east or west")
    cursor = json.loads(args.cursor)
    if (path.name != cursor["trace"] or not 0 <= cursor["offset"] <= path.stat().st_size
            or not 0 <= time.time()*1000 - cursor["start"]["ts_ms"] <= 120000):
        return {"status": "cursor_expired"}
    with path.open("rb") as stream:
        return wait(stream, cursor, args)


if __name__ == "__main__":
    try:
        print(json.dumps(main()))
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as exc:
        sys.exit(f"Observation failed: {exc}")
