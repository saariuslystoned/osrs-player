"""Choose the next doorway or stair interaction from one live sample and the twin."""
import argparse
import json
import os
from pathlib import Path
import runpy
import sqlite3
import sys
import time

from stair_approach import plan as stair_approach
from route_evidence import ATLAS, DEFAULT_TWIN, TRACES, route


def door_detours(model, goal, db, twin):
    """Verify both walkable legs on either side of a straight door in the static map."""
    if model["status"] not in ("no_model_path", "partial_model_path"):
        return []
    start = model["start"]
    end = model["model_endpoint"]
    # A path ending at a wall can be several tiles from the entrance of that room.
    x, y, plane = goal
    with sqlite3.connect(db.resolve().as_uri()+"?mode=ro", uri=True) as conn:
        rows = conn.execute("""SELECT p.loc_id,l.name,p.world_x,p.world_y,p.rotation
            FROM world_pois p JOIN locs l ON l.id=p.loc_id
            WHERE p.plane=? AND p.loc_type=0 AND l.is_door_or_gate AND p.world_x BETWEEN ? AND ?
            AND p.world_y BETWEEN ? AND ? ORDER BY abs(p.world_x-?)+abs(p.world_y-?),p.loc_id LIMIT 8""",
            (plane,x-8,x+8,y-8,y+8,x,y)).fetchall()

    if max(abs(end[i]-goal[i]) for i in (0,1)) > 12:
        rows = []
    for nearby in model["nearby_atlas_doors"]:
        if nearby["loc_type"] == 0:
            row = (nearby["id"],nearby["name"],*nearby["tile"][:2],nearby["rotation"])
            if row not in rows:
                rows.append(row)

    def steps(a,b):
        if a == b:
            return 0
        leg = route(a,b,db,twin)
        return leg["steps"] if leg["status"] == "model_reaches_goal" else None

    detours = []
    for ident,name,x,y,rotation in rows:
        dx,dy = ((-1,0),(0,1),(1,0),(0,-1))[rotation]
        anchor, adjacent = [x,y,plane], [x+dx,y+dy,plane]
        for approach, far in ((anchor,adjacent),(adjacent,anchor)):
            before = steps(start,approach)
            if before is None:
                continue
            after = steps(far,goal)
            if after is not None:
                detours.append({"id":ident,"name":name,"tile":anchor,"loc_type":0,"rotation":rotation,
                                "approach_tile":approach,"far_tile":far,"modeled_steps":before+1+after})
    return sorted(detours,key=lambda door:door["modeled_steps"])


def decision(report, goal, model):
    here = report["player_tile"]
    if here == goal:
        return {"status": "arrived", "evidence": "live_player_tile"}
    if model["status"] == "plane_transition_required":
        approach = model.get("stair_approach")
        if approach is None:
            return {"status": "stair_approach_unverified", "candidates": model["nearby_stairs_on_start_plane"]}
        use = ["use-object", approach["stair"]["id"], *approach["stair"]["tile"],
               approach["verb"], "--expect-plane", goal[2]]
        door = approach["first_door"]
        if door:
            return {"status": "cross_door_before_stairs", "door": door,
                    "inspect": ["object", door["id"], *door["tile"], "Open"],
                    "use_if_open_offered": ["use-object", door["id"], *door["tile"], "Open"],
                    "walk_target_after_open": door["clear_waypoint"], "if_walk_default_is_close": "Walk here",
                    "then": approach["stair"]["tile"], "conditional_door_count": approach["conditional_door_count"],
                    "use_from_approach": use}
        return {"status": "approach_stairs" if here != approach["approach_tile"] else "select_stair_verb",
                "approach_tile": approach["approach_tile"], "stair": approach["stair"], "verb": approach["verb"],
                "verb_landing_observed": approach["verb_landing_observed"], "verify_plane": goal[2],
                "use_from_approach": use}
    detours = model.get("door_detours") or []
    if model["status"] not in ("model_reaches_goal", "partial_model_path") and not detours:
        return {"status": "reobserve_route", "model_status": model["status"]}
    partial = model["status"] == "partial_model_path"
    candidates = detours or [d for d in model["nearby_atlas_doors"] if partial and d["tile"] == model["model_endpoint"]]
    hovered = report.get("first_menu_entity") or {}
    object_tile = hovered.get("world_tile")
    if (hovered.get("kind") == "object" and hovered.get("world_view") == report["player_world_view"]
            and hovered.get("option") == "Close" and object_tile == goal):
        return {"status": "walk_via_named_row", "walk_target": goal, "live_default": "Close",
                "aim": ["aim", *goal], "menu_row": "Walk here"}
    for door in candidates:
        if (hovered.get("kind") == "object" and hovered.get("world_view") == report["player_world_view"]
                and hovered.get("id") == door["id"] and object_tile == door["tile"] and hovered.get("option") == "Open"):
            return {"status": "open_door", "door": door, "live_verb": "Open", "walk_target_after_open": goal,
                    "menu_row": "Open " + door["name"]}
    if candidates:
        door = candidates[0]
        return {"status": "inspect_door", "candidates": candidates, "walk_target": goal,
                "inspect": ["object", door["id"], *door["tile"], "Open"],
                "use_if_open_offered": ["use-object", door["id"], *door["tile"], "Open"],
                "model_endpoint": model["model_endpoint"]}
    if partial:
        return {"status": "reobserve_route", "model_endpoint": model["model_endpoint"]}
    result = {"status": "walk_toward_goal", "walk_target": goal, "aim": ["aim", *goal]}
    if model.get("intermediate_targets"):
        result["if_goal_off_screen"] = model["intermediate_targets"]
    return result


def preview_next_leg(first, second, db, twin):
    model = route(first, second, db, twin)
    preview = {"planned_from": first, "goal": second, "model_status": model["status"]}
    if "model_endpoint" in model:
        preview.update(model_endpoint=model["model_endpoint"], steps=model["steps"])
    if model["status"] == "model_reaches_goal":
        preview["next_walk_target"] = second
    elif model["status"] == "plane_transition_required":
        preview["candidate_stairs"] = model["nearby_stairs_on_start_plane"]
    return preview


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("goal", type=int, nargs=3, metavar=("X", "Y", "PLANE"))
    parser.add_argument("--then", nargs=3, type=int, metavar=("X", "Y", "PLANE"),
                        help="Preview a second route from the planned first arrival")
    parser.add_argument("--trial", action="store_true", help="Log this doorway observation for the live benchmark")
    args = parser.parse_args()
    for x, y, plane in (args.goal, args.then or args.goal):
        if not (0 <= x < 16384 and 0 <= y < 16384 and 0 <= plane < 4):
            parser.error("Invalid world tile")
    started_ms = time.time_ns() // 1000000
    if args.trial:
        record({"event": "requested", "ts_ms": started_ms, "goal": args.goal, "pid": os.getpid()})
    trace = max(TRACES.glob("npc-target-*.jsonl"), key=lambda p: p.stat().st_mtime_ns, default=None)
    if trace is None:
        raise ValueError("Development trace unavailable")
    summarize = runpy.run_path(str(Path(__file__).with_name("observe")))["summarize"]
    report = summarize(trace, None, None, False)
    if not report.get("player_tile") or report.get("player_world_view") != 0 or report.get("state") == "stale_sample":
        raise ValueError("Fresh player tile in the top-level world required")
    goal = args.goal
    here = report["player_tile"]
    twin = Path(os.environ.get("FREERUNESCAPE_TWIN", DEFAULT_TWIN))
    model = None if here == goal else route(here, goal, ATLAS, twin)
    if model is not None:
        if model["status"] == "plane_transition_required":
            model["stair_approach"] = stair_approach(here, goal, model["nearby_stairs_on_start_plane"], ATLAS)
        else:
            model["door_detours"] = door_detours(model, goal, ATLAS, twin)
    result = decision(report, goal, model)
    output = {"planner_revision": 4, "goal": goal, "actual_tile": here, "sample_tick": report["tick"], **result}
    if args.then is not None:
        output["next_leg_preview"] = preview_next_leg(goal, args.then, ATLAS, twin)
    if args.trial:
        record({"event": "decision", "ts_ms": time.time_ns() // 1000000, "pid": os.getpid(),
                "started_ms": started_ms, "frame_ms": report["frame_ts_ms"], "trace": trace.name, **output})
    print(json.dumps(output))


def record(event):
    log = Path(__file__).resolve().parent.parent / ".codex" / "doorway-trials.jsonl"
    log.parent.mkdir(exist_ok=True)
    with log.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(event) + "\n")


if __name__ == "__main__":
    try:
        main()
    except (ValueError, OSError, ImportError, sqlite3.Error) as exc:
        sys.exit(str(exc))
