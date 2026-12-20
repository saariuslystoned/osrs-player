#!/usr/bin/env python3
"""Charter v6.11 Batch 2: Survival-Gated Encounter State Machines.

Implements deterministic, single-owner boss encounter state machines:
  PRECHECK -> ARM -> ROUTE -> VERIFY -> HOLD (-> FINISH) -> RETREAT

Key Charter v6.11 Invariants:
  1. Single non-emergency movement owner (tactical runner); combat_guard / hid_broker
     failover exclusively owns emergency retreat (Tier B epoch bump).
  2. Never trust Atlas `safe_1x1` / `safe_2x2` safespot caches for boss size >= 3.
  3. Passive `safespot_hold` prayer drop is NEVER allowed on boss encounters
     (`allow_prayer_drop=False`).
  4. Dagannoth Mother (`Horror from the Deep`):
     - `safespot_supported=True` (`melee_block_tile` ONLY, NOT zero-damage)
     - Verify `Protect from Missiles` settled BEFORE ladder descent (`ARM`)
     - NPC-footprint-aware 3x3 hull routing (`<= 2` attempts / `4.0s` active time);
       routes via `kite_anchors` if boss hull blocks direct lure ray; falls back to
       `KITE_FALLBACK` if blocked or `melee_block_tile` is unverified
     - Exact 6-phase action map: White=Air, Blue=Water, Brown=Earth, Red=Fire
       (manual `spell_on_npc`, `prefer_autocast=False`), Orange=Melee (skip at 37 HP),
       Green=Ranged (wait protected unless validated ranged switch)
     - `HOLD` gates every `spell_on_npc` on fresh `< 1`-tick hull distance + projectile LoS
       so OSRS never auto-walks the player off `melee_block_tile`, and disables competing
       `kite_anchors` while hold is valid
  5. Jungle Demon (`Monkey Madness I`):
     - `safespot_supported=False` (static in-range cast tile FORBIDDEN at 37 HP / 43 Prayer)
     - `PRECHECK`: requires `>= 8` prayer doses (`> 180s` reserve), food, 1-click escape
     - `ARM_PRE_SIGIL`: enforces settled `Protect from Magic` BEFORE 10th squad sigil teleport
     - `BRIDGE_WAIT`: holds out-of-magic-range (`edge_dist > 10`) while Gnomes weaken `< 15%` HP
       with bounded HP-regen recovery (`>= 20%` withdraws back to `BRIDGE_WAIT`)
     - `FINISH`: steps into cast range (`2 <= edge_dist <= 10`, outside 5x5 melee hull) ONLY
       with settled `Protect from Magic` + `prayer >= 10` for verified player finishing blow
  6. Elvarg (`Dragon Slayer I`):
     - `safespot_supported=False` (static mage safespot FORBIDDEN — triggers continuous
       long-range dragonfire across obstacles!)
     - `PRECHECK` (hard pre-wall gate): requires `Anti-dragon shield` (or DFS/ward/wyvern)
       EQUIPPED + 1-handed weapon + active antifire (or antifire potion) + `Protect from Melee`
     - `ARM`: settled `Protect from Melee` + active antifire (`> 15s`) before crossing wall
     - `MELEE_ENGAGE`: fights in melee range (`edge_dist == 1`) with `Protect from Melee`,
       explicit antifire renewal (`<= 15s` remaining), or bounded `RETREAT` on expiry

Python 3.12+ stdlib only.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import re
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

Tile = Tuple[int, int, int]

# Verified Dagannoth Mother NPC ID -> exact elemental / style weakness
DAGANNOTH_MOTHER_PHASE_MAP: Dict[int, str] = {
    980: "air",
    981: "air",
    982: "air",
    983: "air",
    984: "water",
    985: "fire",
    986: "earth",
    987: "ranged",
    988: "melee",
    6300: "air",
    6301: "water",
    6302: "fire",
    6303: "earth",
    6304: "ranged",
    6305: "melee",
    6361: "air",
    6362: "water",
    6363: "fire",
    6364: "earth",
    6365: "ranged",
    6366: "melee",
}

_ELEMENT_TO_SPELL_PREFIX: Dict[str, str] = {
    "air": "Wind",
    "water": "Water",
    "earth": "Earth",
    "fire": "Fire",
}

_ANTI_DRAGON_SHIELDS = (
    "anti-dragon shield",
    "dragonfire shield",
    "dragonfire ward",
    "ancient wyvern shield",
)

_TWO_HANDED_TOKENS = (
    "2h sword",
    "two-handed",
    "godsword",
    "halberd",
    "spear",
    "shortbow",
    "longbow",
    "dark bow",
    "crystal bow",
    "greataxe",
    "elder maul",
    "granite maul",
    "obsidian maul",
    "tzhaar-ket-om",
    "barrelchest anchor",
    "saradomin sword",
    "colossal blade",
    "claws",
)

_PRAYER_POT_RE = re.compile(
    r"^(prayer potion|super restore|blighted super restore|sanfew serum|moonlight moth mix)\s*\((\d+)\)$",
    re.IGNORECASE,
)
_ANTIFIRE_RE = re.compile(
    r"^(extended\s+super\s+antifire|super\s+antifire\s+potion|extended\s+antifire|antifire\s+potion)\s*\((\d+)\)$",
    re.IGNORECASE,
)
_ESCAPE_TOKENS = (
    "teleport to house",
    "varrock teleport",
    "falador teleport",
    "lumbridge teleport",
    "camelot teleport",
    "ardougne teleport",
    "royal seed pod",
    "grand seed pod",
    "ectophial",
    "teleport crystal",
    "teletab",
)


# ---------------------------------------------------------------------------
# Shared Boss Footprint & Geometry Helpers
# ---------------------------------------------------------------------------


def parse_tile(raw: Any) -> Optional[Tile]:
    if raw is None or isinstance(raw, (str, bytes)):
        return None
    if isinstance(raw, Mapping) and "x" in raw and "y" in raw:
        return (int(raw["x"]), int(raw["y"]), int(raw.get("plane", 0)))
    if isinstance(raw, (list, tuple)) and len(raw) >= 2:
        return (int(raw[0]), int(raw[1]), int(raw[2]) if len(raw) >= 3 else 0)
    return None


def npc_hull_tiles(boss_sw_tile: Tile, npc_size: int) -> List[Tuple[int, int]]:
    """Return every `(x, y)` tile occupied by an `npc_size x npc_size` boss hull."""
    sz = max(1, int(npc_size))
    bx, by, _ = boss_sw_tile
    return [(bx + dx, by + dy) for dx in range(sz) for dy in range(sz)]


def footprint_edge_dist(player_tile: Tile, boss_sw_tile: Tile, npc_size: int = 1) -> int:
    """Exact OSRS Chebyshev edge distance from `player_tile` to nearest tile of `boss` hull."""
    sz = max(1, int(npc_size))
    px, py, _ = player_tile
    bx, by, _ = boss_sw_tile
    cx = min(max(px, bx), bx + sz - 1)
    cy = min(max(py, by), by + sz - 1)
    return max(abs(px - cx), abs(py - cy))


def atlas_safespot_allowed_for_boss(npc_size: int) -> bool:
    """Charter v6.11 invariant: NEVER trust Atlas `safe_1x1`/`safe_2x2` for size >= 3 bosses."""
    return int(npc_size) < 3


def ray_blocked_by_hull(src_tile: Tile, dest_tile: Tile, boss_sw_tile: Tile, npc_size: int) -> bool:
    """Return True if the Chebyshev stepping ray from `src_tile` to `dest_tile` intersects the boss hull."""
    hull = set(npc_hull_tiles(boss_sw_tile, npc_size))
    x0, y0, _ = src_tile
    x1, y1, _ = dest_tile
    steps = max(abs(x1 - x0), abs(y1 - y0))
    if steps == 0:
        return (x0, y0) in hull
    for i in range(1, steps + 1):
        cx = int(round(x0 + (x1 - x0) * (i / steps)))
        cy = int(round(y0 + (y1 - y0) * (i / steps)))
        if (cx, cy) in hull:
            return True
    return False


def verify_hold_cast_safe(
    player_tile: Tile,
    boss_sw_tile: Tile,
    *,
    npc_size: int = 3,
    max_range: int = 10,
    min_safe_dist: int = 2,
    has_los: bool = True,
    telemetry_age_ticks: int = 0,
) -> Tuple[bool, str, int]:
    """Verify fresh `< 1`-tick hull distance & projectile LoS BEFORE emitting `spell_on_npc` in HOLD.

    Prevents OSRS server auto-walk off `melee_block_tile` when boss moves out of range or LoS.
    """
    if int(telemetry_age_ticks) >= 1:
        return False, "stale_telemetry_for_hold_cast", -1
    dist = footprint_edge_dist(player_tile, boss_sw_tile, npc_size=npc_size)
    if dist < int(min_safe_dist):
        return False, "boss_within_melee_hull_distance", dist
    if dist > int(max_range):
        return False, "boss_out_of_cast_range_would_walk_off_tile", dist
    if not has_los:
        return False, "no_projectile_los_would_walk_off_tile", dist
    return True, "ok", dist


def is_prayer_settled(active_prayers: Sequence[str], required_style: str) -> bool:
    """Return True iff `required_style` (`melee` | `missiles` | `magic`) is settled in `active_prayers`."""
    req = str(required_style or "").strip().lower()
    want_map = {
        "melee": "PROTECT_FROM_MELEE",
        "missiles": "PROTECT_FROM_MISSILES",
        "ranged": "PROTECT_FROM_MISSILES",
        "range": "PROTECT_FROM_MISSILES",
        "magic": "PROTECT_FROM_MAGIC",
        "mage": "PROTECT_FROM_MAGIC",
    }
    target = want_map.get(req, req.upper())
    active_upper = {str(p or "").strip().upper() for p in active_prayers}
    return target in active_upper


def count_prayer_doses(inventory: Sequence[Mapping[str, Any]]) -> int:
    total = 0
    for it in inventory:
        if not isinstance(it, Mapping) or it.get("noted"):
            continue
        m = _PRAYER_POT_RE.match(str(it.get("name") or "").strip())
        if m:
            total += int(m.group(2)) * max(1, int(it.get("quantity") or it.get("qty") or 1))
    return total


def count_antifire_doses(inventory: Sequence[Mapping[str, Any]]) -> int:
    total = 0
    for it in inventory:
        if not isinstance(it, Mapping) or it.get("noted"):
            continue
        m = _ANTIFIRE_RE.match(str(it.get("name") or "").strip())
        if m:
            total += int(m.group(2)) * max(1, int(it.get("quantity") or it.get("qty") or 1))
    return total


def has_escape_item(inventory: Sequence[Mapping[str, Any]]) -> bool:
    for it in inventory:
        if not isinstance(it, Mapping) or it.get("noted"):
            continue
        name = str(it.get("name") or "").strip().lower()
        if any(tok in name for tok in _ESCAPE_TOKENS):
            return True
    return False


def has_food(inventory: Sequence[Mapping[str, Any]]) -> bool:
    for it in inventory:
        if not isinstance(it, Mapping) or it.get("noted"):
            continue
        actions = [str(a).strip().lower() for a in (it.get("actions") or []) if a]
        if "eat" in actions:
            return True
        name = str(it.get("name") or "").strip().lower()
        if any(f in name for f in ("shark", "monkfish", "karambwan", "manta ray", "swordfish", "lobster", "anglerfish", "tuna potato", "bass")):
            if "raw " not in name and "poison" not in name:
                return True
    return False


def has_equipped_anti_dragon_shield(equipment: Sequence[Mapping[str, Any]]) -> bool:
    for it in equipment:
        if not isinstance(it, Mapping) or it.get("noted"):
            continue
        name = str(it.get("name") or "").strip().lower()
        if any(tok in name for tok in _ANTI_DRAGON_SHIELDS):
            return True
    return False


def find_equipped_two_handed(equipment: Sequence[Mapping[str, Any]]) -> Optional[str]:
    for it in equipment:
        if not isinstance(it, Mapping) or it.get("noted"):
            continue
        name = str(it.get("name") or "").strip()
        nlow = name.lower()
        if any(tok in nlow for tok in _TWO_HANDED_TOKENS):
            return name
    return None


# ---------------------------------------------------------------------------
# State Machine Decision Envelope
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class StepDecision:
    state: str
    action: str
    reason: str
    details: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "state": self.state,
            "action": self.action,
            "reason": self.reason,
            **self.details,
        }


# ---------------------------------------------------------------------------
# 1. Dagannoth Mother (Horror from the Deep)
# ---------------------------------------------------------------------------


class DagannothMotherStateMachine:
    """PRECHECK -> ARM -> ROUTE -> VERIFY -> HOLD (or KITE_FALLBACK) -> RETREAT."""

    NPC_SIZE = 3
    MANDATORY_ENTRY_PRAYER = "missiles"
    ALLOW_PRAYER_DROP = False
    SAFESPOT_SUPPORTED = True
    MAX_ROUTE_ATTEMPTS = 2
    MAX_ROUTE_ACTIVE_SECONDS = 4.0
    DEFAULT_KITE_ANCHORS: Tuple[Tile, ...] = (
        (2514, 4633, 0),
        (2514, 4640, 0),
        (2521, 4633, 0),
        (2521, 4640, 0),
    )

    def __init__(
        self,
        *,
        melee_block_tile: Optional[Tile] = None,
        melee_block_verified: bool = False,
        kite_anchors: Sequence[Tile] = DEFAULT_KITE_ANCHORS,
        spell_tier: str = "Bolt",
        has_validated_ranged_switch: bool = False,
        min_prayer_doses: int = 8,
    ) -> None:
        self.melee_block_tile = parse_tile(melee_block_tile) if melee_block_tile is not None else None
        self.melee_block_verified = bool(melee_block_verified)
        self.kite_anchors: Tuple[Tile, ...] = tuple(kite_anchors) if kite_anchors else self.DEFAULT_KITE_ANCHORS
        self.spell_tier = str(spell_tier or "Bolt").strip().title()
        self.has_validated_ranged_switch = bool(has_validated_ranged_switch)
        self.min_prayer_doses = max(1, int(min_prayer_doses))

        self.state: str = "PRECHECK"
        self.route_attempts: int = 0
        self.route_started_mono: Optional[float] = None
        self.hold_active: bool = False

    def resolve_phase_action(self, boss_npc_id: Optional[int]) -> Dict[str, Any]:
        """Return exact 6-phase action for Dagannoth Mother (manual `spell_on_npc`, never autocast)."""
        if boss_npc_id is None or int(boss_npc_id) not in DAGANNOTH_MOTHER_PHASE_MAP:
            return {"action": "wait_protected", "weakness": "unknown", "prefer_autocast": False}
        weakness = DAGANNOTH_MOTHER_PHASE_MAP[int(boss_npc_id)]
        if weakness in _ELEMENT_TO_SPELL_PREFIX:
            spell_name = f"{_ELEMENT_TO_SPELL_PREFIX[weakness]} {self.spell_tier}"
            return {
                "action": "spell_on_npc",
                "weakness": weakness,
                "spell": spell_name,
                "prefer_autocast": False,  # Charter v6.11: manual spell_on_npc for rapid elemental shifts
            }
        if weakness == "melee":
            # Orange phase: skip melee at 37 HP (wait protected!)
            return {"action": "wait_protected", "weakness": "melee", "reason": "skip_orange_melee_phase_at_low_hp", "prefer_autocast": False}
        if weakness == "ranged":
            if self.has_validated_ranged_switch:
                return {"action": "ranged_attack_npc", "weakness": "ranged", "prefer_autocast": False}
            return {"action": "wait_protected", "weakness": "ranged", "reason": "wait_protected_green_ranged_phase", "prefer_autocast": False}
        return {"action": "wait_protected", "weakness": weakness, "prefer_autocast": False}

    def step(
        self,
        *,
        in_chamber: bool,
        player_tile: Optional[Tile],
        boss_tile: Optional[Tile],
        boss_npc_id: Optional[int] = None,
        boss_dead: bool = False,
        active_prayers: Sequence[str] = (),
        hp: int = 37,
        prayer: int = 43,
        inventory: Sequence[Mapping[str, Any]] = (),
        has_los: bool = True,
        telemetry_age_ticks: int = 0,
        now_mono: float = 0.0,
        atlas_safespot_source: Optional[str] = None,
    ) -> StepDecision:
        if boss_dead and in_chamber:
            self.hold_active = False
            self.state = "COMPLETED"
            return StepDecision(self.state, "complete", "dagannoth_mother_defeated")

        prayer_doses = count_prayer_doses(inventory)
        food_ok = has_food(inventory)
        escape_ok = has_escape_item(inventory)
        missiles_on = is_prayer_settled(active_prayers, "missiles")
        melee_on = is_prayer_settled(active_prayers, "melee")

        # Global emergency retreat check from any active combat state
        if in_chamber and (
            (prayer <= 6 and prayer_doses == 0)
            or (hp <= 14 and not food_ok)
        ):
            self.hold_active = False
            self.state = "RETREAT"
            return StepDecision(
                self.state,
                "emergency_retreat",
                "supplies_exhausted_retreat",
                {"hp": hp, "prayer": prayer, "prayer_doses": prayer_doses, "has_food": food_ok},
            )

        if self.state == "PRECHECK":
            missing: List[str] = []
            if prayer_doses < self.min_prayer_doses:
                missing.append(f"prayer_doses:{prayer_doses}<{self.min_prayer_doses}")
            if not food_ok:
                missing.append("food")
            if not escape_ok:
                missing.append("one_click_escape")
            if atlas_safespot_source in ("safe_1x1", "safe_2x2") and not atlas_safespot_allowed_for_boss(self.NPC_SIZE):
                missing.append("forbidden_atlas_1x1_2x2_safespot_for_size3_boss")
            if missing:
                return StepDecision(
                    "PRECHECK",
                    "block_precheck",
                    "precheck_failed",
                    {"missing": missing},
                )
            self.state = "ARM"

        if self.state == "ARM":
            if not missiles_on:
                return StepDecision(
                    "ARM",
                    "arm_prayer",
                    "verify_protect_missiles_before_ladder_descent",
                    {"prayer": "missiles", "block_entry": not in_chamber},
                )
            if not in_chamber:
                return StepDecision(
                    "ARM",
                    "descend_ladder",
                    "missiles_settled_ready_for_ladder",
                    {"prayer_settled": "missiles"},
                )
            self.state = "ROUTE"

        if self.state == "ROUTE":
            # If no verified melee_block_tile is provided, immediately use kite_anchors fallback!
            if self.melee_block_tile is None or not self.melee_block_verified:
                self.hold_active = False
                self.state = "KITE_FALLBACK"
            else:
                if self.route_started_mono is None:
                    self.route_started_mono = now_mono
                elapsed = max(0.0, now_mono - self.route_started_mono)
                if player_tile == self.melee_block_tile:
                    self.state = "VERIFY"
                elif self.route_attempts >= self.MAX_ROUTE_ATTEMPTS or elapsed >= self.MAX_ROUTE_ACTIVE_SECONDS:
                    self.hold_active = False
                    self.state = "KITE_FALLBACK"
                else:
                    self.route_attempts += 1
                    # Check if 3x3 boss hull blocks direct lure ray; route via kite_anchor first!
                    if (
                        player_tile is not None
                        and boss_tile is not None
                        and ray_blocked_by_hull(player_tile, self.melee_block_tile, boss_tile, self.NPC_SIZE)
                    ):
                        best_anchor = max(
                            self.kite_anchors,
                            key=lambda a: footprint_edge_dist(a, boss_tile, self.NPC_SIZE),
                        )
                        return StepDecision(
                            "ROUTE",
                            "walk_tile",
                            "hull_blocks_direct_lure_ray_route_via_kite_anchor",
                            {
                                "dest_tile": list(best_anchor),
                                "final_melee_block_tile": list(self.melee_block_tile),
                                "arrive": 0,
                                "attempt": self.route_attempts,
                            },
                        )
                    return StepDecision(
                        "ROUTE",
                        "walk_tile",
                        "route_to_melee_block_tile",
                        {
                            "dest_tile": list(self.melee_block_tile),
                            "arrive": 0,
                            "attempt": self.route_attempts,
                        },
                    )

        if self.state == "VERIFY":
            if player_tile is None or self.melee_block_tile is None or player_tile != self.melee_block_tile:
                self.hold_active = False
                self.state = "KITE_FALLBACK"
            elif boss_tile is not None and footprint_edge_dist(player_tile, boss_tile, self.NPC_SIZE) < 2:
                self.hold_active = False
                self.state = "KITE_FALLBACK"
            elif not missiles_on:
                return StepDecision(
                    "VERIFY",
                    "arm_prayer",
                    "ensure_protect_missiles_at_melee_block_tile",
                    {"prayer": "missiles"},
                )
            else:
                self.hold_active = True
                self.state = "HOLD"

        if self.state == "HOLD":
            if player_tile is None or self.melee_block_tile is None or player_tile != self.melee_block_tile:
                self.hold_active = False
                self.state = "KITE_FALLBACK"
            elif boss_tile is not None and footprint_edge_dist(player_tile, boss_tile, self.NPC_SIZE) < 2:
                self.hold_active = False
                self.state = "KITE_FALLBACK"
            else:
                if not missiles_on:
                    return StepDecision(
                        "HOLD",
                        "arm_prayer",
                        "hold_requires_protect_missiles_never_drop",
                        {"prayer": "missiles", "kite_anchors_disabled": True},
                    )
                phase = self.resolve_phase_action(boss_npc_id)
                if phase["action"] != "spell_on_npc":
                    return StepDecision(
                        "HOLD",
                        phase["action"],
                        str(phase.get("reason") or "phase_wait_protected"),
                        {**phase, "kite_anchors_disabled": True, "hold_active": True},
                    )
                if boss_tile is not None:
                    safe, why, dist = verify_hold_cast_safe(
                        player_tile,
                        boss_tile,
                        npc_size=self.NPC_SIZE,
                        max_range=10,
                        min_safe_dist=2,
                        has_los=has_los,
                        telemetry_age_ticks=telemetry_age_ticks,
                    )
                    if not safe:
                        return StepDecision(
                            "HOLD",
                            "wait_hold_cast_blocked",
                            why,
                            {"edge_dist": dist, "kite_anchors_disabled": True, "hold_active": True},
                        )
                return StepDecision(
                    "HOLD",
                    "spell_on_npc",
                    "hold_manual_elemental_cast",
                    {**phase, "kite_anchors_disabled": True, "hold_active": True},
                )

        # KITE_FALLBACK: bounded movement between kite_anchors when melee_block_tile is unverified/blocked
        if self.state == "KITE_FALLBACK":
            if player_tile is not None and boss_tile is not None:
                dist = footprint_edge_dist(player_tile, boss_tile, self.NPC_SIZE)
                if dist < 2:
                    if not melee_on:
                        return StepDecision("KITE_FALLBACK", "arm_prayer", "melee_range_protect_melee", {"prayer": "melee"})
                    best_anchor = max(
                        self.kite_anchors,
                        key=lambda a: footprint_edge_dist(a, boss_tile, self.NPC_SIZE),
                    )
                    return StepDecision(
                        "KITE_FALLBACK",
                        "walk_tile",
                        "kite_away_from_3x3_melee_hull",
                        {"dest_tile": list(best_anchor), "edge_dist": dist},
                    )
            if not missiles_on:
                return StepDecision("KITE_FALLBACK", "arm_prayer", "kite_protect_missiles", {"prayer": "missiles"})
            phase = self.resolve_phase_action(boss_npc_id)
            return StepDecision(
                "KITE_FALLBACK",
                phase["action"],
                str(phase.get("reason") or "kite_manual_elemental_cast"),
                {**phase, "hold_active": False},
            )

        return StepDecision(self.state, "wait_protected", "noop")


# ---------------------------------------------------------------------------
# 2. Jungle Demon (Monkey Madness I)
# ---------------------------------------------------------------------------


class JungleDemonStateMachine:
    """PRECHECK -> ARM_PRE_SIGIL -> BRIDGE_WAIT -> FINISH -> RETREAT.

    Static in-range safespot tile is FORBIDDEN at 37 HP / 43 Prayer (`safespot_supported=False`).
    """

    NPC_SIZE = 5
    MANDATORY_ENTRY_PRAYER = "magic"
    ALLOW_PRAYER_DROP = False
    SAFESPOT_SUPPORTED = False
    MAGIC_ATTACK_RANGE = 10
    MIN_PRAYER_DOSES = 8  # > 180s prayer reserve at 43 Prayer
    GNOME_WEAKEN_THRESHOLD_HP_PCT = 15.0
    REGEN_RETREAT_THRESHOLD_HP_PCT = 20.0
    MIN_FINISH_PRAYER = 10

    def __init__(
        self,
        *,
        bridge_hold_tile: Tile = (2715, 4565, 0),
        cast_entry_tile: Tile = (2715, 4574, 0),
        melee_block_tile: Optional[Tile] = None,
    ) -> None:
        if melee_block_tile is not None:
            raise ValueError("Jungle Demon forbids static in-range melee_block_tile/safespot_tile (safespot_supported=False)")
        self.bridge_hold_tile = bridge_hold_tile
        self.cast_entry_tile = cast_entry_tile
        self.state: str = "PRECHECK"

    def step(
        self,
        *,
        in_arena: bool,
        player_tile: Optional[Tile],
        boss_tile: Optional[Tile],
        boss_hp_pct: Optional[float],
        boss_dead: bool = False,
        active_prayers: Sequence[str] = (),
        hp: int = 37,
        prayer: int = 43,
        inventory: Sequence[Mapping[str, Any]] = (),
    ) -> StepDecision:
        if boss_dead and in_arena:
            self.state = "COMPLETED"
            return StepDecision(self.state, "complete", "jungle_demon_defeated")

        prayer_doses = count_prayer_doses(inventory)
        food_ok = has_food(inventory)
        escape_ok = has_escape_item(inventory)
        magic_on = is_prayer_settled(active_prayers, "magic")

        if in_arena and ((prayer <= 6 and prayer_doses == 0) or (hp <= 16 and not food_ok)):
            self.state = "RETREAT"
            return StepDecision(
                self.state,
                "emergency_retreat",
                "jungle_demon_supplies_exhausted",
                {"hp": hp, "prayer": prayer, "prayer_doses": prayer_doses},
            )

        if self.state == "PRECHECK":
            missing: List[str] = []
            if prayer_doses < self.MIN_PRAYER_DOSES:
                missing.append(f"prayer_doses:{prayer_doses}<{self.MIN_PRAYER_DOSES}")
            if not food_ok:
                missing.append("food")
            if not escape_ok:
                missing.append("one_click_escape")
            if missing:
                return StepDecision("PRECHECK", "block_precheck", "jungle_demon_precheck_failed", {"missing": missing})
            self.state = "ARM_PRE_SIGIL"

        if self.state == "ARM_PRE_SIGIL":
            if not magic_on:
                return StepDecision(
                    "ARM_PRE_SIGIL",
                    "arm_prayer",
                    "protect_from_magic_required_before_10th_squad_sigil_teleport",
                    {"prayer": "magic", "block_sigil_teleport": True},
                )
            if not in_arena:
                return StepDecision(
                    "ARM_PRE_SIGIL",
                    "activate_10th_squad_sigil",
                    "protect_magic_settled_safe_to_teleport_arena",
                    {"prayer_settled": "magic"},
                )
            self.state = "BRIDGE_WAIT"

        edge_dist = (
            footprint_edge_dist(player_tile, boss_tile, self.NPC_SIZE)
            if (player_tile is not None and boss_tile is not None)
            else None
        )

        if self.state == "BRIDGE_WAIT":
            # Stay out of Jungle Demon's magic range while Gnomes weaken it below 15% HP.
            if edge_dist is not None and edge_dist <= self.MAGIC_ATTACK_RANGE:
                if not magic_on:
                    return StepDecision(
                        "BRIDGE_WAIT",
                        "arm_prayer",
                        "in_magic_range_keep_protect_magic",
                        {"prayer": "magic", "edge_dist": edge_dist},
                    )
                return StepDecision(
                    "BRIDGE_WAIT",
                    "walk_tile",
                    "withdraw_across_bridge_out_of_magic_range",
                    {"dest_tile": list(self.bridge_hold_tile), "edge_dist": edge_dist},
                )
            if boss_hp_pct is not None and boss_hp_pct < self.GNOME_WEAKEN_THRESHOLD_HP_PCT:
                if prayer < self.MIN_FINISH_PRAYER:
                    if prayer_doses > 0:
                        return StepDecision(
                            "BRIDGE_WAIT",
                            "drink_prayer_potion",
                            "top_up_prayer_before_finishing_blow",
                            {"prayer": prayer, "min_finish_prayer": self.MIN_FINISH_PRAYER},
                        )
                    self.state = "RETREAT"
                    return StepDecision("RETREAT", "emergency_retreat", "no_prayer_for_finishing_blow")
                if not magic_on:
                    return StepDecision(
                        "BRIDGE_WAIT",
                        "arm_prayer",
                        "settle_protect_magic_before_stepping_in_for_finish",
                        {"prayer": "magic", "boss_hp_pct": boss_hp_pct},
                    )
                self.state = "FINISH"
            else:
                return StepDecision(
                    "BRIDGE_WAIT",
                    "wait_gnomes_weaken",
                    "waiting_for_gnomes_below_15pct_hp",
                    {"boss_hp_pct": boss_hp_pct, "edge_dist": edge_dist},
                )

        if self.state == "FINISH":
            # Bounded regen recovery: if demon regenerated >= 20% HP, withdraw back to bridge!
            if boss_hp_pct is not None and boss_hp_pct >= self.REGEN_RETREAT_THRESHOLD_HP_PCT:
                self.state = "BRIDGE_WAIT"
                return StepDecision(
                    "BRIDGE_WAIT",
                    "walk_tile",
                    "boss_regenerated_withdraw_to_bridge_hold",
                    {"dest_tile": list(self.bridge_hold_tile), "boss_hp_pct": boss_hp_pct},
                )
            if prayer < self.MIN_FINISH_PRAYER:
                if prayer_doses > 0:
                    return StepDecision("FINISH", "drink_prayer_potion", "restore_prayer_above_10_during_finish", {"prayer": prayer})
                self.state = "RETREAT"
                return StepDecision("RETREAT", "emergency_retreat", "prayer_below_10_no_doses")
            if not magic_on:
                return StepDecision("FINISH", "arm_prayer", "protect_magic_required_during_finish", {"prayer": "magic"})
            if edge_dist is not None and edge_dist < 2:
                return StepDecision(
                    "FINISH",
                    "walk_tile",
                    "step_outside_5x5_melee_hull",
                    {"dest_tile": list(self.cast_entry_tile), "edge_dist": edge_dist},
                )
            if edge_dist is not None and edge_dist > self.MAGIC_ATTACK_RANGE:
                return StepDecision(
                    "FINISH",
                    "walk_tile",
                    "step_into_cast_range_for_finishing_blow",
                    {"dest_tile": list(self.cast_entry_tile), "edge_dist": edge_dist, "boss_hp_pct": boss_hp_pct},
                )
            return StepDecision(
                "FINISH",
                "cast_finishing_blow",
                "magic_settled_and_boss_below_15pct_cast",
                {"boss_hp_pct": boss_hp_pct, "prayer": prayer, "edge_dist": edge_dist},
            )

        return StepDecision(self.state, "emergency_retreat", "terminal_retreat")


# ---------------------------------------------------------------------------
# 3. Elvarg (Dragon Slayer I)
# ---------------------------------------------------------------------------


class ElvargStateMachine:
    """PRECHECK -> ARM -> MELEE_ENGAGE -> RETREAT.

    Static mage safespot is FORBIDDEN (`safespot_supported=False` — triggers continuous
    long-range dragonfire across obstacles!).
    """

    NPC_SIZE = 4
    MANDATORY_ENTRY_PRAYER = "melee"
    ALLOW_PRAYER_DROP = False
    SAFESPOT_SUPPORTED = False
    ANTIFIRE_RENEW_THRESHOLD_S = 15.0

    def __init__(
        self,
        *,
        melee_block_tile: Optional[Tile] = None,
        autonomous_enabled: bool = False,
    ) -> None:
        if melee_block_tile is not None:
            raise ValueError("Elvarg forbids static mage safespot / melee_block_tile (continuous ranged dragonfire)")
        self.autonomous_enabled = bool(autonomous_enabled)
        self.state: str = "PRECHECK"

    def step(
        self,
        *,
        in_lair: bool,
        player_tile: Optional[Tile],
        boss_tile: Optional[Tile],
        boss_dead: bool = False,
        active_prayers: Sequence[str] = (),
        hp: int = 37,
        prayer: int = 43,
        antifire_remaining_s: float = 0.0,
        equipment: Sequence[Mapping[str, Any]] = (),
        inventory: Sequence[Mapping[str, Any]] = (),
    ) -> StepDecision:
        if boss_dead and in_lair:
            self.state = "COMPLETED"
            return StepDecision(self.state, "complete", "elvarg_defeated")

        shield_equipped = has_equipped_anti_dragon_shield(equipment)
        bad_2h = find_equipped_two_handed(equipment)
        antifire_doses = count_antifire_doses(inventory)
        prayer_doses = count_prayer_doses(inventory)
        food_ok = has_food(inventory)
        escape_ok = has_escape_item(inventory)
        melee_on = is_prayer_settled(active_prayers, "melee")

        # Hard survival invariant inside lair: missing shield or expiring antifire with 0 doses -> immediate RETREAT!
        if in_lair:
            if not shield_equipped:
                self.state = "RETREAT"
                return StepDecision("RETREAT", "emergency_retreat", "anti_dragon_shield_unequipped_retreat")
            if antifire_remaining_s <= self.ANTIFIRE_RENEW_THRESHOLD_S and antifire_doses <= 0:
                self.state = "RETREAT"
                return StepDecision(
                    "RETREAT",
                    "emergency_retreat",
                    "antifire_expiring_with_zero_doses_bounded_retreat",
                    {"antifire_remaining_s": antifire_remaining_s},
                )
            if (prayer <= 6 and prayer_doses == 0) or (hp <= 15 and not food_ok):
                self.state = "RETREAT"
                return StepDecision("RETREAT", "emergency_retreat", "elvarg_supplies_exhausted")

        if self.state == "PRECHECK":
            missing: List[str] = []
            if not shield_equipped:
                missing.append("equipped_anti_dragon_shield")
            if bad_2h is not None:
                missing.append(f"two_handed_weapon_forbidden:{bad_2h}")
            if antifire_remaining_s <= self.ANTIFIRE_RENEW_THRESHOLD_S and antifire_doses <= 0:
                missing.append("antifire_potion_or_active_antifire")
            if not food_ok:
                missing.append("food")
            if not escape_ok:
                missing.append("one_click_escape")
            if missing:
                return StepDecision("PRECHECK", "block_precheck", "elvarg_pre_wall_gate_blocked", {"missing": missing})
            self.state = "ARM"

        if self.state == "ARM":
            if antifire_remaining_s <= self.ANTIFIRE_RENEW_THRESHOLD_S:
                if antifire_doses > 0:
                    return StepDecision("ARM", "drink_antifire", "drink_antifire_before_wall", {"antifire_remaining_s": antifire_remaining_s})
                return StepDecision("ARM", "block_precheck", "antifire_required_before_wall")
            if not melee_on:
                return StepDecision("ARM", "arm_prayer", "settle_protect_melee_before_wall", {"prayer": "melee"})
            if not in_lair:
                return StepDecision(
                    "ARM",
                    "climb_over_wall",
                    "shield_antifire_and_protect_melee_verified",
                    {"prayer_settled": "melee", "antifire_remaining_s": antifire_remaining_s},
                )
            self.state = "MELEE_ENGAGE"

        if self.state == "MELEE_ENGAGE":
            if antifire_remaining_s <= self.ANTIFIRE_RENEW_THRESHOLD_S:
                if antifire_doses > 0:
                    return StepDecision(
                        "MELEE_ENGAGE",
                        "drink_antifire",
                        "renew_antifire_before_expiry",
                        {"antifire_remaining_s": antifire_remaining_s, "antifire_doses": antifire_doses},
                    )
                self.state = "RETREAT"
                return StepDecision("RETREAT", "emergency_retreat", "antifire_expired_bounded_retreat")
            if not melee_on:
                return StepDecision("MELEE_ENGAGE", "arm_prayer", "maintain_protect_melee_vs_elvarg", {"prayer": "melee"})
            edge_dist = (
                footprint_edge_dist(player_tile, boss_tile, self.NPC_SIZE)
                if (player_tile is not None and boss_tile is not None)
                else None
            )
            return StepDecision(
                "MELEE_ENGAGE",
                "melee_attack_npc",
                "engage_elvarg_in_melee_range_with_protect_melee",
                {"edge_dist": edge_dist, "antifire_remaining_s": antifire_remaining_s},
            )

        return StepDecision(self.state, "emergency_retreat", "terminal_retreat")


def create_boss_state_machine(
    boss_name: str,
    *,
    melee_block_tile: Optional[Tile] = None,
    melee_block_verified: bool = False,
    spell_tier: str = "Bolt",
    has_validated_ranged_switch: bool = False,
) -> Optional[Any]:
    """Factory returning the encounter-specific Charter v6.11 state machine for supported bosses."""
    key = str(boss_name or "").strip().lower().replace("-", "_").replace(" ", "_")
    if "dagannoth_mother" in key:
        return DagannothMotherStateMachine(
            melee_block_tile=melee_block_tile,
            melee_block_verified=melee_block_verified,
            spell_tier=spell_tier,
            has_validated_ranged_switch=has_validated_ranged_switch,
        )
    if "jungle_demon" in key:
        return JungleDemonStateMachine(melee_block_tile=melee_block_tile)
    if "elvarg" in key:
        return ElvargStateMachine(melee_block_tile=melee_block_tile)
    return None
