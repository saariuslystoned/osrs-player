#!/usr/bin/env python3
"""Tier-0 1-call combat primitives: `rs pray` and `rs cast`.

Eliminates multi-turn LLM latency on prayer switching and elemental spell swaps
(e.g., Dagannoth Mother color phases) by reading loopback `/v1/prayer`, `/v1/spells`,
and `/v1/entities` directly and dispatching verified CUA clicks under the urgent
input lock. Python 3.12 stdlib only.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

_TOOLS_DIR = Path(__file__).resolve().parent
if str(_TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(_TOOLS_DIR))

try:
    from . import boss_state_machines
    from . import combat_guard
    from . import cua_backend
except ImportError:  # pragma: no cover - direct script execution
    import boss_state_machines  # type: ignore[no-redef]
    import combat_guard  # type: ignore[no-redef]
    import cua_backend  # type: ignore[no-redef]

DEFAULT_COMBAT_TAB_BOX = [522, 168, 38, 36]
DEFAULT_INVENTORY_TAB_BOX = [627, 168, 33, 36]
DEFAULT_MAGIC_TAB_BOX = [726, 168, 33, 36]
DEFAULT_PRAYER_TAB_BOX = [693, 168, 33, 36]
DEFAULT_SPELL_SUBMENU_BACK_BOX = [554, 237, 40, 40]
DEFAULT_AUTOCAST_BUTTON_BOX = [638, 345, 72, 42]
DEFAULT_DEFENSIVE_AUTOCAST_BUTTON_BOX = [638, 295, 72, 42]
DEFAULT_VIEWPORT = (4, 4, 512, 334)
DEFAULT_LOOP_MAX_SECONDS = 22.0
HARD_LOOP_CAP_SECONDS = 25.0

# Exact OSRS varbit 276 (`AUTOCAST_SPELL`) IDs for Standard Spellbook autocast spells.
AUTOCAST_SPELL_IDS: Dict[str, int] = {
    "windstrike": 1,
    "waterstrike": 2,
    "earthstrike": 3,
    "firestrike": 4,
    "windbolt": 5,
    "waterbolt": 6,
    "earthbolt": 7,
    "firebolt": 8,
    "windblast": 9,
    "waterblast": 10,
    "earthblast": 11,
    "fireblast": 12,
    "windwave": 13,
    "waterwave": 14,
    "earthwave": 15,
    "firewave": 16,
    "crumbleundead": 17,
    "ibanblast": 47,
    "windsurge": 48,
    "watersurge": 49,
    "earthsurge": 50,
    "firesurge": 51,
    "magicdart": 52,
}

# Fixed-mode OSRS Standard Spellbook autocast picker grid (widget group 201, 4 columns).
# Calibrated against live varbit 276 telemetry: columns x=560+44*c are exact; row pitch is 32px
# starting at y=213 (previous 44px pitch landed y=283 on Row 2 Blast instead of Row 1 Bolt!).
_AUTOCAST_GRID_ORDER: Tuple[str, ...] = (
    "windstrike", "waterstrike", "earthstrike", "firestrike",
    "windbolt", "waterbolt", "earthbolt", "firebolt",
    "windblast", "waterblast", "earthblast", "fireblast",
    "windwave", "waterwave", "earthwave", "firewave",
    "windsurge", "watersurge", "earthsurge", "firesurge",
)
AUTOCAST_PICKER_BOXES: Dict[str, List[int]] = {
    name: [562 + (idx % 4) * 44, 213 + (idx // 4) * 32, 24, 24]
    for idx, name in enumerate(_AUTOCAST_GRID_ORDER)
}

_NON_AUTOCAST_STAVES = frozenset({
    "dramen staff",
    "lunar staff",
    "guthix staff",
    "saradomin staff",
    "zamorak staff",
    "pharaoh's sceptre",
})

# Verified against RuneLite `net.runelite.api.gameval.NpcID` (HORROR_DAGGANOTH_* / NZONE_HORROR_DAGGANOTH_*).
DAGANNOTH_MOTHER_WEAKNESS_BY_ID: Dict[int, str] = {
    980: "wind",
    981: "wind",
    982: "wind",
    983: "wind",
    984: "water",
    985: "fire",
    986: "earth",
    987: "ranged",
    988: "melee",
    6300: "wind",
    6301: "water",
    6302: "fire",
    6303: "earth",
    6304: "ranged",
    6305: "melee",
    6361: "wind",
    6362: "water",
    6363: "fire",
    6364: "earth",
    6365: "ranged",
    6366: "melee",
}


def _build_shared_boss_profiles() -> Dict[str, Dict[str, Any]]:
    """Derive Tier-0 boss profiles directly from `combat_guard.BOSS_PROFILES` (single source of truth)."""
    profiles: Dict[str, Dict[str, Any]] = {}
    for raw_name, raw_prof in combat_guard.BOSS_PROFILES.items():
        key = raw_name.replace("-", "_").replace(" ", "_")
        entry = dict(raw_prof)
        names = set(profiles.get(key, {}).get("names", ()))
        names.add(raw_name)
        entry["names"] = tuple(sorted(names))
        if key == "dagannoth_mother":
            entry["phase_weakness_by_id"] = DAGANNOTH_MOTHER_WEAKNESS_BY_ID
        if "preferred_prayer" not in entry:
            entry["preferred_prayer"] = entry.get("remote_prayer") or entry.get("prayer")
        if "melee_prayer" not in entry:
            entry["melee_prayer"] = entry.get("prayer", "melee")
        profiles[key] = entry
    return profiles


# Single source of truth synced with `combat_guard.BOSS_PROFILES` (zero drift).
BOSS_PROFILES: Dict[str, Dict[str, Any]] = _build_shared_boss_profiles()

_ELEMENTAL_TIERS: Tuple[Tuple[str, int], ...] = (
    ("surge", 81),
    ("wave", 62),
    ("blast", 41),
    ("bolt", 17),
    ("strike", 1),
)

_CATALYTIC_RUNE_BY_TIER: Dict[str, str] = {
    "surge": "wrath rune",
    "wave": "blood rune",
    "blast": "death rune",
    "bolt": "chaos rune",
    "strike": "mind rune",
}

_PRAYER_ALIASES: Dict[str, str] = {
    "melee": "melee",
    "protect_melee": "melee",
    "protect_from_melee": "melee",
    "missiles": "missiles",
    "range": "missiles",
    "ranged": "missiles",
    "protect_missiles": "missiles",
    "protect_from_missiles": "missiles",
    "magic": "magic",
    "mage": "magic",
    "protect_magic": "magic",
    "protect_from_magic": "magic",
    "quick": "quick",
    "qp": "quick",
    "off": "off",
    "status": "status",
}


def _valid_box(raw: Any) -> Optional[List[int]]:
    if isinstance(raw, (list, tuple)) and len(raw) == 4:
        vals = [int(round(v)) for v in raw]
        if vals[2] > 0 and vals[3] > 0:
            return vals
    return None


def _norm_key(text: str) -> str:
    return "".join(ch for ch in str(text or "").lower() if ch.isalnum())


def normalize_prayer_target(raw: str) -> str:
    key = str(raw or "").strip().lower().replace("-", "_").replace(" ", "_")
    return _PRAYER_ALIASES.get(key, key)


def _acquire_urgent_lock(cua: Any):
    try:
        return cua.acquire_input_lock(priority="urgent")
    except TypeError:
        return cua.acquire_input_lock()


def _find_spell_entry(spells_state: Mapping[str, Any], spell_name: str) -> Optional[Dict[str, Any]]:
    needle = _norm_key(spell_name)
    if not needle:
        return None
    entries = [s for s in (spells_state.get("spells") or []) if isinstance(s, Mapping)]
    for entry in entries:
        if _norm_key(str(entry.get("name") or "")) == needle:
            return dict(entry)
    for entry in entries:
        cand = _norm_key(str(entry.get("name") or ""))
        if needle in cand or cand in needle:
            return dict(entry)
    return None


def _inventory_rune_counts(inventory: Optional[Sequence[Mapping[str, Any]]]) -> Dict[str, int]:
    counts: Dict[str, int] = {}
    for item in inventory or ():
        if not isinstance(item, Mapping):
            continue
        name = str(item.get("name") or "").strip().lower()
        if not name:
            continue
        qty = int(item.get("qty") or item.get("quantity") or 1)
        counts[name] = counts.get(name, 0) + max(0, qty)
    return counts


def _extract_npc_health_pct(npc: Optional[Mapping[str, Any]]) -> Optional[float]:
    if not isinstance(npc, Mapping):
        return None
    raw_pct = npc.get("health_pct")
    if isinstance(raw_pct, (int, float)) and not isinstance(raw_pct, bool) and raw_pct >= 0:
        return round(float(raw_pct), 1)
    ratio = npc.get("health_ratio")
    scale = npc.get("health_scale")
    if (
        isinstance(ratio, (int, float))
        and not isinstance(ratio, bool)
        and isinstance(scale, (int, float))
        and not isinstance(scale, bool)
        and scale > 0
        and ratio >= 0
    ):
        return round(100.0 * float(ratio) / float(scale), 1)
    return None


def resolve_dagannoth_mother_spell(
    npcs: Sequence[Mapping[str, Any]],
    *,
    magic_level: int = 1,
    tier: Optional[str] = None,
    spells_state: Optional[Mapping[str, Any]] = None,
    inventory: Optional[Sequence[Mapping[str, Any]]] = None,
) -> Dict[str, Any]:
    """Resolve Dagannoth Mother's active color-form NPC ID to the exact elemental spell."""
    mother: Optional[Mapping[str, Any]] = None
    for npc in npcs or ():
        if not isinstance(npc, Mapping):
            continue
        nid = npc.get("id")
        name_low = str(npc.get("name") or "").strip().lower()
        if (isinstance(nid, int) and nid in DAGANNOTH_MOTHER_WEAKNESS_BY_ID) or name_low == "dagannoth mother":
            mother = npc
            break
    if mother is None:
        return {"ok": False, "status": "boss_not_found"}

    npc_id = mother.get("id")
    weakness = DAGANNOTH_MOTHER_WEAKNESS_BY_ID.get(int(npc_id)) if isinstance(npc_id, int) else None
    if weakness is None:
        return {"ok": False, "status": "unknown_phase_id", "npc_id": npc_id, "npc": dict(mother)}
    if weakness in ("ranged", "melee"):
        return {
            "ok": True,
            "status": f"phase_requires_{weakness}",
            "weakness": weakness,
            "npc_id": int(npc_id),
            "npc": dict(mother),
        }

    rune_counts = _inventory_rune_counts(inventory) if inventory is not None else None
    chosen_tier: Optional[str] = None
    if tier and str(tier).strip().lower() in {t for t, _ in _ELEMENTAL_TIERS}:
        chosen_tier = str(tier).strip().lower()
    else:
        for tname, req_lvl in _ELEMENTAL_TIERS:
            if int(magic_level) < req_lvl:
                continue
            if rune_counts is not None:
                cat_rune = _CATALYTIC_RUNE_BY_TIER.get(tname)
                if cat_rune and rune_counts.get(cat_rune, 0) <= 0:
                    continue
            cand_spell = f"{weakness.title()} {tname.title()}"
            if spells_state is None or not (spells_state.get("spells") or []) or _find_spell_entry(spells_state, cand_spell) is not None:
                chosen_tier = tname
                break
        if chosen_tier is None:
            chosen_tier = "strike"

    spell_name = f"{weakness.title()} {chosen_tier.title()}"
    return {
        "ok": True,
        "status": "resolved",
        "weakness": weakness,
        "tier": chosen_tier,
        "spell": spell_name,
        "npc_id": int(npc_id),
        "npc": dict(mother),
    }


def _point_in_viewport(x: float, y: float, viewport: Sequence[int] = DEFAULT_VIEWPORT) -> bool:
    vx, vy, vw, vh = (int(viewport[i]) for i in range(4))
    return vx <= x <= vx + vw and vy <= y <= vy + vh


def _npc_click_box(
    npc: Mapping[str, Any],
    *,
    viewport: Sequence[int] = DEFAULT_VIEWPORT,
    prefer_hull: bool = True,
    hull_vertex_index: Optional[int] = None,
) -> Optional[List[int]]:
    """Resolve clickable canvas box from live osrs-terminal entity payloads (hull-first avoids empty corners)."""
    if npc.get("in_viewport") is False:
        return None
    hull = [p for p in (npc.get("hull_points") or []) if isinstance(p, (list, tuple)) and len(p) >= 2]
    if prefer_hull and hull:
        try:
            if hull_vertex_index is not None and 0 <= hull_vertex_index < len(hull):
                cx = int(round(float(hull[hull_vertex_index][0])))
                cy = int(round(float(hull[hull_vertex_index][1])))
            else:
                cx = int(round(sum(float(p[0]) for p in hull) / len(hull)))
                cy = int(round(sum(float(p[1]) for p in hull) / len(hull)))
            if _point_in_viewport(cx, cy, viewport):
                return [max(1, cx - 6), max(1, cy - 6), 12, 12]
        except (TypeError, ValueError):
            pass
    for key in ("clickbox", "hull_box", "box", "bounds"):
        box = _valid_box(npc.get(key))
        if box is not None:
            cx = box[0] + box[2] / 2.0
            cy = box[1] + box[3] / 2.0
            if _point_in_viewport(cx, cy, viewport):
                return box
    if not prefer_hull and hull:
        try:
            cx = int(round(sum(float(p[0]) for p in hull) / len(hull)))
            cy = int(round(sum(float(p[1]) for p in hull) / len(hull)))
            if _point_in_viewport(cx, cy, viewport):
                return [max(1, cx - 6), max(1, cy - 6), 12, 12]
        except (TypeError, ValueError):
            pass
    for key in ("canvas_point", "click_point"):
        cp = npc.get(key)
        if isinstance(cp, (list, tuple)) and len(cp) >= 2:
            try:
                x, y = int(round(float(cp[0]))), int(round(float(cp[1])))
                if x > 0 and y > 0 and _point_in_viewport(x, y, viewport):
                    return [max(1, x - 4), max(1, y - 4), 8, 8]
            except (TypeError, ValueError):
                continue
    return None


def _footprint_edge_dist(
    player_tile: Tuple[int, int, int],
    boss_sw_tile: Tuple[int, int, int],
    *,
    npc_size: int = 1,
) -> int:
    """Exact Chebyshev distance from player tile to an N×N NPC footprint (SW anchor)."""
    if player_tile[2] != boss_sw_tile[2]:
        return 999
    size = max(1, int(npc_size))
    bx, by = boss_sw_tile[0], boss_sw_tile[1]
    px, py = player_tile[0], player_tile[1]
    dx = max(0, bx - px, px - (bx + size - 1))
    dy = max(0, by - py, py - (by + size - 1))
    return max(dx, dy)


def _inventory_has_food(inventory: Optional[Sequence[Mapping[str, Any]]]) -> bool:
    """True if inventory contains edible food, even when Magic/Prayer tab is open (slot_box=None)."""
    if inventory is None:
        return True
    for item in inventory:
        if not isinstance(item, Mapping):
            continue
        name = str(item.get("name") or "").strip().lower()
        if not name or name in combat_guard._EXCLUDED_FOOD_NAMES:
            continue
        actions = [str(a).strip().lower() for a in (item.get("actions") or []) if a]
        if "eat" in actions:
            return True
        if any(tok in name for tok in ("monkfish", "karambwan", "shark", "lobster", "swordfish", "trout", "salmon", "anglerfish", "manta ray", "tuna", "bass", "pizza", "cake", "pie")):
            return True
    return False


def _read_last_selection(rpc_cli: Any) -> Optional[Mapping[str, Any]]:
    try:
        if hasattr(rpc_cli, "snapshot"):
            snap = rpc_cli.snapshot()
        elif hasattr(rpc_cli, "get"):
            snap = rpc_cli.get("/v1/snapshot")
        else:
            return None
        if isinstance(snap, Mapping):
            ls = snap.get("last_selection")
            if isinstance(ls, Mapping):
                return ls
    except Exception:
        return None
    return None


def _selection_is_cast(sel: Optional[Mapping[str, Any]]) -> bool:
    """Return True ONLY when a spell was actually cast ON an NPC (`WIDGET_TARGET_ON_NPC` or `->` target).

    CRITICAL: Clicking a spell icon in the spellbook sets `option="Cast", type="WIDGET_TARGET"`
    (without `->`). Treating `WIDGET_TARGET` as a cast-on-target caused 29 false-positive casts
    on Dagannoth Mother without firing a single spell!
    """
    if not isinstance(sel, Mapping):
        return False
    stype = str(sel.get("type") or "").strip().upper()
    if stype == "WIDGET_TARGET_ON_NPC":
        return True
    if stype == "WIDGET_TARGET":
        return False
    opt = str(sel.get("option") or "").strip().lower()
    tgt = str(sel.get("target") or "").strip()
    return opt.startswith("cast") and "->" in tgt


def _selection_is_cancel(sel: Optional[Mapping[str, Any]]) -> bool:
    if not isinstance(sel, Mapping):
        return False
    opt = str(sel.get("option") or "").strip().lower()
    stype = str(sel.get("type") or "").strip().upper()
    return opt == "cancel" or stype == "CANCEL"


def _selection_is_attack(sel: Optional[Mapping[str, Any]]) -> bool:
    if not isinstance(sel, Mapping):
        return False
    opt = str(sel.get("option") or "").strip().lower()
    stype = str(sel.get("type") or "").strip().upper()
    return opt == "attack" or stype in ("NPC_FIRST_OPTION", "NPC_SECOND_OPTION")


def _is_spellbook_submenu(spells_state: Mapping[str, Any]) -> bool:
    """Detect Standard Spellbook submenus (e.g. Jewellery Enchantments `Lvl-1 Enchant`)."""
    if str(spells_state.get("spellbook") or "standard").strip().lower() != "standard":
        return False
    entries = [s for s in (spells_state.get("spells") or []) if isinstance(s, Mapping)]
    if not entries:
        return False
    names = {str(s.get("name") or "").strip().lower() for s in entries}
    if "wind strike" in names or "lumbridge home teleport" in names:
        return False
    return any("enchant" in n or "teleport" in n for n in names) or len(entries) <= 10


def _weapon_can_autocast(weapon_name: Optional[str]) -> Optional[bool]:
    """Return True if weapon supports Standard Spellbook autocast, False if known non-autocast, None if unknown."""
    if not weapon_name:
        return None
    low = str(weapon_name).strip().lower()
    if not low or low in ("none", "unarmed"):
        return False
    if any(bad in low for bad in _NON_AUTOCAST_STAVES):
        return False
    if any(tok in low for tok in ("staff", "wand", "sceptre", "crozier", "nightmare", "kodai", "aether")):
        return True
    return False


def _fetch_equipped_weapon(rpc_cli: Any) -> Optional[str]:
    try:
        if hasattr(rpc_cli, "equipment"):
            data = rpc_cli.equipment()
        elif hasattr(rpc_cli, "get"):
            data = rpc_cli.get("/v1/equipment")
        else:
            return None
    except Exception:
        return None
    if not isinstance(data, Mapping):
        return None
    eq = data.get("equipment", data)
    if isinstance(eq, Mapping):
        w = eq.get("weapon") or eq.get("WEAPON")
        if isinstance(w, Mapping):
            return str(w.get("name") or "").strip() or None
        if isinstance(w, str):
            return w.strip() or None
    elif isinstance(eq, list):
        for item in eq:
            if not isinstance(item, Mapping):
                continue
            slot = str(item.get("slot") or item.get("slot_name") or "").strip().lower()
            if slot in ("weapon", "3"):
                return str(item.get("name") or "").strip() or None
    return None


def _fetch_combat_state(rpc_cli: Any) -> Optional[Dict[str, Any]]:
    try:
        if hasattr(rpc_cli, "combat"):
            data = rpc_cli.combat()
        elif hasattr(rpc_cli, "get"):
            data = rpc_cli.get("/v1/combat")
        else:
            return None
    except Exception:
        return None
    if not isinstance(data, Mapping):
        return None
    inner = data.get("combat")
    return dict(inner) if isinstance(inner, Mapping) else dict(data)


def _read_menu_state(rpc_cli: Any) -> Optional[Mapping[str, Any]]:
    try:
        if hasattr(rpc_cli, "menu"):
            data = rpc_cli.menu()
        elif hasattr(rpc_cli, "get"):
            data = rpc_cli.get("/v1/menu")
        else:
            return None
        return data if isinstance(data, Mapping) else None
    except Exception:
        return None


def _find_menu_action_row(
    menu_payload: Optional[Mapping[str, Any]],
    *,
    verb: str,
    target_name: Optional[str] = None,
    action_type: Optional[str] = None,
) -> Optional[List[int]]:
    if not isinstance(menu_payload, Mapping):
        return None
    menu = menu_payload.get("menu") if isinstance(menu_payload.get("menu"), Mapping) else menu_payload
    if not menu.get("open"):
        return None
    entries = menu.get("entries") or []
    verb_low = verb.strip().lower()
    target_low = str(target_name or "").strip().lower()
    for ent in entries:
        if not isinstance(ent, Mapping):
            continue
        opt = str(ent.get("option") or "").strip().lower()
        tgt = str(ent.get("target") or "").strip().lower()
        stype = str(ent.get("type") or "").strip().upper()
        row_box = _valid_box(ent.get("row_box"))
        if row_box is None:
            continue
        verb_ok = (opt == verb_low or opt.startswith(verb_low)) or (action_type and stype == action_type)
        target_ok = (not target_low) or (target_low in tgt)
        if verb_ok and target_ok:
            return row_box
    return None


def _menu_hover_matches(
    menu_payload: Optional[Mapping[str, Any]],
    *,
    verb: str,
    target_name: Optional[str] = None,
    action_type: Optional[str] = None,
) -> Optional[bool]:
    """Return True if live hovered top menu action matches verb/type, False if mismatched, None if unavailable."""
    if not isinstance(menu_payload, Mapping):
        return None
    menu = menu_payload.get("menu") if isinstance(menu_payload.get("menu"), Mapping) else menu_payload
    first_act = str(menu.get("first_action") or "").strip().upper()
    entries = menu.get("entries") or []
    verb_low = verb.strip().lower()
    target_low = str(target_name or "").strip().lower()
    if action_type and first_act:
        if first_act == action_type:
            return True
    if entries and isinstance(entries[-1], Mapping):
        top = entries[-1]
        opt = str(top.get("option") or "").strip().lower()
        tgt = str(top.get("target") or "").strip().lower()
        stype = str(top.get("type") or "").strip().upper()
        if (opt == verb_low or opt.startswith(verb_low) or (action_type and stype == action_type)) and (
            not target_low or target_low in tgt
        ):
            return True
        if opt:
            return False
    if first_act:
        return False
    return None


def _hover_and_click_npc(
    aim_box: List[int],
    *,
    verb: str,
    target_name: Optional[str],
    action_type: Optional[str],
    rpc_cli: Any,
    cua_mod: Any,
    sleeper: Callable[[float], None],
) -> Tuple[int, bool]:
    """Hover-verified left-click on NPC box with automatic right-drag + menu-row fallback (fixes macOS AWT CANCEL).

    Returns `(steps_clicked, used_menu_fallback)`.
    """
    steps = 0
    cx = int(round(aim_box[0] + aim_box[2] / 2.0))
    cy = int(round(aim_box[1] + aim_box[3] / 2.0))
    has_menu_rpc = hasattr(rpc_cli, "menu") or hasattr(rpc_cli, "get")

    if hasattr(cua_mod, "move_cursor_canvas"):
        try:
            snap_win = rpc_cli.snapshot() if hasattr(rpc_cli, "snapshot") else None
            cua_mod.move_cursor_canvas(cx, cy, rpc_snap=snap_win if isinstance(snap_win, dict) else None)
            sleeper(0.07)
        except Exception:
            pass

    hover_ok: Optional[bool] = None
    if has_menu_rpc:
        hover_ok = _menu_hover_matches(
            _read_menu_state(rpc_cli),
            verb=verb,
            target_name=target_name,
            action_type=action_type,
        )

    if hover_ok is False:
        # Stale/occluded left-click hover (e.g. Cancel): go straight to right-drag + exact menu row.
        cua_mod.run_steps(
            [{"action": "drag", "button": "right", "from": [cx, cy], "to": [cx + 1, cy], "steps": 2, "duration_ms": 80}],
            delay_ms=0,
            foreground_fallback=True,
            rpc=rpc_cli,
        )
        steps += 1
        row_box: Optional[List[int]] = None
        for _ in range(4):
            sleeper(0.06)
            row_box = _find_menu_action_row(
                _read_menu_state(rpc_cli),
                verb=verb,
                target_name=target_name,
                action_type=action_type,
            )
            if row_box is not None:
                break
        if row_box is not None:
            cua_mod.run_steps([{"action": "click_box", "box": row_box}], delay_ms=0, foreground_fallback=True, rpc=rpc_cli)
            steps += 1
            return steps, True

    cua_mod.run_steps([{"action": "click_box", "box": aim_box}], delay_ms=0, foreground_fallback=True, rpc=rpc_cli)
    steps += 1
    return steps, False


def run_pray(
    target: str,
    *,
    rpc: Optional[Any] = None,
    cua: Optional[Any] = None,
    clock: Callable[[], float] = time.monotonic,
    sleeper: Callable[[float], None] = time.sleep,
) -> Dict[str, Any]:
    """Enable `melee`, `missiles`, `magic`, `quick`, turn `off`, or inspect `status` in 1 call."""
    t0 = clock()
    cua_mod = cua or cua_backend
    rpc_cli = rpc or cua_mod.RpcHttpClient(timeout=0.5)
    mode = normalize_prayer_target(target)
    pstate = rpc_cli.prayer()

    if mode == "status":
        return {
            "ok": True,
            "status": "status",
            "prayer_points": pstate.get("prayer_points"),
            "prayer_max": pstate.get("prayer_max"),
            "quick_prayer_active": bool(pstate.get("quick_prayer_active")),
            "active_prayers": list(pstate.get("active_prayers") or []),
            "elapsed_ms": round((clock() - t0) * 1000.0, 1),
        }

    pts = int(pstate.get("prayer_points") or 0)
    if mode != "off" and pts <= 0:
        return {
            "ok": False,
            "status": "no_prayer_points",
            "prayer_points": pts,
            "elapsed_ms": round((clock() - t0) * 1000.0, 1),
        }

    if mode == "off":
        if not combat_guard.is_any_protect_active(pstate) and not pstate.get("quick_prayer_active"):
            return {
                "ok": True,
                "status": "already_off",
                "active_prayers": list(pstate.get("active_prayers") or []),
                "elapsed_ms": round((clock() - t0) * 1000.0, 1),
            }
        with _acquire_urgent_lock(cua_mod):
            orb = _valid_box(pstate.get("quick_prayer_orb_box"))
            if pstate.get("quick_prayer_active") and orb is not None:
                cua_mod.run_steps([{"action": "click_box", "box": combat_guard._prayer_orb_click_box(orb)}], delay_ms=0, foreground_fallback=True, rpc=rpc_cli)
            else:
                tab_box = _valid_box(pstate.get("prayer_tab_box")) or list(DEFAULT_PRAYER_TAB_BOX)
                if not pstate.get("prayer_tab_open"):
                    cua_mod.run_steps([{"action": "click_box", "box": tab_box}], delay_ms=0, foreground_fallback=True, rpc=rpc_cli)
                    sleeper(0.15)
                    pstate = rpc_cli.prayer()
                steps = []
                for st in ("melee", "missiles", "magic"):
                    if combat_guard.is_protect_style_active(pstate, st):
                        box = combat_guard.find_prayer_widget_box(pstate, st)
                        if box is not None:
                            steps.append({"action": "click_box", "box": box})
                if steps:
                    cua_mod.run_steps(steps, delay_ms=80, foreground_fallback=True, rpc=rpc_cli)
        # Wait up to 2+ full server ticks (1.4s) for authoritative prayer settle (prevents verify_pending double-toggles)
        after = pstate
        off_ok = False
        for _ in range(10):
            sleeper(0.14)
            after = rpc_cli.prayer()
            off_ok = not combat_guard.is_any_protect_active(after) and not after.get("quick_prayer_active")
            if off_ok:
                break
        return {
            "ok": off_ok,
            "status": "turned_off" if off_ok else "verify_pending",
            "active_prayers": list(after.get("active_prayers") or []),
            "elapsed_ms": round((clock() - t0) * 1000.0, 1),
        }

    if mode == "quick":
        if pstate.get("quick_prayer_active"):
            return {"ok": True, "status": "already_active", "prayer": "quick", "elapsed_ms": round((clock() - t0) * 1000.0, 1)}
        orb = _valid_box(pstate.get("quick_prayer_orb_box"))
        if orb is None:
            return {"ok": False, "status": "quick_prayer_orb_unavailable", "elapsed_ms": round((clock() - t0) * 1000.0, 1)}
        with _acquire_urgent_lock(cua_mod):
            cua_mod.run_steps([{"action": "click_box", "box": combat_guard._prayer_orb_click_box(orb)}], delay_ms=0, foreground_fallback=True, rpc=rpc_cli)
        after = pstate
        ok = False
        for _ in range(10):
            sleeper(0.14)
            after = rpc_cli.prayer()
            ok = bool(after.get("quick_prayer_active"))
            if ok:
                break
        return {
            "ok": ok,
            "status": "activated" if ok else "verify_pending",
            "prayer": "quick",
            "active_prayers": list(after.get("active_prayers") or []),
            "elapsed_ms": round((clock() - t0) * 1000.0, 1),
        }

    if mode not in ("melee", "missiles", "magic"):
        return {"ok": False, "status": "invalid_prayer", "prayer": target, "elapsed_ms": round((clock() - t0) * 1000.0, 1)}

    if combat_guard.is_protect_style_active(pstate, mode):
        return {
            "ok": True,
            "status": "already_active",
            "prayer": mode,
            "active_prayers": list(pstate.get("active_prayers") or []),
            "elapsed_ms": round((clock() - t0) * 1000.0, 1),
        }

    tab_box = _valid_box(pstate.get("prayer_tab_box")) or list(DEFAULT_PRAYER_TAB_BOX)
    with _acquire_urgent_lock(cua_mod):
        for attempt in range(2):
            box = combat_guard.find_prayer_widget_box(pstate, mode)
            if not pstate.get("prayer_tab_open"):
                if box is not None:
                    cua_mod.run_steps(
                        [{"action": "click_box", "box": tab_box}, {"action": "click_box", "box": box}],
                        delay_ms=100,
                        foreground_fallback=True,
                        rpc=rpc_cli,
                    )
                else:
                    cua_mod.run_steps([{"action": "click_box", "box": tab_box}], delay_ms=0, foreground_fallback=True, rpc=rpc_cli)
                    for _ in range(4):
                        sleeper(0.12)
                        pstate = rpc_cli.prayer()
                        box = combat_guard.find_prayer_widget_box(pstate, mode)
                        if box is not None:
                            break
                    if box is None:
                        return {
                            "ok": False,
                            "status": "prayer_widget_not_found",
                            "prayer": mode,
                            "elapsed_ms": round((clock() - t0) * 1000.0, 1),
                        }
                    cua_mod.run_steps([{"action": "click_box", "box": box}], delay_ms=0, foreground_fallback=True, rpc=rpc_cli)
            else:
                if box is None:
                    return {
                        "ok": False,
                        "status": "prayer_widget_not_found",
                        "prayer": mode,
                        "elapsed_ms": round((clock() - t0) * 1000.0, 1),
                    }
                cua_mod.run_steps([{"action": "click_box", "box": box}], delay_ms=0, foreground_fallback=True, rpc=rpc_cli)

            for _ in range(5):
                sleeper(0.15)
                pstate = rpc_cli.prayer()
                if combat_guard.is_protect_style_active(pstate, mode):
                    return {
                        "ok": True,
                        "status": "activated",
                        "prayer": mode,
                        "attempts": attempt + 1,
                        "active_prayers": list(pstate.get("active_prayers") or []),
                        "elapsed_ms": round((clock() - t0) * 1000.0, 1),
                    }

    return {
        "ok": False,
        "status": "verify_failed",
        "prayer": mode,
        "active_prayers": list(pstate.get("active_prayers") or []),
        "elapsed_ms": round((clock() - t0) * 1000.0, 1),
    }


def _fetch_inventory_items(rpc_cli: Any) -> Optional[List[Mapping[str, Any]]]:
    try:
        if hasattr(rpc_cli, "inventory"):
            inv = rpc_cli.inventory()
        elif hasattr(rpc_cli, "get"):
            inv = rpc_cli.get("/v1/inventory")
        else:
            return None
        if isinstance(inv, Mapping) and isinstance(inv.get("inventory"), list):
            return [x for x in inv["inventory"] if isinstance(x, Mapping)]
    except Exception:
        return None
    return None


def _fetch_player_state(rpc_cli: Any) -> Dict[str, Any]:
    if hasattr(rpc_cli, "player"):
        data = rpc_cli.player()
    elif hasattr(rpc_cli, "get"):
        data = rpc_cli.get("/v1/player")
    elif hasattr(rpc_cli, "snapshot"):
        data = rpc_cli.snapshot()
    else:
        return {}
    return dict(data) if isinstance(data, Mapping) else {}


def _extract_player_tile(pstate: Mapping[str, Any]) -> Optional[Tuple[int, int, int]]:
    pl = pstate.get("player") if isinstance(pstate.get("player"), Mapping) else pstate
    raw = pl.get("tile")
    if isinstance(raw, (list, tuple)) and len(raw) >= 3:
        return (int(raw[0]), int(raw[1]), int(raw[2]))
    if pl.get("x") is not None and pl.get("y") is not None:
        return (int(pl["x"]), int(pl["y"]), int(pl.get("plane") or 0))
    return None


def _extract_npc_tile(npc: Mapping[str, Any]) -> Optional[Tuple[int, int, int]]:
    raw = npc.get("tile")
    if isinstance(raw, (list, tuple)) and len(raw) >= 3:
        return (int(raw[0]), int(raw[1]), int(raw[2]))
    if npc.get("x") is not None and npc.get("y") is not None:
        return (int(npc["x"]), int(npc["y"]), int(npc.get("plane") or 0))
    return None


def _chebyshev(a: Tuple[int, int, int], b: Tuple[int, int, int]) -> int:
    if a[2] != b[2]:
        return 999
    return max(abs(a[0] - b[0]), abs(a[1] - b[1]))


def _parse_tile_arg(raw: Optional[str]) -> Optional[Tuple[int, int, int]]:
    if not raw:
        return None
    parts = [p.strip() for p in str(raw).split(",") if p.strip()]
    if len(parts) < 2:
        raise ValueError(f"Invalid tile '{raw}', expected X,Y[,P]")
    return (int(parts[0]), int(parts[1]), int(parts[2]) if len(parts) >= 3 else 0)


def choose_kite_tile(
    player_tile: Tuple[int, int, int],
    boss_tile: Tuple[int, int, int],
    *,
    min_distance: int = 2,
    kite_tile: Optional[Tuple[int, int, int]] = None,
    profile: Optional[Mapping[str, Any]] = None,
) -> Tuple[int, int, int]:
    """Select a safe retreat tile >= min_distance+1 away from the N×N boss footprint."""
    boss_size = max(1, int((profile or {}).get("npc_size", 1)))
    if kite_tile is not None and kite_tile[2] == player_tile[2]:
        if _footprint_edge_dist(kite_tile, boss_tile, npc_size=boss_size) >= max(2, min_distance + 1) and kite_tile != player_tile:
            return kite_tile

    anchors = list((profile or {}).get("kite_anchors") or ())
    valid_anchors = [
        (int(t[0]), int(t[1]), int(t[2]))
        for t in anchors
        if isinstance(t, (list, tuple)) and len(t) >= 3 and int(t[2]) == player_tile[2]
        and _footprint_edge_dist((int(t[0]), int(t[1]), int(t[2])), boss_tile, npc_size=boss_size) >= max(3, min_distance + 1)
    ]
    if valid_anchors:
        valid_anchors.sort(
            key=lambda t: (-_footprint_edge_dist(t, boss_tile, npc_size=boss_size), _chebyshev(t, player_tile)),
        )
        return valid_anchors[0]

    dx = player_tile[0] - boss_tile[0]
    dy = player_tile[1] - boss_tile[1]
    if dx == 0 and dy == 0:
        dx = -1
    step = max(3, min_distance + 2)
    sx = (step if dx > 0 else (-step if dx < 0 else 0))
    sy = (step if dy > 0 else (-step if dy < 0 else 0))
    tx, ty = player_tile[0] + sx, player_tile[1] + sy
    bounds = (profile or {}).get("chamber_bounds")
    if isinstance(bounds, (list, tuple)) and len(bounds) == 4:
        tx = max(int(bounds[0]), min(int(bounds[2]), tx))
        ty = max(int(bounds[1]), min(int(bounds[3]), ty))
    return (tx, ty, player_tile[2])


def project_tile_click_box(
    rpc_cli: Any,
    tile: Tuple[int, int, int],
    *,
    prefer_minimap: bool = True,
) -> Optional[List[int]]:
    """Project a world tile via `/v1/project` into a clickable box (minimap-first avoids boss occlusion)."""
    endpoint = f"/v1/project?tiles={tile[0]},{tile[1]},{tile[2]}"
    if hasattr(rpc_cli, "project"):
        resp = rpc_cli.project([tile])
    elif hasattr(rpc_cli, "get"):
        resp = rpc_cli.get(endpoint)
    else:
        return None
    projs = resp.get("projections") if isinstance(resp, Mapping) else None
    if not isinstance(projs, list) or not projs or not isinstance(projs[0], Mapping):
        return None
    p0 = projs[0]
    order = (("minimap_point", "on_minimap", 3), ("canvas_point", "in_viewport", 5)) if prefer_minimap else (("canvas_point", "in_viewport", 5), ("minimap_point", "on_minimap", 3))
    for key, flag, pad in order:
        if p0.get(flag) is False:
            continue
        pt = p0.get(key)
        if isinstance(pt, (list, tuple)) and len(pt) >= 2:
            try:
                x, y = int(round(float(pt[0]))), int(round(float(pt[1])))
                if x > 0 and y > 0:
                    return [max(1, x - pad), max(1, y - pad), pad * 2, pad * 2]
            except (TypeError, ValueError):
                continue
    return None


def run_cast(
    spell: str,
    *,
    target_name: Optional[str] = None,
    tier: Optional[str] = None,
    target_npc_override: Optional[Mapping[str, Any]] = None,
    viewport_override: Optional[Sequence[int]] = None,
    inventory: Optional[Sequence[Mapping[str, Any]]] = None,
    rpc: Optional[Any] = None,
    cua: Optional[Any] = None,
    clock: Callable[[], float] = time.monotonic,
    sleeper: Callable[[float], None] = time.sleep,
) -> Dict[str, Any]:
    """Open Magic tab (if needed), click `spell`, and optionally click target NPC in 1 call.

    When `spell == "auto"`, inspects live `/v1/entities` for Dagannoth Mother's exact NPC ID
    (980..988 / NMZ) and selects the matching elemental spell automatically.
    """
    t0 = clock()
    cua_mod = cua or cua_backend
    rpc_cli = rpc or cua_mod.RpcHttpClient(timeout=0.5)
    sstate = rpc_cli.spells() if hasattr(rpc_cli, "spells") else rpc_cli.get("/v1/spells")
    target_npc: Optional[Mapping[str, Any]] = target_npc_override
    viewport: Sequence[int] = viewport_override or DEFAULT_VIEWPORT
    resolved_spell = str(spell or "").strip()
    target_requested = bool(target_name) or resolved_spell.lower() == "auto"

    if resolved_spell.lower() == "auto":
        if target_npc is None:
            ent = rpc_cli.entities(radius=16) if hasattr(rpc_cli, "entities") else rpc_cli.get("/v1/entities?radius=16")
            npcs = ent.get("npcs") if isinstance(ent, Mapping) and isinstance(ent.get("npcs"), list) else []
            if isinstance(ent, Mapping) and _valid_box(ent.get("viewport")):
                viewport = tuple(int(v) for v in ent["viewport"])
        else:
            npcs = [target_npc]
        mlvl = int(sstate.get("magic_boosted") or sstate.get("magic_level") or 1)
        inv_items = inventory if inventory is not None else _fetch_inventory_items(rpc_cli)
        res = resolve_dagannoth_mother_spell(
            npcs,
            magic_level=mlvl,
            tier=tier,
            spells_state=sstate,
            inventory=inv_items,
        )
        if not res.get("ok") or res.get("status") != "resolved":
            return {**res, "elapsed_ms": round((clock() - t0) * 1000.0, 1)}
        resolved_spell = str(res["spell"])
        target_npc = res.get("npc")
    elif target_name and target_npc is None:
        ent = rpc_cli.entities(radius=16) if hasattr(rpc_cli, "entities") else rpc_cli.get("/v1/entities?radius=16")
        npcs = ent.get("npcs") if isinstance(ent, Mapping) and isinstance(ent.get("npcs"), list) else []
        if isinstance(ent, Mapping) and _valid_box(ent.get("viewport")):
            viewport = tuple(int(v) for v in ent["viewport"])
        needle = target_name.strip().lower()
        for npc in npcs:
            if isinstance(npc, Mapping) and needle in str(npc.get("name") or "").strip().lower():
                target_npc = npc
                break

    npc_box: Optional[List[int]] = None
    if target_requested:
        if not isinstance(target_npc, Mapping):
            return {
                "ok": False,
                "status": "target_not_found",
                "spell": resolved_spell,
                "target_npc": target_name,
                "elapsed_ms": round((clock() - t0) * 1000.0, 1),
            }
        npc_box = _npc_click_box(target_npc, viewport=viewport)
        if npc_box is None:
            return {
                "ok": False,
                "status": "target_not_in_viewport",
                "spell": resolved_spell,
                "target_npc": str(target_npc.get("name") or target_name or ""),
                "target_npc_id": target_npc.get("id"),
                "elapsed_ms": round((clock() - t0) * 1000.0, 1),
            }

    tab_box = _valid_box(sstate.get("magic_tab_box")) or list(DEFAULT_MAGIC_TAB_BOX)
    steps_clicked = 0
    cast_verified: Optional[bool] = None
    last_sel_after: Optional[Mapping[str, Any]] = None
    before_sel = _read_last_selection(rpc_cli) if target_requested else None
    before_sel_ts = (before_sel or {}).get("ts_ms")

    with _acquire_urgent_lock(cua_mod):
        entry = _find_spell_entry(sstate, resolved_spell)
        spell_box = _valid_box(entry.get("box")) if entry else None
        if not sstate.get("magic_tab_open"):
            cua_mod.run_steps([{"action": "click_box", "box": tab_box}], delay_ms=0, foreground_fallback=True, rpc=rpc_cli)
            steps_clicked += 1
            for _ in range(5):
                sleeper(0.14)
                sstate = rpc_cli.spells() if hasattr(rpc_cli, "spells") else rpc_cli.get("/v1/spells")
                entry = _find_spell_entry(sstate, resolved_spell)
                spell_box = _valid_box(entry.get("box")) if entry else None
                if spell_box is not None:
                    break
        if spell_box is None and _is_spellbook_submenu(sstate):
            # Auto-exit Standard Spellbook submenus (e.g. Jewellery Enchantments `Lvl-1 Enchant`).
            cua_mod.run_steps([{"action": "click_box", "box": list(DEFAULT_SPELL_SUBMENU_BACK_BOX)}], delay_ms=0, foreground_fallback=True, rpc=rpc_cli)
            steps_clicked += 1
            for _ in range(4):
                sleeper(0.14)
                sstate = rpc_cli.spells() if hasattr(rpc_cli, "spells") else rpc_cli.get("/v1/spells")
                entry = _find_spell_entry(sstate, resolved_spell)
                spell_box = _valid_box(entry.get("box")) if entry else None
                if spell_box is not None:
                    break
        if spell_box is None:
            return {
                "ok": False,
                "status": "spell_not_found",
                "spell": resolved_spell,
                "elapsed_ms": round((clock() - t0) * 1000.0, 1),
            }

        if npc_box is None:
            cua_mod.run_steps([{"action": "click_box", "box": spell_box}], delay_ms=0, foreground_fallback=True, rpc=rpc_cli)
            steps_clicked += 1
        else:
            # 2-step hover-verified cast with right-drag menu fallback (eliminates macOS AWT CANCEL).
            target_id = target_npc.get("id") if isinstance(target_npc, Mapping) else None
            target_low = str((target_npc.get("name") if isinstance(target_npc, Mapping) else None) or target_name or "").strip().lower()
            has_menu_rpc = hasattr(rpc_cli, "menu") or hasattr(rpc_cli, "get")
            for attempt in range(2):
                cua_mod.run_steps([{"action": "click_box", "box": spell_box}], delay_ms=0, foreground_fallback=True, rpc=rpc_cli)
                steps_clicked += 1
                sleeper(0.18)

                fresh_npc: Optional[Mapping[str, Any]] = target_npc
                if attempt > 0 or target_npc_override is None:
                    try:
                        ent2 = rpc_cli.entities(radius=16) if hasattr(rpc_cli, "entities") else rpc_cli.get("/v1/entities?radius=16")
                        npcs2 = ent2.get("npcs") if isinstance(ent2, Mapping) and isinstance(ent2.get("npcs"), list) else []
                        for cand in npcs2:
                            if not isinstance(cand, Mapping):
                                continue
                            if target_id is not None and cand.get("id") == target_id:
                                fresh_npc = cand
                                break
                            if target_low and target_low in str(cand.get("name") or "").strip().lower():
                                fresh_npc = cand
                                break
                    except Exception:
                        pass

                aim_box = (
                    _npc_click_box(fresh_npc, viewport=viewport, prefer_hull=True, hull_vertex_index=0 if attempt == 1 else None)
                    if isinstance(fresh_npc, Mapping)
                    else npc_box
                ) or npc_box
                if attempt == 1 and has_menu_rpc:
                    # Second attempt after CANCEL: force right-drag + exact `Cast <Spell> -> <Target>` row.
                    cx = int(round(aim_box[0] + aim_box[2] / 2.0))
                    cy = int(round(aim_box[1] + aim_box[3] / 2.0))
                    cua_mod.run_steps(
                        [{"action": "drag", "button": "right", "from": [cx, cy], "to": [cx + 1, cy], "steps": 2, "duration_ms": 80}],
                        delay_ms=0,
                        foreground_fallback=True,
                        rpc=rpc_cli,
                    )
                    steps_clicked += 1
                    row_box: Optional[List[int]] = None
                    for _ in range(4):
                        sleeper(0.06)
                        row_box = _find_menu_action_row(
                            _read_menu_state(rpc_cli),
                            verb="Cast",
                            target_name=target_low or None,
                            action_type="WIDGET_TARGET_ON_NPC",
                        )
                        if row_box is not None:
                            break
                    if row_box is not None:
                        cua_mod.run_steps([{"action": "click_box", "box": row_box}], delay_ms=0, foreground_fallback=True, rpc=rpc_cli)
                        steps_clicked += 1
                    else:
                        cua_mod.run_steps([{"action": "click_box", "box": aim_box}], delay_ms=0, foreground_fallback=True, rpc=rpc_cli)
                        steps_clicked += 1
                else:
                    n_clicked, _used_menu = _hover_and_click_npc(
                        aim_box,
                        verb="Cast",
                        target_name=target_low or None,
                        action_type="WIDGET_TARGET_ON_NPC",
                        rpc_cli=rpc_cli,
                        cua_mod=cua_mod,
                        sleeper=sleeper,
                    )
                    steps_clicked += n_clicked

                if before_sel is None and not hasattr(rpc_cli, "snapshot"):
                    break
                sleeper(0.12)
                last_sel_after = _read_last_selection(rpc_cli)
                if last_sel_after is None:
                    break
                sel_changed = (last_sel_after.get("ts_ms") != before_sel_ts) or (last_sel_after != before_sel)
                if _selection_is_cast(last_sel_after):
                    cast_verified = True
                    break
                if sel_changed and _selection_is_cancel(last_sel_after):
                    cast_verified = False
                    before_sel_ts = last_sel_after.get("ts_ms")
                    continue
                if str(last_sel_after.get("type") or "").strip().upper() == "WIDGET_TARGET":
                    # Click on NPC did not land (last_selection is still selecting the spell itself!).
                    # Retry with attempt=1 forced right-drag + exact `Cast <Spell> -> <Target>` menu row!
                    cast_verified = False
                    before_sel_ts = last_sel_after.get("ts_ms")
                    continue
                break

    if target_requested and cast_verified is False:
        return {
            "ok": False,
            "status": "cast_missed_cancel",
            "spell": str((entry or {}).get("name") or resolved_spell),
            "target_npc": str(target_npc.get("name")) if isinstance(target_npc, Mapping) and target_npc.get("name") else None,
            "target_npc_id": target_npc.get("id") if isinstance(target_npc, Mapping) else None,
            "steps_clicked": steps_clicked,
            "last_selection": dict(last_sel_after) if isinstance(last_sel_after, Mapping) else None,
            "elapsed_ms": round((clock() - t0) * 1000.0, 1),
        }

    return {
        "ok": True,
        "status": "cast_on_target" if npc_box is not None else "cast",
        "spell": str((entry or {}).get("name") or resolved_spell),
        "target_npc": str(target_npc.get("name")) if isinstance(target_npc, Mapping) and target_npc.get("name") else None,
        "target_npc_id": target_npc.get("id") if isinstance(target_npc, Mapping) else None,
        "steps_clicked": steps_clicked,
        "cast_verified": cast_verified,
        "elapsed_ms": round((clock() - t0) * 1000.0, 1),
    }


def _menu_top_text(menu_payload: Optional[Mapping[str, Any]]) -> str:
    if not isinstance(menu_payload, Mapping):
        return ""
    menu = menu_payload.get("menu") if isinstance(menu_payload.get("menu"), Mapping) else menu_payload
    entries = menu.get("entries") or []
    if entries and isinstance(entries[-1], Mapping):
        top = entries[-1]
        return f"{top.get('option') or ''} {top.get('target') or ''}".strip()
    return ""


def _resolve_autocast_picker_box(
    spell_key: str,
    default_box: List[int],
    *,
    rpc_cli: Any,
    cua_mod: Any,
    sleeper: Callable[[float], None],
) -> Optional[List[int]]:
    """Hover-verify the widget-201 Autocast picker cell via `/v1/menu` before clicking.

    Never blindly clicks a Death-rune Blast spell when Bolt was requested: if hover text
    doesn't match `spell_key`, probes vertical row offsets (-32, +32, -24, +24, -44, +44)
    in the same column until `/v1/menu` confirms the exact spell name!
    """
    has_menu = hasattr(rpc_cli, "menu") or hasattr(rpc_cli, "get")
    can_hover = hasattr(cua_mod, "move_cursor_canvas")
    if not (has_menu and can_hover):
        return list(default_box)
    bx, by, bw, bh = default_box
    snap_win = rpc_cli.snapshot() if hasattr(rpc_cli, "snapshot") else None
    snap_dict = snap_win if isinstance(snap_win, dict) else None
    for dy in (0, -32, 32, -20, 20, -44, 44):
        cy = by + dy + bh // 2
        if cy < 206 or cy > 455:
            continue
        cx = bx + bw // 2
        try:
            cua_mod.move_cursor_canvas(cx, cy, rpc_snap=snap_dict)
            sleeper(0.06)
        except Exception:
            return list(default_box)
        top_txt = _menu_top_text(_read_menu_state(rpc_cli))
        if not top_txt:
            return list(default_box)
        if spell_key in _norm_key(top_txt):
            return [bx, by + dy, bw, bh]
    # Fail closed: never click a mismatched spell (prevents setting Wind/Earth Blast!).
    return None


def _choose_autocast_button_box(combat_state: Optional[Mapping[str, Any]], *, defensive: bool = False) -> List[int]:
    raw_boxes = (combat_state or {}).get("autocast_boxes") or []
    valid = [b for b in (_valid_box(x) for x in raw_boxes) if b is not None]
    if valid:
        # In OSRS fixed mode, Defensive autocast sits above Standard autocast (smaller y = defensive).
        valid.sort(key=lambda b: (b[1], b[0]))
        return valid[0] if defensive else valid[-1]
    return list(DEFAULT_DEFENSIVE_AUTOCAST_BUTTON_BOX if defensive else DEFAULT_AUTOCAST_BUTTON_BOX)


def run_autocast(
    spell: str,
    *,
    target_name: Optional[str] = None,
    tier: Optional[str] = None,
    defensive: bool = False,
    return_to_inventory: bool = True,
    target_npc_override: Optional[Mapping[str, Any]] = None,
    viewport_override: Optional[Sequence[int]] = None,
    inventory: Optional[Sequence[Mapping[str, Any]]] = None,
    rpc: Optional[Any] = None,
    cua: Optional[Any] = None,
    clock: Callable[[], float] = time.monotonic,
    sleeper: Callable[[float], None] = time.sleep,
) -> Dict[str, Any]:
    """Configure staff Autocast (`varbit 276`), optionally Attack target once, and restore Inventory tab."""
    t0 = clock()
    cua_mod = cua or cua_backend
    rpc_cli = rpc or cua_mod.RpcHttpClient(timeout=0.5)
    viewport: Sequence[int] = viewport_override or DEFAULT_VIEWPORT
    target_npc: Optional[Mapping[str, Any]] = target_npc_override
    resolved_spell = str(spell or "").strip()

    if resolved_spell.lower() == "auto":
        sstate = rpc_cli.spells() if hasattr(rpc_cli, "spells") else rpc_cli.get("/v1/spells")
        if target_npc is None:
            ent = rpc_cli.entities(radius=16) if hasattr(rpc_cli, "entities") else rpc_cli.get("/v1/entities?radius=16")
            npcs = ent.get("npcs") if isinstance(ent, Mapping) and isinstance(ent.get("npcs"), list) else []
            if isinstance(ent, Mapping) and _valid_box(ent.get("viewport")):
                viewport = tuple(int(v) for v in ent["viewport"])
        else:
            npcs = [target_npc]
        mlvl = int(sstate.get("magic_boosted") or sstate.get("magic_level") or 1)
        inv_items = inventory if inventory is not None else _fetch_inventory_items(rpc_cli)
        res = resolve_dagannoth_mother_spell(
            npcs,
            magic_level=mlvl,
            tier=tier,
            spells_state=sstate,
            inventory=inv_items,
        )
        if not res.get("ok") or res.get("status") != "resolved":
            return {**res, "elapsed_ms": round((clock() - t0) * 1000.0, 1)}
        resolved_spell = str(res["spell"])
        target_npc = res.get("npc")

    spell_key = _norm_key(resolved_spell)
    expected_id = AUTOCAST_SPELL_IDS.get(spell_key)
    picker_box = AUTOCAST_PICKER_BOXES.get(spell_key)
    if expected_id is None or picker_box is None:
        return {
            "ok": False,
            "status": "unsupported_autocast_spell",
            "spell": resolved_spell,
            "elapsed_ms": round((clock() - t0) * 1000.0, 1),
        }

    weapon = _fetch_equipped_weapon(rpc_cli)
    can_auto = _weapon_can_autocast(weapon)
    if can_auto is False:
        return {
            "ok": False,
            "status": "weapon_cannot_autocast",
            "spell": resolved_spell,
            "weapon": weapon,
            "elapsed_ms": round((clock() - t0) * 1000.0, 1),
        }

    cstate = _fetch_combat_state(rpc_cli)
    if cstate is None:
        return {
            "ok": False,
            "status": "combat_rpc_unavailable",
            "spell": resolved_spell,
            "elapsed_ms": round((clock() - t0) * 1000.0, 1),
        }

    steps_clicked = 0
    already_set = int(cstate.get("autocast_spell") or 0) == expected_id
    opened_combat_tab = False

    with _acquire_urgent_lock(cua_mod):
        if not already_set:
            cua_mod.run_steps([{"action": "click_box", "box": list(DEFAULT_COMBAT_TAB_BOX)}], delay_ms=0, foreground_fallback=True, rpc=rpc_cli)
            steps_clicked += 1
            opened_combat_tab = True
            for _ in range(4):
                sleeper(0.12)
                fresh_c = _fetch_combat_state(rpc_cli)
                if fresh_c is not None:
                    cstate = fresh_c
                    if cstate.get("autocast_boxes"):
                        break
            choose_box = _choose_autocast_button_box(cstate, defensive=defensive)
            cua_mod.run_steps([{"action": "click_box", "box": choose_box}], delay_ms=0, foreground_fallback=True, rpc=rpc_cli)
            steps_clicked += 1
            sleeper(0.18)
            verified_picker = _resolve_autocast_picker_box(
                spell_key,
                list(picker_box),
                rpc_cli=rpc_cli,
                cua_mod=cua_mod,
                sleeper=sleeper,
            )
            if verified_picker is None:
                if return_to_inventory:
                    cua_mod.run_steps([{"action": "click_box", "box": list(DEFAULT_INVENTORY_TAB_BOX)}], delay_ms=0, foreground_fallback=True, rpc=rpc_cli)
                    steps_clicked += 1
                return {
                    "ok": False,
                    "status": "autocast_picker_hover_mismatch",
                    "spell": resolved_spell,
                    "expected_autocast_id": expected_id,
                    "weapon": weapon,
                    "steps_clicked": steps_clicked,
                    "elapsed_ms": round((clock() - t0) * 1000.0, 1),
                }
            cua_mod.run_steps([{"action": "click_box", "box": verified_picker}], delay_ms=0, foreground_fallback=True, rpc=rpc_cli)
            steps_clicked += 1
            verified = False
            for _ in range(5):
                sleeper(0.12)
                after_c = _fetch_combat_state(rpc_cli)
                if after_c is not None and int(after_c.get("autocast_spell") or 0) == expected_id:
                    verified = True
                    cstate = after_c
                    break
            if not verified:
                if return_to_inventory:
                    cua_mod.run_steps([{"action": "click_box", "box": list(DEFAULT_INVENTORY_TAB_BOX)}], delay_ms=0, foreground_fallback=True, rpc=rpc_cli)
                    steps_clicked += 1
                return {
                    "ok": False,
                    "status": "autocast_verify_failed",
                    "spell": resolved_spell,
                    "expected_autocast_id": expected_id,
                    "observed_autocast_id": int((cstate or {}).get("autocast_spell") or 0),
                    "weapon": weapon,
                    "steps_clicked": steps_clicked,
                    "elapsed_ms": round((clock() - t0) * 1000.0, 1),
                }

        attacked = False
        if target_name and target_npc is None:
            ent = rpc_cli.entities(radius=16) if hasattr(rpc_cli, "entities") else rpc_cli.get("/v1/entities?radius=16")
            npcs = ent.get("npcs") if isinstance(ent, Mapping) and isinstance(ent.get("npcs"), list) else []
            if isinstance(ent, Mapping) and _valid_box(ent.get("viewport")):
                viewport = tuple(int(v) for v in ent["viewport"])
            needle = target_name.strip().lower()
            for npc in npcs:
                if isinstance(npc, Mapping) and needle in str(npc.get("name") or "").strip().lower():
                    target_npc = npc
                    break

        if isinstance(target_npc, Mapping):
            aim_box = _npc_click_box(target_npc, viewport=viewport, prefer_hull=True)
            if aim_box is not None:
                n_clicked, _used_menu = _hover_and_click_npc(
                    aim_box,
                    verb="Attack",
                    target_name=str(target_npc.get("name") or target_name or "").strip().lower() or None,
                    action_type="NPC_FIRST_OPTION",
                    rpc_cli=rpc_cli,
                    cua_mod=cua_mod,
                    sleeper=sleeper,
                )
                steps_clicked += n_clicked
                attacked = True

        if return_to_inventory and opened_combat_tab:
            cua_mod.run_steps([{"action": "click_box", "box": list(DEFAULT_INVENTORY_TAB_BOX)}], delay_ms=0, foreground_fallback=True, rpc=rpc_cli)
            steps_clicked += 1

    return {
        "ok": True,
        "status": "autocast_attacking" if attacked else ("autocast_already_set" if already_set else "autocast_set"),
        "spell": resolved_spell,
        "autocast_spell_id": expected_id,
        "already_set": already_set,
        "attacked": attacked,
        "weapon": weapon,
        "target_npc": str(target_npc.get("name")) if isinstance(target_npc, Mapping) and target_npc.get("name") else target_name,
        "steps_clicked": steps_clicked,
        "elapsed_ms": round((clock() - t0) * 1000.0, 1),
    }


def _find_boss_profile(spell: str, target_name: Optional[str]) -> Optional[Dict[str, Any]]:
    needle = str(target_name or "").strip().lower()
    if spell.strip().lower() == "auto" and not needle:
        return BOSS_PROFILES["dagannoth_mother"]
    for prof in BOSS_PROFILES.values():
        if any(n in needle for n in prof.get("names", ())):
            return prof
    return None


def run_cast_loop(
    spell: str,
    *,
    target_name: Optional[str] = None,
    tier: Optional[str] = None,
    max_seconds: float = DEFAULT_LOOP_MAX_SECONDS,
    hard_cap_seconds: Optional[float] = HARD_LOOP_CAP_SECONDS,
    min_distance: int = 2,
    kite_tile: Optional[Tuple[int, int, int]] = None,
    melee_block_tile: Optional[Tuple[int, int, int]] = None,
    cast_interval_ticks: int = 5,
    poll_s: float = 0.30,
    emergency_hp: int = 12,
    prefer_autocast: bool = True,
    rpc: Optional[Any] = None,
    cua: Optional[Any] = None,
    clock: Callable[[], float] = time.monotonic,
    sleeper: Callable[[float], None] = time.sleep,
) -> Dict[str, Any]:
    """Tier-0 continuous boss casting + distance-kiting / melee_block_tile HOLD loop."""
    t0 = clock()
    cua_mod = cua or cua_backend
    rpc_cli = rpc or cua_mod.RpcHttpClient(timeout=0.5)
    profile = _find_boss_profile(spell, target_name)
    eff_min_dist = int(min_distance if min_distance is not None else (profile.get("min_distance", 2) if profile else 0))
    eff_cast_ticks = max(1, int(cast_interval_ticks or (profile.get("cast_interval_ticks", 5) if profile else 5)))
    eff_max_s = max(1.0, float(max_seconds))
    if hard_cap_seconds is not None and hard_cap_seconds > 0:
        eff_max_s = min(eff_max_s, float(hard_cap_seconds))

    # Charter v6.11: reject melee_block_tile on bosses with safespot_supported=False (e.g. Elvarg, Jungle Demon)
    if melee_block_tile is not None and profile is not None and profile.get("safespot_supported") is False:
        return {
            "ok": False,
            "status": "invalid_spec_safespot_forbidden",
            "reason": "safespot_supported_false_for_boss",
            "target_name": target_name,
            "casts": 0,
            "kites": 0,
            "elapsed_ms": round((clock() - t0) * 1000.0, 1),
        }

    # Charter v6.11: force manual spell_on_npc for rapid elemental phase shifts (`spell="auto"`)
    if spell.strip().lower() == "auto":
        prefer_autocast = False

    # Pre-arm boss overhead prayer once if profile defines one and player has prayer points.
    prayer_armed: Optional[str] = None
    if profile and (profile.get("mandatory_entry_prayer") or profile.get("preferred_prayer")):
        pref = str(profile.get("mandatory_entry_prayer") or profile["preferred_prayer"])
        try:
            pr = run_pray(pref, rpc=rpc_cli, cua=cua_mod, clock=clock, sleeper=sleeper)
            if pr.get("ok"):
                prayer_armed = pref
        except Exception:
            pass

    # Decide autocast eligibility once at loop entry (requires `/v1/combat` RPC + autocast-capable staff).
    autocast_enabled = False
    if prefer_autocast:
        cstate0 = _fetch_combat_state(rpc_cli)
        if cstate0 is not None:
            weapon0 = _fetch_equipped_weapon(rpc_cli)
            can_auto = _weapon_can_autocast(weapon0)
            if can_auto is True or (can_auto is None and (cstate0.get("autocast_spell") or cstate0.get("autocast_boxes"))):
                autocast_enabled = True

    start_tile: Optional[Tuple[int, int, int]] = None
    saw_boss = False
    missing_ticks = 0
    last_missing_tick: Optional[int] = None
    last_cast_tick = -999
    last_kite_tick = -999
    last_phase_id: Optional[int] = None
    active_autocast_spell: Optional[str] = None
    needs_attack_reengage = True
    casts = 0
    kites = 0
    autocast_switches = 0
    casts_by_spell: Dict[str, int] = {}
    phases_seen: List[int] = []
    non_magic_waits = 0
    start_runes: Optional[Dict[str, int]] = None
    last_runes: Optional[Dict[str, int]] = None
    last_boss_hp_pct: Optional[float] = None
    route_attempts = 0
    route_started_mono: Optional[float] = None
    route_fallback_to_kite = False
    hold_active = False
    hold_casts_blocked = 0

    def _compute_runes_used() -> Dict[str, int]:
        if start_runes is None:
            return {}
        end_inv = _fetch_inventory_items(rpc_cli)
        cur_runes = _inventory_rune_counts(end_inv) if end_inv is not None else last_runes
        if cur_runes is None:
            return {}
        used: Dict[str, int] = {}
        for rname in _CATALYTIC_RUNE_BY_TIER.values():
            delta = start_runes.get(rname, 0) - cur_runes.get(rname, 0)
            if delta > 0:
                used[rname] = delta
        return used

    def _result(ok: bool, status: str, **extra: Any) -> Dict[str, Any]:
        out: Dict[str, Any] = {
            "ok": ok,
            "status": status,
            "casts": casts,
            "kites": kites,
            "autocast_mode": autocast_enabled,
            "autocast_switches": autocast_switches,
            "casts_by_spell": dict(casts_by_spell),
            "runes_used": _compute_runes_used(),
            "boss_hp_pct": last_boss_hp_pct,
            "phases_seen": list(phases_seen),
            "non_magic_waits": non_magic_waits,
            "prayer_armed": prayer_armed,
            "hold_active": hold_active,
            "route_attempts": route_attempts,
            "route_fallback_to_kite": route_fallback_to_kite,
            "hold_casts_blocked": hold_casts_blocked,
            "budget_seconds": eff_max_s,
            "elapsed_ms": round((clock() - t0) * 1000.0, 1),
        }
        out.update(extra)
        return out

    while (clock() - t0) < eff_max_s:
        pstate = _fetch_player_state(rpc_cli)
        if pstate and pstate.get("logged_in") is False:
            return _result(False, "not_logged_in")
        tick = int(pstate.get("tick") or 0)
        pl = pstate.get("player") if isinstance(pstate.get("player"), Mapping) else {}
        hp = pl.get("hp")
        max_hp = pl.get("max_hp")
        ptile = _extract_player_tile(pstate)
        if start_tile is None and ptile is not None:
            start_tile = ptile
        if isinstance(hp, int) and hp <= 0 and isinstance(max_hp, int) and max_hp > 0:
            return _result(False, "player_dead", hp=hp)
        if saw_boss and start_tile is not None and ptile is not None and _chebyshev(start_tile, ptile) > 20:
            return _result(True, "exited_combat", player_tile=list(ptile))

        inv_items = _fetch_inventory_items(rpc_cli)
        if inv_items is not None:
            cur_r = _inventory_rune_counts(inv_items)
            if start_runes is None:
                start_runes = cur_r
            last_runes = cur_r
        has_food = _inventory_has_food(inv_items)
        if (
            isinstance(hp, int)
            and isinstance(max_hp, int)
            and max_hp >= 20
            and hp <= emergency_hp
            and inv_items is not None
            and not has_food
        ):
            return _result(False, "emergency_low_hp_no_food", hp=hp, max_hp=max_hp)

        # Yield 1 tick without holding the urgent lock if HP is low & food is available,
        # letting combat_guard switch to Inventory and eat cleanly without tab tug-of-war.
        eat_yield_hp = min(19, max(emergency_hp + 2, int(round(max_hp * 0.52)))) if isinstance(max_hp, int) and max_hp >= 20 else 0
        if isinstance(hp, int) and eat_yield_hp > 0 and hp <= eat_yield_hp and has_food:
            sleeper(max(poll_s, 0.6))
            continue

        ent = rpc_cli.entities(radius=16) if hasattr(rpc_cli, "entities") else rpc_cli.get("/v1/entities?radius=16")
        npcs = ent.get("npcs") if isinstance(ent, Mapping) and isinstance(ent.get("npcs"), list) else []
        vp = tuple(int(v) for v in ent["viewport"]) if isinstance(ent, Mapping) and _valid_box(ent.get("viewport")) else DEFAULT_VIEWPORT

        # Locate boss NPC
        boss_npc: Optional[Mapping[str, Any]] = None
        if spell.strip().lower() == "auto":
            for npc in npcs:
                if not isinstance(npc, Mapping):
                    continue
                nid = npc.get("id")
                nlow = str(npc.get("name") or "").strip().lower()
                if (isinstance(nid, int) and nid in DAGANNOTH_MOTHER_WEAKNESS_BY_ID) or (target_name and target_name.strip().lower() in nlow) or nlow == "dagannoth mother":
                    boss_npc = npc
                    break
        elif target_name:
            needle = target_name.strip().lower()
            for npc in npcs:
                if isinstance(npc, Mapping) and needle in str(npc.get("name") or "").strip().lower():
                    boss_npc = npc
                    break

        if boss_npc is None:
            if saw_boss:
                if last_missing_tick is None or tick != last_missing_tick:
                    missing_ticks += 1
                    last_missing_tick = tick
                if missing_ticks >= 4:
                    return _result(True, "boss_defeated", tick=tick)
            elif (clock() - t0) >= 5.0:
                return _result(False, "boss_not_found", tick=tick)
            sleeper(poll_s)
            continue

        saw_boss = True
        missing_ticks = 0
        last_missing_tick = None

        boss_id = boss_npc.get("id")
        if isinstance(boss_id, int) and (not phases_seen or phases_seen[-1] != boss_id):
            phases_seen.append(boss_id)
        hp_pct = _extract_npc_health_pct(boss_npc)
        if hp_pct is not None:
            last_boss_hp_pct = hp_pct

        # 1. Distance / kite guard using true N×N footprint edge distance (e.g. 3×3 Agrith-Naar / Dagannoth Mother)
        boss_tile = _extract_npc_tile(boss_npc)
        boss_size = max(1, int(boss_npc.get("size") or (profile.get("npc_size", 1) if profile else 1)))
        dist: Optional[int] = None
        if ptile is not None and boss_tile is not None:
            dist = _footprint_edge_dist(ptile, boss_tile, npc_size=boss_size)
        elif isinstance(boss_npc.get("distance"), (int, float)):
            raw_d = int(boss_npc["distance"])
            dist = max(0, raw_d - (boss_size - 1)) if boss_size > 1 and raw_d > 0 else raw_d

        # 1a. Charter v6.11 Bounded ROUTE -> VERIFY -> HOLD on verified melee_block_tile
        if melee_block_tile is not None and not route_fallback_to_kite and ptile is not None and boss_tile is not None:
            if ptile == melee_block_tile and dist is not None and dist >= max(2, eff_min_dist):
                hold_active = True
            else:
                hold_active = False
                if route_started_mono is None:
                    route_started_mono = clock()
                route_elapsed = clock() - route_started_mono
                if route_attempts >= 2 or route_elapsed >= 4.0:
                    route_fallback_to_kite = True
                elif (tick - last_kite_tick) >= 2:
                    # Check if boss N×N hull blocks the direct lure ray; route via kite_anchor first.
                    route_dest = melee_block_tile
                    if boss_state_machines.ray_blocked_by_hull(ptile, melee_block_tile, boss_tile, boss_size):
                        route_dest = choose_kite_tile(
                            ptile,
                            boss_tile,
                            min_distance=max(2, eff_min_dist),
                            kite_tile=kite_tile,
                            profile=profile,
                        )
                    rbox = project_tile_click_box(rpc_cli, route_dest, prefer_minimap=True)
                    route_attempts += 1
                    if rbox is not None:
                        with _acquire_urgent_lock(cua_mod):
                            cua_mod.run_steps([{"action": "click_box", "box": rbox}], delay_ms=0, foreground_fallback=True, rpc=rpc_cli)
                        last_kite_tick = tick
                        needs_attack_reengage = True
                        sleeper(poll_s)
                        continue
                    else:
                        route_fallback_to_kite = True

        # 1b. Distance / kite guard using true N×N footprint edge distance (disabled while HOLD is valid)
        if not hold_active and eff_min_dist > 0 and dist is not None and dist < eff_min_dist and (tick - last_kite_tick) >= 2:
            if ptile is not None and boss_tile is not None:
                dest = choose_kite_tile(
                    ptile,
                    boss_tile,
                    min_distance=eff_min_dist,
                    kite_tile=kite_tile,
                    profile=profile,
                )
                kbox = project_tile_click_box(rpc_cli, dest, prefer_minimap=True)
                if kbox is not None:
                    with _acquire_urgent_lock(cua_mod):
                        cua_mod.run_steps([{"action": "click_box", "box": kbox}], delay_ms=0, foreground_fallback=True, rpc=rpc_cli)
                    kites += 1
                    last_kite_tick = tick
                    needs_attack_reengage = True
                    sleeper(poll_s)
                    continue

        # 2. Phase-matched spell resolution
        resolved_spell = spell.strip()
        if resolved_spell.lower() == "auto":
            sstate = rpc_cli.spells() if hasattr(rpc_cli, "spells") else rpc_cli.get("/v1/spells")
            mlvl = int(sstate.get("magic_boosted") or sstate.get("magic_level") or 1)
            res = resolve_dagannoth_mother_spell(
                [boss_npc],
                magic_level=mlvl,
                tier=tier,
                spells_state=sstate,
                inventory=inv_items,
            )
            st = str(res.get("status") or "")
            if st in ("phase_requires_melee", "phase_requires_ranged"):
                non_magic_waits += 1
                last_phase_id = int(boss_id) if isinstance(boss_id, int) else None
                sleeper(poll_s)
                continue
            if not res.get("ok") or st != "resolved":
                sleeper(poll_s)
                continue
            resolved_spell = str(res["spell"])

        # 3a. Autocast-first execution (0 tab tug-of-war, 0 WIDGET_TARGET CANCEL misses, continuous 5t DPS)
        phase_changed = isinstance(boss_id, int) and boss_id != last_phase_id
        spell_norm = _norm_key(resolved_spell)
        if autocast_enabled and spell_norm in AUTOCAST_SPELL_IDS:
            player_interacting = bool(pl.get("interacting")) or bool(pl.get("in_combat"))
            spell_changed = active_autocast_spell != spell_norm
            idle_reengage = (not player_interacting) and ((tick - last_cast_tick) >= eff_cast_ticks)
            if spell_changed or phase_changed or needs_attack_reengage or idle_reengage:
                ac_out = run_autocast(
                    resolved_spell,
                    target_name=str(boss_npc.get("name") or target_name or ""),
                    tier=tier,
                    return_to_inventory=True,
                    target_npc_override=boss_npc,
                    viewport_override=vp,
                    inventory=inv_items,
                    rpc=rpc_cli,
                    cua=cua_mod,
                    clock=clock,
                    sleeper=sleeper,
                )
                if ac_out.get("ok"):
                    if spell_changed:
                        autocast_switches += 1
                    active_autocast_spell = spell_norm
                    needs_attack_reengage = False
                    if ac_out.get("attacked"):
                        casts += 1
                        casts_by_spell[resolved_spell] = casts_by_spell.get(resolved_spell, 0) + 1
                        last_cast_tick = tick
                    if isinstance(boss_id, int):
                        last_phase_id = boss_id
                    sleeper(poll_s)
                    continue
                # Autocast failed (e.g. non-autocast weapon or picker verify failed) -> fall back to manual cast!
                autocast_enabled = False
            else:
                # Already autocasting and actively engaged -> zero clicks needed this tick!
                sleeper(poll_s)
                continue

        # 3b. Manual hover/menu-verified cast fallback (on cooldown or immediate phase flip)
        cooldown_ready = (tick - last_cast_tick) >= eff_cast_ticks or tick == 0
        if phase_changed or cooldown_ready:
            # Charter v6.11: In HOLD, gate spell_on_npc on fresh <1-tick hull distance + LoS
            # so the OSRS server never auto-walks the player off melee_block_tile!
            if hold_active and ptile is not None and boss_tile is not None:
                max_cast_range = int((profile or {}).get("max_range_cast_dist", 10))
                has_los = bool(boss_npc.get("has_los", True))
                safe_cast, _safe_reason, _safe_dist = boss_state_machines.verify_hold_cast_safe(
                    ptile,
                    boss_tile,
                    npc_size=boss_size,
                    max_range=max_cast_range,
                    min_safe_dist=max(2, eff_min_dist),
                    has_los=has_los,
                    telemetry_age_ticks=0,
                )
                if not safe_cast:
                    hold_casts_blocked += 1
                    sleeper(poll_s)
                    continue
            cast_out = run_cast(
                resolved_spell,
                target_name=str(boss_npc.get("name") or target_name or ""),
                tier=tier,
                target_npc_override=boss_npc,
                viewport_override=vp,
                inventory=inv_items,
                rpc=rpc_cli,
                cua=cua_mod,
                clock=clock,
                sleeper=sleeper,
            )
            if cast_out.get("ok") and cast_out.get("status") == "cast_on_target":
                casts += 1
                sp_name = str(cast_out.get("spell") or resolved_spell)
                casts_by_spell[sp_name] = casts_by_spell.get(sp_name, 0) + 1
                last_cast_tick = tick
                if isinstance(boss_id, int):
                    last_phase_id = boss_id
            elif cast_out.get("status") == "spell_not_found":
                return _result(False, "spell_not_found", spell=resolved_spell)

        sleeper(poll_s)

    return _result(True, "time_budget_reached", boss_remaining=saw_boss)


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Tier-0 1-call OSRS combat helpers (`pray` / `autocast` / `cast`).")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_pray = sub.add_parser("pray", help="Enable Protect from Melee/Missiles/Magic/Quick or turn Off.")
    p_pray.add_argument("target", help="melee | missiles | magic | quick | off | status")

    p_auto = sub.add_parser("autocast", help="Set staff Autocast (`varbit 276`), optionally Attack target once, and restore Inventory tab.")
    p_auto.add_argument("spell", help='Spell name (e.g. "Fire Bolt", "Water Bolt") or "auto"')
    p_auto.add_argument("--target", default=None, help="Optional NPC name to Attack once autocast is verified")
    p_auto.add_argument("--tier", default=None, choices=("strike", "bolt", "blast", "wave", "surge"), help="Optional elemental tier for `auto`")
    p_auto.add_argument("--defensive", action="store_true", help="Select Defensive autocast instead of Standard autocast")

    p_cast = sub.add_parser("cast", help="Cast a spell (or `auto` for Dagannoth Mother elemental phase).")
    p_cast.add_argument("spell", help='Spell name (e.g. "Wind Bolt", "Varrock Teleport") or "auto"')
    p_cast.add_argument("--target", default=None, help="Optional NPC name to click immediately after selecting spell")
    p_cast.add_argument("--tier", default=None, choices=("strike", "bolt", "blast", "wave", "surge"), help="Optional elemental spell tier for `auto`")
    p_cast.add_argument("--loop", action="store_true", help="Continuously track boss phases, kite out of melee range, and cast until boss dies or budget ends")
    p_cast.add_argument("--max-seconds", type=float, default=DEFAULT_LOOP_MAX_SECONDS, help=f"Wall-clock budget in seconds for `--loop` (default: {int(DEFAULT_LOOP_MAX_SECONDS)}, capped at {int(HARD_LOOP_CAP_SECONDS)}s under game_call 30s timeout)")
    p_cast.add_argument("--min-distance", type=int, default=2, help="Minimum Chebyshev tile distance from boss in `--loop` (default: 2; 0 disables kiting)")
    p_cast.add_argument("--kite-tile", default=None, help="Optional preferred kite anchor tile X,Y,P for `--loop`")
    p_cast.add_argument("--no-autocast", action="store_true", help="Force manual spell casting in `--loop` instead of autocast-first")

    args = parser.parse_args(argv)
    try:
        if args.cmd == "pray":
            out = run_pray(args.target)
        elif args.cmd == "autocast":
            out = run_autocast(
                args.spell,
                target_name=args.target,
                tier=args.tier,
                defensive=args.defensive,
            )
        elif args.loop:
            out = run_cast_loop(
                args.spell,
                target_name=args.target,
                tier=args.tier,
                max_seconds=args.max_seconds,
                min_distance=args.min_distance,
                kite_tile=_parse_tile_arg(args.kite_tile),
                prefer_autocast=not args.no_autocast,
            )
        else:
            out = run_cast(args.spell, target_name=args.target, tier=args.tier)
    except (OSError, ValueError, TimeoutError) as exc:
        print(json.dumps({"ok": False, "status": "error", "reason": str(exc)}, ensure_ascii=False))
        return 1
    print(json.dumps(out, ensure_ascii=False))
    return 0 if out.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
