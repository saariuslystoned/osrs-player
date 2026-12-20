#!/usr/bin/env python3
"""Single or batched window-targeted input for RuneLite Development."""
import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

BUNDLE = "co.saari.freerunescape.runelite-dev"
DEFAULT_TERMINAL = Path.home() / "osrs-terminal/bin/osrs-term"

for _cand in (
    Path(os.environ["OSRS_PLAYER_ROOT"]) / "tools" if os.environ.get("OSRS_PLAYER_ROOT") else None,
    Path(os.path.abspath(sys.argv[0])).parent if sys.argv else None,
    Path(__file__).resolve().parent,
):
    if _cand and (_cand / "cua_backend.py").is_file() and str(_cand) not in sys.path:
        sys.path.insert(0, str(_cand))
try:
    import cua_backend  # type: ignore
except ImportError:
    cua_backend = None

_ACTIVE_BACKEND = "auto"


def _cua_unavailable_reason():
    if cua_backend is None:
        return "cua_backend_missing"
    if getattr(cua_backend, "no_focus_peekaboo_requested", lambda: False)():
        return "no_focus_peekaboo_requested"
    detail_fn = getattr(cua_backend, "availability_detail", None)
    if callable(detail_fn):
        avail, reason = detail_fn()
        return reason or ("cua_unavailable" if not avail else "unknown")
    return "cua_unavailable"


def _resolve_backend(requested=None):
    mode = requested or _ACTIVE_BACKEND or "auto"
    if mode == "peekaboo":
        return "peekaboo"
    if mode == "auto" and cua_backend is not None and getattr(cua_backend, "no_focus_peekaboo_requested", lambda: False)():
        return "peekaboo"
    if mode == "cua":
        if cua_backend is None or not cua_backend.is_available():
            raise ValueError("cua-driver backend requested but unavailable")
        return "cua"
    if cua_backend is not None and cua_backend.is_available():
        return "cua"
    return "peekaboo"


def invoke(*args):
    argv = ["peekaboo", *map(str, args)]
    if "--no-remote" not in argv:
        argv.append("--no-remote")
    if "--json" not in argv:
        argv.append("--json")
    call = subprocess.run(argv, capture_output=True, text=True)
    result = json.loads(call.stdout)
    if call.returncode or not result.get("success"):
        detail = result.get("error") or result.get("outcome") or {}
        raise ValueError(f"Peekaboo returned {detail}. Reobserve before retry.")
    return result


def window(backend=None):
    if _resolve_backend(backend) == "cua":
        rpc_snap = None
        try:
            rpc_snap = cua_backend.RpcHttpClient(timeout=0.3).snapshot()
        except (OSError, ValueError):
            rpc_snap = None
        frame = cua_backend.resolve_runelite_window(rpc_snap)
        return frame["pid"], frame["window_id"]
    data = invoke("window", "list", "--app", BUNDLE)["data"]
    if data["target_application_info"]["bundle_id"] != BUNDLE:
        raise ValueError("Unexpected application")
    matches = [w for w in data["windows"] if w.get("is_on_screen") and w.get("layer") == 0
               and w.get("window_title", "").startswith("RuneLite")]
    if len(matches) != 1:
        raise ValueError(f"Expected one visible RuneLite game window, found {len(matches)}")
    return data["target_application_info"]["pid"], matches[0]["window_id"]


def observe(pid, wid, directory, backend=None):
    image = directory / "window.png"
    if _resolve_backend(backend) == "cua":
        state = cua_backend.call(
            "get_window_state",
            {"pid": pid, "window_id": wid, "include_accessibility_tree": False, "include_screenshot": True},
            timeout=8.0,
            screenshot_out=str(image),
        )
        wb = state.get("window_bounds") or {}
        if not wb:
            frame = cua_backend.resolve_runelite_window()
            bx, by, bw, bh = frame["bounds"]
        else:
            bx, by, bw, bh = round(wb["x"]), round(wb["y"]), round(wb["width"]), round(wb["height"])
        sw = int(state.get("screenshot_width") or bw)
        sh = int(state.get("screenshot_height") or bh)
        receipt = {
            "backend": "cua",
            "pid": pid,
            "window": wid,
            "snapshot": state.get("capture_id") or state.get("snapshot_id") or "cua",
            "geometry": {
                "logical_bounds": [[bx, by], [bw, bh]],
                "image_size_pixels": {"width": sw, "height": sh},
            },
            "image": str(image),
        }
        cua_backend._save_frame_cache(
            {"pid": pid, "window_id": wid, "bounds": [bx, by, bw, bh], "screenshot_width": sw, "screenshot_height": sh}
        )
        path = directory / "receipt.json"
        path.write_text(json.dumps(receipt))
        return path, receipt
    result = invoke("see", "--window-id", wid, "--no-elements", "--capture-engine", "classic", "--path", image)
    target = result["target_receipt"]
    if (target["pid"], target["window_id"]) != (pid, wid):
        raise ValueError("Capture target changed")
    data = result["data"]
    receipt = {"backend": "peekaboo", "pid": pid, "window": wid, "snapshot": data["snapshot_id"],
               "geometry": data["observations"][0]["coordinates"], "image": str(image)}
    path = directory / "receipt.json"
    path.write_text(json.dumps(receipt))
    return path, receipt


def _cua_click(frame, x, y, button):
    pid, wid = frame["pid"], frame["window_id"]
    delivery_mode = cua_backend.default_delivery_mode()
    try:
        return cua_backend.click(pid, wid, x, y, button=button, delivery_mode=delivery_mode)
    except ValueError as exc:
        # A one-shot driver client can lose its frame between observation and input.
        # Retry only the explicit pre-dispatch refusal for this exact window.
        _, _, body = str(exc).partition("failed: ")
        try:
            refusal = json.loads(body)
        except ValueError:
            raise exc
        if not isinstance(refusal, dict) or (refusal.get("code"), refusal.get("reason"),
                refusal.get("pid"), refusal.get("window_id")) != (
                "screenshot_context_missing", "window_never_read", pid, wid):
            raise
    tool = {"left": "click", "right": "right_click", "double": "double_click",
            "right-drag": "drag"}[button]
    session = getattr(cua_backend, "_cua_session", lambda: "osrs-player")()
    params = json.dumps(dict(pid=pid, window_id=wid, delivery_mode=delivery_mode, session=session))
    bounds = json.dumps(frame["bounds"])
    script = f"""
        const target = {params};
        const s = await cua.call("get_window_state", {{pid: target.pid, window_id: target.window_id,
            include_screenshot: true, include_accessibility_tree: false, session: target.session}});
        const b = s.window_bounds;
        if (!b || [b.x,b.y,b.width,b.height].some((n,i) => Math.round(n) !== {bounds}[i]))
            throw Error("RuneLite window geometry changed");
        const x = Math.round({int(x)} * s.screenshot_width / {int(frame["screenshot_width"])});
        const y = Math.round({int(y)} * s.screenshot_height / {int(frame["screenshot_height"])});
        if (!(x >= 0 && y >= 0 && x < s.screenshot_width && y < s.screenshot_height))
            throw Error("Target outside the current RuneLite frame");
        const tool = {json.dumps(tool)};
        const args = tool === "drag" ? {{from_x:x, from_y:y, to_x:x+((x+1 < s.screenshot_width)?1:-1),
            to_y:y, button:"right", steps:2, duration_ms:120}} : {{x, y, post_action_wait:"none"}};
        const result = await cua.call(tool, {{...target, ...args}});
        return {{effect:result.effect || "dispatched"}};
    """
    result = cua_backend.call("run_script", {"script": script})
    value = result.get("value")
    if not isinstance(value, dict) or not value.get("effect"):
        raise ValueError("CUA returned no click receipt; check live state before retrying")
    return value


def dispatch(receipt, button, x, y):
    geometry = receipt["geometry"]
    (ox, oy), (w, h) = geometry["logical_bounds"]
    pixels = geometry["image_size_pixels"]
    if not (0 <= x < pixels["width"] and 0 <= y < pixels["height"]):
        raise ValueError("Point outside the inspected window image")
    if receipt.get("backend") == "cua" or (_resolve_backend() == "cua" and receipt.get("backend") != "peekaboo"):
        frame = {
            "pid": receipt["pid"],
            "window_id": receipt["window"],
            "bounds": [ox, oy, w, h],
            "screenshot_width": pixels["width"],
            "screenshot_height": pixels["height"],
        }
        px, py = cua_backend.window_px_to_cua_xy(
            x, y, frame, from_width=pixels["width"], from_height=pixels["height"]
        )
        res = _cua_click(frame, px, py, button)
        return str(res.get("effect") or "dispatched")
    lx, ly = round(x*w/pixels["width"]), round(y*h/pixels["height"])
    if not (0 <= lx < w and 0 <= ly < h):
        raise ValueError("Rounded point outside the window")
    snap = receipt["snapshot"]
    gx, gy = round(ox+lx), round(oy+ly)
    dx = 1 if lx+1 < w else -1
    mouse_button = "right" if button in ("right", "right-drag") else "left"
    result = invoke("drag", "--button", mouse_button, "--from", f"{gx},{gy}", "--to", f"{gx+dx},{gy}",
                    "--steps", "2", "--duration", "120ms", "--snapshot", snap)
    return result["outcome"]["state"]


def latest_trace():
    traces = Path.home() / "Library/Application Support/FreeRunescape/RuneLite Development/.runelite/freerunescape-traces"
    latest = max(traces.glob("npc-target-*.jsonl"), key=lambda path: path.stat().st_mtime_ns, default=None)
    if latest is None:
        raise ValueError("No Development probe trace")
    return latest


def target_report():
    latest = latest_trace()
    reporter = Path(__file__).resolve().with_name("npc_target_report.py")
    result = subprocess.run([sys.executable, str(reporter), str(latest)], capture_output=True, text=True, check=True)
    return json.loads(result.stdout)


def identity_matches(actor, identity):
    return identity is None or [actor.get("id"), actor.get("index")] == list(identity)


def _rpc_client(timeout=0.4):
    if cua_backend is not None:
        return cua_backend.RpcHttpClient(timeout=timeout)
    terminal = Path(os.environ.get("OSRS_TERMINAL_BIN", DEFAULT_TERMINAL))
    source = str(terminal.resolve().parent.parent / "src")
    if source not in sys.path:
        sys.path.insert(0, source)
    try:
        from osrs_terminal.rpc_client import RuneLiteRpcClient
        return RuneLiteRpcClient(timeout=timeout)
    except (ImportError, OSError, ValueError):
        return None


def _rpc_menu_json(timeout=0.4):
    terminal = Path(os.environ.get("OSRS_TERMINAL_BIN", DEFAULT_TERMINAL))
    try:
        proc = subprocess.run(
            [str(terminal), "menu", "--mode", "rpc", "--json"],
            capture_output=True, text=True, timeout=timeout + 0.8,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            return json.loads(proc.stdout)
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    return None


def post_dispatch_delta(dispatched, settle_s=0.05):
    """Return lightweight read-only HTTP RPC delta after a pointer dispatch."""
    if cua_backend is not None:
        delta = cua_backend.RpcHttpClient(timeout=0.4).delta(settle_s=settle_s)
        if not delta.get("rpc_unavailable"):
            return {"dispatch": dispatched, **delta}
    else:
        time.sleep(settle_s)
    client = _rpc_client(timeout=0.4)
    if client is not None:
        try:
            menu = client.menu()
            m = menu.get("menu") or {}
            return {
                "dispatch": dispatched,
                "tick": menu.get("tick"),
                "menu_open": bool(m.get("open")),
                "client_pointer": menu.get("client_pointer"),
                "first_action": m.get("first_action"),
                "last_selection": menu.get("last_selection"),
            }
        except (OSError, ValueError):
            pass
    menu_cli = _rpc_menu_json(timeout=0.4)
    if menu_cli is not None:
        m = menu_cli.get("menu") or {}
        return {
            "dispatch": dispatched,
            "tick": menu_cli.get("tick"),
            "menu_open": bool(m.get("open")),
            "client_pointer": menu_cli.get("client_pointer"),
            "first_action": m.get("first_action"),
            "last_selection": menu_cli.get("last_selection"),
        }
    return {"dispatch": dispatched, "rpc_unavailable": True}


def rpc_npc_geometry(name):
    client = _rpc_client(timeout=0.3)
    if client is None:
        return {}
    try:
        return client.entities(name=name)
    except (OSError, ValueError):
        return {}


def matching_hull_point(frame, report, actor, name):
    if not frame.get("logged_in") or frame.get("tick") != report.get("tick"):
        return None
    if not 0 <= time.time_ns() // 1_000_000 - frame.get("ts_ms", 0) <= 1000:
        return None
    for row in frame.get("npcs", []):
        if ((row.get("id"), row.get("index")) != (actor["id"], actor["index"])
                or (row.get("name") or "").casefold() != name.casefold()
                or row.get("tile") != actor.get("world_tile")
                or not isinstance(row.get("clickbox"), list) or len(row["clickbox"]) != 4
                or not row.get("in_viewport")):
            continue
        for point in row.get("hull_points") or []:
            if (isinstance(point, list) and len(point) == 2 and all(type(n) is int for n in point)
                    and all(bx <= point[0] < bx+bw and by <= point[1] < by+bh
                            for bx, by, bw, bh in [row["clickbox"], actor["canvas_hull_bounds"], report["viewport"]])):
                return point
    return None


def npc_point(report, name, receipt, identity=None, geometry=None):
    if report.get("target", "").casefold() != name.casefold():
        raise ValueError("The probe is tracking a different NPC")
    age = report.get("sample_age_ms")
    if age is None or not 0 <= age <= 1000 or not report.get("player_tile") or report.get("menu_open"):
        raise ValueError("Need a fresh logged-in sample with the menu closed")
    if report.get("stretched") is not False or report.get("awt_canvas_size") != report.get("canvas_size"):
        raise ValueError("Projected-to-window mapping is unverified for this canvas layout")
    actors = [a for a in report.get("npcs", []) if a.get("world_view") == report.get("player_world_view")
              and identity_matches(a, identity) and a.get("canvas_geometry_hint") and a.get("canvas_hull_bounds")]
    if len(actors) != 1:
        raise ValueError("Need exactly one projected target in the player's world view")
    actor = actors[0]
    x, y = actor["canvas_geometry_hint"]
    if geometry is not None:
        point = matching_hull_point(geometry, report, actor, name)
        geometry["aim_source"] = "rpc_hull" if point is not None else "observer_hint"
        if point is not None:
            x, y = point
    for bx, by, bw, bh in [actor["canvas_hull_bounds"], report["viewport"]]:
        if not (bx <= x < bx+bw and by <= y < by+bh):
            raise ValueError("Target hint is outside its visible bounds")
    return image_point(report, receipt, x, y)


def image_point(report, receipt, x, y):
    if report.get("stretched") is not False or report.get("canvas_size") != report.get("awt_canvas_size"):
        raise ValueError("Canvas scaling unavailable")
    vx, vy, vw, vh = report["viewport"]
    if not (vx <= x < vx+vw and vy <= y < vy+vh):
        raise ValueError("Target is outside the viewport")
    cx, cy = report["awt_canvas_origin_in_window"]
    geometry = receipt["geometry"]
    _, (width, height) = geometry["logical_bounds"]
    pixels = geometry["image_size_pixels"]
    return round((cx+x)*pixels["width"]/width), round((cy+y)*pixels["height"]/height)


def tile_point(report, tile, object_id, receipt):
    label = ",".join(map(str, tile))
    tracked = report.get("tracked_tile") or {}
    player = report.get("player_tile")
    age = report.get("sample_age_ms")
    if (tracked.get("tile") != label or not player or player[2] != tile[2]
            or report.get("player_world_view") != 0 or report.get("menu_open") is not False
            or age is None or not 0 <= age <= 1000):
        raise ValueError("Need a fresh matching tile projection on the active plane with menus closed")
    if object_id is None:
        point = tracked.get("tile_hint")
    else:
        matches = [obj for obj in tracked.get("objects", []) if obj["id"] == object_id]
        point = matches[0].get("clickbox_hint") if len(matches) == 1 else None
    if not point:
        raise ValueError("No visible unambiguous projection for the requested target")
    return image_point(report, receipt, *point)


def aim_tile(pid, wid, tile, object_id):
    reporter = Path(__file__).resolve().with_name("npc_target_report.py")
    request = subprocess.run([sys.executable, str(reporter), "--tile", *map(str, tile)],
                             capture_output=True, text=True)
    if request.returncode:
        raise ValueError(request.stderr.strip() or "Tile observation request failed")
    path, receipt = observe(pid, wid, Path(tempfile.mkdtemp(prefix="rs-pointer-")))
    deadline = time.monotonic() + 2
    label = ",".join(map(str, tile))
    while True:
        report = target_report()
        if (report.get("tracked_tile") or {}).get("tile") == label:
            break
        if time.monotonic() >= deadline:
            raise ValueError("Timed out waiting for the requested tile")
        time.sleep(0.1)
    point = tile_point(report, tile, object_id, receipt)
    return {"tile": tile, "object_id": object_id, "image_point": point, "receipt": str(path),
            "image": receipt["image"], "tick": report["tick"], "player_tile": report["player_tile"],
            "overlapping_objects": [obj["id"] for obj in report["tracked_tile"].get("objects", [])
                                    if obj.get("clickbox_hint")]}


def menu_signature(report):
    age = report.get("sample_age_ms")
    if (age is None or not 0 <= age <= 600 or not report.get("player_tile")
            or not report.get("menu_open") or not report.get("menu_box")
            or report.get("stretched") is not False or report.get("awt_canvas_size") != report.get("canvas_size")):
        raise ValueError("Need a fresh open menu in the unscaled Development game canvas")
    return tuple(report.get(k) for k in ("menu_box", "entity_options", "first_menu_action_type",
                                         "awt_canvas_origin_in_window", "canvas_size", "player_world_view"))


def _strip_tags(text):
    return re.sub(r"<[^>]+>", "", text or "").strip()


def _menu_entry_label(entry):
    opt = _strip_tags(entry.get("option", ""))
    tgt = _strip_tags(entry.get("target", ""))
    return f"{opt} {tgt}".strip() if tgt else opt


def _canvas_box_to_image_point(receipt, win, box):
    x, y, bw, bh = box
    if bw <= 0 or bh <= 0:
        raise ValueError("Control box must have positive width and height")
    cw, ch = win["canvas_size"]
    if not (0 <= x and x + bw <= cw and 0 <= y and y + bh <= ch):
        raise ValueError("Target box is outside the live game canvas")
    ox, oy = win.get("canvas_origin_in_window") or win.get("origin") or (0, 0)
    geometry = receipt["geometry"]
    (left, top), (lw, lh) = geometry["logical_bounds"]
    if win.get("stretched") is not False or win.get("window_bounds") != [left, top, lw, lh]:
        raise ValueError("Unscaled Development window geometry changed during capture")
    pixels = geometry["image_size_pixels"]
    return [round((ox + x + bw / 2) * pixels["width"] / lw),
            round((oy + y + bh / 2) * pixels["height"] / lh)]


def _menu_entry_identity(entry):
    return (_strip_tags(entry.get("option", "")), _strip_tags(entry.get("target", "")))


def _select_menu_match(matches, row):
    if not matches:
        return None
    if len(matches) == 1:
        return matches[0]
    if len({_menu_entry_identity(e) for e in matches}) == 1:
        return matches[0]
    raise ValueError(f'Row "{row}" is ambiguous in the live menu')


def _rpc_menu_row(pid, wid, row, backend=None):
    client = _rpc_client(timeout=0.4)
    if client is None:
        return None
    try:
        snap = client.snapshot()
    except (OSError, ValueError):
        return None
    menu = snap.get("menu") or {}
    win = snap.get("window") or {}
    age = time.time_ns() // 1_000_000 - snap.get("ts_ms", 0)
    if not snap.get("logged_in") or not 0 <= age <= 1000 or not menu.get("open") or win.get("stretched") is not False:
        return None
    matches = [e for e in menu.get("entries", []) if _menu_entry_label(e) == row and e.get("row_box")]
    selected = _select_menu_match(matches, row)
    if selected is None:
        return None
    if _resolve_backend(backend) == "cua":
        frame = cua_backend.resolve_runelite_window(snap)
        point = cua_backend.canvas_box_to_cua_xy(selected["row_box"], win, frame)
        bx, by, bw, bh = frame["bounds"]
        receipt = {
            "backend": "cua",
            "pid": frame["pid"],
            "window": frame["window_id"],
            "snapshot": "cua-rpc",
            "geometry": {
                "logical_bounds": [[bx, by], [bw, bh]],
                "image_size_pixels": {"width": frame["screenshot_width"], "height": frame["screenshot_height"]},
            },
        }
        path = Path(tempfile.mkdtemp(prefix="rs-pointer-")) / "receipt.json"
        path.write_text(json.dumps(receipt))
        return {"row": row, "image_point": point, "receipt": str(path), "tick": snap["tick"], "source": "rpc", "backend": "cua"}
    path, receipt = observe(pid, wid, Path(tempfile.mkdtemp(prefix="rs-pointer-")), backend="peekaboo")
    after = client.snapshot()
    after_menu = after.get("menu") or {}
    after_win = after.get("window") or {}
    if not after_menu.get("open") or after_win != win:
        raise ValueError("Menu changed during capture")
    after_matches = [e for e in after_menu.get("entries", []) if _menu_entry_label(e) == row and e.get("row_box")]
    after_selected = _select_menu_match(after_matches, row)
    if after_selected is None:
        raise ValueError("Menu changed during capture")
    point = _canvas_box_to_image_point(receipt, after_win, after_selected["row_box"])
    return {"row": row, "image_point": point, "receipt": str(path), "tick": after["tick"], "source": "rpc", "backend": "peekaboo"}


def menu_row(pid, wid, row, backend=None):
    rpc_hit = _rpc_menu_row(pid, wid, row, backend=backend)
    if rpc_hit is not None:
        return rpc_hit
    before = target_report()
    signature = menu_signature(before)
    path, receipt = observe(pid, wid, Path(tempfile.mkdtemp(prefix="rs-pointer-")), backend=backend)
    reader = Path(__file__).resolve().with_name("npc-menu")
    proc = subprocess.run([str(reader), "--row", row, receipt["image"]], capture_output=True, text=True)
    if proc.returncode:
        raise ValueError(proc.stderr.strip() or "Menu text unavailable")
    recognized = json.loads(proc.stdout)
    if recognized.get("status") != "named_row_visible":
        raise ValueError(f'Row "{row}" is {recognized.get("status")} in the captured window')
    after = target_report()
    if signature != menu_signature(after):
        raise ValueError("Menu changed during capture")
    geometry = receipt["geometry"]
    px, py = recognized["row_center_image_px"]
    w, h = geometry["image_size_pixels"]["width"], geometry["image_size_pixels"]["height"]
    _, (lw, lh) = geometry["logical_bounds"]
    cx, cy = after["awt_canvas_origin_in_window"]
    x, y = px*lw/w-cx, py*lh/h-cy
    bx, by, bw, bh = after["menu_box"]
    if not (recognized["image_width"] == w and recognized["image_height"] == h
            and bx <= x < bx+bw and by <= y < by+bh):
        raise ValueError("Recognized text is outside the live menu")
    return {"row": row, "image_point": [px, py], "receipt": str(path), "tick": after["tick"], "source": "ocr"}


def _movement_delta(before_snap, after_snap):
    """Extract minimap/movement verification delta so working walks aren't misread as Cancel."""
    bp = (before_snap or {}).get("player") or {}
    ap = (after_snap or {}).get("player") or {}
    bt = bp.get("tile")
    at = ap.get("tile")
    b_dest = bp.get("destination")
    a_dest = ap.get("destination")
    b_rem = bp.get("dest_remaining")
    a_rem = ap.get("dest_remaining")
    tile_moved = bool(bt is not None and at is not None and list(bt) != list(at))
    dest_changed = bool(a_dest is not None and a_dest != b_dest)
    dest_rem_changed = bool(a_rem is not None and a_rem != b_rem)
    return {
        "player_tile": at,
        "player_destination": a_dest,
        "dest_remaining": a_rem,
        "is_running": ap.get("is_running"),
        "tile_moved": tile_moved,
        "destination_changed": dest_changed or dest_rem_changed,
        "movement_verified": bool(tile_moved or dest_changed or (isinstance(a_rem, int) and a_rem > 0)),
    }


def _safe_snapshot(client):
    if client is None:
        return None
    try:
        return client.snapshot()
    except (OSError, ValueError):
        return None


def click_box(pid, wid, button, box, backend=None):
    """Click canvas [x, y, w, h] center via cua-driver (zero screenshot) or peekaboo fallback."""
    chosen = _resolve_backend(backend)
    client = _rpc_client(timeout=0.4)
    if client is None:
        raise ValueError("Live RuneLite RPC client unavailable for click-box")
    snap = client.snapshot()
    age = time.time_ns() // 1_000_000 - snap.get("ts_ms", 0)
    if not snap.get("logged_in") or not 0 <= age <= 1500:
        raise ValueError("Need a fresh logged-in client for click-box")
    if chosen == "cua":
        frame = cua_backend.resolve_runelite_window(snap)
        point = cua_backend.canvas_box_to_cua_xy(box, snap["window"], frame)
        res = _cua_click(frame, point[0], point[1], button)
        rpc_post = cua_backend.RpcHttpClient(timeout=0.4)
        delta = rpc_post.delta(settle_s=0.05)
        move_delta = _movement_delta(snap, _safe_snapshot(rpc_post))
        return {"backend": "cua", "canvas_box": list(box), "image_point": point,
                "dispatch": res.get("effect") or "dispatched", **delta, **move_delta}
    cua_reason = _cua_unavailable_reason()
    path, receipt = observe(pid, wid, Path(tempfile.mkdtemp(prefix="rs-pointer-")), backend="peekaboo")
    point = _canvas_box_to_image_point(receipt, snap["window"], box)
    dispatched = dispatch(receipt, button, *point)
    move_delta = _movement_delta(snap, _safe_snapshot(client))
    return {"backend": "peekaboo", "cua_unavailable_reason": cua_reason, "receipt": str(path),
            "image": receipt["image"], "canvas_box": list(box),
            "image_point": point, **post_dispatch_delta(dispatched), **move_delta}


def batch_steps(pid, wid, steps, delay_ms=180, foreground_fallback=True, backend=None):
    """Execute 1..64 steps via cua-driver run_steps (single call) or sequential peekaboo fallback."""
    chosen = _resolve_backend(backend)
    client = _rpc_client(timeout=0.4)
    if chosen == "cua":
        before_snap = _safe_snapshot(client)
        res = cua_backend.run_steps(steps, delay_ms=delay_ms, foreground_fallback=foreground_fallback)
        after_snap = _safe_snapshot(client)
        if before_snap is not None or after_snap is not None:
            res = {**res, **_movement_delta(before_snap, after_snap)}
        return res
    cua_reason = _cua_unavailable_reason()
    if client is None:
        raise ValueError("Live RuneLite RPC client unavailable for batch-steps")
    snap = client.snapshot()
    age = time.time_ns() // 1_000_000 - snap.get("ts_ms", 0)
    if not snap.get("logged_in") or not 0 <= age <= 1500:
        raise ValueError("Need a fresh logged-in client for batch-steps")
    _, receipt = observe(pid, wid, Path(tempfile.mkdtemp(prefix="rs-pointer-")), backend="peekaboo")
    win = snap["window"]
    for idx, step in enumerate(steps):
        action = step.get("action") or step.get("tool")
        if action in ("click_box", "click-box"):
            pt = _canvas_box_to_image_point(receipt, win, step["box"])
            dispatch(receipt, step.get("button", "left"), *pt)
        elif action in ("click", "right_click"):
            btn = "right" if action == "right_click" else step.get("button", "left")
            pt = _canvas_box_to_image_point(receipt, win, [int(step["x"]), int(step["y"]), 1, 1])
            dispatch(receipt, btn, *pt)
        else:
            raise ValueError(f"Peekaboo fallback does not support batch action {action!r}")
        if idx + 1 < len(steps) and delay_ms > 0:
            time.sleep(delay_ms / 1000.0)
    move_delta = _movement_delta(snap, _safe_snapshot(client))
    return {"backend": "peekaboo", "cua_unavailable_reason": cua_reason,
            "step_count": len(steps), **post_dispatch_delta("dispatched_unverified"), **move_delta}


def talk_result(event, actor):
    observed = event.get("npc") or {}
    matches = (event.get("option") == "Talk-to" and event.get("named_target") is True
               and all(actor.get(key) is not None and actor[key] == observed.get(key)
                       for key in ("id", "index", "world_view")))
    return {"status": "selected_talk" if matches else "different_selection",
            "actual_action": event.get("action_type"), "option": event.get("option"),
            "actor": event.get("npc"), "tick": event.get("tick"), "ts_ms": event.get("ts_ms")}


def dispatch_talk(receipt, point, actor):
    # Follow complete new rows in this session. A hover is only a prediction.
    with latest_trace().open("rb") as trace:
        trace.seek(0, 2)
        started_ms = time.time_ns() // 1000000
        dispatched = dispatch(receipt, "left", *point)
        deadline = time.monotonic() + 1.2
        while time.monotonic() < deadline:
            pos = trace.tell()
            line = trace.readline()
            if not line.endswith(b"\n"):
                trace.seek(pos)
                time.sleep(0.04)
                continue
            try:
                event = json.loads(line)
            except (ValueError, UnicodeDecodeError):
                continue
            if event.get("event") == "menu_selected" and event.get("ts_ms", 0) >= started_ms:
                return {"talk_dispatch": dispatched, "selection": talk_result(event, actor)}
        return {"talk_dispatch": dispatched, "selection": {"status": "receipt_pending"}}


def talk_from_menu(pid, wid, name, report, identity=None):
    entries = [e for e in report.get("named_options", [])
               if e.get("option") == "Talk-to" and e.get("world_view") == report.get("player_world_view")]
    if (report.get("target") or "").casefold() != name.casefold() or len(entries) != 1 or not identity_matches(entries[0], identity):
        return {"talk_dispatch": "skipped: open menu lacks one identified Talk-to target"}
    row = menu_row(pid, wid, "Talk-to " + name)
    latest = target_report()
    if menu_signature(report) != menu_signature(latest) or latest.get("named_options") != report.get("named_options"):
        return {"talk_dispatch": "skipped: NPC menu changed"}
    receipt = json.loads(Path(row["receipt"]).read_text())
    return {"verified_menu_row": row["row"], "tick": latest["tick"],
            **dispatch_talk(receipt, row["image_point"], entries[0])}


def _parse_click_box_args(tokens):
    """Parse `<button> x y w h`, `<button> x,y,w,h`, `x y w h`, or `x,y,w,h`."""
    valid_buttons = ("left", "right", "double", "right-drag")
    if not tokens:
        raise ValueError("click-box requires [button] x y w h or [button] x,y,w,h")
    if tokens[0] in valid_buttons:
        button = tokens[0]
        rest = tokens[1:]
    else:
        button = "left"
        rest = tokens
    if len(rest) == 1 and "," in rest[0]:
        parts = [p.strip() for p in rest[0].split(",")]
    elif len(rest) == 4:
        parts = [p.strip() for p in rest]
    else:
        raise ValueError(
            f"Invalid click-box arguments {tokens!r}; expected [left|right|double|right-drag] x y w h or x,y,w,h"
        )
    if len(parts) != 4:
        raise ValueError(f"Expected 4 box integers, got {parts!r}")
    box = [int(p) for p in parts]
    return button, box


def main():
    global _ACTIVE_BACKEND
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--backend", choices=["auto", "cua", "peekaboo"], default="auto", help=argparse.SUPPRESS)
    commands = parser.add_subparsers(dest="cmd", required=True)
    commands.add_parser("observe")
    commands.add_parser("menu-row").add_argument("row")
    tile = commands.add_parser("tile-aim")
    tile.add_argument("tile", nargs=3, type=int)
    tile.add_argument("--object", type=int, dest="object_id")
    for label in ("npc-aim", "npc-menu", "npc-talk"):
        npc = commands.add_parser(label)
        npc.add_argument("name")
        npc.add_argument("--actor", nargs=2, type=int, metavar=("ID", "INDEX"))
    for label in ("left", "right", "right-drag"):
        sub = commands.add_parser(label)
        sub.add_argument("receipt", type=Path)
        sub.add_argument("x", type=int)
        sub.add_argument("y", type=int)
    cbox = commands.add_parser("click-box")
    cbox.add_argument("args", nargs="+", help="[left|right|double|right-drag] x y w h OR [button] x,y,w,h")
    bsteps = commands.add_parser("batch-steps")
    bsteps.add_argument("steps", nargs="?", help="JSON array of up to 64 steps")
    bsteps.add_argument("--stdin", action="store_true", help="Read JSON steps from stdin")
    bsteps.add_argument("--delay-ms", type=int, default=180)
    bsteps.add_argument("--foreground-fallback", action="store_true", default=True)
    bsteps.add_argument("--no-foreground-fallback", dest="foreground_fallback", action="store_false")
    args = parser.parse_args()
    _ACTIVE_BACKEND = args.backend
    pid, wid = window(args.backend)
    if args.cmd == "menu-row":
        print(json.dumps(menu_row(pid, wid, args.row, backend=args.backend)))
        return
    if args.cmd == "click-box":
        btn, box = _parse_click_box_args(args.args)
        print(json.dumps(click_box(pid, wid, btn, box, backend=args.backend)))
        return
    if args.cmd == "batch-steps":
        raw = sys.stdin.read() if args.stdin else (args.steps or "")
        if not raw.strip():
            parser.error("Supply JSON steps array or --stdin")
        print(json.dumps(batch_steps(pid, wid, json.loads(raw), delay_ms=args.delay_ms,
                                     foreground_fallback=args.foreground_fallback, backend=args.backend)))
        return
    if args.cmd == "tile-aim":
        print(json.dumps(aim_tile(pid, wid, args.tile, args.object_id)))
        return
    if args.cmd in ("npc-aim", "npc-menu", "npc-talk"):
        if args.cmd == "npc-talk":
            before = target_report()
            if before.get("menu_open"):
                print(json.dumps(talk_from_menu(pid, wid, args.name, before, args.actor)))
                return
        path, receipt = observe(pid, wid, Path(tempfile.mkdtemp(prefix="rs-pointer-")))
        report = target_report()
        geometry = rpc_npc_geometry(args.name)
        x, y = npc_point(report, args.name, receipt, args.actor, geometry)
        result = {"receipt": str(path), "image": receipt["image"], "name": args.name,
                  "tick": report["tick"], "sample_age_ms": report["sample_age_ms"], "point": [x, y],
                  "aim_source": geometry["aim_source"]}
        if args.cmd in ("npc-menu", "npc-talk"):
            result["dispatch"] = dispatch(receipt, "right-drag", x, y)
        if args.cmd == "npc-talk":
            # The first mouse press may hit the previous hover. Read the NEW default after motion.
            current = target_report()
            if current.get("menu_open"):
                result.update(talk_from_menu(pid, wid, args.name, current, args.actor))
                print(json.dumps(result))
                return
            path, receipt = observe(pid, wid, Path(tempfile.mkdtemp(prefix="rs-pointer-")))
            current = target_report()
            if current.get("menu_open"):
                result.update(talk_from_menu(pid, wid, args.name, current, args.actor))
                print(json.dumps(result))
                return
            npc_point(current, args.name, receipt, args.actor)
            selected = current.get("first_menu_entity") or {}
            matching = [a for a in current.get("npcs", []) if a.get("pointer_in_hull")]
            actor = selected.get("actor") or {}
            keys = ("id", "index", "world_view")
            if (selected.get("option") == "Talk-to" and selected.get("kind") == "npc"
                    and identity_matches(actor, args.actor) and len(matching) == 1 and all(actor.get(k) == matching[0].get(k) for k in keys)):
                result["verified_default"] = {"option": "Talk-to", "actor": actor, "tick": current["tick"]}
                point = image_point(current, receipt, *current["client_pointer"])
                result.update(dispatch_talk(receipt, point, actor))
            else:
                result["talk_dispatch"] = "skipped: current default does not identify this NPC"
        print(json.dumps(result))
        return
    if args.cmd == "observe":
        path, receipt = observe(pid, wid, Path(tempfile.mkdtemp(prefix="rs-pointer-")))
        print(json.dumps({"receipt": str(path), "image": receipt["image"],
                          "pixels": receipt["geometry"]["image_size_pixels"]}))
        return
    receipt = json.loads(args.receipt.read_text())
    if (receipt["pid"], receipt["window"]) != (pid, wid):
        raise ValueError("Client or window changed since capture. Observe again.")
    print(json.dumps(post_dispatch_delta(dispatch(receipt, args.cmd, args.x, args.y))))


if __name__ == "__main__":
    try:
        main()
    except (ValueError, OSError, KeyError) as error:
        sys.exit(str(error))
