#!/usr/bin/env python3
"""Tier-0 moving-NPC clicker (M4c): idle-first, tick-synchronised, 3x retry."""
from __future__ import annotations
import argparse, json, math, re, sys, time
from pathlib import Path
from typing import Any, Callable

_TOOLS = Path(__file__).resolve().parent
if str(_TOOLS) not in sys.path: sys.path.insert(0, str(_TOOLS))
import cua_backend  # noqa: E402
from door_guard import clear_blocking_doors_to_tile  # noqa: E402
from tick_clock import TickClock  # noqa: E402

_TAG_RE = re.compile(r"<[^>]+>")
def _clean(s: Any) -> str: return _TAG_RE.sub("", str(s or "")).strip()

def npc_anchor(npc: dict[str, Any]) -> tuple[float, float, float, float] | None:
    cb = npc.get("clickbox")
    valid_cb = isinstance(cb, (list, tuple)) and len(cb) >= 4 and cb[2] > 0 and cb[3] > 0
    bw, bh = (float(cb[2]), float(cb[3])) if valid_cb else (20.0, 20.0)
    hull = [p for p in (npc.get("hull_points") or []) if isinstance(p, (list, tuple)) and len(p) >= 2]
    if hull: return sum(float(p[0]) for p in hull) / len(hull), sum(float(p[1]) for p in hull) / len(hull), bw, bh
    if valid_cb: return float(cb[0]) + bw / 2.0, float(cb[1]) + bh / 2.0, bw, bh
    pt = npc.get("canvas_point")
    return (float(pt[0]), float(pt[1]), bw, bh) if isinstance(pt, (list, tuple)) and len(pt) >= 2 else None

def _in_vp(x: float, y: float, vp: list[int] | tuple[int, int, int, int]) -> bool:
    vx, vy, vw, vh = (int(vp[i]) for i in range(4))
    return vx <= x <= vx + vw and vy <= y <= vy + vh

def _npc_distance_val(n: dict[str, Any]) -> float | None:
    d = n.get("distance")
    if isinstance(d, (int, float)) and not isinstance(d, bool):
        return float(d)
    return None


def select_npc(npcs: list[dict[str, Any]], *, name: str | None, verb: str, index: int | None = None,
               viewport: list[int] | tuple[int, int, int, int] | None = None,
               max_dist: float | None = None,
               allow_index_fallback: bool = False) -> dict[str, Any] | None:
    wv, wn = verb.strip().casefold(), (name or "").strip().casefold()
    visible = []
    for n in (npcs or []):
        if not isinstance(n, dict) or not n.get("in_viewport"): continue
        anc = npc_anchor(n)
        if anc is None: continue
        if viewport is not None and not _in_vp(anc[0], anc[1], viewport): continue
        if max_dist is not None:
            nd = _npc_distance_val(n)
            if nd is None or nd > float(max_dist):
                continue
        visible.append(n)

    def named(n: dict[str, Any]) -> bool:
        return not wn or wn in _clean(n.get("name")).casefold()

    def supports(n: dict[str, Any]) -> bool:
        # Older RPC snapshots/mocks omitted actions.  They remain eligible.
        actions = [_clean(a).casefold() for a in (n.get("actions") or []) if _clean(a)]
        return not actions or not wv or wv in actions

    if index is not None:
        indexed = [n for n in visible if n.get("index") == index]
        valid_indexed = [n for n in indexed if named(n) and supports(n)]
        if valid_indexed:
            cands = valid_indexed
        elif allow_index_fallback:
            cands = [n for n in visible if wn and named(n) and supports(n)]
        else:
            return None
    else:
        cands = [n for n in visible if named(n) and supports(n)]
    cands.sort(key=lambda n: (
        _npc_distance_val(n) if _npc_distance_val(n) is not None else float("inf"),
        bool(n.get("is_moving")),
    ))
    return cands[0] if cands else None


def _indexed_verb_error(
    npcs: list[dict[str, Any]], *, name: str | None, verb: str,
    index: int | None, viewport: list[int] | tuple[int, int, int, int] | None,
    max_dist: float | None = None,
) -> dict[str, Any] | None:
    """Return a clean error when an explicit index identifies an incompatible NPC."""
    if index is None:
        return None
    wv, wn = verb.strip().casefold(), (name or "").strip().casefold()
    for npc in npcs or []:
        if not isinstance(npc, dict) or npc.get("index") != index:
            continue
        anc = npc_anchor(npc)
        if anc is None or not npc.get("in_viewport") or (viewport is not None and not _in_vp(anc[0], anc[1], viewport)):
            continue
        if max_dist is not None:
            nd = _npc_distance_val(npc)
            if nd is None or nd > float(max_dist):
                continue
        if wn and wn not in _clean(npc.get("name")).casefold():
            continue
        actions = [_clean(a) for a in (npc.get("actions") or []) if _clean(a)]
        if actions and wv and wv not in {a.casefold() for a in actions}:
            return {"error": "verb_not_in_npc_actions", "npc_actions": actions}
    return None

def project_lead_aim(p0: tuple[float, float], p1: tuple[float, float], dt_s: float, lead_ms: float,
                     bw: float, bh: float, viewport: list[int] | tuple[int, int, int, int]) -> tuple[int, int]:
    scale = (lead_ms / 1000.0) / max(0.01, float(dt_s))
    dx, dy = (p1[0] - p0[0]) * scale, (p1[1] - p0[1]) * scale
    max_shift, mag = 0.95 * max(bw, bh), math.hypot(dx, dy)
    if mag > max_shift > 0: dx, dy = dx * (max_shift / mag), dy * (max_shift / mag)
    vx, vy, vw, vh = (int(viewport[i]) for i in range(4))
    return max(vx + 2, min(vx + vw - 3, int(round(p1[0] + dx)))), max(vy + 2, min(vy + vh - 3, int(round(p1[1] + dy))))

def _find_menu_row(menu: dict[str, Any], verb: str, npc_name: str) -> list[int] | None:
    m = menu.get("menu") if isinstance(menu, dict) and isinstance(menu.get("menu"), dict) else menu
    if not isinstance(m, dict) or not m.get("open"): return None
    wv, wn = verb.strip().casefold(), _clean(npc_name).casefold()
    for e in (m.get("entries") or []):
        if isinstance(e, dict) and e.get("row_box") and _clean(e.get("option")).casefold() == wv and wn in _clean(e.get("target")).casefold():
            return [int(v) for v in e["row_box"][:4]]
    return None

def _find_cancel_row(menu: dict[str, Any]) -> list[int] | None:
    m = menu.get("menu") if isinstance(menu, dict) and isinstance(menu.get("menu"), dict) else menu
    if not isinstance(m, dict) or not m.get("open"): return None
    for e in reversed(m.get("entries") or []):
        if isinstance(e, dict) and e.get("row_box") and _clean(e.get("option")).casefold() == "cancel":
            return [int(v) for v in e["row_box"][:4]]
    return None

def _close_stale_menu(rpc: Any, run_steps: Callable[..., Any], sleep_fn: Callable[[float], None], clock_fn: Callable[[], float]) -> None:
    """Policy B: click 'Cancel' row and verify menu_open==False so missed right-clicks never leak a stale menu."""
    cancel_box = _find_cancel_row(rpc.menu())
    if not cancel_box:
        return
    run_steps([{"action": "click_box", "box": cancel_box}], foreground_fallback=True, rpc=rpc)
    end = clock_fn() + 0.25
    while clock_fn() < end:
        m = rpc.menu()
        inner = m.get("menu") if isinstance(m, dict) and isinstance(m.get("menu"), dict) else m
        if not isinstance(inner, dict) or not inner.get("open"):
            return
        sleep_fn(0.03)

def _hover_tooltip(snap: Any) -> tuple[str | None, str | None]:
    """Extract (option, target) hover tooltip from a snapshot, or (None, None)."""
    if not isinstance(snap, dict):
        return None, None
    menu = snap.get("menu") if isinstance(snap.get("menu"), dict) else {}
    fa = snap.get("first_action") or menu.get("first_action")
    if isinstance(fa, dict):
        opt = fa.get("option")
        if opt:
            return str(opt), str(fa.get("target") or "")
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


def _hover_state(box: list[int] | tuple[int, int, int, int], snap_reader: Callable[[], dict[str, Any]], hover_fn: Callable[..., Any] | None, verb: str, name: str) -> tuple[str, str | None, str | None]:
    """Move cursor to box center and classify tooltip vs (verb, name)."""
    cx, cy = int(round(box[0] + box[2] / 2.0)), int(round(box[1] + box[3] / 2.0))
    if hover_fn is not None:
        try:
            hover_fn(cx, cy)
        except TypeError:
            hover_fn(tuple(box))
    else:
        cua_backend.move_cursor_canvas(cx, cy, rpc_snap=snap_reader())
    opt, tgt = _hover_tooltip(snap_reader())
    if not opt:
        return "unknown", None, None
    opt_cf, tgt_cf = opt.casefold(), (tgt or "").casefold()
    if opt_cf == "walk here":
        return ("confirmed" if (verb or "").strip().casefold() == "walk here" else "walk_here"), opt, tgt
    want_name = (name or "").strip().casefold()
    if opt_cf == (verb or "").strip().casefold() and (not want_name or want_name in tgt_cf or tgt_cf in want_name):
        return "confirmed", opt, tgt
    return "mismatch", opt, tgt


def _hover_confirms_target(box: list[int] | tuple[int, int, int, int], snap_reader: Callable[[], dict[str, Any]], hover_fn: Callable[..., Any] | None, verb: str, name: str) -> bool:
    """Hybrid Policy D hover-confirm: True iff tooltip matches (verb, name)."""
    status, _, _ = _hover_state(box, snap_reader, hover_fn, verb, name)
    return status == "confirmed"


def _candidate_aims(npc: dict[str, Any], ax: int, ay: int, vp: list[int] | tuple[int, int, int, int]) -> list[tuple[int, int]]:
    vx, vy, vw, vh = (int(vp[i]) for i in range(4))
    def _clamp(px: float, py: float) -> tuple[int, int]:
        return max(vx + 2, min(vx + vw - 3, int(round(px)))), max(vy + 2, min(vy + vh - 3, int(round(py))))
    pts: list[tuple[int, int]] = [_clamp(ax, ay)]
    hull = [p for p in (npc.get("hull_points") or []) if isinstance(p, (list, tuple)) and len(p) >= 2]
    for p in hull:
        # Blend 60% toward hull vertex from centroid so probe stays safely inside NPC body
        cand = _clamp(ax * 0.4 + float(p[0]) * 0.6, ay * 0.4 + float(p[1]) * 0.6)
        if cand not in pts:
            pts.append(cand)
    return pts


def _edge_margin(aim: tuple[int, int]) -> bool:
    """Return True when an aim is outside the safe fixed-layout viewport interior."""
    return not (35 <= aim[0] <= 480 and 35 <= aim[1] <= 305)


def _edge_center_step(aim: tuple[int, int], runner: Callable[..., Any], rpc: Any) -> None:
    """Make one short camera nudge toward the viewport centre."""
    cx, cy = 257, 170
    dx = -55 if aim[0] > 480 else (55 if aim[0] < 35 else 0)
    dy = -45 if aim[1] > 305 else (45 if aim[1] < 35 else 0)
    if dx == 0 and dy == 0:
        return
    runner([{
        "action": "drag",
        "button": "middle",
        "from": [cx, cy],
        "to": [cx + dx, cy + dy],
        "steps": 2,
        "duration_ms": 60,
    }], foreground_fallback=True, rpc=rpc)


def _sync_moving_npc(
    npc: dict[str, Any], *, rpc: Any, radius: int, name: str | None, verb: str,
    index: int | None, viewport: list[int] | tuple[int, int, int, int],
    initial_tick: Any, sleep_fn: Callable[[float], None],
    clock_fn: Callable[[], float],
    max_dist: float | None = None,
    allow_index_fallback: bool = False,
) -> tuple[dict[str, Any], tuple[float, float, float, float]] | None:
    """Wait for a movement pause or the first fresh server tick, never extrapolating."""
    deadline = clock_fn() + 1.20
    while clock_fn() < deadline:
        sleep_fn(0.04)
        snap = rpc.snapshot()
        ents = rpc.entities(radius=radius)
        current = select_npc(
            ents.get("npcs") or [], name=name, verb=verb, index=index, viewport=viewport,
            max_dist=max_dist, allow_index_fallback=allow_index_fallback,
        )
        if current is None:
            continue
        tick_advanced = (
            isinstance(initial_tick, int) and isinstance(snap.get("tick"), int)
            and snap["tick"] > initial_tick
        )
        if not current.get("is_moving") or tick_advanced:
            # The 40 ms post-tick pause lets RuneLite publish the new hull/canvas.
            if tick_advanced:
                sleep_fn(0.04)
                ents = rpc.entities(radius=radius)
                current = select_npc(
                    ents.get("npcs") or [], name=name, verb=verb,
                    index=index, viewport=viewport,
                    max_dist=max_dist, allow_index_fallback=allow_index_fallback,
                ) or current
            anchor = npc_anchor(current)
            if anchor is not None:
                return current, anchor
    anchor = npc_anchor(npc)
    return (npc, anchor) if anchor is not None else None


def _needs_menu_lock(npc: dict[str, Any], attempt: int) -> bool:
    """Retry and shared/ambiguous clickboxes use the frozen OSRS context menu."""
    if attempt >= 2:
        return True
    return any(bool(npc.get(key)) for key in (
        "overlap", "overlapping", "shared_clickbox", "hover_overlap", "entity_overlap"
    ))

def compact_dialogue_if_open(snap: Any, *, max_text_chars: int = 180) -> dict[str, Any] | None:
    """A1 (0ms reuse): return compact dialogue payload ONLY when open in the return snapshot."""
    if not isinstance(snap, dict):
        return None
    dlg = snap.get("dialogue")
    if not isinstance(dlg, dict) or not dlg.get("open"):
        return None
    raw_text = _clean(dlg.get("text") or dlg.get("modal_text") or "")
    if not raw_text and isinstance(dlg.get("dialogue_lines"), list):
        raw_text = " ".join(_clean(x) for x in dlg["dialogue_lines"] if _clean(x))
    opts_raw = dlg.get("options") or []
    options: list[str] = []
    for o in opts_raw[:6]:
        if isinstance(o, dict):
            lbl = _clean(o.get("text") or o.get("label") or o.get("option") or "")
        else:
            lbl = _clean(o)
        if lbl:
            options.append(lbl[:64])
    return {
        "open": True,
        "speaker": _clean(dlg.get("speaker") or "") or None,
        "text": raw_text[:max_text_chars],
        "options": options,
        "tick": snap.get("tick"),
    }


def _inv_sig(snap: dict[str, Any]) -> tuple[tuple[Any, Any], ...]:
    inv = snap.get("inventory")
    if isinstance(inv, dict):
        inv = inv.get("items") or inv.get("inventory") or []
    if not isinstance(inv, list):
        return ()
    return tuple(
        (it.get("id") or it.get("name"), int(it.get("qty", it.get("quantity", 1)) or 1))
        for it in inv
        if isinstance(it, dict)
    )


def _player_tile_from_snap(snap: dict[str, Any]) -> tuple[int, int, int] | None:
    p = snap.get("player") if isinstance(snap.get("player"), dict) else {}
    t = p.get("tile") or p.get("world_point") or snap.get("player_tile")
    if isinstance(t, (list, tuple)) and len(t) >= 2:
        return int(t[0]), int(t[1]), int(t[2]) if len(t) >= 3 else 0
    if "x" in p and "y" in p:
        return int(p["x"]), int(p["y"]), int(p.get("plane", 0))
    return None


def _cant_reach_in_chat(snap: dict[str, Any], since_tick: int) -> bool:
    for msg in snap.get("recent_chat") or []:
        if not isinstance(msg, dict):
            continue
        t = msg.get("tick")
        if isinstance(t, int) and t >= since_tick:
            txt = str(msg.get("text") or "").lower()
            if "can't reach" in txt or "cannot reach" in txt:
                return True
    return False


def _verified_reason(
    before: dict[str, Any],
    after: dict[str, Any],
    verb: str,
    npc_name: str,
    *,
    npc_index: int | None = None,
    entities_after: dict[str, Any] | None = None,
) -> str | None:
    wv, wn = verb.strip().casefold(), _clean(npc_name).casefold()
    if wv == "bank" and (after.get("bank") or {}).get("open") and not (before.get("bank") or {}).get("open"):
        return "bank_open"
    sel = after.get("last_selection") or {}
    if int(sel.get("ts_ms") or 0) > int((before.get("last_selection") or {}).get("ts_ms") or 0) and _clean(sel.get("option")).casefold() == wv and wn in _clean(sel.get("target")).casefold():
        return "last_selection"
    inter = (after.get("player") or {}).get("interacting")
    if inter and wn in _clean(inter.get("name") if isinstance(inter, dict) else inter).casefold(): return "interacting"
    if (after.get("dialogue") or {}).get("open") and not (before.get("dialogue") or {}).get("open"): return "dialogue_open"
    if wv == "attack" and (after.get("combat") or {}).get("in_combat") and not (before.get("combat") or {}).get("in_combat"): return "in_combat"
    # P2+: Buy-pass / Trade / Pickpocket / Take can complete via inventory delta without dialogue.
    if (wv.startswith("buy") or wv in ("pickpocket", "take", "trade")) and before.get("inventory") is not None and after.get("inventory") is not None:
        if _inv_sig(before) != _inv_sig(after):
            return "inv_delta"
    # P2+: Dismiss succeeds ONLY when the exact original npc_index disappears from entities.
    if wv == "dismiss" and npc_index is not None and isinstance(entities_after, dict):
        npcs_now = entities_after.get("npcs")
        if isinstance(npcs_now, list) and not any(isinstance(n, dict) and n.get("index") == npc_index for n in npcs_now):
            return "npc_dismissed"
    return None

def click_npc(*, name: str | None, verb: str, index: int | None = None, radius: int = 16, max_tries: int = 3,
              lead_ms: float = 195.0, dry_run: bool = False, rpc: Any = None, runner: Callable[..., Any] | None = None, hover_fn: Callable[..., Any] | None = None,
              sleep_fn: Callable[[float], None] = time.sleep, clock_fn: Callable[[], float] = time.monotonic,
              auto_open: bool = True, next_hop: Callable[..., Any] | None = None,
              door_walker: Callable[[Any], Any] | None = None,
              no_edge_center: bool = False,
              max_dist: float | None = None,
              allow_index_fallback: bool = False) -> dict[str, Any]:
    live_click = rpc is None and runner is None
    rpc, run_steps = rpc or cua_backend.RpcHttpClient(timeout=0.8), runner or cua_backend.run_steps
    _tick_clock = TickClock()
    last_npc, last_aim, lead_used = None, None, False
    for attempt in range(1, max(1, int(max_tries)) + 1):
        snap0 = rpc.snapshot()
        _tick_clock.observe(snap0, now=clock_fn())
        vp = (snap0.get("window") or {}).get("viewport") or [4, 4, 512, 334]
        t0, ent0 = clock_fn(), rpc.entities(radius=radius)
        npc = select_npc(
            ent0.get("npcs") or [], name=name, verb=verb, index=index, viewport=vp,
            max_dist=max_dist, allow_index_fallback=allow_index_fallback,
        )
        if npc is None:
            indexed_error = _indexed_verb_error(
                ent0.get("npcs") or [], name=name, verb=verb, index=index, viewport=vp,
                max_dist=max_dist,
            )
            if indexed_error is not None:
                return {
                    "ok": False, "attempts": attempt, "npc_index": index,
                    "npc_name": name, "lead_applied": False, "aim_px": None,
                    "verified_by": None, "dry_run": dry_run, **indexed_error,
                }
            if index is not None and not allow_index_fallback:
                return {
                    "ok": False, "attempts": attempt, "npc_index": index,
                    "npc_name": name, "lead_applied": False, "aim_px": None,
                    "verified_by": None, "dry_run": dry_run, "error": "npc_index_unavailable",
                }
            if attempt < max_tries: sleep_fn(0.15); continue
            return {"ok": False, "attempts": attempt, "npc_index": None, "npc_name": name, "lead_applied": False, "aim_px": None, "verified_by": None, "dry_run": dry_run, "error": "npc_not_found_in_viewport"}
        active_npc, anc0 = npc, npc_anchor(npc); assert anc0 is not None
        last_npc = active_npc
        ax, ay, lead_used = int(round(anc0[0])), int(round(anc0[1])), False
        if npc.get("is_moving"):
            synced = _sync_moving_npc(
                npc, rpc=rpc, radius=radius, name=name, verb=verb,
                index=npc.get("index"), viewport=vp, initial_tick=snap0.get("tick"),
                sleep_fn=sleep_fn, clock_fn=clock_fn,
                max_dist=max_dist, allow_index_fallback=False,
            )
            if synced is not None:
                active_npc, anc0 = synced
                last_npc = active_npc
                ax, ay = int(round(anc0[0])), int(round(anc0[1]))
        last_aim = [ax, ay]
        cands = _candidate_aims(active_npc, ax, ay, vp)
        px, py = cands[min(attempt - 1, len(cands) - 1)]
        last_aim = [px, py]
        if not no_edge_center and _edge_margin((px, py)):
            _edge_center_step((px, py), run_steps, rpc)
            sleep_fn(0.04)
            fresh = rpc.entities(radius=radius)
            centered = select_npc(
                fresh.get("npcs") or [], name=name, verb=verb,
                index=active_npc.get("index"), viewport=vp,
                max_dist=max_dist, allow_index_fallback=False,
            )
            if centered is not None and npc_anchor(centered) is not None:
                active_npc, anc = centered, npc_anchor(centered)  # type: ignore[assignment]
                assert anc is not None
                px, py = int(round(anc[0])), int(round(anc[1]))
                last_aim = [px, py]
            elif index is not None and not allow_index_fallback:
                return {
                    "ok": False, "attempts": attempt, "npc_index": index,
                    "npc_name": name, "lead_applied": False, "aim_px": last_aim,
                    "verified_by": None, "dry_run": dry_run, "error": "npc_index_unavailable",
                }
        acts = [_clean(a).casefold() for a in (active_npc.get("actions") or []) if a]
        is_left = (
            bool(acts) and acts[0] == verb.strip().casefold()
            and attempt == 1 and not _needs_menu_lock(active_npc, attempt)
        )
        target_tile = active_npc.get("tile") or active_npc.get("world_tile")
        player_tile = (snap0.get("player") or {}).get("tile") or snap0.get("player_tile")
        if auto_open and isinstance(target_tile, (list, tuple)) and isinstance(player_tile, (list, tuple)):
            distance = max(abs(int(target_tile[0]) - int(player_tile[0])), abs(int(target_tile[1]) - int(player_tile[1])))
            if distance >= 1:
                guard = clear_blocking_doors_to_tile(
                    target_tile, next_hop=next_hop, reader=rpc.snapshot,
                    click=lambda box, before: run_steps([{"action": "click_box", "box": box}], foreground_fallback=True, rpc=rpc),
                    walk=door_walker, sleeper=sleep_fn, clock=clock_fn, dry_run=dry_run,
                )
                if not guard.get("ok"):
                    return {**guard, "npc_name": active_npc.get("name") or name, "attempts": attempt}
        if dry_run:
            return {"ok": True, "attempts": attempt, "npc_index": npc.get("index"), "npc_name": npc.get("name"), "lead_applied": lead_used, "aim_px": last_aim, "verified_by": "dry_run", "dispatch": "left_click" if is_left else "right_drag_menu", "dry_run": True}
        # Hybrid Policy D: idle NPCs hover-confirm first; moving NPCs keep zero-lag 80ms lead.
        if not active_npc.get("is_moving") and (hover_fn is not None or live_click):
            status, _opt, _tgt = _hover_state([px - 2, py - 2, 4, 4], rpc.snapshot, hover_fn, verb, str(active_npc.get("name") or ""))
            if status in ("walk_here", "mismatch"):
                # Explicit mismatched tooltip (e.g. Walk here): skip blind click this attempt.
                if attempt < max_tries:
                    sleep_fn(0.15)
                    continue
                return {"ok": False, "attempts": max_tries, "npc_index": (last_npc or {}).get("index"), "npc_name": (last_npc or {}).get("name") or name, "lead_applied": lead_used, "aim_px": last_aim, "verified_by": None, "dry_run": dry_run, "error": "hover_mismatch"}
        # Phase-gated tick sync: fire immediately when early in tick, else wait for next tick + 35ms.
        if _tick_clock.last_tick is not None:
            _tick_clock.wait_phase_gate(rpc.snapshot, max_safe_phase_ms=360.0, offset_ms=35.0, sleeper=sleep_fn, clock=clock_fn)
        with cua_backend.acquire_input_lock():
            if is_left:
                run_steps([{"action": "click_box", "box": [px - 2, py - 2, 4, 4]}], foreground_fallback=True, rpc=rpc)
            else:
                run_steps([{"action": "drag", "button": "right", "from": [px, py], "to": [px + 1, py], "steps": 2, "duration_ms": 80}], foreground_fallback=True, rpc=rpc)
                row_box, m_end = None, clock_fn() + 0.35
                while clock_fn() < m_end:
                    row_box = _find_menu_row(rpc.menu(), verb, str(npc.get("name") or ""))
                    if row_box: break
                    sleep_fn(0.04)
                if not row_box:
                    _close_stale_menu(rpc, run_steps, sleep_fn, clock_fn)
                    continue
                clamped_row = cua_backend.clamp_box_to_canvas(row_box, snap0.get("window"), min_w=8, min_h=4)
                if clamped_row is None:
                    _close_stale_menu(rpc, run_steps, sleep_fn, clock_fn)
                    if attempt < max_tries:
                        # Conjoined >=2-tick AND menu-closed wait before single retry
                        t_start = int(snap0.get("tick") or 0)
                        w_end = clock_fn() + 1.35
                        while clock_fn() < w_end:
                            s_chk = rpc.snapshot()
                            if int(s_chk.get("tick") or 0) >= t_start + 2 and not (rpc.menu() or {}).get("open"):
                                break
                            sleep_fn(0.06)
                        continue
                    return {
                        "ok": False,
                        "attempts": attempt,
                        "npc_index": npc.get("index"),
                        "npc_name": npc.get("name") or name,
                        "lead_applied": lead_used,
                        "aim_px": last_aim,
                        "verified_by": None,
                        "dry_run": dry_run,
                        "error": "menu_row_out_of_canvas",
                        "raw_row_box": list(row_box),
                    }
                try:
                    run_steps([{"action": "click_box", "box": clamped_row}], foreground_fallback=True, rpc=rpc)
                except ValueError as exc:
                    if "outside the live game canvas" in str(exc).lower() or "outside runelite window" in str(exc).lower():
                        _close_stale_menu(rpc, run_steps, sleep_fn, clock_fn)
                        if attempt < max_tries:
                            continue
                        return {
                            "ok": False,
                            "attempts": attempt,
                            "npc_index": npc.get("index"),
                            "npc_name": npc.get("name") or name,
                            "lead_applied": lead_used,
                            "aim_px": last_aim,
                            "verified_by": None,
                            "dry_run": dry_run,
                            "error": "menu_row_out_of_canvas",
                            "detail": str(exc),
                        }
                    raise
        click_t0 = clock_fn()
        is_running = bool((snap0.get("player") or {}).get("is_running", True))
        npc_dist = float(active_npc.get("distance") or 1.0)
        ext_cap_s = min(8.50, max(1.20, npc_dist * (0.38 if is_running else 0.68) + 1.50))
        deadline = click_t0 + 1.20
        hard_deadline = click_t0 + ext_cap_s
        last_pt = _player_tile_from_snap(snap0)
        wv_low = verb.strip().casefold()
        talk_stationary_ticks = 0
        talk_last_tick: int | None = None
        while clock_fn() < deadline:
            cur_snap = rpc.snapshot()
            ent_after = rpc.entities(radius=radius) if wv_low == "dismiss" else None
            reason = _verified_reason(
                snap0,
                cur_snap,
                verb,
                str(npc.get("name") or ""),
                npc_index=active_npc.get("index"),
                entities_after=ent_after,
            )
            if reason:
                sel_tick = int(((cur_snap.get("last_selection") or {}).get("tick")) or (snap0.get("tick") or 0))
                if reason == "last_selection" and _cant_reach_in_chat(cur_snap, sel_tick):
                    return {
                        "ok": False,
                        "attempts": attempt,
                        "npc_index": npc.get("index"),
                        "npc_name": npc.get("name"),
                        "lead_applied": lead_used,
                        "aim_px": last_aim,
                        "verified_by": None,
                        "dry_run": False,
                        "error": "unreachable_npc",
                        "reason": "cant_reach_chat",
                    }
                # For Bank verb when live RPC reports bank.open=False, wait through walk/settle
                # so we either confirm bank_open or catch "I can't reach that!" instead of lying ok=True.
                if (
                    wv_low == "bank"
                    and reason == "last_selection"
                    and isinstance(cur_snap.get("bank"), dict)
                    and not cur_snap["bank"].get("open")
                ):
                    cur_pt = _player_tile_from_snap(cur_snap)
                    cur_p = cur_snap.get("player") if isinstance(cur_snap.get("player"), dict) else {}
                    dest_rem = cur_p.get("dest_remaining")
                    is_moving_now = (
                        (cur_pt is not None and last_pt is not None and cur_pt != last_pt)
                        or (isinstance(dest_rem, (int, float)) and dest_rem > 0)
                    )
                    if cur_pt is not None:
                        last_pt = cur_pt
                    if is_moving_now:
                        deadline = min(hard_deadline, max(deadline, clock_fn() + 1.20))
                    sleep_fn(0.05)
                    continue
                # For Talk-to (walk_settle_dlg, CRN-verified): while walking or before 2 clean stationary
                # game ticks settle, keep waiting so we return dialogue_open OR catch "I can't reach that!"
                # instead of returning a false ok=True on a closed door/wall, while preserving 0% false fails
                # on rare chat-only Talk-to NPCs once 2 stationary ticks pass cleanly.
                if (
                    wv_low == "talk-to"
                    and reason == "last_selection"
                    and isinstance(cur_snap.get("dialogue"), dict)
                    and not cur_snap["dialogue"].get("open")
                    and isinstance(cur_snap.get("tick"), int)
                ):
                    cur_pt = _player_tile_from_snap(cur_snap)
                    cur_p = cur_snap.get("player") if isinstance(cur_snap.get("player"), dict) else {}
                    dest_rem = cur_p.get("dest_remaining")
                    is_moving_now = (
                        (cur_pt is not None and last_pt is not None and cur_pt != last_pt)
                        or (isinstance(dest_rem, (int, float)) and dest_rem > 0)
                    )
                    cur_t = int(cur_snap["tick"])
                    if cur_pt is not None:
                        last_pt = cur_pt
                    if is_moving_now:
                        talk_stationary_ticks = 0
                        talk_last_tick = cur_t
                        deadline = min(hard_deadline, max(deadline, clock_fn() + 1.20))
                        sleep_fn(0.05)
                        continue
                    if talk_last_tick is None or cur_t != talk_last_tick:
                        talk_stationary_ticks += 1
                        talk_last_tick = cur_t
                    if talk_stationary_ticks < 2:
                        sleep_fn(0.05)
                        continue
                out = {"ok": True, "attempts": attempt, "npc_index": npc.get("index"), "npc_name": npc.get("name"), "lead_applied": lead_used, "aim_px": last_aim, "verified_by": reason, "dry_run": False}
                dlg = compact_dialogue_if_open(cur_snap)
                if dlg is not None:
                    out["dialogue"] = dlg
                return out
            cur_tick0 = int(snap0.get("tick") or 0)
            if _cant_reach_in_chat(cur_snap, cur_tick0):
                return {
                    "ok": False,
                    "attempts": attempt,
                    "npc_index": npc.get("index"),
                    "npc_name": npc.get("name"),
                    "lead_applied": lead_used,
                    "aim_px": last_aim,
                    "verified_by": None,
                    "dry_run": False,
                    "error": "unreachable_npc",
                    "reason": "cant_reach_chat",
                }
            # P2+ walk-in-progress retry suppression: extend deadline ONLY while actively moving;
            # genuine miss or 2-tick stall still aborts cleanly at 1.20s!
            cur_pt = _player_tile_from_snap(cur_snap)
            cur_p = cur_snap.get("player") if isinstance(cur_snap.get("player"), dict) else {}
            dest_rem = cur_p.get("dest_remaining")
            is_moving_now = (
                (cur_pt is not None and last_pt is not None and cur_pt != last_pt)
                or (isinstance(dest_rem, (int, float)) and dest_rem > 0)
            )
            if cur_pt is not None:
                last_pt = cur_pt
            if is_moving_now:
                deadline = min(hard_deadline, max(deadline, clock_fn() + 1.20))
            sleep_fn(0.05)
    return {"ok": False, "attempts": max_tries, "npc_index": (last_npc or {}).get("index"), "npc_name": (last_npc or {}).get("name") or name, "lead_applied": lead_used, "aim_px": last_aim, "verified_by": None, "dry_run": dry_run, "error": "verification_timeout"}

def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Tier-0 live-tracked moving NPC clicker (M4c)")
    ap.add_argument("--name", default=None); ap.add_argument("--verb", required=True)
    ap.add_argument("--index", type=int, default=None); ap.add_argument("--radius", type=int, default=16)
    ap.add_argument("--max-dist", type=float, default=None, help="Maximum tile distance for target selection")
    ap.add_argument("--allow-index-fallback", action="store_true", help="Opt-in fallback to same-name NPC if explicit --index is unavailable")
    ap.add_argument("--max-tries", type=int, default=3); ap.add_argument("--lead-ms", type=float, default=195.0)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--no-edge-center", action="store_true", help="Do not center NPCs outside the safe viewport margin")
    ap.add_argument("--no-auto-open", action="store_false", dest="auto_open", default=True)
    a = ap.parse_args(argv)
    if not a.name and a.index is None: ap.error("Provide --name or --index")
    res = click_npc(name=a.name, verb=a.verb, index=a.index, radius=a.radius, max_tries=a.max_tries, lead_ms=a.lead_ms, dry_run=a.dry_run, auto_open=a.auto_open, no_edge_center=a.no_edge_center, max_dist=a.max_dist, allow_index_fallback=a.allow_index_fallback)
    print(json.dumps(res)); return 0

if __name__ == "__main__": raise SystemExit(main())
