"""Find a local route to the perimeter of a staircase, retaining required door crossings."""
import heapq
import sqlite3

SIDES = ((-1, 0), (0, 1), (1, 0), (0, -1))
STEPS = (*SIDES, (-1, -1), (-1, 1), (1, -1), (1, 1))


def plan(start, goal, stairs, db):
    from atlas.query import AtlasDB
    from client.backend_local import LocalC11Backend
    from sim.pathfinding import SQ_BLOCKED
    sx, sy, plane = start
    radius = 24
    with sqlite3.connect(db.resolve().as_uri()+"?mode=ro", uri=True) as conn:
        regions = {r[0] for r in conn.execute("SELECT region_id FROM regions WHERE plane=?", (plane,))}
        doors = conn.execute("""SELECT p.loc_id,l.name,p.world_x,p.world_y,p.rotation
            FROM world_pois p JOIN locs l ON l.id=p.loc_id
            WHERE p.plane=? AND p.loc_type=0 AND l.is_door_or_gate AND p.world_x BETWEEN ? AND ?
            AND p.world_y BETWEEN ? AND ?""", (plane,sx-radius,sx+radius,sy-radius,sy+radius)).fetchall()
        landings = {}
        for stair in stairs:
            x,y,_ = stair["tile"]
            previous = [r for r in stair["past_live_landings"] if r["to"][2] == goal[2]]
            verb = previous[0]["verb"] if previous else ("Climb-up" if goal[2]>plane else "Climb-down")
            if verb not in stair["atlas_verbs"] or any(r["verb"] == verb and r["to"][2] != goal[2] for r in stair["past_live_landings"]):
                continue
            size = conn.execute("""SELECT l.size_x,l.size_y,p.rotation FROM locs l JOIN world_pois p ON l.id=p.loc_id
                WHERE p.world_x=? AND p.world_y=? AND p.plane=? AND p.loc_id=?""",(x,y,plane,stair["id"])).fetchone()
            if not size:
                continue
            w,h,rotation = size
            if rotation % 2:
                w,h = h,w
            perimeter = {(a,b) for a in range(x,x+w) for b in (y-1,y+h)}
            perimeter.update((a,b) for a in (x-1,x+w) for b in range(y,y+h))
            if previous:
                perimeter = {tuple(r["from"][:2]) for r in previous}
            for tile in perimeter:
                landings.setdefault(tile, []).append((stair, verb, bool(previous)))
    if not landings:
        return None
    edges = {}
    for ident,name,x,y,rotation in doors:
        dx,dy=SIDES[rotation]
        a,b=(x,y),(x+dx,y+dy)
        for src,dst in ((a,b),(b,a)):
            edges[src,dst]={"id":ident,"name":name,"tile":[x,y,plane],
                            "approach_tile":[*src,plane],"far_tile":[*dst,plane]}
    backend=LocalC11Backend(AtlasDB(db),start_x=sx,start_y=sy,plane=plane)
    try:
        if (backend.x,backend.y)!=(sx,sy):
            return None
        ox,oy,tm=backend._build_local_tilemap(sx,sy,radius,plane)
        dist={(sx,sy):0}
        parent={}
        queue=[(0,(sx,sy))]
        best=None
        while queue:
            cost,cur=heapq.heappop(queue)
            if cost!=dist[cur]:
                continue
            if best and cost>best[0]:
                break
            for stair,verb,known in landings.get(cur,[]):
                rank=cost+max(abs(stair["tile"][i]-goal[i]) for i in (0,1))
                if best is None or rank<best[0]:
                    best=(rank,cur,stair,verb,known)
            for dx,dy in STEPS:
                x,y=cur[0]+dx,cur[1]+dy
                if (abs(x-sx)>radius or abs(y-sy)>radius or ((x>>6)<<8 | (y>>6)) not in regions):
                    continue
                door=None
                if not tm.can_step_player(cur[0]-ox,cur[1]-oy,dx,dy):
                    door=edges.get((cur,(x,y)))
                    if not door or backend.get_collision_flag(x,y,plane) & SQ_BLOCKED:
                        continue
                new=cost+1+(3 if door else 0)
                if new < dist.get((x,y),float("inf")):
                    dist[x,y]=new
                    parent[x,y]=(cur,door)
                    heapq.heappush(queue,(new,(x,y)))
        if best is None:
            return None
        _,cur,stair,verb,known=best
        approach=[*cur,plane]
        steps=[]
        while cur in parent:
            prev,door=parent[cur]
            steps.append((cur,door))
            cur=prev
        steps.reverse()
        first=None
        for index,(far,door) in enumerate(steps):
            if door:
                waypoint=far
                for onward,another_door in steps[index+1:index+3]:
                    if another_door:
                        break
                    waypoint=onward
                first={**door,"clear_waypoint":[*waypoint,plane]}
                break
        return {"stair":stair,"verb":verb,"approach_tile":approach,
                "verb_landing_observed":known,"first_door":first,
                "conditional_door_count":sum(1 for _,d in steps if d)}
    finally:
        backend.close()
