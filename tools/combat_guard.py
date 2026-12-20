#!/usr/bin/env python3
"""Deterministic <250ms OSRS Prayer & HP Survival Guard Daemon (T3++ Policy).

Polls local RuneLite RPC `/v1/snapshot` (plus `/v1/prayer`, `/v1/varbits?ids=4102,4103`,
and tick-cached overworld `/v1/entities` when needed) over loopback HTTP (<10ms).
Default mode is `--dry-run` (strictly read-only). In `--live` mode, serializes all
CUA clicks through `/tmp/osrs-cua-input.lock` so it never races `pi-player`, enforcing
per-action 3-tick (1800ms) cooldowns and structurally banning CUA prayer flicking.

T3++ Pareto Policy (1.34M-run CRN sim):
  - Varbit 4102 == 0 guard: never click quick-prayer orb if unconfigured (fail-closed).
  - Dungeon/Boss-Room Sticky (y >= 6400 / boss room): never auto-OFF in boss
    rooms; underground (y >= 6400, not boss room) safe auto-OFF allowed only when
    !in_combat and nearest hostile > 14 tiles for >=10 consecutive safe ticks (~6s).
  - Overworld (y < 6400): pre-arm quick-prayer when in_combat or hostile NPC <= R=7;
    auto-OFF only when !in_combat, nearest hostile > R+H=9 for N=10 consecutive game ticks,
    and varbit 4102 != 0.
  - Drink-when-armed: sip prayer potion at pray_floor whenever armed or proximity-armed
    so overworld stalls never bleed prayer to 0/43.

Python 3.12 stdlib only. Zero credential access.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
import json
import math
import re
import sys
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

_TOOLS_DIR = Path(__file__).resolve().parent
if str(_TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(_TOOLS_DIR))

try:
    from . import actuator_kernel
    from . import contingency
    from . import cua_backend
    from .verified_click import extract_vitals_alert
    from .tick_clock import TickClock
except ImportError:  # pragma: no cover - direct script execution
    import actuator_kernel  # type: ignore[no-redef]
    import contingency  # type: ignore[no-redef]
    import cua_backend  # type: ignore[no-redef]
    from verified_click import extract_vitals_alert  # type: ignore[no-redef]
    from tick_clock import TickClock  # type: ignore[no-redef]

DEFAULT_POLL_MS = 300
DEFAULT_HP_FLOOR = 9
DEFAULT_PRAY_FLOOR = 18
DEFAULT_COOLDOWN_MS = 1800
DEFAULT_EMERGENCY_TELE_PRAY = 0
DEFAULT_PRAYER_SEC_PER_POINT = 4.0
DEFAULT_KEEPALIVE_IDLE_S = 210.0
MAX_STALE_MS = 1500
INVENTORY_TAB_ID = 3
PRAYER_TAB_ID = 5
MAGIC_TAB_ID = 6
DEFAULT_INVENTORY_TAB_BOX = [627, 168, 33, 36]
DEFAULT_PRAYER_TAB_BOX = [693, 168, 33, 36]
INVENTORY_TAB_COOLDOWN_MS = 1200
BOSS_PRAYER_COOLDOWN_MS = 600

# T3++ Quick-Prayer Policy constants (QUICK_PRAYER_REPORT.md §4)
QP_PROX_ARM_RADIUS = 7        # Pre-arm when any hostile NPC <= 7 tiles
QP_PROX_HYSTERESIS = 2        # Safe only when nearest hostile NPC > 9 tiles (R + H)
QP_DISARM_SAFE_TICKS = 10     # Auto-OFF after 10 consecutive safe game ticks (~6.0s) on overworld
QP_SAFESPOT_HOLD_TICKS = 10   # Confirmed stationary melee-safespot hold (0 hitsplats, all hostiles dist>=2)
QP_SAFESPOT_HITSPLAT_WINDOW = 12  # Any hitsplat within 12 ticks cancels safespot hold immediately
QP_DUNGEON_SAFE_DIST = 14     # Dungeon safe auto-OFF only when nearest hostile > 14 tiles
QP_DUNGEON_SAFE_TICKS = 10    # Dungeon safe auto-OFF after 10 consecutive safe ticks (~6.0s)
QP_DUNGEON_Y_MIN = 6400       # Sticky ON underground (y >= 6400) & boss rooms/instances
QP_DRINK_WHEN_ARMED = True    # Fix overworld bleed-to-0 bug: drink at pray_floor whenever armed
QP_FLICK_ALLOWED = False      # HARD BAN: never flick via CUA (48-100% lethal)
QP_VARBIT_PRESET = 4102       # Selected quick-prayers bitmask (bit 14 = 16384 = Protect from Melee)
QP_VARBIT_ACTIVE = 4103       # Quick-prayer active flag (0/1)
QP_PROTECT_MELEE_BIT = 1 << 14  # 16384
DEFAULT_MIN_HOSTILE_COMBAT_LEVEL = 10

_PRAYER_POT_RE = re.compile(
    r"^(prayer potion|super restore|blighted super restore|sanfew serum)\s*\((\d+)\)$",
    re.IGNORECASE,
)
_STAMINA_POT_RE = re.compile(
    r"^(extended stamina potion|stamina potion|super energy|energy potion)\s*\((\d+)\)$",
    re.IGNORECASE,
)
_EXCLUDED_FOOD_NAMES = frozenset({"dwarven rock cake", "locator orb", "poison karambwan"})
_ONE_CLICK_TELE_ACTIONS = frozenset({"break", "empty", "commune", "teleport"})
_PASSIVE_NPC_ACTIONS = frozenset({"talk-to", "trade", "bank", "exchange", "pickpocket", "shear", "milk", "pet"})
_BOSS_PROFILES: Dict[str, Dict[str, Any]] = {
    "dagannoth mother": {
        "prayer": "melee",
        "remote_prayer": "missiles",
        "preferred_prayer": "missiles",
        "mandatory_entry_prayer": "missiles",
        "safespot_supported": True,
        "melee_block_tile": None,  # Opt-in only when explicitly provided/verified; fallback to kite_anchors
        "allow_prayer_drop": False,
        "dist_boundary_hysteresis_ticks": 2,
        "max_range_cast_dist": 10,
        "npc_size": 3,
        "min_distance": 2,
        "cast_interval_ticks": 5,
        "max_hit": 16,
        "chip_max": 12,
        "chamber_bounds": (2511, 4632, 2522, 4642),
        "kite_anchors": (
            (2514, 4633, 0),
            (2514, 4640, 0),
            (2521, 4633, 0),
            (2521, 4640, 0),
        ),
    },
    "agrith naar": {
        "prayer": "melee",
        "remote_prayer": "magic",
        "preferred_prayer": "magic",
        "mandatory_entry_prayer": "magic",
        "safespot_supported": False,
        "allow_prayer_drop": False,
        "npc_size": 3,
        "min_distance": 2,
        "cast_interval_ticks": 5,
        "max_hit": 12,
        "chip_max": 12,
    },
    "agrith-naar": {
        "prayer": "melee",
        "remote_prayer": "magic",
        "preferred_prayer": "magic",
        "mandatory_entry_prayer": "magic",
        "safespot_supported": False,
        "allow_prayer_drop": False,
        "npc_size": 3,
        "min_distance": 2,
        "cast_interval_ticks": 5,
        "max_hit": 12,
        "chip_max": 12,
    },
    "jungle demon": {
        "prayer": "magic",
        "preferred_prayer": "magic",
        "mandatory_entry_prayer": "magic",
        "safespot_supported": False,
        "allow_prayer_drop": False,
        "entry_transition": "10th_squad_sigil",
        "min_prayer_doses_entry": 8,
        "bridge_hold_threshold_hp_pct": 15.0,
        "min_finish_prayer": 10,
        "magic_attack_range": 10,
        "npc_size": 5,
        "min_distance": 2,
        "max_hit": 32,
        "chip_max": 0,
    },
    "elvarg": {
        "prayer": "melee",
        "remote_prayer": None,
        "preferred_prayer": "melee",
        "mandatory_entry_prayer": "melee",
        "safespot_supported": False,
        "allow_prayer_drop": False,
        "require_equipped": (
            "anti-dragon shield",
            "dragonfire shield",
            "dragonfire ward",
            "ancient wyvern shield",
        ),
        "require_antifire": True,
        "forbid_two_handed": True,
        "npc_size": 4,
        "max_hit": 15,
        "chip_max": 10,
        "dragonfire_max_hit": 60,
        "autonomous_enabled": False,
    },
    "kamil": {"prayer": "melee", "remote_prayer": "magic", "safespot_supported": False, "allow_prayer_drop": False, "npc_size": 1, "max_hit": 22, "chip_max": 5},
    "damis": {"prayer": "melee", "safespot_supported": False, "allow_prayer_drop": False, "npc_size": 1, "max_hit": 24, "chip_max": 0, "pray_floor": 8},
    "fareed": {"prayer": "melee", "safespot_supported": False, "allow_prayer_drop": False, "npc_size": 2, "max_hit": 21, "chip_max": 0},
    "dessous": {"prayer": "melee", "safespot_supported": False, "allow_prayer_drop": False, "npc_size": 1, "max_hit": 19, "chip_max": 5},
    "chronozon": {
        "prayer": "melee",
        "remote_prayer": "magic",
        "preferred_prayer": "magic",
        "mandatory_entry_prayer": "magic",
        "safespot_supported": False,
        "allow_prayer_drop": False,
        "npc_size": 3,
        "min_distance": 2,
        "max_hit": 14,
        "chip_max": 0,
    },
    "vanstrom klause": {"prayer": "magic", "safespot_supported": False, "allow_prayer_drop": False, "npc_size": 1, "max_hit": 20, "chip_max": 18},
    "khazard warlord": {"prayer": "melee", "safespot_supported": False, "allow_prayer_drop": False, "npc_size": 1, "max_hit": 14, "chip_max": 0},
    "bouncer": {"prayer": "melee", "safespot_supported": False, "allow_prayer_drop": False, "npc_size": 2, "max_hit": 18, "chip_max": 0},
    "general khazard": {"prayer": "melee", "safespot_supported": False, "allow_prayer_drop": False, "npc_size": 1, "max_hit": 16, "chip_max": 0},
    "black demon": {"prayer": "melee", "safespot_supported": False, "allow_prayer_drop": False, "npc_size": 3, "max_hit": 18, "chip_max": 0},
    "tree spirit": {"prayer": "melee", "safespot_supported": False, "allow_prayer_drop": False, "npc_size": 1, "max_hit": 12, "chip_max": 0},
    "count draynor": {"prayer": "melee", "safespot_supported": False, "allow_prayer_drop": False, "npc_size": 1, "max_hit": 8, "chip_max": 0},
    "dad": {"prayer": "melee", "safespot_supported": False, "allow_prayer_drop": False, "npc_size": 2, "max_hit": 14, "chip_max": 0},
    "arrg": {"prayer": "melee", "safespot_supported": False, "allow_prayer_drop": False, "npc_size": 2, "max_hit": 16, "chip_max": 0},
    "ice troll king": {"prayer": "melee", "safespot_supported": False, "allow_prayer_drop": False, "npc_size": 2, "max_hit": 21, "chip_max": 10},
    "treus dayth": {"prayer": "melee", "safespot_supported": False, "allow_prayer_drop": False, "npc_size": 1, "max_hit": 12, "chip_max": 5},
}
BOSS_PROFILES = _BOSS_PROFILES
_BOSS_NPC_NAMES = frozenset(_BOSS_PROFILES.keys())
_NON_AGGRESSIVE_NPC_NAMES = frozenset({
    "guard",
    "market guard",
    "varrock guard",
    "falador guard",
    "ardougne guard",
    "edgeville guard",
    "camelot guard",
    "banker",
    "white knight",
    "mounted terrorbird gnome",
    "tortoise",
    "wizard",
    "monk",
    "paladin",
    "hero",
    "druid",
    "al-kharid warrior",
    "gnome",
    "knight of ardougne",
    "barbarian",
    "goblin",
    "cow",
    "chicken",
    "rat",
    "imp",
    "thief",
    "guard dog",
    "mourner",
    "man",
    "woman",
    "citizen",
    "villager",
    "peasant",
    "farmer",
    "master farmer",
    "ham member",
    "ham guard",
    "rogue",
    "warrior woman",
    "elf",
    "vyre",
    "unicorn",
    "sheep",
    "ram",
    "duck",
    "drake",
    "seagull",
    "frog",
    "giant frog",
    "dwarf",
    "watchman",
    "menaphite thug",
})
_OVERWORLD_AGGRESSIVE_NPC_NAMES = frozenset({
    "dark wizard", "black knight", "highwayman", "mugger", "jail guard",
    "khazard trooper", "khazard warlord", "scorpion", "king scorpion",
    "giant spider", "deadly red spider", "jungle spider", "poison spider", "wolf", "white wolf", "dire wolf",
    "black bear", "grizzly bear", "hobgoblin", "moss giant", "hill giant",
    "ice warrior", "ice giant", "troll", "mountain troll", "thrower troll",
    "ogre", "ghoul", "vampyre", "feral vampyre", "werewolf", "monkey guard",
    "zombie monkey", "monkey archer", "gorilla guard", "snake", "skeleton", "zombie", "bandit", "desert bandit", "jackal",
    "crocodiles", "crocodile", "lizardman", "orcs", "ork", "suqah", "dagannoth",
    "hellhound", "greater demon", "lesser demon", "black demon", "fire giant",
    "green dragon", "blue dragon", "red dragon", "black dragon", "elvarg",
    "bouncer", "general khazard", "count draynor", "tree spirit", "jungle demon",
})
_ALWAYS_AGGRESSIVE_NPC_NAMES = frozenset({
    "khazard warlord", "bandit", "desert bandit", "black demon", "tree spirit",
    "elvarg", "bouncer", "general khazard", "count draynor", "jungle demon",
    "chronozon", "dagannoth mother",
}) | _BOSS_NPC_NAMES
QP_ZERO_DOSE_RESERVE_PRAY = 8  # Preserve <=8 prayer when 0 doses & not in_combat (Pareto F4)

# Charter v12: Verified single-style NPC sets (strict exact lowercased name match ONLY,
# fail-closed, NO regexes, NO hybrid NPCs).
_VERIFIED_RANGED_NPC_NAMES = frozenset({
    "monkey archer",
    "thrower troll",
})
_VERIFIED_MAGIC_NPC_NAMES = frozenset({
    "dark wizard",
    "air wizard",
    "water wizard",
    "earth wizard",
    "fire wizard",
    "infernal mage",
    "skeleton mage",
    "evil chicken",
    "zamorak wizard",
})
_VERIFIED_MELEE_ONLY_NPC_NAMES = frozenset({
    "ogre", "moss giant", "hill giant", "hobgoblin", "goblin",
    "spider", "giant spider", "deadly red spider", "jungle spider", "poison spider",
    "scorpion", "king scorpion", "bear", "black bear", "grizzly bear",
    "wolf", "white wolf", "dire wolf", "zombie", "skeleton",
    "troll", "mountain troll", "fire giant", "lesser demon", "greater demon",
    "black demon", "hellhound", "ghoul", "vampyre", "feral vampyre", "werewolf",
    "monkey guard", "gorilla guard", "zombie monkey", "khazard trooper",
    "bandit", "desert bandit", "highwayman", "mugger", "jail guard", "black knight",
    "ice warrior", "ice giant", "crocodile", "crocodiles", "jackal", "snake",
})
_STYLE_TO_PRAYER: Dict[str, str] = {
    "ranged": "missiles",
    "magic": "magic",
    "melee": "melee",
}
_PRAYER_STYLE_RANK: Dict[str, int] = {"magic": 2, "missiles": 1, "melee": 0}
_STALE_EXEMPT_SURVIVAL_ACTIONS = frozenset({"emergency_teleport", "eat_food", "open_inventory_tab"})
_PRAYER_TOGGLE_ACTIONS = frozenset({
    "enable_quick_prayer",
    "disable_quick_prayer",
    "switch_attacker_prayer",
    "switch_boss_prayer",
    "disable_guard_overhead",
})
_MUTATING_REVALIDATE_ACTIONS = frozenset({
    "emergency_teleport",
    "open_inventory_tab",
    "eat_food",
    "drink_prayer",
    "enable_quick_prayer",
    "disable_quick_prayer",
    "disable_guard_overhead",
    "switch_attacker_prayer",
    "switch_boss_prayer",
})
CRITICAL_EAT_COOLDOWN_MS = 1200
GUARD_OVERHEAD_PENDING_MS = 1800.0
GUARD_OVERHEAD_HARD_CEILING_MS = 5000.0
GUARD_DISABLE_PENDING_MS = 2400.0
GUARD_DISABLE_HARD_CEILING_MS = 6000.0
HYSTERESIS_NONE_TICK_MS = 1200.0
TELE_LATCH_EXPIRES_MS = 1800.0
TELE_LATCH_TICKS = 3


def _prayer_state_valid(prayer_state: Optional[Mapping[str, Any]]) -> bool:
    """Return True only when prayer_state carries a live active_prayers list."""
    return isinstance(prayer_state, Mapping) and isinstance(prayer_state.get("active_prayers"), list)


def _current_active_overhead(prayer_state: Optional[Mapping[str, Any]]) -> Optional[str]:
    """Return active protection prayer style ('melee'|'missiles'|'magic') or None."""
    if not _prayer_state_valid(prayer_state):
        return None
    for style in ("melee", "missiles", "magic"):
        if is_protect_style_active(prayer_state, style):
            return style
    return None


def _classify_attacker_style(npc: Any) -> str:
    """Classify an attacker NPC into 'ranged'|'magic'|'melee'|'unknown' (exact match, fail-closed)."""
    if not isinstance(npc, Mapping):
        return "unknown"
    name_low = str(npc.get("name") or "").strip().lower()
    if not name_low:
        return "unknown"
    if name_low in _VERIFIED_RANGED_NPC_NAMES:
        return "ranged"
    if name_low in _VERIFIED_MAGIC_NPC_NAMES:
        return "magic"
    if name_low in _VERIFIED_MELEE_ONLY_NPC_NAMES:
        return "melee"
    return "unknown"


def _infer_raw_attacker_prayer(
    raw_attackers: Sequence[Any],
    player_tile: Optional[Sequence[int]],
) -> Optional[str]:
    """Infer raw desired overhead ('magic'|'missiles'|'melee'|None) from raw attackers."""
    if not raw_attackers:
        return None
    counts: Dict[str, int] = {}
    max_lvl: Dict[str, int] = {}
    has_adjacent_melee_or_unknown = False
    for att in raw_attackers:
        style = _classify_attacker_style(att)
        dist = _npc_chebyshev_dist(att, player_tile) if isinstance(att, Mapping) else None
        lvl = (
            int(att.get("combat_level") or 0)
            if isinstance(att, Mapping) and isinstance(att.get("combat_level"), int)
            else 0
        )
        if style in ("ranged", "magic"):
            pray = _STYLE_TO_PRAYER[style]
            counts[pray] = counts.get(pray, 0) + 1
            max_lvl[pray] = max(max_lvl.get(pray, 0), lvl)
        elif style == "melee":
            if dist is not None and dist <= 1:
                counts["melee"] = counts.get("melee", 0) + 1
                max_lvl["melee"] = max(max_lvl.get("melee", 0), lvl)
                has_adjacent_melee_or_unknown = True
        else:
            if dist is not None and dist <= 1:
                has_adjacent_melee_or_unknown = True
    if counts:
        return max(
            counts.keys(),
            key=lambda p: (counts[p], max_lvl.get(p, 0), _PRAYER_STYLE_RANK.get(p, 0)),
        )
    if has_adjacent_melee_or_unknown:
        return "melee"
    return None


def _has_nearby_ranged_or_magic_hostile(
    nearby_npcs: Optional[Sequence[Mapping[str, Any]]],
    player_tile: Optional[Sequence[int]],
    *,
    max_dist: int = 12,
) -> bool:
    """Return True if any verified ranged/magic NPC is within max_dist tiles."""
    if not nearby_npcs:
        return False
    for npc in nearby_npcs:
        if not isinstance(npc, Mapping):
            continue
        if _classify_attacker_style(npc) not in ("ranged", "magic"):
            continue
        dist = _npc_chebyshev_dist(npc, player_tile)
        if dist is None or dist <= int(max_dist):
            return True
    return False


def _compute_safespot_hold(
    *,
    in_dungeon: bool,
    prayer_drop_forbidden: bool,
    safespot_ticks: int,
    recent_hit: bool,
    hp: Optional[int],
    max_hp: Optional[int],
    protect_any: bool,
    protect_melee: bool,
    raw_attackers: Sequence[Any],
    nearby_npcs: Optional[Sequence[Mapping[str, Any]]],
    player_tile: Optional[Sequence[int]],
    nearest_hostile_dist: Optional[int],
) -> bool:
    """Shared pure safespot_hold invariant (Charter v12).

    Preserves verified melee-only overworld safespotting (e.g. Ogre at dist>=2)
    while fail-closing on non-melee overheads, ranged/magic/unknown attackers,
    malformed attacker entries, or nearby ranged/magic hostiles within 12 tiles.
    """
    if (
        in_dungeon
        or prayer_drop_forbidden
        or int(safespot_ticks) < QP_SAFESPOT_HOLD_TICKS
        or recent_hit
        or not (isinstance(hp, int) and isinstance(max_hp, int) and max_hp > 0 and hp >= max_hp)
        or (protect_any and not protect_melee)
        or (nearest_hostile_dist is not None and nearest_hostile_dist < 2)
        or _has_nearby_ranged_or_magic_hostile(nearby_npcs, player_tile, max_dist=12)
    ):
        return False
    for att in raw_attackers:
        if not isinstance(att, Mapping):
            return False
        if _is_caged_safe_npc(att, player_tile=player_tile):
            continue
        if _classify_attacker_style(att) != "melee":
            return False
        dist = _npc_chebyshev_dist(att, player_tile)
        if dist is None or dist < 2:
            return False
    return True


@dataclass(frozen=True)
class EncounterProfile:
    """Declarative encounter/threat profile for fail-closed combat_guard arming."""

    name: str
    hostile_npc_names: frozenset[str] = frozenset()
    prayer: str = "melee"
    remote_prayer: Optional[str] = None
    max_hit: int = 0
    chip_max: int = 0
    npc_size: int = 1
    pray_floor: Optional[int] = None
    always_aggressive: bool = True
    allow_prayer_drop: bool = False
    safespot_supported: bool = False

    def matches_npc(self, npc_name: str) -> bool:
        norm = _norm_boss_name(npc_name)
        if not norm:
            return False
        if norm == _norm_boss_name(self.name):
            return True
        return any(norm == _norm_boss_name(n) for n in self.hostile_npc_names)

    def to_boss_dict(self) -> Dict[str, Any]:
        out: Dict[str, Any] = {
            "prayer": self.prayer,
            "npc_size": self.npc_size,
            "max_hit": self.max_hit,
            "chip_max": self.chip_max,
            "allow_prayer_drop": self.allow_prayer_drop,
            "safespot_supported": self.safespot_supported,
        }
        if self.remote_prayer:
            out["remote_prayer"] = self.remote_prayer
        if self.pray_floor is not None:
            out["pray_floor"] = self.pray_floor
        return out


def _coerce_encounter_profile(raw: Optional[Any]) -> Optional[EncounterProfile]:
    if raw is None:
        return None
    if isinstance(raw, EncounterProfile):
        return raw
    if isinstance(raw, Mapping):
        names_raw = raw.get("hostile_npc_names") or raw.get("npcs") or ()
        names = frozenset(str(n).strip().lower() for n in names_raw if str(n).strip())
        return EncounterProfile(
            name=str(raw.get("name") or "encounter"),
            hostile_npc_names=names,
            prayer=str(raw.get("prayer") or "melee"),
            remote_prayer=str(raw["remote_prayer"]) if raw.get("remote_prayer") else None,
            max_hit=int(raw.get("max_hit") or 0),
            chip_max=int(raw.get("chip_max") or 0),
            npc_size=max(1, int(raw.get("npc_size") or 1)),
            pray_floor=int(raw["pray_floor"]) if isinstance(raw.get("pray_floor"), int) else None,
            always_aggressive=bool(raw.get("always_aggressive", True)),
            allow_prayer_drop=bool(raw.get("allow_prayer_drop", False)),
            safespot_supported=bool(raw.get("safespot_supported", False)),
        )
    return None


def _is_npc_interacting_with_player(
    npc: Mapping[str, Any],
    player_name: Optional[str] = None,
) -> bool:
    """Return True when telemetry indicates this NPC is actively targeting/interacting with the player."""
    if npc.get("interacting_with_player") is True or npc.get("targeting_player") is True or npc.get("attacking_player") is True:
        return True
    p_low = str(player_name or "").strip().lower()
    if p_low:
        for key in ("interacting", "target", "target_name", "interacting_name"):
            val = str(npc.get(key) or "").strip().lower()
            if val and val == p_low:
                return True
    return False


def _npc_instance_key(npc: Mapping[str, Any]) -> Optional[Tuple[int, int]]:
    """Return canonical `(npc_index, npc_id)` identity tuple for sticky HP tracking."""
    raw_idx = npc.get("index") if "index" in npc else npc.get("npc_index")
    raw_id = npc.get("id") if "id" in npc else npc.get("npc_id")
    idx = int(raw_idx) if isinstance(raw_idx, int) and not isinstance(raw_idx, bool) else -1
    nid = int(raw_id) if isinstance(raw_id, int) and not isinstance(raw_id, bool) else -1
    if idx < 0 and nid < 0:
        return None
    return (idx, nid)


def update_sticky_npc_hp(
    sticky_map: Dict[Tuple[int, int], Dict[str, Any]],
    observed_npcs: Optional[Sequence[Mapping[str, Any]]],
    *,
    attackers: Optional[Sequence[Mapping[str, Any]]] = None,
    current_tick: Optional[int] = None,
    now_ts: Optional[float] = None,
) -> Dict[Tuple[int, int], Dict[str, Any]]:
    """Persist timestamped per-NPC `(npc_index, npc_id)` HP across faded hitbars (`health_ratio == -1`).

    Entries are preserved while the NPC remains present with `health_ratio == -1`, and evicted
    only on confirmed death (`dead=True` / `health_ratio == 0`) or despawn (absent from a fresh
    `observed_npcs` list).
    """
    ts = float(time.monotonic() if now_ts is None else now_ts)
    tick_val = current_tick if isinstance(current_tick, int) and not isinstance(current_tick, bool) else None
    combined: List[Mapping[str, Any]] = []
    if observed_npcs is not None:
        combined.extend(n for n in observed_npcs if isinstance(n, Mapping))
    if attackers is not None:
        combined.extend(a for a in attackers if isinstance(a, Mapping))

    present_keys: set[Tuple[int, int]] = set()
    for npc in combined:
        key = _npc_instance_key(npc)
        if key is None:
            continue
        present_keys.add(key)
        ratio = npc.get("health_ratio")
        scale = npc.get("health_scale")
        is_dead = bool(npc.get("dead") or npc.get("is_dead"))
        valid_scale = isinstance(scale, int) and not isinstance(scale, bool) and scale > 0
        valid_ratio = isinstance(ratio, int) and not isinstance(ratio, bool)

        if is_dead or (valid_ratio and ratio == 0 and valid_scale):
            sticky_map.pop(key, None)
            continue

        if valid_ratio and ratio > 0 and valid_scale:
            sticky_map[key] = {
                "npc_index": key[0],
                "npc_id": key[1],
                "name": str(npc.get("name") or ""),
                "health_ratio": int(ratio),
                "health_scale": int(scale),
                "hp_pct": round(float(ratio) / float(scale), 4),
                "last_valid_tick": tick_val,
                "last_seen_tick": tick_val,
                "last_valid_ts": ts,
                "hitbar_faded": False,
            }
        elif key in sticky_map:
            # Hitbar faded (`health_ratio == -1` or omitted): preserve last valid HP + timestamp!
            prev = dict(sticky_map[key])
            prev["last_seen_tick"] = tick_val if tick_val is not None else prev.get("last_seen_tick")
            prev["hitbar_faded"] = True
            sticky_map[key] = prev

    # Despawn eviction only when we have an authoritative entity scan.
    if observed_npcs is not None:
        for existing_key in list(sticky_map.keys()):
            if existing_key not in present_keys:
                sticky_map.pop(existing_key, None)

    return sticky_map


def _prayer_orb_click_box(quick_orb_box: Sequence[int]) -> List[int]:
    """Return the clickable right-side orb portion of the fixed-layout widget."""
    x, y, w, h = (int(v) for v in quick_orb_box[:4])
    left = int(round(x + 0.55 * w))
    right = int(round(x + 0.90 * w))
    return [left, y, max(1, right - left), h]


def count_prayer_doses(inventory: Sequence[Mapping[str, Any]]) -> int:
    """Count total remaining non-noted Prayer/Super restore doses in inventory."""
    total = 0
    for item in inventory or []:
        if not isinstance(item, Mapping) or item.get("noted"):
            continue
        name = str(item.get("name") or "").strip()
        m = _PRAYER_POT_RE.match(name)
        if not m:
            continue
        actions = [str(a).strip().lower() for a in (item.get("actions") or []) if a]
        if actions and "drink" not in actions:
            continue
        qty = int(item.get("qty", 1)) if isinstance(item.get("qty"), int) else 1
        total += int(m.group(2)) * max(1, qty)
    return total


def estimate_prayer_seconds_left(
    prayer_points: Any,
    *,
    sec_per_point: float = DEFAULT_PRAYER_SEC_PER_POINT,
) -> Optional[float]:
    if not isinstance(prayer_points, int):
        return None
    return round(max(0, prayer_points) * float(sec_per_point), 1)


def has_emergency_tele_item(inventory: Sequence[Mapping[str, Any]]) -> bool:
    """Return True if inventory holds a 1-click escape tab/item even when slot_box is None."""
    for item in inventory or []:
        if not isinstance(item, Mapping) or item.get("noted"):
            continue
        name = str(item.get("name") or "").strip()
        low = name.lower()
        actions = [str(a).strip().lower() for a in (item.get("actions") or []) if a]
        default_act = actions[0] if actions else ""
        is_one_click = default_act in _ONE_CLICK_TELE_ACTIONS
        is_tele_name = (
            "teleport" in low
            or "teletab" in low
            or "seed pod" in low
            or "ectophial" in low
        )
        if is_one_click and is_tele_name:
            return True
    return False


def find_emergency_tele_item(inventory: Sequence[Mapping[str, Any]]) -> Optional[Dict[str, Any]]:
    """Find a 1-click emergency escape tab/item (preferring non-POH tabs/seed pod/ectophial)."""
    preferred: List[Tuple[int, int, Dict[str, Any]]] = []
    for idx, item in enumerate(inventory or []):
        if not isinstance(item, Mapping) or item.get("noted"):
            continue
        box = _valid_box(item.get("slot_box"))
        if box is None:
            continue
        name = str(item.get("name") or "").strip()
        low = name.lower()
        actions = [str(a).strip().lower() for a in (item.get("actions") or []) if a]
        default_act = actions[0] if actions else ""
        is_one_click = default_act in _ONE_CLICK_TELE_ACTIONS
        is_tele_name = (
            "teleport" in low
            or "teletab" in low
            or "seed pod" in low
            or "ectophial" in low
        )
        if not (is_one_click and is_tele_name):
            continue
        # Rank instant safe tabs/pods ahead of Teleport to house (account may lack POH).
        rank = 2 if "house" in low else (0 if ("seed pod" in low or "ectophial" in low) else 1)
        slot = int(item.get("slot")) if isinstance(item.get("slot"), int) else idx
        preferred.append((rank, slot, {"slot": slot, "id": item.get("id"), "name": name, "slot_box": box}))
    if not preferred:
        return None
    preferred.sort(key=lambda row: (row[0], row[1]))
    return preferred[0][2]


def _valid_box(raw: Any) -> Optional[List[int]]:
    if isinstance(raw, (list, tuple)) and len(raw) == 4:
        vals = [int(round(v)) for v in raw]
        if vals[2] > 0 and vals[3] > 0:
            return vals
    return None


def has_food_item(inventory: Sequence[Mapping[str, Any]]) -> bool:
    """Return True if inventory holds any non-noted edible food (even when slot_box is None)."""
    for item in inventory or []:
        if not isinstance(item, Mapping) or item.get("noted"):
            continue
        name = str(item.get("name") or "").strip()
        if name.lower() in _EXCLUDED_FOOD_NAMES:
            continue
        actions = [str(a).strip().lower() for a in (item.get("actions") or []) if a]
        if "eat" in actions:
            return True
    return False


def find_karambwan_item(inventory: Sequence[Mapping[str, Any]]) -> Optional[Dict[str, Any]]:
    """Return the first non-noted Cooked karambwan (0-tick combo food) with valid slot_box."""
    for item in inventory or []:
        if not isinstance(item, Mapping) or item.get("noted"):
            continue
        box = _valid_box(item.get("slot_box"))
        if box is None:
            continue
        name = str(item.get("name") or "").strip()
        if "karambwan" not in name.lower() or name.lower() in _EXCLUDED_FOOD_NAMES:
            continue
        actions = [str(a).strip().lower() for a in (item.get("actions") or []) if a]
        if "eat" in actions:
            return {
                "slot": item.get("slot"),
                "id": item.get("id"),
                "name": name,
                "slot_box": box,
            }
    return None


def find_food_item(inventory: Sequence[Mapping[str, Any]]) -> Optional[Dict[str, Any]]:
    """Return the first non-noted edible solid food (falling back to karambwan) with valid slot_box."""
    karam_fallback: Optional[Dict[str, Any]] = None
    for item in inventory or []:
        if not isinstance(item, Mapping) or item.get("noted"):
            continue
        box = _valid_box(item.get("slot_box"))
        if box is None:
            continue
        name = str(item.get("name") or "").strip()
        low = name.lower()
        if low in _EXCLUDED_FOOD_NAMES:
            continue
        actions = [str(a).strip().lower() for a in (item.get("actions") or []) if a]
        if "eat" not in actions:
            continue
        entry = {
            "slot": item.get("slot"),
            "id": item.get("id"),
            "name": name,
            "slot_box": box,
        }
        if "karambwan" in low:
            if karam_fallback is None:
                karam_fallback = entry
            continue
        return entry
    return karam_fallback


def find_prayer_potion(inventory: Sequence[Mapping[str, Any]]) -> Optional[Dict[str, Any]]:
    """Return the lowest-dose Prayer/Super restore potion `(1)->(2)->(3)->(4)` with valid slot_box."""
    candidates: List[Tuple[int, int, Dict[str, Any]]] = []
    for idx, item in enumerate(inventory or []):
        if not isinstance(item, Mapping) or item.get("noted"):
            continue
        box = _valid_box(item.get("slot_box"))
        if box is None:
            continue
        name = str(item.get("name") or "").strip()
        m = _PRAYER_POT_RE.match(name)
        if not m:
            continue
        actions = [str(a).strip().lower() for a in (item.get("actions") or []) if a]
        if actions and "drink" not in actions:
            continue
        dose = int(m.group(2))
        slot = int(item.get("slot")) if isinstance(item.get("slot"), int) else idx
        candidates.append((
            dose,
            slot,
            {
                "slot": slot,
                "id": item.get("id"),
                "name": name,
                "dose": dose,
                "slot_box": box,
            },
        ))
    if not candidates:
        return None
    candidates.sort(key=lambda row: (row[0], row[1]))
    return candidates[0][2]


def find_stamina_potion(inventory: Sequence[Mapping[str, Any]]) -> Optional[Dict[str, Any]]:
    """Find the preferred lowest-dose run-energy potion with a clickable slot."""
    candidates: List[Tuple[int, int, int, Dict[str, Any]]] = []
    family_rank = {"extended stamina potion": 0, "stamina potion": 0, "super energy": 1, "energy potion": 2}
    for idx, item in enumerate(inventory or []):
        if not isinstance(item, Mapping) or item.get("noted"):
            continue
        box = _valid_box(item.get("slot_box"))
        if box is None:
            continue
        name = str(item.get("name") or "").strip()
        match = _STAMINA_POT_RE.match(name)
        if not match:
            continue
        actions = [str(a).strip().lower() for a in (item.get("actions") or []) if a]
        if actions and "drink" not in actions:
            continue
        family = match.group(1).lower()
        dose = int(match.group(2))
        slot = int(item.get("slot")) if isinstance(item.get("slot"), int) else idx
        candidates.append((family_rank[family], dose, slot, {
            "slot": slot,
            "id": item.get("id"),
            "name": name,
            "dose": dose,
            "slot_box": box,
        }))
    if not candidates:
        return None
    candidates.sort(key=lambda row: (row[0], row[1], row[2]))
    return candidates[0][3]


def parse_quick_prayer_varbit(varbits_state: Any) -> Optional[int]:
    """Extract integer Varbit 4102 (selected quick-prayers bitmask) from `/v1/varbits`."""
    if isinstance(varbits_state, int) and not isinstance(varbits_state, bool):
        return varbits_state
    if not isinstance(varbits_state, Mapping):
        return None
    bucket = varbits_state.get("varbits") if isinstance(varbits_state.get("varbits"), Mapping) else varbits_state
    for key in (str(QP_VARBIT_PRESET), QP_VARBIT_PRESET):
        val = bucket.get(key)
        if isinstance(val, int) and not isinstance(val, bool):
            return val
    return None


def _is_caged_safe_npc(npc: Mapping[str, Any], player_tile: Optional[Sequence[int]] = None) -> bool:
    """Return True for known caged/unreachable NPCs (e.g. Wizards' Tower plane-2 Lesser demon)."""
    name_low = str(npc.get("name") or "").strip().lower()
    if name_low != "lesser demon":
        return False
    nt = npc.get("tile")
    ref = nt if (isinstance(nt, (list, tuple)) and len(nt) >= 2) else player_tile
    if not (isinstance(ref, (list, tuple)) and len(ref) >= 2):
        return False
    try:
        x, y = int(ref[0]), int(ref[1])
        plane = int(ref[2]) if len(ref) >= 3 else (
            int(player_tile[2]) if isinstance(player_tile, (list, tuple)) and len(player_tile) >= 3 else 0
        )
    except (TypeError, ValueError):
        return False
    return plane == 2 and 3103 <= x <= 3115 and 3153 <= y <= 3168


def _npc_chebyshev_dist(
    npc: Mapping[str, Any],
    player_tile: Optional[Sequence[int]],
    *,
    npc_size: int = 1,
) -> Optional[int]:
    """Return same-plane Chebyshev edge distance from player_tile to an N×N npc footprint."""
    size = max(1, int(npc.get("size") or npc_size or 1))
    nt = npc.get("tile")
    if isinstance(nt, (list, tuple)) and len(nt) >= 2 and isinstance(player_tile, (list, tuple)) and len(player_tile) >= 2:
        try:
            if len(nt) >= 3 and len(player_tile) >= 3 and int(nt[2]) != int(player_tile[2]):
                return None
            bx, by = int(nt[0]), int(nt[1])
            px, py = int(player_tile[0]), int(player_tile[1])
            dx = max(0, bx - px, px - (bx + size - 1))
            dy = max(0, by - py, py - (by + size - 1))
            return max(dx, dy)
        except (TypeError, ValueError):
            pass
    dist = npc.get("distance")
    if isinstance(dist, int) and not isinstance(dist, bool):
        return max(0, dist - (size - 1)) if size > 1 and dist > 0 else dist
    return None


def _recent_hitsplat_within_ticks(
    combat: Mapping[str, Any],
    current_tick: Any,
    window_ticks: int = QP_SAFESPOT_HITSPLAT_WINDOW,
) -> bool:
    """Return True if any recorded player hitsplat occurred within `window_ticks` of `current_tick`."""
    splats = combat.get("recent_hitsplats")
    if not isinstance(splats, list) or not splats:
        return False
    if not isinstance(current_tick, int):
        return True
    for s in splats:
        if not isinstance(s, Mapping):
            continue
        st = s.get("tick")
        if isinstance(st, int) and 0 <= (current_tick - st) <= int(window_ticks):
            return True
    return False


def _player_tile_tuple(player: Mapping[str, Any]) -> Optional[Tuple[int, int, int]]:
    tile = player.get("tile")
    if isinstance(tile, (list, tuple)) and len(tile) >= 2:
        try:
            return (int(tile[0]), int(tile[1]), int(tile[2]) if len(tile) >= 3 else 0)
        except (TypeError, ValueError):
            return None
    x, y = player.get("x"), player.get("y")
    if isinstance(x, int) and isinstance(y, int):
        plane = player.get("plane")
        return (x, y, int(plane) if isinstance(plane, int) else 0)
    return None


def _is_hostile_npc(
    npc: Mapping[str, Any],
    *,
    min_combat_level: int = DEFAULT_MIN_HOSTILE_COMBAT_LEVEL,
    player_tile: Optional[Sequence[int]] = None,
    player_combat_level: Optional[int] = None,
    player_name: Optional[str] = None,
    encounter_profile: Optional[EncounterProfile] = None,
) -> bool:
    """Return True if an NPC is a plausible aggressive/hostile combat threat (fail-closed)."""
    name_low = str(npc.get("name") or "").strip().lower()
    if _is_caged_safe_npc(npc, player_tile=player_tile):
        return False
    if _is_npc_interacting_with_player(npc, player_name=player_name):
        return True
    if name_low in _BOSS_NPC_NAMES or (encounter_profile is not None and encounter_profile.matches_npc(name_low)):
        return True
    if name_low in _NON_AGGRESSIVE_NPC_NAMES:
        return False
    actions = [str(a).strip().lower() for a in (npc.get("actions") or []) if a]
    if actions:
        if "attack" not in actions:
            return False
        if any(a in _PASSIVE_NPC_ACTIONS for a in actions):
            return False
    # Known aggressive overworld NPCs are always-arm overrides (even below min_combat_level).
    if name_low in _OVERWORLD_AGGRESSIVE_NPC_NAMES:
        return True
    lvl = npc.get("combat_level")
    if isinstance(lvl, int) and not isinstance(lvl, bool):
        if isinstance(player_combat_level, int) and not isinstance(player_combat_level, bool):
            return player_combat_level <= 2 * lvl + 1
        return lvl >= int(min_combat_level)
    # Fail-closed: unknown attackable NPC with missing combat_level is treated as hostile.
    return bool("attack" in actions)


def nearest_hostile_npc_info(
    npcs: Optional[Sequence[Mapping[str, Any]]],
    player_tile: Optional[Sequence[int]],
    *,
    min_combat_level: int = DEFAULT_MIN_HOSTILE_COMBAT_LEVEL,
    overworld: bool = False,
    player_combat_level: Optional[int] = None,
    player_name: Optional[str] = None,
    encounter_profile: Optional[Any] = None,
) -> Tuple[Optional[int], Optional[str], bool]:
    """Return `(nearest_distance, nearest_name, boss_present)` from `/v1/entities` NPCs.

    Phase 1 Fail-Closed Overworld Rule:
      - Arms on any NPC interacting with player, any Boss/EncounterProfile match, any
        `_OVERWORLD_AGGRESSIVE_NPC_NAMES` override, OR any unknown attackable NPC meeting
        combat-level tolerance `player_combat <= 2 * npc_lvl + 1` unless explicitly in
        `_NON_AGGRESSIVE_NPC_NAMES`.
    Returns `(None, None, False)` when `npcs` is None (telemetry unavailable).
    Returns `(999, None, False)` when `npcs` is an observed list with zero hostile NPCs.
    """
    if npcs is None:
        return None, None, False
    profile = _coerce_encounter_profile(encounter_profile)
    best_dist: Optional[int] = None
    best_name: Optional[str] = None
    boss_present = False
    px = int(player_tile[0]) if player_tile and len(player_tile) >= 2 else None
    py = int(player_tile[1]) if player_tile and len(player_tile) >= 2 else None
    pp = int(player_tile[2]) if player_tile and len(player_tile) >= 3 else None

    for npc in npcs:
        if not isinstance(npc, Mapping):
            continue
        name = str(npc.get("name") or "").strip()
        name_low = name.lower()
        interacting = _is_npc_interacting_with_player(npc, player_name=player_name)
        in_profile = profile is not None and profile.matches_npc(name_low)
        if name_low in _BOSS_NPC_NAMES or in_profile:
            boss_present = True
        always_aggro = (
            interacting
            or name_low in _ALWAYS_AGGRESSIVE_NPC_NAMES
            or name_low in _BOSS_NPC_NAMES
            or (in_profile and bool(profile and profile.always_aggressive))
        )
        if (
            overworld
            and not always_aggro
            and isinstance(player_combat_level, int)
            and isinstance(npc.get("combat_level"), int)
            and player_combat_level > 2 * int(npc["combat_level"]) + 1
        ):
            continue
        if not _is_hostile_npc(
            npc,
            min_combat_level=min_combat_level,
            player_tile=player_tile,
            player_combat_level=player_combat_level if overworld else None,
            player_name=player_name,
            encounter_profile=profile,
        ):
            continue
        dist = npc.get("distance")
        if not isinstance(dist, int):
            nt = npc.get("tile")
            if px is not None and py is not None and isinstance(nt, (list, tuple)) and len(nt) >= 2:
                if pp is not None and len(nt) >= 3 and int(nt[2]) != pp:
                    continue
                dist = max(abs(int(nt[0]) - px), abs(int(nt[1]) - py))
            else:
                continue
        if best_dist is None or dist < best_dist:
            best_dist = dist
            best_name = name or "NPC"

    if best_dist is None:
        return 999, None, boss_present
    return best_dist, best_name, boss_present


def is_protect_style_active(prayer_state: Optional[Mapping[str, Any]], style: str) -> bool:
    """Return True if the specified protection prayer ('melee'|'missiles'|'magic') is active."""
    if not isinstance(prayer_state, Mapping):
        return False
    token = str(style or "").strip().lower()
    if token in ("range", "ranged"):
        token = "missiles"
    elif token == "mage":
        token = "magic"
    if token not in ("melee", "missiles", "magic"):
        return False
    for name in (prayer_state.get("active_prayers") or []):
        low = str(name).lower().replace("_", " ")
        if "protect" in low and token in low:
            return True
    for entry in (prayer_state.get("prayers") or []):
        if isinstance(entry, Mapping) and entry.get("active"):
            low = str(entry.get("name") or "").lower().replace("_", " ")
            if "protect" in low and token in low:
                return True
    return False


def find_prayer_widget_box(prayer_state: Optional[Mapping[str, Any]], style: str) -> Optional[List[int]]:
    """Return widget group 541 hitbox for Protect from Melee/Missiles/Magic from `/v1/prayer`."""
    if not isinstance(prayer_state, Mapping):
        return None
    token = str(style or "").strip().lower()
    if token in ("range", "ranged"):
        token = "missiles"
    elif token == "mage":
        token = "magic"
    for entry in (prayer_state.get("prayers") or []):
        if not isinstance(entry, Mapping):
            continue
        low = str(entry.get("name") or "").lower().replace("_", " ")
        if "protect" in low and token in low:
            box = _valid_box(entry.get("box") or entry.get("slot_box"))
            if box is not None:
                return box
    return None


def _prayer_tab_box(snap: Mapping[str, Any], prayer_state: Optional[Mapping[str, Any]]) -> List[int]:
    if isinstance(prayer_state, Mapping):
        box = _valid_box(prayer_state.get("prayer_tab_box"))
        if box is not None:
            return box
    widgets = snap.get("widgets") if isinstance(snap.get("widgets"), Mapping) else {}
    wtabs = widgets.get("tabs") if isinstance(widgets.get("tabs"), Mapping) else {}
    box = _valid_box(wtabs.get("prayer"))
    if box is not None:
        return box
    tabs = snap.get("tabs") if isinstance(snap.get("tabs"), Mapping) else {}
    box = _valid_box(tabs.get("prayer"))
    if box is not None:
        return box
    return list(DEFAULT_PRAYER_TAB_BOX)


def _norm_boss_name(raw: Any) -> str:
    return " ".join(str(raw or "").strip().lower().replace("-", " ").replace("_", " ").split())


def detect_active_boss(
    attackers: Sequence[Mapping[str, Any]],
    nearby_npcs: Optional[Sequence[Mapping[str, Any]]],
    player_tile: Optional[Sequence[int]],
) -> Tuple[Optional[str], Optional[Dict[str, Any]], Optional[int]]:
    """Return `(boss_name, profile, edge_distance)` for an attacking or close-by known boss."""
    for atk in attackers or ():
        if not isinstance(atk, Mapping):
            continue
        low = _norm_boss_name(atk.get("name"))
        if low in _BOSS_PROFILES:
            prof = _BOSS_PROFILES[low]
            size = int(atk.get("size") or prof.get("npc_size", 1))
            return low, prof, _npc_chebyshev_dist(atk, player_tile, npc_size=size)
    best: Tuple[Optional[str], Optional[Dict[str, Any]], Optional[int]] = (None, None, None)
    for npc in nearby_npcs or ():
        if not isinstance(npc, Mapping):
            continue
        low = _norm_boss_name(npc.get("name"))
        if low not in _BOSS_PROFILES:
            continue
        prof = _BOSS_PROFILES[low]
        size = int(npc.get("size") or prof.get("npc_size", 1))
        dist = _npc_chebyshev_dist(npc, player_tile, npc_size=size)
        if dist is not None and dist > 14:
            continue
        if best[1] is None or (dist is not None and (best[2] is None or dist < best[2])):
            best = (low, prof, dist)
    return best


def is_protect_melee_active(prayer_state: Optional[Mapping[str, Any]]) -> bool:
    return is_protect_style_active(prayer_state, "melee")


def is_any_protect_active(prayer_state: Optional[Mapping[str, Any]]) -> bool:
    if not isinstance(prayer_state, Mapping):
        return False
    if prayer_state.get("quick_prayer_active"):
        return True
    for name in (prayer_state.get("active_prayers") or []):
        if "protect" in str(name).lower():
            return True
    for entry in (prayer_state.get("prayers") or []):
        if isinstance(entry, Mapping) and entry.get("active"):
            if "protect" in str(entry.get("name") or "").lower():
                return True
    return False


def _finite_int(value: Any) -> Optional[int]:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            return None
        return int(value)
    return None


POH_SANCTUARY_MAX_STALE_MS = 600


def _is_fresh_for_poh(snap: Mapping[str, Any], expected_tick: Optional[int] = None) -> bool:
    """Overflow-safe, never-raising freshness gate for POH sanctuary suppression."""
    if not isinstance(snap, Mapping):
        return False
    if snap.get("logged_in") is not True:
        return False
    tick = snap.get("tick")
    if isinstance(tick, bool) or not isinstance(tick, int):
        return False
    if expected_tick is not None:
        if isinstance(expected_tick, bool) or not isinstance(expected_tick, int) or tick != expected_tick:
            return False
    stale_ms = snap.get("stale_ms")
    if isinstance(stale_ms, bool):
        return False
    if isinstance(stale_ms, int):
        return 0 <= stale_ms <= POH_SANCTUARY_MAX_STALE_MS
    if isinstance(stale_ms, float):
        return math.isfinite(stale_ms) and 0.0 <= stale_ms <= float(POH_SANCTUARY_MAX_STALE_MS)
    return False


def _is_no_hostile_dist(d: Any) -> bool:
    """True iff nearest hostile distance is absent or finite >= 999 (overflow-safe)."""
    if d is None:
        return True
    if isinstance(d, bool):
        return False
    if isinstance(d, int):
        return d >= 999
    if isinstance(d, float):
        return math.isfinite(d) and d >= 999.0
    return False


def _coerce_present(mapping: Any, key: str, current: Any) -> tuple[Any, bool]:
    """Coerce a present vital to int. Missing or null stays as the fallback."""
    if not isinstance(mapping, Mapping) or key not in mapping or mapping.get(key) is None:
        return current, False
    parsed = _finite_int(mapping.get(key))
    if parsed is None:
        return None, True
    return parsed, False


def _snapshot_stale_ms(snap: Mapping[str, Any], now_wall_ms: Optional[int] = None) -> Optional[int]:
    if "stale_ms" in snap and snap.get("stale_ms") is not None:
        parsed = _finite_int(snap.get("stale_ms"))
        return MAX_STALE_MS + 1 if parsed is None else parsed
    ts_ms = snap.get("ts_ms")
    if isinstance(ts_ms, (int, float)) and not isinstance(ts_ms, bool):
        parsed_ts = _finite_int(ts_ms)
        if parsed_ts is None:
            return MAX_STALE_MS + 1
        now_ms = int(time.time_ns() // 1_000_000) if now_wall_ms is None else int(now_wall_ms)
        return now_ms - parsed_ts
    return None


def _safety_skip_reason(snap: Mapping[str, Any], *, now_wall_ms: Optional[int] = None) -> Optional[str]:
    if not snap.get("logged_in"):
        return "not_logged_in"
    stale_ms = _snapshot_stale_ms(snap, now_wall_ms=now_wall_ms)
    if stale_ms is not None and (stale_ms < 0 or stale_ms > MAX_STALE_MS):
        if abs(stale_ms) > 1_000_000_000:
            return "stale_snapshot_overflow"
        return f"stale_snapshot_{stale_ms}ms"
    if isinstance(snap.get("bank"), Mapping) and snap["bank"].get("open"):
        return "bank_open"
    if isinstance(snap.get("ge"), Mapping) and snap["ge"].get("open"):
        return "ge_open"
    modals = snap.get("ui_modals") if isinstance(snap.get("ui_modals"), Mapping) else {}
    if modals.get("bank_open"):
        return "bank_open"
    if modals.get("ge_open"):
        return "ge_open"
    return None


def _inventory_tab_box(snap: Mapping[str, Any]) -> List[int]:
    widgets = snap.get("widgets") if isinstance(snap.get("widgets"), Mapping) else {}
    wtabs = widgets.get("tabs") if isinstance(widgets.get("tabs"), Mapping) else {}
    box = _valid_box(wtabs.get("inventory"))
    if box is not None:
        return box
    tabs = snap.get("tabs") if isinstance(snap.get("tabs"), Mapping) else {}
    box = _valid_box(tabs.get("inventory"))
    if box is not None:
        return box
    return list(DEFAULT_INVENTORY_TAB_BOX)


_PICKPOCKET_CHAT_TOKENS = (
    "pick the ",
    "pocket",
    "you've been stunned",
    "cor blimey",
    "what do you think you're doing",
)


def _is_pickpocket_stun_only(
    snap: Mapping[str, Any],
    attackers: Sequence[Mapping[str, Any]],
    nearby_npcs: Optional[Sequence[Mapping[str, Any]]],
    current_tick: Optional[int],
) -> bool:
    """Return True when recent chat & attackers reflect only a pickpocket fail stun.

    Protect from Melee gives 0% mitigation against pickpocket fail stuns and wastes
    prayer points; eating food still runs normally on `hp <= eff_hp_floor`.
    """
    recent_chat = snap.get("recent_chat")
    if not isinstance(recent_chat, Sequence) or isinstance(recent_chat, (str, bytes)):
        return False
    saw_pickpocket_chat = False
    for msg in recent_chat:
        if not isinstance(msg, Mapping):
            continue
        txt = str(msg.get("text") or "").strip().lower()
        if not txt or not any(tok in txt for tok in _PICKPOCKET_CHAT_TOKENS):
            continue
        mtick = _finite_int(msg.get("tick"))
        if current_tick is not None and mtick is not None and (current_tick - mtick) > 15:
            continue
        saw_pickpocket_chat = True
        break
    if not saw_pickpocket_chat:
        return False

    pickpocket_npc_names = set()
    pickpocket_npc_indices = set()
    for npc in nearby_npcs or ():
        if not isinstance(npc, Mapping):
            continue
        acts = [str(a).strip().lower() for a in (npc.get("actions") or ()) if a]
        if "pickpocket" in acts:
            nm = str(npc.get("name") or "").strip().lower()
            if nm:
                pickpocket_npc_names.add(nm)
            idx = _finite_int(npc.get("index"))
            if idx is not None:
                pickpocket_npc_indices.add(idx)

    for atk in attackers or ():
        if not isinstance(atk, Mapping):
            continue
        nm = str(atk.get("name") or "").strip().lower()
        if _norm_boss_name(nm) in _BOSS_NPC_NAMES:
            return False
        idx = _finite_int(atk.get("index"))
        if nm in _NON_AGGRESSIVE_NPC_NAMES or nm in pickpocket_npc_names or (idx is not None and idx in pickpocket_npc_indices):
            continue
        return False
    return True


def evaluate_guard_action(
    snap: Mapping[str, Any],
    prayer_state: Optional[Mapping[str, Any]] = None,
    *,
    hp_floor: int = DEFAULT_HP_FLOOR,
    pray_floor: int = DEFAULT_PRAY_FLOOR,
    always_drink_when_active: bool = False,
    emergency_tele_pray: int = DEFAULT_EMERGENCY_TELE_PRAY,
    quick_prayer_varbit: Optional[int] = None,
    require_varbit_4102: bool = False,
    nearby_npcs: Optional[Sequence[Mapping[str, Any]]] = None,
    safe_ticks: int = 0,
    auto_quick_prayer: bool = True,
    overworld_auto_off: bool = True,
    drink_when_armed: bool = QP_DRINK_WHEN_ARMED,
    boss_room: bool = False,
    prox_arm_radius: int = QP_PROX_ARM_RADIUS,
    prox_hysteresis: int = QP_PROX_HYSTERESIS,
    disarm_safe_ticks: int = QP_DISARM_SAFE_TICKS,
    min_hostile_level: int = DEFAULT_MIN_HOSTILE_COMBAT_LEVEL,
    now_wall_ms: Optional[int] = None,
    auto_stamina: bool = True,
    stamina_cooldown_active: bool = False,
    safespot_ticks: int = 0,
    boss_auto_pray: bool = True,
    dynamic_hp_floor: bool = True,
    combo_eat: bool = True,
    emergency_tele_low_hp: bool = True,
    idle_input_s: Optional[float] = None,
    keepalive_idle_s: float = DEFAULT_KEEPALIVE_IDLE_S,
    keepalive_key: str = "left",
    encounter_profile: Optional[Any] = None,
    prev_boss_prayer: Optional[str] = None,
    dist_boundary_ticks: int = 0,
    raw_desired_attacker_pray: Optional[str] = None,
    settled_attacker_pray: Optional[str] = None,
    guard_owned_overhead: Optional[str] = None,
    pending_guard_overheads: Optional[Mapping[str, Mapping[str, Any]]] = None,
    pending_guard_disable: Optional[Mapping[str, Any]] = None,
    tele_latched: bool = False,
    last_eat_tick: Optional[int] = None,
    last_eat_ms: Optional[float] = None,
    now_mono_ms: Optional[float] = None,
    expected_tick: Optional[int] = None,
) -> Dict[str, Any]:
    """Evaluate Priority 0 (Panic Tele) -> 1 (Eat/Combo + Boss Auto-Pray) -> 2 (Drink Pray) -> 3 (Arm QP/Stamina) -> 4 (Auto-OFF)."""
    skip_reason = _safety_skip_reason(snap, now_wall_ms=now_wall_ms)
    player = snap.get("player") if isinstance(snap.get("player"), Mapping) else {}
    combat = snap.get("combat") if isinstance(snap.get("combat"), Mapping) else {}
    inv = snap.get("inventory") if isinstance(snap.get("inventory"), list) else []

    hp = player.get("hp")
    max_hp = player.get("max_hp")
    prayer = player.get("prayer")
    max_prayer = player.get("max_prayer")
    if prayer is None and isinstance(prayer_state, Mapping):
        prayer = prayer_state.get("prayer_points")
    if max_prayer is None and isinstance(prayer_state, Mapping):
        max_prayer = prayer_state.get("prayer_max")
    invalid_vital: Optional[str] = None
    hp, hp_bad = _coerce_present(player, "hp", hp)
    max_hp, max_hp_bad = _coerce_present(player, "max_hp", max_hp)
    prayer, prayer_bad = _coerce_present(player, "prayer", prayer)
    max_prayer, max_prayer_bad = _coerce_present(player, "max_prayer", max_prayer)
    for bad, name in (
        (hp_bad, "invalid_hp"),
        (max_hp_bad, "invalid_max_hp"),
        (prayer_bad, "invalid_prayer"),
        (max_prayer_bad, "invalid_max_prayer"),
    ):
        if bad and invalid_vital is None:
            invalid_vital = name

    tile = _player_tile_tuple(player)
    player_name = str(player.get("name") or snap.get("player_name") or "").strip() or None
    profile = _coerce_encounter_profile(encounter_profile)
    raw_attackers = combat.get("attackers") if isinstance(combat.get("attackers"), list) else []
    recent_hit = _recent_hitsplat_within_ticks(combat, snap.get("tick"))
    attackers = [
        a for a in raw_attackers
        if not (isinstance(a, Mapping) and _is_caged_safe_npc(a, player_tile=tile))
    ]
    interacting_threat = bool(
        combat.get("interacting_hostile")
        or player.get("interacting_hostile")
        or any(
            isinstance(n, Mapping)
            and not _is_caged_safe_npc(n, player_tile=tile)
            and _is_npc_interacting_with_player(n, player_name=player_name)
            for n in (nearby_npcs or ())
        )
    )
    caged_only_attackers = bool(raw_attackers) and not attackers and not recent_hit and not interacting_threat
    in_combat = bool(
        (combat.get("in_combat") or player.get("in_combat") or attackers or recent_hit or interacting_threat)
        and not caged_only_attackers
    )
    player_combat_level = player.get(
        "combat_level",
        snap.get("player_combat_level", snap.get("combat_level")),
    )
    if not isinstance(player_combat_level, int):
        player_combat_level = None
    player_y = tile[1] if tile is not None else player.get("y")
    in_dungeon = isinstance(player_y, int) and player_y >= QP_DUNGEON_Y_MIN
    pickpocket_stun_only = (
        not in_dungeon
        and not boss_room
        and _is_pickpocket_stun_only(snap, attackers, nearby_npcs, _finite_int(snap.get("tick")))
    )
    if pickpocket_stun_only:
        in_combat = False

    nearest_hostile_dist, nearest_hostile_name, boss_nearby = nearest_hostile_npc_info(
        nearby_npcs,
        tile,
        min_combat_level=min_hostile_level,
        overworld=not in_dungeon and not in_combat and not boss_room,
        player_combat_level=player_combat_level,
        player_name=player_name,
        encounter_profile=profile,
    )
    boss_attacker = any(
        isinstance(a, Mapping)
        and (
            _norm_boss_name(a.get("name")) in _BOSS_NPC_NAMES
            or (profile is not None and profile.matches_npc(str(a.get("name") or "")))
        )
        for a in attackers
    )
    active_boss_name, active_boss, active_boss_dist = detect_active_boss(attackers, nearby_npcs, tile)
    if active_boss is None and profile is not None:
        for cand in list(attackers) + list(nearby_npcs or ()):
            if isinstance(cand, Mapping) and profile.matches_npc(str(cand.get("name") or "")):
                dist = _npc_chebyshev_dist(cand, tile, npc_size=profile.npc_size)
                if dist is None or dist <= 14:
                    active_boss_name = _norm_boss_name(cand.get("name") or profile.name)
                    active_boss = profile.to_boss_dict()
                    active_boss_dist = dist
                    break
    in_boss_room = bool(boss_room or boss_nearby or boss_attacker or active_boss is not None)
    sticky_zone = in_dungeon or in_boss_room
    raw_in_combat = in_combat
    poh_sanctuary = (
        _is_fresh_for_poh(snap, expected_tick)
        and (snap.get("safe_poh") is True)
        and not raw_in_combat
        and not attackers
        and _is_no_hostile_dist(nearest_hostile_dist)
    )

    prayer_valid = _prayer_state_valid(prayer_state)
    protect_melee = is_protect_melee_active(prayer_state)
    protect_any = is_any_protect_active(prayer_state)
    quick_prayer_active = bool((prayer_state or {}).get("quick_prayer_active"))
    quick_orb_box = _valid_box((prayer_state or {}).get("quick_prayer_orb_box"))
    prayer_orb_click_box = _prayer_orb_click_box(quick_orb_box) if quick_orb_box is not None else None
    nearby_ranged_or_magic = _has_nearby_ranged_or_magic_hostile(nearby_npcs, tile, max_dist=12)

    # Compute raw_desired_attacker_pray if caller didn't pre-compute it.
    eff_raw_attacker_pray = (
        raw_desired_attacker_pray
        if raw_desired_attacker_pray is not None
        else _infer_raw_attacker_prayer(attackers, tile)
    )
    eff_settled_attacker_pray = (
        settled_attacker_pray
        if settled_attacker_pray is not None
        else (eff_raw_attacker_pray if not protect_any else _current_active_overhead(prayer_state))
    )

    # Confirmed overworld stationary melee-safespot hold (Charter v6.11 + v12):
    # Strictly disabled for bosses, non-melee overheads, ranged/magic/unknown attackers,
    # malformed attacker records, or nearby ranged/magic hostiles within 12 tiles.
    prayer_drop_forbidden = bool(
        in_boss_room
        or active_boss is not None
        or (
            profile is not None
            and (
                not profile.allow_prayer_drop
                or profile.remote_prayer is not None
                or profile.prayer != "melee"
            )
        )
    )
    safespot_hold = _compute_safespot_hold(
        in_dungeon=in_dungeon,
        prayer_drop_forbidden=prayer_drop_forbidden,
        safespot_ticks=safespot_ticks,
        recent_hit=recent_hit,
        hp=hp,
        max_hp=max_hp,
        protect_any=protect_any,
        protect_melee=protect_melee,
        raw_attackers=attackers,
        nearby_npcs=nearby_npcs,
        player_tile=tile,
        nearest_hostile_dist=nearest_hostile_dist,
    )
    if safespot_hold:
        in_combat = False

    prox_armed = nearest_hostile_dist is not None and nearest_hostile_dist <= int(prox_arm_radius) and not safespot_hold
    safe_radius = int(prox_arm_radius) + max(0, int(prox_hysteresis))
    prox_safe = (nearest_hostile_dist is not None and nearest_hostile_dist > safe_radius) or safespot_hold

    # Varbit 4102 guard (fail-closed when require_varbit_4102=True or when varbit == 0).
    if quick_prayer_varbit is not None:
        qp_configured: Optional[bool] = int(quick_prayer_varbit) != 0
    elif require_varbit_4102:
        qp_configured = False
    else:
        qp_configured = None
    qp_unconfigured = qp_configured is False

    food = find_food_item(inv)
    karambwan = find_karambwan_item(inv)
    potion = find_prayer_potion(inv)
    stamina_potion = find_stamina_potion(inv)
    prayer_doses = count_prayer_doses(inv)
    prayer_secs = estimate_prayer_seconds_left(prayer)
    tele_item = find_emergency_tele_item(inv)
    active_tab = snap.get("active_tab")
    inv_open = (active_tab == INVENTORY_TAB_ID) or (active_tab is None)
    inv_tab_box = None if inv_open else _inventory_tab_box(snap)

    desired_boss_pray: Optional[str] = None
    if active_boss is not None:
        melee_pray = str(active_boss["prayer"])
        remote_pray = str(active_boss["remote_prayer"]) if active_boss.get("remote_prayer") else None
        if remote_pray and active_boss_dist is not None and active_boss_dist >= 2:
            # Charter v6.11: 2-tick hysteresis applies ONLY to exact dist==2 position-jitter
            # melee->remote switching when melee is ALREADY active (never delaying dist<=1
            # melee protection, initial entry arming, or confirmed attack-style changes).
            hyst = int(active_boss.get("dist_boundary_hysteresis_ticks") or 0)
            if (
                hyst > 0
                and active_boss_dist == 2
                and prev_boss_prayer == melee_pray
                and is_protect_style_active(prayer_state, melee_pray)
                and int(dist_boundary_ticks) < hyst
            ):
                desired_boss_pray = melee_pray
            else:
                desired_boss_pray = remote_pray
        else:
            desired_boss_pray = melee_pray
    eff_pray_floor = int(pray_floor)
    if active_boss is not None and isinstance(active_boss.get("pray_floor"), int):
        eff_pray_floor = min(eff_pray_floor, int(active_boss["pray_floor"]))
    base_hp_floor = (
        max(4, min(int(hp_floor), int(max_hp) - 2))
        if isinstance(max_hp, int) and max_hp > 0
        else int(hp_floor)
    )
    eff_hp_floor = base_hp_floor
    if dynamic_hp_floor and isinstance(max_hp, int) and max_hp > 0:
        if active_boss is not None:
            desired_active = bool(desired_boss_pray and is_protect_style_active(prayer_state, desired_boss_pray))
            boss_max_hit = int(active_boss.get("max_hit", 0))
            boss_chip = int(active_boss.get("chip_max", 0))
            burst_floor = boss_chip + (boss_max_hit if not desired_active else max(0, boss_max_hit // 4)) + 4
            if boss_chip > 0:
                burst_floor = max(burst_floor, boss_chip + 6)
            eff_hp_floor = min(max(base_hp_floor, burst_floor), max(4, int(max_hp) - 3))
        elif in_combat and any(
            isinstance(a, Mapping)
            and isinstance(a.get("combat_level"), int)
            and int(a["combat_level"]) >= 70
            for a in attackers
        ):
            # Generic burst-safe floor for unlisted high-level quest/slayer bosses (e.g. lvl 70+):
            # prevents 1-shot deaths through flat hp_floor=9 when taking unmitigated off-style hits.
            high_lvl_floor = min(20, max(14, int(round(max_hp * 0.55))))
            eff_hp_floor = min(max(base_hp_floor, high_lvl_floor), max(4, int(max_hp) - 3))

    # Pareto F4: skip proximity pre-arm ONLY when 0 doses & prayer <= 8 & !in_combat
    # (preserves emergency reserve without increasing 0-dose grave-run death risk at pray > 8).
    zero_dose_reserve_skip = (
        prayer_doses == 0
        and isinstance(prayer, int)
        and prayer <= QP_ZERO_DOSE_RESERVE_PRAY
        and not in_combat
    )
    bank_open = bool(
        (isinstance(snap.get("bank"), Mapping) and snap["bank"].get("open"))
        or (isinstance(snap.get("ui_modals"), Mapping) and snap["ui_modals"].get("bank_open"))
    )
    prox_armed = (
        nearest_hostile_dist is not None
        and nearest_hostile_dist <= int(prox_arm_radius)
        and not safespot_hold
        and not zero_dose_reserve_skip
        and not (bank_open and not in_combat)
    )

    # Gate vitals/advisory alerts on a real logged-in character: logged-out
    # shells report hp=0/max_hp=0/prayer=0, which must never emit LOW_HP /
    # LOW_PRAYER false alerts. Missing telemetry fails closed the same way.
    vitals_gated = bool(snap.get("logged_in")) and isinstance(max_hp, int) and max_hp > 0
    alerts: List[str] = []
    if vitals_gated:
        if prayer_doses == 0 and isinstance(prayer, int) and prayer <= eff_pray_floor and (in_combat or sticky_zone or protect_any):
            alerts.append("CRITICAL_0_DOSES_PRAYER_LOW")
        if qp_unconfigured and (in_combat or prox_armed):
            alerts.append("QUICK_PRAYERS_UNCONFIGURED")
    advisory_alert: Optional[str] = " | ".join(alerts) if alerts else None

    vitals_summary = (extract_vitals_alert(snap) if vitals_gated else None) or {
        "hp": hp,
        "max_hp": max_hp,
        "prayer": prayer,
        "max_prayer": max_prayer,
        "in_combat": in_combat,
        "attackers": [],
        "alert": None,
    }
    base: Dict[str, Any] = {
        "tick": snap.get("tick"),
        "vitals": vitals_summary,
        "in_dungeon": in_dungeon,
        "in_boss_room": in_boss_room,
        "sticky_zone": sticky_zone,
        "safe_poh": poh_sanctuary,
        "nearest_hostile_dist": nearest_hostile_dist,
        "nearest_hostile_name": nearest_hostile_name,
        "prox_armed": prox_armed,
        "safespot_hold": safespot_hold,
        "pickpocket_stun_suppressed": pickpocket_stun_only,
        "safespot_ticks": int(safespot_ticks),
        "safe_ticks": int(safe_ticks),
        "quick_prayer_varbit_4102": quick_prayer_varbit,
        "quick_prayers_configured": qp_configured,
        "quick_prayers_unconfigured": qp_unconfigured,
        "prayer_doses_remaining": prayer_doses,
        "prayer_seconds_left": prayer_secs,
        "advisory_alert": advisory_alert,
        "protect_melee_active": protect_melee,
        "protect_any_active": protect_any,
        "quick_prayer_active": quick_prayer_active,
        "active_boss": active_boss_name,
        "desired_boss_prayer": desired_boss_pray,
        "effective_hp_floor": eff_hp_floor,
        "effective_pray_floor": eff_pray_floor,
        "inventory_open": inv_open,
        "food_box": food["slot_box"] if food else None,
        "food_name": food["name"] if food else None,
        "potion_box": potion["slot_box"] if potion else None,
        "potion_name": potion["name"] if potion else None,
        "stamina_potion_name": stamina_potion["name"] if stamina_potion else None,
        "emergency_tele_name": tele_item["name"] if tele_item else None,
        "quick_prayer_orb_box": quick_orb_box,
    }
    if skip_reason is None and invalid_vital is not None:
        skip_reason = invalid_vital
    if skip_reason is not None:
        return {**base, "action": "skip", "reason": skip_reason}

    # Charter v12: Stateless confirmed-death early return (covers ALL actuator actions).
    # Missing telemetry (hp is None or logged_in not True) falls through normally.
    if (
        snap.get("logged_in") is True
        and isinstance(max_hp, int)
        and max_hp > 0
        and isinstance(hp, int)
        and hp <= 0
    ):
        return {**base, "action": "none", "reason": "player_dead"}

    def _style_pending_active(style: Optional[str]) -> bool:
        if not style or not isinstance(pending_guard_overheads, Mapping):
            return False
        meta = pending_guard_overheads.get(style)
        if not isinstance(meta, Mapping):
            return False
        exp = meta.get("expires_ms")
        if now_mono_ms is not None and isinstance(exp, (int, float)):
            return float(now_mono_ms) <= float(exp)
        return True

    def _disable_pending_active(style: Optional[str]) -> bool:
        if not style or not isinstance(pending_guard_disable, Mapping):
            return False
        if pending_guard_disable.get("style") != style:
            return False
        exp = pending_guard_disable.get("expires_ms")
        if now_mono_ms is not None and isinstance(exp, (int, float)):
            return float(now_mono_ms) <= float(exp)
        return True

    # Priority 0: Emergency 1-click teleport (0 prayer doses + low pray, OR Branch A no-food,
    # OR Charter v12 Branch B1/B2 imminent-lethality burst override WITH food, unified tele_latch).
    snap_tick_int = snap.get("tick") if isinstance(snap.get("tick"), int) else None
    raw_wrong_overhead = bool(
        eff_raw_attacker_pray is not None
        and prayer_valid
        and not is_protect_style_active(prayer_state, eff_raw_attacker_pray)
    )
    crit_multi_hp = max(8, int(max_hp * 0.22)) if isinstance(max_hp, int) and max_hp > 0 else 8
    crit_ranged_hp = max(10, int(max_hp * 0.28)) if isinstance(max_hp, int) and max_hp > 0 else 10
    post_eat_still_critical = bool(
        isinstance(hp, int)
        and hp > 0
        and hp <= crit_multi_hp
        and (
            (snap_tick_int is not None and isinstance(last_eat_tick, int) and 1 <= (snap_tick_int - last_eat_tick) <= 4)
            or (now_mono_ms is not None and isinstance(last_eat_ms, (int, float)) and 600.0 <= (float(now_mono_ms) - float(last_eat_ms)) <= 2400.0)
        )
    )
    panic_pray = (
        not tele_latched
        and int(emergency_tele_pray) > 0
        and prayer_doses == 0
        and isinstance(prayer, int)
        and prayer <= int(emergency_tele_pray)
        and (raw_in_combat or in_boss_room or (sticky_zone and not poh_sanctuary))
    )
    panic_low_hp_branch_a = (
        not tele_latched
        and bool(emergency_tele_low_hp)
        and not has_food_item(inv)
        and isinstance(hp, int)
        and hp > 0
        and hp <= eff_hp_floor
        and (raw_in_combat or in_boss_room)
    )
    panic_burst_b1 = (
        not tele_latched
        and bool(emergency_tele_low_hp)
        and raw_in_combat
        and isinstance(hp, int)
        and hp > 0
        and len(attackers) >= 2
        and hp <= crit_multi_hp
        and (raw_wrong_overhead or post_eat_still_critical)
    )
    panic_burst_b2 = (
        not tele_latched
        and bool(emergency_tele_low_hp)
        and raw_in_combat
        and isinstance(hp, int)
        and hp > 0
        and eff_raw_attacker_pray in ("missiles", "magic")
        and raw_wrong_overhead
        and (not _style_pending_active(eff_raw_attacker_pray) or hp <= 5)
        and hp <= crit_ranged_hp
    )
    panic_low_hp = panic_low_hp_branch_a or panic_burst_b1 or panic_burst_b2
    if panic_pray or panic_low_hp:
        if panic_pray:
            panic_reason = f"emergency_tele_pray_{prayer}_le_{int(emergency_tele_pray)}_0_doses"
        elif panic_low_hp_branch_a:
            panic_reason = f"emergency_tele_no_food_hp_{hp}_le_{eff_hp_floor}"
        elif panic_burst_b2:
            panic_reason = f"emergency_tele_wrong_overhead_{eff_raw_attacker_pray}_hp_{hp}_le_{crit_ranged_hp}"
        else:
            panic_reason = f"emergency_tele_multi_burst_hp_{hp}_le_{crit_multi_hp}"
        if tele_item is not None:
            steps: List[Dict[str, Any]] = []
            if not inv_open and inv_tab_box is not None:
                steps.append({"action": "click_box", "box": inv_tab_box})
            steps.append({"action": "click_box", "box": tele_item["slot_box"]})
            return {
                **base,
                "action": "emergency_teleport",
                "priority": 0,
                "reason": panic_reason,
                "target_item": tele_item,
                "target_box": tele_item["slot_box"],
                "would_open_inventory_tab": not inv_open and inv_tab_box is not None,
                "steps": steps,
            }
        if not inv_open and inv_tab_box is not None and has_emergency_tele_item(inv):
            return {
                **base,
                "action": "open_inventory_tab",
                "priority": 0,
                "reason": f"open_inv_for_{panic_reason}",
                "target_box": inv_tab_box,
                "would_open_inventory_tab": True,
                "steps": [{"action": "click_box", "box": inv_tab_box}],
            }

    dialogue_open = bool(
        (isinstance(snap.get("dialogue"), Mapping) and snap["dialogue"].get("open"))
        or (isinstance(snap.get("ui_modals"), Mapping) and snap["ui_modals"].get("dialogue_open"))
        or snap.get("_dialogue_recent")
    )
    has_attackers = bool((base.get("vitals") or {}).get("attackers"))
    dialogue_hold = dialogue_open and not has_attackers

    # Priority 1a (Pre-Eat Boss Prayer Switch when NOT in 1-shot danger):
    # If fighting a known boss with the WRONG overhead active and HP > max_hit + 2 (e.g. HP 27..31/36
    # vs Dagannoth Mother max_hit 16), switching protection prayer in 1 tick MUST beat eating food!
    # Otherwise dynamic_hp_floor (32/36) causes 6-8 ticks of Karambwan spam under the wrong prayer.
    boss_engaged = active_boss is not None and (
        in_combat or boss_attacker or (active_boss_dist is not None and active_boss_dist <= 12)
    )
    boss_max_hit = int((active_boss or {}).get("max_hit", 0)) if active_boss is not None else 0
    boss_needs_prayer_switch = (
        boss_auto_pray
        and prayer_valid
        and boss_engaged
        and desired_boss_pray is not None
        and not _style_pending_active(desired_boss_pray)
        and not dialogue_hold
        and isinstance(prayer, int)
        and prayer > 0
        and not is_protect_style_active(prayer_state, desired_boss_pray)
    )
    safe_to_pray_before_eat = (
        boss_needs_prayer_switch
        and isinstance(hp, int)
        and boss_max_hit > 0
        and hp > (boss_max_hit + 2)
    )

    def _boss_prayer_switch_decision() -> Optional[Dict[str, Any]]:
        assert desired_boss_pray is not None
        qp_covers_melee = (
            desired_boss_pray == "melee"
            and not protect_any
            and qp_configured is not False
            and not quick_prayer_active
            and quick_orb_box is not None
            and (quick_prayer_varbit is None or (int(quick_prayer_varbit) & QP_PROTECT_MELEE_BIT) != 0)
        )
        if qp_covers_melee:
            return None
        prayer_tab_open = bool((prayer_state or {}).get("prayer_tab_open")) or (active_tab == PRAYER_TAB_ID)
        prayer_box = find_prayer_widget_box(prayer_state, desired_boss_pray)
        prayer_tab_box = _prayer_tab_box(snap, prayer_state)
        if prayer_box is not None:
            steps = []
            if not prayer_tab_open and prayer_tab_box is not None:
                steps.append({"action": "click_box", "box": prayer_tab_box})
            steps.append({"action": "click_box", "box": prayer_box})
            return {
                **base,
                "action": "switch_boss_prayer",
                "priority": 1,
                "reason": f"boss_{active_boss_name}_needs_{desired_boss_pray}",
                "desired_prayer": desired_boss_pray,
                "target_box": prayer_box,
                "would_open_prayer_tab": not prayer_tab_open,
                "steps": steps,
            }
        if not prayer_tab_open and prayer_tab_box is not None:
            return {
                **base,
                "action": "open_prayer_tab",
                "priority": 1,
                "reason": f"open_prayer_tab_for_boss_{active_boss_name}_{desired_boss_pray}",
                "desired_prayer": desired_boss_pray,
                "target_box": prayer_tab_box,
                "would_open_prayer_tab": True,
                "steps": [{"action": "click_box", "box": prayer_tab_box}],
            }
        return None

    if safe_to_pray_before_eat:
        pre_pray = _boss_prayer_switch_decision()
        if pre_pray is not None:
            return pre_pray

    # Priority 1: Eat food (+ same-tick Karambwan combo-eat on bosses or deep burst) when HP <= eff_hp_floor.
    if isinstance(hp, int) and hp <= eff_hp_floor:
        if food is not None:
            steps = []
            if not inv_open and inv_tab_box is not None:
                steps.append({"action": "click_box", "box": inv_tab_box})
            steps.append({"action": "click_box", "box": food["slot_box"]})
            combo_item: Optional[Dict[str, Any]] = None
            if (
                combo_eat
                and karambwan is not None
                and karambwan.get("slot") != food.get("slot")
                and (active_boss is not None or (hp + 16) <= eff_hp_floor)
            ):
                steps.append({"action": "click_box", "box": karambwan["slot_box"]})
                combo_item = karambwan
            res_eat: Dict[str, Any] = {
                **base,
                "action": "eat_food",
                "priority": 1,
                "reason": (
                    f"combo_eat_hp_{hp}_le_{eff_hp_floor}"
                    if combo_item is not None
                    else f"hp_{hp}_le_{eff_hp_floor}"
                ),
                "target_item": food,
                "target_box": food["slot_box"],
                "would_open_inventory_tab": not inv_open and inv_tab_box is not None,
                "steps": steps,
            }
            if combo_item is not None:
                res_eat["combo_item"] = combo_item
            return res_eat
        if not inv_open and inv_tab_box is not None and has_food_item(inv):
            return {
                **base,
                "action": "open_inventory_tab",
                "priority": 1,
                "reason": f"open_inv_for_food_hp_{hp}_le_{eff_hp_floor}",
                "target_box": inv_tab_box,
                "would_open_inventory_tab": True,
                "steps": [{"action": "click_box", "box": inv_tab_box}],
            }

    # Priority 1b: Deterministic Boss-Table Auto-Overhead (<1 tick via /v1/prayer).
    # Fires when fighting or within 12 tiles of a known boss whose optimal overhead
    # (Missiles / Magic / Melee) is not currently active.
    if boss_needs_prayer_switch:
        post_pray = _boss_prayer_switch_decision()
        if post_pray is not None:
            return post_pray

    # Priority 1c (Charter v12): Non-boss style-aware protection for verified ranged/magic attackers
    # (e.g. Monkey Archer -> Protect from Missiles, Dark Wizard -> Protect from Magic).
    def _prayer_widget_switch_decision(target_pray: str, action_name: str, reason_str: str) -> Optional[Dict[str, Any]]:
        prayer_tab_open = bool((prayer_state or {}).get("prayer_tab_open")) or (active_tab == PRAYER_TAB_ID)
        prayer_box = find_prayer_widget_box(prayer_state, target_pray)
        prayer_tab_box = _prayer_tab_box(snap, prayer_state)
        if prayer_box is not None:
            steps = []
            if not prayer_tab_open and prayer_tab_box is not None:
                steps.append({"action": "click_box", "box": prayer_tab_box})
            steps.append({"action": "click_box", "box": prayer_box})
            return {
                **base,
                "action": action_name,
                "priority": 1 if action_name == "switch_attacker_prayer" else 4,
                "reason": reason_str,
                "desired_prayer": target_pray,
                "target_box": prayer_box,
                "would_open_prayer_tab": not prayer_tab_open,
                "steps": steps,
            }
        if not prayer_tab_open and prayer_tab_box is not None:
            return {
                **base,
                "action": "open_prayer_tab",
                "priority": 1 if action_name == "switch_attacker_prayer" else 4,
                "reason": f"open_prayer_tab_for_{reason_str}",
                "desired_prayer": target_pray,
                "target_box": prayer_tab_box,
                "would_open_prayer_tab": True,
                "steps": [{"action": "click_box", "box": prayer_tab_box}],
            }
        return None

    attacker_needs_non_melee_prayer = (
        active_boss is None
        and prayer_valid
        and raw_in_combat
        and not dialogue_hold
        and isinstance(prayer, int)
        and prayer > 0
        and eff_settled_attacker_pray in ("missiles", "magic")
        and not _style_pending_active(eff_settled_attacker_pray)
        and not is_protect_style_active(prayer_state, eff_settled_attacker_pray)
    )
    if attacker_needs_non_melee_prayer:
        assert eff_settled_attacker_pray is not None
        att_pray_dec = _prayer_widget_switch_decision(
            eff_settled_attacker_pray,
            "switch_attacker_prayer",
            f"attacker_needs_{eff_settled_attacker_pray}",
        )
        if att_pray_dec is not None:
            return att_pray_dec

    # Priority 2: Drink lowest-dose Prayer / Super restore potion.
    # T3++ fix: drink whenever in_combat, sticky_zone+armed, proximity-armed, or
    # drink_when_armed=True while prayer is armed on overworld (fixes bleed-to-0 bug!).
    # ALWAYS hold sipping during ANY open dialogue while prayer > 3 (even if attackers
    # is non-empty, e.g. Tourist Trap Mercenary Captain facing player during banter)
    # because drinking a potion cancels OSRS quest dialogues and prayer > 3 still gives
    # 0.00% pray-hit-0 risk in 10k CRN sim (even with an inventory-tab click)!
    prayer_low = isinstance(prayer, int) and prayer <= eff_pray_floor
    should_drink_context = (
        in_combat
        or (protect_any and (sticky_zone or bool(drink_when_armed)))
        or (auto_quick_prayer and prox_armed)
        or bool(always_drink_when_active)
    )
    need_prayer = prayer_low and should_drink_context and not (dialogue_open and isinstance(prayer, int) and prayer > 3)
    if need_prayer:
        if potion is not None:
            steps = []
            if not inv_open and inv_tab_box is not None:
                steps.append({"action": "click_box", "box": inv_tab_box})
            steps.append({"action": "click_box", "box": potion["slot_box"]})
            return {
                **base,
                "action": "drink_prayer",
                "priority": 2,
                "reason": f"prayer_{prayer}_le_{eff_pray_floor}",
                "target_item": potion,
                "target_box": potion["slot_box"],
                "would_open_inventory_tab": not inv_open and inv_tab_box is not None,
                "steps": steps,
            }
        if not inv_open and inv_tab_box is not None and prayer_doses > 0:
            return {
                **base,
                "action": "open_inventory_tab",
                "priority": 2,
                "reason": f"open_inv_for_prayer_{prayer}_le_{eff_pray_floor}_doses_{prayer_doses}",
                "target_box": inv_tab_box,
                "would_open_inventory_tab": True,
                "steps": [{"action": "click_box", "box": inv_tab_box}],
            }

    # Priority 3: Arm Quick-Prayer when in_combat OR hostile NPC <= R=7 on overworld.
    # Suppress phantom in_combat=True from pickpocket stuns or rooftop Agility fall damage
    # ONLY when telemetry confirms attackers==[], nearest_hostile_dist > safe_radius (9),
    # and either:
    #   (a) a pickpocketable NPC is present in nearby_npcs, OR
    #   (b) we are on safe overworld (not dungeon/boss/sticky), nearby_npcs is populated
    #       (proving NPC telemetry is live, keeping empty-entity-list first-tick combat
    #       100% fail-safe), and ZERO hostile NPCs exist anywhere in the loaded scene (>=999).
    nearby_pickpocket_npc = bool(nearby_npcs) and any(
        isinstance(n, Mapping)
        and any(str(a).strip().lower() == "pickpocket" for a in (n.get("actions") or []) if a)
        for n in nearby_npcs
    )
    environmental_fall_only = (
        not in_dungeon
        and not in_boss_room
        and not sticky_zone
        and bool(nearby_npcs)
        and nearest_hostile_dist is not None
        and nearest_hostile_dist >= 999
    )
    phantom_in_combat = (
        in_combat
        and not attackers
        and nearest_hostile_dist is not None
        and nearest_hostile_dist > safe_radius
        and (nearby_pickpocket_npc or environmental_fall_only)
    )
    effective_in_combat = in_combat and not phantom_in_combat
    # Never click the quick-prayer orb while a quest/NPC dialogue is open with no active
    # attackers (clicking the orb cancels dialogues like Tourist Trap's Mercenary Captain),
    # NEVER overwrite an already-active Protect from Missiles / Magic overhead, NEVER arm
    # melee-only Quick-Prayer when ranged/magic protection is required, and require valid prayer_state!
    non_melee_required = (
        eff_settled_attacker_pray in ("missiles", "magic")
        or eff_raw_attacker_pray in ("missiles", "magic")
    )
    want_arm_qp = (
        prayer_valid
        and not dialogue_hold
        and isinstance(prayer, int)
        and prayer > 0
        and not protect_any
        and not quick_prayer_active
        and not non_melee_required
        and (effective_in_combat or (auto_quick_prayer and prox_armed))
    )
    if want_arm_qp:
        if qp_unconfigured:
            return {
                **base,
                "action": "none",
                "reason": "quick_prayers_unconfigured",
                "warning": "quick_prayers_unconfigured",
            }
        if quick_orb_box is not None:
            arm_reason = "in_combat_protect_melee_inactive" if in_combat else f"prox_hostile_{nearest_hostile_dist}_le_{int(prox_arm_radius)}"
            return {
                **base,
                "action": "enable_quick_prayer",
                "priority": 3,
                "reason": arm_reason,
                "target_box": prayer_orb_click_box,
                "would_open_inventory_tab": False,
                "steps": [{"action": "click_box", "box": prayer_orb_click_box}],
            }

    # Pre-open Inventory tab in combat when prayer approaches floor (<= eff_pray_floor + 4)
    # so live slot_box coordinates are already populated before prayer hits eff_pray_floor.
    # Suppress while Magic tab (6) is open so we never yank the tab mid-spellcast above floor;
    # once prayer <= eff_pray_floor (Priority 2) or HP <= eff_hp_floor (Priority 1), survival still opens Inventory immediately.
    if (
        not inv_open
        and active_tab != MAGIC_TAB_ID
        and inv_tab_box is not None
        and in_combat
        and isinstance(prayer, int)
        and prayer <= eff_pray_floor + 4
        and prayer_doses > 0
    ):
        return {
            **base,
            "action": "open_inventory_tab",
            "priority": 3,
            "reason": f"preopen_inv_combat_prayer_{prayer}_le_{eff_pray_floor + 4}",
            "target_box": inv_tab_box,
            "would_open_inventory_tab": True,
            "steps": [{"action": "click_box", "box": inv_tab_box}],
        }

    # Priority 3b: Auto-stamina runs strictly AFTER prayer sipping and overhead arming
    # so kiting a boss with low run energy never delays survival clicks.
    player_run_energy = player.get("run_energy", snap.get("run_energy"))
    try:
        run_energy = float(player_run_energy)
    except (TypeError, ValueError):
        run_energy = 10000.0
    run_threshold = 45.0 if run_energy <= 100.0 else 4500.0
    is_running = bool(player.get("is_running", snap.get("is_running", False)))
    has_destination = (
        player.get("destination") is not None
        or (isinstance(player.get("dest_remaining"), (int, float)) and player["dest_remaining"] > 0)
        or (isinstance(snap.get("dest_remaining"), (int, float)) and snap["dest_remaining"] > 0)
    )
    moving = bool(
        is_running
        or player.get("is_moving")
        or player.get("walking")
        or snap.get("is_moving")
        or has_destination
    )
    idle_ticks = player.get("idle_ticks", snap.get("idle_ticks", 0))
    bank_or_ge_open = (
        (bool((snap.get("bank") or {}).get("open")) if isinstance(snap.get("bank"), Mapping) else False)
        or (bool((snap.get("ge") or {}).get("open")) if isinstance(snap.get("ge"), Mapping) else False)
        or bool(snap.get("at_bank"))
        or bool(snap.get("at_ge"))
    )
    stationary_at_checkpoint = (
        not moving
        and isinstance(idle_ticks, (int, float))
        and idle_ticks > 10
        and bank_or_ge_open
    )
    varbits = snap.get("varbits") if isinstance(snap.get("varbits"), Mapping) else {}
    stamina_varbit_active = bool(
        varbits.get("stamina_active")
        or varbits.get("stamina_buff_active")
        or varbits.get("stamina")
    )
    stamina_active = bool(
        snap.get("stamina_active")
        or snap.get("stamina_buff_active")
        or snap.get("stamina_ticks_remaining", 0)
        or stamina_varbit_active
        or stamina_cooldown_active
    )
    stamina_ready = (
        auto_stamina
        and bool(snap.get("logged_in"))
        and not dialogue_open
        and not snap.get("_dialogue_recent")
        and isinstance(hp, int)
        and hp > 0
        and run_energy <= run_threshold
        and moving
        and not stationary_at_checkpoint
        and not stamina_active
        and stamina_potion is not None
    )
    if stamina_ready:
        steps = []
        if not inv_open and inv_tab_box is not None:
            steps.append({"action": "click_box", "box": inv_tab_box})
        steps.append({"action": "click_box", "box": stamina_potion["slot_box"]})
        scale = "0_100" if run_energy <= 100.0 else "0_10000"
        return {
            **base,
            "action": "drink_stamina",
            "priority": 3,
            "reason": f"action=drink_stamina item={stamina_potion['name']} run_energy={run_energy:g} scale={scale}",
            "target_item": stamina_potion,
            "target_box": stamina_potion["slot_box"],
            "would_open_inventory_tab": not inv_open and inv_tab_box is not None,
            "steps": steps,
        }

    # Priority 4 (T3++ + Charter v12): Overworld Auto-OFF ONLY when !sticky_zone, !in_combat,
    # verified nearest hostile > R+H (9) for N=10 consecutive game ticks, varbit 4102 != 0,
    # valid prayer_state, NOT a non-melee overhead (Protect Missiles/Magic), NOT recent_hit,
    # NOT nearby ranged/magic hostile <= 12, and NOT active non-safespotted attackers.
    non_melee_overhead_active = bool(protect_any and not protect_melee)
    disable_qp_vetoed = bool(
        not prayer_valid
        or non_melee_overhead_active
        or (bool(attackers) and not safespot_hold)
        or recent_hit
        or nearby_ranged_or_magic
    )
    if (
        overworld_auto_off
        and not disable_qp_vetoed
        and not dialogue_hold
        and not sticky_zone
        and not in_combat
        and quick_prayer_active
        and qp_configured is True
        and prox_safe
        and int(safe_ticks) >= int(disarm_safe_ticks)
        and quick_orb_box is not None
    ):
        return {
            **base,
            "action": "disable_quick_prayer",
            "priority": 4,
            "reason": f"overworld_safe_{int(safe_ticks)}t_hostile_gt_{safe_radius}",
            "target_box": prayer_orb_click_box,
            "would_open_inventory_tab": False,
            "steps": [{"action": "click_box", "box": prayer_orb_click_box}],
        }

    # Priority 4a (Charter v12): Clean release of GUARD-OWNED non-melee overhead
    # (Protect Missiles/Magic activated by switch_attacker_prayer or switch_boss_prayer).
    # Manual non-melee overheads (guard_owned_overhead is None) are STRICTLY VETOED!
    if (
        overworld_auto_off
        and prayer_valid
        and guard_owned_overhead in ("missiles", "magic")
        and is_protect_style_active(prayer_state, guard_owned_overhead)
        and not _disable_pending_active(guard_owned_overhead)
        and not dialogue_hold
        and not sticky_zone
        and not attackers
        and not raw_in_combat
        and not recent_hit
        and not nearby_ranged_or_magic
        and prox_safe
        and int(safe_ticks) >= int(disarm_safe_ticks)
    ):
        rel_dec = _prayer_widget_switch_decision(
            guard_owned_overhead,
            "disable_guard_overhead",
            f"guard_owned_{guard_owned_overhead}_safe_{int(safe_ticks)}t",
        )
        if rel_dec is not None:
            return rel_dec

    # Priority 4b: Underground safe auto-OFF (post-boss compaction / empty
    # mines): in_dungeon, not in boss room, !in_combat, nearest hostile
    # verified > 14 tiles for >=10 consecutive safe ticks (~6s), varbit != 0.
    # Instant re-arm is preserved: in_combat or any hostile <= 7 tiles arms
    # via Priority 3 on the next poll (~300ms) and resets safe_ticks.
    dungeon_safe = (
        nearest_hostile_dist is not None
        and nearest_hostile_dist > int(QP_DUNGEON_SAFE_DIST)
    )
    if (
        overworld_auto_off
        and not disable_qp_vetoed
        and not dialogue_hold
        and in_dungeon
        and not in_boss_room
        and not in_combat
        and quick_prayer_active
        and qp_configured is True
        and dungeon_safe
        and int(safe_ticks) >= int(QP_DUNGEON_SAFE_TICKS)
        and quick_orb_box is not None
    ):
        return {
            **base,
            "action": "disable_quick_prayer",
            "priority": 4,
            "reason": f"dungeon_safe_{int(safe_ticks)}t_hostile_gt_{int(QP_DUNGEON_SAFE_DIST)}",
            "target_box": prayer_orb_click_box,
            "would_open_inventory_tab": False,
            "steps": [{"action": "click_box", "box": prayer_orb_click_box}],
        }

    if prayer_low and protect_any and not in_combat and not sticky_zone and not drink_when_armed and not always_drink_when_active:
        return {**base, "action": "none", "reason": "safe_overworld_prayer_drain"}

    # Priority 5 (Lowest): Deterministic AFK keepalive (default 210s / 3.5 min) so AFK
    # Sand Crabs / splashing / skilling never hits OSRS's 5-minute idle-input logout timer.
    # Sends one alternating arrow-key camera nudge (zero combat/skilling interruption) and
    # strictly holds during dialogues, banks, GE, or text input prompts.
    modals = snap.get("ui_modals") if isinstance(snap.get("ui_modals"), Mapping) else {}
    input_prompt_open = bool(modals.get("input_prompt_open") or snap.get("input_prompt"))
    if (
        float(keepalive_idle_s) > 0.0
        and isinstance(idle_input_s, (int, float))
        and float(idle_input_s) >= float(keepalive_idle_s)
        and not dialogue_open
        and not bank_or_ge_open
        and not input_prompt_open
        and isinstance(hp, int)
        and hp > 0
    ):
        key = "right" if str(keepalive_key).strip().lower() == "right" else "left"
        return {
            **base,
            "action": "afk_keepalive",
            "priority": 5,
            "reason": f"afk_keepalive_idle_{int(idle_input_s)}s_ge_{int(keepalive_idle_s)}s",
            "idle_input_s": round(float(idle_input_s), 1),
            "keepalive_key": key,
            "steps": [{"action": "press_key", "key": key}],
        }

    return {**base, "action": "none", "reason": "vitals_ok"}


# --- Contingency shadow (strictly read-only, never dispatches input) -----------
_SHADOW_UNAVAILABLE = {
    "verdict": "SHADOW_UNAVAILABLE",
    "variable": "unknown",
    "severity": 0,
    "ticks_to_lethal": None,
    "nearest_restore": None,
}


def _contingency_shadow_snapshot(
    snap: Mapping[str, Any],
    prayer_state: Optional[Mapping[str, Any]],
    nearby_npcs: Optional[Sequence[Mapping[str, Any]]],
) -> Dict[str, Any]:
    """Translate the nested RPC snapshot into the flat contingency schema.

    Best-effort: only fields with a direct source are set; everything else is
    left for contingency's safe-no-op defaults. Never raises (caller guards).
    """
    player = snap.get("player") if isinstance(snap.get("player"), Mapping) else {}
    combat = snap.get("combat") if isinstance(snap.get("combat"), Mapping) else {}
    inv = snap.get("inventory") if isinstance(snap.get("inventory"), list) else []
    prayer = player.get("prayer")
    if prayer is None and isinstance(prayer_state, Mapping):
        prayer = prayer_state.get("prayer_points")
    max_prayer = player.get("max_prayer")
    if max_prayer is None and isinstance(prayer_state, Mapping):
        max_prayer = prayer_state.get("prayer_max")
    attackers = combat.get("attackers") if isinstance(combat.get("attackers"), list) else []
    in_combat = bool(combat.get("in_combat") or player.get("in_combat") or attackers)
    flat: Dict[str, Any] = {"in_combat": in_combat, "logged_in": snap.get("logged_in")}
    if isinstance(player.get("hp"), int):
        flat["hp"] = player["hp"]
    if isinstance(player.get("max_hp"), int):
        flat["max_hp"] = player["max_hp"]
    if isinstance(prayer, int):
        flat["prayer"] = prayer
    if isinstance(max_prayer, int):
        flat["max_prayer"] = max_prayer
    flat["prayer_doses"] = count_prayer_doses(inv)
    flat["protect_active"] = is_any_protect_active(prayer_state)
    if has_food_item(inv):
        flat["food_count"] = 1
        flat["food_total_heal"] = 20
    return flat


def _contingency_shadow(
    snap: Mapping[str, Any],
    prayer_state: Optional[Mapping[str, Any]],
    nearby_npcs: Optional[Sequence[Mapping[str, Any]]],
) -> Dict[str, Any]:
    """Evaluate contingencies read-only; return the compact shadow dict.

    Fail-safe: any error yields _SHADOW_UNAVAILABLE. Never raises, never
    dispatches clicks, never influences the guard decision -- the caller only
    records the compact primary verdict on the poll dict.
    """
    contingency_snap = _contingency_shadow_snapshot(snap, prayer_state, nearby_npcs)
    result = contingency.evaluate_contingencies(contingency_snap, nearby_npcs=nearby_npcs)
    primary = (result or {}).get("primary") if isinstance(result, Mapping) else None
    if not isinstance(primary, Mapping):
        return dict(_SHADOW_UNAVAILABLE)
    return {
        "verdict": primary.get("verdict"),
        "variable": primary.get("variable"),
        "severity": primary.get("severity"),
        "ticks_to_lethal": primary.get("ticks_to_lethal"),
        "nearest_restore": primary.get("nearest_restore"),
    }


class CombatGuard:
    """Stateful deterministic survival guard with T3++ hysteresis, varbit 4102 guard, and CUA lock."""

    def __init__(
        self,
        *,
        live: bool = False,
        hp_floor: int = DEFAULT_HP_FLOOR,
        pray_floor: int = DEFAULT_PRAY_FLOOR,
        cooldown_ms: int = DEFAULT_COOLDOWN_MS,
        always_drink_when_active: bool = False,
        emergency_tele_pray: int = DEFAULT_EMERGENCY_TELE_PRAY,
        auto_quick_prayer: bool = True,
        overworld_auto_off: bool = True,
        drink_when_armed: bool = QP_DRINK_WHEN_ARMED,
        boss_room: bool = False,
        prox_arm_radius: int = QP_PROX_ARM_RADIUS,
        prox_hysteresis: int = QP_PROX_HYSTERESIS,
        disarm_safe_ticks: int = QP_DISARM_SAFE_TICKS,
        min_hostile_level: int = DEFAULT_MIN_HOSTILE_COMBAT_LEVEL,
        auto_stamina: bool = True,
        tick_lock: bool = True,
        boss_auto_pray: bool = True,
        dynamic_hp_floor: bool = True,
        combo_eat: bool = True,
        emergency_tele_low_hp: bool = True,
        keepalive_idle_s: float = DEFAULT_KEEPALIVE_IDLE_S,
        encounter_profile: Optional[Any] = None,
        actuator_kernel_instance: Optional[Any] = None,
        rpc: Optional[Any] = None,
        cua: Optional[Any] = None,
        clock: Callable[[], float] = time.monotonic,
        wall_ms: Callable[[], int] = lambda: time.time_ns() // 1_000_000,
        sleeper: Callable[[float], None] = time.sleep,
    ) -> None:
        self.live = bool(live)
        self.hp_floor = int(hp_floor)
        self.pray_floor = int(pray_floor)
        self.cooldown_ms = max(0, int(cooldown_ms))
        self.always_drink_when_active = bool(always_drink_when_active)
        self.emergency_tele_pray = max(0, int(emergency_tele_pray))
        self.auto_quick_prayer = bool(auto_quick_prayer)
        self.overworld_auto_off = bool(overworld_auto_off)
        self.drink_when_armed = bool(drink_when_armed)
        self.boss_room = bool(boss_room)
        self.prox_arm_radius = max(1, int(prox_arm_radius))
        self.prox_hysteresis = max(0, int(prox_hysteresis))
        self.disarm_safe_ticks = max(1, int(disarm_safe_ticks))
        self.min_hostile_level = max(1, int(min_hostile_level))
        self.auto_stamina = bool(auto_stamina)
        self.boss_auto_pray = bool(boss_auto_pray)
        self.dynamic_hp_floor = bool(dynamic_hp_floor)
        self.combo_eat = bool(combo_eat)
        self.emergency_tele_low_hp = bool(emergency_tele_low_hp)
        self.keepalive_idle_s = max(0.0, float(keepalive_idle_s))
        self.encounter_profile = _coerce_encounter_profile(encounter_profile)
        self.actuator_kernel = actuator_kernel_instance
        self.cua = cua or cua_backend
        self.rpc = rpc or self.cua.RpcHttpClient(timeout=0.5)
        self.clock = clock
        self.wall_ms = wall_ms
        self.tick_lock = bool(tick_lock)
        self.sleeper = sleeper
        self._tick_clock = TickClock()
        self.sticky_npc_hp: Dict[Tuple[int, int], Dict[str, Any]] = {}
        self.last_failover: Optional[Any] = None
        self._last_action_ms: Dict[str, float] = {}
        self._next_allowed_ms: Dict[str, float] = {}
        self._last_dispatched_tick: Dict[str, int] = {}
        self._last_dispatched_completed_ms: Dict[str, float] = {}
        self._last_seen_tick: Optional[int] = None
        self._last_session_id: Optional[str] = None
        self._pending_reset_tick: Optional[int] = None
        self._last_hysteresis_tick: Optional[int] = None
        self._pending_attacker_pray: Optional[str] = None
        self._pending_attacker_pray_ticks: int = 0
        self._pending_attacker_started_ms: Optional[float] = None
        self._settled_attacker_pray: Optional[str] = None
        self._raw_desired_attacker_pray: Optional[str] = None
        self._pending_guard_overheads: Dict[str, Dict[str, Any]] = {}
        self._pending_guard_disable: Optional[Dict[str, Any]] = None
        self._guard_owned_overhead: Optional[str] = None
        self._tele_latch: Optional[Dict[str, Any]] = None
        self._last_eat_tick: Optional[int] = None
        self._last_eat_ms: Optional[float] = None
        self._cached_qp_varbit: Optional[int] = None
        self._cached_qp_varbit_ts: float = -1e9
        self._last_entities_tick: Optional[int] = None
        self._cached_npcs: Optional[List[Dict[str, Any]]] = None
        self._safe_tick_count: int = 0
        self._last_safe_tick_seen: Optional[int] = None
        self._safespot_tick_count: int = 0
        self._last_safespot_tick_seen: Optional[int] = None
        self._last_safespot_tile: Optional[Tuple[int, int, int]] = None
        self._prev_boss_prayer: Optional[str] = None
        self._boss_dist2_ticks: int = 0
        self._last_boss_dist2_tick_seen: Optional[int] = None
        self._last_stamina_sip_clock: float = -1e9
        self._last_stamina_sip_tick: Optional[int] = None
        self._last_input_wall_s: Optional[float] = None
        self._keepalive_toggle: bool = False

    def get_sticky_npc_hp(self, npc_index: int, npc_id: int) -> Optional[Dict[str, Any]]:
        """Return sticky HP snapshot for `(npc_index, npc_id)`, or None if unknown/dead/despawned."""
        entry = self.sticky_npc_hp.get((int(npc_index), int(npc_id)))
        return dict(entry) if entry is not None else None

    def emergency_failover_if_needed(
        self,
        *,
        reason: str = "actuator_heartbeat_lost",
        force: bool = False,
    ) -> Optional[Any]:
        """Verify stalled Actuator PID exit and atomically take over flock + fencing_epoch before direct HID."""
        if self.actuator_kernel is None:
            return None
        if not force and not self.actuator_kernel.is_heartbeat_stale():
            return None
        result = self.actuator_kernel.emergency_failover_takeover(
            caller_role="combat_guard",
            reason=reason,
        )
        self.last_failover = result
        return result

    def tick_aware_sleep(self, poll_s: float, *, reader: Optional[Callable[[], Any]] = None) -> None:
        """Sleep until next tick + 25ms, capped at poll_s; fallback to poll_s on stall/unknown."""
        if not self.tick_lock or poll_s <= 0:
            self.sleeper(poll_s)
            return
        if self._tick_clock.last_tick is None:
            self.sleeper(poll_s)
            return
        try:
            self._tick_clock.wait_next_tick(
                reader or self.rpc.snapshot,
                offset_ms=25.0,
                max_wait_s=float(poll_s),
                sleeper=self.sleeper,
                clock=self.clock,
            )
        except Exception:
            self.sleeper(poll_s)

    def _fetch_prayer_if_needed(self, snap: Mapping[str, Any]) -> Optional[Dict[str, Any]]:
        player = snap.get("player") if isinstance(snap.get("player"), Mapping) else {}
        combat = snap.get("combat") if isinstance(snap.get("combat"), Mapping) else {}
        in_combat = bool(combat.get("in_combat") or player.get("in_combat") or (combat.get("attackers") or []))
        prayer = player.get("prayer")
        need_prayer = (
            in_combat
            or self.always_drink_when_active
            or self.auto_quick_prayer
            or self.overworld_auto_off
            or (isinstance(prayer, int) and prayer <= self.pray_floor + 5)
        )
        if not need_prayer:
            return None
        try:
            if hasattr(self.rpc, "prayer"):
                return self.rpc.prayer()
            return self.rpc.get("/v1/prayer")
        except (OSError, ValueError):
            return None

    def _fetch_quick_prayer_varbit(self) -> Optional[int]:
        now = self.clock()
        ttl = 5.0 if (self._cached_qp_varbit is not None and self._cached_qp_varbit > 0) else 2.0
        if (now - self._cached_qp_varbit_ts) < ttl and self._cached_qp_varbit_ts > -1e8:
            return self._cached_qp_varbit
        try:
            if hasattr(self.rpc, "varbits"):
                raw = self.rpc.varbits([QP_VARBIT_PRESET, QP_VARBIT_ACTIVE])
            elif hasattr(self.rpc, "get"):
                raw = self.rpc.get(f"/v1/varbits?ids={QP_VARBIT_PRESET},{QP_VARBIT_ACTIVE}")
            else:
                return None
            val = parse_quick_prayer_varbit(raw)
            self._cached_qp_varbit = val
            self._cached_qp_varbit_ts = now
            return val
        except (OSError, ValueError):
            self._cached_qp_varbit = None
            self._cached_qp_varbit_ts = now
            return None

    def _fetch_overworld_npcs_if_needed(self, snap: Mapping[str, Any]) -> Optional[List[Dict[str, Any]]]:
        if not (self.auto_quick_prayer or self.overworld_auto_off):
            return None
        player = snap.get("player") if isinstance(snap.get("player"), Mapping) else {}
        tile = player.get("tile")
        # Dungeon entities are fetched too (not just overworld) so the
        # >14-tile dungeon safe auto-OFF can verify nearest-hostile distance
        # underground. Fetch radius covers the 14-tile threshold band.
        tick = snap.get("tick")
        if isinstance(tick, int) and tick == self._last_entities_tick and self._cached_npcs is not None:
            return self._cached_npcs
        try:
            radius = max(self.prox_arm_radius + self.prox_hysteresis + 3, int(QP_DUNGEON_SAFE_DIST) + 1)
            if hasattr(self.rpc, "entities"):
                ent = self.rpc.entities(radius=radius)
            elif hasattr(self.rpc, "get"):
                ent = self.rpc.get(f"/v1/entities?radius={radius}")
            else:
                return None
            npcs = ent.get("npcs") if isinstance(ent, Mapping) and isinstance(ent.get("npcs"), list) else None
            if npcs is not None:
                self._last_entities_tick = tick if isinstance(tick, int) else None
                self._cached_npcs = npcs
            return npcs
        except (OSError, ValueError):
            return None

    def _update_safespot_ticks(
        self,
        snap: Mapping[str, Any],
        nearby_npcs: Optional[Sequence[Mapping[str, Any]]],
    ) -> int:
        player = snap.get("player") if isinstance(snap.get("player"), Mapping) else {}
        combat = snap.get("combat") if isinstance(snap.get("combat"), Mapping) else {}
        tile = _player_tile_tuple(player)
        if tile is None:
            self._safespot_tick_count = 0
            self._last_safespot_tick_seen = None
            self._last_safespot_tile = None
            return 0
        in_dungeon = tile[1] >= QP_DUNGEON_Y_MIN
        hp, max_hp = player.get("hp"), player.get("max_hp")
        recent_hit = _recent_hitsplat_within_ticks(combat, snap.get("tick"))
        raw_attackers = combat.get("attackers") if isinstance(combat.get("attackers"), list) else []
        attackers = [
            a for a in raw_attackers
            if not (isinstance(a, Mapping) and _is_caged_safe_npc(a, player_tile=tile))
        ]
        dist, _, boss_nearby = nearest_hostile_npc_info(
            nearby_npcs,
            tile,
            min_combat_level=self.min_hostile_level,
            overworld=not in_dungeon,
            player_combat_level=(
                player.get("combat_level", snap.get("player_combat_level", snap.get("combat_level")))
                if isinstance(player.get("combat_level", snap.get("player_combat_level", snap.get("combat_level"))), int)
                else None
            ),
            player_name=str(player.get("name") or snap.get("player_name") or "").strip() or None,
            encounter_profile=self.encounter_profile,
        )
        boss_attacker = any(
            isinstance(a, Mapping) and str(a.get("name") or "").strip().lower() in _BOSS_NPC_NAMES
            for a in attackers
        )
        profile_forbids_drop = bool(
            self.encounter_profile is not None
            and (
                not self.encounter_profile.allow_prayer_drop
                or self.encounter_profile.remote_prayer is not None
                or self.encounter_profile.prayer != "melee"
            )
        )
        stationary = (
            self._last_safespot_tile == tile
            and player.get("destination") is None
            and not (isinstance(player.get("dest_remaining"), (int, float)) and player["dest_remaining"] > 0)
        )
        all_attackers_far = bool(attackers) and all(
            isinstance(a, Mapping)
            and _classify_attacker_style(a) == "melee"
            and (_npc_chebyshev_dist(a, tile) or 0) >= 2
            for a in attackers
        )
        eligible = (
            not in_dungeon
            and not self.boss_room
            and not boss_nearby
            and not boss_attacker
            and not profile_forbids_drop
            and not _has_nearby_ranged_or_magic_hostile(nearby_npcs, tile, max_dist=12)
            and stationary
            and isinstance(hp, int)
            and isinstance(max_hp, int)
            and max_hp > 0
            and hp >= max_hp
            and not recent_hit
            and all_attackers_far
            and (dist is not None and dist >= 2)
        )
        self._last_safespot_tile = tile
        if not eligible:
            self._safespot_tick_count = 0
            self._last_safespot_tick_seen = None
            return 0
        tick = snap.get("tick")
        if isinstance(tick, int):
            if self._last_safespot_tick_seen != tick:
                self._safespot_tick_count += 1
                self._last_safespot_tick_seen = tick
        else:
            self._safespot_tick_count += 1
        return self._safespot_tick_count

    def _update_safe_ticks(
        self,
        snap: Mapping[str, Any],
        prayer_state: Optional[Mapping[str, Any]],
        nearby_npcs: Optional[Sequence[Mapping[str, Any]]],
        safespot_ticks: int = 0,
    ) -> int:
        player = snap.get("player") if isinstance(snap.get("player"), Mapping) else {}
        combat = snap.get("combat") if isinstance(snap.get("combat"), Mapping) else {}
        tile = _player_tile_tuple(player)
        raw_attackers = combat.get("attackers") if isinstance(combat.get("attackers"), list) else []
        recent_hit = _recent_hitsplat_within_ticks(combat, snap.get("tick"))
        attackers = [
            a for a in raw_attackers
            if not (isinstance(a, Mapping) and _is_caged_safe_npc(a, player_tile=tile))
        ]
        caged_only = bool(raw_attackers) and not attackers and not recent_hit
        in_combat = bool((combat.get("in_combat") or player.get("in_combat") or attackers) and not caged_only)
        player_y = tile[1] if tile is not None else player.get("y")
        in_dungeon = isinstance(player_y, int) and player_y >= QP_DUNGEON_Y_MIN
        quick_active = bool((prayer_state or {}).get("quick_prayer_active"))

        dist, _, boss_nearby = nearest_hostile_npc_info(
            nearby_npcs,
            tile,
            min_combat_level=self.min_hostile_level,
            overworld=not in_dungeon and not in_combat,
            player_combat_level=(
                player.get("combat_level", snap.get("player_combat_level", snap.get("combat_level")))
                if isinstance(player.get("combat_level", snap.get("player_combat_level", snap.get("combat_level"))), int)
                else None
            ),
            player_name=str(player.get("name") or snap.get("player_name") or "").strip() or None,
            encounter_profile=self.encounter_profile,
        )
        protect_melee = is_protect_melee_active(prayer_state)
        protect_any = is_any_protect_active(prayer_state)
        hp_val, max_hp_val = player.get("hp"), player.get("max_hp")
        profile_forbids_drop = bool(
            self.encounter_profile is not None
            and (
                not self.encounter_profile.allow_prayer_drop
                or self.encounter_profile.remote_prayer is not None
                or self.encounter_profile.prayer != "melee"
            )
        )
        safespot_hold = _compute_safespot_hold(
            in_dungeon=in_dungeon,
            prayer_drop_forbidden=bool(self.boss_room or boss_nearby or profile_forbids_drop),
            safespot_ticks=safespot_ticks,
            recent_hit=recent_hit,
            hp=hp_val if isinstance(hp_val, int) else None,
            max_hp=max_hp_val if isinstance(max_hp_val, int) else None,
            protect_any=protect_any,
            protect_melee=protect_melee,
            raw_attackers=attackers,
            nearby_npcs=nearby_npcs,
            player_tile=tile,
            nearest_hostile_dist=dist,
        )
        if safespot_hold:
            in_combat = False
        safe_radius = self.prox_arm_radius + self.prox_hysteresis
        guard_owned_active = bool(
            self._guard_owned_overhead in ("missiles", "magic")
            and _prayer_state_valid(prayer_state)
            and is_protect_style_active(prayer_state, self._guard_owned_overhead)
        )
        # Overworld safe: >R+H (9) outside dungeons/boss rooms (or confirmed safespot hold).
        # Dungeon safe: >14 tiles underground, still outside boss rooms.
        # Either requires !in_combat, active QP or guard-owned overhead, and verified distance.
        nearby_ranged_magic = _has_nearby_ranged_or_magic_hostile(nearby_npcs, tile, max_dist=12)
        is_overworld_safe = (
            not in_combat
            and not in_dungeon
            and not self.boss_room
            and not boss_nearby
            and not nearby_ranged_magic
            and (quick_active or guard_owned_active)
            and ((dist is not None and dist > safe_radius) or safespot_hold)
        )
        is_dungeon_safe = (
            in_dungeon
            and not in_combat
            and not self.boss_room
            and not boss_nearby
            and not nearby_ranged_magic
            and quick_active
            and dist is not None
            and dist > int(QP_DUNGEON_SAFE_DIST)
        )
        is_safe = bool(is_overworld_safe or is_dungeon_safe)
        if not is_safe:
            self._safe_tick_count = 0
            self._last_safe_tick_seen = None
            return 0
        tick = snap.get("tick")
        if isinstance(tick, int):
            if self._last_safe_tick_seen != tick:
                self._safe_tick_count += 1
                self._last_safe_tick_seen = tick
        else:
            self._safe_tick_count += 1
        return self._safe_tick_count

    def _reset_tick_session_state(self, new_tick: Optional[int] = None) -> None:
        """Reset tick-indexed & hysteresis state ONLY (Charter v12).

        Wall-clock monotonic gates (`_next_allowed_ms`, `_tele_latch`, `_last_eat_ms`)
        and prayer ownership (`_guard_owned_overhead`, `_pending_guard_overheads`,
        `_pending_guard_disable`) are NEVER wiped here; they are governed exclusively
        by valid live prayer_state reads and monotonic wall clock.
        """
        self._last_seen_tick = new_tick if isinstance(new_tick, int) else None
        self._last_dispatched_tick.clear()
        self._last_hysteresis_tick = None
        self._pending_attacker_pray = None
        self._pending_attacker_pray_ticks = 0
        self._pending_attacker_started_ms = None
        self._settled_attacker_pray = None
        self._raw_desired_attacker_pray = None
        self._last_eat_tick = None
        self._pending_reset_tick = None
        if isinstance(self._tele_latch, dict):
            self._tele_latch["tick"] = None

    def _prune_pending_hard_ceilings(self, now_ms: float) -> None:
        """Enforce monotonic hard-ceiling pruning BEFORE any stale return."""
        for style, meta in list(self._pending_guard_overheads.items()):
            if now_ms > float(meta.get("hard_ceiling_ms", 0.0)):
                self._pending_guard_overheads.pop(style, None)
        if isinstance(self._pending_guard_disable, dict):
            if now_ms > float(self._pending_guard_disable.get("hard_ceiling_ms", 0.0)):
                self._pending_guard_disable = None

    def _reconcile_prayer_ownership(
        self,
        prayer_state: Optional[Mapping[str, Any]],
        now_ms: float,
    ) -> None:
        """Two-phase per-style ownership promotion/revocation (valid-read gated)."""
        if not _prayer_state_valid(prayer_state):
            return
        if self._guard_owned_overhead is not None and not is_protect_style_active(
            prayer_state, self._guard_owned_overhead
        ):
            self._guard_owned_overhead = None
            self._pending_guard_disable = None
        if isinstance(self._pending_guard_disable, dict):
            self._pending_guard_disable["seen_valid_read"] = True
            if (
                now_ms > float(self._pending_guard_disable.get("expires_ms", 0.0))
                and self._pending_guard_disable.get("seen_valid_read")
            ):
                self._pending_guard_disable = None
        for style, meta in list(self._pending_guard_overheads.items()):
            seen_valid = bool(meta.get("seen_valid_read"))
            expired = now_ms > float(meta.get("expires_ms", 0.0))
            if seen_valid and expired:
                self._pending_guard_overheads.pop(style, None)
                continue
            if is_protect_style_active(prayer_state, style):
                self._guard_owned_overhead = style
                self._pending_guard_overheads.pop(style, None)
                continue
            meta["seen_valid_read"] = True
            if expired:
                self._pending_guard_overheads.pop(style, None)

    def _reconcile_session_and_hysteresis(
        self,
        snap: Mapping[str, Any],
        prayer_state: Optional[Mapping[str, Any]],
        now_ms: float,
    ) -> bool:
        """Unified session/stale-tick/ownership/hysteresis reconciler (Charter v12).

        Returns `stale: bool`. Must be called with `now_ms` sampled AFTER reading
        `snap` and `prayer_state`.
        """
        self._prune_pending_hard_ceilings(now_ms)
        snap_tick = snap.get("tick") if isinstance(snap.get("tick"), int) else None
        raw_sid = snap.get("session_id")
        cur_sid = str(raw_sid).strip() if isinstance(raw_sid, str) and str(raw_sid).strip() else None

        # Explicit logged_in is False resets tick state without overwriting _last_session_id,
        # and continues through valid-read ownership reconciliation.
        if snap.get("logged_in") is False:
            self._reset_tick_session_state(new_tick=snap_tick)
            self._reconcile_prayer_ownership(prayer_state, now_ms)
            return False

        # Stale-tick rejection & 2-read-confirmed large-drop reset BEFORE session_id binding.
        if snap_tick is None:
            self._pending_reset_tick = None
        elif self._last_seen_tick is not None and snap_tick < self._last_seen_tick:
            # Session ID change on non-minor tick drop or explicit new session: check tick drop first.
            if (
                cur_sid is not None
                and self._last_session_id is not None
                and cur_sid != self._last_session_id
                and snap_tick + 5 < self._last_seen_tick
            ):
                self._reset_tick_session_state(new_tick=snap_tick)
                self._last_session_id = cur_sid
            elif snap_tick + 5 < self._last_seen_tick:
                if self._pending_reset_tick is not None and snap_tick > self._pending_reset_tick:
                    self._reset_tick_session_state(new_tick=snap_tick)
                    if cur_sid is not None:
                        self._last_session_id = cur_sid
                else:
                    self._pending_reset_tick = snap_tick
                    return True
            else:
                self._pending_reset_tick = None
                return True
        else:
            self._pending_reset_tick = None
            if (
                cur_sid is not None
                and self._last_session_id is not None
                and cur_sid != self._last_session_id
            ):
                self._reset_tick_session_state(new_tick=snap_tick)
                self._last_session_id = cur_sid
            else:
                if self._last_seen_tick is None or snap_tick > self._last_seen_tick:
                    self._last_seen_tick = snap_tick
                if self._last_session_id is None and cur_sid is not None:
                    self._last_session_id = cur_sid

        if snap_tick is None and self._last_session_id is None and cur_sid is not None:
            self._last_session_id = cur_sid

        # Always reconcile ownership on accepted snapshots (including post-session-change).
        self._reconcile_prayer_ownership(prayer_state, now_ms)

        # Compute raw desired attacker prayer and update symmetric 2-tick hysteresis.
        player = snap.get("player") if isinstance(snap.get("player"), Mapping) else {}
        combat = snap.get("combat") if isinstance(snap.get("combat"), Mapping) else {}
        tile = _player_tile_tuple(player)
        raw_att = combat.get("attackers") if isinstance(combat.get("attackers"), list) else []
        attackers = [
            a for a in raw_att
            if not (isinstance(a, Mapping) and _is_caged_safe_npc(a, player_tile=tile))
        ]
        raw_desired = _infer_raw_attacker_prayer(attackers, tile)
        self._raw_desired_attacker_pray = raw_desired

        is_advancing_tick = (
            snap_tick is not None
            and (self._last_hysteresis_tick is None or snap_tick > self._last_hysteresis_tick)
        )
        prayer_valid = _prayer_state_valid(prayer_state)
        protect_any = is_any_protect_active(prayer_state)
        cur_overhead = _current_active_overhead(prayer_state)

        if raw_desired is None:
            self._pending_attacker_pray = None
            self._pending_attacker_pray_ticks = 0
            self._pending_attacker_started_ms = None
            self._settled_attacker_pray = None
        elif not prayer_valid:
            self._settled_attacker_pray = None
        elif not protect_any:
            self._pending_attacker_pray = None
            self._pending_attacker_pray_ticks = 0
            self._pending_attacker_started_ms = None
            self._settled_attacker_pray = raw_desired
        elif raw_desired == cur_overhead:
            self._pending_attacker_pray = None
            self._pending_attacker_pray_ticks = 0
            self._pending_attacker_started_ms = None
            self._settled_attacker_pray = raw_desired
        else:
            if self._pending_attacker_pray != raw_desired:
                self._pending_attacker_pray = raw_desired
                self._pending_attacker_pray_ticks = 1 if is_advancing_tick else 0
                self._pending_attacker_started_ms = now_ms
                if is_advancing_tick:
                    self._last_hysteresis_tick = snap_tick
                self._settled_attacker_pray = cur_overhead
            else:
                if is_advancing_tick:
                    self._pending_attacker_pray_ticks += 1
                    self._last_hysteresis_tick = snap_tick
                none_tick_ready = (
                    snap_tick is None
                    and self._pending_attacker_started_ms is not None
                    and (now_ms - self._pending_attacker_started_ms) >= HYSTERESIS_NONE_TICK_MS
                )
                if self._pending_attacker_pray_ticks >= 2 or none_tick_ready:
                    self._settled_attacker_pray = raw_desired
                else:
                    self._settled_attacker_pray = cur_overhead
        return False

    def _is_tele_latched(
        self,
        snap: Mapping[str, Any],
        now_ms: float,
    ) -> bool:
        """Check unified tele_latch (clears on >15-tile/plane displacement, >=3 ticks, or 1.8s expiry)."""
        latch = self._tele_latch
        if not isinstance(latch, dict):
            return False
        if now_ms >= float(latch.get("expires_ms", 0.0)):
            self._tele_latch = None
            return False
        player = snap.get("player") if isinstance(snap.get("player"), Mapping) else {}
        cur_tile = _player_tile_tuple(player)
        latch_tile = latch.get("tile")
        if cur_tile is not None and isinstance(latch_tile, tuple) and len(latch_tile) == 3:
            if (
                cur_tile[2] != latch_tile[2]
                or abs(cur_tile[0] - latch_tile[0]) > 15
                or abs(cur_tile[1] - latch_tile[1]) > 15
            ):
                self._tele_latch = None
                return False
        snap_tick = snap.get("tick") if isinstance(snap.get("tick"), int) else None
        latch_tick = latch.get("tick")
        if snap_tick is not None and isinstance(latch_tick, int) and (snap_tick - latch_tick) >= TELE_LATCH_TICKS:
            self._tele_latch = None
            return False
        return True

    def _cd_key_and_ms_for_decision(self, decision: Mapping[str, Any]) -> Tuple[str, int]:
        action = str(decision.get("action") or "none")
        if action in ("enable_quick_prayer", "disable_quick_prayer"):
            return "quick_prayer_orb", self.cooldown_ms
        if action in ("switch_boss_prayer", "switch_attacker_prayer", "disable_guard_overhead", "open_prayer_tab"):
            return action, min(self.cooldown_ms, BOSS_PRAYER_COOLDOWN_MS)
        if action == "open_inventory_tab":
            return "inventory_tab", min(self.cooldown_ms, INVENTORY_TAB_COOLDOWN_MS)
        if action == "afk_keepalive":
            return "afk_keepalive", max(self.cooldown_ms, int(self.keepalive_idle_s * 500))
        if action == "eat_food":
            vitals = decision.get("vitals") if isinstance(decision.get("vitals"), Mapping) else {}
            hp = vitals.get("hp")
            eff_floor = int(decision.get("effective_hp_floor") or self.hp_floor)
            if isinstance(hp, int) and hp <= max(10, eff_floor // 2):
                return "eat_food", min(self.cooldown_ms, CRITICAL_EAT_COOLDOWN_MS)
            return "eat_food", self.cooldown_ms
        return action, self.cooldown_ms

    def _is_action_cooled_down(
        self,
        cd_key: str,
        now_ms: float,
        snap_tick: Optional[int],
        *,
        stale: bool = False,
        action_cd_ms: int = DEFAULT_COOLDOWN_MS,
    ) -> Tuple[bool, float]:
        """Return (blocked, remaining_ms) using next_allowed_ms and same-tick dedupe."""
        next_ms = self._next_allowed_ms.get(cd_key, 0.0)
        if now_ms < next_ms:
            return True, round(next_ms - now_ms, 1)
        if not stale and snap_tick is not None:
            last_tk = self._last_dispatched_tick.get(cd_key)
            last_done_ms = self._last_dispatched_completed_ms.get(cd_key, -1e9)
            same_tick_floor_ms = min(1200.0, float(action_cd_ms))
            if isinstance(last_tk, int) and snap_tick <= last_tk and (now_ms - last_done_ms) < same_tick_floor_ms:
                return True, round(max(1.0, same_tick_floor_ms - (now_ms - last_done_ms)), 1)
        return False, 0.0

    def _record_post_invocation(
        self,
        effective_decision: Mapping[str, Any],
        fresh_snap: Mapping[str, Any],
        *,
        issued_ms: float,
        completed_ms: float,
        in_lock_stale: bool,
    ) -> None:
        """Conservative post-invocation bookkeeping strictly keyed to effective_decision."""
        eff_action = str(effective_decision.get("action") or "none")
        eff_cd_key, eff_action_cd_ms = self._cd_key_and_ms_for_decision(effective_decision)
        fresh_tick = fresh_snap.get("tick") if isinstance(fresh_snap.get("tick"), int) else None
        self._last_action_ms[eff_cd_key] = completed_ms
        self._next_allowed_ms[eff_cd_key] = max(issued_ms + eff_action_cd_ms, completed_ms + 600.0)
        self._last_dispatched_completed_ms[eff_cd_key] = completed_ms
        if not in_lock_stale and fresh_tick is not None:
            self._last_dispatched_tick[eff_cd_key] = fresh_tick
        if eff_action == "eat_food":
            self._last_eat_ms = completed_ms
            if not in_lock_stale and fresh_tick is not None:
                self._last_eat_tick = fresh_tick
        elif eff_action == "emergency_teleport":
            p = fresh_snap.get("player") if isinstance(fresh_snap.get("player"), Mapping) else {}
            self._tele_latch = {
                "tile": _player_tile_tuple(p),
                "tick": (fresh_tick if not in_lock_stale else None),
                "expires_ms": completed_ms + TELE_LATCH_EXPIRES_MS,
            }
        elif eff_action in ("switch_attacker_prayer", "switch_boss_prayer"):
            desired = effective_decision.get("desired_prayer")
            if desired in ("missiles", "magic"):
                self._pending_guard_overheads[str(desired)] = {
                    "expires_ms": completed_ms + GUARD_OVERHEAD_PENDING_MS,
                    "hard_ceiling_ms": completed_ms + GUARD_OVERHEAD_HARD_CEILING_MS,
                    "seen_valid_read": False,
                }
                if isinstance(self._pending_guard_disable, dict) and self._pending_guard_disable.get("style") == desired:
                    self._pending_guard_disable = None
        elif eff_action == "disable_guard_overhead":
            target_style = effective_decision.get("desired_prayer") or self._guard_owned_overhead
            if target_style in ("missiles", "magic"):
                self._pending_guard_disable = {
                    "style": str(target_style),
                    "expires_ms": completed_ms + GUARD_DISABLE_PENDING_MS,
                    "hard_ceiling_ms": completed_ms + GUARD_DISABLE_HARD_CEILING_MS,
                    "seen_valid_read": False,
                }
        elif eff_action == "afk_keepalive":
            self._keepalive_toggle = not self._keepalive_toggle
        elif eff_action == "drink_stamina":
            self._last_stamina_sip_clock = completed_ms / 1000.0
            self._last_stamina_sip_tick = fresh_tick
        elif eff_action == "disable_quick_prayer":
            self._safe_tick_count = 0
            self._last_safe_tick_seen = None

    def poll_once(self) -> Dict[str, Any]:
        t0 = self.clock()
        snap = self.rpc.snapshot()
        self._tick_clock.observe(snap, now=t0)
        dlg_now = bool(
            (isinstance(snap.get("dialogue"), Mapping) and snap["dialogue"].get("open"))
            or (isinstance(snap.get("ui_modals"), Mapping) and snap["ui_modals"].get("dialogue_open"))
        )
        if dlg_now:
            self._last_dialogue_seen_s = t0
        elif (t0 - getattr(self, "_last_dialogue_seen_s", -1e9)) <= 2.5:
            snap = {**snap, "_dialogue_recent": True}
        prayer_state = self._fetch_prayer_if_needed(snap)
        qp_varbit = self._fetch_quick_prayer_varbit() if (self.auto_quick_prayer or self.overworld_auto_off) else None
        nearby_npcs = self._fetch_overworld_npcs_if_needed(snap)
        pre_now_ms = self.clock() * 1000.0
        pre_stale = self._reconcile_session_and_hysteresis(snap, prayer_state, pre_now_ms)
        combat_obj = snap.get("combat") if isinstance(snap.get("combat"), Mapping) else {}
        attackers_now = combat_obj.get("attackers") if isinstance(combat_obj.get("attackers"), list) else []
        update_sticky_npc_hp(
            self.sticky_npc_hp,
            nearby_npcs,
            attackers=attackers_now,
            current_tick=snap.get("tick") if isinstance(snap.get("tick"), int) else None,
            now_ts=t0,
        )
        safespot_ticks = self._update_safespot_ticks(snap, nearby_npcs) if not pre_stale else self._safespot_tick_count
        safe_ticks = self._update_safe_ticks(snap, prayer_state, nearby_npcs, safespot_ticks=safespot_ticks) if not pre_stale else self._safe_tick_count
        current_tick = snap.get("tick")
        # Track consecutive ticks at exact dist==2 for boss distance-boundary hysteresis.
        _p_map = snap.get("player") if isinstance(snap.get("player"), Mapping) else {}
        _c_map = snap.get("combat") if isinstance(snap.get("combat"), Mapping) else {}
        _p_tile = _player_tile_tuple(_p_map)
        _raw_att = _c_map.get("attackers") if isinstance(_c_map.get("attackers"), list) else []
        _, _aboss, _aboss_dist = detect_active_boss(_raw_att, nearby_npcs, _p_tile)
        if not pre_stale:
            if _aboss is not None and _aboss_dist == 2:
                if isinstance(current_tick, int):
                    if self._last_boss_dist2_tick_seen != current_tick:
                        self._boss_dist2_ticks += 1
                        self._last_boss_dist2_tick_seen = current_tick
                else:
                    self._boss_dist2_ticks += 1
            else:
                self._boss_dist2_ticks = 0
                self._last_boss_dist2_tick_seen = None
        stamina_cooldown_active = (
            (t0 - self._last_stamina_sip_clock) < 114.0
            or (
                isinstance(current_tick, int)
                and self._last_stamina_sip_tick is not None
                and current_tick - self._last_stamina_sip_tick < 190
            )
        )

        # Track wall-clock time since last real client input (via shared CUA lock mtime + guard actions)
        # so AFK combat/skilling resets OSRS's 5-min idle logout timer at 3.5 min without firing on login.
        now_wall_ms = int(self.wall_ms())
        now_wall_s = now_wall_ms / 1000.0
        idle_input_s: Optional[float] = None
        if not snap.get("logged_in"):
            self._last_input_wall_s = None
        else:
            if self._last_input_wall_s is None:
                self._last_input_wall_s = now_wall_s
            if hasattr(self.cua, "last_input_lock_mtime"):
                lock_mtime = self.cua.last_input_lock_mtime()
                if isinstance(lock_mtime, (int, float)) and lock_mtime > self._last_input_wall_s:
                    self._last_input_wall_s = float(lock_mtime)
            idle_input_s = max(0.0, now_wall_s - self._last_input_wall_s)

        # Require verified Varbit 4102 != 0 whenever RPC exposes varbits/get (fail-closed in live daemon).
        has_varbit_cap = hasattr(self.rpc, "varbits") or hasattr(self.rpc, "get")

        def _eval_pure(
            s_in: Mapping[str, Any],
            p_in: Optional[Mapping[str, Any]],
            *,
            now_m: float,
            now_w_ms: Optional[int] = None,
            n_npcs: Optional[Sequence[Mapping[str, Any]]] = nearby_npcs,
        ) -> Dict[str, Any]:
            return evaluate_guard_action(
                s_in,
                p_in,
                hp_floor=self.hp_floor,
                pray_floor=self.pray_floor,
                always_drink_when_active=self.always_drink_when_active,
                emergency_tele_pray=self.emergency_tele_pray,
                quick_prayer_varbit=qp_varbit,
                require_varbit_4102=has_varbit_cap,
                nearby_npcs=n_npcs,
                safe_ticks=safe_ticks,
                auto_quick_prayer=self.auto_quick_prayer,
                overworld_auto_off=self.overworld_auto_off,
                drink_when_armed=self.drink_when_armed,
                boss_room=self.boss_room,
                prox_arm_radius=self.prox_arm_radius,
                prox_hysteresis=self.prox_hysteresis,
                disarm_safe_ticks=self.disarm_safe_ticks,
                min_hostile_level=self.min_hostile_level,
                now_wall_ms=now_wall_ms if now_w_ms is None else now_w_ms,
                auto_stamina=self.auto_stamina,
                stamina_cooldown_active=stamina_cooldown_active,
                safespot_ticks=safespot_ticks,
                boss_auto_pray=self.boss_auto_pray,
                dynamic_hp_floor=self.dynamic_hp_floor,
                combo_eat=self.combo_eat,
                emergency_tele_low_hp=self.emergency_tele_low_hp,
                idle_input_s=idle_input_s,
                keepalive_idle_s=self.keepalive_idle_s,
                keepalive_key="right" if self._keepalive_toggle else "left",
                encounter_profile=self.encounter_profile,
                prev_boss_prayer=self._prev_boss_prayer,
                dist_boundary_ticks=self._boss_dist2_ticks,
                raw_desired_attacker_pray=self._raw_desired_attacker_pray,
                settled_attacker_pray=self._settled_attacker_pray,
                guard_owned_overhead=self._guard_owned_overhead,
                pending_guard_overheads=self._pending_guard_overheads,
                pending_guard_disable=self._pending_guard_disable,
                tele_latched=self._is_tele_latched(s_in, now_m),
                last_eat_tick=self._last_eat_tick,
                last_eat_ms=self._last_eat_ms,
                now_mono_ms=now_m,
            )

        decision = _eval_pure(snap, prayer_state, now_m=pre_now_ms)
        if not pre_stale:
            if decision.get("desired_boss_prayer"):
                self._prev_boss_prayer = str(decision["desired_boss_prayer"])
            elif decision.get("active_boss") is None:
                self._prev_boss_prayer = None
        # Strictly read-only shadow: verdict recorded for `/tmp/osrs-combat-guard.log`
        # diagnostics only. Never throws, never dispatches, never alters `decision`.
        try:
            decision["contingency_shadow"] = _contingency_shadow(snap, prayer_state, nearby_npcs)
        except Exception:  # noqa: BLE001 - shadow must never break the guard loop
            decision["contingency_shadow"] = dict(_SHADOW_UNAVAILABLE)
        _shadow = decision.get("contingency_shadow")
        if (
            isinstance(_shadow, Mapping)
            and _shadow.get("verdict") == "EMERGENCY_TELE"
            and (decision.get("action") == "skip" or not snap.get("logged_in"))
        ):
            decision["contingency_shadow"] = {
                "verdict": "CONTINUE_SAFE",
                "variable": _shadow.get("variable") or "prayer",
                "severity": 0,
                "ticks_to_lethal": None,
                "nearest_restore": _shadow.get("nearest_restore"),
            }
        action = decision["action"]
        elapsed_ms = round((self.clock() - t0) * 1000, 1)

        if pre_stale and action not in _STALE_EXEMPT_SURVIVAL_ACTIONS:
            return {
                "status": "skipped",
                "mode": "live" if self.live else "dry_run",
                "elapsed_ms": elapsed_ms,
                **decision,
                "action": "skip",
                "reason": "stale_tick",
            }

        if action in ("none", "skip"):
            return {
                "status": "idle" if action == "none" else "skipped",
                "mode": "live" if self.live else "dry_run",
                "elapsed_ms": elapsed_ms,
                **decision,
            }

        cd_key, action_cd_ms = self._cd_key_and_ms_for_decision(decision)
        cur_tick_int = current_tick if isinstance(current_tick, int) else None
        cd_blocked, cd_rem = self._is_action_cooled_down(
            cd_key, pre_now_ms, cur_tick_int, stale=pre_stale, action_cd_ms=action_cd_ms
        )
        if cd_blocked:
            return {
                "status": "cooldown",
                "mode": "live" if self.live else "dry_run",
                "cooldown_remaining_ms": cd_rem,
                "elapsed_ms": elapsed_ms,
                **decision,
            }

        if not self.live:
            return {
                "status": "dry_run",
                "mode": "dry_run",
                "elapsed_ms": elapsed_ms,
                **decision,
            }

        win = snap.get("window") if isinstance(snap.get("window"), Mapping) else {}
        if win.get("stretched") is True:
            return {
                "status": "skipped",
                "mode": "live",
                "reason": "window_stretched",
                "elapsed_ms": elapsed_ms,
                **decision,
            }

        def _delay_for_decision(dec: Mapping[str, Any]) -> int:
            act = str(dec.get("action") or "")
            st_list = dec.get("steps") or []
            if act == "drink_stamina":
                return 0
            if act == "eat_food" and dec.get("combo_item") is not None:
                return 60
            return 120 if len(st_list) > 1 else 0

        urgent_action = action in (
            "emergency_teleport",
            "eat_food",
            "switch_boss_prayer",
            "switch_attacker_prayer",
            "open_prayer_tab",
            "drink_prayer",
            "enable_quick_prayer",
            "open_inventory_tab",
        )
        lock_wait_ms = 0.0
        dispatch_ms = 0.0
        dispatch_res: Any = None
        effective_decision: Dict[str, Any] = decision
        fresh_snap: Mapping[str, Any] = snap
        in_lock_stale = pre_stale

        if self.actuator_kernel is not None:
            self.emergency_failover_if_needed(reason=f"combat_guard_{action}_heartbeat_lost")
            geo_epoch = self.actuator_kernel.get_geometry_epoch()
            steps = decision["steps"]
            delay_ms = _delay_for_decision(decision)
            issued_ms = self.clock() * 1000.0
            try:
                if urgent_action:
                    bundle_res = self.actuator_kernel.dispatch_p0_bundle(
                        steps,
                        expected_geometry_epoch=geo_epoch,
                        dispatch_fn=lambda bundle, _ep, _geo: self.cua.run_steps(
                            bundle, delay_ms=delay_ms, foreground_fallback=True, rpc=self.rpc
                        ),
                        caller_role="combat_guard",
                        reason=f"p0_{action}",
                    )
                    dispatch_res = bundle_res.dispatch_result
                else:
                    cur_epoch = self.actuator_kernel.get_fencing_epoch()
                    dispatch_res = self.actuator_kernel.dispatch_fenced(
                        lambda _lease: self.cua.run_steps(
                            steps, delay_ms=delay_ms, foreground_fallback=True, rpc=self.rpc
                        ),
                        expected_epoch=cur_epoch,
                        expected_geometry_epoch=geo_epoch,
                        priority=actuator_kernel.Priority.P2,
                        owner_role="combat_guard",
                    )
            finally:
                completed_ms = self.clock() * 1000.0
                dispatch_ms = round(completed_ms - issued_ms, 1)
                self._record_post_invocation(
                    effective_decision,
                    fresh_snap,
                    issued_ms=issued_ms,
                    completed_ms=completed_ms,
                    in_lock_stale=in_lock_stale,
                )
        else:
            t_lock_start = self.clock()
            try:
                lock_cm = self.cua.acquire_input_lock(priority="urgent") if urgent_action else self.cua.acquire_input_lock()
            except TypeError:
                lock_cm = self.cua.acquire_input_lock()
            with lock_cm:
                lock_wait_ms = round((self.clock() - t_lock_start) * 1000.0, 1)
                # Charter v12: Always re-read BOTH fresh_snap & fresh_prayer inside the lock
                # for ALL mutating survival/prayer/tab actions, then sample in_lock_now_ms AFTER
                # both reads before reconciliation & cooldown/escalation checks!
                if action in _MUTATING_REVALIDATE_ACTIONS:
                    try:
                        fresh_snap = self.rpc.snapshot()
                    except Exception:
                        fresh_snap = snap
                    if dlg_now or (
                        (self.clock() - getattr(self, "_last_dialogue_seen_s", -1e9)) <= 2.5
                        and not (isinstance(fresh_snap.get("dialogue"), Mapping) and fresh_snap["dialogue"].get("open"))
                    ):
                        if snap.get("_dialogue_recent"):
                            fresh_snap = {**fresh_snap, "_dialogue_recent": True}
                    try:
                        if hasattr(self.rpc, "prayer"):
                            fresh_prayer: Optional[Dict[str, Any]] = self.rpc.prayer()
                        elif hasattr(self.rpc, "get"):
                            fresh_prayer = self.rpc.get("/v1/prayer")
                        else:
                            fresh_prayer = prayer_state
                    except (OSError, ValueError):
                        fresh_prayer = None
                    in_lock_now_ms = self.clock() * 1000.0
                    in_lock_wall_ms = int(self.wall_ms())
                    in_lock_stale = self._reconcile_session_and_hysteresis(fresh_snap, fresh_prayer, in_lock_now_ms)
                    fresh_decision = _eval_pure(fresh_snap, fresh_prayer, now_m=in_lock_now_ms, now_w_ms=in_lock_wall_ms)
                    fresh_action = str(fresh_decision.get("action") or "none")
                    if in_lock_stale and fresh_action not in _STALE_EXEMPT_SURVIVAL_ACTIONS:
                        return {
                            "status": "aborted_stale_after_lock",
                            "mode": "live",
                            "lock_wait_ms": lock_wait_ms,
                            "elapsed_ms": round((self.clock() - t0) * 1000.0, 1),
                            **fresh_decision,
                        }
                    queued_prio = int(decision.get("priority", 99))
                    fresh_prio = int(fresh_decision.get("priority", 99))
                    if fresh_action == action:
                        effective_decision = fresh_decision
                    elif fresh_action not in ("none", "skip") and (
                        fresh_prio < queued_prio or fresh_action in _STALE_EXEMPT_SURVIVAL_ACTIONS
                    ):
                        effective_decision = fresh_decision
                    else:
                        return {
                            "status": "aborted_stale_after_lock",
                            "mode": "live",
                            "lock_wait_ms": lock_wait_ms,
                            "elapsed_ms": round((self.clock() - t0) * 1000.0, 1),
                            **fresh_decision,
                        }
                    eff_action_name = str(effective_decision.get("action") or "none")
                    if eff_action_name in _PRAYER_TOGGLE_ACTIONS and not _prayer_state_valid(fresh_prayer):
                        return {
                            "status": "aborted_invalid_prayer_after_lock",
                            "mode": "live",
                            "lock_wait_ms": lock_wait_ms,
                            "elapsed_ms": round((self.clock() - t0) * 1000.0, 1),
                            **effective_decision,
                        }
                    eff_cd_key, eff_action_cd_ms = self._cd_key_and_ms_for_decision(effective_decision)
                    fresh_tick_int = fresh_snap.get("tick") if isinstance(fresh_snap.get("tick"), int) else None
                    eff_blocked, eff_rem = self._is_action_cooled_down(
                        eff_cd_key,
                        in_lock_now_ms,
                        fresh_tick_int,
                        stale=in_lock_stale,
                        action_cd_ms=eff_action_cd_ms,
                    )
                    if eff_blocked:
                        return {
                            "status": "aborted_cooldown_after_lock",
                            "mode": "live",
                            "cooldown_remaining_ms": eff_rem,
                            "lock_wait_ms": lock_wait_ms,
                            "elapsed_ms": round((self.clock() - t0) * 1000.0, 1),
                            **effective_decision,
                        }

                eff_action = str(effective_decision.get("action") or action)
                steps = list(effective_decision["steps"])
                delay_ms = _delay_for_decision(effective_decision)
                # Charter v6 B1.2: atomic UI normalization before emergency eat/drink/tele so an
                # active WIDGET_TARGET spell or open right-click menu can never hijack click_food!
                need_ui_norm = eff_action in ("eat_food", "drink_prayer", "emergency_teleport", "open_inventory_tab")
                if need_ui_norm:
                    menu_open = bool((fresh_snap.get("menu") or {}).get("open")) if isinstance(fresh_snap.get("menu"), Mapping) else False
                    spell_selected = bool((fresh_snap.get("combat") or {}).get("spell_selected")) if isinstance(fresh_snap.get("combat"), Mapping) else False
                    if menu_open or spell_selected:
                        steps = [{"action": "press_key", "key": "escape"}, *steps]
                issued_ms = self.clock() * 1000.0
                try:
                    dispatch_res = self.cua.run_steps(steps, delay_ms=delay_ms, foreground_fallback=True, rpc=self.rpc)
                    # Atomic open_inventory -> verify slot_box -> click food/potion/tele inside ONE urgent lock!
                    if eff_action == "open_inventory_tab" and isinstance(effective_decision.get("reason"), str):
                        rsn = effective_decision["reason"]
                        follow_kind = (
                            "food" if "for_food" in rsn
                            else ("prayer" if "for_pray" in rsn else ("tele" if "for_tele" in rsn else None))
                        )
                        if follow_kind is not None:
                            for _ in range(3):
                                self.sleeper(0.08)
                                try:
                                    inv_snap = self.rpc.snapshot()
                                    fresh_inv = inv_snap.get("inventory") if isinstance(inv_snap, Mapping) else None
                                    if not isinstance(fresh_inv, list):
                                        continue
                                    target_item = (
                                        find_best_food(fresh_inv) if follow_kind == "food"
                                        else (find_lowest_prayer_potion(fresh_inv) if follow_kind == "prayer" else find_emergency_teleport(fresh_inv))
                                    )
                                    if target_item and _valid_box(target_item.get("slot_box")):
                                        follow_res = self.cua.run_steps(
                                            [{"action": "click_box", "box": target_item["slot_box"]}],
                                            delay_ms=0,
                                            foreground_fallback=True,
                                            rpc=self.rpc,
                                        )
                                        dispatch_res = {
                                            "open_inventory": dispatch_res,
                                            f"atomic_{follow_kind}": follow_res,
                                            "atomic_item": target_item.get("name"),
                                        }
                                        break
                                except Exception:
                                    break
                finally:
                    completed_ms = self.clock() * 1000.0
                    dispatch_ms = round(completed_ms - issued_ms, 1)
                    self._record_post_invocation(
                        effective_decision,
                        fresh_snap,
                        issued_ms=issued_ms,
                        completed_ms=completed_ms,
                        in_lock_stale=in_lock_stale,
                    )

        self._last_input_wall_s = int(self.wall_ms()) / 1000.0
        return {
            "status": "executed",
            "mode": "live",
            "dispatch": dispatch_res,
            "lock_wait_ms": lock_wait_ms,
            "dispatch_ms": dispatch_ms,
            "elapsed_ms": round((self.clock() - t0) * 1000, 1),
            **effective_decision,
        }


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Deterministic <250ms OSRS Prayer & HP Survival Guard (T3++)")
    mode_grp = parser.add_mutually_exclusive_group()
    mode_grp.add_argument("--dry-run", action="store_true", help="Read-only observation mode (default; zero clicks)")
    mode_grp.add_argument("--live", action="store_true", help="Enable live CUA survival clicks under /tmp/osrs-cua-input.lock")
    parser.add_argument("--once", action="store_true", help="Run a single poll and print JSON")
    parser.add_argument("--poll-ms", type=int, default=DEFAULT_POLL_MS)
    parser.add_argument("--hp-floor", type=int, default=DEFAULT_HP_FLOOR)
    parser.add_argument("--pray-floor", type=int, default=DEFAULT_PRAY_FLOOR)
    parser.add_argument("--cooldown-ms", type=int, default=DEFAULT_COOLDOWN_MS)
    parser.add_argument("--always-drink-when-active", action="store_true", help="Drink at pray-floor even out of combat")
    parser.add_argument(
        "--auto-quick-prayer",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="T3++ proximity quick-prayer pre-arm when hostile NPC <= R=7 (default: enabled)",
    )
    parser.add_argument(
        "--overworld-auto-off",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="T3++ auto-OFF when nearest hostile > R+H=9 for N=10 ticks overworld, or >14 tiles for >=10 ticks underground (default: enabled; never in boss room)",
    )
    parser.add_argument(
        "--drink-when-armed",
        action=argparse.BooleanOptionalAction,
        default=QP_DRINK_WHEN_ARMED,
        help="Drink at pray-floor whenever protection/quick-prayer is armed on overworld (default: enabled)",
    )
    parser.add_argument("--boss-room", action="store_true", help="Force sticky-ON quick-prayer (never auto-OFF)")
    parser.add_argument("--prox-arm-radius", type=int, default=QP_PROX_ARM_RADIUS)
    parser.add_argument("--prox-hysteresis", type=int, default=QP_PROX_HYSTERESIS)
    parser.add_argument("--disarm-safe-ticks", type=int, default=QP_DISARM_SAFE_TICKS)
    parser.add_argument("--min-hostile-level", type=int, default=DEFAULT_MIN_HOSTILE_COMBAT_LEVEL)
    parser.add_argument(
        "--auto-stamina",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Automatically sip run-energy potions while moving at <=45%% (default: enabled)",
    )
    parser.add_argument(
        "--emergency-tele-pray",
        type=int,
        default=DEFAULT_EMERGENCY_TELE_PRAY,
        help="Opt-in emergency 1-click teleport when 0 prayer doses remain and prayer <= N in combat/dungeon (0 = advisory only)",
    )
    parser.add_argument(
        "--emergency-tele-low-hp",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Emergency 1-click teleport when 0 food remains and HP <= effective floor in combat/boss room (default: enabled)",
    )
    parser.add_argument(
        "--boss-auto-pray",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Auto-switch protection prayer for known bosses (Dagannoth Mother, Jungle Demon, Kamil, etc.; default: enabled)",
    )
    parser.add_argument(
        "--dynamic-hp-floor",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Scale HP floor dynamically to boss burst/chip damage (default: enabled)",
    )
    parser.add_argument(
        "--combo-eat",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Same-tick solid food + Cooked karambwan combo-eat in boss fights/deep bursts (default: enabled)",
    )
    parser.add_argument(
        "--keepalive-idle-s",
        type=float,
        default=DEFAULT_KEEPALIVE_IDLE_S,
        help="Seconds of zero CUA input before sending a benign camera-arrow keepalive tap (default: 210s; 0 = disabled)",
    )
    parser.add_argument(
        "--tick-lock",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Wake right after tick increments plus 25ms, capped at poll-ms (default: enabled)",
    )
    parser.add_argument("--duration-s", type=float, default=0.0, help="Optional bounded run duration in seconds (0 = until Ctrl-C)")
    parser.add_argument("--log-file", default=None, help="Optional JSONL event log path")
    args = parser.parse_args(argv)

    guard = CombatGuard(
        live=bool(args.live),
        hp_floor=args.hp_floor,
        pray_floor=args.pray_floor,
        cooldown_ms=args.cooldown_ms,
        always_drink_when_active=args.always_drink_when_active,
        emergency_tele_pray=args.emergency_tele_pray,
        auto_quick_prayer=args.auto_quick_prayer,
        overworld_auto_off=args.overworld_auto_off,
        drink_when_armed=args.drink_when_armed,
        boss_room=args.boss_room,
        prox_arm_radius=args.prox_arm_radius,
        prox_hysteresis=args.prox_hysteresis,
        disarm_safe_ticks=args.disarm_safe_ticks,
        min_hostile_level=args.min_hostile_level,
        auto_stamina=args.auto_stamina,
        tick_lock=args.tick_lock,
        boss_auto_pray=args.boss_auto_pray,
        dynamic_hp_floor=args.dynamic_hp_floor,
        combo_eat=args.combo_eat,
        emergency_tele_low_hp=args.emergency_tele_low_hp,
        keepalive_idle_s=args.keepalive_idle_s,
    )

    def emit(event: Dict[str, Any]) -> None:
        line = json.dumps(event, ensure_ascii=False)
        print(line, flush=True)
        if args.log_file:
            p = Path(args.log_file).expanduser()
            p.parent.mkdir(parents=True, exist_ok=True)
            with p.open("a", encoding="utf-8") as fh:
                fh.write(line + "\n")

    if args.once:
        try:
            emit(guard.poll_once())
            return 0
        except (OSError, ValueError, OverflowError, TimeoutError) as exc:
            emit({"status": "error", "reason": str(exc)})
            return 1

    poll_s = max(0.1, float(args.poll_ms) / 1000.0)
    deadline = (time.monotonic() + args.duration_s) if args.duration_s > 0 else None
    last_idle_key: Optional[Tuple[Any, Any]] = None
    try:
        while True:
            try:
                ev = guard.poll_once()
                st = ev.get("status")
                idle_key = (st, ev.get("reason"))
                if st != "idle" or args.duration_s > 0 or idle_key != last_idle_key:
                    emit(ev)
                    last_idle_key = idle_key
            except (OSError, ValueError, OverflowError, TimeoutError) as exc:
                emit({"status": "error", "reason": str(exc)})
            if deadline is not None and time.monotonic() >= deadline:
                return 0
            guard.tick_aware_sleep(poll_s)
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
