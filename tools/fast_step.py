#!/usr/bin/env python3
"""3-Tier OSRS Fast-Step Controller: Deterministic RPC + cua-driver -> DecisionJudge -> Frontier Escalation.

Runs up to N deterministic steps for `ge`, `bank`, `dialogue`, `travel`, `poh`, or `modal`
using `osrs-terminal` planners, `PersistentLoopbackRpcReader`, and `verified_click` (`cua-driver`
0.64.1). Auto-invokes Tier-1 `DecisionJudge` ONLY on ambiguous/recovery branches and fails
closed to Frontier Pi (`gpt-6.1-sol`) on completion, abstain, low confidence (<0.80 / <0.90 GP),
stuck score >= 2.5, or missing judge credentials.

Python 3.12 stdlib only. Zero live input in `--dry-run` mode.
"""

from __future__ import annotations

import argparse
from contextlib import nullcontext
import inspect
import json
import math
import os
import re
import sys
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

_TOOLS_DIR = Path(__file__).resolve().parent
if str(_TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(_TOOLS_DIR))

try:
    from .decision_judge import DEFAULT_CALIBRATION_LOG, DecisionJudge
    from .verified_click import (
        ClickTarget,
        PersistentLoopbackRpcReader,
        _player_tile,
        cua_dispatcher,
        extract_vitals_alert,
        verified_click,
    )
    from . import combat_guard, cua_backend
    from .door_guard import is_openable_door
    from .tick_clock import TickClock
except ImportError:  # pragma: no cover
    from decision_judge import DEFAULT_CALIBRATION_LOG, DecisionJudge  # type: ignore[no-redef]
    from verified_click import (  # type: ignore[no-redef]
        ClickTarget,
        PersistentLoopbackRpcReader,
        _player_tile,
        cua_dispatcher,
        extract_vitals_alert,
        verified_click,
    )
    import combat_guard  # type: ignore[no-redef]
    import cua_backend  # type: ignore[no-redef]
    from door_guard import is_openable_door  # type: ignore[no-redef]
    from tick_clock import TickClock  # type: ignore[no-redef]

DEFAULT_OSRS_TERM = Path.home() / "osrs-terminal/bin/osrs-term"
DEFAULT_SCHEDULE_STATE_PATH = Path.home() / "Developer/_machine-runs/osrs-pi-player/schedule_state.json"
DEFAULT_PENDING_UI_ACTION_PATH = Path.home() / "Developer/_machine-runs/osrs-pi-player/pending_ui_action.json"
STUCK_ESCALATE_THRESHOLD = 2.5
COMPLETED_PLAN_STATUSES = frozenset({"done", "clear", "complete", "already_on_world"})
NOT_OPEN_PLAN_STATUSES = frozenset({"closed", "not_open", "status", "no_active_slot"})
TERMINAL_PLAN_STATUSES = COMPLETED_PLAN_STATUSES | NOT_OPEN_PLAN_STATUSES
UI_MODAL_FAIL_CLOSED_STATUSES = frozenset({
    "ambiguous_house_board",
    "unknown_world_metadata",
    "unsafe_world",
    "no_matching_host",
    "not_found",
    "ambiguous_world_switcher",
})
UI_MODAL_WAIT_STATUSES = frozenset({"wait", "wait_tick", "wait_cutscene", "wait_pending_confirm"})
MAX_HOUSE_BOARD_SCROLL_ATTEMPTS = 5
PENDING_UI_CONFIRM_DEADLINE_S = 15.0
PENDING_UI_CONFIRM_MAX_TICKS = 5
FRESH_RPC_REVALIDATION_MAX_S = 0.5
_MAX_VALID_EPOCH = 4_102_444_800
_HARD_DRAIN_AT_CAP_S = 4 * 3600.0 + 25 * 60.0
_VALID_SUPERVISOR_STATES = frozenset({
    "ACTIVE", "DRAINING", "ON_BREAK", "RESUMING", "RECOVERING", "WAITING_FOR_HUMAN",
})
_POH_TEMPLATE_REGIONS = frozenset({7513, 7514, 7769, 7770})
# GE actions handled by fast_step: planner actions + fast_step-native `close`.
VALID_FAST_STEP_GE_ACTIONS = frozenset({"buy", "sell", "collect", "abort", "status", "close"})
_GE_ACTION_ALIASES: Dict[str, str] = {
    "close_ge": "close",
    "exit": "close",
    "esc": "close",
    "escape": "close",
    "dismiss": "close",
    "collect_all": "collect",
    "cancel": "abort",
}
_GE_READY_STATES = frozenset({"BOUGHT", "SOLD", "CANCELLED_BUY", "CANCELLED_SELL"})
# Ticks to wait after a GE click for the server/client effect (prompt open, slot clear) to land.
_GE_SETTLE_TICKS_DEFAULT = 4
_GE_SETTLE_TICKS_COLLECT = 5


def normalize_ge_action(raw_action: Any) -> str:
    """Normalize CLI GE action aliases (e.g. close-ge -> close); default buy."""
    key = re.sub(r"[\s-]+", "_", str(raw_action or "buy").strip().lower())
    if not key:
        return "buy"
    return _GE_ACTION_ALIASES.get(key, key)


def _open_input_prompt(snap: Mapping[str, Any]) -> Mapping[str, Any]:
    """Return the first open chatbox input prompt (top-level, GE, or bank RPC payload)."""
    for container in (snap, snap.get("ge"), snap.get("bank")):
        if isinstance(container, Mapping):
            ip = container.get("input_prompt")
            if isinstance(ip, Mapping) and ip.get("open"):
                return ip
    return {}


def _ge_ready_slot_ids(snap: Mapping[str, Any]) -> List[int]:
    ge = snap.get("ge") if isinstance(snap.get("ge"), Mapping) else {}
    slots = ge.get("slots") if isinstance(ge.get("slots"), list) else (
        ge.get("offers") if isinstance(ge.get("offers"), list) else []
    )
    out: List[int] = []
    for s in slots:
        if isinstance(s, Mapping) and (s.get("ready_to_collect") or str(s.get("state") or "").upper() in _GE_READY_STATES):
            try:
                out.append(int(s.get("slot", 0)))
            except (TypeError, ValueError):
                continue
    return out


def _ensure_osrs_terminal_src() -> None:
    term_bin = Path(os.environ.get("OSRS_TERMINAL_BIN", str(DEFAULT_OSRS_TERM)))
    src = str(term_bin.resolve().parent.parent / "src")
    if src not in sys.path:
        sys.path.insert(0, src)


def load_planners() -> Dict[str, Callable[..., Dict[str, Any]]]:
    """Import read-only `osrs-terminal` planners in-process."""
    _ensure_osrs_terminal_src()
    from osrs_terminal.dialogue import plan_dialogue_step
    from osrs_terminal.poh import plan_poh_step, plan_ui_modal_step
    from osrs_terminal.trading import plan_bank_step, plan_ge_step
    from osrs_terminal.travel_ui import plan_travel_ui_step

    return {
        "ge": plan_ge_step,
        "bank": plan_bank_step,
        "dialogue": plan_dialogue_step,
        "travel": plan_travel_ui_step,
        "poh": plan_poh_step,
        "modal": plan_ui_modal_step,
    }


class MultiEndpointRpcReader:
    """Fast loopback reader fetching snapshot + mode-specific endpoint in one keep-alive connection."""

    def __init__(self, mode: str, *, reader: Optional[PersistentLoopbackRpcReader] = None) -> None:
        self.mode = mode
        self._reader = reader or PersistentLoopbackRpcReader(
            include_ge=(mode == "ge"),
            include_bank=(mode == "bank"),
        )
        self._last_rpc_ms: float = 0.0

    def __call__(self) -> Dict[str, Any]:
        t0 = time.perf_counter()
        snap = dict(self._reader())
        if self.mode == "travel" and "travel_ui" not in snap and self._reader._ensure_conn():
            try:
                snap["travel_ui"] = self._reader._get_json("/v1/travel-ui")
            except Exception:
                pass
        elif self.mode == "poh" and "poh" not in snap and self._reader._ensure_conn():
            try:
                snap["poh"] = self._reader._get_json("/v1/poh")
            except Exception:
                pass
        elif self.mode == "modal" and "ui_modals" not in snap and self._reader._ensure_conn():
            try:
                snap["ui_modals"] = self._reader._get_json("/v1/ui-modals")
            except Exception:
                pass
        self._last_rpc_ms = round((time.perf_counter() - t0) * 1000, 2)
        return snap

    def close(self) -> None:
        self._reader.close()


_BANK_ACTION_ALIASES: Dict[str, str] = {
    "deposit_all": "deposit_all",
    "deposit_inventory": "deposit_all",
    "deposit_inv": "deposit_all",
    "deposit": "deposit_all",
    "dump_inventory": "deposit_all",
    "dump_inv": "deposit_all",
    "deposit_gear": "deposit_gear",
    "deposit_equipment": "deposit_gear",
    "deposit_worn": "deposit_gear",
    "deposit_worn_items": "deposit_gear",
    "withdraw": "withdraw",
    "withdraw_item": "withdraw",
    "get": "withdraw",
    "take": "withdraw",
    "close": "close",
    "close_bank": "close",
    "exit": "close",
}


def normalize_bank_action(raw_action: Any) -> str:
    """Normalize CLI bank action aliases (e.g. deposit-inventory -> deposit_all)."""
    key = re.sub(r"[\s-]+", "_", str(raw_action or "deposit_all").strip().lower())
    if not key:
        return "deposit_all"
    return _BANK_ACTION_ALIASES.get(key, key)


def _bank_search_prompt(snap: Mapping[str, Any]) -> Mapping[str, Any]:
    for container in (snap.get("bank"), snap):
        if isinstance(container, Mapping):
            ip = container.get("input_prompt")
            if isinstance(ip, Mapping) and ip.get("open"):
                return ip
    return {}


def _plan_mode(
    mode: str,
    snap: Mapping[str, Any],
    planners: Mapping[str, Callable[..., Dict[str, Any]]],
    opts: Mapping[str, Any],
) -> Dict[str, Any]:
    if mode == "ge":
        ge_state = dict(snap.get("ge") or {})
        ip = ge_state.get("input_prompt")
        if isinstance(ip, Mapping) and isinstance(ip.get("value"), str):
            # RPC renders the chatbox cursor as a trailing "*" ("*" == empty, "8*" == staged 8).
            # Strip it so the planner's staged==target check yields press_enter_retry, not re-typing.
            ge_state["input_prompt"] = {**ip, "value": ip["value"].removesuffix("*")}
        return planners["ge"](
            ge_state,
            action=normalize_ge_action(opts.get("action")),
            item=opts.get("item"),
            qty=int(opts.get("qty") or 1),
            price=opts.get("price"),
            slot=opts.get("slot"),
            bump_pct=int(opts.get("bump", 0)),
            to_bank=bool(opts.get("to_bank", True)),
        )
    if mode == "bank":
        bank_state = dict(snap.get("bank") or {})
        inv_items = snap.get("inventory") or []
        inv_state = {"items": inv_items, "item_count": len(inv_items)}
        bank_action = normalize_bank_action(opts.get("action"))
        if bank_state.get("open"):
            if bank_action == "deposit_all" and len(inv_items) == 0:
                return {"status": "done", "action": "deposit_all", "click_box": None}
            if bank_action == "deposit_gear" and not _equipped_item_names(snap):
                return {"status": "done", "action": "deposit_gear", "click_box": None}
        return planners["bank"](
            bank_state,
            inv_state,
            action=bank_action,
            item=opts.get("item"),
            qty=str(opts.get("_effective_bank_qty") or opts.get("qty") or "all"),
            noted=bool(opts.get("noted", False)),
        )
    if mode == "dialogue":
        return planners["dialogue"](
            dict(snap.get("dialogue") or {}),
            choices=opts.get("choices"),
            preset=opts.get("preset"),
        )
    if mode == "travel":
        travel_state = dict(snap.get("travel_ui") or snap)
        coins = sum(int(i.get("qty", 0)) for i in (snap.get("inventory") or []) if i.get("id") == 995)
        return planners["travel"](travel_state, str(opts.get("target") or ""), inventory_coins=coins)
    if mode == "poh":
        poh_fn = planners["poh"]
        poh_kwargs: Dict[str, Any] = {
            "target": opts.get("target"),
            "prefer_visit_last": bool(opts.get("prefer_visit_last", True)),
            "require_altar": bool(opts.get("require_altar", False)),
        }
        try:
            sig = inspect.signature(poh_fn)
            has_varkw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
            for extra_k in ("require_pool", "require_jewellery_box", "require_nexus"):
                if extra_k in opts and (has_varkw or extra_k in sig.parameters):
                    poh_kwargs[extra_k] = bool(opts[extra_k])
        except (TypeError, ValueError):
            pass
        return poh_fn(dict(snap.get("poh") or {}), **poh_kwargs)
    if mode == "modal":
        modal_fn = planners["modal"]
        modal_kwargs: Dict[str, Any] = {"target_world": opts.get("target_world")}
        try:
            sig = inspect.signature(modal_fn)
            has_varkw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
            if "allow_unsafe_worlds" in opts and (has_varkw or "allow_unsafe_worlds" in sig.parameters):
                modal_kwargs["allow_unsafe_worlds"] = bool(opts["allow_unsafe_worlds"])
        except (TypeError, ValueError):
            pass
        return modal_fn(dict(snap.get("ui_modals") or {}), **modal_kwargs)
    raise ValueError(f"Unsupported fast_step mode: {mode!r}")


def _default_predicates(mode: str, plan: Mapping[str, Any]) -> List[str]:
    rec: List[str] = []
    for raw in (plan.get("recommended_wait") or []):
        if not isinstance(raw, str):
            continue
        low = raw.strip().lower()
        if low.startswith("tick=+"):
            rec.append("tick_advance")
            if mode == "bank" and str(plan.get("status") or "").lower() == "set_quantity_mode":
                rec.extend(["selection", "any_ui_delta"])
        elif "=" not in low and "+" not in low:
            rec.append(low)
    valid = [
        p for p in rec
        if p in {
            "prompt_open", "prompt_closed", "ge_open", "ge_closed", "ge_draft_changed",
            "ge_slot_changed", "ge_filled", "bank_open", "bank_closed", "menu_open",
            "menu_closed", "dialogue_open", "dialogue_advance", "selection", "tile_moved",
            "player_tile_changed", "plane_changed", "inv_delta", "tick_advance",
            "any_ui_delta", "moving", "idle",
        }
    ]
    if valid:
        return valid
    if mode == "dialogue":
        return ["dialogue_advance", "any_ui_delta"]
    if mode == "ge":
        return ["ge_draft_changed", "ge_slot_changed", "prompt_open", "tick_advance"]
    if mode == "bank":
        if str(plan.get("status") or "").lower() == "search_bank":
            return ["prompt_open"]
        return ["inv_delta", "prompt_open", "tick_advance"]
    return ["any_ui_delta", "tick_advance"]


def _strip_menu_tags(text: Any) -> str:
    return re.sub(r"<[^>]+>", "", str(text or "")).strip()


def _sanitize_bank_search_query(query: Any) -> str:
    """Strip parentheses/dose tags so macOS Java AWT never types '(' / ')' as '9' / '0' in bank search."""
    raw = str(query or "").strip()
    if not raw:
        return ""
    cleaned = re.sub(r"\([^)]*\)", "", raw)
    cleaned = cleaned.replace("(", "").replace(")", "")
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned or raw


def _bank_menu_withdraw_box(
    snap: Mapping[str, Any],
    item_name: Any = None,
    qty: Any = None,
) -> Optional[Tuple[int, int, int, int]]:
    """Return matching `Withdraw-...` menu `row_box` when a bank click opens a context menu."""
    menu = snap.get("menu") if isinstance(snap.get("menu"), Mapping) else {}
    if not menu.get("open"):
        return None
    entries = [e for e in (menu.get("entries") or []) if isinstance(e, Mapping)]
    item_low = str(item_name or "").strip().lower()
    qty_low = str(qty or "").strip().lower()
    candidates: List[Tuple[str, Tuple[int, int, int, int]]] = []
    for e in entries:
        opt = _strip_menu_tags(e.get("option"))
        tgt = _strip_menu_tags(e.get("target"))
        rb = e.get("row_box")
        if not opt.lower().startswith("withdraw-"):
            continue
        if not isinstance(rb, (list, tuple)) or len(rb) != 4:
            continue
        if item_low and item_low not in tgt.lower():
            continue
        candidates.append((opt.lower(), (int(rb[0]), int(rb[1]), int(rb[2]), int(rb[3]))))
    if not candidates:
        return None
    want_prefixes = []
    if qty_low in ("all", "all_but_1", "x", "1", "5", "10"):
        want_prefixes.append(f"withdraw-{qty_low.replace('_', '-')}")
    elif qty_low.isdigit():
        want_prefixes.extend([f"withdraw-{qty_low}", "withdraw-x"])
    elif not qty_low:
        want_prefixes.extend(["withdraw-1", "withdraw-all"])
    else:
        return None
    for pref in want_prefixes:
        for opt_low, box in candidates:
            if opt_low == pref:
                return box
    return candidates[0][1] if not qty_low else None


_EQUIP_ACTIONS = frozenset({"wear", "wield", "equip"})


def _parse_equip_items(raw_items: Any) -> List[str]:
    if raw_items is None:
        return []
    parts: List[str] = []
    if isinstance(raw_items, str):
        parts.extend(raw_items.split(","))
    elif isinstance(raw_items, (list, tuple)):
        for entry in raw_items:
            parts.extend(str(entry).split(","))
    else:
        parts.extend(str(raw_items).split(","))
    return [p.strip() for p in parts if p.strip()]


def _equipped_item_names(snap: Mapping[str, Any]) -> List[str]:
    eq = snap.get("equipment")
    names: List[str] = []
    if isinstance(eq, list):
        for entry in eq:
            if isinstance(entry, Mapping) and entry.get("name"):
                names.append(str(entry["name"]).strip())
    elif isinstance(eq, Mapping):
        for entry in eq.values():
            if isinstance(entry, Mapping) and entry.get("name"):
                names.append(str(entry["name"]).strip())
            elif isinstance(entry, str) and entry.strip():
                names.append(entry.strip())
    return names


def _item_name_matches(want: str, candidate: str) -> bool:
    w = want.strip().lower()
    c = candidate.strip().lower()
    return bool(w and c and (w == c or w in c))


def _plan_equip_loadout(snap: Mapping[str, Any], raw_items: Any) -> Dict[str, Any]:
    """Deterministically plan batch equipment swaps from live inventory & equipment state."""
    requested = _parse_equip_items(raw_items)
    if not requested:
        return {"status": "missing_items", "reason": "equip_requires_items", "equipped": [], "missing": [], "to_equip": []}
    equipped_names = _equipped_item_names(snap)
    inv = [it for it in (snap.get("inventory") or []) if isinstance(it, Mapping)]

    already_equipped: List[str] = []
    to_equip: List[Dict[str, Any]] = []
    missing: List[str] = []
    used_slots: set[int] = set()

    for want in requested:
        if any(_item_name_matches(want, eq_name) for eq_name in equipped_names):
            already_equipped.append(want)
            continue
        exact_hit = None
        sub_hit = None
        for idx, it in enumerate(inv):
            slot_key = int(it["slot"]) if isinstance(it.get("slot"), int) else idx
            if slot_key in used_slots or it.get("noted"):
                continue
            box = it.get("slot_box")
            if not (isinstance(box, (list, tuple)) and len(box) == 4 and int(box[2]) > 0 and int(box[3]) > 0):
                continue
            name = str(it.get("name") or "").strip()
            if not name:
                continue
            actions = [str(a).strip().lower() for a in (it.get("actions") or []) if a]
            if actions and not any(a in _EQUIP_ACTIONS for a in actions):
                continue
            if name.lower() == want.lower():
                exact_hit = (slot_key, name, [int(v) for v in box])
                break
            if sub_hit is None and want.lower() in name.lower():
                sub_hit = (slot_key, name, [int(v) for v in box])
        hit = exact_hit or sub_hit
        if hit is None:
            missing.append(want)
        else:
            used_slots.add(hit[0])
            to_equip.append({"requested": want, "name": hit[1], "slot": hit[0], "slot_box": hit[2]})

    if not to_equip and not missing:
        return {
            "status": "done",
            "equipped": already_equipped,
            "missing": [],
            "to_equip": [],
            "steps": [],
        }
    if not to_equip:
        return {
            "status": "missing_items",
            "equipped": already_equipped,
            "missing": missing,
            "to_equip": [],
            "steps": [],
        }

    active_tab = snap.get("active_tab")
    tabs = snap.get("tabs") if isinstance(snap.get("tabs"), Mapping) else {}
    inv_tab_box = tabs.get("inventory")
    needs_tab = (
        active_tab is not None
        and active_tab != 3
        and isinstance(inv_tab_box, (list, tuple))
        and len(inv_tab_box) == 4
        and int(inv_tab_box[2]) > 0
        and int(inv_tab_box[3]) > 0
    )
    steps: List[Dict[str, Any]] = []
    if needs_tab:
        steps.append({"action": "click_box", "box": [int(v) for v in inv_tab_box]})
    for item in to_equip:
        steps.append({"action": "click_box", "box": list(item["slot_box"])})

    return {
        "status": "equip_batch",
        "equipped": already_equipped,
        "missing": missing,
        "to_equip": to_equip,
        "open_inventory_tab": needs_tab,
        "inventory_tab_box": [int(v) for v in inv_tab_box] if needs_tab else None,
        "steps": steps,
    }


def _bank_menu_cancel_box(snap: Mapping[str, Any]) -> Optional[Tuple[int, int, int, int]]:
    """Return `Cancel` row_box when an unrelated bank context menu is open."""
    menu = snap.get("menu") if isinstance(snap.get("menu"), Mapping) else {}
    if not menu.get("open"):
        return None
    for e in (menu.get("entries") or []):
        if not isinstance(e, Mapping):
            continue
        opt = _strip_menu_tags(e.get("option")).lower()
        rb = e.get("row_box")
        if opt == "cancel" and isinstance(rb, (list, tuple)) and len(rb) == 4:
            return (int(rb[0]), int(rb[1]), int(rb[2]), int(rb[3]))
    return None


def _bank_menu_quantity_box(snap: Mapping[str, Any]) -> Optional[Tuple[int, int, int, int]]:
    """Return `Default quantity:` row_box when Single Mouse Button Mode opens the qty menu."""
    menu = snap.get("menu") if isinstance(snap.get("menu"), Mapping) else {}
    if not menu.get("open"):
        return None
    for e in (menu.get("entries") or []):
        if not isinstance(e, Mapping):
            continue
        opt = _strip_menu_tags(e.get("option")).lower()
        rb = e.get("row_box")
        if opt.startswith("default quantity") and isinstance(rb, (list, tuple)) and len(rb) == 4:
            return (int(rb[0]), int(rb[1]), int(rb[2]), int(rb[3]))
    return None


def _ge_confirm_guard_ok(snap: Mapping[str, Any], opts: Mapping[str, Any]) -> Tuple[bool, str]:
    ge = snap.get("ge") if isinstance(snap.get("ge"), Mapping) else {}
    setup = ge.get("setup") if isinstance(ge.get("setup"), Mapping) else {}
    if not setup.get("active"):
        return False, "ge_setup_inactive"
    want_price = opts.get("price")
    want_qty = opts.get("qty")
    if want_price is not None and setup.get("offer_price") != int(want_price):
        return False, f"price_mismatch_have_{setup.get('offer_price')}_want_{want_price}"
    if want_qty is not None and setup.get("offer_qty") != int(want_qty):
        return False, f"qty_mismatch_have_{setup.get('offer_qty')}_want_{want_qty}"
    cap = opts.get("budget_cap")
    total = setup.get("total_cost") or (int(setup.get("offer_price") or 0) * int(setup.get("offer_qty") or 0))
    if cap is not None and total > int(cap):
        return False, f"offer_cost_{total}_exceeds_cap_{cap}"
    return True, "ok"


_CHAR_TO_PRESS_KEY: Dict[str, str] = {
    " ": "space",
    "-": "minus",
    "'": "quote",
    "/": "slash",
    ".": "period",
    ",": "comma",
    "(": "shift+9",
    ")": "shift+0",
}


def _text_to_discrete_key_steps(
    text: str,
    *,
    enter: bool = False,
    existing_value: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Convert text into discrete press_key steps; idempotently skip or backspace-clear stale prompt text."""
    steps: List[Dict[str, Any]] = []
    staged = str(existing_value or "").removesuffix("*")
    if staged:
        if staged.casefold() == text.casefold():
            if enter:
                steps.append({"tool": "press_key", "args": {"key": "return", "post_action_wait": "none"}})
            return steps
        for _ in range(min(32, len(staged))):
            steps.append({"tool": "press_key", "args": {"key": "backspace", "post_action_wait": "none"}})
    for ch in text:
        low = ch.lower()
        if ("a" <= low <= "z") or ("0" <= low <= "9"):
            steps.append({"tool": "press_key", "args": {"key": low, "post_action_wait": "none"}})
        elif ch in _CHAR_TO_PRESS_KEY:
            steps.append({"tool": "press_key", "args": {"key": _CHAR_TO_PRESS_KEY[ch], "post_action_wait": "none"}})
        else:
            steps.append({"tool": "type_text", "args": {"text": ch, "post_action_wait": "none"}})
    if enter:
        steps.append({"tool": "press_key", "args": {"key": "return", "post_action_wait": "none"}})
    return steps


def _dispatch_key_or_text(
    *,
    key: Optional[str] = None,
    text: Optional[str] = None,
    enter: bool = False,
    snap: Mapping[str, Any],
) -> Dict[str, Any]:
    """Dispatch key or text via discrete press_key cua-driver run_steps."""
    frame = cua_backend.resolve_runelite_window(dict(snap))
    pid, wid = frame["pid"], frame["window_id"]
    delivery_mode = cua_backend.default_delivery_mode()
    if text is not None:
        prompt = _open_input_prompt(snap)
        if not prompt.get("open"):
            raise ValueError("Refusing to type text without an open input_prompt (prevents public chat leak)")
        all_steps = _text_to_discrete_key_steps(text, enter=enter, existing_value=prompt.get("value"))
        if not all_steps:
            return {
                "backend": "cua",
                "delivery_mode": delivery_mode,
                "typed": 0,
                "discrete_keys": 0,
                "enter": enter,
                "already_staged": True,
                "cua_result": None,
            }
        last_res: Any = None
        # Chunk <=32 steps per run_steps call and scale subprocess timeout dynamically so
        # long backspace+search sequences never hit the fixed 12s cua-driver timeout.
        step_delay_ms = 85 if any(ch.isdigit() for ch in text) else 65
        for offset in range(0, max(1, len(all_steps)), 32):
            chunk = all_steps[offset : offset + 32]
            if not chunk:
                continue
            call_timeout = max(15.0, len(chunk) * (step_delay_ms / 1000.0 + 0.18) + 8.0)
            with cua_backend.acquire_input_lock():
                last_res = cua_backend.call(
                    "run_steps",
                    {
                        "pid": pid,
                        "window_id": wid,
                        "session": cua_backend._cua_session(),
                        "steps": chunk,
                        "delay_ms": step_delay_ms,
                        "delivery_mode": delivery_mode,
                        "foreground_fallback": True,
                    },
                    timeout=call_timeout,
                )
        return {
            "backend": "cua",
            "delivery_mode": delivery_mode,
            "typed": len(text),
            "discrete_keys": len(all_steps),
            "enter": enter,
            "cua_result": last_res,
        }
    if key is not None:
        norm_key = getattr(cua_backend, "_normalize_key_name", lambda k: str(k).lower())(key)
        payload: Dict[str, Any] = {
            "pid": pid,
            "window_id": wid,
            "session": cua_backend._cua_session(),
            "steps": [{"tool": "press_key", "args": {"key": norm_key, "post_action_wait": "none"}}],
            "delay_ms": 0,
            "delivery_mode": delivery_mode,
        }
        if delivery_mode == "foreground":
            payload["foreground_fallback"] = True
        with cua_backend.acquire_input_lock():
            res = cua_backend.call("run_steps", payload)
        return {"backend": "cua", "delivery_mode": delivery_mode, "key": key, "cua_result": res}
    raise ValueError("Expected key or text")


def _judge_ambiguous_branch(
    mode: str,
    plan: Mapping[str, Any],
    snap: Mapping[str, Any],
    opts: Mapping[str, Any],
    judge: Optional[DecisionJudge],
    history: Sequence[Mapping[str, Any]],
) -> Optional[Tuple[str, Dict[str, Any]]]:
    """Return `(template_name, judge_result)` when an ambiguous branch triggers Tier-1 DecisionJudge."""
    status = str(plan.get("status") or "").lower()
    if mode == "dialogue" and status == "need_choice":
        tpl = "dialogue_select"
        state = {
            "goal": opts.get("goal") or f"Advance {mode} cleanly",
            "dialogue": {
                "speaker": (snap.get("dialogue") or {}).get("speaker"),
                "text": (snap.get("dialogue") or {}).get("text"),
                "options": plan.get("options") or [],
            },
        }
        return tpl, (
            judge.evaluate_template(tpl, state)
            if judge is not None
            else {"status": "unavailable", "gate": {"escalate": True, "gated_action": "escalate", "reason": "judge_off"}}
        )

    if mode == "ge" and status == "type_search" and len((snap.get("ge") or {}).get("search_results") or []) > 1:
        tpl = "ge_search_disambiguate"
        rows = [
            {"idx": i, "name": r.get("name"), "item_id": r.get("item_id")}
            for i, r in enumerate((snap.get("ge") or {}).get("search_results") or [])
        ]
        state = {"goal": opts.get("goal") or f"Buy {opts.get('item')}", "visible_rows": rows}
        return tpl, (
            judge.evaluate_template(tpl, state)
            if judge is not None
            else {"status": "unavailable", "gate": {"escalate": True, "gated_action": "escalate", "reason": "judge_off"}}
        )

    if mode == "ge" and status == "no_empty_slot":
        tpl = "ge_reprice_or_limit"
        state = {"goal": opts.get("goal") or "Manage GE slots", "ge": snap.get("ge") or {}, "history": list(history)[-4:]}
        return tpl, (
            judge.evaluate_template(tpl, state, high_stakes=True)
            if judge is not None
            else {"status": "unavailable", "gate": {"escalate": True, "gated_action": "escalate", "reason": "judge_off"}}
        )

    if mode == "bank" and status in ("not_found", "need_search"):
        tpl = "bank_withdraw_triage"
        state = {"goal": opts.get("goal") or f"Withdraw {opts.get('item')}", "bank": snap.get("bank") or {}}
        return tpl, (
            judge.evaluate_template(tpl, state)
            if judge is not None
            else {"status": "unavailable", "gate": {"escalate": True, "gated_action": "escalate", "reason": "judge_off"}}
        )

    return None


def _parse_walk_dest(raw_dest: Any, current_plane: int = 0) -> Tuple[Any, Optional[Tuple[int, int, int]]]:
    """Parse walk destination as (dest_arg_for_next_hop, optional_xyz_tuple)."""
    if isinstance(raw_dest, (list, tuple)) and len(raw_dest) >= 2:
        t = (int(raw_dest[0]), int(raw_dest[1]), int(raw_dest[2]) if len(raw_dest) >= 3 else int(current_plane))
        return t, t
    text = str(raw_dest or "").strip()
    if not text:
        return None, None
    m = re.fullmatch(r"(\d+)\s*,\s*(\d+)(?:\s*,\s*(\d+))?", text)
    if m:
        t = (int(m.group(1)), int(m.group(2)), int(m.group(3)) if m.group(3) is not None else int(current_plane))
        return t, t
    return text, None


def _clamp_walk_box(box: Sequence[Any], canvas_size: Sequence[Any]) -> Optional[List[int]]:
    if not isinstance(box, (list, tuple)) or len(box) != 4:
        return None
    cw, ch = int(canvas_size[0]), int(canvas_size[1])
    x, y, w, h = int(round(box[0])), int(round(box[1])), int(round(box[2])), int(round(box[3]))
    if w <= 0 or h <= 0:
        return None
    x0, y0 = max(0, x), max(0, y)
    x1, y1 = min(cw, x + w), min(ch, y + h)
    if x1 <= x0 or y1 <= y0:
        return None
    return [x0, y0, x1 - x0, y1 - y0]


def _point_to_box(pt: Any, canvas_size: Sequence[Any]) -> Optional[List[int]]:
    if isinstance(pt, (list, tuple)) and len(pt) >= 2:
        cx, cy = int(round(pt[0])), int(round(pt[1]))
        return _clamp_walk_box([cx - 2, cy - 2, 4, 4], canvas_size)
    return None


def _enrich_obstacle_box(obstacle: Mapping[str, Any], canvas_size: Sequence[Any]) -> Dict[str, Any]:
    obs = dict(obstacle)
    existing = _clamp_walk_box(obs.get("clickbox"), canvas_size) if obs.get("clickbox") else None
    if existing is not None:
        obs["clickbox"] = existing
        return obs
    hull = obs.get("hull_points")
    if isinstance(hull, list) and hull:
        pts = [
            (float(p[0]), float(p[1]))
            for p in hull
            if isinstance(p, (list, tuple)) and len(p) >= 2
        ]
        if pts:
            cx = int(round(sum(p[0] for p in pts) / len(pts)))
            cy = int(round(sum(p[1] for p in pts) / len(pts)))
            box = _clamp_walk_box([cx - 2, cy - 2, 4, 4], canvas_size)
            if box is not None:
                obs["clickbox"] = box
                return obs
    pt_box = _point_to_box(obs.get("canvas_point"), canvas_size)
    if pt_box is not None:
        obs["clickbox"] = pt_box
    return obs


def _projection_canvas_point(
    hop_res: Mapping[str, Any],
) -> Optional[Tuple[int, int]]:
    projection = hop_res.get("projection") if isinstance(hop_res.get("projection"), Mapping) else {}
    point = projection.get("canvas_point")
    if not isinstance(point, (list, tuple)) or len(point) < 2:
        return None
    try:
        return int(round(float(point[0]))), int(round(float(point[1])))
    except (TypeError, ValueError):
        return None


def _canvas_point_is_safe(hop_res: Mapping[str, Any]) -> bool:
    """Return whether the projected point is inside the 3D game viewport."""
    projection = hop_res.get("projection") if isinstance(hop_res.get("projection"), Mapping) else {}
    point = _projection_canvas_point(hop_res)
    if point is None or projection.get("in_viewport") is not True:
        return False
    bounds = projection.get("viewport") or hop_res.get("viewport") or [4, 4, 512, 334]
    if not isinstance(bounds, (list, tuple)) or len(bounds) != 4:
        return False
    try:
        x, y, w, h = [int(v) for v in bounds]
    except (TypeError, ValueError):
        return False
    return x <= point[0] < x + w and y <= point[1] < y + h


def _point_overlaps_entity(point: Tuple[int, int], entity: Mapping[str, Any]) -> bool:
    box = entity.get("clickbox")
    if not isinstance(box, (list, tuple)) or len(box) != 4:
        return False
    try:
        x, y, w, h = [float(v) for v in box]
    except (TypeError, ValueError):
        return False
    return x <= point[0] <= x + w and y <= point[1] <= y + h


def _canvas_walk_is_occluded(
    hop_res: Mapping[str, Any],
    point: Tuple[int, int],
    entities: Optional[Sequence[Mapping[str, Any]]],
) -> bool:
    """Guard a canvas walk click against NPCs, actionable objects, and menus."""
    hover = hop_res.get("hover") if isinstance(hop_res.get("hover"), Mapping) else {}
    hover_action = str(hover.get("option") or hover.get("action") or "").strip().lower()
    if hover_action and hover_action != "walk here":
        return True
    menu = hop_res.get("menu") if isinstance(hop_res.get("menu"), Mapping) else {}
    entries = menu.get("entries") if isinstance(menu.get("entries"), list) else []
    if entries:
        first = entries[0] if isinstance(entries[0], Mapping) else {}
        if str(first.get("option") or "").strip().lower() != "walk here":
            return True
    for entity in entities or []:
        if not isinstance(entity, Mapping) or not _point_overlaps_entity(point, entity):
            continue
        actions = entity.get("actions")
        kind = str(entity.get("kind") or entity.get("type") or "").lower()
        if kind in {"npc", "player", "object", "gameobject"} or actions:
            return True
    return False


def choose_walk_surface(
    hop_res: Mapping[str, Any],
    *,
    arrive: Any,
    dist_to_wp: Any,
    minimap_stalled: bool = False,
    entities: Optional[Sequence[Mapping[str, Any]]] = None,
) -> str:
    """Choose the deterministic movement surface for one projected waypoint.

    The return values are ``minimap``, ``canvas_left``, and ``canvas_walk_here``.
    This function intentionally has no I/O so the hybrid policy can be unit-tested
    independently of the live RPC and CUA layers.
    """
    projection = hop_res.get("projection") if isinstance(hop_res.get("projection"), Mapping) else {}
    try:
        dist = int(dist_to_wp)
    except (TypeError, ValueError):
        dist = 10_000
    try:
        arrive_radius = int(arrive)
    except (TypeError, ValueError):
        arrive_radius = 10_000
    point = _projection_canvas_point(hop_res)
    if dist > 6 or projection.get("in_viewport") is not True or point is None:
        return "minimap"
    if not _canvas_point_is_safe(hop_res):
        return "minimap"

    player = hop_res.get("player") if isinstance(hop_res.get("player"), Mapping) else {}
    player_tile = hop_res.get("player_tile") or player.get("tile")
    try:
        player_y = int(player_tile[1]) if isinstance(player_tile, (list, tuple)) and len(player_tile) >= 2 else 0
    except (TypeError, ValueError):
        player_y = 0
    waypoint = hop_res.get("waypoint")
    doors = []
    for key in ("blocking_doors", "nearby_doors"):
        raw = hop_res.get(key)
        if isinstance(raw, list):
            doors.extend(d for d in raw if isinstance(d, Mapping))
    tight_door = False
    for door in doors:
        tile = door.get("tile")
        if isinstance(tile, (list, tuple)) and isinstance(waypoint, (list, tuple)) and len(tile) >= 2 and len(waypoint) >= 2:
            if max(abs(int(tile[0]) - int(waypoint[0])), abs(int(tile[1]) - int(waypoint[1]))) <= 3:
                tight_door = True
                break
        elif isinstance(door.get("distance"), (int, float)) and int(door["distance"]) <= 3:
            tight_door = True
            break
    try:
        remaining = int(hop_res.get("remaining_tiles_to_goal", 10_000))
    except (TypeError, ValueError):
        remaining = 10_000
    exact_or_tight = (arrive_radius <= 1 and remaining <= 6) or player_y >= 6400 or tight_door
    short_clear = dist <= 4 and not _canvas_walk_is_occluded(hop_res, point, entities)
    if exact_or_tight or minimap_stalled or short_clear:
        return "canvas_walk_here" if _canvas_walk_is_occluded(hop_res, point, entities) else "canvas_left"
    return "minimap"


def _walk_here_menu_box(snap: Mapping[str, Any]) -> Optional[List[int]]:
    menu = snap.get("menu") if isinstance(snap.get("menu"), Mapping) else {}
    for entry in menu.get("entries") or []:
        if not isinstance(entry, Mapping):
            continue
        if _strip_menu_tags(entry.get("option")).lower() == "walk here":
            box = entry.get("row_box")
            if isinstance(box, (list, tuple)) and len(box) == 4:
                return [int(v) for v in box]
    return None


def _hop_click_box(
    plan: Mapping[str, Any],
    canvas_size: Sequence[Any],
    surface: Optional[str] = None,
) -> Optional[List[int]]:
    proj = plan.get("projection") if isinstance(plan.get("projection"), Mapping) else {}
    if surface in ("canvas_left", "canvas_walk_here") and proj.get("canvas_point") is not None:
        box = _point_to_box(proj["canvas_point"], canvas_size)
        if box is not None:
            return box
    if surface == "minimap":
        point = proj.get("minimap_point")
        box = _point_to_box(point, canvas_size) if point is not None else None
        if box is not None:
            return box
    if proj.get("on_minimap") is not False and proj.get("minimap_point") is not None:
        box = _point_to_box(proj["minimap_point"], canvas_size)
        if box is not None:
            return box
    if proj.get("in_viewport") is not False and proj.get("canvas_point") is not None:
        box = _point_to_box(proj["canvas_point"], canvas_size)
        if box is not None:
            return box
    if plan.get("click_box") is not None:
        return _clamp_walk_box(plan["click_box"], canvas_size)
    return None


def _walk_safety_interrupt(snap: Mapping[str, Any], *, allow_low_hp: bool = False) -> Optional[str]:
    player = snap.get("player") if isinstance(snap.get("player"), Mapping) else {}
    hp = player.get("hp")
    max_hp = player.get("max_hp")
    prayer = player.get("prayer")
    if not allow_low_hp and isinstance(hp, int):
        if isinstance(max_hp, int) and max_hp >= 15:
            hp_thresh = max(4, min(max_hp - 3, int(round(max_hp * 0.35))))
        elif isinstance(max_hp, int) and max_hp > 0:
            hp_thresh = max(4, max_hp - 3)
        else:
            hp_thresh = 7
        if hp <= hp_thresh:
            return f"safety_low_hp_{hp}_le_{hp_thresh}"
    tile = _player_tile(snap)
    in_dungeon = tile is not None and tile[1] >= 6400
    if isinstance(prayer, int) and prayer <= 10 and in_dungeon:
        doses = combat_guard.count_prayer_doses(snap.get("inventory") or [])
        if doses == 0:
            return f"safety_low_prayer_{prayer}_0_doses_dungeon"
    return None


def _snap_dest_remaining(snap: Mapping[str, Any]) -> Optional[int]:
    player = snap.get("player") if isinstance(snap.get("player"), Mapping) else {}
    dr = player.get("dest_remaining")
    if isinstance(dr, (int, float)):
        return int(dr)
    dest = player.get("destination")
    pt = _player_tile(snap)
    if pt is not None and isinstance(dest, (list, tuple)) and len(dest) >= 2:
        return max(abs(int(dest[0]) - pt[0]), abs(int(dest[1]) - pt[1]))
    return None


def _chebyshev_to_goal(tile: Optional[Tuple[int, int, int]], goal: Optional[Tuple[int, int, int]]) -> Optional[int]:
    if tile is None or goal is None:
        return None
    if tile[2] != goal[2]:
        return 10_000 + max(abs(tile[0] - goal[0]), abs(tile[1] - goal[1]))
    return max(abs(tile[0] - goal[0]), abs(tile[1] - goal[1]))


_LOCKED_DOOR_CHAT_RE = re.compile(
    r"(locked|can't open|cannot open|won't budge|need a key|requires|toll)",
    re.I,
)
_NON_DOOR_OBSTACLE_RE = re.compile(
    r"\b(chest|crate|cupboard|wardrobe|coffin|drawer|bookcase|sack|barrel|"
    r"armour\s+case|armor\s+case|cape\s+rack|toy\s+box|fancy\s+dress|larder|"
    r"shelves|shelf|costume|display|tool\s+store)\b",
    re.I,
)
_CROSSING_OBJECT_RE = re.compile(
    r"\b(door|gate|stair|staircase|stairs|ladder|trapdoor|hatch|stile)\b",
    re.I,
)
CROSSING_FENCE_RADIUS_TILES = 4
MAX_VERIFIED_BANK_LOADOUT_ACTIONS = 28
GREEDY_BANK_WITHDRAW_MAX_QTY = 40


def _bank_visible_item_qty(bank_state: Mapping[str, Any], item_name: Optional[str]) -> Optional[int]:
    """Return observed bank stack quantity for `item_name` if visible in bank_state."""
    if not item_name:
        return None
    needle = str(item_name).strip().lower()
    if not needle:
        return None
    vis = bank_state.get("visible_items")
    if not isinstance(vis, list):
        return None
    partial_qty: Optional[int] = None
    for entry in vis:
        if not isinstance(entry, Mapping):
            continue
        nm = str(entry.get("name") or "").strip().lower()
        q = entry.get("qty") if entry.get("qty") is not None else entry.get("quantity")
        if not isinstance(q, int) or q <= 0:
            continue
        if nm == needle:
            return q
        if partial_qty is None and needle in nm:
            partial_qty = q
    return partial_qty


def _choose_bank_withdraw_qty(
    want_qty: Any,
    bank_state: Mapping[str, Any],
    *,
    item: Optional[str] = None,
    greedy_cap: int = GREEDY_BANK_WITHDRAW_MAX_QTY,
) -> str:
    """Choose the fastest OSRS bank withdraw quantity without unnecessary Quantity-X prompts.

    CRN-verified over 25 live sessions (2.42x faster, -81% X-configs):
    - Exact presets {1, 5, 10, all} pass straight through.
    - Exact cached `withdraw_x_value == want_qty` reuses X with zero keyboard input.
    - If visible bank stock <= want_qty, uses `all` (1 click).
    - For `want_qty <= greedy_cap` (default 40), decomposes greedily into {10, 5, 1}
      (staying in mode `1` for 1..4 to avoid mode switches & never clobbering cached X).
    - Only genuine large custom quantities (> greedy_cap) trigger `configure_x`.
    """
    raw = str(want_qty or "").strip().lower()
    if not raw or raw in ("all", "x"):
        return raw or "all"
    if not raw.isdigit():
        return raw
    n = int(raw)
    if n <= 0:
        return "all"
    if n in (1, 5, 10):
        return str(n)
    stored_x = bank_state.get("withdraw_x_value")
    if isinstance(stored_x, int) and stored_x == n:
        return str(n)
    vis_qty = _bank_visible_item_qty(bank_state, item)
    if vis_qty is not None and 0 < vis_qty <= n:
        return "all"
    if n <= max(0, int(greedy_cap)):
        cur_mode = str(bank_state.get("withdraw_mode") or "1").strip().lower()
        if cur_mode == "1" and n <= 4:
            return "1"
        if n >= 10:
            return "10"
        if n >= 5:
            return "5"
        return "1"
    return str(n)


def _sort_loadout_delta_by_qty_bucket(
    missing_delta: Sequence[Tuple[str, int]],
    *,
    stored_x: Optional[int] = None,
    greedy_cap: int = GREEDY_BANK_WITHDRAW_MAX_QTY,
) -> List[Tuple[str, int]]:
    """Bucket-sort missing loadout items to minimize bottom-bar mode switches (1..4 -> 5 -> 6..40 -> X)."""
    def _key(pair: Tuple[str, int]) -> Tuple[int, int]:
        _name, q = pair
        if q <= 4:
            return (0, q)
        if q == 5:
            return (1, 5)
        if isinstance(stored_x, int) and stored_x == q:
            return (3, q)
        if q <= greedy_cap:
            return (2, -q)
        return (4, q)

    return sorted(missing_delta, key=_key)


def _bank_menu_set_custom_x_box(snap: Mapping[str, Any]) -> Optional[Tuple[int, int, int, int]]:
    menu = snap.get("menu") if isinstance(snap.get("menu"), Mapping) else {}
    if not menu.get("open"):
        return None
    for entry in (menu.get("entries") or []):
        if not isinstance(entry, Mapping):
            continue
        opt = str(entry.get("option") or "").strip().lower()
        if "set custom quantity" in opt or opt == "withdraw-x":
            box = entry.get("row_box") or entry.get("box")
            if isinstance(box, (list, tuple)) and len(box) >= 4 and int(box[2]) > 0 and int(box[3]) > 0:
                return (int(box[0]), int(box[1]), int(box[2]), int(box[3]))
    return None


def _execute_bank_configure_x(
    *,
    click_box: Sequence[int],
    desired_x: int,
    reader: Callable[[], Dict[str, Any]],
    exec_click: Callable[[ClickTarget, Mapping[str, Any]], Mapping[str, Any]],
    history: List[Dict[str, Any]],
    judge: Any,
    timeout_s: float,
) -> Dict[str, Any]:
    """Right-click `qty_x_box` -> click 'Set custom quantity' -> verify prompt_open."""
    vc_r = verified_click(
        ClickTarget(button="right", canvas_box=tuple(int(v) for v in click_box[:4]), label="bank:configure_x_rclick"),
        ["menu_open"],
        goal=f"open Set custom quantity menu for X={desired_x}",
        timeout_s=timeout_s,
        history=history,
        judge=judge,
        reader=reader,
        dispatcher=exec_click,
    )
    if vc_r.get("status") != "verified":
        return {"ok": False, "reason": "configure_x_menu_not_open", "vc": vc_r}
    menu_snap = dict(reader())
    row_box = _bank_menu_set_custom_x_box(menu_snap)
    if row_box is None:
        cancel_box = _bank_menu_cancel_box(menu_snap)
        if cancel_box is not None:
            verified_click(
                ClickTarget(button="left", canvas_box=cancel_box, label="bank:configure_x_cancel"),
                ["menu_closed"],
                goal="close bank menu",
                timeout_s=1.0,
                history=history,
                judge=None,
                reader=reader,
                dispatcher=exec_click,
            )
        return {"ok": False, "reason": "configure_x_menu_row_missing"}
    vc_row = verified_click(
        ClickTarget(button="left", canvas_box=row_box, label="bank:configure_x_select"),
        ["prompt_open"],
        goal=f"open custom X prompt for {desired_x}",
        timeout_s=timeout_s,
        history=history,
        judge=judge,
        reader=reader,
        dispatcher=exec_click,
    )
    return {"ok": vc_row.get("status") == "verified", "reason": "prompt_open" if vc_row.get("status") == "verified" else "configure_x_prompt_not_open", "vc": vc_row}


def _execute_verified_x_type(
    *,
    desired_x: int,
    snap: Mapping[str, Any],
    reader: Callable[[], Dict[str, Any]],
    key_fn: Callable[..., Dict[str, Any]],
    timeout_s: float,
) -> Dict[str, Any]:
    """Type custom X digits with readback verification before pressing Enter (stops AWT truncation)."""
    expected = str(int(desired_x))
    cur_snap = dict(snap)
    for attempt in range(2):
        res = key_fn(key=None, text=expected, enter=False, snap=cur_snap)
        after = _wait_after_key("bank", cur_snap, reader, timeout_s=min(timeout_s, 1.0))
        prompt = _open_input_prompt(after)
        if not prompt.get("open"):
            return {"ok": True, "reason": "prompt_already_submitted", "res": res, "tick": after.get("tick")}
        staged = str(prompt.get("value") or "").removesuffix("*").strip().replace(",", "")
        if staged == expected or attempt == 1:
            if staged != expected:
                return {"ok": False, "reason": f"x_type_truncated:{staged!r}_ne_{expected!r}", "res": res, "tick": after.get("tick")}
            res_enter = key_fn(key="Enter", text=None, enter=True, snap=after)
            after_enter = _wait_after_key("bank", after, reader, timeout_s=timeout_s)
            return {"ok": True, "reason": "x_submitted", "res": res_enter, "tick": after_enter.get("tick")}
        cur_snap = after
    return {"ok": False, "reason": "x_type_failed"}


def _is_crossing_obstacle(obs: Optional[Mapping[str, Any]]) -> bool:
    if not isinstance(obs, Mapping):
        return False
    kind = str(obs.get("kind") or "").strip().lower()
    name = str(obs.get("name") or "").strip()
    if _NON_DOOR_OBSTACLE_RE.search(name):
        return False
    if kind in ("door", "gate", "stair", "stairs", "ladder", "trapdoor", "plane", "crossing"):
        return True
    return bool(_CROSSING_OBJECT_RE.search(name))


def _effective_walk_lead(
    plan: Mapping[str, Any],
    pt: Optional[Tuple[int, int, int]],
    base_lead: int,
    *,
    fence_radius: int = CROSSING_FENCE_RADIUS_TILES,
) -> Tuple[int, bool]:
    """Roundtable crossing fence: clamp lead=0 within 4 tiles of a door/gate/stair/ladder/trapdoor."""
    for key in ("obstacle", "next_obstacle", "crossing", "upcoming_obstacle"):
        obs = plan.get(key)
        if _is_crossing_obstacle(obs):
            dist = _walk_obstacle_distance(obs, pt)
            if dist is None or dist <= fence_radius:
                return 0, True
    rem_obs = plan.get("obstacle_distance")
    if isinstance(rem_obs, (int, float)) and int(rem_obs) <= fence_radius:
        return 0, True
    return base_lead, False


def _parse_loadout_qty(raw_qty: Any) -> int:
    s = str(raw_qty).strip().casefold()
    if s in ("all", "fill", "max", "*"):
        return 28
    return max(1, int(s))


def _parse_bank_loadout(raw_loadout: Any) -> List[Tuple[str, int]]:
    """Parse 'Item A:4,Item B:all' into ordered [(name, qty), ...]."""
    if not raw_loadout:
        return []
    if isinstance(raw_loadout, Mapping):
        out: List[Tuple[str, int]] = []
        for k, v in raw_loadout.items():
            name = str(k).strip()
            qty = _parse_loadout_qty(v)
            if name:
                out.append((name, qty))
        return out
    out = []
    for part in str(raw_loadout).split(","):
        tok = part.strip()
        if not tok:
            continue
        if ":" in tok:
            name_s, qty_s = tok.rsplit(":", 1)
            name = name_s.strip()
            qty = _parse_loadout_qty(qty_s)
        else:
            name, qty = tok, 1
        if name:
            out.append((name, qty))
    return out


def _inventory_counts(snap: Mapping[str, Any]) -> Dict[str, int]:
    """Return casefolded item-name -> total quantity from a fresh snapshot."""
    counts: Dict[str, int] = {}
    for it in (snap.get("inventory") or []):
        if not isinstance(it, Mapping):
            continue
        name = str(it.get("name") or "").strip()
        if not name:
            continue
        qty = int(it.get("quantity") or it.get("qty") or 1)
        key = name.casefold()
        counts[key] = counts.get(key, 0) + max(1, qty)
    return counts


def _count_matching_inventory(counts: Mapping[str, int], want: str) -> int:
    total = 0
    for cand, qty in counts.items():
        if _item_name_matches(want, cand):
            total += qty
    return total


def _run_verified_bank_loadout(
    *,
    raw_loadout: Any,
    raw_keep: Any,
    max_steps: Optional[int],
    dry_run: bool,
    reader: Callable[[], Dict[str, Any]],
    planners: Mapping[str, Callable[..., Dict[str, Any]]],
    exec_click: Callable[[ClickTarget, Mapping[str, Any]], Mapping[str, Any]],
    exec_key: Optional[Callable[..., Dict[str, Any]]] = None,
    judge: Any,
    opts: Mapping[str, Any],
    t0: float,
) -> Dict[str, Any]:
    """Roundtable Ship-1: verified <=16-action bank loadout (no blanket Deposit-All, no bank re-layout, delta-only)."""
    loadout = _parse_bank_loadout(raw_loadout)
    if not loadout:
        return {"status": "escalated", "reason": "bank_loadout_empty", "mode": "bank"}
    keep_list = _parse_equip_items(raw_keep)
    key_fn = exec_key or _dispatch_key_or_text
    # Decouple 28-slot inventory capacity from multi-item UI step budget (search + withdraw + deposit).
    computed_cap = min(64, max(MAX_VERIFIED_BANK_LOADOUT_ACTIONS, 4 * len(loadout) + 12))
    action_cap = (
        min(64, max(1, int(max_steps)))
        if max_steps is not None
        else computed_cap
    )
    history: List[Dict[str, Any]] = []
    search_clicks_for: Dict[str, int] = {}
    typed_search_for: Dict[str, int] = {}

    snap0 = dict(reader())
    if not (snap0.get("bank") or {}).get("open"):
        return {
            "status": "escalated",
            "reason": "bank_not_open",
            "mode": "bank",
            "tick": snap0.get("tick"),
            "history": history,
            "elapsed_ms": round((time.monotonic() - t0) * 1000, 1),
        }
    initial_counts = _inventory_counts(snap0)
    protected_present = [
        k for k in keep_list if _count_matching_inventory(initial_counts, k) > 0
    ]

    def _compute_state(snap: Mapping[str, Any]) -> Tuple[List[Tuple[str, int]], List[str], List[str]]:
        counts = _inventory_counts(snap)
        missing_delta: List[Tuple[str, int]] = []
        for want_name, want_qty in loadout:
            have = _count_matching_inventory(counts, want_name)
            if have < want_qty:
                missing_delta.append((want_name, want_qty - have))
        lost_protected = [
            k for k in protected_present if _count_matching_inventory(counts, k) <= 0
        ]
        extras: List[str] = []
        for it in (snap.get("inventory") or []):
            if not isinstance(it, Mapping):
                continue
            cname = str(it.get("name") or "").strip()
            if not cname:
                continue
            in_loadout = any(_item_name_matches(w, cname) for w, _ in loadout)
            in_keep = any(_item_name_matches(k, cname) for k in keep_list)
            if not in_loadout and not in_keep and cname not in extras:
                extras.append(cname)
        return missing_delta, lost_protected, extras

    for step_idx in range(1, action_cap + 1):
        snap = dict(reader())
        bank_state = dict(snap.get("bank") or {})
        if not bank_state.get("open"):
            missing_delta, lost_protected, extras = _compute_state(snap)
            return {
                "status": "escalated",
                "reason": "bank_closed_mid_loadout",
                "mode": "bank",
                "tick": snap.get("tick"),
                "missing_delta": [{"item": n, "qty": q} for n, q in missing_delta],
                "lost_protected": lost_protected,
                "steps_executed": len(history),
                "history": history,
                "elapsed_ms": round((time.monotonic() - t0) * 1000, 1),
            }

        missing_delta, lost_protected, extras = _compute_state(snap)
        if lost_protected:
            return {
                "status": "escalated",
                "reason": "protected_item_missing",
                "mode": "bank",
                "tick": snap.get("tick"),
                "lost_protected": lost_protected,
                "missing_delta": [{"item": n, "qty": q} for n, q in missing_delta],
                "steps_executed": len(history),
                "history": history,
                "elapsed_ms": round((time.monotonic() - t0) * 1000, 1),
            }

        # Postcondition: ReadyToLeave => fresh observation matches requested counts & retains protected items.
        if not missing_delta and not extras:
            return {
                "status": "completed",
                "reason": "ready_to_leave",
                "mode": "bank",
                "tick": snap.get("tick"),
                "retained_protected": protected_present,
                "steps_executed": len(history),
                "history": history,
                "elapsed_ms": round((time.monotonic() - t0) * 1000, 1),
            }

        # Step A: deposit one unprotected non-loadout item (never blanket Deposit-All)
        if extras:
            dep_item = extras[0]
            plan = planners["bank"](
                bank_state,
                snap.get("inventory") or [],
                action="deposit",
                item=dep_item,
                qty="all",
            )
            step_kind, step_item, step_qty = "deposit_extra", dep_item, "all"
        else:
            # Step B: bucket-sort missing deltas and withdraw via greedy {10,5,1} (avoiding X prompts for <=40)
            sorted_delta = _sort_loadout_delta_by_qty_bucket(
                missing_delta,
                stored_x=bank_state.get("withdraw_x_value") if isinstance(bank_state.get("withdraw_x_value"), int) else None,
            )
            w_item, w_qty = sorted_delta[0]
            eff_qty = _choose_bank_withdraw_qty(w_qty, bank_state, item=w_item)
            plan = planners["bank"](
                bank_state,
                snap.get("inventory") or [],
                action="withdraw",
                item=w_item,
                qty=eff_qty,
            )
            step_kind, step_item, step_qty = "withdraw_delta", w_item, eff_qty

        if dry_run:
            return {
                "status": "dry_run",
                "reason": step_kind,
                "mode": "bank",
                "tick": snap.get("tick"),
                "next_action": {"kind": step_kind, "item": step_item, "qty": step_qty, "plan": plan},
                "missing_delta": [{"item": n, "qty": q} for n, q in missing_delta],
                "extras": extras,
                "retained_protected": protected_present,
                "elapsed_ms": round((time.monotonic() - t0) * 1000, 1),
            }

        plan_status = str(plan.get("status") or "").lower()
        if plan_status == "configure_x":
            x_box = plan.get("click_box") or (bank_state.get("controls") or {}).get("qty_x_box")
            desired_x = int(plan.get("desired_x") or (int(step_qty) if str(step_qty).isdigit() else 1))
            if not x_box:
                return {
                    "status": "escalated",
                    "reason": "loadout_unclickable:configure_x",
                    "mode": "bank",
                    "tick": snap.get("tick"),
                    "missing_delta": [{"item": n, "qty": q} for n, q in missing_delta],
                    "extras": extras,
                    "plan": plan,
                    "steps_executed": len(history),
                    "history": history,
                    "elapsed_ms": round((time.monotonic() - t0) * 1000, 1),
                }
            cx = _execute_bank_configure_x(
                click_box=x_box,
                desired_x=desired_x,
                reader=reader,
                exec_click=exec_click,
                history=history,
                judge=judge,
                timeout_s=float(opts.get("timeout", 2.0)),
            )
            history.append({"step": step_idx, "kind": step_kind, "status": "configure_x", "item": step_item, "desired_x": desired_x, "verified": bool(cx.get("ok")), "tick": snap.get("tick")})
            if cx.get("ok"):
                continue
            return {
                "status": "escalated",
                "reason": str(cx.get("reason") or "configure_x_failed"),
                "mode": "bank",
                "tick": snap.get("tick"),
                "missing_delta": [{"item": n, "qty": q} for n, q in missing_delta],
                "extras": extras,
                "steps_executed": len(history),
                "history": history,
                "elapsed_ms": round((time.monotonic() - t0) * 1000, 1),
            }

        if plan_status == "type_x_quantity":
            desired_x = int(plan.get("desired_x") or (int(step_qty) if str(step_qty).isdigit() else 1))
            tx = _execute_verified_x_type(
                desired_x=desired_x,
                snap=snap,
                reader=reader,
                key_fn=key_fn,
                timeout_s=float(opts.get("timeout", 1.5)),
            )
            history.append({"step": step_idx, "kind": step_kind, "status": "type_x_quantity", "item": step_item, "desired_x": desired_x, "verified": bool(tx.get("ok")), "tick": tx.get("tick", snap.get("tick"))})
            if tx.get("ok"):
                continue
            return {
                "status": "escalated",
                "reason": str(tx.get("reason") or "type_x_quantity_failed"),
                "mode": "bank",
                "tick": snap.get("tick"),
                "missing_delta": [{"item": n, "qty": q} for n, q in missing_delta],
                "extras": extras,
                "steps_executed": len(history),
                "history": history,
                "elapsed_ms": round((time.monotonic() - t0) * 1000, 1),
            }

        if plan_status in ("search_bank", "type_bank_search"):
            query = _sanitize_bank_search_query(plan.get("query") or plan.get("text") or step_item or "")
            item_key = step_item.casefold()
            prompt = _bank_search_prompt(snap)
            already_typed = typed_search_for.get(item_key, 0) > 0
            prior_clicks = search_clicks_for.get(item_key, 0)

            if prompt and query:
                staged = str(prompt.get("value") or "").removesuffix("*").strip().lower()
                if already_typed and staged == query.lower():
                    return {
                        "status": "escalated",
                        "reason": "bank_item_not_found_after_search",
                        "mode": "bank",
                        "tick": snap.get("tick"),
                        "missing_delta": [{"item": n, "qty": q} for n, q in missing_delta],
                        "extras": extras,
                        "lost_protected": lost_protected,
                        "plan": plan,
                        "steps_executed": len(history),
                        "history": history,
                        "elapsed_ms": round((time.monotonic() - t0) * 1000, 1),
                    }
                try:
                    res = key_fn(key=None, text=query, enter=True, snap=snap)
                except ValueError as exc:
                    return {
                        "status": "escalated",
                        "reason": "key_dispatch_refused:type_bank_search",
                        "detail": str(exc),
                        "mode": "bank",
                        "tick": snap.get("tick"),
                        "missing_delta": [{"item": n, "qty": q} for n, q in missing_delta],
                        "extras": extras,
                        "lost_protected": lost_protected,
                        "steps_executed": len(history),
                        "history": history,
                        "elapsed_ms": round((time.monotonic() - t0) * 1000, 1),
                    }
                after_key = _wait_after_key("bank", snap, reader, timeout_s=float(opts.get("timeout", 1.2)))
                typed_search_for[item_key] = typed_search_for.get(item_key, 0) + 1
                history.append({
                    "step": step_idx,
                    "kind": step_kind,
                    "status": "type_bank_search",
                    "item": step_item,
                    "qty": step_qty,
                    "text": query,
                    "res": res,
                    "verified": True,
                    "tick": after_key.get("tick"),
                })
                continue

            if already_typed:
                return {
                    "status": "escalated",
                    "reason": "bank_item_not_found_after_search",
                    "mode": "bank",
                    "tick": snap.get("tick"),
                    "missing_delta": [{"item": n, "qty": q} for n, q in missing_delta],
                    "extras": extras,
                    "lost_protected": lost_protected,
                    "plan": plan,
                    "steps_executed": len(history),
                    "history": history,
                    "elapsed_ms": round((time.monotonic() - t0) * 1000, 1),
                }
            if prior_clicks >= 2:
                return {
                    "status": "escalated",
                    "reason": "bank_search_prompt_not_open",
                    "mode": "bank",
                    "tick": snap.get("tick"),
                    "missing_delta": [{"item": n, "qty": q} for n, q in missing_delta],
                    "extras": extras,
                    "lost_protected": lost_protected,
                    "plan": plan,
                    "steps_executed": len(history),
                    "history": history,
                    "elapsed_ms": round((time.monotonic() - t0) * 1000, 1),
                }

            search_box = plan.get("click_box") or (bank_state.get("controls") or {}).get("search_box")
            if not search_box:
                return {
                    "status": "escalated",
                    "reason": "loadout_unclickable:search_bank",
                    "mode": "bank",
                    "tick": snap.get("tick"),
                    "missing_delta": [{"item": n, "qty": q} for n, q in missing_delta],
                    "extras": extras,
                    "plan": plan,
                    "steps_executed": len(history),
                    "history": history,
                    "elapsed_ms": round((time.monotonic() - t0) * 1000, 1),
                }
            vc = verified_click(
                ClickTarget(button="left", canvas_box=tuple(search_box[:4]), label=f"bank:search_bank:{step_item}"),
                ["prompt_open"],
                goal=f"search bank for {step_item}",
                timeout_s=float(opts.get("timeout", 2.0)),
                history=history,
                judge=judge,
                reader=reader,
                dispatcher=exec_click,
            )
            search_clicks_for[item_key] = prior_clicks + 1
            history.append({
                "step": step_idx,
                "kind": step_kind,
                "status": "search_bank",
                "item": step_item,
                "qty": step_qty,
                "verified": vc.get("status") == "verified",
                "tick": snap.get("tick"),
            })
            # Click #1 may clear an active prior search filter without opening a new prompt;
            # allow 1 retry (click #2) to open the fresh prompt before failing closed.
            if vc.get("status") == "verified" or search_clicks_for[item_key] < 2:
                continue
            after = dict(reader())
            rem_delta, lost_after, extras_after = _compute_state(after)
            return {
                "status": "escalated",
                "reason": "bank_search_prompt_not_open",
                "mode": "bank",
                "tick": after.get("tick"),
                "missing_delta": [{"item": n, "qty": q} for n, q in rem_delta],
                "extras": extras_after,
                "lost_protected": lost_after,
                "steps_executed": len(history),
                "history": history,
                "elapsed_ms": round((time.monotonic() - t0) * 1000, 1),
            }

        click_box = plan.get("click_box")
        if not click_box:
            return {
                "status": "escalated",
                "reason": f"loadout_unclickable:{plan.get('status') or step_kind}",
                "mode": "bank",
                "tick": snap.get("tick"),
                "missing_delta": [{"item": n, "qty": q} for n, q in missing_delta],
                "extras": extras,
                "plan": plan,
                "steps_executed": len(history),
                "history": history,
                "elapsed_ms": round((time.monotonic() - t0) * 1000, 1),
            }

        button = str(plan.get("button") or "left").lower()
        wait_preds = (
            ["any_ui_delta"]
            if plan_status in ("set_quantity_mode", "toggle_note", "open_search", "select_tab", "scroll_down", "scroll_up")
            else ["inv_delta", "menu_open"]
        )
        vc = verified_click(
            ClickTarget(button=button, canvas_box=tuple(click_box[:4]), label=f"bank:{step_kind}:{step_item}"),
            wait_preds,
            goal=f"{step_kind} {step_item} x{step_qty}",
            timeout_s=float(opts.get("timeout", 2.0)),
            history=history,
            judge=judge,
            reader=reader,
            dispatcher=exec_click,
        )
        history.append({
            "step": step_idx,
            "kind": step_kind,
            "item": step_item,
            "qty": step_qty,
            "verified": vc.get("status") == "verified",
            "tick": snap.get("tick"),
        })
        if vc.get("status") != "verified":
            # Partial batch: stop cleanly & report exact remaining delta; never blind-replay!
            after = dict(reader())
            rem_delta, lost_after, extras_after = _compute_state(after)
            return {
                "status": "escalated",
                "reason": "partial_loadout_batch",
                "mode": "bank",
                "tick": after.get("tick"),
                "missing_delta": [{"item": n, "qty": q} for n, q in rem_delta],
                "extras": extras_after,
                "lost_protected": lost_after,
                "steps_executed": len(history),
                "history": history,
                "elapsed_ms": round((time.monotonic() - t0) * 1000, 1),
            }

    final_snap = dict(reader())
    rem_delta, lost_after, extras_after = _compute_state(final_snap)
    if not rem_delta and not extras_after and not lost_after:
        return {
            "status": "completed",
            "reason": "ready_to_leave",
            "mode": "bank",
            "tick": final_snap.get("tick"),
            "retained_protected": protected_present,
            "steps_executed": len(history),
            "history": history,
            "elapsed_ms": round((time.monotonic() - t0) * 1000, 1),
        }
    return {
        "status": "step_limit_reached",
        "reason": f"loadout_cap_{action_cap}_reached",
        "mode": "bank",
        "tick": final_snap.get("tick"),
        "missing_delta": [{"item": n, "qty": q} for n, q in rem_delta],
        "extras": extras_after,
        "lost_protected": lost_after,
        "steps_executed": len(history),
        "history": history,
        "elapsed_ms": round((time.monotonic() - t0) * 1000, 1),
    }


def _is_shortcut_behind_player(
    obs: Mapping[str, Any],
    player_tile: Optional[Sequence[int]],
    dest_tile: Optional[Sequence[int]],
) -> bool:
    """CRN-validated filter (100% GE post-exit ignored, 0% sideways approach missed):
    return True iff a shortcut obstacle lies clearly behind the player relative to `dest_tile`
    (`cos < -0.35` AND `dist(obs, dest) > dist(player, dest) + 2.5`)."""
    if not isinstance(obs, Mapping) or not player_tile or not dest_tile:
        return False
    ot = obs.get("tile")
    if not isinstance(ot, (list, tuple)) or len(ot) < 2:
        return False
    if len(ot) >= 3 and len(player_tile) >= 3 and int(ot[2]) != int(player_tile[2]):
        return False
    if len(dest_tile) >= 3 and len(player_tile) >= 3 and int(dest_tile[2]) != int(player_tile[2]):
        return False
    px, py = float(player_tile[0]), float(player_tile[1])
    ox, oy = float(ot[0]), float(ot[1])
    dx, dy = float(dest_tile[0]), float(dest_tile[1])
    vx_o, vy_o = ox - px, oy - py
    vx_d, vy_d = dx - px, dy - py
    n_o = (vx_o * vx_o + vy_o * vy_o) ** 0.5
    n_d = (vx_d * vx_d + vy_d * vy_d) ** 0.5
    if n_o < 1e-6 or n_d < 1e-6:
        return False
    cos_val = (vx_o * vx_d + vy_o * vy_d) / (n_o * n_d)
    d_obs = ((dx - ox) ** 2 + (dy - oy) ** 2) ** 0.5
    return cos_val < -0.35 and d_obs > (n_d + 2.5)


def _walk_obstacle_distance(obs: Mapping[str, Any], pt: Optional[Tuple[int, int, int]]) -> Optional[int]:
    d = obs.get("distance")
    if isinstance(d, (int, float)):
        return int(d)
    tile = obs.get("tile")
    if pt is not None and isinstance(tile, (list, tuple)) and len(tile) >= 2:
        try:
            return max(abs(int(tile[0]) - int(pt[0])), abs(int(tile[1]) - int(pt[1])))
        except (TypeError, ValueError):
            return None
    return None


def _chat_texts(snap: Mapping[str, Any]) -> List[str]:
    out: List[str] = []
    for entry in (snap.get("recent_chat") or []):
        if isinstance(entry, Mapping):
            txt = str(entry.get("text") or entry.get("message") or "").strip()
        else:
            txt = str(entry or "").strip()
        if txt:
            out.append(txt)
    return out


def _parse_walk_dest_tile(raw_dest: Any) -> Optional[Tuple[int, int, int]]:
    if isinstance(raw_dest, (list, tuple)) and len(raw_dest) >= 2:
        try:
            return (int(raw_dest[0]), int(raw_dest[1]), int(raw_dest[2]) if len(raw_dest) >= 3 else 0)
        except (TypeError, ValueError):
            return None
    if isinstance(raw_dest, str):
        parts = [p.strip() for p in raw_dest.split(",") if p.strip()]
        if len(parts) in (2, 3):
            try:
                return (int(parts[0]), int(parts[1]), int(parts[2]) if len(parts) == 3 else 0)
            except ValueError:
                return None
    return None


def _check_walk_admission_gate(
    snap: Mapping[str, Any],
    raw_dest: Any,
    *,
    opts: Mapping[str, Any],
) -> Optional[Dict[str, Any]]:
    """Mechanically enforce Phase 2 Pre-Edge Admission Gate when walking INTO a danger zone.

    Never blocks walking inside or OUT of a zone the player is already inside!
    """
    dest_tile = _parse_walk_dest_tile(raw_dest)
    if dest_tile is None:
        return None
    pl = snap.get("player") if isinstance(snap.get("player"), Mapping) else {}
    raw_pt = pl.get("tile")
    if isinstance(raw_pt, (list, tuple)) and len(raw_pt) >= 2:
        player_tile = (int(raw_pt[0]), int(raw_pt[1]), int(raw_pt[2]) if len(raw_pt) >= 3 else 0)
    elif pl.get("x") is not None and pl.get("y") is not None:
        player_tile = (int(pl["x"]), int(pl["y"]), int(pl.get("plane") or 0))
    else:
        return None

    try:
        try:
            from . import admission_gate, state_ledger
        except ImportError:
            import admission_gate  # type: ignore[no-redef]
            import state_ledger  # type: ignore[no-redef]
    except Exception:
        return None

    contract_id = admission_gate.infer_contract_for_crossing(player_tile, dest_tile)
    if not contract_id:
        return None
    contract = admission_gate.ENCOUNTER_CONTRACTS.get(contract_id)
    if contract is None or contract.danger_tier < 1:
        return None
    # Never trap the player inside a danger zone: only gate ENTERING from outside!
    if admission_gate._in_any_bounds(player_tile, contract.danger_bounds):
        return None

    ledger = opts.get("ledger")
    if ledger is None:
        ledger = state_ledger.StateLedger(":memory:")
    tick = int(snap.get("tick") or 0)
    cbt = snap.get("combat") if isinstance(snap.get("combat"), Mapping) else {}
    vars_payload = None
    if cbt.get("autocast_spell") is not None:
        vars_payload = {"varbits": {"276": int(cbt["autocast_spell"])}}
    rec_snap: Dict[str, Any] = dict(snap)
    if "equipment" not in rec_snap:
        equip_reader = opts.get("equipment_reader")
        fetched_eq: Any = None
        if callable(equip_reader):
            try:
                raw_eq = equip_reader()
                if isinstance(raw_eq, Mapping) and "equipment" in raw_eq:
                    fetched_eq = raw_eq["equipment"]
                elif isinstance(raw_eq, (list, Mapping)):
                    fetched_eq = raw_eq
            except Exception:
                fetched_eq = None
        rec_snap["equipment"] = fetched_eq if fetched_eq is not None else []
    bank_payload = rec_snap.get("bank_cache") if isinstance(rec_snap.get("bank_cache"), Mapping) else None
    ledger.reconcile_rpc_snapshot(
        rec_snap,
        bank=bank_payload,
        vars_payload=vars_payload,
        source="fast_step_admission",
    )
    epoch = int(cua_backend.get_fencing_epoch()) if hasattr(cua_backend, "get_fencing_epoch") else 1
    decision = admission_gate.evaluate_crossing_admission(
        contract_id,
        ledger,
        current_tick=tick,
        fencing_epoch=epoch,
        player_tile=player_tile,
        crossing_dest_tile=dest_tile,
    )
    if decision.admitted:
        return None
    return {
        "ok": False,
        "status": "admission_denied",
        "mode": "walk",
        "contract_id": decision.contract_id,
        "danger_tier": decision.danger_tier,
        "reason": decision.reason,
        "action": decision.action,
        "missing_supplies": list(decision.missing_supplies),
        "gp_floor_overridden": decision.gp_floor_overridden,
        "estimated_restock_cost_gp": decision.estimated_restock_cost_gp,
        "diagnostics": dict(decision.diagnostics),
        "hops_executed": 0,
    }


def _run_walk_steps(
    *,
    max_steps: int,
    dry_run: bool,
    reader: Callable[[], Dict[str, Any]],
    dispatcher: Optional[Callable[[ClickTarget, Mapping[str, Any]], Mapping[str, Any]]],
    batch_dispatcher: Optional[Callable[..., Dict[str, Any]]],
    t0: float,
    opts: Mapping[str, Any],
) -> Dict[str, Any]:
    """Tier-0 continuous lookahead walker: loops multi-hop minimap/canvas clicks in 1 tool call."""
    hop_tiles = max(1, min(14, int(opts.get("hop", 14) or 14)))
    lead_tiles = max(0, min(12, int(opts.get("lead", 5) if opts.get("lead") is not None else 5)))
    arrive_radius = max(0, min(10, int(opts.get("arrive", 3) if opts.get("arrive") is not None else 3)))
    poll_interval_s = max(0.05, float(opts.get("poll_interval_s", 0.25)))
    hop_timeout_s = max(0.2, float(opts.get("hop_timeout_s", 8.0)))
    time_budget_s = max(1.0, float(opts.get("time_budget_s", 22.0) if opts.get("time_budget_s") is not None else 22.0))
    clock = opts.get("clock") or time.monotonic
    sleeper = opts.get("sleeper") or time.sleep
    walk_start = clock()
    walk_deadline = walk_start + time_budget_s
    _tick_clock = TickClock()

    raw_dest = opts.get("dest") if opts.get("dest") is not None else opts.get("target")
    if raw_dest is None or str(raw_dest).strip() == "":
        return {"status": "escalated", "reason": "walk_requires_dest", "mode": "walk"}

    hop_planner = opts.get("hop_planner")
    entities_reader = opts.get("entities_reader")
    owned_backend = None
    if hop_planner is None:
        _ensure_osrs_terminal_src()
        from osrs_terminal.backend import LiveBackend

        owned_backend = LiveBackend(mode="rpc", wikisync=False)
        hop_planner = lambda d, **kw: owned_backend.next_hop(d, **kw)
        if entities_reader is None:
            entities_reader = lambda: (owned_backend.entities(radius=12, actionable=True, limit=12).get("objects") or [])

    history: List[Dict[str, Any]] = []
    hops_done = 0
    no_progress_hops = 0
    best_dist_seen: Optional[int] = None
    hop_end_tiles: List[Tuple[int, int, int]] = []
    minimap_stalled = False
    total_polls = 0
    moving_polls = 0
    door_attempts_by_tile: Dict[Tuple[int, int, int], int] = {}
    doors_opened_total = 0
    max_open_attempts_per_tile = max(1, int(opts.get("max_open_attempts_per_tile", 2)))
    max_doors_per_walk = max(0, int(opts.get("max_doors_per_walk", 3)))
    force_admit = bool(opts.get("force_admit") or opts.get("kite") or dry_run)
    admission_checked = False

    def _moving_ratio() -> float:
        return round(moving_polls / total_polls, 3) if total_polls > 0 else 0.0

    try:
        for step_idx in range(1, max(1, min(40, int(max_steps))) + 1):
            t_r = time.perf_counter()
            snap = dict(reader())
            _tick_clock.observe(snap, now=clock())
            rpc_ms = round((time.perf_counter() - t_r) * 1000, 2)
            stale_ms = snap.get("stale_ms")
            if not snap.get("logged_in"):
                return {
                    "status": "escalated", "reason": "not_logged_in", "mode": "walk",
                    "hops_executed": hops_done, "rpc_latency_ms": rpc_ms, "history": history,
                }
            if isinstance(stale_ms, (int, float)) and stale_ms > 2000:
                return {
                    "status": "escalated", "reason": f"stale_rpc_{int(stale_ms)}ms", "mode": "walk",
                    "hops_executed": hops_done, "rpc_latency_ms": rpc_ms, "history": history,
                }

            allow_low_hp = bool(opts.get("allow_low_hp") or opts.get("kite"))
            # Cutover 1: Mechanical pre-edge Expedition Admission Gate for entering DANGER_TIER >= 1 zones.
            # Never blocks walking OUT of a zone the player is already inside!
            if not admission_checked and not force_admit:
                admission_checked = True
                adm_block = _check_walk_admission_gate(snap, raw_dest, opts=opts)
                if adm_block is not None:
                    return adm_block
            safety = _walk_safety_interrupt(snap, allow_low_hp=allow_low_hp)
            if safety is not None:
                return {
                    "status": "safety_interrupt",
                    "reason": safety,
                    "mode": "walk",
                    "tick": snap.get("tick"),
                    "player_tile": list(_player_tile(snap) or []),
                    "hops_executed": hops_done,
                    "moving_ratio": _moving_ratio(),
                    "history": history,
                    "elapsed_ms": round((time.monotonic() - t0) * 1000, 1),
                }

            pt = _player_tile(snap)
            dest_arg, goal_tuple = _parse_walk_dest(raw_dest, current_plane=pt[2] if pt else 0)
            if step_idx > 1 and clock() >= walk_deadline:
                return {
                    "status": "time_budget_reached",
                    "reason": f"walk_time_budget_{int(round(time_budget_s))}s",
                    "mode": "walk",
                    "tick": snap.get("tick"),
                    "player_tile": list(pt) if pt else None,
                    "dest": list(goal_tuple) if goal_tuple else None,
                    "dest_remaining": _snap_dest_remaining(snap),
                    "remaining_tiles_to_goal": _chebyshev_to_goal(pt, goal_tuple),
                    "hops_executed": hops_done,
                    "moving_ratio": _moving_ratio(),
                    "history": history,
                    "elapsed_ms": round((clock() - walk_start) * 1000, 1),
                }
            if pt is not None and goal_tuple is not None and pt[2] == goal_tuple[2]:
                rem_goal = max(abs(goal_tuple[0] - pt[0]), abs(goal_tuple[1] - pt[1]))
                if rem_goal <= arrive_radius:
                    return {
                        "status": "completed",
                        "reason": "arrived",
                        "mode": "walk",
                        "tick": snap.get("tick"),
                        "player_tile": list(pt),
                        "dest": list(goal_tuple),
                        "remaining_tiles_to_goal": rem_goal,
                        "hops_executed": hops_done,
                        "moving_ratio": _moving_ratio(),
                        "history": history,
                        "elapsed_ms": round((time.monotonic() - t0) * 1000, 1),
                    }

            plan = dict(hop_planner(dest_arg, hop_tiles=hop_tiles, lead_tiles=lead_tiles, arrive_radius=arrive_radius))
            effective_lead, crossing_fenced = _effective_walk_lead(plan, pt, lead_tiles)
            p_status = str(plan.get("status") or "").lower()
            plan_dest = plan.get("dest")
            if goal_tuple is None and isinstance(plan_dest, (list, tuple)) and len(plan_dest) >= 3:
                goal_tuple = (int(plan_dest[0]), int(plan_dest[1]), int(plan_dest[2]))
            canvas_size = (snap.get("window") or {}).get("canvas_size") or [765, 503]

            if p_status == "arrived":
                return {
                    "status": "completed",
                    "reason": "arrived",
                    "mode": "walk",
                    "tick": snap.get("tick"),
                    "player_tile": list(pt) if pt else plan.get("player_tile"),
                    "dest": list(goal_tuple) if goal_tuple else plan.get("dest"),
                    "remaining_tiles_to_goal": plan.get("remaining_tiles_to_goal", 0),
                    "hops_executed": hops_done,
                    "moving_ratio": _moving_ratio(),
                    "history": history,
                    "elapsed_ms": round((time.monotonic() - t0) * 1000, 1),
                }

            if p_status == "obstacle":
                obs = _enrich_obstacle_box(plan.get("obstacle") or {}, canvas_size)
                obs_kind = str(obs.get("kind") or "").lower()
                obs_name = str(obs.get("name") or "")
                obs_dist = _walk_obstacle_distance(obs, pt)
                is_non_door = bool(_NON_DOOR_OBSTACLE_RE.search(obs_name))
                is_far_door = obs_kind == "door" and isinstance(obs_dist, int) and obs_dist > 5
                is_off_viewport = obs.get("in_viewport") is False or obs.get("click_box") is None

                # CRN-verified post-exit shortcut bypass (cos < -0.35 & farther from dest by >2.5 tiles).
                if obs_kind == "shortcut" and _is_shortcut_behind_player(obs, pt, goal_tuple):
                    if _hop_click_box(plan, canvas_size) is not None:
                        p_status = "queue_next_hop"
                        effective_lead, crossing_fenced = lead_tiles, False
                    elif not dry_run and pt is not None and goal_tuple is not None:
                        vx, vy = float(goal_tuple[0] - pt[0]), float(goal_tuple[1] - pt[1])
                        dist_g = (vx * vx + vy * vy) ** 0.5
                        step_len = min(float(max(6, min(hop_tiles, 12))), dist_g)
                        bypassed = False
                        if dist_g > 0.5:
                            sx = int(round(pt[0] + vx * step_len / dist_g))
                            sy = int(round(pt[1] + vy * step_len / dist_g))
                            try:
                                projector = opts.get("projector")
                                if projector is None:
                                    projector = cua_backend.RpcHttpClient(timeout=0.8).project
                                pr = projector([(sx, sy, int(pt[2]))])
                                projs = pr.get("projections") if isinstance(pr, Mapping) else None
                                p0 = projs[0] if isinstance(projs, list) and projs and isinstance(projs[0], Mapping) else None
                                mp = p0.get("minimap_point") if p0 and p0.get("on_minimap") else None
                                if isinstance(mp, (list, tuple)) and len(mp) >= 2:
                                    mx, my = int(round(float(mp[0]))), int(round(float(mp[1])))
                                    active_disp = dispatcher or cua_dispatcher
                                    active_disp(ClickTarget(box=[max(0, mx - 2), max(0, my - 2), 4, 4], button="left"), snap)
                                    hops_done += 1
                                    history.append({"step": step_idx, "status": "bypass_behind_shortcut", "waypoint": [sx, sy, int(pt[2])], "obstacle": obs_name, "tick": snap.get("tick")})
                                    sleeper(1.2)
                                    bypassed = True
                            except Exception:
                                pass
                        if bypassed:
                            continue
                        return {
                            "status": "obstacle",
                            "reason": f"blocked_by_{obs.get('kind') or 'obstacle'}",
                            "mode": "walk",
                            "tick": snap.get("tick"),
                            "player_tile": list(pt) if pt else plan.get("player_tile"),
                            "dest": list(goal_tuple) if goal_tuple else plan.get("dest"),
                            "obstacle": obs,
                            "hops_executed": hops_done,
                            "moving_ratio": _moving_ratio(),
                            "history": history,
                            "elapsed_ms": round((time.monotonic() - t0) * 1000, 1),
                        }
                    else:
                        return {
                            "status": "obstacle",
                            "reason": f"blocked_by_{obs.get('kind') or 'obstacle'}",
                            "mode": "walk",
                            "tick": snap.get("tick"),
                            "player_tile": list(pt) if pt else plan.get("player_tile"),
                            "dest": list(goal_tuple) if goal_tuple else plan.get("dest"),
                            "obstacle": obs,
                            "hops_executed": hops_done,
                            "moving_ratio": _moving_ratio(),
                            "history": history,
                            "elapsed_ms": round((time.monotonic() - t0) * 1000, 1),
                        }
                # Pareto B3 + Muse Rank 4: skip false blocked_by_door on chests/crates, far doors (dist > 5), or off-viewport obstacles.
                elif obs_kind == "door" and (is_non_door or is_far_door or is_off_viewport):
                    if _hop_click_box(plan, canvas_size) is not None:
                        p_status = "queue_next_hop"
                        # Filtered non-door / far-door must not keep crossing_fenced lead=0!
                        effective_lead, crossing_fenced = lead_tiles, False
                    else:
                        return {
                            "status": "obstacle",
                            "reason": "filtered_non_door_or_far_obstacle",
                            "mode": "walk",
                            "tick": snap.get("tick"),
                            "player_tile": list(pt) if pt else plan.get("player_tile"),
                            "dest": list(goal_tuple) if goal_tuple else plan.get("dest"),
                            "obstacle": obs,
                            "hops_executed": hops_done,
                            "moving_ratio": _moving_ratio(),
                            "history": history,
                            "elapsed_ms": round((time.monotonic() - t0) * 1000, 1),
                        }
                elif (
                    not dry_run
                    and obs_kind == "door"
                    and not is_non_door
                    and (obs_dist is None or obs_dist <= 5)
                    and obs.get("click_box") is not None
                    and doors_opened_total < max_doors_per_walk
                ):
                    obs_tile = obs.get("tile")
                    door_key = (
                        (int(obs_tile[0]), int(obs_tile[1]), int(obs_tile[2]) if len(obs_tile) >= 3 else 0)
                        if isinstance(obs_tile, (list, tuple)) and len(obs_tile) >= 2
                        else (int(obs.get("id") or 0), 0, 0)
                    )
                    attempts = door_attempts_by_tile.get(door_key, 0)
                    if attempts >= max_open_attempts_per_tile:
                        return {
                            "status": "obstacle",
                            "reason": "door_locked",
                            "mode": "walk",
                            "tick": snap.get("tick"),
                            "player_tile": list(pt) if pt else plan.get("player_tile"),
                            "dest": list(goal_tuple) if goal_tuple else plan.get("dest"),
                            "obstacle": obs,
                            "door_attempts": attempts,
                            "doors_opened": doors_opened_total,
                            "hops_executed": hops_done,
                            "moving_ratio": _moving_ratio(),
                            "history": history,
                            "elapsed_ms": round((time.monotonic() - t0) * 1000, 1),
                        }
                    door_box = list(obs["click_box"])
                    before_chat = _chat_texts(snap)
                    before_door_tick = snap.get("tick")
                    if batch_dispatcher is not None:
                        batch_dispatcher([{"action": "click_box", "box": door_box}])
                    elif dispatcher is not None:
                        dispatcher(ClickTarget(button="left", canvas_box=tuple(door_box), label=f"walk:open_door:{obs_name}"), snap)
                    else:
                        cua_backend.run_steps([{"action": "click_box", "box": door_box}], delay_ms=0, foreground_fallback=True)
                    door_attempts_by_tile[door_key] = attempts + 1
                    # Poll 1-2 ticks after click to detect locked-door chat or tile progression.
                    door_deadline = min(clock() + 1.5, walk_deadline)
                    after_door = snap
                    door_locked_chat = False
                    for dpoll in range(6):
                        if dpoll > 0:
                            sleeper(min(poll_interval_s, 0.25))
                        after_door = dict(reader())
                        cur_chat = _chat_texts(after_door)
                        new_chat = cur_chat[len(before_chat):] if len(cur_chat) >= len(before_chat) else cur_chat
                        if any(_LOCKED_DOOR_CHAT_RE.search(c) for c in new_chat):
                            door_locked_chat = True
                            break
                        after_tick = after_door.get("tick")
                        if (
                            isinstance(before_door_tick, int)
                            and isinstance(after_tick, int)
                            and after_tick >= before_door_tick + 2
                        ) or clock() >= door_deadline:
                            break
                    history.append({
                        "step": step_idx,
                        "status": "auto_open_door",
                        "door_name": obs_name,
                        "door_tile": list(door_key),
                        "attempt": attempts + 1,
                        "click_box": door_box,
                        "locked_chat": door_locked_chat,
                        "tick": after_door.get("tick"),
                    })
                    if door_locked_chat:
                        return {
                            "status": "obstacle",
                            "reason": "door_locked",
                            "mode": "walk",
                            "tick": after_door.get("tick"),
                            "player_tile": list(_player_tile(after_door) or []),
                            "dest": list(goal_tuple) if goal_tuple else plan.get("dest"),
                            "obstacle": obs,
                            "door_attempts": attempts + 1,
                            "doors_opened": doors_opened_total,
                            "hops_executed": hops_done,
                            "moving_ratio": _moving_ratio(),
                            "history": history,
                            "elapsed_ms": round((time.monotonic() - t0) * 1000, 1),
                        }
                    # Re-check whether door cleared; count toward doors_opened_total if cleared.
                    replan = dict(hop_planner(dest_arg, hop_tiles=hop_tiles, lead_tiles=lead_tiles, arrive_radius=arrive_radius))
                    re_status = str(replan.get("status") or "").lower()
                    re_obs = replan.get("obstacle") if isinstance(replan.get("obstacle"), Mapping) else {}
                    same_door_still = re_status == "obstacle" and (
                        tuple(re_obs.get("tile") or ())[:3] == door_key[: len(re_obs.get("tile") or ())]
                        or (re_obs.get("id") is not None and re_obs.get("id") == obs.get("id"))
                    )
                    if not same_door_still:
                        doors_opened_total += 1
                    elif attempts + 1 >= max_open_attempts_per_tile and _player_tile(after_door) == pt:
                        return {
                            "status": "obstacle",
                            "reason": "door_locked",
                            "mode": "walk",
                            "tick": after_door.get("tick"),
                            "player_tile": list(_player_tile(after_door) or []),
                            "dest": list(goal_tuple) if goal_tuple else plan.get("dest"),
                            "obstacle": obs,
                            "door_attempts": attempts + 1,
                            "doors_opened": doors_opened_total,
                            "hops_executed": hops_done,
                            "moving_ratio": _moving_ratio(),
                            "history": history,
                            "elapsed_ms": round((time.monotonic() - t0) * 1000, 1),
                        }
                    continue
                else:
                    return {
                        "status": "obstacle",
                        "reason": f"blocked_by_{obs.get('kind') or 'obstacle'}",
                        "mode": "walk",
                        "tick": snap.get("tick"),
                        "player_tile": list(pt) if pt else plan.get("player_tile"),
                        "dest": list(goal_tuple) if goal_tuple else plan.get("dest"),
                        "obstacle": obs,
                        "recommended_wait": plan.get("recommended_wait"),
                        "hops_executed": hops_done,
                        "moving_ratio": _moving_ratio(),
                        "history": history,
                        "elapsed_ms": round((time.monotonic() - t0) * 1000, 1),
                    }

            if p_status == "interrupt":
                return {
                    "status": "interrupt",
                    "reason": plan.get("reason") or "interrupt",
                    "mode": "walk",
                    "tick": snap.get("tick"),
                    "player_tile": list(pt) if pt else plan.get("player_tile"),
                    "plan": plan,
                    "hops_executed": hops_done,
                    "moving_ratio": _moving_ratio(),
                    "history": history,
                    "elapsed_ms": round((time.monotonic() - t0) * 1000, 1),
                }

            if p_status not in ("queue_next_hop", "keep_moving"):
                return {
                    "status": "escalated",
                    "reason": plan.get("error") or f"walk_status:{p_status}",
                    "mode": "walk",
                    "tick": snap.get("tick"),
                    "plan": plan,
                    "hops_executed": hops_done,
                    "moving_ratio": _moving_ratio(),
                    "history": history,
                    "elapsed_ms": round((time.monotonic() - t0) * 1000, 1),
                }

            if dry_run:
                dry_surface = "minimap"
                if p_status == "queue_next_hop" and not bool(opts.get("minimap_only", False)):
                    dry_surface = choose_walk_surface(
                        plan,
                        arrive=arrive_radius,
                        dist_to_wp=(
                            _chebyshev_to_goal(pt, tuple(plan["waypoint"]))
                            if isinstance(plan.get("waypoint"), (list, tuple)) and len(plan["waypoint"]) >= 3 and pt
                            else plan.get("remaining_tiles_to_goal", 10_000)
                        ),
                    )
                return {
                    "status": "dry_run",
                    "mode": "walk",
                    "tick": snap.get("tick"),
                    "rpc_latency_ms": rpc_ms,
                    "player_tile": list(pt) if pt else plan.get("player_tile"),
                    "next_plan": plan,
                    "surface": dry_surface if p_status == "queue_next_hop" else None,
                    "click_box": _hop_click_box(plan, canvas_size, dry_surface) if p_status == "queue_next_hop" else None,
                    "elapsed_ms": round((time.monotonic() - t0) * 1000, 1),
                }

            dist_before = (
                plan.get("remaining_tiles_to_goal")
                if isinstance(plan.get("remaining_tiles_to_goal"), int)
                else _chebyshev_to_goal(pt, goal_tuple)
            )
            before_tick = snap.get("tick")
            click_box: Optional[List[int]] = None
            surface = "minimap"
            entities: List[Mapping[str, Any]] = []

            if p_status == "queue_next_hop":
                if not bool(opts.get("minimap_only", False)):
                    projection = plan.get("projection") if isinstance(plan.get("projection"), Mapping) else {}
                    if projection.get("canvas_point") is not None and entities_reader is not None:
                        try:
                            entities = [e for e in entities_reader() if isinstance(e, Mapping)]
                        except Exception:
                            entities = []
                    surface = choose_walk_surface(
                        plan,
                        arrive=arrive_radius,
                        dist_to_wp=(
                            _chebyshev_to_goal(pt, tuple(plan["waypoint"]))
                            if isinstance(plan.get("waypoint"), (list, tuple)) and len(plan["waypoint"]) >= 3 and pt
                            else dist_before
                        ),
                        minimap_stalled=minimap_stalled,
                        entities=entities,
                    )
                click_box = _hop_click_box(plan, canvas_size, surface)
                if click_box is None:
                    return {
                        "status": "escalated",
                        "reason": "hop_unprojected",
                        "mode": "walk",
                        "tick": snap.get("tick"),
                        "plan": plan,
                        "hops_executed": hops_done,
                        "history": history,
                        "elapsed_ms": round((time.monotonic() - t0) * 1000, 1),
                    }
                click_button = "right" if surface == "canvas_walk_here" else "left"
                # Phase-gate lookahead hop: fire early in tick, else wait for next tick + 40ms.
                if _tick_clock.last_tick is not None and not opts.get("no_tick_gate"):
                    _tick_clock.wait_phase_gate(reader, max_safe_phase_ms=380.0, offset_ms=40.0, sleeper=sleeper, clock=clock)
                if batch_dispatcher is not None:
                    batch_dispatcher([{"action": "click_box", "box": click_box, **({"button": "right"} if click_button == "right" else {})}])
                elif dispatcher is not None:
                    dispatcher(ClickTarget(button=click_button, canvas_box=tuple(click_box), label=f"walk:hop:{surface}"), snap)
                else:
                    cua_backend.run_steps(
                        [{"action": "click_box", "box": click_box, **({"button": "right"} if click_button == "right" else {})}],
                        delay_ms=0,
                        foreground_fallback=True,
                    )
                if surface == "canvas_walk_here":
                    menu_snap = dict(reader())
                    menu_box = _walk_here_menu_box(menu_snap)
                    if menu_box is None:
                        # A context menu without Walk here is unsafe; use the minimap
                        # projection instead of guessing at an action row.
                        surface = "minimap"
                        click_box = _hop_click_box(plan, canvas_size, "minimap")
                        if click_box is None:
                            return {
                                "status": "escalated", "reason": "walk_here_not_found",
                                "mode": "walk", "tick": snap.get("tick"), "plan": plan,
                                "hops_executed": hops_done, "history": history,
                            }
                        if batch_dispatcher is not None:
                            batch_dispatcher([{"action": "click_box", "box": click_box}])
                        elif dispatcher is not None:
                            dispatcher(ClickTarget(button="left", canvas_box=tuple(click_box), label="walk:hop:minimap_fallback"), menu_snap)
                        else:
                            cua_backend.run_steps([{"action": "click_box", "box": click_box}], delay_ms=0, foreground_fallback=True)
                    else:
                        if batch_dispatcher is not None:
                            batch_dispatcher([{"action": "click_box", "box": menu_box}])
                        elif dispatcher is not None:
                            dispatcher(ClickTarget(button="left", canvas_box=tuple(menu_box), label="walk:hop:walk_here"), menu_snap)
                        else:
                            cua_backend.run_steps([{"action": "click_box", "box": menu_box}], delay_ms=0, foreground_fallback=True)
                hops_done += 1

            # Poll every 250ms up to min(hop_timeout_s, remaining walk budget) until lead reached, arrived, or stopped.
            deadline = min(clock() + hop_timeout_s, walk_deadline)
            cur = snap
            cur_pt = pt
            polls = 0
            stop_reason = "timeout"
            prev_poll_tile = pt
            budget_hit = False
            after_click_tick: Any = None
            saw_movement = False
            while True:
                if polls > 0:
                    sleeper(poll_interval_s)
                cur = dict(reader())
                polls += 1
                if polls == 1:
                    after_click_tick = cur.get("tick")
                total_polls += 1
                cur_pt = _player_tile(cur)
                player_cur = cur.get("player") if isinstance(cur.get("player"), Mapping) else {}
                dest_rem = _snap_dest_remaining(cur)
                idle_ticks = player_cur.get("idle_ticks")
                is_moving_now = (
                    (dest_rem is not None and dest_rem > 0)
                    or (cur_pt is not None and prev_poll_tile is not None and cur_pt != prev_poll_tile)
                    or (player_cur.get("is_idle") is False)
                )
                if is_moving_now:
                    moving_polls += 1
                    saw_movement = True
                prev_poll_tile = cur_pt

                mid_safety = _walk_safety_interrupt(cur, allow_low_hp=allow_low_hp)
                if mid_safety is not None:
                    return {
                        "status": "safety_interrupt",
                        "reason": mid_safety,
                        "mode": "walk",
                        "tick": cur.get("tick"),
                        "player_tile": list(cur_pt) if cur_pt else None,
                        "hops_executed": hops_done,
                        "moving_ratio": _moving_ratio(),
                        "history": history,
                        "elapsed_ms": round((time.monotonic() - t0) * 1000, 1),
                    }

                if cur_pt is not None and goal_tuple is not None and cur_pt[2] == goal_tuple[2]:
                    rem_now = max(abs(goal_tuple[0] - cur_pt[0]), abs(goal_tuple[1] - cur_pt[1]))
                    if rem_now <= arrive_radius:
                        return {
                            "status": "completed",
                            "reason": "arrived",
                            "mode": "walk",
                            "tick": cur.get("tick"),
                            "player_tile": list(cur_pt),
                            "dest": list(goal_tuple),
                            "remaining_tiles_to_goal": rem_now,
                            "hops_executed": hops_done,
                            "moving_ratio": _moving_ratio(),
                            "history": history,
                            "elapsed_ms": round((time.monotonic() - t0) * 1000, 1),
                        }

                progressed_tick = (cur.get("tick") != before_tick) or (cur_pt != pt)
                post_click_tick_advanced = (
                    after_click_tick is not None
                    and cur.get("tick") is not None
                    and cur.get("tick") != after_click_tick
                )
                # After dispatching a click (which may cross a tick boundary during phase-gate/CUA motion),
                # wait for at least one post-click OSRS tick (or movement) before treating stale standstill
                # idle_ticks / empty destination as a failed hop.
                post_click_settled = (
                    p_status != "queue_next_hop"
                    or saw_movement
                    or (polls >= 3 and post_click_tick_advanced)
                    or polls >= 4
                )
                if (
                    p_status == "queue_next_hop"
                    and surface == "minimap"
                    and post_click_settled
                    and not saw_movement
                    and cur_pt == pt
                    and player_cur.get("destination") is None
                    and player_cur.get("dest_remaining") is None
                ):
                    stop_reason = "dead_minimap_click"
                    break
                if p_status == "keep_moving" or progressed_tick:
                    if dest_rem is not None and dest_rem <= effective_lead:
                        stop_reason = "crossing_fence_stop" if crossing_fenced else "lead_reached"
                        break
                    if (
                        saw_movement
                        and cur_pt != pt
                        and (dest_rem is None or dest_rem == 0)
                    ):
                        stop_reason = "waypoint_reached"
                        break
                    if (
                        post_click_settled
                        and isinstance(idle_ticks, int)
                        and idle_ticks >= 2
                        and (dest_rem is None or dest_rem == 0)
                    ):
                        stop_reason = "idle_stopped"
                        break
                    if post_click_settled and dest_rem is None and polls >= 2 and cur_pt == pt:
                        stop_reason = "stationary"
                        break

                if clock() >= walk_deadline:
                    stop_reason = "time_budget_reached"
                    budget_hit = True
                    break
                if clock() >= deadline:
                    stop_reason = "hop_timeout"
                    break

            dist_after = _chebyshev_to_goal(cur_pt, goal_tuple)
            player_after = cur.get("player") if isinstance(cur.get("player"), Mapping) else {}
            dead_minimap_click = (
                p_status == "queue_next_hop"
                and surface == "minimap"
                and click_box is not None
                and plan.get("projection", {}).get("on_minimap") is not False
                and post_click_settled
                and not saw_movement
                and cur_pt == pt
                and player_after.get("destination") is None
                and player_after.get("dest_remaining") is None
            )
            if dead_minimap_click:
                if not bool(opts.get("minimap_only", False)) and surface == "minimap" and _canvas_point_is_safe(plan):
                    minimap_stalled = True
                    history.append({
                        "step": step_idx, "status": "minimap_stalled",
                        "click_box": click_box, "tick": cur.get("tick"),
                    })
                    continue
                blockers = [
                    dict(d) for d in (plan.get("blocking_doors") or [])
                    if isinstance(d, Mapping)
                ]
                openable = [d for d in blockers if is_openable_door(d)]
                return {
                    "status": "minimap_click_unwalkable",
                    "reason": "destination_none_tile_unchanged",
                    "mode": "walk",
                    "tick": cur.get("tick"),
                    "player_tile": list(cur_pt) if cur_pt else None,
                    "dest": list(goal_tuple) if goal_tuple else plan.get("dest"),
                    "blocking_doors": blockers,
                    "openable_blocking_doors": openable,
                    "failed_minimap_box": click_box,
                    "hops_executed": hops_done,
                    "history": history,
                    "elapsed_ms": round((clock() - t0) * 1000, 1),
                }
            history.append({
                "step": step_idx,
                "status": p_status,
                "waypoint": plan.get("waypoint"),
                "click_box": click_box,
                "dist_before": dist_before,
                "dist_after": dist_after,
                "polls": polls,
                "stop_reason": stop_reason,
                "tick": cur.get("tick"),
            })
            if budget_hit or clock() >= walk_deadline:
                return {
                    "status": "time_budget_reached",
                    "reason": f"walk_time_budget_{int(round(time_budget_s))}s",
                    "mode": "walk",
                    "tick": cur.get("tick"),
                    "player_tile": list(cur_pt) if cur_pt else None,
                    "dest": list(goal_tuple) if goal_tuple else plan.get("dest"),
                    "dest_remaining": _snap_dest_remaining(cur),
                    "remaining_tiles_to_goal": dist_after,
                    "hops_executed": hops_done,
                    "moving_ratio": _moving_ratio(),
                    "history": history,
                    "elapsed_ms": round((clock() - walk_start) * 1000, 1),
                }
            if p_status == "queue_next_hop":
                if dist_after is not None:
                    prev_best = best_dist_seen
                    best_dist_seen = dist_after if prev_best is None else min(prev_best, dist_after)
                else:
                    prev_best = best_dist_seen
                # Detect 2-cycle ping-pong oscillation (e.g. live_bfs flipping N<->S across a barrier):
                # landing within <=5 tiles of a tile from >=2 hops ago without beating best_dist_seen.
                revisited_prior_band = (
                    cur_pt is not None
                    and len(hop_end_tiles) >= 2
                    and any(
                        t[2] == cur_pt[2] and max(abs(t[0] - cur_pt[0]), abs(t[1] - cur_pt[1])) <= 5
                        for t in hop_end_tiles[:-1]
                    )
                )
                if (
                    revisited_prior_band
                    and dist_after is not None
                    and prev_best is not None
                    and dist_after >= prev_best
                ):
                    nearby = []
                    if entities_reader is not None:
                        try:
                            nearby = list(entities_reader())[:10]
                        except Exception:
                            nearby = []
                    return {
                        "status": "stuck",
                        "reason": "walk_oscillation_detected",
                        "mode": "walk",
                        "tick": cur.get("tick"),
                        "player_tile": list(cur_pt) if cur_pt else None,
                        "dest": list(goal_tuple) if goal_tuple else plan.get("dest"),
                        "remaining_tiles_to_goal": dist_after,
                        "best_dist_seen": prev_best,
                        "nearby_objects": nearby,
                        "hops_executed": hops_done,
                        "moving_ratio": _moving_ratio(),
                        "history": history,
                        "elapsed_ms": round((time.monotonic() - t0) * 1000, 1),
                    }
                if cur_pt is not None:
                    hop_end_tiles.append(cur_pt)
                if dist_before is not None and dist_after is not None and dist_after < dist_before:
                    no_progress_hops = 0
                else:
                    no_progress_hops += 1
                    if no_progress_hops >= 2:
                        nearby: List[Any] = []
                        if entities_reader is not None:
                            try:
                                nearby = list(entities_reader())[:10]
                            except Exception:
                                nearby = []
                        return {
                            "status": "stuck",
                            "reason": "no_distance_progress_2_hops",
                            "mode": "walk",
                            "tick": cur.get("tick"),
                            "player_tile": list(cur_pt) if cur_pt else None,
                            "dest": list(goal_tuple) if goal_tuple else plan.get("dest"),
                            "remaining_tiles_to_goal": dist_after,
                            "nearby_objects": nearby,
                            "hops_executed": hops_done,
                            "moving_ratio": _moving_ratio(),
                            "history": history,
                            "elapsed_ms": round((time.monotonic() - t0) * 1000, 1),
                        }

        return {
            "status": "step_limit_reached",
            "mode": "walk",
            "hops_executed": hops_done,
            "moving_ratio": _moving_ratio(),
            "history": history,
            "elapsed_ms": round((time.monotonic() - t0) * 1000, 1),
        }
    finally:
        if owned_backend is not None:
            try:
                owned_backend.close()
            except Exception:
                pass


def run_fast_steps(
    mode: str,
    *,
    max_steps: Optional[int] = None,
    dry_run: bool = False,
    judge: Optional[DecisionJudge] = None,
    reader: Optional[Callable[[], Mapping[str, Any]]] = None,
    planners: Optional[Mapping[str, Callable[..., Dict[str, Any]]]] = None,
    dispatcher: Optional[Callable[[ClickTarget, Mapping[str, Any]], Mapping[str, Any]]] = None,
    key_dispatcher: Optional[Callable[..., Dict[str, Any]]] = None,
    batch_dispatcher: Optional[Callable[..., Dict[str, Any]]] = None,
    **opts: Any,
) -> Dict[str, Any]:
    """Execute up to `max_steps` Tier-0/1 steps and escalate cleanly on goal end or uncertainty."""
    t0 = time.monotonic()
    default_steps = (
        25 if mode == "dialogue"
        else (20 if mode == "walk" else (12 if mode == "ge" else (8 if mode == "bank" else 6)))
    )
    max_cap = 45 if mode == "dialogue" else (40 if mode == "walk" else 24)
    resolved_steps = max(1, min(max_cap, int(default_steps if max_steps is None else max_steps)))
    planners = planners if planners is not None else (load_planners() if mode not in ("equip", "walk") else {})
    owned_reader: Optional[MultiEndpointRpcReader] = None
    is_live_reader = reader is None
    if reader is None:
        owned_reader = MultiEndpointRpcReader(mode)
        reader = owned_reader
        if mode == "walk" and "equipment_reader" not in opts:
            def _live_equip_reader() -> Any:
                if owned_reader._reader._ensure_conn():
                    return owned_reader._reader._get_json("/v1/equipment")
                return []
            opts = {**opts, "equipment_reader": _live_equip_reader}
    if is_live_reader and "_live_reader" not in opts:
        opts = {**opts, "_live_reader": True}

    last_snap: List[Optional[Mapping[str, Any]]] = [None]

    def tracked_reader() -> Dict[str, Any]:
        s = dict(reader())
        last_snap[0] = s
        return s

    try:
        if mode == "walk":
            out = _run_walk_steps(
                max_steps=resolved_steps,
                dry_run=dry_run,
                reader=tracked_reader,
                dispatcher=dispatcher,
                batch_dispatcher=batch_dispatcher,
                t0=t0,
                opts=opts,
            )
        elif mode == "bank" and opts.get("loadout"):
            exec_click_fn = dispatcher if dispatcher is not None else cua_dispatcher
            exec_key_fn = key_dispatcher if key_dispatcher is not None else _dispatch_key_or_text
            out = _run_verified_bank_loadout(
                raw_loadout=opts.get("loadout"),
                raw_keep=opts.get("keep"),
                max_steps=max_steps,
                dry_run=dry_run,
                reader=tracked_reader,
                planners=planners,
                exec_click=exec_click_fn,
                exec_key=exec_key_fn,
                judge=judge,
                opts=opts,
                t0=t0,
            )
        else:
            out = _run_fast_steps_inner(
                mode,
                max_steps=resolved_steps,
                dry_run=dry_run,
                judge=judge,
                reader=tracked_reader,
                planners=planners,
                dispatcher=dispatcher,
                key_dispatcher=key_dispatcher,
                batch_dispatcher=batch_dispatcher,
                t0=t0,
                opts=opts,
            )
        if last_snap[0] is not None and "vitals" not in out:
            vitals = extract_vitals_alert(last_snap[0])
            if vitals is not None:
                out["vitals"] = vitals
        if last_snap[0] is not None and "dialogue" not in out:
            try:
                from click_npc import compact_dialogue_if_open
                dlg = compact_dialogue_if_open(dict(last_snap[0]))
                if dlg is not None:
                    out["dialogue"] = dlg
            except Exception:
                pass
        return out
    finally:
        if owned_reader is not None:
            owned_reader.close()


def _mode_state_fingerprint(mode: str, snap: Mapping[str, Any]) -> Any:
    """Compact deterministic state fingerprint for same-status no-progress early bailout."""
    if mode == "ge":
        ge = snap.get("ge") if isinstance(snap.get("ge"), Mapping) else {}
        setup = ge.get("setup") if isinstance(ge.get("setup"), Mapping) else {}
        ip = ge.get("input_prompt") if isinstance(ge.get("input_prompt"), Mapping) else (
            snap.get("input_prompt") if isinstance(snap.get("input_prompt"), Mapping) else {}
        )
        offers = ge.get("offers") if isinstance(ge.get("offers"), list) else (
            ge.get("slots") if isinstance(ge.get("slots"), list) else []
        )
        offer_sig = tuple(
            (o.get("slot"), o.get("state"), o.get("item_id"), o.get("transferred"))
            for o in offers if isinstance(o, Mapping)
        )
        inv = snap.get("inventory") if isinstance(snap.get("inventory"), list) else []
        # Collect lands in the inventory (or bank) before slot state refreshes; include inv so a
        # successful collect / confirm coin debit is never mistaken for no_progress.
        inv_sig = tuple((i.get("id"), i.get("qty", 1)) for i in inv if isinstance(i, Mapping))
        return (
            bool(ge.get("open")),
            ge.get("mode"),
            setup.get("selected_item_id"),
            setup.get("offer_qty"),
            setup.get("offer_price"),
            bool(ip.get("open")),
            ip.get("value"),
            len(ge.get("search_results") or []),
            offer_sig,
            inv_sig,
        )
    if mode == "bank":
        bank = snap.get("bank") if isinstance(snap.get("bank"), Mapping) else {}
        ip = _bank_search_prompt(snap)
        inv = snap.get("inventory") if isinstance(snap.get("inventory"), list) else []
        eq = snap.get("equipment") if isinstance(snap.get("equipment"), list) else []
        return (
            bool(bank.get("open")),
            len(inv),
            sum(int(i.get("qty", 1) or 1) for i in inv if isinstance(i, Mapping)),
            len(eq),
            bool(ip.get("open")),
            ip.get("value"),
            bank.get("quantity_mode"),
            bool((snap.get("menu") or {}).get("open")),
        )
    dlg = snap.get("dialogue") if isinstance(snap.get("dialogue"), Mapping) else {}
    return (
        bool(dlg.get("open")),
        dlg.get("text"),
        bool((snap.get("menu") or {}).get("open")),
        snap.get("active_tab"),
    )


def _ge_ready_collect_box(plan: Mapping[str, Any], snap: Mapping[str, Any]) -> Optional[List[int]]:
    """Return Collect-to-bank box when GE has ready_slots > 0 on no_empty_slot (Pareto A4)."""
    ge = snap.get("ge") if isinstance(snap.get("ge"), Mapping) else {}
    ready_count = int(ge.get("ready_slots") or plan.get("ready_slots") or 0)
    if ready_count <= 0:
        offers = ge.get("offers") if isinstance(ge.get("offers"), list) else (
            ge.get("slots") if isinstance(ge.get("slots"), list) else []
        )
        for o in offers:
            if not isinstance(o, Mapping):
                continue
            st = str(o.get("state") or "").upper()
            if o.get("ready_to_collect") or st in ("BOUGHT", "SOLD", "CANCELLED_BUY", "CANCELLED_SELL"):
                ready_count += 1
    if ready_count <= 0:
        return None
    controls = ge.get("controls") if isinstance(ge.get("controls"), Mapping) else {}
    for raw in (
        plan.get("collect_box"),
        ge.get("collect_to_bank_box"),
        ge.get("collect_box"),
        controls.get("collect_to_bank_box"),
        controls.get("collect_box"),
    ):
        if isinstance(raw, (list, tuple)) and len(raw) == 4:
            return [int(v) for v in raw]
    return None


def _wait_after_key(
    mode: str,
    before_snap: Mapping[str, Any],
    reader: Callable[[], Dict[str, Any]],
    *,
    timeout_s: float = 1.2,
) -> Dict[str, Any]:
    """Wait 1-2 ticks or state change after discrete press_key typing so RPC reflects input."""
    before_tick = before_snap.get("tick")
    before_fp = _mode_state_fingerprint(mode, before_snap)
    deadline = time.monotonic() + max(0.05, min(float(timeout_s), 1.4))
    latest = dict(before_snap)
    for poll_idx in range(12):
        latest = dict(reader())
        cur_tick = latest.get("tick")
        if _mode_state_fingerprint(mode, latest) != before_fp:
            break
        if isinstance(before_tick, int) and isinstance(cur_tick, int) and cur_tick >= before_tick + 1:
            break
        if poll_idx >= 1 and time.monotonic() >= deadline:
            break
        time.sleep(0.08)
    return latest


def _ge_collect_evidence(before: Mapping[str, Any], after: Mapping[str, Any]) -> Optional[str]:
    """Return why a GE collect click is proven to have landed, else None."""
    sel_b = before.get("last_selection") if isinstance(before.get("last_selection"), Mapping) else {}
    sel_a = after.get("last_selection") if isinstance(after.get("last_selection"), Mapping) else {}
    if sel_a and sel_a != sel_b and str(sel_a.get("option") or "").strip().lower().startswith("collect"):
        return f"selection:{sel_a.get('option')}"
    ready_b, ready_a = _ge_ready_slot_ids(before), _ge_ready_slot_ids(after)
    if ready_b and len(ready_a) < len(ready_b):
        return "ready_slots_cleared"
    inv_b = [(i.get("id"), i.get("qty", 1)) for i in (before.get("inventory") or []) if isinstance(i, Mapping)]
    inv_a = [(i.get("id"), i.get("qty", 1)) for i in (after.get("inventory") or []) if isinstance(i, Mapping)]
    if inv_b != inv_a:
        return "inv_delta"
    return None


def _ge_settle_after_click(
    before_snap: Mapping[str, Any],
    reader: Callable[[], Mapping[str, Any]],
    *,
    settle_ticks: int = _GE_SETTLE_TICKS_DEFAULT,
    done: Optional[Callable[[Mapping[str, Any]], bool]] = None,
    clock: Callable[[], float] = time.monotonic,
    sleeper: Callable[[float], None] = time.sleep,
    poll_s: float = 0.1,
) -> Tuple[Dict[str, Any], bool]:
    """Poll after a GE click until state changes (or `done`), N ticks pass, or wall deadline.

    A `tick_advance`-verified click only proves a tick elapsed: the chatbox prompt for
    Enter quantity/price and the server-side Collect both land 1-3 ticks later.
    Re-planning immediately sees the pre-click state and trips `no_progress:*`.
    """
    before_fp = _mode_state_fingerprint("ge", before_snap)
    base_tick: Optional[int] = None  # first post-click tick; settle window counts from here
    deadline = clock() + settle_ticks * 0.6 + 0.9
    latest: Dict[str, Any] = dict(before_snap)
    while True:
        latest = dict(reader())
        if done is not None:
            if done(latest):
                return latest, True
        elif _mode_state_fingerprint("ge", latest) != before_fp:
            return latest, True
        cur_tick = latest.get("tick")
        if base_tick is None and isinstance(cur_tick, int):
            base_tick = cur_tick
        if base_tick is not None and isinstance(cur_tick, int) and cur_tick >= base_tick + settle_ticks:
            return latest, False
        if clock() >= deadline:
            return latest, False
        sleeper(poll_s)


def _wait_prompt_closed(
    reader: Callable[[], Mapping[str, Any]],
    *,
    timeout_s: float = 1.8,
    clock: Callable[[], float] = time.monotonic,
    sleeper: Callable[[float], None] = time.sleep,
) -> Dict[str, Any]:
    """After digits + Return, wait for the chatbox prompt to close so Enter is never re-sent."""
    deadline = clock() + max(0.05, timeout_s)
    latest: Dict[str, Any] = {}
    while True:
        latest = dict(reader())
        if not _open_input_prompt(latest).get("open") or clock() >= deadline:
            return latest
        sleeper(0.08)


def _is_genuine_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _valid_epoch(v: Any) -> bool:
    """Overflow-safe epoch validator matching session_supervisor._valid_epoch."""
    if isinstance(v, bool):
        return False
    if isinstance(v, int):
        return 0 < v <= _MAX_VALID_EPOCH
    if isinstance(v, float):
        return math.isfinite(v) and 0.0 < v <= float(_MAX_VALID_EPOCH)
    return False


def _fsync_dir(directory: Path) -> None:
    try:
        dir_fd = os.open(str(directory), os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    except OSError:
        pass


def _write_json_atomic_dirsync(path: Path, data: Any) -> None:
    """Crash-safe atomic JSON write: tmp in target dir + flush + fsync(fd) + os.replace + fsync(dir)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp.{os.getpid()}.{time.time_ns()}")
    payload = json.dumps(data, indent=2, sort_keys=False, allow_nan=False) + "\n"
    try:
        with tmp.open("w", encoding="utf-8") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    _fsync_dir(path.parent)


def _norm_valid_box(raw: Any) -> Optional[List[int]]:
    if not isinstance(raw, (list, tuple)) or len(raw) != 4:
        return None
    out: List[int] = []
    for v in raw:
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            return None
        if isinstance(v, float) and not math.isfinite(v):
            return None
        out.append(int(v))
    if out[2] <= 0 or out[3] <= 0:
        return None
    return out


def _snap_client_epoch(snap: Mapping[str, Any]) -> Any:
    if "client_epoch" in snap:
        return snap.get("client_epoch")
    client = snap.get("client")
    if isinstance(client, Mapping) and "epoch" in client:
        return client.get("epoch")
    win = snap.get("window")
    if isinstance(win, Mapping) and "client_epoch" in win:
        return win.get("client_epoch")
    if "geometry_epoch" in snap:
        return snap.get("geometry_epoch")
    return None


def _snap_tile_3(snap: Mapping[str, Any]) -> Optional[List[int]]:
    player = snap.get("player")
    if not isinstance(player, Mapping):
        return None
    tile = player.get("tile")
    if isinstance(tile, (list, tuple)) and len(tile) >= 2:
        x, y = tile[0], tile[1]
        p = tile[2] if len(tile) >= 3 else player.get("plane", 0)
        if _is_genuine_int(x) and _is_genuine_int(y) and _is_genuine_int(p):
            return [int(x), int(y), int(p)]
        return None
    x, y, p = player.get("x"), player.get("y"), player.get("plane", 0)
    if _is_genuine_int(x) and _is_genuine_int(y) and _is_genuine_int(p):
        return [int(x), int(y), int(p)]
    return None


def _snap_in_poh_instance(snap: Mapping[str, Any]) -> Optional[bool]:
    """Tri-state POH instance classifier (True / False / None when unprovable)."""
    if isinstance(snap.get("in_poh_instance"), bool):
        return bool(snap["in_poh_instance"])
    if snap.get("safe_poh") is True:
        return True
    poh = snap.get("poh")
    if isinstance(poh, Mapping) and isinstance(poh.get("in_poh_instance"), bool):
        return bool(poh["in_poh_instance"])
    in_inst = snap.get("in_instance")
    tile = _snap_tile_3(snap)
    if isinstance(in_inst, bool):
        if in_inst is False:
            return False
        if tile is not None and tile[1] >= 6400:
            return True
    reg = snap.get("region_id")
    if _is_genuine_int(reg) and int(reg) in _POH_TEMPLATE_REGIONS:
        return True
    if tile is not None and tile[1] < 6400:
        return False
    return None


def _load_schedule_state_for_admission(path: Path) -> Optional[Dict[str, Any]]:
    if not path.is_file():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict):
        return None
    if raw.get("state") not in _VALID_SUPERVISOR_STATES:
        return None
    return raw


def _check_final_admission(
    schedule_path: Path,
    caller_token: Optional[str],
    now: float,
) -> Tuple[bool, str]:
    """Final Admission at Serialized HID Sink (Charter v13.10 §3-5 Step 5)."""
    if not isinstance(caller_token, str) or not caller_token.strip():
        return False, "missing_worker_token"
    st = _load_schedule_state_for_admission(schedule_path)
    if st is None:
        return False, "invalid_or_missing_schedule_state"
    if st.get("state") != "ACTIVE":
        return False, f"state_not_active:{st.get('state')}"
    if st.get("dispatch_fenced") is True:
        return False, "dispatch_fenced"
    if st.get("hard_cap_latched") is True:
        return False, "hard_cap_latched"
    if st.get("session_open") is not True:
        return False, "session_not_open"
    if st.get("spawn_pending") is True:
        return False, "spawn_pending"
    if st.get("worker_pgid") is None or isinstance(st.get("worker_pgid"), bool):
        return False, "worker_pgid_missing"
    login_ts = st.get("login_ts")
    if not _valid_epoch(login_ts):
        return False, "invalid_login_ts"
    login_f = float(login_ts)
    cap_at = login_f + _HARD_DRAIN_AT_CAP_S
    drain_at = st.get("drain_at_ts")
    eff_drain_at = float(drain_at) if _valid_epoch(drain_at) else cap_at
    earliest_drain = min(eff_drain_at, cap_at)
    if not _valid_epoch(now) or float(now) >= earliest_drain:
        return False, "past_earliest_drain_deadline"
    expected_token = st.get("worker_token")
    if not isinstance(expected_token, str) or not expected_token.strip() or caller_token.strip() != expected_token.strip():
        return False, "worker_token_mismatch"
    return True, "admitted"


def _load_pending_ui_action(path: Path) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """Load and strictly validate pending_ui_action.json. Returns (state, error_reason)."""
    if not path.exists():
        return {
            "worker_token": None,
            "board_instance_id": None,
            "scroll_attempts": 0,
            "pending_action": None,
        }, None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None, "corrupt_pending_ui_action"
    if not isinstance(raw, dict):
        return None, "corrupt_pending_ui_action"
    sa = raw.get("scroll_attempts", 0)
    if not _is_genuine_int(sa) or sa < 0:
        return None, "corrupt_pending_ui_action"
    pa = raw.get("pending_action")
    if pa is not None:
        if not isinstance(pa, dict):
            return None, "corrupt_pending_ui_action"
        if pa.get("mode") not in ("poh", "modal", "dialogue"):
            return None, "corrupt_pending_ui_action"
        if not _is_genuine_int(pa.get("baseline_tick")):
            return None, "corrupt_pending_ui_action"
        if not _valid_epoch(pa.get("submitted_ts")) or not _valid_epoch(pa.get("confirm_deadline_ts")):
            return None, "corrupt_pending_ui_action"
        if not isinstance(pa.get("confirmation_invalidated"), bool):
            return None, "corrupt_pending_ui_action"
    wt = raw.get("worker_token")
    if wt is not None and not isinstance(wt, str):
        return None, "corrupt_pending_ui_action"
    return {
        "worker_token": wt,
        "board_instance_id": raw.get("board_instance_id"),
        "scroll_attempts": int(sa),
        "pending_action": dict(pa) if isinstance(pa, dict) else None,
    }, None


def _read_fresh_bounded_rpc(
    reader: Callable[[], Mapping[str, Any]],
    *,
    max_s: float = FRESH_RPC_REVALIDATION_MAX_S,
    mono_clock: Callable[[], float] = time.monotonic,
) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """Fetch one fresh RPC snapshot enforcing bounded duration (<=0.5s) and valid logged_in/tick."""
    t_start = mono_clock()
    try:
        raw = reader()
    except Exception as exc:
        return None, f"rpc_error:{exc}"
    elapsed = mono_clock() - t_start
    if elapsed > float(max_s):
        return None, f"rpc_timeout_{round(elapsed * 1000, 1)}ms"
    if not isinstance(raw, Mapping):
        return None, "malformed_rpc_snapshot"
    obs = dict(raw)
    if obs.get("logged_in") is not True:
        return None, "not_logged_in"
    if not _is_genuine_int(obs.get("tick")):
        return None, "malformed_tick"
    return obs, None


def _confirm_pending_ui_action(pa: Mapping[str, Any], obs: Mapping[str, Any]) -> bool:
    """Exact Post-Baseline Confirmation Predicates (Charter v13.9 + Amendment 7)."""
    cur_tick = obs.get("tick")
    base_tick = pa.get("baseline_tick")
    if not (_is_genuine_int(cur_tick) and _is_genuine_int(base_tick) and int(cur_tick) > int(base_tick)):
        return False

    kind = str(pa.get("kind") or "")
    if kind == "host_entry":
        poh = obs.get("poh")
        if not isinstance(poh, Mapping):
            return False
        hb = poh.get("house_board")
        hb_closed = (isinstance(hb, Mapping) and hb.get("open") is False) or (
            poh.get("mode") == "closed" and (hb is None or (isinstance(hb, Mapping) and hb.get("open") is False))
        )
        if not hb_closed:
            return False
        base_in_poh = pa.get("baseline_in_poh_instance")
        base_tile = pa.get("baseline_tile")
        base_outside = (base_in_poh is False) or (
            isinstance(base_tile, list)
            and len(base_tile) >= 2
            and _is_genuine_int(base_tile[1])
            and int(base_tile[1]) < 6400
        )
        if not base_outside:
            return False
        cur_in_poh = _snap_in_poh_instance(obs)
        return cur_in_poh is True

    if kind == "world_changed":
        target_id = pa.get("target_id")
        base_world = pa.get("baseline_world")
        if not (_is_genuine_int(target_id) and _is_genuine_int(base_world)):
            return False
        want_w = int(target_id)
        cur_w = obs.get("world")
        if cur_w is None and isinstance(obs.get("ui_modals"), Mapping):
            ws = obs["ui_modals"].get("world_switcher")
            if isinstance(ws, Mapping):
                cur_w = ws.get("current_world")
        if _is_genuine_int(cur_w) and int(cur_w) == want_w and int(cur_w) != int(base_world):
            return True
        dlg = obs.get("dialogue")
        if isinstance(dlg, Mapping) and dlg.get("open") is True:
            haystack_parts = [
                str(dlg.get("text") or ""),
                str(dlg.get("title") or ""),
                str(dlg.get("speaker") or ""),
            ]
            for opt in (dlg.get("option_items") or dlg.get("options") or []):
                if isinstance(opt, Mapping):
                    haystack_parts.append(str(opt.get("text") or ""))
                else:
                    haystack_parts.append(str(opt or ""))
            haystack = " ".join(haystack_parts)
            if re.search(rf"(?<!\d){want_w}(?!\d)", haystack):
                return True
        return False

    if kind == "scroll_changed":
        base_bid = pa.get("baseline_board_instance_id")
        base_off = pa.get("baseline_scroll_offset")
        if base_bid is None or not _is_genuine_int(base_off):
            return False
        poh = obs.get("poh")
        if not isinstance(poh, Mapping):
            return False
        hb = poh.get("house_board")
        if not isinstance(hb, Mapping) or hb.get("open") is not True:
            return False
        cur_bid = hb.get("board_instance_id")
        cur_off = hb.get("scroll_offset")
        if cur_bid is None or cur_bid != base_bid:
            return False
        return _is_genuine_int(cur_off) and int(cur_off) != int(base_off)

    if kind == "dialogue_advance":
        base_hash = pa.get("baseline_dialogue_hash")
        if not isinstance(base_hash, str) or not base_hash:
            return False
        dlg = obs.get("dialogue")
        if not isinstance(dlg, Mapping) or not isinstance(dlg.get("open"), bool):
            return False
        if dlg["open"] is False:
            return True
        cur_hash = dlg.get("dialogue_hash")
        return isinstance(cur_hash, str) and bool(cur_hash) and cur_hash != base_hash

    return False


def _ui_action_kind_and_target(mode: str, plan: Mapping[str, Any]) -> Tuple[str, Any, str]:
    status = str(plan.get("status") or "").lower()
    if mode == "poh":
        if status in ("enter_host", "visit_last"):
            return "host_entry", plan.get("host_name") or status, f"poh:{status}"
        if status == "scroll_house_board":
            return "scroll_changed", "house_board", "poh:scroll_house_board"
        return "host_entry", plan.get("label") or status, f"poh:{status}"
    if mode == "modal":
        if status == "select_world":
            return "world_changed", plan.get("world"), f"modal:select_world:{plan.get('world')}"
        return "dialogue_advance", plan.get("title") or status, f"modal:{status}"
    # dialogue
    return "dialogue_advance", plan.get("matched_option") or plan.get("key") or status, f"dialogue:{status}"


def _plan_revalidation_signature(mode: str, plan: Mapping[str, Any]) -> Tuple[Any, ...]:
    status = str(plan.get("status") or "").lower()
    action = str(plan.get("action") or "").lower()
    box = _norm_valid_box(plan.get("click_box") or plan.get("scroll_box"))
    return (
        mode,
        status,
        action,
        plan.get("host_name"),
        plan.get("world"),
        plan.get("matched_option"),
        plan.get("key"),
        tuple(box) if box is not None else None,
    )


def _dispatch_scroll_action(
    scroll_box: Sequence[int],
    *,
    direction: str = "down",
    clicks: int = 3,
    snap: Mapping[str, Any],
    scroll_dispatcher: Optional[Callable[..., Mapping[str, Any]]] = None,
    batch_dispatcher: Optional[Callable[..., Mapping[str, Any]]] = None,
) -> Dict[str, Any]:
    box = [int(v) for v in scroll_box[:4]]
    if scroll_dispatcher is not None:
        return dict(scroll_dispatcher(box=box, direction=direction, clicks=int(clicks), snap=snap))
    step = {"action": "scroll", "box": box, "direction": direction, "clicks": int(clicks)}
    if batch_dispatcher is not None:
        return dict(batch_dispatcher([step]))
    return dict(cua_backend.run_steps([step], delay_ms=40, foreground_fallback=True))


def dispatch_ui_modal_guarded(
    mode: str,
    *,
    reader: Callable[[], Mapping[str, Any]],
    planners: Mapping[str, Callable[..., Dict[str, Any]]],
    opts: Mapping[str, Any],
    initial_plan: Optional[Mapping[str, Any]] = None,
    exec_click: Optional[Callable[[ClickTarget, Mapping[str, Any]], Mapping[str, Any]]] = None,
    exec_key: Optional[Callable[..., Dict[str, Any]]] = None,
    scroll_dispatcher: Optional[Callable[..., Mapping[str, Any]]] = None,
    batch_dispatcher: Optional[Callable[..., Mapping[str, Any]]] = None,
    pending_action_path: Optional[Path] = None,
    schedule_state_path: Optional[Path] = None,
    enforce_supervisor_fence: bool = True,
    worker_token: Optional[str] = None,
    wall_clock: Callable[[], float] = time.time,
    mono_clock: Callable[[], float] = time.monotonic,
    input_lock_fn: Optional[Callable[[], Any]] = None,
) -> Dict[str, Any]:
    """Charter v13.10 §3-5 Serialized HID Admission & Durable pending_ui_action.json pipeline.

    Strict ordering inside /tmp/osrs-cua-input.lock:
      0. Pre-Mutation Caller Guard (schedule_state + OSRS_WORKER_TOKEN match before mutating pending_ui_action.json)
      1. Pending Action Resolution (invalidation BEFORE confirmation, exact post-baseline confirmation, 15s/5-tick cap)
      2. Fresh Bounded RPC Revalidation #1 (<=0.5s)
      3. Scroll Attempt Cap (<=5)
      4. Atomic Dir-Fsynced Persistence of pending_action (+ scroll_attempts)
      4.5 Repeat Bounded Fresh RPC Revalidation #2 (<=0.5s) AFTER persistence (Amendment 8) -> rollback on failure
      5. Final Admission at Serialized HID Sink (zero durable writes after on admit) -> rollback on rejection
      6. Submit HID Input
    """
    if mode not in ("poh", "modal", "dialogue"):
        raise ValueError(f"dispatch_ui_modal_guarded only supports poh/modal/dialogue, got {mode!r}")

    p_path = Path(
        pending_action_path
        or opts.get("pending_action_path")
        or os.environ.get("OSRS_PENDING_UI_ACTION_PATH")
        or DEFAULT_PENDING_UI_ACTION_PATH
    )
    s_path = Path(
        schedule_state_path
        or opts.get("schedule_state_path")
        or os.environ.get("OSRS_SCHEDULE_STATE_PATH")
        or DEFAULT_SCHEDULE_STATE_PATH
    )
    caller_tok = (
        worker_token
        if worker_token is not None
        else (opts.get("worker_token") if opts.get("worker_token") is not None else os.environ.get("OSRS_WORKER_TOKEN"))
    )
    caller_tok_str = caller_tok.strip() if isinstance(caller_tok, str) and caller_tok.strip() else None

    if input_lock_fn is not None:
        lock_cm = input_lock_fn()
    else:
        il_path = opts.get("input_lock_path")
        lock_cm = (
            cua_backend.acquire_input_lock(lock_path=Path(il_path), timeout_s=2.0)
            if il_path is not None
            else cua_backend.acquire_input_lock(timeout_s=2.0)
        )

    with lock_cm:
        # Step 0: Pre-Mutation Caller Guard BEFORE any mutation of pending_ui_action.json!
        if enforce_supervisor_fence:
            sched_pre = _load_schedule_state_for_admission(s_path)
            sched_tok = (sched_pre or {}).get("worker_token")
            if (
                sched_pre is None
                or caller_tok_str is None
                or not isinstance(sched_tok, str)
                or not sched_tok.strip()
                or caller_tok_str != sched_tok.strip()
            ):
                return {
                    "status": "escalated",
                    "reason": "caller_token_mismatch_or_invalid_schedule",
                    "mode": mode,
                    "hid_submitted": False,
                }

        p_state, load_err = _load_pending_ui_action(p_path)
        if load_err is not None or p_state is None:
            return {
                "status": "escalated",
                "reason": load_err or "corrupt_pending_ui_action",
                "mode": mode,
                "hid_submitted": False,
            }

        # Reset scroll_attempts ONLY when caller is verified current worker & worker_token changed; retain pending_action!
        if caller_tok_str is not None and p_state.get("worker_token") != caller_tok_str:
            p_state["worker_token"] = caller_tok_str
            p_state["scroll_attempts"] = 0
            _write_json_atomic_dirsync(p_path, p_state)

        # Step 1: Resolve ANY unresolved pending_action (blocks target A OR B!)
        if p_state.get("pending_action") is not None:
            pa = p_state["pending_action"]
            if pa.get("confirmation_invalidated") is True:
                return {
                    "status": "escalated",
                    "reason": "pending_action_confirmation_invalidated",
                    "mode": mode,
                    "pending_action": pa,
                    "hid_submitted": False,
                }
            obs, rpc_err = _read_fresh_bounded_rpc(reader, mono_clock=mono_clock)
            now = float(wall_clock())
            if rpc_err is not None or obs is None:
                if now >= float(pa["confirm_deadline_ts"]):
                    return {
                        "status": "escalated",
                        "reason": f"pending_action_confirm_deadline_exceeded:{rpc_err or 'non_observation'}",
                        "mode": mode,
                        "pending_action": pa,
                        "hid_submitted": False,
                    }
                return {
                    "status": "wait_pending_confirm",
                    "action": "wait_tick",
                    "reason": rpc_err or "non_observation",
                    "mode": mode,
                    "pending_action": pa,
                    "hid_submitted": False,
                }

            # Invalidation BEFORE Confirmation (client_epoch mismatch OR genuine int tick regression!)
            cur_tick = int(obs["tick"])
            base_tick = int(pa["baseline_tick"])
            cur_epoch = _snap_client_epoch(obs)
            base_epoch = pa.get("baseline_client_epoch")
            if cur_epoch != base_epoch or cur_tick < base_tick:
                pa["confirmation_invalidated"] = True
                p_state["pending_action"] = pa
                _write_json_atomic_dirsync(p_path, p_state)
                return {
                    "status": "escalated",
                    "reason": "pending_action_confirmation_invalidated",
                    "mode": mode,
                    "tick": cur_tick,
                    "pending_action": pa,
                    "hid_submitted": False,
                }

            # Exact Post-Baseline Confirmation (tick > baseline_tick)
            if cur_tick > base_tick and _confirm_pending_ui_action(pa, obs):
                confirmed_kind = str(pa.get("kind") or "")
                p_state["pending_action"] = None
                if confirmed_kind == "host_entry":
                    p_state["scroll_attempts"] = 0
                    p_state["board_instance_id"] = None
                _write_json_atomic_dirsync(p_path, p_state)
            else:
                if now >= float(pa["confirm_deadline_ts"]) or (cur_tick - base_tick) >= PENDING_UI_CONFIRM_MAX_TICKS:
                    return {
                        "status": "escalated",
                        "reason": "pending_action_confirm_timeout",
                        "mode": mode,
                        "tick": cur_tick,
                        "pending_action": pa,
                        "hid_submitted": False,
                    }
                return {
                    "status": "wait_pending_confirm",
                    "action": "wait_tick",
                    "reason": "awaiting_confirmation",
                    "mode": mode,
                    "tick": cur_tick,
                    "pending_action": pa,
                    "hid_submitted": False,
                }

        # Step 2: Fresh Bounded RPC Revalidation #1 (<=0.5s) FIRST
        snap1, err1 = _read_fresh_bounded_rpc(reader, mono_clock=mono_clock)
        if err1 is not None or snap1 is None:
            return {
                "status": "escalated",
                "reason": f"revalidation_rpc_failed:{err1}",
                "mode": mode,
                "hid_submitted": False,
            }

        plan1 = _plan_mode(mode, snap1, planners, opts)
        p_status = str(plan1.get("status") or "").lower()
        p_action = str(plan1.get("action") or "").lower()

        # Maintain board_instance_id & scroll_attempts reset on board close or instance change
        cur_hb = (snap1.get("poh") or {}).get("house_board") if isinstance(snap1.get("poh"), Mapping) else None
        cur_hb_open = isinstance(cur_hb, Mapping) and cur_hb.get("open") is True
        cur_board_id = cur_hb.get("board_instance_id") if cur_hb_open else None
        prev_scroll_attempts = int(p_state["scroll_attempts"])
        prev_board_id = p_state.get("board_instance_id")
        if mode == "poh":
            if not cur_hb_open:
                if p_state["scroll_attempts"] != 0 or p_state.get("board_instance_id") is not None:
                    p_state["scroll_attempts"] = 0
                    p_state["board_instance_id"] = None
                    _write_json_atomic_dirsync(p_path, p_state)
            elif cur_board_id is not None and prev_board_id is not None and cur_board_id != prev_board_id:
                p_state["scroll_attempts"] = 0
                p_state["board_instance_id"] = cur_board_id
                _write_json_atomic_dirsync(p_path, p_state)

        # Reject observable mutation vs initial_plan without HID
        if initial_plan is not None and _plan_revalidation_signature(mode, plan1) != _plan_revalidation_signature(mode, initial_plan):
            return {
                "status": "escalated",
                "reason": "revalidation_state_mutated",
                "mode": mode,
                "tick": snap1.get("tick"),
                "plan": plan1,
                "hid_submitted": False,
            }

        # Non-mutating terminal / fail-closed / wait outcomes (ZERO HID!)
        if p_status in COMPLETED_PLAN_STATUSES:
            return {"status": "completed", "reason": p_status, "mode": mode, "tick": snap1.get("tick"), "plan": plan1, "hid_submitted": False}
        if p_status in NOT_OPEN_PLAN_STATUSES:
            return {"status": "not_open", "reason": p_status, "mode": mode, "tick": snap1.get("tick"), "plan": plan1, "hid_submitted": False}
        if p_status in UI_MODAL_FAIL_CLOSED_STATUSES or (mode == "dialogue" and p_status == "need_choice"):
            return {"status": "escalated", "reason": p_status, "mode": mode, "tick": snap1.get("tick"), "plan": plan1, "hid_submitted": False}
        if p_status in UI_MODAL_WAIT_STATUSES or p_action == "wait_tick":
            return {"status": "wait", "action": "wait_tick", "reason": p_status or "wait_tick", "mode": mode, "tick": snap1.get("tick"), "plan": plan1, "hid_submitted": False}

        # Validate executable HID operation (click_box / scroll / key)
        is_scroll = (mode == "poh" and p_status == "scroll_house_board")
        click_box = _norm_valid_box(plan1.get("click_box"))
        scroll_box = _norm_valid_box(
            plan1.get("scroll_box")
            or plan1.get("click_box")
            or (cur_hb.get("list_box") if isinstance(cur_hb, Mapping) else None)
            or (cur_hb.get("viewport_box") if isinstance(cur_hb, Mapping) else None)
        )
        key_val = plan1.get("key")
        if mode == "dialogue" and p_action == "click_box" and key_val is None:
            if click_box is None:
                return {"status": "escalated", "reason": "non_executable_plan:click_box_missing", "mode": mode, "tick": snap1.get("tick"), "plan": plan1, "hid_submitted": False}
        elif is_scroll:
            if scroll_box is None:
                return {"status": "escalated", "reason": "non_executable_plan:scroll_box_missing", "mode": mode, "tick": snap1.get("tick"), "plan": plan1, "hid_submitted": False}
        elif click_box is None and not key_val:
            return {"status": "escalated", "reason": f"non_executable_plan:{p_status}", "mode": mode, "tick": snap1.get("tick"), "plan": plan1, "hid_submitted": False}

        # Step 3: Scroll Attempt Cap (max 5)
        cur_scroll_attempts = int(p_state["scroll_attempts"])
        if is_scroll:
            if cur_scroll_attempts >= MAX_HOUSE_BOARD_SCROLL_ATTEMPTS:
                return {
                    "status": "escalated",
                    "reason": "scroll_attempts_exhausted",
                    "mode": mode,
                    "tick": snap1.get("tick"),
                    "scroll_attempts": cur_scroll_attempts,
                    "plan": plan1,
                    "hid_submitted": False,
                }
            next_scroll_attempts = cur_scroll_attempts + 1
        else:
            next_scroll_attempts = cur_scroll_attempts

        # Step 4: Atomically Persist pending_action (+ scroll_attempts), dir-fsynced!
        rollback_scroll = cur_scroll_attempts
        rollback_board_id = p_state.get("board_instance_id")
        now_sub = float(wall_clock())
        kind, target_id, label = _ui_action_kind_and_target(mode, plan1)
        base_tile = _snap_tile_3(snap1)
        base_world = snap1.get("world")
        if base_world is None and isinstance(snap1.get("ui_modals"), Mapping):
            ws_m = snap1["ui_modals"].get("world_switcher")
            if isinstance(ws_m, Mapping):
                base_world = ws_m.get("current_world")
        base_dlg = snap1.get("dialogue") if isinstance(snap1.get("dialogue"), Mapping) else {}
        new_pa: Dict[str, Any] = {
            "mode": mode,
            "kind": kind,
            "target_id": target_id,
            "label": label,
            "box": (scroll_box if is_scroll else click_box),
            "originating_worker_token": caller_tok_str,
            "baseline_client_epoch": _snap_client_epoch(snap1),
            "baseline_tick": int(snap1["tick"]),
            "baseline_tile": base_tile,
            "baseline_plane": base_tile[2] if base_tile is not None else None,
            "baseline_world": int(base_world) if _is_genuine_int(base_world) else None,
            "baseline_dialogue_hash": base_dlg.get("dialogue_hash") if isinstance(base_dlg.get("dialogue_hash"), str) else None,
            "baseline_board_instance_id": cur_board_id,
            "baseline_scroll_offset": (
                int(cur_hb["scroll_offset"])
                if (isinstance(cur_hb, Mapping) and _is_genuine_int(cur_hb.get("scroll_offset")))
                else None
            ),
            "baseline_in_poh_instance": _snap_in_poh_instance(snap1),
            "submitted_ts": round(now_sub, 3),
            "confirm_deadline_ts": round(now_sub + PENDING_UI_CONFIRM_DEADLINE_S, 3),
            "confirmation_invalidated": False,
        }
        p_state["pending_action"] = new_pa
        p_state["scroll_attempts"] = next_scroll_attempts
        if mode == "poh":
            p_state["board_instance_id"] = cur_board_id
        _write_json_atomic_dirsync(p_path, p_state)

        def _rollback_pending(deny_reason: str, *, tick_val: Any = None, extra_plan: Any = None) -> Dict[str, Any]:
            p_state["pending_action"] = None
            p_state["scroll_attempts"] = rollback_scroll
            p_state["board_instance_id"] = rollback_board_id
            _write_json_atomic_dirsync(p_path, p_state)
            return {
                "status": "escalated",
                "reason": deny_reason,
                "mode": mode,
                "tick": tick_val if tick_val is not None else snap1.get("tick"),
                "plan": extra_plan if extra_plan is not None else plan1,
                "rolled_back": True,
                "hid_submitted": False,
            }

        # Step 4.5 (Amendment 8): Repeat Bounded Fresh RPC Revalidation #2 (<=0.5s) AFTER persistence!
        snap2, err2 = _read_fresh_bounded_rpc(reader, mono_clock=mono_clock)
        if err2 is not None or snap2 is None:
            return _rollback_pending(f"post_persist_revalidation_rpc_failed:{err2}")
        plan2 = _plan_mode(mode, snap2, planners, opts)
        if _plan_revalidation_signature(mode, plan2) != _plan_revalidation_signature(mode, plan1):
            return _rollback_pending("post_persist_revalidation_mutated", tick_val=snap2.get("tick"), extra_plan=plan2)

        # Step 5: Final Admission at Serialized HID Sink (ZERO durable writes after on admit!)
        if enforce_supervisor_fence:
            admitted, deny_why = _check_final_admission(s_path, caller_tok_str, float(wall_clock()))
            if not admitted:
                return _rollback_pending(f"final_admission_denied:{deny_why}", tick_val=snap2.get("tick"), extra_plan=plan2)

        # Step 6: Submit HID Input (delivery stays uncertain until Step 1 confirms!)
        if is_scroll:
            assert scroll_box is not None
            hid_res = _dispatch_scroll_action(
                scroll_box,
                direction=str(plan1.get("direction") or "down"),
                clicks=int(plan1.get("clicks") or 3),
                snap=snap2,
                scroll_dispatcher=scroll_dispatcher,
                batch_dispatcher=batch_dispatcher,
            )
        elif mode == "dialogue" and p_action == "click_box" and key_val is None:
            assert click_box is not None
            click_fn = exec_click or cua_dispatcher
            hid_res = dict(
                click_fn(
                    ClickTarget(button="left", canvas_box=tuple(click_box), label=label),
                    snap2,
                )
            )
        elif click_box is not None and not (mode == "dialogue" and p_action in ("press_space", "press_key") and key_val):
            click_fn = exec_click or cua_dispatcher
            hid_res = dict(
                click_fn(
                    ClickTarget(button="left", canvas_box=tuple(click_box), label=label),
                    snap2,
                )
            )
        else:
            key_fn = exec_key or _dispatch_key_or_text
            hid_res = dict(
                key_fn(
                    key=str(key_val),
                    text=None,
                    enter=False,
                    snap=snap2,
                )
            )

        return {
            "status": "submitted",
            "reason": p_status,
            "mode": mode,
            "tick": snap2.get("tick"),
            "plan": plan1,
            "pending_action": new_pa,
            "hid_result": hid_res,
            "hid_submitted": True,
        }


def _run_fast_steps_inner(
    mode: str,
    *,
    max_steps: int,
    dry_run: bool,
    judge: Optional[DecisionJudge],
    reader: Callable[[], Dict[str, Any]],
    planners: Mapping[str, Callable[..., Dict[str, Any]]],
    dispatcher: Optional[Callable[[ClickTarget, Mapping[str, Any]], Mapping[str, Any]]],
    key_dispatcher: Optional[Callable[..., Dict[str, Any]]],
    batch_dispatcher: Optional[Callable[..., Dict[str, Any]]],
    t0: float,
    opts: Mapping[str, Any],
) -> Dict[str, Any]:
    exec_click = dispatcher or cua_dispatcher
    exec_key = key_dispatcher or _dispatch_key_or_text
    history: List[Dict[str, Any]] = []
    stuck_score = 0.0
    judge_calls = 0
    prev_fp_key: Any = None
    same_fp_count = 0
    clock: Callable[[], float] = opts.get("clock") or time.monotonic
    wall_clock: Callable[[], float] = opts.get("wall_clock") or time.time
    sleeper: Callable[[float], None] = opts.get("sleeper") or time.sleep
    guarded_ui_mode = bool(
        mode in ("poh", "modal", "dialogue")
        and not dry_run
        and (
            opts.get("_live_reader")
            or opts.get("enforce_supervisor_fence") is True
            or opts.get("pending_action_path") is not None
            or opts.get("schedule_state_path") is not None
            or bool(os.environ.get("OSRS_PENDING_UI_ACTION_PATH"))
            or bool(os.environ.get("OSRS_SCHEDULE_STATE_PATH"))
        )
    )
    enforce_fence = bool(
        opts.get("enforce_supervisor_fence")
        if "enforce_supervisor_fence" in opts
        else (
            opts.get("_live_reader")
            or opts.get("schedule_state_path") is not None
            or bool(os.environ.get("OSRS_SCHEDULE_STATE_PATH"))
        )
    )
    ge_action = normalize_ge_action(opts.get("action")) if mode == "ge" else ""
    if mode == "ge" and ge_action not in VALID_FAST_STEP_GE_ACTIONS:
        return {
            "status": "escalated",
            "reason": f"unsupported_ge_action:{ge_action}",
            "mode": mode,
            "valid_actions": sorted(VALID_FAST_STEP_GE_ACTIONS),
            "steps_executed": 0,
            "history": history,
            "elapsed_ms": round((time.monotonic() - t0) * 1000, 1),
        }

    for step_idx in range(1, max_steps + 1):
        if mode in ("poh", "modal", "dialogue") and guarded_ui_mode:
            g_out = dispatch_ui_modal_guarded(
                mode,
                reader=reader,
                planners=planners,
                opts=opts,
                initial_plan=None,
                exec_click=exec_click,
                exec_key=exec_key,
                scroll_dispatcher=opts.get("scroll_dispatcher"),
                batch_dispatcher=batch_dispatcher,
                pending_action_path=opts.get("pending_action_path"),
                schedule_state_path=opts.get("schedule_state_path"),
                enforce_supervisor_fence=enforce_fence,
                worker_token=opts.get("worker_token"),
                wall_clock=wall_clock,
                mono_clock=clock,
                input_lock_fn=opts.get("input_lock_fn"),
            )
            g_st = str(g_out.get("status") or "")
            if g_st in ("completed", "not_open", "escalated", "wait_pending_confirm"):
                return {
                    **g_out,
                    "steps_executed": len(history),
                    "judge_calls": judge_calls,
                    "history": history,
                    "elapsed_ms": round((time.monotonic() - t0) * 1000, 1),
                }
            if g_st == "wait":
                history.append({"step": step_idx, "status": g_out.get("reason") or "wait", "action": "wait_tick", "tick": g_out.get("tick")})
                sleeper(0.05)
                continue
            history.append({
                "step": step_idx,
                "status": g_out.get("reason") or g_st,
                "hid_submitted": bool(g_out.get("hid_submitted")),
                "tick": g_out.get("tick"),
                "pending_action": g_out.get("pending_action"),
            })
            continue

        t_r = time.perf_counter()
        snap = dict(reader())
        rpc_ms = round((time.perf_counter() - t_r) * 1000, 2)
        stale_ms = snap.get("stale_ms")
        if not snap.get("logged_in"):
            return {
                "status": "escalated", "reason": "not_logged_in", "mode": mode,
                "steps_executed": step_idx - 1, "rpc_latency_ms": rpc_ms, "history": history,
            }
        if isinstance(stale_ms, (int, float)) and stale_ms > 2000:
            return {
                "status": "escalated", "reason": f"stale_rpc_{int(stale_ms)}ms", "mode": mode,
                "steps_executed": step_idx - 1, "rpc_latency_ms": rpc_ms, "history": history,
            }

        if mode == "equip":
            eq_plan = _plan_equip_loadout(snap, opts.get("items") or opts.get("item"))
            eq_status = eq_plan["status"]
            if eq_status == "done":
                return {
                    "status": "completed",
                    "reason": "done",
                    "mode": mode,
                    "tick": snap.get("tick"),
                    "rpc_latency_ms": rpc_ms,
                    "steps_executed": len(history),
                    "judge_calls": judge_calls,
                    "plan": eq_plan,
                    "history": history,
                    "elapsed_ms": round((time.monotonic() - t0) * 1000, 1),
                }
            if eq_status == "missing_items":
                return {
                    "status": "escalated",
                    "reason": eq_plan.get("reason") or "equip_items_missing",
                    "mode": mode,
                    "tick": snap.get("tick"),
                    "rpc_latency_ms": rpc_ms,
                    "steps_executed": len(history),
                    "judge_calls": judge_calls,
                    "plan": eq_plan,
                    "history": history,
                    "elapsed_ms": round((time.monotonic() - t0) * 1000, 1),
                }
            if dry_run:
                return {
                    "status": "dry_run",
                    "mode": mode,
                    "tick": snap.get("tick"),
                    "rpc_latency_ms": rpc_ms,
                    "next_plan": eq_plan,
                    "elapsed_ms": round((time.monotonic() - t0) * 1000, 1),
                }
            if batch_dispatcher is not None or dispatcher is None:
                run_batch = batch_dispatcher or (
                    lambda st: cua_backend.run_steps(st, delay_ms=180, foreground_fallback=True)
                )
                batch_res = run_batch(eq_plan["steps"])
                history.append({
                    "step": step_idx,
                    "status": "equip_batch",
                    "items": [it["name"] for it in eq_plan["to_equip"]],
                    "batch_count": len(eq_plan["steps"]),
                    "tick": snap.get("tick"),
                    "result": batch_res,
                })
            else:
                if eq_plan.get("open_inventory_tab") and eq_plan.get("inventory_tab_box"):
                    tb = eq_plan["inventory_tab_box"]
                    dispatcher(ClickTarget(button="left", canvas_box=tuple(tb), label="equip:open_inventory"), snap)
                for it in eq_plan["to_equip"]:
                    dispatcher(ClickTarget(button="left", canvas_box=tuple(it["slot_box"]), label=f"equip:{it['name']}"), snap)
                history.append({
                    "step": step_idx,
                    "status": "equip_batch",
                    "items": [it["name"] for it in eq_plan["to_equip"]],
                    "batch_count": len(eq_plan["steps"]),
                    "tick": snap.get("tick"),
                })
            # Poll briefly until equipment matches or timeout elapses.
            wait_deadline = time.monotonic() + min(float(opts.get("timeout", 2.0)), 2.5)
            while True:
                after_eq = dict(reader())
                recheck = _plan_equip_loadout(after_eq, opts.get("items") or opts.get("item"))
                if recheck["status"] == "done":
                    return {
                        "status": "completed",
                        "reason": "done",
                        "mode": mode,
                        "tick": after_eq.get("tick"),
                        "rpc_latency_ms": rpc_ms,
                        "steps_executed": len(history),
                        "judge_calls": judge_calls,
                        "plan": recheck,
                        "history": history,
                        "elapsed_ms": round((time.monotonic() - t0) * 1000, 1),
                    }
                if len(recheck["to_equip"]) < len(eq_plan["to_equip"]) or time.monotonic() >= wait_deadline:
                    break
                time.sleep(0.12)
            stuck_score += 1.0
            if stuck_score >= STUCK_ESCALATE_THRESHOLD:
                return {
                    "status": "escalated",
                    "reason": "equip_batch_unverified",
                    "mode": mode,
                    "tick": snap.get("tick"),
                    "steps_executed": len(history),
                    "stuck_score": round(stuck_score, 2),
                    "plan": recheck,
                    "history": history,
                    "elapsed_ms": round((time.monotonic() - t0) * 1000, 1),
                }
            continue

        if mode == "ge" and ge_action == "close":
            ge_now = snap.get("ge") if isinstance(snap.get("ge"), Mapping) else {}
            close_attempts = sum(1 for h in history if h.get("status") == "close_ge")
            if not ge_now.get("open"):
                return {
                    "status": "completed",
                    "reason": "ge_closed" if close_attempts else "already_closed",
                    "mode": mode,
                    "tick": snap.get("tick"),
                    "rpc_latency_ms": rpc_ms,
                    "steps_executed": len(history),
                    "judge_calls": judge_calls,
                    "history": history,
                    "elapsed_ms": round((time.monotonic() - t0) * 1000, 1),
                }
            close_plan = {"status": "close_ge", "action": "close", "key": "escape", "click_box": None}
            if dry_run:
                return {
                    "status": "dry_run",
                    "mode": mode,
                    "tick": snap.get("tick"),
                    "rpc_latency_ms": rpc_ms,
                    "next_plan": close_plan,
                    "elapsed_ms": round((time.monotonic() - t0) * 1000, 1),
                }
            if close_attempts >= 3:
                return {
                    "status": "escalated",
                    "reason": "ge_close_unverified",
                    "mode": mode,
                    "tick": snap.get("tick"),
                    "steps_executed": len(history),
                    "judge_calls": judge_calls,
                    "plan": close_plan,
                    "history": history,
                    "elapsed_ms": round((time.monotonic() - t0) * 1000, 1),
                }
            # Escape closes an open chatbox prompt first, then the GE interface (never types text).
            res = exec_key(key="escape", text=None, enter=False, snap=snap)
            after_close, closed = _ge_settle_after_click(
                snap,
                reader,
                settle_ticks=_GE_SETTLE_TICKS_DEFAULT,
                done=lambda s: not ((s.get("ge") or {}).get("open")) or (
                    bool(_open_input_prompt(snap)) and not _open_input_prompt(s)
                ),
                clock=clock,
                sleeper=sleeper,
            )
            history.append({
                "step": step_idx,
                "status": "close_ge",
                "key": "escape",
                "res": res,
                "verified": closed,
                "tick": after_close.get("tick"),
            })
            continue

        # Greedy {10,5,1} bank withdraw support for single-item `fast-step bank --action withdraw --qty N`
        step_opts: Dict[str, Any] = dict(opts)
        if mode == "bank" and normalize_bank_action(opts.get("action")) == "withdraw" and opts.get("item"):
            raw_q = str(opts.get("qty") or "").strip().lower()
            if raw_q.isdigit() and int(raw_q) > 0:
                target_w_qty = int(raw_q)
                w_item_name = str(opts["item"])
                if "_initial_withdraw_inv_qty" not in opts:
                    opts["_initial_withdraw_inv_qty"] = _count_matching_inventory(_inventory_counts(snap), w_item_name)
                cur_w_qty = _count_matching_inventory(_inventory_counts(snap), w_item_name)
                gained_w_qty = max(0, cur_w_qty - int(opts["_initial_withdraw_inv_qty"]))
                rem_w_qty = target_w_qty - gained_w_qty
                if rem_w_qty <= 0 and len(history) > 0:
                    return {
                        "status": "completed",
                        "reason": "withdrawn",
                        "mode": mode,
                        "tick": snap.get("tick"),
                        "rpc_latency_ms": rpc_ms,
                        "steps_executed": len(history),
                        "judge_calls": judge_calls,
                        "stuck_score": round(stuck_score, 2),
                        "withdrawn_qty": gained_w_qty,
                        "history": history,
                        "elapsed_ms": round((time.monotonic() - t0) * 1000, 1),
                    }
                step_opts["_effective_bank_qty"] = _choose_bank_withdraw_qty(
                    max(1, rem_w_qty),
                    dict(snap.get("bank") or {}),
                    item=w_item_name,
                )
        plan = _plan_mode(mode, snap, planners, step_opts)
        p_status = str(plan.get("status") or "").lower()

        if mode == "ge" and ge_action == "collect" and p_status == "collect" and not (plan.get("ready_slots") or _ge_ready_slot_ids(snap)):
            return {
                "status": "completed",
                "reason": "collected" if history else "nothing_to_collect",
                "mode": mode,
                "tick": snap.get("tick"),
                "rpc_latency_ms": rpc_ms,
                "steps_executed": len(history),
                "judge_calls": judge_calls,
                "plan": plan,
                "history": history,
                "elapsed_ms": round((time.monotonic() - t0) * 1000, 1),
            }

        if mode == "bank" and p_status in ("search_bank", "type_bank_search"):
            query = str(plan.get("query") or plan.get("text") or opts.get("item") or "").strip()
            prompt = _bank_search_prompt(snap)
            already_typed_search = any(h.get("status") == "type_bank_search" for h in history)
            search_click_count = sum(1 for h in history if h.get("status") == "search_bank")
            if prompt and query:
                staged = str(prompt.get("value") or "").removesuffix("*").strip().lower()
                if staged != query.lower():
                    plan = {
                        **plan,
                        "status": "type_bank_search",
                        "click_box": None,
                        "text": query,
                        "submit": True,
                    }
                    p_status = "type_bank_search"
                elif already_typed_search:
                    return {
                        "status": "escalated",
                        "reason": "bank_item_not_found_after_search",
                        "mode": mode,
                        "tick": snap.get("tick"),
                        "steps_executed": len(history),
                        "judge_calls": judge_calls,
                        "plan": plan,
                        "history": history,
                        "elapsed_ms": round((time.monotonic() - t0) * 1000, 1),
                    }
                else:
                    plan = {
                        **plan,
                        "status": "type_bank_search",
                        "click_box": None,
                        "text": "",
                        "key": "Enter",
                        "submit": True,
                    }
                    p_status = "type_bank_search"
            elif already_typed_search:
                return {
                    "status": "escalated",
                    "reason": "bank_item_not_found_after_search",
                    "mode": mode,
                    "tick": snap.get("tick"),
                    "steps_executed": len(history),
                    "judge_calls": judge_calls,
                    "plan": plan,
                    "history": history,
                    "elapsed_ms": round((time.monotonic() - t0) * 1000, 1),
                }
            elif search_click_count >= 2 and query:
                # Never type into bank search unless input_prompt is actually open;
                # allow up to 2 clicks so click #1 can clear a prior active bank filter
                # and click #2 opens the fresh search prompt.
                return {
                    "status": "escalated",
                    "reason": "bank_search_prompt_not_open",
                    "mode": mode,
                    "tick": snap.get("tick"),
                    "steps_executed": len(history),
                    "judge_calls": judge_calls,
                    "plan": plan,
                    "history": history,
                    "elapsed_ms": round((time.monotonic() - t0) * 1000, 1),
                }
            elif p_status == "type_bank_search":
                # Planner expected an open prompt, but prompt is closed — fall back to clicking search_box.
                search_box = (snap.get("bank") or {}).get("controls", {}).get("search_box")
                plan = {**plan, "status": "search_bank", "click_box": search_box, "text": None, "key": None}
                p_status = "search_bank"

        if p_status in COMPLETED_PLAN_STATUSES or (p_status in NOT_OPEN_PLAN_STATUSES and len(history) > 0):
            return {
                "status": "completed",
                "reason": p_status,
                "mode": mode,
                "tick": snap.get("tick"),
                "rpc_latency_ms": rpc_ms,
                "steps_executed": len(history),
                "judge_calls": judge_calls,
                "stuck_score": round(stuck_score, 2),
                "plan": plan,
                "history": history,
                "elapsed_ms": round((time.monotonic() - t0) * 1000, 1),
            }

        if p_status in NOT_OPEN_PLAN_STATUSES:
            return {
                "status": "not_open",
                "reason": p_status,
                "mode": mode,
                "tick": snap.get("tick"),
                "rpc_latency_ms": rpc_ms,
                "steps_executed": 0,
                "judge_calls": judge_calls,
                "stuck_score": round(stuck_score, 2),
                "plan": plan,
                "history": history,
                "elapsed_ms": round((time.monotonic() - t0) * 1000, 1),
            }

        # Pareto A4: inline auto-collect on GE no_empty_slot when ready_slots > 0.
        if mode == "ge" and p_status == "no_empty_slot":
            collect_box = _ge_ready_collect_box(plan, snap)
            if collect_box is not None:
                plan = {**plan, "status": "auto_collect", "click_box": collect_box}
                p_status = "auto_collect"

        # Pareto A4: same-status no-progress early bailout (>=2 identical (status, state_fp)) for GE/Bank.
        if not dry_run and mode in ("ge", "bank") and p_status not in ("set_quantity_mode", "search_bank"):
            fp_key = (p_status, _mode_state_fingerprint(mode, snap))
            if fp_key == prev_fp_key:
                same_fp_count += 1
            else:
                prev_fp_key = fp_key
                same_fp_count = 1
            if same_fp_count >= 2:
                return {
                    "status": "escalated",
                    "reason": f"no_progress:{p_status}",
                    "mode": mode,
                    "tick": snap.get("tick"),
                    "rpc_latency_ms": rpc_ms,
                    "steps_executed": len(history),
                    "judge_calls": judge_calls,
                    "stuck_score": round(stuck_score, 2),
                    "plan": plan,
                    "history": history,
                    "elapsed_ms": round((time.monotonic() - t0) * 1000, 1),
                }

        if mode in ("poh", "modal", "dialogue") and p_status in UI_MODAL_FAIL_CLOSED_STATUSES:
            return {
                "status": "escalated",
                "reason": p_status,
                "mode": mode,
                "tick": snap.get("tick"),
                "rpc_latency_ms": rpc_ms,
                "steps_executed": len(history),
                "judge_calls": judge_calls,
                "stuck_score": round(stuck_score, 2),
                "plan": plan,
                "history": history,
                "elapsed_ms": round((time.monotonic() - t0) * 1000, 1),
            }

        if mode in ("poh", "modal", "dialogue") and (
            p_status in UI_MODAL_WAIT_STATUSES or str(plan.get("action") or "").lower() == "wait_tick"
        ):
            if dry_run:
                return {
                    "status": "dry_run",
                    "mode": mode,
                    "tick": snap.get("tick"),
                    "rpc_latency_ms": rpc_ms,
                    "next_plan": plan,
                    "elapsed_ms": round((time.monotonic() - t0) * 1000, 1),
                }
            history.append({"step": step_idx, "status": p_status or "wait", "action": "wait_tick", "tick": snap.get("tick")})
            sleeper(0.05)
            continue

        if mode == "poh" and p_status == "scroll_house_board":
            hb_s = (snap.get("poh") or {}).get("house_board") if isinstance(snap.get("poh"), Mapping) else {}
            s_box = _norm_valid_box(
                plan.get("scroll_box")
                or plan.get("click_box")
                or (hb_s.get("list_box") if isinstance(hb_s, Mapping) else None)
                or (hb_s.get("viewport_box") if isinstance(hb_s, Mapping) else None)
            )
            if dry_run:
                return {
                    "status": "dry_run",
                    "mode": mode,
                    "tick": snap.get("tick"),
                    "rpc_latency_ms": rpc_ms,
                    "next_plan": plan,
                    "elapsed_ms": round((time.monotonic() - t0) * 1000, 1),
                }
            if s_box is None:
                return {
                    "status": "escalated",
                    "reason": "non_executable_plan:scroll_house_board",
                    "mode": mode,
                    "tick": snap.get("tick"),
                    "steps_executed": len(history),
                    "plan": plan,
                    "history": history,
                    "elapsed_ms": round((time.monotonic() - t0) * 1000, 1),
                }
            s_count = sum(1 for h in history if h.get("status") == "scroll_house_board")
            if s_count >= MAX_HOUSE_BOARD_SCROLL_ATTEMPTS:
                return {
                    "status": "escalated",
                    "reason": "scroll_attempts_exhausted",
                    "mode": mode,
                    "tick": snap.get("tick"),
                    "steps_executed": len(history),
                    "scroll_attempts": s_count,
                    "plan": plan,
                    "history": history,
                    "elapsed_ms": round((time.monotonic() - t0) * 1000, 1),
                }
            s_res = _dispatch_scroll_action(
                s_box,
                direction=str(plan.get("direction") or "down"),
                clicks=int(plan.get("clicks") or 3),
                snap=snap,
                scroll_dispatcher=opts.get("scroll_dispatcher"),
                batch_dispatcher=batch_dispatcher,
            )
            history.append({"step": step_idx, "status": "scroll_house_board", "res": s_res, "tick": snap.get("tick")})
            continue

        if mode == "dialogue" and str(plan.get("action") or "").lower() == "click_box" and plan.get("key") is None:
            dlg_box = _norm_valid_box(plan.get("click_box"))
            if dry_run:
                return {
                    "status": "dry_run",
                    "mode": mode,
                    "tick": snap.get("tick"),
                    "rpc_latency_ms": rpc_ms,
                    "next_plan": plan,
                    "elapsed_ms": round((time.monotonic() - t0) * 1000, 1),
                }
            if dlg_box is None:
                return {
                    "status": "escalated",
                    "reason": "non_executable_plan:dialogue_click_box_missing",
                    "mode": mode,
                    "tick": snap.get("tick"),
                    "steps_executed": len(history),
                    "plan": plan,
                    "history": history,
                    "elapsed_ms": round((time.monotonic() - t0) * 1000, 1),
                }
            preds = _default_predicates(mode, plan)
            tgt = ClickTarget(button="left", canvas_box=tuple(dlg_box), label=f"dialogue:{p_status}:click_box")
            vc = verified_click(
                tgt,
                preds,
                goal=str(opts.get("goal") or f"dialogue:{p_status}"),
                timeout_s=float(opts.get("timeout", 2.0)),
                history=history,
                judge=judge,
                reader=reader,
                dispatcher=exec_click,
            )
            if vc.get("judge_invoked"):
                judge_calls += 1
            history.append({"step": step_idx, "status": p_status, "action": "click_box", "verified": vc["status"] == "verified", "tick": snap.get("tick")})
            if vc["status"] == "verified":
                stuck_score = max(0.0, stuck_score - 0.5)
                continue
            stuck_score += 1.0
            if stuck_score >= STUCK_ESCALATE_THRESHOLD:
                return {
                    "status": "escalated",
                    "reason": f"unverified_click_stuck_{stuck_score:.1f}",
                    "mode": mode,
                    "tick": snap.get("tick"),
                    "steps_executed": len(history),
                    "stuck_score": round(stuck_score, 2),
                    "last_result": vc,
                    "history": history,
                    "elapsed_ms": round((time.monotonic() - t0) * 1000, 1),
                }
            continue

        ambig = _judge_ambiguous_branch(mode, plan, snap, opts, judge, history)
        if ambig is not None:
            tpl, j_out = ambig
            judge_calls += 1
            gate = j_out.get("gate") or {}
            if not gate.get("should_execute"):
                return {
                    "status": "escalated",
                    "reason": gate.get("reason") or j_out.get("reason") or f"judge_escalated:{tpl}",
                    "mode": mode,
                    "tick": snap.get("tick"),
                    "rpc_latency_ms": rpc_ms,
                    "steps_executed": len(history),
                    "judge_calls": judge_calls,
                    "judge_template": tpl,
                    "judge": j_out,
                    "plan": plan,
                    "history": history,
                    "elapsed_ms": round((time.monotonic() - t0) * 1000, 1),
                }
            chosen_action = str(gate.get("gated_action"))
            if mode == "dialogue" and chosen_action.startswith("opt_"):
                opt_key = chosen_action.removeprefix("opt_")
                matched = next(
                    (o for o in (plan.get("options") or []) if o.get("key") is not None and str(o.get("key")) == opt_key),
                    None,
                )
                if matched is None and opt_key.isdigit():
                    opt_idx = int(opt_key)
                    opts_list = list(plan.get("options") or [])
                    if 0 <= opt_idx < len(opts_list):
                        matched = opts_list[opt_idx]
                matched_key = matched.get("key") if isinstance(matched, Mapping) else opt_key
                plan = {
                    **plan,
                    "status": "choose",
                    "action": "click_box" if matched_key is None else "press_key",
                    "key": str(matched_key) if matched_key is not None else None,
                    "click_box": matched.get("box") if isinstance(matched, Mapping) else None,
                }
            elif mode == "ge" and chosen_action.startswith("row_"):
                idx = int(chosen_action.removeprefix("row_"))
                rows = (snap.get("ge") or {}).get("search_results") or []
                row = rows[idx] if 0 <= idx < len(rows) else None
                if row and row.get("box"):
                    plan = {**plan, "status": "select_search_result", "click_box": row["box"], "item": row.get("name")}
            else:
                return {
                    "status": "escalated",
                    "reason": f"judge_action_requires_frontier:{chosen_action}",
                    "mode": mode,
                    "tick": snap.get("tick"),
                    "judge": j_out,
                    "plan": plan,
                    "history": history,
                }

        if dry_run:
            return {
                "status": "dry_run",
                "mode": mode,
                "tick": snap.get("tick"),
                "rpc_latency_ms": rpc_ms,
                "judge_route": judge.status() if judge is not None else {"ready": False, "provider": "none"},
                "next_plan": plan,
                "elapsed_ms": round((time.monotonic() - t0) * 1000, 1),
            }

        # High-stakes GE confirm guard
        if mode == "ge" and p_status == "confirm":
            ok_guard, guard_reason = _ge_confirm_guard_ok(snap, opts)
            if not ok_guard:
                return {
                    "status": "escalated",
                    "reason": f"high_stakes_guard:{guard_reason}",
                    "mode": mode,
                    "tick": snap.get("tick"),
                    "steps_executed": len(history),
                    "plan": plan,
                    "history": history,
                }

        # Bank custom-X configuration & verified AWT-safe digit entry (only for genuine qty > 40)
        if mode == "bank" and p_status == "configure_x" and not dry_run:
            x_box = plan.get("click_box") or (snap.get("bank") or {}).get("controls", {}).get("qty_x_box")
            desired_x = int(plan.get("desired_x") or (int(str(opts.get("qty"))) if str(opts.get("qty") or "").isdigit() else 1))
            if not x_box:
                return {
                    "status": "escalated",
                    "reason": "non_executable_plan:configure_x",
                    "mode": mode,
                    "tick": snap.get("tick"),
                    "steps_executed": len(history),
                    "judge_calls": judge_calls,
                    "plan": plan,
                    "history": history,
                    "elapsed_ms": round((time.monotonic() - t0) * 1000, 1),
                }
            cx = _execute_bank_configure_x(
                click_box=x_box,
                desired_x=desired_x,
                reader=reader,
                exec_click=exec_click,
                history=history,
                judge=judge,
                timeout_s=float(opts.get("timeout", 2.0)),
            )
            history.append({"step": step_idx, "status": "configure_x", "desired_x": desired_x, "verified": bool(cx.get("ok")), "tick": snap.get("tick")})
            if cx.get("ok"):
                stuck_score = max(0.0, stuck_score - 0.5)
                continue
            return {
                "status": "escalated",
                "reason": str(cx.get("reason") or "configure_x_failed"),
                "mode": mode,
                "tick": snap.get("tick"),
                "steps_executed": len(history),
                "judge_calls": judge_calls,
                "plan": plan,
                "history": history,
                "elapsed_ms": round((time.monotonic() - t0) * 1000, 1),
            }

        if mode == "bank" and p_status == "type_x_quantity" and not dry_run:
            desired_x = int(plan.get("desired_x") or (int(str(opts.get("qty"))) if str(opts.get("qty") or "").isdigit() else 1))
            tx = _execute_verified_x_type(
                desired_x=desired_x,
                snap=snap,
                reader=reader,
                key_fn=exec_key,
                timeout_s=float(opts.get("timeout", 1.5)),
            )
            history.append({"step": step_idx, "status": "type_x_quantity", "desired_x": desired_x, "verified": bool(tx.get("ok")), "tick": tx.get("tick", snap.get("tick"))})
            if tx.get("ok"):
                stuck_score = max(0.0, stuck_score - 0.5)
                continue
            return {
                "status": "escalated",
                "reason": str(tx.get("reason") or "type_x_quantity_failed"),
                "mode": mode,
                "tick": snap.get("tick"),
                "steps_executed": len(history),
                "judge_calls": judge_calls,
                "plan": plan,
                "history": history,
                "elapsed_ms": round((time.monotonic() - t0) * 1000, 1),
            }

        box = plan.get("click_box")
        if isinstance(box, (list, tuple)) and len(box) == 4:
            preds = _default_predicates(mode, plan)
            if mode == "bank" and (snap.get("menu") or {}).get("open"):
                pre_menu_box = (
                    _bank_menu_withdraw_box(
                        snap,
                        plan.get("item_name") or opts.get("item"),
                        plan.get("qty") or opts.get("qty"),
                    )
                    if p_status == "withdraw_item" or opts.get("action") == "withdraw"
                    else None
                )
                if pre_menu_box is not None:
                    vc_pre = verified_click(
                        ClickTarget(button="left", canvas_box=pre_menu_box, label="bank:menu_withdraw"),
                        preds,
                        goal=str(opts.get("goal") or "bank:menu_withdraw"),
                        timeout_s=float(opts.get("timeout", 2.0)),
                        history=history,
                        judge=judge,
                        reader=reader,
                        dispatcher=exec_click,
                    )
                    if vc_pre.get("judge_invoked"):
                        judge_calls += 1
                    history.append({"step": step_idx, "status": "menu_withdraw", "verified": vc_pre["status"] == "verified", "tick": snap.get("tick")})
                    if vc_pre["status"] == "verified":
                        stuck_score = max(0.0, stuck_score - 0.5)
                        continue
                cancel_box = _bank_menu_cancel_box(snap)
                if cancel_box is not None:
                    verified_click(
                        ClickTarget(button="left", canvas_box=cancel_box, label="bank:menu_cancel"),
                        ["menu_closed"],
                        goal=str(opts.get("goal") or "bank:menu_cancel"),
                        timeout_s=float(opts.get("timeout", 1.0)),
                        history=history,
                        judge=None,
                        reader=reader,
                        dispatcher=exec_click,
                    )
                    snap = dict(reader())
            tgt = ClickTarget(
                button="left",
                canvas_box=(int(box[0]), int(box[1]), int(box[2]), int(box[3])),
                label=f"{mode}:{p_status}",
            )
            vc = verified_click(
                tgt,
                preds,
                goal=str(opts.get("goal") or f"{mode}:{p_status}"),
                timeout_s=float(opts.get("timeout", 2.0)),
                history=history,
                judge=judge,
                reader=reader,
                dispatcher=exec_click,
            )
            if vc.get("judge_invoked"):
                judge_calls += 1
            prev_status = history[-1].get("status") if history else None
            history.append({"step": step_idx, "status": p_status, "verified": vc["status"] == "verified", "tick": snap.get("tick")})
            after_menu_open = bool((vc.get("delta") or {}).get("after_rpc", {}).get("menu_open"))
            if vc["status"] == "verified" and not (mode == "bank" and after_menu_open):
                if mode == "ge":
                    if p_status in ("collect", "auto_collect"):
                        settled_snap, settled = _ge_settle_after_click(
                            snap,
                            reader,
                            settle_ticks=_GE_SETTLE_TICKS_COLLECT,
                            done=lambda s: _ge_collect_evidence(snap, s) is not None,
                            clock=clock,
                            sleeper=sleeper,
                        )
                        evidence = _ge_collect_evidence(snap, settled_snap) if settled else None
                        history[-1].update({"settled": settled, "evidence": evidence, "settle_tick": settled_snap.get("tick")})
                        if p_status == "collect" and evidence is not None:
                            # Collect-all is one CC_OP: proven by selection/inv/slot delta even if slot
                            # state refreshes a tick later. Re-clicking would just burn steps.
                            return {
                                "status": "completed",
                                "reason": "collected",
                                "mode": mode,
                                "tick": settled_snap.get("tick"),
                                "rpc_latency_ms": rpc_ms,
                                "steps_executed": len(history),
                                "judge_calls": judge_calls,
                                "evidence": evidence,
                                "ready_slots_after": _ge_ready_slot_ids(settled_snap),
                                "plan": plan,
                                "history": history,
                                "elapsed_ms": round((time.monotonic() - t0) * 1000, 1),
                            }
                    else:
                        settled_snap, settled = _ge_settle_after_click(
                            snap, reader, settle_ticks=_GE_SETTLE_TICKS_DEFAULT, clock=clock, sleeper=sleeper,
                        )
                        history[-1].update({"settled": settled, "settle_tick": settled_snap.get("tick")})
                        if p_status == "confirm":
                            return {
                                "status": "completed",
                                "reason": "offer_posted",
                                "mode": mode,
                                "tick": settled_snap.get("tick"),
                                "rpc_latency_ms": rpc_ms,
                                "steps_executed": len(history),
                                "judge_calls": judge_calls,
                                "stuck_score": round(stuck_score, 2),
                                "plan": plan,
                                "history": history,
                                "elapsed_ms": round((time.monotonic() - t0) * 1000, 1),
                            }
                if mode == "bank" and p_status in ("withdraw_item", "deposit_all", "deposit_gear", "close_bank") and step_idx < max_steps:
                    if p_status == "withdraw_item" and str(opts.get("qty") or "").strip().isdigit() and opts.get("item"):
                        after_w = dict(reader())
                        gained_now = _count_matching_inventory(_inventory_counts(after_w), str(opts["item"])) - int(opts.get("_initial_withdraw_inv_qty", 0))
                        if gained_now < int(str(opts["qty"]).strip()):
                            continue
                    done_reason = "withdrawn" if p_status == "withdraw_item" else "done"
                    return {
                        "status": "completed",
                        "reason": done_reason,
                        "mode": mode,
                        "tick": snap.get("tick"),
                        "rpc_latency_ms": rpc_ms,
                        "steps_executed": len(history),
                        "judge_calls": judge_calls,
                        "stuck_score": round(stuck_score, 2),
                        "plan": plan,
                        "history": history,
                        "elapsed_ms": round((time.monotonic() - t0) * 1000, 1),
                    }
                if mode == "bank" and p_status == "set_quantity_mode" and prev_status == "set_quantity_mode":
                    stuck_score += 1.0
                    if stuck_score >= STUCK_ESCALATE_THRESHOLD:
                        return {
                            "status": "escalated",
                            "reason": "bank_quantity_mode_stuck",
                            "mode": mode,
                            "tick": snap.get("tick"),
                            "steps_executed": len(history),
                            "stuck_score": round(stuck_score, 2),
                            "judge_calls": judge_calls,
                            "last_result": vc,
                            "history": history,
                            "elapsed_ms": round((time.monotonic() - t0) * 1000, 1),
                        }
                else:
                    stuck_score = max(0.0, stuck_score - 0.5)
                continue
            if mode == "bank" and after_menu_open:
                snap_menu = dict(reader())
                menu_box = (
                    _bank_menu_quantity_box(snap_menu)
                    if p_status == "set_quantity_mode"
                    else _bank_menu_withdraw_box(
                        snap_menu,
                        plan.get("item_name") or opts.get("item"),
                        plan.get("qty") or opts.get("qty"),
                    )
                )
                menu_label = "bank:menu_quantity" if p_status == "set_quantity_mode" else "bank:menu_withdraw"
                menu_preds = ["menu_closed", "prompt_open"] if p_status == "set_quantity_mode" else preds
                if menu_box is not None:
                    vc_menu = verified_click(
                        ClickTarget(button="left", canvas_box=menu_box, label=menu_label),
                        menu_preds,
                        goal=str(opts.get("goal") or menu_label),
                        timeout_s=float(opts.get("timeout", 2.0)),
                        history=history,
                        judge=judge,
                        reader=reader,
                        dispatcher=exec_click,
                    )
                    if vc_menu.get("judge_invoked"):
                        judge_calls += 1
                    history.append({"step": step_idx, "status": menu_label.split(":", 1)[1], "verified": vc_menu["status"] == "verified", "tick": snap_menu.get("tick")})
                    if vc_menu["status"] == "verified":
                        stuck_score = max(0.0, stuck_score - 0.5)
                        continue
                    vc = vc_menu
            elif vc["status"] == "verified":
                stuck_score = max(0.0, stuck_score - 0.5)
                continue
            if mode == "bank" and p_status == "search_bank":
                search_clicks_done = sum(1 for h in history if h.get("status") == "search_bank")
                if search_clicks_done < 2:
                    # Click #1 may have cleared an active prior bank search filter without opening
                    # the chatbox prompt; retry clicking Search once to open the fresh prompt.
                    continue
            stuck_score += 1.0
            j_out = vc.get("judge") or {}
            j_gate = j_out.get("gate") or {}
            if stuck_score >= STUCK_ESCALATE_THRESHOLD or not j_gate.get("should_execute"):
                return {
                    "status": "escalated",
                    "reason": j_gate.get("reason") or f"unverified_click_stuck_{stuck_score:.1f}",
                    "mode": mode,
                    "tick": snap.get("tick"),
                    "steps_executed": len(history),
                    "stuck_score": round(stuck_score, 2),
                    "judge_calls": judge_calls,
                    "last_result": vc,
                    "history": history,
                    "elapsed_ms": round((time.monotonic() - t0) * 1000, 1),
                }
            # Retry once when judge authorizes retry_exact_box / retry_once
            stuck_score += 0.5
            continue

        # Key or text step (dialogue Space/1-5, GE search / prompt typing)
        key = plan.get("key")
        text = plan.get("text")
        if mode == "bank" and p_status in ("type_bank_search", "search_bank") and text is not None and str(text).strip():
            text = _sanitize_bank_search_query(text)
        if text is not None and str(text) == "" and key:
            # press_enter_retry: value already staged -> press the key only (never backspace-clear).
            text = None
        if key or text is not None:
            submit = bool(plan.get("submit"))
            if mode in ("ge", "bank") and text is not None and str(key or "").strip().lower() in ("enter", "return"):
                # Numeric / bank search prompts plan text + key=Enter: characters then Return
                # in one discrete batch. Without it the draft is staged but never committed.
                submit = True
            try:
                res = exec_key(
                    key=str(key) if (key and text is None) else None,
                    text=str(text) if text is not None else None,
                    enter=submit,
                    snap=snap,
                )
            except ValueError as exc:
                return {
                    "status": "escalated",
                    "reason": f"key_dispatch_refused:{p_status}",
                    "detail": str(exc),
                    "mode": mode,
                    "tick": snap.get("tick"),
                    "steps_executed": len(history),
                    "judge_calls": judge_calls,
                    "plan": plan,
                    "history": history,
                    "elapsed_ms": round((time.monotonic() - t0) * 1000, 1),
                }
            enter_sent = submit or str(key or "").strip().lower() in ("enter", "return")
            if mode == "ge" and enter_sent and _open_input_prompt(snap):
                after_key = _wait_prompt_closed(reader, timeout_s=float(opts.get("timeout", 2.0)), clock=clock, sleeper=sleeper)
            else:
                after_key = _wait_after_key(mode, snap, reader, timeout_s=float(opts.get("timeout", 1.2)))
            history.append({"step": step_idx, "status": p_status, "key": key, "text": text, "res": res, "tick": after_key.get("tick")})
            continue

        return {
            "status": "escalated",
            "reason": f"non_executable_plan:{p_status}",
            "mode": mode,
            "tick": snap.get("tick"),
            "steps_executed": len(history),
            "judge_calls": judge_calls,
            "plan": plan,
            "history": history,
            "elapsed_ms": round((time.monotonic() - t0) * 1000, 1),
        }

    limit_out: Dict[str, Any] = {
        "status": "step_limit_reached",
        "mode": mode,
        "steps_executed": len(history),
        "judge_calls": judge_calls,
        "stuck_score": round(stuck_score, 2),
        "history": history,
        "elapsed_ms": round((time.monotonic() - t0) * 1000, 1),
    }
    if mode == "dialogue":
        try:
            tail_snap = dict(reader())
            tail_dlg = tail_snap.get("dialogue") if isinstance(tail_snap.get("dialogue"), Mapping) else {}
            if tail_dlg.get("open"):
                limit_out["dialogue"] = {
                    k: tail_dlg.get(k)
                    for k in ("open", "kind", "speaker", "text", "options", "option_items")
                    if tail_dlg.get(k) is not None
                }
        except Exception:
            pass
    return limit_out


def _cli(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="3-Tier OSRS Fast-Step Loop (Tier-0 RPC + cua-driver -> Tier-1 Judge -> Pi)")
    parser.add_argument("mode", choices=["ge", "bank", "dialogue", "travel", "poh", "modal", "equip", "walk"])
    parser.add_argument("--max-steps", type=int, default=None)
    parser.add_argument("--dest", default=None, help="Destination X,Y,P or named POI for `walk` mode")
    parser.add_argument("--hop", type=int, default=14, help="Hop tile distance for `walk` mode (1..14)")
    parser.add_argument("--lead", type=int, default=5, help="Lookahead lead tiles before queuing next hop")
    parser.add_argument("--arrive", type=int, default=3, help="Arrival Chebyshev radius for `walk` mode")
    parser.add_argument("--minimap-only", action="store_true", help="Disable the hybrid canvas movement policy")
    parser.add_argument("--kite", "--allow-low-hp", dest="allow_low_hp", action="store_true", help="Allow combat kiting/repositioning without aborting on low HP")
    parser.add_argument("--force-admit", action="store_true", help="Bypass Phase 2 pre-edge Admission Gate on walk crossings (emergency/test only)")
    parser.add_argument("--time-budget-s", type=float, default=22.0, help="Wall-clock budget in seconds for `walk` mode (default: 22.0)")
    parser.add_argument("--action", default=None)
    parser.add_argument("--item", default=None)
    parser.add_argument("--items", default=None, help="Comma-separated item names for `equip` mode")
    parser.add_argument("--loadout", default=None, help="Verified <=16-action bank loadout 'Item:Qty,...' for `bank` mode")
    parser.add_argument("--keep", default=None, help="Comma-separated protected item names retained during `bank --loadout`")
    parser.add_argument("--qty", default=None)
    parser.add_argument("--price", type=int, default=None)
    parser.add_argument("--slot", type=int, default=None)
    parser.add_argument("--bump", type=int, default=0)
    parser.add_argument("--target", default=None)
    parser.add_argument("--target-world", type=int, default=None, help="Target world ID for `modal` mode")
    parser.add_argument("--allow-unsafe-worlds", action="store_true", help="Allow PvP/high-risk worlds in `modal` mode")
    parser.add_argument("--require-altar", action="store_true", help="Require gilded altar host in `poh` mode")
    parser.add_argument("--no-visit-last", action="store_true", help="Disable Visit-Last shortcut in `poh` mode")
    parser.add_argument("--preset", default=None)
    parser.add_argument("--choose", action="append", dest="choices", default=None)
    parser.add_argument("--goal", default="")
    parser.add_argument("--budget-cap", type=int, default=None)
    parser.add_argument("--timeout", type=float, default=2.0)
    parser.add_argument("--judge", choices=["off", "auto", "oracle", "openai", "jev", "kev"], default="off")
    parser.add_argument("--allow-keychain", action="store_true")
    parser.add_argument("--dry-run", action="store_true", help="Plan and run RPC precheck only (zero live input)")
    args = parser.parse_args(argv)

    judge = None if (args.judge == "off" or args.mode in ("walk", "equip")) else DecisionJudge(
        provider=args.judge,
        allow_keychain=args.allow_keychain,
        calibration_log=DEFAULT_CALIBRATION_LOG,
        persistent_oracle=not args.dry_run,
    )
    try:
        out = run_fast_steps(
            args.mode,
            max_steps=args.max_steps,
            dry_run=args.dry_run,
            judge=judge,
            dest=args.dest,
            hop=args.hop,
            lead=args.lead,
            arrive=args.arrive,
            minimap_only=args.minimap_only,
            allow_low_hp=args.allow_low_hp,
            force_admit=args.force_admit,
            time_budget_s=args.time_budget_s,
            action=args.action,
            item=args.item,
            items=args.items,
            loadout=args.loadout,
            keep=args.keep,
            qty=args.qty,
            price=args.price,
            slot=args.slot,
            bump=args.bump,
            target=args.target,
            target_world=args.target_world,
            allow_unsafe_worlds=args.allow_unsafe_worlds,
            require_altar=args.require_altar,
            prefer_visit_last=not args.no_visit_last,
            preset=args.preset,
            choices=args.choices,
            goal=args.goal,
            budget_cap=args.budget_cap,
            timeout=args.timeout,
        )
    except Exception as exc:  # noqa: BLE001 - CLI contract: always structured JSON, never a raw traceback
        out = {
            "status": "error",
            "reason": f"{type(exc).__name__}: {exc}",
            "mode": args.mode,
            "action": args.action,
        }
    finally:
        if judge is not None:
            judge.close()
    print(json.dumps(out, indent=2))
    return 0 if out["status"] in ("completed", "dry_run", "step_limit_reached", "time_budget_reached", "obstacle", "interrupt") else 2


if __name__ == "__main__":
    raise SystemExit(_cli())
