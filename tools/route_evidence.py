"""Compare the Atlas route endpoint to the intended tile and look up observed object actions."""
import argparse
import json
import os
import sqlite3
import sys
import time
from pathlib import Path

TRACES = Path.home() / "Library/Application Support/FreeRunescape/RuneLite Development/.runelite/freerunescape-traces"
DEFAULT_TWIN = Path.home() / "Developer/worktrees/freerunescape-feat-freerunescape-terminal-lua-poc"
ATLAS = Path("/tmp/freerunescape-atlas/atlas.sqlite")


def object_history(ids, plane=None, near=None, limit=6):
    if not ids:
        return []
    latest = {}
    for trace in sorted(TRACES.glob("npc-target-*.jsonl"), key=lambda p: p.stat().st_mtime_ns, reverse=True):
        with trace.open("rb") as stream:
            for line in stream:
                if b'"menu_selected"' not in line or not line.endswith(b"\n"):
                    continue
                event = json.loads(line)
                obj = event.get("selected_entity") or {}
                tile = obj.get("world_tile")
                if obj.get("kind") != "object" or obj.get("id") not in ids or not tile:
                    continue
                if plane is not None and tile[2] != plane:
                    continue
                if near and max(abs(tile[0]-near[0]), abs(tile[1]-near[1])) > 2:
                    continue
                key = (obj["id"], tuple(tile), obj["option"])
                if key not in latest or event["ts_ms"] > latest[key]["ts_ms"]:
                    latest[key] = {"id":obj["id"], "tile":tile, "action":obj["option"],
                                   "tick":event["tick"], "ts_ms":event["ts_ms"]}
    return sorted(latest.values(), key=lambda row:row["ts_ms"], reverse=True)[:limit]


def live_start():
    trace = max(TRACES.glob("npc-target-*.jsonl"), key=lambda p:p.stat().st_mtime_ns, default=None)
    if not trace:
        raise ValueError("Development trace missing")
    with trace.open("rb") as f:
        offset = max(0, trace.stat().st_size-262144)
        f.seek(offset)
        if offset:
            f.readline()
        lines = f.read().splitlines(keepends=True)
    for line in reversed(lines):
        if not line.endswith(b"\n") or b'"sample"' not in line:
            continue
        v = json.loads(line)
        if v.get("event") != "sample":
            continue
        tile = v.get("player_tile")
        if not v.get("logged_in") or not tile or not 0 <= time.time()*1000-v["ts_ms"] <= 1500:
            break
        if v.get("player_world_view") != 0:
            raise ValueError("Instance tile mapping unavailable")
        return tile
    raise ValueError("Fresh logged-in tile unavailable")


def observed_landings(placements):
    """Associate a selected staircase with the next transition near its placement."""
    outcomes = {}
    if not placements:
        return outcomes
    for trace in TRACES.glob("npc-target-*.jsonl"):
        previous = pending = None
        with trace.open("rb") as stream:
            for line in stream:
                if not line.endswith(b"\n"):
                    continue
                if b'"menu_selected"' in line:
                    pending = None
                    event = json.loads(line)
                    entity = event.get("selected_entity") or {}
                    key = (entity.get("id"), tuple(entity.get("world_tile") or []))
                    if (key in placements and entity.get("option") in placements[key]
                            and entity.get("kind") == "object" and entity.get("world_view") == 0):
                        pending = (key, entity["option"], event["tick"], event["ts_ms"])
                elif b'"sample"' in line:
                    if pending and previous:
                        key, verb, tick, ts = pending
                        before = json.loads(previous)
                        after = json.loads(line)
                        # The asynchronous writer can emit an older sample just after a menu receipt.
                        if after["ts_ms"] < ts:
                            if after["ts_ms"] >= before["ts_ms"]:
                                previous = line
                            continue
                        a, b = before.get("player_tile"), after.get("player_tile")
                        if (not all(v.get("logged_in") and v.get("player_world_view") == 0 for v in (before, after))
                                or not a or not b or a[2] != key[1][2]
                                or not 0 <= after["ts_ms"]-before["ts_ms"] <= 2000
                                or not 0 <= after["ts_ms"]-ts <= 15000 or not 0 <= after["tick"]-tick <= 24):
                            pending = None
                        elif a[2] != b[2] or max(abs(a[i]-b[i]) for i in (0, 1)) > 16:
                            if max(abs(a[i]-key[1][i]) for i in (0, 1)) <= 3:
                                record = {"verb": verb, "from": a, "to": b, "selection_tick": tick,
                                          "arrival_tick": after["tick"], "ts_ms": after["ts_ms"]}
                                index = (*key, verb, tuple(b))
                                if index not in outcomes or record["ts_ms"] > outcomes[index]["ts_ms"]:
                                    outcomes[index] = record
                            pending = None
                    previous = line
    return outcomes


def transition_options(atlas, start, goal):
    # Search at the destination's horizontal position on the current floor.
    stairs = atlas.nearest_pois(*goal[:2], plane=start[2], category="stairs_ladder", limit=8)
    candidates = [row for row in stairs if row["chebyshev_tiles"] <= 24]
    placements = {(row["loc_id"], (row["x"], row["y"], row["plane"])): row["actions"] for row in candidates}
    observed = observed_landings(placements)
    result = []
    for row in candidates:
        tile = (row["x"], row["y"], row["plane"])
        key = (row["loc_id"], tile)
        history = [rec for (ident, placement, _, _), rec in observed.items() if (ident, placement) == key]
        result.append({"name": row["name"], "id": row["loc_id"], "tile": tile,
                       "atlas_verbs": row["actions"], "past_live_landings": history})
    return {"status": "plane_transition_required", "start": start, "goal": goal,
            "nearby_stairs_on_start_plane": result}


def regional_path(backend, start, goal, db):
    """Retry a longer walking leg on decoded tiles without relocating the destination."""
    from sim.pathfinding import SQ_BLOCKED, TileMap, osrs_bfs_path_to_any
    padding = 24
    ox, oy = (min(start[i], goal[i])-padding for i in (0, 1))
    width = abs(start[0]-goal[0])+2*padding+1
    height = abs(start[1]-goal[1])+2*padding+1
    plane = start[2]
    with sqlite3.connect(db.resolve().as_uri()+"?mode=ro", uri=True) as conn:
        covered = {row[0] for row in conn.execute("SELECT region_id FROM regions WHERE plane=?", (plane,))}
    grid = TileMap(width, height)
    for x in range(width):
        wx = ox+x
        for y in range(height):
            wy = oy+y
            key = ((wx>>6)<<8) | (wy>>6)
            flags = backend.get_collision_flag(wx, wy, plane) if key in covered else SQ_BLOCKED
            if flags:
                grid.set_flags(x, y, flags)
    relative = osrs_bfs_path_to_any(grid, (start[0]-ox, start[1]-oy), [(goal[0]-ox,goal[1]-oy)],
                                    max_search_nodes=width*height, allow_partial=False)
    return [(ox+x, oy+y) for x,y in relative]


def route(start, goal, db, twin):
    if not db.is_file() or not (twin/"client/backend_local.py").is_file():
        raise ValueError("Real Atlas or v0.6 local backend unavailable")
    sys.path.insert(0,str(twin))
    from atlas.query import AtlasDB
    from client.backend_local import LocalC11Backend
    atlas = AtlasDB(db)
    if start[2] != goal[2]:
        return transition_options(atlas, start, goal)
    backend = LocalC11Backend(atlas, start_x=start[0], start_y=start[1], plane=start[2])
    try:
        result = backend.walk_to(*goal[:2])
        path = list(backend.path_queue)
        actual_start = [backend.x,backend.y,start[2]]
        regional = False
        distance = max(abs(start[i]-goal[i]) for i in (0, 1))
        if 45 < distance <= 128 and actual_start == list(start) and (not path or path[-1] != tuple(goal[:2])):
            extended = regional_path(backend, start, goal, db)
            if extended:
                path, regional = extended, True
    finally:
        backend.close()
    end = [*path[-1], start[2]] if path else actual_start
    with sqlite3.connect(db.resolve().as_uri()+"?mode=ro",uri=True) as conn:
        regions = {(x>>6,y>>6) for x,y in [start[:2],goal[:2],*path]}
        missing = [(rx,ry) for rx,ry in sorted(regions)
                   if not conn.execute("SELECT 1 FROM regions WHERE region_id=? AND plane=?",
                                       ((rx<<8)|ry,start[2])).fetchone()]
        nearby = conn.execute("""SELECT p.loc_id,l.name,p.world_x,p.world_y,p.loc_type,p.rotation FROM world_pois p
            JOIN locs l ON l.id=p.loc_id WHERE l.is_door_or_gate AND p.plane=?
            AND p.world_x BETWEEN ? AND ? AND p.world_y BETWEEN ? AND ?
            ORDER BY abs(p.world_x-?)+abs(p.world_y-?),p.loc_id LIMIT 6""",
            (start[2],end[0]-2,end[0]+2,end[1]-2,end[1]+2,end[0],end[1])).fetchall()
    if missing or actual_start != list(start):
        status = "unverified_coverage_or_start"
    elif not result.ok and not regional:
        status = "no_model_path"
    elif end == list(goal):
        status = "model_reaches_goal"
    else:
        status = "partial_model_path"
    doors = [{"id":i,"name":name,"tile":[x,y,start[2]],"loc_type":kind,"rotation":rotation}
             for i,name,x,y,kind,rotation in nearby]
    receipts = object_history({r["id"] for r in doors},start[2],end)
    # These are optional intermediate targets when the final tile is off screen.
    preview = [[*path[i],start[2]] for i in (19,39) if i < len(path)-1] if status == "model_reaches_goal" else []
    return {"status":status,"path_model":"regional_bfs" if regional else "local_backend",
            "intermediate_targets":preview,"start":start,"model_start":actual_start,"goal":goal,"model_endpoint":end,
            "steps":len(path),"first_tiles":path[:3],"missing_regions":missing,
            "nearby_atlas_doors":doors,"past_live_selections":receipts}


if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    cmd=parser.add_subparsers(dest="cmd",required=True)
    cmd.add_parser("history-object").add_argument("id",type=int)
    r=cmd.add_parser("route")
    r.add_argument("goal",nargs=3,type=int,metavar=("X","Y","PLANE"))
    r.add_argument("--from",dest="start",nargs=3,type=int)
    r.add_argument("--db",type=Path,default=ATLAS)
    r.add_argument("--twin",type=Path,default=Path(os.environ.get("FREERUNESCAPE_TWIN",DEFAULT_TWIN)))
    args=parser.parse_args()
    try:
        output=object_history({args.id}) if args.cmd=="history-object" else route(args.start or live_start(),args.goal,args.db,args.twin)
    except (ValueError,OSError,sqlite3.Error,ImportError) as exc:
        sys.exit(str(exc))
    print(json.dumps(output))
