"""Small, injectable Policy-C door guard shared by target clickers."""
from __future__ import annotations

import math
import os
import re
import sys
import time
from pathlib import Path
from typing import Any, Callable, Mapping

_DEFAULT_OSRS_TERM = Path.home() / "osrs-terminal/bin/osrs-term"


def _ensure_osrs_terminal_src() -> None:
    """Add `osrs-terminal/src` to `sys.path` (mirrors `fast_step._ensure_osrs_terminal_src`)."""
    candidates: list[Path] = []
    env_bin = os.environ.get("OSRS_TERMINAL_BIN")
    if env_bin:
        candidates.append(Path(env_bin).expanduser().resolve().parent.parent / "src")
    candidates.extend([
        _DEFAULT_OSRS_TERM.resolve().parent.parent / "src",
        Path(__file__).resolve().parents[1].parent / "osrs-terminal" / "src",
        Path.home() / "Developer/osrs-terminal/src",
    ])
    for src in candidates:
        if src.is_dir():
            s = str(src)
            if s not in sys.path:
                sys.path.insert(0, s)
            return

try:
    from .tick_clock import TickClock
except ImportError:  # pragma: no cover - direct script / PYTHONPATH=tools
    from tick_clock import TickClock  # type: ignore[no-redef]

_DOOR_RE = re.compile(r"\b(door|gate|portal|fence|stile)\b", re.I)
_LOCKED_RE = re.compile(r"(locked|can't open|cannot open|won't budge|need a key)", re.I)
_CANT_REACH_RE = re.compile(r"(can't reach|cannot reach)", re.I)


def _pick_best_door(candidates: list[Mapping[str, Any]]) -> Mapping[str, Any] | None:
    """Prefer reachable exterior doors (`reachable != False`) over interior doors behind walls."""
    openable = [d for d in candidates if is_openable_door(d)]
    if not openable:
        return None
    for d in openable:
        if d.get("reachable") is not False:
            return d
    return openable[0]


def is_openable_door(obj: Any) -> bool:
    if not isinstance(obj, Mapping):
        return False
    actions = {str(a).strip().casefold() for a in (obj.get("actions") or []) if a}
    return "open" in actions and bool(_DOOR_RE.search(str(obj.get("name") or "")))


def _tile(value: Any) -> tuple[int, int, int] | None:
    if isinstance(value, (list, tuple)) and len(value) >= 2:
        return int(value[0]), int(value[1]), int(value[2]) if len(value) >= 3 else 0
    return None


def _chat(snapshot: Mapping[str, Any]) -> list[str]:
    out = []
    for item in snapshot.get("recent_chat") or []:
        out.append(str(item.get("text") or item.get("message") or "") if isinstance(item, Mapping) else str(item))
    return [s for s in out if s.strip()]


def clear_blocking_doors_to_tile(
    dest_tile: Any,
    *,
    max_doors: int = 2,
    next_hop: Callable[..., Mapping[str, Any]] | None = None,
    reader: Callable[[], Mapping[str, Any]] | None = None,
    click: Callable[[list[int], Mapping[str, Any]], Any] | None = None,
    walk: Callable[[Any], Any] | None = None,
    sleeper: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Open up to ``max_doors`` consecutive closed doors on the route.

    All side effects are injected, making the fast RPC decision path unit-testable.
    A missing/unknown planner is deliberately treated as clear: target clickers must
    never turn a counter into a false door failure.
    """
    dest = _tile(dest_tile)
    if dest is None:
        return {"ok": True, "status": "clear_or_counter", "doors_opened": 0}
    if next_hop is None:
        try:
            _ensure_osrs_terminal_src()
            from osrs_terminal.backend import LiveBackend
            backend = LiveBackend(mode="rpc", wikisync=False)
            next_hop = backend.next_hop
        except Exception:
            return {"ok": True, "status": "clear_or_counter", "doors_opened": 0}
    if reader is None:
        reader = lambda: {}

    opened: list[dict[str, Any]] = []
    pending_plan: dict[str, Any] | None = None
    for _ in range(max(0, int(max_doors)) + 1):
        if pending_plan is not None:
            plan, pending_plan = pending_plan, None
        else:
            try:
                plan = dict(next_hop(dest))
            except TypeError:
                plan = dict(next_hop(f"{dest[0]},{dest[1]},{dest[2]}"))
            except Exception:
                return {"ok": True, "status": "clear_or_counter", "doors_opened": len(opened), "doors": opened}
        status = str(plan.get("status") or "").casefold()
        if status != "obstacle":
            return {"ok": True, "status": "clear_or_counter", "doors_opened": len(opened), "doors": opened}
        obstacle = plan.get("obstacle") if isinstance(plan.get("obstacle"), Mapping) else {}
        candidates = [obstacle] + [d for d in (plan.get("blocking_doors") or []) if isinstance(d, Mapping)]
        door = _pick_best_door(candidates)
        if door is None:
            return {"ok": True, "status": "clear_or_counter", "doors_opened": len(opened), "doors": opened}
        if len(opened) >= max(0, int(max_doors)):
            return {"ok": True, "status": "door_limit", "doors_opened": len(opened), "doors": opened}

        box = door.get("clickbox") or door.get("click_box")
        in_view = door.get("in_viewport", box is not None)
        if (not in_view or box is None) and plan.get("waypoint") is not None and walk is not None and not dry_run:
            walk(plan["waypoint"])
            sleeper(0.05)
            plan = dict(next_hop(dest))
            obstacle = plan.get("obstacle") if isinstance(plan.get("obstacle"), Mapping) else {}
            candidates = [obstacle] + [d for d in (plan.get("blocking_doors") or []) if isinstance(d, Mapping)]
            door = _pick_best_door(candidates)
            if door is None:
                return {"ok": True, "status": "clear_or_counter", "doors_opened": len(opened), "doors": opened}
            box = door.get("clickbox") or door.get("click_box")
        if not isinstance(box, (list, tuple)) or len(box) < 4:
            # Door is off-viewport / has no live box — do not falsely abort the target click!
            return {"ok": True, "status": "clear_or_counter", "doors_opened": len(opened), "doors": opened}

        before = dict(reader())
        door_tile = _tile(door.get("tile"))
        if not dry_run and click is not None:
            click([int(v) for v in box[:4]], before)
            if sleeper is time.sleep:
                # Tick-gated wait: walk-to-door distance sets tick count, early-exit on clear/lock.
                _tick_clock = TickClock()
                _tick_clock.observe(before, now=clock())
                _player_tile = _tile((before.get("player") or {}).get("tile") if isinstance(before.get("player"), Mapping) else None)
                _dist = max(abs(door_tile[0] - _player_tile[0]), abs(door_tile[1] - _player_tile[1])) if (door_tile and _player_tile) else 2

                def _door_cleared_or_locked(snap_mid: Any) -> bool:
                    if bool(((snap_mid.get("dialogue") or {}) if isinstance(snap_mid, Mapping) else {}).get("open")):
                        return True
                    try:
                        if any(_LOCKED_RE.search(text) for text in _chat(snap_mid)):  # type: ignore[arg-type]
                            return True
                    except Exception:
                        pass
                    try:
                        mid_plan = dict(next_hop(dest))  # type: ignore[arg-type]
                        mid_obs = mid_plan.get("obstacle") if isinstance(mid_plan.get("obstacle"), Mapping) else {}
                        if str(mid_plan.get("status") or "").casefold() != "obstacle" or _tile(mid_obs.get("tile")) != door_tile:
                            return True
                    except Exception:
                        return True
                    return False

                _tick_clock.wait_ticks(
                    reader,
                    max(1, math.ceil(_dist / 2) + 1),
                    offset_ms=35.0,
                    max_wait_s=3.0,
                    sleeper=sleeper,
                    clock=clock,
                    predicate=_door_cleared_or_locked,
                )
            else:
                sleeper(0.08)
        after = dict(reader())
        chat = _chat(after)
        dialogue_open = bool((after.get("dialogue") or {}).get("open"))
        if dialogue_open or any(_LOCKED_RE.search(text) for text in chat):
            return {"ok": False, "status": "door_locked_or_dialogue", "door": dict(door), "chat": chat, "dialogue_open": dialogue_open}
        if any(_CANT_REACH_RE.search(text) for text in chat):
            return {"ok": False, "status": "door_unreachable", "door": dict(door), "chat": chat, "dialogue_open": False}
        opened.append(dict(door))
        try:
            replan = dict(next_hop(dest))
        except Exception:
            return {"ok": True, "status": "clear_or_counter", "doors_opened": len(opened), "doors": opened}
        re_obs = replan.get("obstacle") if isinstance(replan.get("obstacle"), Mapping) else {}
        same_tile = door_tile is not None and _tile(re_obs.get("tile")) == door_tile
        same_id = door.get("id") is not None and re_obs.get("id") == door.get("id")
        if same_tile or same_id:
            return {
                "ok": False, "status": "door_locked_or_dialogue", "door": dict(door),
                "chat": _chat(after), "dialogue_open": bool((after.get("dialogue") or {}).get("open")),
            }
        pending_plan = replan
    return {"ok": True, "status": "clear_or_counter", "doors_opened": len(opened), "doors": opened}
