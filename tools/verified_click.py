#!/usr/bin/env python3
"""Atomic Verified-Click Primitive for OSRS Player Harnesses.

Copyright 2026 FreeRuneScape Contributors
SPDX-License-Identifier: Apache-2.0

Bundles:
  1. Read-only PersistentLoopbackRpcReader freshness + window/geometry precheck (~12ms HTTP)
  2. Canvas-box -> cua-driver 0.64.1 zero-screenshot pixel dispatch (or lazy Peekaboo fallback)
  3. Immediate deterministic RPC polling for expected ``--until`` predicate(s)
  4. Compact token-efficient ``before_after_diff`` + optional Tier-1 ``DecisionJudge``
     recovery ONLY when deterministic verification fails/times out.

Zero external dependencies (Python 3.12+ stdlib only).
"""

from __future__ import annotations

import argparse
import http.client
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

_TOOLS_DIR = Path(__file__).resolve().parent
if str(_TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(_TOOLS_DIR))

try:
    from .decision_judge import DEFAULT_CALIBRATION_LOG, DecisionJudge
    from . import cua_backend, rs_pointer
    from .tick_clock import TickClock
except ImportError:  # pragma: no cover - direct script execution
    from decision_judge import DEFAULT_CALIBRATION_LOG, DecisionJudge  # type: ignore[no-redef]
    import cua_backend  # type: ignore[no-redef]
    from tick_clock import TickClock  # type: ignore[no-redef]
    try:
        import rs_pointer  # type: ignore[no-redef]
    except ImportError:
        rs_pointer = None  # type: ignore[assignment]

DEFAULT_OSRS_TERM = Path.home() / "osrs-terminal/bin/osrs-term"
DEFAULT_RPC_DISCOVERY_PATHS: Tuple[Path, ...] = (
    Path.home() / "Library/Application Support/FreeRunescape/RuneLite Development/.runelite/osrs-terminal-rpc.json",
    Path.home() / ".runelite/osrs-terminal-rpc.json",
)
MAX_STALE_MS = 2000


def build_cua_run_steps(
    targets: Sequence[ClickTarget],
    window_meta: Mapping[str, Any],
    *,
    pid: int,
    window_id: int,
    extra_steps: Optional[Sequence[Mapping[str, Any]]] = None,
    frame: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    """Build a clean-room ``cua-driver`` 0.64.1 ``run_steps`` batch payload from RPC canvas boxes."""
    win_bounds = window_meta.get("window_bounds") or [0, 0, 765, 503]
    ox, oy = window_meta.get("canvas_origin_in_window") or window_meta.get("origin") or (0, 0)
    win_left, win_top, win_w, win_h = [int(v) for v in win_bounds[:4]]

    steps: List[Dict[str, Any]] = []
    for tgt in targets:
        if tgt.canvas_box is not None:
            if frame is not None and frame.get("screenshot_width") and frame.get("screenshot_height"):
                gx, gy = cua_backend.canvas_box_to_cua_xy(list(tgt.canvas_box), dict(window_meta), dict(frame))
            else:
                x, y, w, h = tgt.canvas_box
                lx = round(ox + x + w / 2.0)
                ly = round(oy + y + h / 2.0)
                if not (0 <= lx < win_w and 0 <= ly < win_h):
                    raise ValueError(f"Logical target ({lx},{ly}) outside window {win_w}x{win_h}")
                gx, gy = win_left + lx, win_top + ly
        elif tgt.pixel_xy is not None:
            gx, gy = tgt.pixel_xy
        else:
            raise ValueError("ClickTarget requires canvas_box or pixel_xy")
        action = "right_click" if tgt.button == "right" else ("double_click" if tgt.button == "double" else "click")
        steps.append({"action": action, "x": gx, "y": gy, "label": tgt.label or action})

    if extra_steps:
        for st in extra_steps:
            steps.append(dict(st))

    return {
        "schema": "cua_driver.run_steps.v1",
        "pid": int(pid),
        "window_id": int(window_id),
        "steps": steps,
    }


class PersistentLoopbackRpcReader:
    """Persistent HTTP keep-alive reader for ``osrs-terminal`` loopback RPC (~12ms vs 146ms CLI).

    Strictly read-only ``GET`` against ``127.0.0.1`` using the local discovery file; never logs,
    prints, or returns the bearer token.
    """

    def __init__(
        self,
        *,
        discovery_path: Optional[Path] = None,
        include_ge: bool = False,
        include_bank: bool = False,
        timeout_s: float = 0.6,
        osrs_term_fallback: Optional[Path] = None,
    ) -> None:
        self.discovery_paths: Tuple[Path, ...] = (discovery_path,) if discovery_path else DEFAULT_RPC_DISCOVERY_PATHS
        self.include_ge = include_ge
        self.include_bank = include_bank
        self.timeout_s = timeout_s
        self.osrs_term_fallback = osrs_term_fallback or Path(os.environ.get("OSRS_TERMINAL_BIN", str(DEFAULT_OSRS_TERM)))
        self._conn: Optional[http.client.HTTPConnection] = None
        self._host: Optional[str] = None
        self._port: Optional[int] = None
        self._token: Optional[str] = None

    def _ensure_conn(self) -> bool:
        if self._conn is not None and self._host and self._port:
            return True
        chosen = next((p for p in self.discovery_paths if p.is_file()), None)
        if chosen is None:
            return False
        try:
            meta = json.loads(chosen.read_text(encoding="utf-8"))
            host = str(meta.get("host") or "127.0.0.1")
            if host not in ("127.0.0.1", "localhost", "::1"):
                return False
            port = int(meta["port"])
            token = str(meta.get("token") or "")
            self._host, self._port, self._token = host, port, token
            self._conn = http.client.HTTPConnection(host, port, timeout=self.timeout_s)
            return True
        except (OSError, ValueError, KeyError):
            return False

    def _get_json(self, path: str) -> Dict[str, Any]:
        assert self._conn is not None
        headers = {"Accept": "application/json", "Origin": f"http://{self._host}:{self._port}"}
        if self._token:
            headers["Authorization"] = f"Bearer {self._token}"
        self._conn.request("GET", path, headers=headers)
        resp = self._conn.getresponse()
        raw = resp.read()
        if resp.status != 200:
            raise OSError(f"RPC GET {path} failed with HTTP {resp.status}")
        return json.loads(raw.decode("utf-8"))

    def __call__(self) -> Dict[str, Any]:
        if self._ensure_conn():
            try:
                snap = self._get_json("/v1/snapshot")
                if isinstance(snap.get("ts_ms"), int) and "stale_ms" not in snap:
                    snap["stale_ms"] = max(0, time.time_ns() // 1_000_000 - snap["ts_ms"])
                if self.include_ge:
                    snap["ge"] = self._get_json("/v1/ge")
                if self.include_bank:
                    snap["bank"] = self._get_json("/v1/bank")
                return snap
            except (OSError, ValueError, http.client.HTTPException):
                self.close()
        return _default_rpc_reader(self.osrs_term_fallback, include_ge=self.include_ge, include_bank=self.include_bank)

    def close(self) -> None:
        if self._conn is not None:
            try:
                self._conn.close()
            except OSError:
                pass
            self._conn = None


@dataclass(frozen=True)
class ClickTarget:
    """Resolved click geometry in canvas coordinates or direct window pixels."""

    button: str = "left"  # "left" | "right" | "double"
    canvas_box: Optional[Tuple[int, int, int, int]] = None  # (x, y, w, h)
    pixel_xy: Optional[Tuple[int, int]] = None
    label: str = ""


def project_canvas_box_to_pixels(
    canvas_box: Tuple[int, int, int, int],
    window_meta: Mapping[str, Any],
    receipt_geometry: Mapping[str, Any],
) -> Tuple[int, int]:
    """Convert an RPC canvas widget box ``(x, y, w, h)`` to window image pixels."""
    (left, top), (width, height) = receipt_geometry["logical_bounds"]
    win_bounds = window_meta.get("window_bounds")
    if win_bounds is not None and [left, top, width, height] != list(win_bounds):
        raise ValueError(f"Window moved during capture: receipt={[left, top, width, height]} rpc={win_bounds}")
    ox, oy = window_meta.get("canvas_origin_in_window") or window_meta.get("origin") or (0, 0)
    pixels = receipt_geometry["image_size_pixels"]
    x, y, w, h = canvas_box
    cx = ox + x + w / 2.0
    cy = oy + y + h / 2.0
    px = round(cx * pixels["width"] / width)
    py = round(cy * pixels["height"] / height)
    if not (0 <= px < pixels["width"] and 0 <= py < pixels["height"]):
        raise ValueError(f"Projected pixel ({px}, {py}) outside image {pixels['width']}x{pixels['height']}")
    return px, py


def _prompt_open(snap: Mapping[str, Any]) -> bool:
    for container in (snap, snap.get("ge") or {}, snap.get("bank") or {}):
        if isinstance(container, Mapping):
            ip = container.get("input_prompt")
            if isinstance(ip, Mapping) and (ip.get("open") or ip.get("title") or ip.get("text")):
                return True
            if isinstance(ip, str) and ip.strip():
                return True
    return False


def _ge_signature(snap: Mapping[str, Any]) -> Tuple[Any, ...]:
    ge = snap.get("ge") if isinstance(snap.get("ge"), Mapping) else {}
    setup = ge.get("setup") if isinstance(ge.get("setup"), Mapping) else {}
    slots = ge.get("slots") if isinstance(ge.get("slots"), list) else []
    slot_sig = tuple(
        (s.get("slot"), s.get("state"), s.get("item_id"), s.get("qty_sold"), s.get("price"))
        for s in slots
        if isinstance(s, Mapping)
    )
    setup_sig = (
        setup.get("active"),
        setup.get("offer_type"),
        setup.get("selected_item_id"),
        setup.get("offer_qty"),
        setup.get("offer_price"),
    )
    return (bool(ge.get("open")), ge.get("mode"), setup_sig, slot_sig)


def _inv_signature(snap: Mapping[str, Any]) -> Tuple[Tuple[Any, Any], ...]:
    inv = snap.get("inventory") if isinstance(snap.get("inventory"), list) else []
    return tuple((it.get("id"), it.get("qty", 1)) for it in inv if isinstance(it, Mapping))


VALID_PREDICATES: Tuple[str, ...] = (
    "prompt_open",
    "prompt_closed",
    "ge_open",
    "ge_closed",
    "ge_draft_changed",
    "ge_slot_changed",
    "ge_filled",
    "bank_open",
    "bank_closed",
    "menu_open",
    "menu_closed",
    "dialogue_open",
    "dialogue_advance",
    "selection",
    "tile_moved",
    "plane_changed",
    "inv_delta",
    "tick_advance",
    "any_ui_delta",
    "moving",
    "idle",
    "chat=<substr>",
)
_EXACT_PREDICATES = frozenset(p for p in VALID_PREDICATES if "=" not in p)
PREDICATE_ALIASES: Dict[str, str] = {
    "player_tile_changed": "tile_moved",
}


def normalize_predicate(predicate: str) -> str:
    """Normalize and validate one predicate string before dispatching any input."""
    pred = str(predicate).strip()
    low = pred.lower()
    if low in PREDICATE_ALIASES:
        return PREDICATE_ALIASES[low]
    if low in _EXACT_PREDICATES:
        return low
    if low.startswith("chat=") and len(pred) > 5:
        return pred
    raise ValueError(
        f"Unsupported verification predicate: '{predicate}'. Valid predicates: {', '.join(VALID_PREDICATES)}"
    )


def validate_predicates(until_predicates: Sequence[str]) -> List[str]:
    """Validate all `--until` predicates upfront before touching RuneLite or dispatching clicks."""
    if not until_predicates:
        raise ValueError("At least one --until verification predicate is required.")
    return [normalize_predicate(p) for p in until_predicates]


def _player_tile(snap: Mapping[str, Any]) -> Optional[Tuple[int, int, int]]:
    p = snap.get("player") if isinstance(snap.get("player"), Mapping) else {}
    tile = p.get("tile")
    if isinstance(tile, (list, tuple)) and len(tile) >= 3 and all(isinstance(tile[i], int) for i in range(3)):
        return (int(tile[0]), int(tile[1]), int(tile[2]))
    if all(isinstance(p.get(k), int) for k in ("x", "y", "plane")):
        return (int(p["x"]), int(p["y"]), int(p["plane"]))
    return None


_PRAYER_DOSE_RE = re.compile(
    r"^(?:prayer potion|super restore|blighted super restore|sanfew serum)\(([1-4])\)$",
    re.IGNORECASE,
)
PRAYER_SECONDS_PER_POINT = 3.8


def count_prayer_doses(snap: Mapping[str, Any]) -> int:
    """Count total unnoted Prayer/Super restore doses ((1)..(4)) in snap['inventory']."""
    inv = snap.get("inventory")
    if not isinstance(inv, list):
        return 0
    total = 0
    for item in inv:
        if not isinstance(item, Mapping) or item.get("noted") is True:
            continue
        name = str(item.get("name") or "").strip()
        m = _PRAYER_DOSE_RE.match(name)
        if not m:
            continue
        doses = int(m.group(1))
        qty = item.get("qty", 1)
        total += doses * (int(qty) if isinstance(qty, int) and qty > 0 else 1)
    return total


def extract_vitals_alert(
    snap: Mapping[str, Any],
    *,
    pray_warn: int = 18,
    pray_alert: int = 15,
    hp_alert: int = 7,
    pray_telemetry_warn: int = 24,
) -> Optional[Dict[str, Any]]:
    """Return a compact vitals warning dict when in combat, prayer <= 24, or HP is low."""
    player = snap.get("player") if isinstance(snap.get("player"), Mapping) else {}
    combat = snap.get("combat") if isinstance(snap.get("combat"), Mapping) else {}
    hp = player.get("hp")
    max_hp = player.get("max_hp")
    prayer = player.get("prayer")
    max_prayer = player.get("max_prayer")
    in_combat = bool(combat.get("in_combat") or player.get("in_combat"))
    raw_attackers = combat.get("attackers") if isinstance(combat.get("attackers"), list) else []
    if raw_attackers:
        in_combat = True

    hp_warn_thresh = max(4, max_hp - 3) if isinstance(max_hp, int) and max_hp > 0 else hp_alert
    hp_low_warn = isinstance(hp, int) and hp <= hp_warn_thresh
    pray_low_warn = isinstance(prayer, int) and prayer <= pray_warn
    pray_telem_warn = isinstance(prayer, int) and prayer <= pray_telemetry_warn
    if not (in_combat or pray_low_warn or pray_telem_warn or hp_low_warn):
        return None

    doses = count_prayer_doses(snap)
    secs = round(prayer * PRAYER_SECONDS_PER_POINT) if isinstance(prayer, int) else None
    tile = _player_tile(snap)
    player_y = tile[1] if tile is not None else None

    alerts: List[str] = []
    if (
        doses == 0
        and isinstance(prayer, int)
        and prayer <= 20
        and (in_combat or (player_y is not None and player_y >= 6400))
    ):
        alerts.append(f"CRITICAL_0_DOSES_{secs}S_PRAYER_LEFT_FINISH_OR_TELEPORT_NOW")
    eff_hp_alert = min(hp_alert, max(4, max_hp - 2)) if isinstance(max_hp, int) and max_hp > 0 else hp_alert
    if isinstance(hp, int) and hp <= eff_hp_alert:
        alerts.append("LOW_HP_EAT_NOW")
    if isinstance(prayer, int) and prayer <= pray_alert:
        alerts.append("LOW_PRAYER_DRINK_POTION_NOW")
    elif in_combat and pray_low_warn:
        alerts.append("PRAYER_LOW_IN_COMBAT")

    attackers: List[str] = []
    for atk in raw_attackers[:4]:
        if isinstance(atk, Mapping):
            name = str(atk.get("name") or "NPC")
            lvl = atk.get("combat_level")
            attackers.append(f"{name} (lvl {lvl})" if lvl else name)
        else:
            attackers.append(str(atk))

    vitals: Dict[str, Any] = {
        "hp": hp,
        "max_hp": max_hp,
        "prayer": prayer,
        "max_prayer": max_prayer,
        "in_combat": in_combat,
        "attackers": attackers,
        "alert": " | ".join(alerts) if alerts else ("IN_COMBAT" if in_combat else None),
    }
    if in_combat or pray_telem_warn:
        vitals["prayer_doses_remaining"] = doses
        vitals["prayer_seconds_left"] = secs
    return vitals


def evaluate_predicate(predicate: str, before: Mapping[str, Any], after: Mapping[str, Any]) -> bool:
    """Evaluate a deterministic OSRS post-click verification predicate."""
    pred = normalize_predicate(predicate)
    low = pred.lower()

    ge_b = before.get("ge") if isinstance(before.get("ge"), Mapping) else {}
    ge_a = after.get("ge") if isinstance(after.get("ge"), Mapping) else {}
    bank_b = before.get("bank") if isinstance(before.get("bank"), Mapping) else {}
    bank_a = after.get("bank") if isinstance(after.get("bank"), Mapping) else {}
    menu_b = before.get("menu") if isinstance(before.get("menu"), Mapping) else {}
    menu_a = after.get("menu") if isinstance(after.get("menu"), Mapping) else {}
    dlg_b = before.get("dialogue") if isinstance(before.get("dialogue"), Mapping) else {}
    dlg_a = after.get("dialogue") if isinstance(after.get("dialogue"), Mapping) else {}
    pl_a = after.get("player") if isinstance(after.get("player"), Mapping) else {}

    if low == "prompt_open":
        return _prompt_open(after)
    if low == "prompt_closed":
        return not _prompt_open(after)
    if low == "ge_open":
        return bool(ge_a.get("open"))
    if low == "ge_closed":
        return not bool(ge_a.get("open"))
    if low == "ge_draft_changed":
        return _ge_signature(before)[1:3] != _ge_signature(after)[1:3]
    if low == "ge_slot_changed":
        return _ge_signature(before)[3] != _ge_signature(after)[3]
    if low == "ge_filled":
        b_sold = sum(int(s.get("qty_sold", 0)) for s in (ge_b.get("slots") or []) if isinstance(s, Mapping))
        a_sold = sum(int(s.get("qty_sold", 0)) for s in (ge_a.get("slots") or []) if isinstance(s, Mapping))
        has_bought = any(s.get("state") in ("BOUGHT", "SOLD") for s in (ge_a.get("slots") or []) if isinstance(s, Mapping))
        return a_sold > b_sold or (has_bought and _ge_signature(before)[3] != _ge_signature(after)[3])
    if low == "bank_open":
        return bool(bank_a.get("open"))
    if low == "bank_closed":
        return not bool(bank_a.get("open"))
    if low == "menu_open":
        if not bool(menu_a.get("open")):
            return False
        if bool(menu_b.get("open")) and (
            menu_a.get("entries") is not None or menu_a.get("box") is not None
        ):
            return menu_a != menu_b
        return True
    if low == "menu_closed":
        return not bool(menu_a.get("open"))
    if low == "dialogue_open":
        return bool(dlg_a.get("open"))
    if low == "dialogue_advance":
        return (
            bool(dlg_a.get("open")) != bool(dlg_b.get("open"))
            or dlg_a.get("dialogue_hash") != dlg_b.get("dialogue_hash")
            or dlg_a.get("kind") != dlg_b.get("kind")
            or dlg_a.get("text") != dlg_b.get("text")
        )
    if low == "selection":
        return after.get("last_selection") != before.get("last_selection") and after.get("last_selection") is not None
    if low == "tile_moved":
        tb, ta = _player_tile(before), _player_tile(after)
        return tb is not None and ta is not None and tb != ta
    if low == "plane_changed":
        tb, ta = _player_tile(before), _player_tile(after)
        return tb is not None and ta is not None and tb[2] != ta[2]
    if low == "moving":
        tb, ta = _player_tile(before), _player_tile(after)
        dest_rem = pl_a.get("dest_remaining")
        anim = pl_a.get("animation")
        return (
            (tb is not None and ta is not None and tb != ta)
            or (isinstance(dest_rem, (int, float)) and dest_rem > 0)
            or (isinstance(anim, int) and anim != -1)
        )
    if low == "idle":
        return pl_a.get("is_idle") is True
    if low == "inv_delta":
        return _inv_signature(before) != _inv_signature(after)
    if low == "tick_advance":
        return int(after.get("tick", -1)) > int(before.get("tick", -1))
    if low == "any_ui_delta":
        return (
            _prompt_open(before) != _prompt_open(after)
            or _ge_signature(before) != _ge_signature(after)
            or bool(bank_b.get("open")) != bool(bank_a.get("open"))
            or bool(menu_b.get("open")) != bool(menu_a.get("open"))
            or dlg_b.get("dialogue_hash") != dlg_a.get("dialogue_hash")
            or after.get("last_selection") != before.get("last_selection")
        )
    if low.startswith("chat="):
        needle = pred[5:].casefold()
        b_chat = before.get("recent_chat") or []
        a_chat = after.get("recent_chat") or []
        new_lines = a_chat[len(b_chat):] if len(a_chat) >= len(b_chat) else a_chat
        return any(needle in str(line).casefold() for line in new_lines)
    raise ValueError(f"Unsupported verification predicate: '{predicate}'")


def summarize_delta(before: Mapping[str, Any], after: Mapping[str, Any]) -> Dict[str, Any]:
    """Produce a compact (<500 token) before/after RPC delta for Tier-1 Judge or Frontier recovery."""
    b_chat = before.get("recent_chat") or []
    a_chat = after.get("recent_chat") or []
    new_chat = a_chat[len(b_chat):] if len(a_chat) >= len(b_chat) else a_chat[-3:]
    ge_a = after.get("ge") if isinstance(after.get("ge"), Mapping) else {}
    bank_a = after.get("bank") if isinstance(after.get("bank"), Mapping) else {}
    menu_a = after.get("menu") if isinstance(after.get("menu"), Mapping) else {}
    dlg_a = after.get("dialogue") if isinstance(after.get("dialogue"), Mapping) else {}

    changed_fields: List[str] = []
    if _prompt_open(before) != _prompt_open(after):
        changed_fields.append("input_prompt")
    if _ge_signature(before) != _ge_signature(after):
        changed_fields.append("ge")
    if bool((before.get("bank") or {}).get("open")) != bool(bank_a.get("open")):
        changed_fields.append("bank")
    if bool((before.get("menu") or {}).get("open")) != bool(menu_a.get("open")):
        changed_fields.append("menu")
    if (before.get("dialogue") or {}).get("dialogue_hash") != dlg_a.get("dialogue_hash"):
        changed_fields.append("dialogue")
    if _player_tile(before) != _player_tile(after):
        changed_fields.append("player_tile")
    if _inv_signature(before) != _inv_signature(after):
        changed_fields.append("inventory")
    if before.get("last_selection") != after.get("last_selection"):
        changed_fields.append("last_selection")

    return {
        "before_tick": before.get("tick"),
        "after_tick": after.get("tick"),
        "changed_fields": changed_fields,
        "state_changed": bool(changed_fields),
        "after_rpc": {
            "tick": after.get("tick"),
            "stale_ms": after.get("stale_ms"),
            "player_tile": _player_tile(after),
            "prompt_open": _prompt_open(after),
            "menu_open": bool(menu_a.get("open")),
            "ge_open": bool(ge_a.get("open")),
            "ge_mode": ge_a.get("mode"),
            "ge_setup": ge_a.get("setup"),
            "bank_open": bool(bank_a.get("open")),
            "dialogue_open": bool(dlg_a.get("open")),
            "dialogue_kind": dlg_a.get("kind"),
            "last_selection": after.get("last_selection"),
            "recent_chat_new": list(new_chat)[-3:],
        },
    }


def _default_rpc_reader(osrs_term: Path, include_ge: bool = False, include_bank: bool = False) -> Dict[str, Any]:
    """Strictly read-only RPC state fetch via osrs-term CLI fallback."""
    def _run_json(subcmd: str) -> Dict[str, Any]:
        out = subprocess.check_output(
            [str(osrs_term), subcmd, "--mode", "rpc", "--no-wikisync", "--json"],
            text=True,
            timeout=3.0,
        )
        return json.loads(out)

    status = _run_json("status")
    snap = dict(status.get("snapshot") or status)
    if include_ge:
        snap["ge"] = _run_json("ge")
    if include_bank:
        snap["bank"] = _run_json("bank")
    return snap


def _cua_unavailable_reason() -> str:
    if cua_backend.no_focus_peekaboo_requested():
        return "no_focus_peekaboo_requested"
    avail, reason = cua_backend.availability_detail()
    return reason or ("cua_unavailable" if not avail else "unknown")


def cua_dispatcher(target: ClickTarget, before: Mapping[str, Any]) -> Dict[str, Any]:
    """Dispatch via cua-driver 0.64.1 (`session="osrs-player"`) with graceful Peekaboo fallback."""
    cua_reason: Optional[str] = None
    if not cua_backend.no_focus_peekaboo_requested() and cua_backend.is_available():
        try:
            frame = cua_backend.resolve_runelite_window(dict(before))
        except (ValueError, RuntimeError, OSError, subprocess.SubprocessError) as exc:
            cua_reason = f"cua_window_error:{str(exc)[:180]}"
            frame = None

        if frame is not None:
            win_meta = before.get("window") if isinstance(before.get("window"), Mapping) else {}
            if target.canvas_box is not None:
                px, py = cua_backend.canvas_box_to_cua_xy(list(target.canvas_box), dict(win_meta), frame)
            elif target.pixel_xy is not None:
                px, py = cua_backend.window_px_to_cua_xy(target.pixel_xy[0], target.pixel_xy[1], frame)
            else:
                raise ValueError("ClickTarget requires canvas_box or pixel_xy")
            try:
                res = cua_backend.click(frame["pid"], frame["window_id"], px, py, button=target.button)
                return {
                    "backend": "cua",
                    "session": frame.get("session") or cua_backend._cua_session(),
                    "capture_id": frame.get("capture_id"),
                    "delivery_mode": cua_backend.default_delivery_mode(),
                    "image_point": [px, py],
                    "cua_effect": res.get("effect") or "dispatched",
                }
            except (ValueError, RuntimeError, OSError, subprocess.SubprocessError) as exc:
                cua_reason = f"cua_click_error:{str(exc)[:180]}"
    else:
        cua_reason = _cua_unavailable_reason()

    if cua_reason is None:
        cua_reason = "cua_unavailable"
    if rs_pointer is None:
        raise ValueError(f"Neither cua-driver ({cua_reason}) nor fallback pointer backend is available")
    pid, wid = rs_pointer.window("peekaboo")
    if target.canvas_box is not None:
        _, receipt = rs_pointer.observe(pid, wid, Path(tempfile.mkdtemp(prefix="rs-vc-")), backend="peekaboo")
        win_meta = before.get("window") if isinstance(before.get("window"), Mapping) else {}
        px, py = project_canvas_box_to_pixels(target.canvas_box, win_meta, receipt["geometry"])
    elif target.pixel_xy is not None:
        _, receipt = rs_pointer.observe(pid, wid, Path(tempfile.mkdtemp(prefix="rs-vc-")), backend="peekaboo")
        px, py = target.pixel_xy
    else:
        raise ValueError("ClickTarget requires canvas_box or pixel_xy")
    state = rs_pointer.dispatch(receipt, target.button, px, py)
    return {
        "backend": "peekaboo",
        "cua_unavailable_reason": cua_reason,
        "image_point": [px, py],
        "dispatch_state": state,
    }


def verified_click(
    target: ClickTarget,
    until_predicates: Sequence[str],
    *,
    goal: str = "",
    timeout_s: float = 2.5,
    poll_interval_s: float = 0.12,
    dry_run: bool = False,
    allow_stretched: bool = False,
    history: Optional[Sequence[Mapping[str, Any]]] = None,
    judge: Optional[DecisionJudge] = None,
    reader: Optional[Callable[[], Mapping[str, Any]]] = None,
    dispatcher: Optional[Callable[[ClickTarget, Mapping[str, Any]], Mapping[str, Any]]] = None,
    clock: Callable[[], float] = time.monotonic,
    sleeper: Callable[[float], None] = time.sleep,
    tick_aware: Optional[bool] = None,
    tick_offset_ms: float = 35.0,
) -> Dict[str, Any]:
    """Execute one atomic precheck -> dispatch -> deterministic wait -> optional Tier-1 judge."""
    normalized_predicates = validate_predicates(until_predicates)

    t0 = clock()
    owned_reader: Optional[PersistentLoopbackRpcReader] = None
    if reader is None:
        osrs_term = Path(os.environ.get("OSRS_TERMINAL_BIN", str(DEFAULT_OSRS_TERM)))
        need_ge = any("ge" in p.lower() or "prompt" in p.lower() for p in normalized_predicates)
        need_bank = any("bank" in p.lower() or "prompt" in p.lower() for p in normalized_predicates)
        owned_reader = PersistentLoopbackRpcReader(
            include_ge=need_ge,
            include_bank=need_bank,
            osrs_term_fallback=osrs_term,
        )
        reader = owned_reader

    try:
        return _run_verified_click(
            target,
            normalized_predicates,
            t0=t0,
            goal=goal,
            timeout_s=timeout_s,
            poll_interval_s=poll_interval_s,
            dry_run=dry_run,
            allow_stretched=allow_stretched,
            history=history,
            judge=judge,
            reader=reader,
            dispatcher=dispatcher,
            clock=clock,
            sleeper=sleeper,
            tick_aware=tick_aware,
            tick_offset_ms=tick_offset_ms,
        )
    finally:
        if owned_reader is not None:
            owned_reader.close()


def _run_verified_click(
    target: ClickTarget,
    until_predicates: Sequence[str],
    *,
    t0: float,
    goal: str,
    timeout_s: float,
    poll_interval_s: float,
    dry_run: bool,
    allow_stretched: bool,
    history: Optional[Sequence[Mapping[str, Any]]],
    judge: Optional[DecisionJudge],
    reader: Callable[[], Mapping[str, Any]],
    dispatcher: Optional[Callable[[ClickTarget, Mapping[str, Any]], Mapping[str, Any]]],
    clock: Callable[[], float],
    sleeper: Callable[[float], None],
    tick_aware: Optional[bool] = None,
    tick_offset_ms: float = 35.0,
) -> Dict[str, Any]:

    t_rpc0 = clock()
    before = dict(reader())
    rpc_ms = round((clock() - t_rpc0) * 1000, 2)
    stale_ms = before.get("stale_ms")
    if not before.get("logged_in"):
        return {"status": "aborted_precheck", "reason": "not_logged_in", "rpc_latency_ms": rpc_ms, "elapsed_ms": round((clock() - t0) * 1000, 1)}
    if isinstance(stale_ms, (int, float)) and not (0 <= stale_ms <= MAX_STALE_MS):
        return {
            "status": "aborted_precheck",
            "reason": f"stale_rpc_{int(stale_ms)}ms",
            "rpc_latency_ms": rpc_ms,
            "elapsed_ms": round((clock() - t0) * 1000, 1),
        }
    win = before.get("window") if isinstance(before.get("window"), Mapping) else {}
    if not allow_stretched and win.get("stretched") is True:
        return {"status": "aborted_precheck", "reason": "window_stretched", "rpc_latency_ms": rpc_ms, "elapsed_ms": round((clock() - t0) * 1000, 1)}

    if dry_run:
        projected_xy = None
        frame_info: Dict[str, Any] = {}
        cua_avail = (not cua_backend.no_focus_peekaboo_requested()) and cua_backend.is_available()
        backend = "cua" if cua_avail else "peekaboo"
        cua_reason = None if cua_avail else _cua_unavailable_reason()
        if backend == "cua" and target.canvas_box is not None and isinstance(win, Mapping) and win.get("canvas_size"):
            frame_info = cua_backend.resolve_runelite_window(before)
            projected_xy = cua_backend.canvas_box_to_cua_xy(list(target.canvas_box), dict(win), frame_info)
        dry_out: Dict[str, Any] = {
            "status": "dry_run",
            "backend": backend,
            "session": frame_info.get("session") or (cua_backend._cua_session() if backend == "cua" else None),
            "capture_id": frame_info.get("capture_id"),
            "delivery_mode": cua_backend.default_delivery_mode() if backend == "cua" else "peekaboo",
            "before_tick": before.get("tick"),
            "player_tile": _player_tile(before),
            "rpc_latency_ms": rpc_ms,
            "projected_xy": projected_xy,
            "target": {
                "button": target.button,
                "canvas_box": list(target.canvas_box) if target.canvas_box else None,
                "pixel_xy": list(target.pixel_xy) if target.pixel_xy else None,
                "label": target.label,
            },
            "until": list(until_predicates),
            "elapsed_ms": round((clock() - t0) * 1000, 1),
        }
        if cua_reason:
            dry_out["cua_unavailable_reason"] = cua_reason
        vitals_before = extract_vitals_alert(before)
        if vitals_before is not None:
            dry_out["vitals"] = vitals_before
        return dry_out

    if dispatcher is None:
        raise ValueError("Non-dry-run execution requires a caller-injected dispatcher callback.")

    dispatch_receipt = dict(dispatcher(target, before))

    t_poll0 = clock()
    deadline = t_poll0 + max(0.05, float(timeout_s))
    after = before
    matched_pred: Optional[str] = None
    fail_fast_reason: Optional[str] = None
    _fast_fail_preds = frozenset({
        "menu_open", "dialogue_open", "dialogue_advance",
        "bank_open", "ge_open", "prompt_open", "any_ui_delta", "selection",
    })
    can_fast_fail = float(timeout_s) >= 2.0 and all(p.lower() in _fast_fail_preds for p in until_predicates)
    no_delta_polls = 0
    polls = 0
    _tick_clock = TickClock()
    _tick_clock.observe(before, now=clock())
    _before_tick = before.get("tick") if isinstance(before.get("tick"), int) else None
    _use_tick_aware = (_before_tick is not None) if tick_aware is None else bool(tick_aware)
    _pending_after: Optional[Dict[str, Any]] = None
    while True:
        if _pending_after is not None:
            after, _pending_after = _pending_after, None
        else:
            after = dict(reader())
        if _use_tick_aware:
            _tick_clock.observe(after, now=clock())
        polls += 1
        for pred in until_predicates:
            if evaluate_predicate(pred, before, after):
                matched_pred = pred
                break
        if matched_pred is not None or clock() >= deadline:
            break
        if can_fast_fail and (clock() - t_poll0) >= 0.70:
            cur_delta = summarize_delta(before, after)
            if (
                not cur_delta["state_changed"]
                and after.get("last_selection") == before.get("last_selection")
                and not evaluate_predicate("moving", before, after)
            ):
                no_delta_polls += 1
                if no_delta_polls >= 3:
                    fail_fast_reason = "no_state_delta_3polls"
                    break
            else:
                no_delta_polls = 0
        # Tick-aware pacing: verify right after tick increments + offset, else blind poll_interval.
        if _use_tick_aware and _before_tick is not None and isinstance(after.get("tick"), int) and after["tick"] > int(_before_tick):
            sleeper(float(tick_offset_ms) / 1000.0)
        elif _use_tick_aware and isinstance(after.get("tick"), int):
            _remaining = deadline - clock()
            if _remaining > 0:
                _start_tick = _tick_clock.last_tick
                _tick_clock.wait_next_tick(reader, offset_ms=float(tick_offset_ms), max_wait_s=min(_remaining, float(poll_interval_s)), sleeper=sleeper, clock=clock)
                if _tick_clock.last_snapshot is not None and isinstance(_tick_clock.last_snapshot, Mapping):
                    _pending_after = dict(_tick_clock.last_snapshot)  # type: ignore[arg-type]
            else:
                sleeper(poll_interval_s)
        else:
            sleeper(poll_interval_s)

    delta = summarize_delta(before, after)
    elapsed_ms = round((clock() - t0) * 1000, 1)
    vitals_after = extract_vitals_alert(after)

    if matched_pred is not None:
        ok_out: Dict[str, Any] = {
            "status": "verified",
            "matched_predicate": matched_pred,
            "polls": polls,
            "rpc_latency_ms": rpc_ms,
            "elapsed_ms": elapsed_ms,
            "dispatch": dispatch_receipt,
            "delta": delta,
            "judge_invoked": False,
        }
        if vitals_after is not None:
            ok_out["vitals"] = vitals_after
        return ok_out

    result: Dict[str, Any] = {
        "status": "unverified",
        "expected_predicates": list(until_predicates),
        "polls": polls,
        "rpc_latency_ms": rpc_ms,
        "elapsed_ms": elapsed_ms,
        "dispatch": dispatch_receipt,
        "delta": delta,
        "judge_invoked": False,
    }
    if fail_fast_reason is not None:
        result["reason"] = fail_fast_reason
    if vitals_after is not None:
        result["vitals"] = vitals_after

    if judge is not None:
        judge_state: Dict[str, Any] = {
            "goal": goal or f"Verify {target.button} click on {target.label or 'target'} -> {list(until_predicates)}",
            "last_action": f"verified_click:{target.button}:{target.label or target.canvas_box or target.pixel_xy}",
            "expected_predicates": list(until_predicates),
            "before_tick": delta["before_tick"],
            "after_tick": delta["after_tick"],
            "state_changed": delta["state_changed"],
            "changed_fields": delta["changed_fields"],
            "after_rpc": delta["after_rpc"],
            "rpc_stale_ms": after.get("stale_ms"),
        }
        if history:
            judge_state["history"] = list(history)[-4:]
        tpl = "stuck_loop_triage" if (history and len(history) >= 2) else "verify_post_action"
        j_out = judge.evaluate_template(tpl, judge_state)
        result["judge_invoked"] = True
        result["judge_template"] = tpl
        result["judge"] = j_out
        result["elapsed_ms"] = round((clock() - t0) * 1000, 1)

    return result


def _parse_box(raw: str) -> Tuple[int, int, int, int]:
    parts = [int(p.strip()) for p in raw.split(",")]
    if len(parts) != 4 or parts[2] <= 0 or parts[3] <= 0:
        raise argparse.ArgumentTypeError("Expected --box x,y,w,h with positive w,h")
    return (parts[0], parts[1], parts[2], parts[3])


def _parse_xy(raw: str) -> Tuple[int, int]:
    parts = [int(p.strip()) for p in raw.split(",")]
    if len(parts) != 2:
        raise argparse.ArgumentTypeError("Expected --pixel x,y")
    return (parts[0], parts[1])


def _cli(argv: Optional[Sequence[str]] = None) -> int:
    """Verified-click CLI supporting --dry-run (read-only) and live cua-driver dispatch."""
    parser = argparse.ArgumentParser(description="Atomic Verified-Click for OSRS (cua-driver + HTTP RPC)")
    grp = parser.add_mutually_exclusive_group(required=True)
    grp.add_argument("--box", type=_parse_box, help="Canvas widget box x,y,w,h from osrs-term RPC")
    grp.add_argument("--pixel", type=_parse_xy, help="Direct window pixel x,y")
    parser.add_argument("--button", choices=["left", "right", "double"], default="left")
    parser.add_argument("--label", default="")
    parser.add_argument("--goal", default="")
    parser.add_argument("--until", action="append", required=True, help="Expected outcome predicate (repeatable)")
    parser.add_argument("--timeout", type=float, default=2.5)
    parser.add_argument("--dry-run", action="store_true", help="Read-only RPC precheck & projection only (zero input)")
    parser.add_argument("--judge", choices=["off", "auto", "oracle", "openai", "jev", "kev"], default="off")
    parser.add_argument("--allow-keychain", action="store_true")
    args = parser.parse_args(argv)

    try:
        validate_predicates(args.until)
    except ValueError as exc:
        print(json.dumps({
            "status": "invalid_args",
            "error": str(exc),
            "valid_predicates": list(VALID_PREDICATES),
            "aliases": dict(PREDICATE_ALIASES),
        }, indent=2))
        return 2

    target = ClickTarget(button=args.button, canvas_box=args.box, pixel_xy=args.pixel, label=args.label)
    judge = None if args.judge == "off" else DecisionJudge(
        provider=args.judge, allow_keychain=args.allow_keychain, calibration_log=DEFAULT_CALIBRATION_LOG
    )
    out = verified_click(
        target,
        args.until,
        goal=args.goal,
        timeout_s=args.timeout,
        dry_run=args.dry_run,
        judge=judge,
        dispatcher=None if args.dry_run else cua_dispatcher,
    )
    print(json.dumps(out, indent=2))
    return 0 if out["status"] in ("verified", "dry_run") else 2


if __name__ == "__main__":
    raise SystemExit(_cli())
