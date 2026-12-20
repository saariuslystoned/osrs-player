"""Inspect a named NPC interaction, align the OSRS camera deterministically, and distinguish a selection from its outcome."""
import argparse
import json
import math
from pathlib import Path
import runpy
import subprocess
import sys
import time
import tempfile
from typing import Any, Callable, Mapping, Sequence

from route_evidence import TRACES

REPORTER = Path(__file__).with_name("observe")
REPORT = runpy.run_path(str(REPORTER))

OSRS_YAW_UNITS = 2048
OSRS_PITCH_MIN = 128
OSRS_PITCH_MAX = 383
DEFAULT_TARGET_PITCH = 300
DEFAULT_JAU_PER_PX = 4.0
DEFAULT_PITCH_PER_PX = 2.0
DEFAULT_VIEWPORT = (4, 4, 512, 334)
DEFAULT_YAW_TOLERANCE = 64
DEFAULT_PITCH_TOLERANCE = 24


def compute_target_yaw(
    player_tile: Sequence[int],
    target_tile: Sequence[int],
) -> int | None:
    """Compute OSRS camera yaw (0..2047 JAU) facing from player_tile toward target_tile.

    OSRS yaw convention: 0=North (+y), 512=West (-x), 1024=South (-y), 1536=East (+x).
    Returns None when player_tile and target_tile share the same (x, y).
    """
    dx = int(target_tile[0]) - int(player_tile[0])
    dy = int(target_tile[1]) - int(player_tile[1])
    if dx == 0 and dy == 0:
        return None
    angle_rad = math.atan2(-dx, dy)
    return int(round(angle_rad * (OSRS_YAW_UNITS / (2.0 * math.pi)))) % OSRS_YAW_UNITS


def shortest_yaw_delta(current_yaw: int, target_yaw: int) -> int:
    """Return shortest signed JAU delta in [-1024, +1023] from current_yaw to target_yaw."""
    cur = int(current_yaw) % OSRS_YAW_UNITS
    tgt = int(target_yaw) % OSRS_YAW_UNITS
    return ((tgt - cur + (OSRS_YAW_UNITS // 2)) % OSRS_YAW_UNITS) - (OSRS_YAW_UNITS // 2)


def _normalize_pitch(raw_pitch: int) -> int:
    p = int(raw_pitch)
    if p >= OSRS_YAW_UNITS:
        p = p % OSRS_YAW_UNITS
    return p


def _extract_camera_yaw_pitch(snapshot: Mapping[str, Any]) -> tuple[int, int]:
    win = snapshot.get("window") if isinstance(snapshot.get("window"), Mapping) else {}
    for container in (snapshot, win):
        cyp = container.get("camera_yaw_pitch")
        if isinstance(cyp, (list, tuple)) and len(cyp) >= 2:
            return int(cyp[0]) % OSRS_YAW_UNITS, _normalize_pitch(int(cyp[1]))
    cam = snapshot.get("camera")
    if isinstance(cam, Mapping) and "yaw" in cam and "pitch" in cam:
        return int(cam["yaw"]) % OSRS_YAW_UNITS, _normalize_pitch(int(cam["pitch"]))
    if "camera_yaw" in snapshot and "camera_pitch" in snapshot:
        return int(snapshot["camera_yaw"]) % OSRS_YAW_UNITS, _normalize_pitch(int(snapshot["camera_pitch"]))
    raise ValueError("Snapshot missing camera_yaw_pitch telemetry")


def _extract_player_tile(snapshot: Mapping[str, Any]) -> list[int]:
    player = snapshot.get("player")
    if isinstance(player, Mapping) and isinstance(player.get("tile"), (list, tuple)) and len(player["tile"]) >= 2:
        t = player["tile"]
        return [int(t[0]), int(t[1]), int(t[2]) if len(t) >= 3 else 0]
    pt = snapshot.get("player_tile")
    if isinstance(pt, (list, tuple)) and len(pt) >= 2:
        return [int(pt[0]), int(pt[1]), int(pt[2]) if len(pt) >= 3 else 0]
    raise ValueError("Snapshot missing player tile telemetry")


def _extract_viewport(snapshot: Mapping[str, Any]) -> tuple[int, int, int, int]:
    win = snapshot.get("window") if isinstance(snapshot.get("window"), Mapping) else {}
    for cand in (win.get("viewport"), snapshot.get("viewport")):
        if isinstance(cand, (list, tuple)) and len(cand) == 4 and cand[2] > 0 and cand[3] > 0:
            return (int(cand[0]), int(cand[1]), int(cand[2]), int(cand[3]))
    cs = win.get("canvas_size")
    if isinstance(cs, (list, tuple)) and len(cs) >= 2:
        cw, ch = int(cs[0]), int(cs[1])
        if cw >= 520 and ch >= 342:
            return DEFAULT_VIEWPORT
        if cw > 40 and ch > 40:
            return (0, 0, cw, ch)
    return DEFAULT_VIEWPORT


def compute_camera_drag_plan(
    current_yaw: int,
    current_pitch: int,
    player_tile: Sequence[int],
    target_tile: Sequence[int] | None = None,
    *,
    target_pitch: int | None = None,
    target_yaw_override: int | None = None,
    viewport: Sequence[int] | None = None,
    jau_per_px: float = DEFAULT_JAU_PER_PX,
    pitch_per_px: float = DEFAULT_PITCH_PER_PX,
    yaw_tol: int = DEFAULT_YAW_TOLERANCE,
    pitch_tol: int = DEFAULT_PITCH_TOLERANCE,
    margin_px: int = 24,
    invert_x: bool = False,
    invert_y: bool = False,
    duration_ms: int = 160,
    steps: int = 6,
) -> dict[str, Any]:
    """Compute a deterministic single-drag middle-mouse camera alignment plan in canvas space."""
    if jau_per_px <= 0 or pitch_per_px <= 0:
        raise ValueError("jau_per_px and pitch_per_px must be positive")
    cur_yaw = int(current_yaw) % OSRS_YAW_UNITS
    cur_pitch = int(current_pitch)

    if target_yaw_override is not None:
        tgt_yaw: int | None = int(target_yaw_override) % OSRS_YAW_UNITS
    elif target_tile is not None:
        tgt_yaw = compute_target_yaw(player_tile, target_tile)
    else:
        raise ValueError("Either target_tile or target_yaw_override is required")

    delta_yaw = 0 if tgt_yaw is None else shortest_yaw_delta(cur_yaw, tgt_yaw)
    clamped_target_pitch = (
        max(OSRS_PITCH_MIN, min(OSRS_PITCH_MAX, int(target_pitch)))
        if target_pitch is not None
        else cur_pitch
    )
    delta_pitch = clamped_target_pitch - cur_pitch

    yaw_ok = abs(delta_yaw) <= max(0, int(yaw_tol))
    pitch_ok = target_pitch is None or abs(delta_pitch) <= max(0, int(pitch_tol))
    already_aligned = yaw_ok and pitch_ok

    vx, vy, vw, vh = (
        (int(viewport[0]), int(viewport[1]), int(viewport[2]), int(viewport[3]))
        if viewport is not None and len(viewport) == 4
        else DEFAULT_VIEWPORT
    )
    safe_margin_x = min(max(4, int(margin_px)), max(4, vw // 4))
    safe_margin_y = min(max(4, int(margin_px)), max(4, vh // 4))
    min_x, max_x = vx + safe_margin_x, vx + vw - safe_margin_x
    min_y, max_y = vy + safe_margin_y, vy + vh - safe_margin_y
    cx = (min_x + max_x) // 2
    cy = (min_y + max_y) // 2

    # Standard OSRS middle-mouse drag: dragging left (-dx) increases yaw (CCW: N->W);
    # dragging down (+dy) increases pitch (more top-down).
    x_sign = 1.0 if invert_x else -1.0
    y_sign = -1.0 if invert_y else 1.0
    raw_dx = 0 if yaw_ok else int(round(x_sign * (delta_yaw / float(jau_per_px))))
    raw_dy = 0 if pitch_ok else int(round(y_sign * (delta_pitch / float(pitch_per_px))))

    max_span_x = max(0, max_x - min_x)
    max_span_y = max(0, max_y - min_y)
    dx_px = max(-max_span_x, min(max_span_x, raw_dx))
    dy_px = max(-max_span_y, min(max_span_y, raw_dy))
    clamped = (dx_px != raw_dx) or (dy_px != raw_dy)

    # Center the drag segment around (cx, cy) and clamp both endpoints inside the safe viewport.
    fx = cx - (dx_px // 2)
    tx = fx + dx_px
    if fx < min_x:
        shift = min_x - fx
        fx += shift
        tx += shift
    elif fx > max_x:
        shift = fx - max_x
        fx -= shift
        tx -= shift
    if tx < min_x:
        shift = min_x - tx
        fx += shift
        tx += shift
    elif tx > max_x:
        shift = tx - max_x
        fx -= shift
        tx -= shift
    fx = max(min_x, min(max_x, fx))
    tx = max(min_x, min(max_x, tx))

    fy = cy - (dy_px // 2)
    ty = fy + dy_px
    if fy < min_y:
        shift = min_y - fy
        fy += shift
        ty += shift
    elif fy > max_y:
        shift = fy - max_y
        fy -= shift
        ty -= shift
    if ty < min_y:
        shift = min_y - ty
        fy += shift
        ty += shift
    elif ty > max_y:
        shift = ty - max_y
        fy -= shift
        ty -= shift
    fy = max(min_y, min(max_y, fy))
    ty = max(min_y, min(max_y, ty))

    effective_drag = (tx != fx) or (ty != fy)
    if not effective_drag:
        already_aligned = True

    cua_step = None if already_aligned else {
        "action": "drag",
        "button": "middle",
        "from": [fx, fy],
        "to": [tx, ty],
        "steps": max(2, int(steps)),
        "duration_ms": max(40, int(duration_ms)),
    }

    return {
        "current_yaw": cur_yaw,
        "current_pitch": cur_pitch,
        "target_yaw": tgt_yaw if tgt_yaw is not None else cur_yaw,
        "target_pitch": clamped_target_pitch,
        "delta_yaw": delta_yaw,
        "delta_pitch": delta_pitch,
        "dx_px": tx - fx,
        "dy_px": ty - fy,
        "clamped": clamped,
        "already_aligned": already_aligned,
        "viewport": [vx, vy, vw, vh],
        "cua_step": cua_step,
    }


def _match_target_entities(
    entities_payload: Mapping[str, Any],
    *,
    target_entity_id: int | None = None,
    target_name: str | None = None,
) -> list[dict[str, Any]]:
    matched: list[dict[str, Any]] = []
    name_cf = target_name.casefold() if target_name else None
    for bucket in ("objects", "npcs", "entities", "ground_items"):
        items = entities_payload.get(bucket)
        if not isinstance(items, list):
            continue
        for item in items:
            if not isinstance(item, Mapping):
                continue
            if target_entity_id is not None and item.get("id") != target_entity_id:
                continue
            if name_cf is not None and str(item.get("name") or "").casefold() != name_cf:
                continue
            entry: dict[str, Any] = {
                "kind": bucket,
                "id": item.get("id"),
                "name": item.get("name"),
                "tile": item.get("tile") or item.get("world_tile"),
            }
            if item.get("click_box"):
                entry["click_box"] = item["click_box"]
            if item.get("canvas_point"):
                entry["canvas_point"] = item["canvas_point"]
            matched.append(entry)
    return matched


def align_camera_to_tile(
    target_tile: Sequence[int] | None = None,
    *,
    target_pitch: int | None = None,
    target_yaw: int | None = None,
    target_entity_id: int | None = None,
    target_name: str | None = None,
    yaw_tol: int = DEFAULT_YAW_TOLERANCE,
    pitch_tol: int = DEFAULT_PITCH_TOLERANCE,
    jau_per_px: float = DEFAULT_JAU_PER_PX,
    pitch_per_px: float = DEFAULT_PITCH_PER_PX,
    invert_x: bool = False,
    invert_y: bool = False,
    dry_run: bool = False,
    rpc: Any = None,
    step_runner: Callable[..., dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Read live camera_yaw_pitch + player tile and execute 1 calibrated middle-mouse drag."""
    import cua_backend

    client = rpc or cua_backend.RpcHttpClient()
    runner = step_runner or cua_backend.run_steps
    before = client.snapshot()
    if not before.get("logged_in"):
        raise ValueError("Need a logged-in RuneLite snapshot for camera alignment")

    player_tile = _extract_player_tile(before)
    cur_yaw, cur_pitch = _extract_camera_yaw_pitch(before)
    viewport = _extract_viewport(before)

    plan = compute_camera_drag_plan(
        cur_yaw,
        cur_pitch,
        player_tile,
        target_tile,
        target_pitch=target_pitch,
        target_yaw_override=target_yaw,
        viewport=viewport,
        jau_per_px=jau_per_px,
        pitch_per_px=pitch_per_px,
        yaw_tol=yaw_tol,
        pitch_tol=pitch_tol,
        invert_x=invert_x,
        invert_y=invert_y,
    )

    out: dict[str, Any] = {
        "player_tile": player_tile,
        "target_tile": list(target_tile) if target_tile is not None else None,
        "before_yaw_pitch": [cur_yaw, cur_pitch],
        "target_yaw": plan["target_yaw"],
        "target_pitch": plan["target_pitch"],
        "delta_yaw": plan["delta_yaw"],
        "delta_pitch": plan["delta_pitch"],
        "drag_px": [plan["dx_px"], plan["dy_px"]],
        "clamped": plan["clamped"],
        "cua_step": plan["cua_step"],
    }

    if dry_run:
        out["status"] = "dry_run"
        out["aligned"] = plan["already_aligned"]
        return out

    if plan["already_aligned"] or plan["cua_step"] is None:
        out["status"] = "already_aligned"
        out["after_yaw_pitch"] = [cur_yaw, cur_pitch]
        out["remaining_yaw_error"] = plan["delta_yaw"]
        out["aligned"] = True
    else:
        dispatch = runner([plan["cua_step"]], delay_ms=80, rpc=client)
        after = client.snapshot()
        after_yaw, after_pitch = _extract_camera_yaw_pitch(after)
        rem_yaw = shortest_yaw_delta(after_yaw, plan["target_yaw"])
        rem_pitch = plan["target_pitch"] - after_pitch
        out.update(
            status="aligned" if abs(rem_yaw) <= yaw_tol else "rotated_partial",
            after_yaw_pitch=[after_yaw, after_pitch],
            observed_yaw_delta=shortest_yaw_delta(cur_yaw, after_yaw),
            observed_pitch_delta=after_pitch - cur_pitch,
            remaining_yaw_error=rem_yaw,
            remaining_pitch_error=rem_pitch,
            aligned=abs(rem_yaw) <= yaw_tol and (target_pitch is None or abs(rem_pitch) <= pitch_tol),
            tick=after.get("tick"),
            dispatch_steps=dispatch.get("step_count", 1),
        )

    if target_entity_id is not None or target_name is not None:
        ent_tile = (
            (int(target_tile[0]), int(target_tile[1]), int(target_tile[2]) if len(target_tile) >= 3 else player_tile[2])
            if target_tile is not None
            else tuple(player_tile)
        )
        ents = client.entities(radius=24, tile=ent_tile)
        matched = _match_target_entities(ents, target_entity_id=target_entity_id, target_name=target_name)
        out["matched_entities"] = matched
        out["target_visible"] = any(bool(m.get("click_box") or m.get("canvas_point")) for m in matched)

    return out


def inspect(report, name, verb, since_tick):
    if (report.get("target") or "").casefold() != name.casefold() or not report.get("player_tile"):
        return {"status": "awaiting_fresh_target"}
    state = REPORT["npc_action_check"](report, verb)
    actors = [a for a in report.get("npcs", []) if a.get("world_view") == report.get("player_world_view")]
    result = {"tick": report["tick"], "player_tile": report["player_tile"],
              "actors": [{"id": a["id"], "index": a["index"], "tile": a.get("world_tile")} for a in actors],
              "verb": verb, "menu_open": report.get("menu_open"), "offered": state["offered"]}
    selected = report.get("last_client_selection") or {}
    if since_tick is not None:
        matched = (selected.get("named_target") and selected.get("target_name", "").casefold() == name.casefold()
                   and selected.get("option", "").casefold() == verb.casefold()
                   and since_tick < selected.get("tick", -1) <= report["tick"])
        result["latest_matching_receipt_tick"] = selected["tick"] if matched else None
    if report.get("menu_open") and state["offered"]:
        result.update(status="named_action_offered", menu_row=f"{verb} {name}")
    elif state["default_matches"]:
        result.update(status="named_default")
    elif any(a.get("canvas_geometry_hint") for a in actors):
        result.update(status="projected_actor")
    else:
        result.update(status="locate_actor")
    return result


def matched_service_row(snapshot, name, verb, index):
    if not snapshot.get("logged_in") or not snapshot["menu"]["open"] or snapshot["window"].get("stretched") is not False:
        raise ValueError("Need a logged-in, unscaled client with an open NPC menu")
    matches = [row for row in snapshot["menu"]["entries"]
               if row.get("type", "").startswith("NPC_") and row.get("option") == verb
               and row.get("target") == name and row.get("id") == index and row.get("row_box")]
    if not matches or len({(r.get("option"), r.get("target"), r.get("id")) for r in matches}) != 1:
        raise ValueError("No unique service row for that actor index")
    return matches[0]


def select_service(name, verb, index):
    from ge_live import snapshot_reader, TERMINAL
    from rs_pointer import observe, window, dispatch
    endpoint = {("Banker", "Bank"): "bank", ("Grand Exchange Clerk", "Exchange"): "ge"}.get((name, verb))
    if not endpoint:
        raise ValueError("Select-index supports Bank and Exchange")
    read = snapshot_reader()
    before = read()
    row = matched_service_row(before, name, verb, index)
    pid, wid = window()
    _, receipt = observe(pid, wid, Path(tempfile.mkdtemp(prefix="rs-service-")))
    after = read()
    win = after["window"]
    if (before["world"] != after["world"] or before["window"] != win
            or row != matched_service_row(after, name, verb, index)):
        raise ValueError("Service menu changed during capture")
    (left, top), (width, height) = receipt["geometry"]["logical_bounds"]
    if [left, top, width, height] != win["window_bounds"]:
        raise ValueError("Development window moved")
    x,y,w,h = row["row_box"]; ox,oy = win["canvas_origin_in_window"]
    pixels = receipt["geometry"]["image_size_pixels"]
    dispatch(receipt, "left", round((ox+x+w/2)*pixels["width"]/width),
             round((oy+y+h/2)*pixels["height"]/height))
    deadline = time.monotonic()+6
    while time.monotonic() < deadline:
        service = json.loads(subprocess.check_output([str(TERMINAL), endpoint, "--mode", "rpc", "--json"], text=True))
        if service.get("logged_in") and service.get("open"):
            return {"status": endpoint+"_open", "tick": service["tick"], "actor_index": index}
        time.sleep(.15)
    return {"status": "selection_unverified", "actor_index": index}

def _parse_tile_arg(raw: str) -> list[int]:
    parts = [int(p.strip()) for p in raw.split(",") if p.strip()]
    if len(parts) not in (2, 3):
        raise ValueError(f"Expected X,Y or X,Y,PLANE tile, got {raw!r}")
    return parts if len(parts) == 3 else [parts[0], parts[1], 0]


def _main_align_camera(argv: list[str]) -> None:
    parser = argparse.ArgumentParser(
        prog="interact.py align-camera",
        description="Align OSRS camera yaw/pitch toward a target world tile via 1 calibrated middle-mouse drag.",
    )
    parser.add_argument("coords", nargs="*", type=int, help="Target tile X Y [PLANE] (or pass --tile X,Y[,P])")
    parser.add_argument("--tile", default=None, help="Target tile as X,Y or X,Y,PLANE")
    parser.add_argument("--yaw", type=int, default=None, help="Explicit target yaw (0..2047 JAU) overriding tile atan2")
    parser.add_argument("--pitch", type=int, default=None, help="Optional target pitch (128..383)")
    parser.add_argument("--entity-id", type=int, default=None, help="Re-check entity projection visibility after rotating")
    parser.add_argument("--name", default=None, help="Optional entity name to check visibility after rotating")
    parser.add_argument("--yaw-tol", type=int, default=DEFAULT_YAW_TOLERANCE)
    parser.add_argument("--pitch-tol", type=int, default=DEFAULT_PITCH_TOLERANCE)
    parser.add_argument("--jau-per-px", type=float, default=DEFAULT_JAU_PER_PX)
    parser.add_argument("--pitch-per-px", type=float, default=DEFAULT_PITCH_PER_PX)
    parser.add_argument("--invert-x", action="store_true")
    parser.add_argument("--invert-y", action="store_true")
    parser.add_argument("--dry-run", action="store_true", help="Compute drag plan without sending any input")
    args = parser.parse_args(argv)

    target_tile: list[int] | None = None
    if args.tile:
        target_tile = _parse_tile_arg(args.tile)
    elif len(args.coords) in (2, 3):
        target_tile = list(args.coords) if len(args.coords) == 3 else [args.coords[0], args.coords[1], 0]
    elif args.coords:
        raise ValueError("Provide 2 or 3 integer tile coordinates (X Y [PLANE]) or --tile X,Y[,P]")
    elif args.yaw is None:
        raise ValueError("align-camera requires target tile coordinates (X Y [PLANE] / --tile) or --yaw")

    result = align_camera_to_tile(
        target_tile,
        target_pitch=args.pitch,
        target_yaw=args.yaw,
        target_entity_id=args.entity_id,
        target_name=args.name,
        yaw_tol=args.yaw_tol,
        pitch_tol=args.pitch_tol,
        jau_per_px=args.jau_per_px,
        pitch_per_px=args.pitch_per_px,
        invert_x=args.invert_x,
        invert_y=args.invert_y,
        dry_run=args.dry_run,
    )
    print(json.dumps(result))


def main():
    if len(sys.argv) >= 2 and sys.argv[1] == "align-camera":
        _main_align_camera(sys.argv[2:])
        return

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("name")
    parser.add_argument("verb")
    parser.add_argument("--since-tick", type=int)
    parser.add_argument("--select-index", type=int, help="Select this actor’s unique Bank or Exchange row from its open menu and verify the interface")
    args = parser.parse_args()
    if args.select_index is not None:
        print(json.dumps(select_service(args.name,args.verb,args.select_index)))
        return

    def read():
        trace = max(TRACES.glob("npc-target-*.jsonl"), key=lambda p:p.stat().st_mtime_ns, default=None)
        if trace is None:
            raise ValueError("Development trace unavailable")
        return REPORT["summarize"](trace, None, None, False)

    report = read()
    if (report.get("target") or "").casefold() != args.name.casefold():
        subprocess.run([sys.executable, str(REPORTER), "--observe", args.name], check=True, stdout=subprocess.DEVNULL)
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            report = read()
            if (report.get("target") or "").casefold() == args.name.casefold():
                break
            time.sleep(0.1)
    print(json.dumps(inspect(report, args.name, args.verb, args.since_tick)))


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        sys.exit(str(exc))
