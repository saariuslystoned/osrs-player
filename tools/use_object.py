"""Player-owned selection of one named scenery action, with an independent client receipt."""
import argparse
import json
import math
import os
import sqlite3
import sys
import time
from pathlib import Path

_TOOLS_DIR = Path(__file__).resolve().parent
if str(_TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(_TOOLS_DIR))

from route_evidence import ATLAS, TRACES
from wait_outcome import TERMINAL
from rs_pointer import aim_tile, dispatch, menu_row, target_report, window
from door_guard import clear_blocking_doors_to_tile, is_openable_door

try:
    from . import cua_backend, verified_click as vc
except ImportError:  # pragma: no cover - direct script execution
    import cua_backend  # type: ignore[no-redef]
    import verified_click as vc  # type: ignore[no-redef]


_LOCKED_DOOR_PHRASES = (
    "securely closed",
    "door is locked",
    "gate is locked",
    "it's locked",
    "it is locked",
    "appears to be locked",
    "seems to be locked",
    "firmly shut",
    "bolted shut",
    "tightly shut",
    "locked from the other side",
    "barred from the other side",
    "needs a key",
    "need a key",
    "can't open this",
    "cannot open this",
    "cannot be opened",
    "won't open",
    "will not open",
    "won't budge",
)


def _recent_locked_door_chat(after_snap, selection_tick):
    """Return matching locked/securely-closed door text emitted on or after selection_tick."""
    if not isinstance(after_snap, dict):
        return None
    for entry in reversed(after_snap.get("recent_chat") or []):
        if isinstance(entry, dict):
            txt = str(entry.get("text") or entry.get("message") or "")
            tick = entry.get("tick")
            if isinstance(selection_tick, int) and isinstance(tick, int) and tick < selection_tick:
                continue
        else:
            txt = str(entry)
        low = txt.casefold()
        if any(p in low for p in _LOCKED_DOOR_PHRASES):
            return txt
    return None


def _recent_cant_reach_chat(after_snap, selection_tick):
    """Return matching 'I can't reach that!' text if emitted on or after selection_tick."""
    if not isinstance(after_snap, dict):
        return None
    for entry in reversed(after_snap.get("recent_chat") or []):
        if isinstance(entry, dict):
            txt = str(entry.get("text") or entry.get("message") or "")
            tick = entry.get("tick")
            if isinstance(selection_tick, int) and isinstance(tick, int) and tick < selection_tick:
                continue
        else:
            txt = str(entry)
        if "can't reach" in txt.casefold() or "cannot reach" in txt.casefold():
            return txt
    return None


def matches(entity, ident, tile, verb):
    return (entity.get("kind") == "object" and entity.get("id") == ident and entity.get("world_view") == 0
            and entity.get("world_tile") == tile and entity.get("option", "").casefold() == verb.casefold())


def menu_matches(report, ident, tile, verb):
    return (report.get("menu_open") and report.get("player_world_view") == 0
            and sum(matches(obj, ident, tile, verb) for obj in report.get("entity_options", [])) == 1)


def outcome(stream, ident, tile, verb, plane, since_ms, timeout, skip_partial=False):
    deadline = time.monotonic() + timeout
    selected = None
    while time.monotonic() < deadline:
        pos = stream.tell()
        line = stream.readline()
        if not line.endswith(b"\n"):
            stream.seek(pos)
            time.sleep(0.05)
            continue
        if skip_partial:
            skip_partial = False
            continue
        r = json.loads(line)
        if r["ts_ms"] < since_ms:
            continue
        if r["event"] == "menu_selected":
            if not matches(r.get("selected_entity") or {}, ident, tile, verb):
                return {"status": "different_action_observed", "action": r.get("action_type"), "tick": r["tick"]}
            selected = r["tick"]
            if plane is None:
                break
        elif selected is not None and r["event"] == "sample" and r.get("logged_in") and r.get("player_world_view") == 0:
            position = r.get("player_tile")
            if position and position[2] == plane:
                return {"status": "verified_plane", "selection_tick": selected, "arrival_tick": r["tick"], "actual_tile": position}
    return {"status": "selected_outcome_pending" if selected is not None else "no_matching_receipt", "selection_tick": selected}


def object_name(ident, tile, verb):
    if ATLAS.is_file():
        with sqlite3.connect(ATLAS.resolve().as_uri() + "?mode=ro", uri=True) as conn:
            obj = conn.execute("SELECT name FROM locs WHERE id=?", (ident,)).fetchone()
        if obj and obj[0] and obj[0].casefold() != "null":
            return obj[0]

    # Transformed scenery may have a live name and actions absent from its base definition.
    cli = Path(os.environ.get("OSRS_TERMINAL_BIN", str(TERMINAL)))
    sys.path.insert(0, str(cli.resolve().parent.parent / "src"))
    from osrs_terminal.rpc_client import RuneLiteRpcClient

    scene = RuneLiteRpcClient(timeout=0.8).entities(radius=16)
    want_verb = verb.strip().casefold()
    is_use = want_verb == "use" or want_verb.startswith("use ")
    names = {o["name"] for o in scene.get("objects", [])
             if o.get("id") == ident and o.get("tile") == tile and o.get("name")
             and o["name"].casefold() != "null"
             and (is_use or want_verb in [a.casefold() for a in o.get("actions", []) if a])}
    if (scene.get("logged_in") and 0 <= time.time()*1000 - scene.get("ts_ms", 0) <= 2000
            and len(names) == 1):
        return names.pop()
    raise ValueError("No verified object name for this placement and verb")


def _clamp_box_to_canvas(box, canvas_size):
    if not isinstance(box, (list, tuple)) or len(box) != 4:
        return None
    cw, ch = int(canvas_size[0]), int(canvas_size[1])
    x, y, w, h = (int(round(box[0])), int(round(box[1])), int(round(box[2])), int(round(box[3])))
    if w <= 0 or h <= 0:
        return None
    x0 = max(0, x)
    y0 = max(0, y)
    x1 = min(cw, x + w)
    y1 = min(ch, y + h)
    if x1 <= x0 or y1 <= y0:
        return None
    return (x0, y0, x1 - x0, y1 - y0)


def _hull_centroid_box(hull_points, canvas_size):
    """Return a clamped 4x4 box centered on the centroid of valid hull_points."""
    if not isinstance(hull_points, (list, tuple)) or not hull_points:
        return None
    cw, ch = int(canvas_size[0]), int(canvas_size[1])
    pts = []
    for pt in hull_points:
        if isinstance(pt, (list, tuple)) and len(pt) >= 2:
            x, y = float(pt[0]), float(pt[1])
        elif isinstance(pt, dict) and "x" in pt and "y" in pt:
            x, y = float(pt["x"]), float(pt["y"])
        else:
            continue
        if 0 <= x < cw and 0 <= y < ch:
            pts.append((x, y))
    if not pts:
        return None
    cx = int(round(sum(p[0] for p in pts) / len(pts)))
    cy = int(round(sum(p[1] for p in pts) / len(pts)))
    return _clamp_box_to_canvas([cx - 2, cy - 2, 4, 4], canvas_size)


def resolve_object_clickbox(obj, canvas_size):
    """Return a valid canvas (x, y, w, h) box preferring hull_points centroid -> clickbox -> canvas_point."""
    hull_box = _hull_centroid_box(obj.get("hull_points"), canvas_size)
    if hull_box is not None:
        return hull_box
    clamped = _clamp_box_to_canvas(obj.get("clickbox"), canvas_size)
    if clamped is not None:
        return clamped
    pt = obj.get("canvas_point")
    if isinstance(pt, (list, tuple)) and len(pt) >= 2:
        cx, cy = int(round(pt[0])), int(round(pt[1]))
        clamped_pt = _clamp_box_to_canvas([cx - 2, cy - 2, 4, 4], canvas_size)
        if clamped_pt is not None:
            return clamped_pt
    return None


EDGE_ON_THICKNESS_PX = 6.0


def resolve_object_clickboxes(obj, canvas_size, fracs=(0.0, 0.20, -0.20, 0.40, -0.40)):
    """Return (candidate_4x4_boxes, minor_thickness_px) along hull_points principal axis (Pareto D4)."""
    cw, ch = int(canvas_size[0]), int(canvas_size[1])
    pts = [
        (float(p["x"] if isinstance(p, dict) else p[0]), float(p["y"] if isinstance(p, dict) else p[1]))
        for p in (obj.get("hull_points") or [])
        if (isinstance(p, (list, tuple)) and len(p) >= 2) or (isinstance(p, dict) and "x" in p and "y" in p)
    ]
    pts = [(x, y) for x, y in pts if 0 <= x < cw and 0 <= y < ch]
    if len(pts) < 3:
        fb = resolve_object_clickbox(obj, canvas_size)
        return ([fb] if fb else []), 99.0
    cx, cy = sum(x for x, _ in pts) / len(pts), sum(y for _, y in pts) / len(pts)
    sxx = sum((x - cx) ** 2 for x, _ in pts) / len(pts)
    syy = sum((y - cy) ** 2 for _, y in pts) / len(pts)
    sxy = sum((x - cx) * (y - cy) for x, y in pts) / len(pts)
    ang = 0.5 * math.atan2(2.0 * sxy, sxx - syy)
    ux, uy = math.cos(ang), math.sin(ang)
    u_proj = [(x - cx) * ux + (y - cy) * uy for x, y in pts]
    v_proj = [-(x - cx) * uy + (y - cy) * ux for x, y in pts]
    major, minor = (max(u_proj) - min(u_proj)), (max(v_proj) - min(v_proj))
    boxes = []
    for f in fracs:
        bx = _clamp_box_to_canvas(
            [int(round(cx + f * major * ux)) - 2, int(round(cy + f * major * uy)) - 2, 4, 4],
            canvas_size,
        )
        if bx and bx not in boxes:
            boxes.append(bx)
    return boxes, round(minor, 2)


def _nudge_camera_yaw(rpc_client):
    """Dispatch one ~35 deg middle-mouse horizontal drag under /tmp/osrs-cua-input.lock."""
    steps = [{"action": "drag", "button": "middle", "from": [300, 200], "to": [225, 200]}]
    return cua_backend.run_steps(steps, delay_ms=0, foreground_fallback=True, rpc=rpc_client)


def _pitch_up_camera(rpc_client):
    """Dispatch one camera pitch-up middle-mouse drag [300,150]->[300,320]."""
    steps = [{"action": "drag", "button": "middle", "from": [300, 150], "to": [300, 320]}]
    return cua_backend.run_steps(steps, delay_ms=0, foreground_fallback=True, rpc=rpc_client)


def _hover_tooltip(snap):
    """Extract (option, target) hover tooltip from a snapshot, or (None, None)."""
    if not isinstance(snap, dict):
        return None, None
    menu = snap.get("menu") if isinstance(snap.get("menu"), dict) else {}
    fa = snap.get("first_action") or menu.get("first_action")
    if isinstance(fa, dict):
        opt = fa.get("option")
        tgt = fa.get("target")
        if opt:
            return str(opt), str(tgt or "")
    elif isinstance(fa, str) and fa.strip():
        parts = fa.strip().split(None, 1)
        return parts[0], (parts[1] if len(parts) > 1 else "")
    ho, ht = snap.get("hover_option") or menu.get("hover_option"), snap.get("hover_target") or menu.get("hover_target")
    if ho:
        return str(ho), str(ht or "")
    hv = snap.get("hover") if isinstance(snap.get("hover"), dict) else menu.get("hover")
    if isinstance(hv, dict) and hv.get("option"):
        return str(hv["option"]), str(hv.get("target") or "")
    return None, None


def _hover_state(box, snap_reader, hover_fn, verb, name):
    """Move cursor to box center and classify tooltip vs (verb, name).

    Returns (status, option, target) with status in
    {"confirmed", "walk_here", "mismatch", "unknown"}.
    Moves via injected hover_fn (tests) or live cua_backend move_cursor.
    """
    cx, cy = int(round(box[0] + box[2] / 2.0)), int(round(box[1] + box[3] / 2.0))
    if hover_fn is not None:
        try:
            hover_fn(cx, cy)
        except TypeError:
            hover_fn(tuple(box))
    else:
        cua_backend.move_cursor_canvas(cx, cy, rpc_snap=snap_reader())
    snap = snap_reader()
    opt, tgt = _hover_tooltip(snap)
    if not opt:
        return "unknown", None, None
    opt_cf, tgt_cf = opt.casefold(), (tgt or "").casefold()
    want_verb = (verb or "").strip().casefold()
    want_name = (name or "").strip().casefold()
    if opt_cf == "walk here":
        return ("confirmed" if want_verb == "walk here" else "walk_here"), opt, tgt
    if opt_cf == want_verb and (not want_name or want_name in tgt_cf or tgt_cf in want_name):
        return "confirmed", opt, tgt
    return "mismatch", opt, tgt


def _hover_confirms_target(box, snap_reader, hover_fn, verb, name):
    """Hybrid Policy D hover-confirm: True iff tooltip matches (verb, name)."""
    status, _, _ = _hover_state(box, snap_reader, hover_fn, verb, name)
    return status == "confirmed"


def find_rpc_object(scene, ident, tile, verb):
    """Locate the exact scenery object matching (id, tile, verb) in live RPC /v1/entities."""
    want_tile = [int(tile[0]), int(tile[1]), int(tile[2])]
    want_verb = verb.strip().casefold()
    is_use = want_verb == "use" or want_verb.startswith("use ")
    hits = [
        o for o in scene.get("objects", [])
        if isinstance(o, dict)
        and o.get("id") == ident
        and o.get("tile") == want_tile
        and (is_use or want_verb in [str(a).casefold() for a in (o.get("actions") or []) if a])
    ]
    if not hits:
        raise ValueError(f"Object {ident} at {want_tile} with verb {verb!r} not found in live RPC scene")
    return hits[0]


def _object_actions(obj):
    return [str(action).strip().casefold() for action in (obj.get("actions") or []) if str(action).strip()]


def _object_verb_is_primary(obj, verb):
    """Whether the requested action is the object's fast left-click action."""
    actions = _object_actions(obj)
    return bool(actions) and actions[0] == str(verb or "").strip().casefold()


def find_matching_menu_row(snap, ident, name, verb):
    """Find the unique matching menu entry (deduping identical overlapping rows) with row_box."""
    menu = snap.get("menu") or {}
    if not menu.get("open"):
        return None
    want_verb = verb.strip().casefold()
    is_use = want_verb == "use" or want_verb.startswith("use ")
    use_item_hint = want_verb[4:].strip() if want_verb.startswith("use ") else ""
    want_name = (name or "").strip().casefold()
    candidates = []
    for entry in menu.get("entries") or []:
        if not isinstance(entry, dict) or not entry.get("row_box"):
            continue
        opt = _strip_tags(entry.get("option")).casefold()
        etgt = _strip_tags(entry.get("target")).casefold()
        eid = entry.get("id")
        if is_use:
            if not (opt == "use" or opt.startswith("use")):
                continue
            if use_item_hint and use_item_hint not in etgt:
                continue
            if eid == ident or (want_name and (etgt == want_name or want_name in etgt)):
                candidates.append(entry)
        else:
            if opt != want_verb:
                continue
            if eid == ident or (want_name and etgt == want_name):
                candidates.append(entry)
    if not candidates:
        # Safe verb alias: exact id match with unique aliased option (search <-> inspect/look-in).
        if not is_use:
            aliases = {
                "search": {"inspect", "look-in", "look in"},
                "inspect": {"search"},
                "look-in": {"search"},
                "look in": {"search"},
            }.get(want_verb, set())
            aliased = []
            for entry in menu.get("entries") or []:
                if not isinstance(entry, dict) or not entry.get("row_box") or entry.get("id") != ident:
                    continue
                aopt = _strip_tags(entry.get("option")).casefold()
                atgt = _strip_tags(entry.get("target")).casefold()
                if aopt in aliases and (not want_name or atgt == want_name or want_name in atgt):
                    aliased.append(entry)
            distinct_alias = {(str(c.get("option") or "").casefold(), str(c.get("target") or "").casefold(), c.get("id")) for c in aliased}
            if len(distinct_alias) == 1:
                return aliased[0]
            if len(distinct_alias) > 1:
                raise ValueError(f"Ambiguous menu rows for {verb!r} {name!r} (id={ident})")
        return None
    # Prefer exact id match when both id-matched and name-only entries appear.
    exact_id = [c for c in candidates if c.get("id") == ident]
    pool = exact_id or candidates
    distinct = {(str(c.get("option") or "").casefold(), str(c.get("target") or "").casefold(), c.get("id")) for c in pool}
    if len(distinct) != 1:
        raise ValueError(f"Ambiguous menu rows for {verb!r} {name!r} (id={ident})")
    return pool[0]


OVERWORLD_DIRECT_CLICK_MAX_DIST = 10
DUNGEON_DIRECT_CLICK_MAX_DIST = 4


def _should_auto_walk_first(player_tile, target_tile):
    """Return (should_walk, dist, r_max) using 10k-sim Pareto radii: R=10 overworld, R=4 caves/dungeons."""
    if not player_tile or len(player_tile) < 3 or not target_tile or len(target_tile) < 3:
        return False, 0, OVERWORLD_DIRECT_CLICK_MAX_DIST
    if int(player_tile[2]) != int(target_tile[2]):
        return False, 0, OVERWORLD_DIRECT_CLICK_MAX_DIST
    dist = max(abs(int(player_tile[0]) - int(target_tile[0])), abs(int(player_tile[1]) - int(target_tile[1])))
    in_dungeon = int(player_tile[1]) >= 6400 or int(target_tile[1]) >= 6400
    r_max = DUNGEON_DIRECT_CLICK_MAX_DIST if in_dungeon else OVERWORLD_DIRECT_CLICK_MAX_DIST
    return dist > r_max, dist, r_max


def _default_walk_to_object(tile, arrive_radius=3):
    """Chain Tier-0 fast_step walk inside use_object so far/cave interactions stay 1 LLM turn."""
    try:
        from . import fast_step as fs
    except ImportError:  # pragma: no cover
        import fast_step as fs  # type: ignore[no-redef]
    dest = f"{int(tile[0])},{int(tile[1])},{int(tile[2])}"
    return fs.run_fast_steps("walk", dest=dest, arrive_radius=arrive_radius, max_steps=12, timeout_s=18.0)


def use_object_rpc(
    ident,
    tile,
    verb,
    *,
    expect_plane=None,
    rpc=None,
    reader=None,
    dispatcher=None,
    yaw_nudger=None,
    walker=None,
    auto_walk=True,
    timeout_s=None,
    hover_fn=None,
    camera_nudger=None,
    auto_open=True,
    next_hop=None,
    door_walker=None,
):
    """Resolve live object clickbox from RuneLite RPC and dispatch via verified_click / cua_backend."""
    rpc_client = rpc or cua_backend.RpcHttpClient(timeout=0.8)
    snap_reader = reader or rpc_client.snapshot
    snap = snap_reader()
    ts_ms = snap.get("ts_ms")
    if isinstance(ts_ms, int):
        age = time.time_ns() // 1_000_000 - ts_ms
        if not 0 <= age <= 2000:
            raise ValueError(f"RuneLite RPC snapshot is stale ({age}ms)")
    if not snap.get("logged_in"):
        raise ValueError("A fresh logged-in RuneLite session is required")

    walk_fn = walker if walker is not None else (_default_walk_to_object if (auto_walk and rpc is None and reader is None and dispatcher is None) else None)
    auto_walked = False
    if auto_walk and walk_fn is not None:
        need_walk, _, _ = _should_auto_walk_first(vc._player_tile(snap), tile)
        if need_walk:
            walk_fn(tile, arrive_radius=3)
            auto_walked = True
            snap = snap_reader()

    def _fetch_obj():
        sc = rpc_client.entities(radius=32, tile=tile)
        if not sc.get("objects"):
            sc = rpc_client.entities(radius=32)
        return find_rpc_object(sc, ident, tile, verb)

    obj = _fetch_obj()
    name = str(obj.get("name") or "") or object_name(ident, list(tile), verb)
    target_player = vc._player_tile(snap)
    target_distance = obj.get("distance")
    if not isinstance(target_distance, (int, float)) and target_player is not None:
        target_distance = max(abs(int(tile[0]) - target_player[0]), abs(int(tile[1]) - target_player[1]))
    _is_bank_or_counter = str(verb or "").strip().casefold() in {"bank", "collect", "exchange"} or "bank" in name.casefold()
    if auto_open and not _is_bank_or_counter and isinstance(target_distance, (int, float)) and target_distance > 1 and not is_openable_door(obj):
        guard = clear_blocking_doors_to_tile(
            tile, next_hop=next_hop, reader=snap_reader,
            click=lambda box, before: (dispatcher or vc.cua_dispatcher)(
                vc.ClickTarget(button="left", canvas_box=tuple(box), label="auto_open_door"), before,
            ),
            walk=door_walker, sleeper=time.sleep,
        )
        if not guard.get("ok"):
            return guard
    canvas_size = (snap.get("window") or {}).get("canvas_size") or [765, 503]
    boxes, minor_px = resolve_object_clickboxes(obj, canvas_size)
    if not boxes and auto_walk and not auto_walked and walk_fn is not None:
        walk_fn(tile, arrive_radius=3)
        auto_walked = True
        snap = snap_reader()
        obj = _fetch_obj()
        boxes, minor_px = resolve_object_clickboxes(obj, canvas_size)

    click_dispatch = dispatcher or vc.cua_dispatcher
    row = find_matching_menu_row(snap, ident, name, verb)
    yaw_nudged = False
    if row is None and minor_px < EDGE_ON_THICKNESS_PX:
        # Pareto D4: edge-on thin WallObject (<6px) -> single ~35 deg yaw nudge + 1 re-fetch.
        if yaw_nudger is not None:
            yaw_nudger()
        else:
            _nudge_camera_yaw(rpc_client)
            time.sleep(0.15)
        yaw_nudged = True
        obj = _fetch_obj()
        boxes, minor_px = resolve_object_clickboxes(obj, canvas_size)

    if not boxes:
        raise ValueError(f"Object {ident} ({name}) at {list(tile)} has no visible clickbox in viewport")

    clickbox = boxes[0]
    probe_attempts = 0
    pitch_nudged = False
    # Hybrid Policy D: hover-confirm only when injected (tests) or fully live.
    hover_enabled = hover_fn is not None or (rpc is None and reader is None and dispatcher is None)
    is_primary = _object_verb_is_primary(obj, verb)

    def _probe_once(cand_box):
        nonlocal row, clickbox, snap, last_status
        if hover_enabled:
            status, _opt, _tgt = _hover_state(cand_box, snap_reader, hover_fn, verb, name)
            if status == "confirmed" and is_primary:
                predicates = ["plane_changed"] if expect_plane is not None else ["selection", "tile_moved", "any_ui_delta"]
                wait_s = timeout_s if timeout_s is not None else (8.0 if expect_plane is not None else 2.5)
                select_res = vc.verified_click(
                    vc.ClickTarget(button="left", canvas_box=cand_box, label=f"{verb} {name}"),
                    predicates,
                    reader=snap_reader,
                    dispatcher=click_dispatch,
                    timeout_s=wait_s,
                )
                after_snap = snap_reader()
                after_tile = vc._player_tile(after_snap)
                if expect_plane is not None:
                    if after_tile is not None and after_tile[2] == expect_plane:
                        return ("left", {
                            "status": "verified_plane",
                            "backend": "rpc+cua",
                            "selection_tick": snap.get("tick"),
                            "arrival_tick": after_snap.get("tick"),
                            "actual_tile": list(after_tile),
                            "clickbox": list(cand_box),
                            "yaw_nudged": yaw_nudged,
                            "pitch_nudged": pitch_nudged,
                            "auto_walked": auto_walked,
                            "probe_attempts": probe_attempts,
                            "hover_confirmed": True,
                        })
                    return ("left", {
                        "status": "selected_outcome_pending",
                        "backend": "rpc+cua",
                        "selection_tick": snap.get("tick"),
                        "actual_tile": list(after_tile) if after_tile is not None else None,
                        "clickbox": list(cand_box),
                        "yaw_nudged": yaw_nudged,
                        "pitch_nudged": pitch_nudged,
                        "auto_walked": auto_walked,
                        "probe_attempts": probe_attempts,
                        "hover_confirmed": True,
                        "result": select_res,
                    })
                cant_reach = _recent_cant_reach_chat(after_snap, snap.get("tick"))
                locked_door = _recent_locked_door_chat(after_snap, snap.get("tick"))
                status_out = (
                    "door_locked" if locked_door
                    else ("unreachable_object" if cant_reach else ("verified" if select_res.get("status") == "verified" else "selected_outcome_pending"))
                )
                return ("left", {
                    "status": status_out,
                    "backend": "rpc+cua",
                    "selection_tick": snap.get("tick"),
                    "matched_predicate": select_res.get("matched_predicate"),
                    "object": {"id": ident, "name": name, "tile": list(tile), "verb": verb},
                    "clickbox": list(cand_box),
                    "yaw_nudged": yaw_nudged,
                    "pitch_nudged": pitch_nudged,
                    "auto_walked": auto_walked,
                    "probe_attempts": probe_attempts,
                    "hover_confirmed": True,
                    **({"chat": locked_door, "reason": "locked_door_chat"} if locked_door else ({"chat": cant_reach, "reason": "cant_reach_chat"} if cant_reach else {})),
                })
            if status in ("walk_here", "mismatch"):
                last_status = f"hover_{status}"
                return ("miss", None)
        open_res = vc.verified_click(
            vc.ClickTarget(button="right", canvas_box=cand_box, label=f"aim:{verb}:{name}"),
            ["menu_open"],
            reader=snap_reader,
            dispatcher=click_dispatch,
            timeout_s=1.5,
        )
        last_status = str(open_res.get("status") or "unverified")
        if last_status != "verified":
            return ("miss", None)
        snap = snap_reader()
        found = find_matching_menu_row(snap, ident, name, verb)
        if found is not None:
            row = found
            clickbox = cand_box
            return ("hit", None)
        # Dismiss non-matching menu via Cancel before probing next PCA candidate.
        menu_entries = (snap.get("menu") or {}).get("entries") or []
        cancel_row = next(
            (e for e in menu_entries if isinstance(e, dict) and str(e.get("option") or "").casefold() == "cancel" and e.get("row_box")),
            None,
        )
        if cancel_row is not None:
            cbox = tuple(int(v) for v in cancel_row["row_box"][:4])
            vc.verified_click(
                vc.ClickTarget(button="left", canvas_box=cbox, label="cancel:menu"),
                ["menu_closed"],
                reader=snap_reader,
                dispatcher=click_dispatch,
                timeout_s=0.8,
            )
            snap = snap_reader()
        return ("miss", None)

    last_status = "not_tried"
    if row is None:
        for cand_box in boxes[:2]:
            probe_attempts += 1
            kind, payload = _probe_once(cand_box)
            if kind == "left":
                return payload
            if kind == "hit":
                break
        if row is None and probe_attempts >= 2 and not pitch_nudged:
            # Hybrid Policy D: cap PCA probes at 2, then pitch-up + yaw nudge + 1 re-fetch, then up to 2 fresh points.
            if camera_nudger is not None:
                camera_nudger()
            elif yaw_nudger is not None:
                yaw_nudger()
            else:
                _pitch_up_camera(rpc_client)
                _nudge_camera_yaw(rpc_client)
                time.sleep(0.15)
            pitch_nudged = True
            obj = _fetch_obj()
            name = str(obj.get("name") or "") or name
            boxes2, _minor2 = resolve_object_clickboxes(obj, canvas_size)
            fresh = [b for b in boxes2 if b not in boxes[:2]][:2] or boxes[:2]
            for cand_box in fresh:
                probe_attempts += 1
                kind, payload = _probe_once(cand_box)
                if kind == "left":
                    return payload
                if kind == "hit":
                    break
        if row is None and last_status != "verified":
            raise ValueError(f"Right-click did not open menu for {verb} {name} ({last_status})")
    if row is None:
        raise ValueError("Current menu does not offer the exact placement and verb; no row selected")

    row_box = tuple(int(v) for v in row["row_box"][:4])
    predicates = ["plane_changed"] if expect_plane is not None else ["selection", "tile_moved", "any_ui_delta"]
    wait_s = timeout_s if timeout_s is not None else (8.0 if expect_plane is not None else 2.5)
    select_res = vc.verified_click(
        vc.ClickTarget(button="left", canvas_box=row_box, label=f"{verb} {name}"),
        predicates,
        reader=snap_reader,
        dispatcher=click_dispatch,
        timeout_s=wait_s,
    )
    after_snap = snap_reader()
    after_tile = vc._player_tile(after_snap)
    if expect_plane is not None:
        if after_tile is not None and after_tile[2] == expect_plane:
            return {
                "status": "verified_plane",
                "backend": "rpc+cua",
                "selection_tick": snap.get("tick"),
                "arrival_tick": after_snap.get("tick"),
                "actual_tile": list(after_tile),
                "clickbox": list(clickbox),
                "yaw_nudged": yaw_nudged,
                "pitch_nudged": pitch_nudged,
                "auto_walked": auto_walked,
                "probe_attempts": probe_attempts,
            }
        return {
            "status": "selected_outcome_pending",
            "backend": "rpc+cua",
            "selection_tick": snap.get("tick"),
            "actual_tile": list(after_tile) if after_tile is not None else None,
            "clickbox": list(clickbox),
            "yaw_nudged": yaw_nudged,
            "pitch_nudged": pitch_nudged,
            "auto_walked": auto_walked,
            "probe_attempts": probe_attempts,
            "result": select_res,
        }
    cant_reach = _recent_cant_reach_chat(after_snap, snap.get("tick"))
    locked_door = _recent_locked_door_chat(after_snap, snap.get("tick"))
    status_out = (
        "door_locked" if locked_door
        else ("unreachable_object" if cant_reach else ("verified" if select_res.get("status") == "verified" else "selected_outcome_pending"))
    )
    out = {
        "status": status_out,
        "backend": "rpc+cua",
        "selection_tick": snap.get("tick"),
        "matched_predicate": select_res.get("matched_predicate"),
        "object": {"id": ident, "name": name, "tile": list(tile), "verb": verb},
        "clickbox": list(clickbox),
        "yaw_nudged": yaw_nudged,
        "pitch_nudged": pitch_nudged,
        "auto_walked": auto_walked,
        "probe_attempts": probe_attempts,
        **({"chat": locked_door, "reason": "locked_door_chat"} if locked_door else ({"chat": cant_reach, "reason": "cant_reach_chat"} if cant_reach else {})),
    }
    try:
        from click_npc import compact_dialogue_if_open
        dlg = compact_dialogue_if_open(after_snap)
        if dlg is not None:
            out["dialogue"] = dlg
    except Exception:
        pass
    return out


def _use_object_legacy_trace(args):
    name = object_name(args.id, args.tile, args.verb)
    pid, wid = window()
    current = target_report()
    if not current.get("menu_open"):
        point = aim_tile(pid, wid, args.tile, args.id)
        dispatch(json.loads(Path(point["receipt"]).read_text()), "right-drag", *point["image_point"])
        deadline = time.monotonic()+1.2
        while time.monotonic() < deadline:
            current = target_report()
            if current.get("menu_open"):
                break
            time.sleep(0.05)
    if not menu_matches(current, args.id, args.tile, args.verb):
        raise ValueError("Current menu does not offer the exact placement and verb; no row selected")
    row = menu_row(pid, wid, args.verb+" "+name)
    if not menu_matches(target_report(), args.id, args.tile, args.verb):
        raise ValueError("Menu target changed before selection")
    receipt = json.loads(Path(row["receipt"]).read_text())
    trace = max(TRACES.glob("npc-target-*.jsonl"), key=lambda p:p.stat().st_mtime_ns)
    with trace.open("rb") as stream:
        size = stream.seek(0,2)
        if size:
            stream.seek(size-1)
        skip_partial = bool(size and stream.read(1) != b"\n")
        since_ms = time.time_ns()//1000000
        dispatch(receipt, "left", *row["image_point"])
        return outcome(stream, args.id, args.tile, args.verb, args.expect_plane, since_ms,
                       8 if args.expect_plane is not None else 2, skip_partial)


def _strip_tags(text):
    import re
    return re.sub(r"<[^>]+>", "", str(text or "")).strip()


def find_inventory_item_for_use(snap, item_query):
    """Locate a non-noted inventory item with a valid slot_box matching item_query."""
    want = str(item_query or "").strip().lower()
    if not want:
        raise ValueError("Item name is required")
    exact = None
    partial = None
    for item in snap.get("inventory") or []:
        if not isinstance(item, dict) or item.get("noted"):
            continue
        box = item.get("slot_box")
        if not (isinstance(box, (list, tuple)) and len(box) == 4 and int(box[2]) > 0 and int(box[3]) > 0):
            continue
        name = str(item.get("name") or "").strip()
        if not name:
            continue
        if name.lower() == want:
            exact = item
            break
        if partial is None and want in name.lower():
            partial = item
    chosen = exact or partial
    if chosen is None:
        raise ValueError(f"Item {item_query!r} not found in inventory with visible slot_box")
    return chosen


def find_visible_object_by_query(scene, object_query, canvas_size, verb=None):
    """Find nearest visible object matching numeric ID or case-insensitive name."""
    raw = str(object_query or "").strip()
    if not raw:
        raise ValueError("Object name or ID is required")
    want_id = int(raw) if raw.isdigit() else None
    want_low = raw.lower()
    want_verb = str(verb or "").strip().casefold()
    exact_hits = []
    partial_hits = []
    for obj in scene.get("objects") or []:
        if not isinstance(obj, dict):
            continue
        box = resolve_object_clickbox(obj, canvas_size)
        if box is None:
            continue
        dist = obj.get("distance") if isinstance(obj.get("distance"), (int, float)) else 999
        name = str(obj.get("name") or "").strip()
        actions = [str(a).strip().casefold() for a in (obj.get("actions") or []) if str(a).strip()]
        if want_verb and (not actions or want_verb not in actions):
            continue
        if want_id is not None:
            if obj.get("id") == want_id:
                exact_hits.append((dist, obj, box))
        else:
            if name.lower() == want_low:
                exact_hits.append((dist, obj, box))
            elif want_low in name.lower():
                partial_hits.append((dist, obj, box))
    pool = exact_hits or partial_hits
    if not pool:
        raise ValueError(f"Visible object {object_query!r} not found in live RPC scene")
    pool.sort(key=lambda row: row[0])
    _, obj, box = pool[0]
    return obj, box


def _find_menu_use_item_row(snap, item_name):
    menu = snap.get("menu") or {}
    if not menu.get("open"):
        return None
    want = item_name.lower()
    for entry in menu.get("entries") or []:
        if not isinstance(entry, dict) or not entry.get("row_box"):
            continue
        opt = _strip_tags(entry.get("option")).lower()
        tgt = _strip_tags(entry.get("target")).lower()
        if opt == "use" and want in tgt and "->" not in tgt:
            return entry
    return None


def _find_menu_use_on_object_row(snap, item_name, obj_id, obj_name):
    menu = snap.get("menu") or {}
    if not menu.get("open"):
        return None
    item_low = item_name.lower()
    obj_low = obj_name.lower()
    exact_id = []
    name_hits = []
    for entry in menu.get("entries") or []:
        if not isinstance(entry, dict) or not entry.get("row_box"):
            continue
        opt = _strip_tags(entry.get("option")).lower()
        if opt != "use":
            continue
        tgt = _strip_tags(entry.get("target")).lower()
        if "->" not in tgt:
            continue
        if obj_id is not None and entry.get("id") == obj_id:
            exact_id.append(entry)
        elif obj_low and obj_low in tgt and (not item_low or item_low in tgt):
            name_hits.append(entry)
    pool = exact_id or name_hits
    return pool[0] if pool else None


def use_item_on_object_rpc(
    item_query,
    object_query,
    *,
    radius=20,
    until=None,
    timeout_s=3.0,
    dry_run=False,
    rpc=None,
    reader=None,
    dispatcher=None,
    auto_open=True,
    next_hop=None,
    door_walker=None,
):
    """Select `Use <item>` from live inventory and apply it to a live RPC scenery object."""
    rpc_client = rpc or cua_backend.RpcHttpClient(timeout=0.8)
    snap_reader = reader or rpc_client.snapshot
    snap = snap_reader()
    ts_ms = snap.get("ts_ms")
    if isinstance(ts_ms, int):
        age = time.time_ns() // 1_000_000 - ts_ms
        if not 0 <= age <= 2000:
            raise ValueError(f"RuneLite RPC snapshot is stale ({age}ms)")
    if not snap.get("logged_in"):
        raise ValueError("A fresh logged-in RuneLite session is required")

    item = find_inventory_item_for_use(snap, item_query)
    item_name = str(item.get("name") or item_query).strip()
    item_box = tuple(int(v) for v in item["slot_box"][:4])
    actions = [str(a).strip() for a in (item.get("actions") or []) if a]
    use_is_default = (not actions) or (actions[0].lower() == "use")

    active_tab = snap.get("active_tab")
    tabs = snap.get("tabs") if isinstance(snap.get("tabs"), dict) else {}
    inv_tab_raw = tabs.get("inventory")
    inv_tab_box = (
        tuple(int(v) for v in inv_tab_raw[:4])
        if isinstance(inv_tab_raw, (list, tuple)) and len(inv_tab_raw) == 4 and int(inv_tab_raw[2]) > 0 and int(inv_tab_raw[3]) > 0
        else None
    )
    needs_tab = active_tab is not None and active_tab != 3 and inv_tab_box is not None

    scene = rpc_client.entities(radius=max(1, int(radius)))
    canvas_size = (snap.get("window") or {}).get("canvas_size") or [765, 503]
    obj, obj_box = find_visible_object_by_query(scene, object_query, canvas_size)
    obj_id = obj.get("id")
    obj_name = str(obj.get("name") or object_query).strip()
    obj_tile = obj.get("tile")
    player_tile = vc._player_tile(snap)
    obj_distance = obj.get("distance")
    if not isinstance(obj_distance, (int, float)) and isinstance(obj_tile, (list, tuple)) and player_tile is not None:
        obj_distance = max(abs(int(obj_tile[0]) - player_tile[0]), abs(int(obj_tile[1]) - player_tile[1]))
    _is_bank_or_counter = "bank" in obj_name.casefold()
    if auto_open and not _is_bank_or_counter and isinstance(obj_distance, (int, float)) and obj_distance > 1 and not is_openable_door(obj):
        guard = clear_blocking_doors_to_tile(
            obj_tile, next_hop=next_hop, reader=snap_reader,
            click=lambda box, before: (dispatcher or vc.cua_dispatcher)(
                vc.ClickTarget(button="left", canvas_box=tuple(box), label="auto_open_door"), before,
            ),
            walk=door_walker,
        )
        if not guard.get("ok"):
            return guard
    until_preds = vc.validate_predicates(list(until) if until else ["any_ui_delta", "tile_moved", "inv_delta", "tick_advance"])

    if dry_run:
        return {
            "status": "dry_run",
            "backend": "rpc+cua",
            "tick": snap.get("tick"),
            "open_inventory_tab": needs_tab,
            "item": {
                "name": item_name,
                "slot": item.get("slot"),
                "slot_box": list(item_box),
                "use_is_default": use_is_default,
            },
            "object": {
                "id": obj_id,
                "name": obj_name,
                "tile": obj.get("tile"),
                "distance": obj.get("distance"),
                "clickbox": list(obj_box),
            },
            "until": until_preds,
        }

    click_dispatch = dispatcher or vc.cua_dispatcher

    # Step 1: Select `Use <item>` (skip if already selected in selected_widget).
    sel = snap.get("selected_widget") if isinstance(snap.get("selected_widget"), dict) else {}
    already_selected = bool(sel.get("active")) and item_name.lower() in _strip_tags(sel.get("name")).lower()
    if not already_selected:
        if needs_tab and inv_tab_box is not None:
            vc.verified_click(
                vc.ClickTarget(button="left", canvas_box=inv_tab_box, label="open_inventory_tab"),
                ["any_ui_delta", "tick_advance"],
                reader=snap_reader,
                dispatcher=click_dispatch,
                timeout_s=1.2,
            )
            snap = snap_reader()
        if use_is_default:
            sel_res = vc.verified_click(
                vc.ClickTarget(button="left", canvas_box=item_box, label=f"Use {item_name}"),
                ["selection", "any_ui_delta"],
                reader=snap_reader,
                dispatcher=click_dispatch,
                timeout_s=1.5,
            )
            if sel_res.get("status") != "verified":
                raise ValueError(f"Could not select Use {item_name} ({sel_res.get('status')})")
        else:
            rmenu = vc.verified_click(
                vc.ClickTarget(button="right", canvas_box=item_box, label=f"menu:{item_name}"),
                ["menu_open"],
                reader=snap_reader,
                dispatcher=click_dispatch,
                timeout_s=1.5,
            )
            if rmenu.get("status") != "verified":
                raise ValueError(f"Right-click did not open menu for {item_name} ({rmenu.get('status')})")
            snap = snap_reader()
            use_row = _find_menu_use_item_row(snap, item_name)
            if use_row is None:
                raise ValueError(f"Menu did not offer Use {item_name}")
            use_box = tuple(int(v) for v in use_row["row_box"][:4])
            sel_res = vc.verified_click(
                vc.ClickTarget(button="left", canvas_box=use_box, label=f"Use {item_name}"),
                ["selection", "menu_closed", "any_ui_delta"],
                reader=snap_reader,
                dispatcher=click_dispatch,
                timeout_s=1.5,
            )
            if sel_res.get("status") != "verified":
                raise ValueError(f"Clicking Use {item_name} did not verify ({sel_res.get('status')})")

    # Step 2: Right-click target object and pick exact `Use <item> -> <object>` row.
    aim_res = vc.verified_click(
        vc.ClickTarget(button="right", canvas_box=obj_box, label=f"aim:{item_name}->{obj_name}"),
        ["menu_open"],
        reader=snap_reader,
        dispatcher=click_dispatch,
        timeout_s=1.5,
    )
    if aim_res.get("status") != "verified":
        raise ValueError(f"Right-click did not open menu on {obj_name} ({aim_res.get('status')})")
    snap = snap_reader()
    target_row = _find_menu_use_on_object_row(snap, item_name, obj_id, obj_name)
    if target_row is None:
        raise ValueError(f"Menu on {obj_name} did not offer Use {item_name} -> {obj_name}")
    row_box = tuple(int(v) for v in target_row["row_box"][:4])
    apply_res = vc.verified_click(
        vc.ClickTarget(button="left", canvas_box=row_box, label=f"Use {item_name} -> {obj_name}"),
        until_preds,
        reader=snap_reader,
        dispatcher=click_dispatch,
        timeout_s=float(timeout_s),
    )
    return {
        "status": "verified" if apply_res.get("status") == "verified" else "unverified",
        "backend": "rpc+cua",
        "selection_tick": snap.get("tick"),
        "matched_predicate": apply_res.get("matched_predicate"),
        "item": {"name": item_name, "slot": item.get("slot"), "slot_box": list(item_box)},
        "object": {"id": obj_id, "name": obj_name, "tile": obj.get("tile"), "clickbox": list(obj_box)},
        "vitals": apply_res.get("vitals"),
    }


def _main_use_item_on_object(argv):
    parser = argparse.ArgumentParser(prog="rs use-item-on-object", description="Use an inventory item on a live RPC object.")
    parser.add_argument("--item", required=True, help="Inventory item name (exact or substring)")
    parser.add_argument("--object", required=True, dest="obj", help="Target object name or numeric ID")
    parser.add_argument("--radius", type=int, default=20)
    parser.add_argument("--until", action="append", default=None, help="Verification predicate (repeatable)")
    parser.add_argument("--timeout", type=float, default=3.0)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--no-auto-open", action="store_false", dest="auto_open", default=True)
    args = parser.parse_args(argv)
    out = use_item_on_object_rpc(
        args.item,
        args.obj,
        radius=args.radius,
        until=args.until,
        timeout_s=args.timeout,
        dry_run=args.dry_run,
        auto_open=args.auto_open,
    )
    print(json.dumps(out))
    if out.get("status") not in ("verified", "dry_run"):
        sys.exit(2)


def main():
    if len(sys.argv) > 1 and sys.argv[1] == "use-item-on-object":
        _main_use_item_on_object(sys.argv[2:])
        return
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("id", type=int)
    parser.add_argument("tile", nargs=3, type=int)
    parser.add_argument("verb")
    parser.add_argument("--expect-plane", type=int, choices=range(4))
    parser.add_argument("--no-auto-open", action="store_false", dest="auto_open", default=True)
    args = parser.parse_args()
    if args.expect_plane == args.tile[2]:
        parser.error("The destination plane must differ from the object's plane")
    rpc_client = cua_backend.RpcHttpClient(timeout=0.8)
    if rpc_client._discover():
        print(json.dumps(use_object_rpc(args.id, args.tile, args.verb, expect_plane=args.expect_plane, auto_open=args.auto_open)))
        return
    if any(TRACES.glob("npc-target-*.jsonl")):
        print(json.dumps(_use_object_legacy_trace(args)))
        return
    raise ValueError("RuneLite RPC unavailable and no Development probe trace found")


if __name__ == "__main__":
    try:
        main()
    except (ValueError, OSError, KeyError, ImportError, sqlite3.Error) as exc:
        sys.exit(str(exc))
