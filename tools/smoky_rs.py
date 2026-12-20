#!/usr/bin/env python3
"""Read-only next-step evidence for the supervised OSRS player."""
import argparse
from contextlib import closing
import importlib.util
import json
import os
from pathlib import Path
import sqlite3
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parent))
from lib import safe_fs

TRACE_DIR = Path.home() / 'Library/Application Support/FreeRunescape/RuneLite Development/.runelite/freerunescape-traces'
OBSERVER = Path(__file__).with_name('rs_observer.py')
# These are itinerary leads, never claims of direct-click reachability.
ITINERARY = [('southbound trace start', (3025,3331,0)), ('southbound trace end', (3040,3314,0)), ('Aggie vicinity', (3088,3258,0))]

# Observed running samples, not collision-verified edges (quest-trials southbound record).
SOUTH_TRACE = [(3025, 3331, 0), (3023, 3331, 0), (3021, 3331, 0), (3019, 3330, 0), (3017, 3330, 0), (3015, 3329, 0), (3013, 3327, 0), (3011, 3325, 0), (3009, 3323, 0), (3008, 3322, 0), (3010, 3322, 0), (3012, 3322, 0), (3013, 3323, 0), (3015, 3323, 0), (3017, 3323, 0), (3019, 3323, 0), (3020, 3323, 0), (3020, 3321, 0), (3021, 3320, 0), (3023, 3319, 0), (3025, 3318, 0), (3026, 3316, 0), (3028, 3315, 0), (3029, 3314, 0), (3031, 3314, 0), (3033, 3314, 0), (3035, 3314, 0), (3037, 3314, 0), (3039, 3314, 0), (3040, 3314, 0)]

def module(path, name):
    spec = importlib.util.spec_from_file_location(name, path)
    result = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(result)
    return result

def load_collision(db, plane):
    from sim.region_loader import list_sqlite_regions, load_cluster_from_sqlite, load_region_into_tilemap
    from sim.pathfinding import CollisionFlag
    rows = [r for r in list_sqlite_regions(db) if r['plane'] == plane]
    if not rows:
        return None, (0, 0), []
    if len(rows) > 64:
        raise ValueError('Select a collision cache of at most 64 regions')
    minx, miny = min(r['region_x'] for r in rows), min(r['region_z'] for r in rows)
    if (max(r['region_x'] for r in rows)-minx+1)*(max(r['region_z'] for r in rows)-miny+1) > 64:
        raise ValueError('Collision bounding rectangle exceeds 64 regions')
    region = load_cluster_from_sqlite(db, [r['region_key'] for r in rows])
    # The twin initializes absent cells to zero. Unknown cells must instead block.
    region.flags[:] = [int(CollisionFlag.BLOCK_ALL)] * len(region.flags)
    from urllib.parse import quote
    with closing(sqlite3.connect('file:'+quote(str(db.resolve()), safe='/:')+'?mode=ro', uri=True)) as conn:
        for r in rows:
            for x,y,flags in conn.execute('SELECT x,y,native_flags FROM tiles WHERE region_key=?', (r['region_key'],)):
                if 0 <= x < 64 and 0 <= y < 64:
                    gx,gy=(r['region_x']-minx)*64+x,(r['region_z']-miny)*64+y
                    region.flags[gx*region.height+gy]=flags
    return load_region_into_tilemap(region), (minx*64,miny*64), rows

def route_goals(start):
    if start == ITINERARY[-1][1]:
        return []
    progress = None
    for i, point in enumerate(SOUTH_TRACE):
        if start == point:
            progress = i
            break
    if progress is None:
        for i, (a, b) in enumerate(zip(SOUTH_TRACE, SOUTH_TRACE[1:])):
            if (start[2] == a[2] == b[2]
                    and min(a[0], b[0]) <= start[0] <= max(a[0], b[0])
                    and min(a[1], b[1]) <= start[1] <= max(a[1], b[1])
                    and (start[0]-a[0])*(b[1]-a[1]) == (start[1]-a[1])*(b[0]-a[0])):
                progress = i
                break
    if progress is not None:
        remaining = SOUTH_TRACE[progress+1:]
        points = list(dict.fromkeys(([remaining[0], remaining[-1]] if remaining else [])))
        return [('southbound trace', point) for point in points] + [ITINERARY[-1]]
    goals = [(name, tile) for name, tile in ITINERARY[:-1]
             if start[1] >= tile[1] and max(abs(start[0]-tile[0]), abs(start[1]-tile[1])) > 2]
    return goals + [ITINERARY[-1]]

def next_steps(report, twin, db=None, available=(), trials=()):
    sys.path.insert(0, str(twin))
    from sim.world_router import build_default_world_graph, route_world
    from sim.pathfinding import osrs_bfs_path
    start = tuple(report['player_tile'])
    graph = build_default_world_graph()
    unknown = set(available)-{e.name for e in graph.portals}
    if unknown:
        raise ValueError('Unknown transports: '+', '.join(sorted(unknown)))
    graph.portals[:] = [e for e in graph.portals if e.name in available]
    tmap, origin, coverage = load_collision(db, start[2]) if db else (None, (0,0), [])
    loaded_plane = start[2]
    legs, candidates = [], []
    current, verified_prefix = start, True
    for name, goal in route_goals(start):
        same_plane = current[2] == goal[2] == loaded_plane
        route = route_world(current, goal, graph=graph, region=tmap if same_plane else None,
                            origin=origin, agility_lvl=99, magic_lvl=99, use_c_kernel=False,
                            running=False, varbits={e.req_varbit_id:e.req_varbit_min
                                                   for e in graph.portals if e.req_varbit_id})
        path=[]
        if tmap and same_plane:
            a=(current[0]-origin[0],current[1]-origin[1]); b=(goal[0]-origin[0],goal[1]-origin[1])
            if all(0<=p[0]<tmap.width and 0<=p[1]<tmap.height for p in (a,b)):
                path=osrs_bfs_path(tmap,a,b,allow_partial=False,max_search_nodes=tmap.width*tmap.height)
        certainty='collision_verified' if path else 'estimated_link'
        legs.append({'name':name,'from':current,'to':goal,'certainty':certainty,
                     'model_reachable':route['reachable'],'model_seconds':route['sim_time_s'],
                     'transports':route['portals_used']})
        if not route['reachable']:
            break
        if path and verified_prefix and not route['portals_used']:
            indices = list(range(11,len(path),12))
            if not indices or indices[-1] != len(path)-1:
                indices.append(len(path)-1)
            for i in indices:
                if len(candidates) == 2:
                    break
                x,y=path[i]
                candidates.append({'tile':[x+origin[0],y+origin[1],loaded_plane],
                                   'certainty':'collision_verified','reachable':True})
        else:
            verified_prefix = False
            if len(candidates) < 2:
                points = route['waypoints'][1:3] if route['portals_used'] else [goal]
                for point in points[:2-len(candidates)]:
                    candidates.append({'tile':point,'certainty':'estimated_link','reachable':False,
                                       'via_available_transports':route['portals_used']})
        current=goal
    traces = [] if start == ITINERARY[-1][1] else [SOUTH_TRACE] + [t.get('tiles_in_order', []) for t in trials]
    for tiles in traces:
        normalized = [tuple(t) for t in tiles]
        if start in normalized and not any(c['reachable'] for c in candidates):
            index = normalized.index(start)
            observed = normalized[index+1:index+3]
            if observed:
                candidates = [{'tile':list(p), 'certainty':'observed_trace', 'reachable':False} for p in observed]
                break
    return {'next':candidates[:2], 'legs':legs, 'collision_regions':[r['region_key'] for r in coverage],
            'transport_policy':'Only explicitly confirmed available transport names are enabled',
            'missing_coverage':'Unloaded cells are blocked; estimated links do not establish reachability',
            'arrival_lead_only':list(ITINERARY[-1][1])}

def encounter(report, target):
    matching = report.get('target','').casefold() == target.casefold()
    actors=report.get('npcs',[]) if matching else []
    rows=report.get('named_options',[]) if matching else []
    identities={(a['id'],a['index'],a['world_view']) for a in actors}
    named=[r for r in rows if (r.get('id'),r.get('index'),r.get('world_view')) in identities]
    objects=[{k:r[k] for k in ('id','world_tile','world_view','option','action_type') if k in r}
             for r in report.get('entity_options',[]) if r.get('kind')=='object']
    selection = report.get('last_client_selection') or {}
    selected = bool(matching and report.get('selection_recent') and selection.get('named_target') and selection.get('target_name','').casefold() == target.casefold())
    return {'target':target,'observer_target_matches':matching,
            'recent_named_selection': {k:selection[k] for k in ('option','action_type','selected_entity','ts_ms') if k in selection} if selected else None,
            'actors':[{k:a[k] for k in ('id','index','world_view','world_tile','canvas_hull_bounds','canvas_geometry_hint','hull_bounds_viewport_overlap_px') if k in a} for a in actors],
            'named_actions':named,'object_placements':objects,
            'visibility':'projected geometry only; occlusion unproven' if actors else 'no current identified actor',
            'outcome':'unverified: named selection alone does not prove blue dye; require fresh inventory delta or explicit result dialogue'}

def run(args):
    observer=module(args.observer,'rs_observer')
    if args.trace:
        root, name = args.trace.absolute().parent, args.trace.name
    else:
        root = TRACE_DIR
        newest = None
        try:
            with safe_fs.open_proof_ref(root.parent, root.name) as directory:
                for name in directory.listdir():
                    if not (name.startswith('npc-target-') and name.endswith('.jsonl')):
                        continue
                    with directory.open_child(name) as candidate:
                        if candidate.is_file:
                            key = (candidate.stat_result.st_mtime_ns, name)
                            newest = max(newest, key) if newest else key
        except FileNotFoundError:
            pass
        if newest is None:
            return {'state':'no_sample','next':[]}
        name = newest[1]
    with safe_fs.open_proof_ref(root, name) as selected:
        with os.fdopen(os.dup(selected.fd), 'rb') as stream:
            report=observer.summarize(stream,None,None,args.replay)
    if report['state']=='no_sample': return {'state':'no_sample','next':[]}
    fresh=report['state'] not in ('stale_sample','logged_out') and 'player_tile' in report
    result={'state':report['state'],'mode':'historical_replay' if args.replay else 'live_read_only',
            'sample_age_ms':report.get('sample_age_ms'),'frame_ts_ms':report.get('frame_ts_ms'),
            'player_tile':report.get('player_tile'),'dropped_receipts':report.get('dropped_receipts'),
            'next':[],'encounter':None}
    if fresh:
        trials=json.loads(args.trials.read_text()) if getattr(args,'trials',None) else []
        result.update(next_steps(report,args.twin,args.collision,args.available_transport,trials))
        result['encounter']=encounter(report,args.target)
    else:
        result['reason']='Obtain a fresh logged-in player sample before using waypoints or targets'
    if getattr(args, 'trials', None):
        result['historical_evidence'] = json.loads(args.trials.read_text())
        result['historical_evidence_scope'] = 'Player reports and observed traces; not current reachability or outcome proof'
    if not args.replay and result.get('frame_ts_ms') is not None:
        age = int(time.time()*1000) - result['frame_ts_ms']
        result['sample_age_ms'] = age
        if not 0 <= age <= 600:
            result.update(state='stale_sample', next=[], legs=[], encounter=None,
                          reason='Sample expired before guidance was ready; obtain a fresh sample')
    return result

def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('command',choices=['next'])
    p.add_argument('--trace',type=Path)
    p.add_argument('--trials',type=Path,help='sanitized historical trial evidence JSON')
    p.add_argument('--observer',type=Path,default=OBSERVER)
    p.add_argument('--twin',type=Path,required=True,help='freerunescape checkout/export containing sim/')
    p.add_argument('--collision',type=Path,help='read-only regions/tiles SQLite collision cache')
    p.add_argument('--available-transport',action='append',default=[],help='explicitly confirmed usable twin portal name')
    p.add_argument('--target',default='Aggie')
    p.add_argument('--replay',action='store_true',help='historical evidence, never current guidance')
    args=p.parse_args()
    try:
        print(json.dumps(run(args),indent=2))
    except (OSError,ValueError,KeyError,ImportError,sqlite3.Error) as e:
        p.exit(2,f'rs next: {e}\n')
if __name__=='__main__': main()
