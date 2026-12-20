"""Player entry point for using a staircase through at most one verified doorway."""
import argparse
import json
from pathlib import Path
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parent.parent


def command(*args):
    call = subprocess.run([str(ROOT/"rs"), *map(str,args)], capture_output=True, text=True)
    if call.returncode:
        raise ValueError(call.stderr.strip() or call.stdout.strip() or "Player command failed")
    return json.loads(call.stdout)


def door_snapshot(door):
    report = command("object", door["id"], *door["tile"], "Open")
    tile = report.get("tracked_tile") or {}
    if (tile.get("tile") != ",".join(map(str,door["tile"])) or "objects" not in tile
            or not report.get("player_tile") or report.get("sample_age_ms", 9999)>600):
        raise ValueError("Fresh loaded doorway tile unavailable")
    return any(obj["id"]==door["id"] for obj in tile["objects"])


def execute(goal):
    plan = command("traverse", *goal)
    if plan.get("actual_tile", [None]*3)[2] == goal[2]:
        return {"status":"already_on_destination_plane","actual_tile":plan["actual_tile"]}
    if plan.get("status")=="cross_door_before_stairs":
        door=plan["door"]
        if plan.get("conditional_door_count")!=1:
            return {"status":"cross_first_door_and_replan","step":plan}
        if door_snapshot(door):
            selected=command(*plan["use_if_open_offered"])
            if selected.get("selection_tick") is None:
                return {"status":"door_selection_unverified","observation":selected}
            deadline=time.monotonic()+2.5
            while door_snapshot(door):
                if time.monotonic()>=deadline:
                    return {"status":"door_change_unverified","observation":selected}
                time.sleep(0.1)
        else:
            # The empty footprint alone cannot identify the live door's state.
            history=command("history-object",door["id"])
            recent=any(row["tile"]==door["tile"] and row["action"]=="Open"
                       and 0<=time.time()*1000-row["ts_ms"]<=300000 for row in history)
            if not recent:
                return {"status":"door_state_unverified","door":door}
    elif plan.get("status") not in ("approach_stairs","select_stair_verb"):
        return {"status":"stair_route_unverified","step":plan}
    return command(*plan["use_from_approach"])


if __name__=="__main__":
    cli=argparse.ArgumentParser(description=__doc__)
    cli.add_argument("goal",nargs=3,type=int,metavar=("X","Y","PLANE"))
    try:
        print(json.dumps(execute(cli.parse_args().goal)))
    except (ValueError,OSError) as exc:
        sys.exit(str(exc))
