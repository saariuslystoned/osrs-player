#!/usr/bin/env python3
"""Deterministic OSRS Multi-Variable Contingency Evaluator.

Pure-Python (<1ms per evaluation), zero external dependencies, strictly
read-only: produces structured verdict dicts, never dispatches input.

Every evaluator returns a canonical verdict dict:
    verdict, variable, severity (0..100), p_survive_without_action,
    ticks_to_lethal (int or None), reason, recommended_action,
    nearest_restore.

Top-level ``evaluate_contingencies(snapshot, *, nearby_npcs, task_context)``
runs all six evaluators and returns the highest-severity actionable verdict
plus all per-variable verdicts.

Snapshot schema (all keys optional; missing keys default to safe-no-op where
sensible so partial RPC telemetry never crashes the guard):
  prayer, max_prayer, prayer_doses, protect_active, hp, max_hp,
  food_total_heal, food_count, in_combat, poison_damage, antipoison_doses,
  in_desert, waterskin_sips, has_knife_for_cactus, run_energy,
  stamina_doses, weight_kg, remaining_walk_tiles, escape_teles,
  free_inv_slots, ammo_or_rune_casts_left, required_free_slots, y,
  has_escape_tele (alias for escape_teles > 0).
``nearby_npcs``: list of {name, max_hit, aggressive, dist} dicts.
``task_context``: {requires_combat, is_safe_area, needs_pickup, is_boss,
requires_escape}.
"""

from __future__ import annotations

import math
from typing import Any, Dict, List, Mapping, Optional, Sequence

# Canonical verdicts
CONTINUE_SAFE = "CONTINUE_SAFE"
CONSUME_NOW = "CONSUME_NOW"
DETOUR_RESTORE = "DETOUR_RESTORE"
RETREAT_RESTOCK = "RETREAT_RESTOCK"
EMERGENCY_TELE = "EMERGENCY_TELE"

VERDICT_ORDER = (CONTINUE_SAFE, CONSUME_NOW, DETOUR_RESTORE, RETREAT_RESTOCK, EMERGENCY_TELE)
_VERDICT_RANK = {v: i for i, v in enumerate(VERDICT_ORDER)}

# Tuning constants (documented so simulation and tests can pin them).
PRAYER_POT_RESTORE = 27        # points restored per prayer potion dose
STAMINA_INSTANT_RESTORE = 2000  # 20% instant restore on the 0..10000 scale
STAMINA_DRAIN_REDUCTION = 0.70  # applies for 200 game ticks
STAMINA_EFFECT_TICKS = 200
RUNNING_TILES_PER_TICK = 2
RUN_COST_PER_TILE = 30         # base run cost per tile
RUN_COST_PER_KG = 5            # extra run cost per kg carried
DESERT_TICKS_PER_HP = 5        # desert heat: ~1 hp per 5 ticks (3.0s)
DESERT_SIP_TICKS = 15          # survival ticks granted per waterskin sip
POISON_CURE_TICKS_PER_DOSE = 100  # antipoison extends survival budget
KO_SEVERITY = 100

FEROX = "Ferox Enclave via Ring of Dueling"
POH = "W330 PoH via House tab"
MONASTERY = "Monastery"
SHANTAY = "Shantay cactus"
BANK = "bank"

VARIABLES = ("prayer", "hp_food", "poison", "desert", "run", "escape")


def _clamp_severity(value: float) -> int:
    return max(0, min(100, int(round(value))))


def _get(snapshot: Mapping[str, Any], key: str, default: Any) -> Any:
    value = snapshot.get(key, default)
    return default if value is None else value


def _bounded_weight(weight_kg: float) -> float:
    if isinstance(weight_kg, bool) or not isinstance(weight_kg, (int, float)):
        return 64.0
    weight = float(weight_kg)
    if not math.isfinite(weight):
        return 64.0
    return max(0.0, min(64.0, weight))


def _agility_value(agility: int) -> float:
    if isinstance(agility, bool) or not isinstance(agility, (int, float)):
        return 1.0
    value = float(agility)
    if not math.isfinite(value):
        return 1.0
    return value


def drain_per_tick(weight_kg: float, agility: int = 26, stamina_active: bool = False) -> int:
    """Post-Jan-2025 run-energy drain per game tick (0..10000 scale)."""
    weight = _bounded_weight(weight_kg)
    agility_value = _agility_value(agility)
    stamina_factor = (1.0 - STAMINA_DRAIN_REDUCTION) if stamina_active else 1.0
    return math.floor(
        (60.0 + 67.0 * weight / 64.0)
        * (1.0 - agility_value / 300.0)
        * stamina_factor
    )


def regen_per_tick(agility: int = 26, graceful: bool = False) -> int:
    """Post-Jan-2025 natural run-energy regeneration per game tick."""
    agility_value = _agility_value(agility)
    graceful_factor = 1.30 if graceful else 1.0
    return math.floor((agility_value / 10.0 + 15.0) * graceful_factor)


def _verdict(
    *,
    verdict: str,
    variable: str,
    severity: float,
    p_survive: float,
    ticks_to_lethal: Optional[int],
    reason: str,
    recommended_action: str,
    nearest_restore: str,
) -> Dict[str, Any]:
    return {
        "verdict": verdict,
        "variable": variable,
        "severity": _clamp_severity(severity),
        "p_survive_without_action": round(max(0.0, min(1.0, float(p_survive))), 4),
        "ticks_to_lethal": ticks_to_lethal,
        "reason": reason,
        "recommended_action": recommended_action,
        "nearest_restore": nearest_restore,
    }


def _hostiles(nearby_npcs: Optional[Sequence[Mapping[str, Any]]]) -> List[Mapping[str, Any]]:
    return [n for n in (nearby_npcs or []) if isinstance(n, Mapping) and bool(n.get("aggressive"))]


class _BadTelemetry(Exception):
    """Present telemetry that cannot be coerced to a finite number."""


def _invalid_verdict(variable: str) -> Dict[str, Any]:
    return _verdict(
        verdict=RETREAT_RESTOCK, variable=variable, severity=90, p_survive=0.0,
        ticks_to_lethal=None, reason=f"invalid_{variable}_telemetry",
        recommended_action="escalate_invalid_telemetry", nearest_restore=POH,
    )


def _fail_closed(variable: str):
    def deco(fn):
        def wrapped(*args, **kwargs):
            try:
                return fn(*args, **kwargs)
            except _BadTelemetry:
                return _invalid_verdict(variable)
        wrapped.__name__ = fn.__name__
        wrapped.__doc__ = fn.__doc__
        return wrapped
    return deco


def _field_raw(snapshot: Mapping[str, Any], key: str, default: Any) -> Any:
    if not isinstance(snapshot, Mapping):
        return default
    value = snapshot.get(key, default)
    return default if value is None else value


def _require_number(value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise _BadTelemetry("telemetry")
    number = float(value)
    if not math.isfinite(number):
        raise _BadTelemetry("telemetry")
    return number


def _int_field(snapshot: Mapping[str, Any], key: str, default: Any) -> int:
    return int(_require_number(_field_raw(snapshot, key, default)))


def _number_field(snapshot: Mapping[str, Any], key: str, default: Any) -> float:
    return _require_number(_field_raw(snapshot, key, default))


def _max_hit(nearby_npcs: Optional[Sequence[Mapping[str, Any]]]) -> int:
    best = 0
    for npc in nearby_npcs or []:
        if not isinstance(npc, Mapping):
            continue
        best = max(best, _npc_max_hit(npc))
    return best


def _aggro_max_hit(nearby_npcs: Optional[Sequence[Mapping[str, Any]]]) -> int:
    return _max_hit(_hostiles(nearby_npcs))


def _npc_max_hit(npc: Mapping[str, Any]) -> int:
    if "max_hit" not in npc or npc.get("max_hit") is None:
        return 0
    raw = npc.get("max_hit")
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        raise _BadTelemetry("max_hit")
    number = float(raw)
    if not math.isfinite(number) or number < 0:
        raise _BadTelemetry("max_hit")
    return int(number)


def _npc_dist(npc: Mapping[str, Any]) -> Optional[int]:
    """Return the NPC distance in tiles, or None when unknown.

    Supports both the flat contingency schema (``dist``) and the raw
    combat-guard/RPC entities schema (``distance``). Missing distance
    means unknown; callers treat unknown as nearby (conservative).
    """
    for key in ("dist", "distance"):
        raw = npc.get(key)
        if isinstance(raw, bool) or raw is None:
            continue
        if isinstance(raw, (int, float)):
            if not math.isfinite(float(raw)):
                return None
            return int(raw)
    return None


def _is_not_logged_in(snapshot: Mapping[str, Any]) -> bool:
    """True when telemetry proves we are logged out (explicit flag or max_hp<=0).

    Missing keys never trigger this: partial telemetry stays evaluable so
    existing no-op defaults keep working. Non-finite max_hp is not a logout.
    """
    snap = snapshot or {}
    if snap.get("logged_in") is False:
        return True
    if "max_hp" in snap:
        raw = snap.get("max_hp")
        if raw is None or isinstance(raw, bool) or not isinstance(raw, (int, float)):
            return False
        number = float(raw)
        if not math.isfinite(number):
            return False
        if int(number) <= 0:
            return True
    return False


def _not_logged_in_verdict(variable: str) -> Dict[str, Any]:
    return _verdict(
        verdict=CONTINUE_SAFE, variable=variable, severity=0,
        p_survive=1.0, ticks_to_lethal=None,
        reason="not_logged_in",
        recommended_action="continue_task", nearest_restore=POH,
    )


# ---------------------------------------------------------------------------
# 1. Prayer
# ---------------------------------------------------------------------------

@_fail_closed("prayer")
def evaluate_prayer(
    snapshot: Mapping[str, Any],
    *,
    nearby_npcs: Optional[Sequence[Mapping[str, Any]]] = None,
    task_context: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    snap = snapshot or {}
    ctx = task_context or {}
    if _is_not_logged_in(snap):
        return _not_logged_in_verdict("prayer")
    prayer = _int_field(snap, "prayer", 0)
    max_prayer = _int_field(snap, "max_prayer", 99)
    if max_prayer <= 0:
        max_prayer = 99
    doses = _int_field(snap, "prayer_doses", 0)
    protect = bool(_get(snap, "protect_active", False))
    hp = _int_field(snap, "hp", _int_field(snap, "max_hp", 99) or 99)
    in_combat = bool(_get(snap, "in_combat", False))
    requires_combat = bool(ctx.get("requires_combat", False))
    is_safe_area = bool(ctx.get("is_safe_area", ctx.get("safe_quest_area", False)))
    aggro = _hostiles(nearby_npcs)
    aggro_hit = _aggro_max_hit(nearby_npcs)
    threatened = bool(aggro) or requires_combat or in_combat

    # Safe quest area (e.g. Ana's mine in slave robes): non-aggressive NPCs and
    # no combat requirement means zero prayer is fine — never tele.
    if is_safe_area and not aggro and not in_combat and not requires_combat:
        severity = 5 if prayer <= 0 and doses <= 0 else 2
        return _verdict(
            verdict=CONTINUE_SAFE, variable="prayer", severity=severity,
            p_survive=1.0, ticks_to_lethal=None,
            reason="Safe quest area with no aggressive hostiles; prayer is not required.",
            recommended_action="continue_task", nearest_restore=POH,
        )

    if prayer <= 0 and doses <= 0:
        # High-ROI Fix Batch #1: EMERGENCY_TELE for prayer requires an
        # *active lethal threat* only -- in_combat, or an aggressive hostile
        # within <=7 tiles whose max_hit can KO (max_hit >= hp). Requires_combat
        # alone, distant hostiles, or safe wandering with 0 doses must never
        # tele; they continue or detour to restore before engaging instead.
        def _is_lethal(n: Mapping[str, Any]) -> bool:
            dist = _npc_dist(n)
            return (dist is None or dist <= 7) and _npc_max_hit(n) >= hp

        lethal_threat = bool(in_combat) or any(_is_lethal(n) for n in aggro)
        if lethal_threat:
            ticks: Optional[int] = None
            if aggro_hit > 0 and hp > 0:
                ticks = max(1, hp // aggro_hit)
            return _verdict(
                verdict=EMERGENCY_TELE, variable="prayer", severity=KO_SEVERITY,
                p_survive=0.05, ticks_to_lethal=ticks,
                reason="0 prayer and 0 doses under active lethal threat (protect cannot save this hit).",
                recommended_action="teleport_out", nearest_restore=POH,
            )
        # No lethal threat: safe wandering (no nearby aggressive hostile,
        # i.e. none within 10 tiles) continues when no combat task is active
        # and detours only when a combat task is explicitly requested.
        def _is_nearby_aggro(n: Mapping[str, Any]) -> bool:
            dist = _npc_dist(n)
            return dist is None or dist <= 10

        has_nearby_aggro = any(_is_nearby_aggro(n) for n in aggro)
        if not has_nearby_aggro and not requires_combat:
            return _verdict(
                verdict=CONTINUE_SAFE, variable="prayer", severity=5,
                p_survive=1.0, ticks_to_lethal=None,
                reason="0 prayer and 0 doses with no nearby aggressive hostile and no combat task; safe to continue.",
                recommended_action="continue_task", nearest_restore=MONASTERY,
            )
        return _verdict(
            verdict=DETOUR_RESTORE, variable="prayer", severity=70,
            p_survive=0.65, ticks_to_lethal=None,
            reason="0 prayer and 0 doses with no immediate lethal threat; restore before engaging.",
            recommended_action="detour_restore_prayer", nearest_restore=MONASTERY,
        )

    effective = prayer + doses * PRAYER_POT_RESTORE
    if threatened and prayer <= 0 or (prayer <= 5 and doses >= 1):
        return _verdict(
            verdict=CONSUME_NOW, variable="prayer", severity=65,
            p_survive=0.60, ticks_to_lethal=None,
            reason="Prayer at or below floor with a dose available; sip now.",
            recommended_action="drink_prayer_potion", nearest_restore=POH,
        )
    if doses <= 0 and prayer < max_prayer * 0.5:
        if not threatened and prayer > 0:
            # Tuned (CRN seed 20261127): mid-range prayer out of combat is a
            # restore-at-next-checkpoint note. Burning a Monastery detour here
            # was a false retreat; prayer at 0 still detours (below).
            frac_low = prayer / max_prayer if max_prayer else 1.0
            return _verdict(
                verdict=CONTINUE_SAFE, variable="prayer", severity=25,
                p_survive=0.85, ticks_to_lethal=None,
                reason=f"No doses but prayer {prayer}/{max_prayer} out of combat; restore later.",
                recommended_action="continue_task", nearest_restore=MONASTERY,
            )
        severity = 65 if threatened else 45
        return _verdict(
            verdict=DETOUR_RESTORE, variable="prayer", severity=severity,
            p_survive=0.55 if threatened else 0.80, ticks_to_lethal=None,
            reason=f"No prayer doses and prayer below half ({prayer}/{max_prayer}).",
            recommended_action="detour_restore_prayer", nearest_restore=MONASTERY,
        )
    frac = prayer / max_prayer if max_prayer else 1.0
    if prayer < max_prayer * 0.3 and threatened:
        return _verdict(
            verdict=CONSUME_NOW, variable="prayer", severity=55,
            p_survive=0.70, ticks_to_lethal=None,
            reason=f"Low prayer under threat ({prayer}/{max_prayer}).",
            recommended_action="drink_prayer_potion", nearest_restore=POH,
        )
    severity = 10 + (1.0 - frac) * 30 if threatened else 5
    p = 0.95 if threatened else 1.0
    if effective <= 0:  # pragma: no cover - defensive
        p = 0.5
    return _verdict(
        verdict=CONTINUE_SAFE, variable="prayer", severity=severity,
        p_survive=p, ticks_to_lethal=None,
        reason=f"Prayer sufficient ({prayer}/{max_prayer}, {doses} doses).",
        recommended_action="continue_task", nearest_restore=MONASTERY,
    )


# ---------------------------------------------------------------------------
# 2. HP & food
# ---------------------------------------------------------------------------

@_fail_closed("hp_food")
def evaluate_hp_food(
    snapshot: Mapping[str, Any],
    *,
    nearby_npcs: Optional[Sequence[Mapping[str, Any]]] = None,
    task_context: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    snap = snapshot or {}
    if _is_not_logged_in(snap):
        return _not_logged_in_verdict("hp_food")
    max_hp = _int_field(snap, "max_hp", 99)
    if max_hp <= 0:
        max_hp = 99
    hp = _int_field(snap, "hp", max_hp)
    food_heal = _int_field(snap, "food_total_heal", 0)
    food_count = _int_field(snap, "food_count", 0)
    in_combat = bool(_get(snap, "in_combat", False))
    aggro = _hostiles(nearby_npcs)
    hit = _aggro_max_hit(nearby_npcs) or _max_hit(nearby_npcs)
    engaged = in_combat or bool(aggro)
    total = hp + food_heal

    if engaged and hit > 0:
        ticks_to_lethal: Optional[int] = max(1, total // hit) if hit > 0 else None
        # One-hit KO even after eating everything -> emergency.
        if hit >= total:
            return _verdict(
                verdict=EMERGENCY_TELE, variable="hp_food", severity=KO_SEVERITY,
                p_survive=0.10, ticks_to_lethal=1,
                reason=f"One-hit KO: max_hit {hit} >= hp+food {total}.",
                recommended_action="teleport_out", nearest_restore=POH,
            )
        if hp <= hit:
            return _verdict(
                verdict=CONSUME_NOW, variable="hp_food", severity=85,
                p_survive=0.45, ticks_to_lethal=ticks_to_lethal,
                reason=f"Next hit can KO (hp {hp} <= max_hit {hit}); eat immediately.",
                recommended_action="eat_food", nearest_restore=POH,
            )
        if total <= hit * 3:
            return _verdict(
                verdict=CONSUME_NOW, variable="hp_food", severity=75,
                p_survive=0.55, ticks_to_lethal=ticks_to_lethal,
                reason=f"Chip budget critical: hp+food {total} vs max_hit {hit}.",
                recommended_action="eat_food", nearest_restore=POH,
            )
        return _verdict(
            verdict=CONSUME_NOW if hp < max_hp * 0.5 else CONTINUE_SAFE,
            variable="hp_food", severity=55 if hp < max_hp * 0.5 else 25,
            p_survive=0.75 if hp < max_hp * 0.5 else 0.95,
            ticks_to_lethal=ticks_to_lethal,
            reason=f"In combat with chip budget {ticks_to_lethal} hits.",
            recommended_action="eat_food" if hp < max_hp * 0.5 else "continue_task",
            nearest_restore=POH,
        )

    if not engaged:
        if hp == 0:
            return _verdict(
                verdict=EMERGENCY_TELE, variable="hp_food", severity=KO_SEVERITY,
                p_survive=0.02, ticks_to_lethal=0,
                reason="HP at 0.",
                recommended_action="teleport_out", nearest_restore=POH,
            )
        if hp < max_hp * 0.25 and food_count >= 1:
            return _verdict(
                verdict=CONSUME_NOW, variable="hp_food", severity=50,
                p_survive=0.95, ticks_to_lethal=None,
                reason=f"Wounded out of combat ({hp}/{max_hp}); eat to full.",
                recommended_action="eat_food", nearest_restore=BANK,
            )
        if hp < max_hp * 0.5 and food_heal > 0:
            return _verdict(
                verdict=CONSUME_NOW, variable="hp_food", severity=35,
                p_survive=0.98, ticks_to_lethal=None,
                reason=f"Mid HP ({hp}/{max_hp}); top up before next fight.",
                recommended_action="eat_food", nearest_restore=BANK,
            )
        if hp < max_hp * 0.5 and food_count == 0:
            # Tuned (CRN seed 20261127): out of combat mid-HP with no food is
            # stable (HP does not tick down) -- eat at the next shop/bank
            # instead of a front-door retreat. Engaged mid-HP is handled by
            # the combat branch above and still retreats/consumes.
            return _verdict(
                verdict=CONTINUE_SAFE, variable="hp_food", severity=25,
                p_survive=0.95, ticks_to_lethal=None,
                reason=f"Mid HP ({hp}/{max_hp}) out of combat with no food; eat soon.",
                recommended_action="continue_task", nearest_restore=BANK,
            )
        return _verdict(
            verdict=CONTINUE_SAFE, variable="hp_food", severity=10,
            p_survive=0.99, ticks_to_lethal=None,
            reason=f"HP healthy ({hp}/{max_hp}).",
            recommended_action="continue_task", nearest_restore=BANK,
        )
    # Engaged but no hostile max_hit (e.g. safespot) -> safe-ish.
    return _verdict(
        verdict=CONTINUE_SAFE, variable="hp_food", severity=15,
        p_survive=0.95, ticks_to_lethal=None,
        reason="In combat but no damaging hostiles nearby.",
        recommended_action="continue_task", nearest_restore=POH,
    )


# ---------------------------------------------------------------------------
# 3. Poison / venom
# ---------------------------------------------------------------------------

@_fail_closed("poison")
def evaluate_poison(
    snapshot: Mapping[str, Any],
    *,
    nearby_npcs: Optional[Sequence[Mapping[str, Any]]] = None,
    task_context: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    snap = snapshot or {}
    if _is_not_logged_in(snap):
        return _not_logged_in_verdict("poison")
    dmg = _int_field(snap, "poison_damage", 0)
    doses = _int_field(snap, "antipoison_doses", 0)
    max_hp = _int_field(snap, "max_hp", 99)
    if max_hp <= 0:
        max_hp = 99
    hp = _int_field(snap, "hp", max_hp)
    food_heal = _int_field(snap, "food_total_heal", 0)
    if dmg <= 0:
        return _verdict(
            verdict=CONTINUE_SAFE, variable="poison", severity=2,
            p_survive=1.0, ticks_to_lethal=None,
            reason="No poison/venom active.",
            recommended_action="continue_task", nearest_restore=FEROX,
        )
    ticks = max(0, (hp + food_heal) // dmg)
    # Antipoison cures: survival budget extends; verdict becomes consume-now.
    if doses > 0:
        return _verdict(
            verdict=CONSUME_NOW, variable="poison", severity=70,
            p_survive=0.85, ticks_to_lethal=ticks,
            reason=f"Poisoned ({dmg}/tick) with antipoison available; {ticks} ticks to lethal.",
            recommended_action="drink_antipoison", nearest_restore=FEROX,
        )
    # No cure in bag: exact countdown drives detour (pool) vs emergency (tele).
    if ticks <= 10:
        return _verdict(
            verdict=EMERGENCY_TELE, variable="poison", severity=95,
            p_survive=0.15, ticks_to_lethal=ticks,
            reason=f"Poisoned, no antipoison, {ticks} ticks to lethal.",
            recommended_action="teleport_out", nearest_restore=FEROX,
        )
    if ticks <= 25:
        return _verdict(
            verdict=DETOUR_RESTORE, variable="poison", severity=80,
            p_survive=0.50, ticks_to_lethal=ticks,
            reason=f"Poisoned, no antipoison, {ticks} ticks to lethal; cure at pool.",
            recommended_action="detour_pool_cure", nearest_restore=FEROX,
        )
    # Tuned (CRN seed 20261127): with >25 ticks of poison budget there is time
    # to finish the current step and cure at the next bank/pool -- a retreat
    # now is wasteful. Signal it as an in-place CONSUME (buy antidote soon)
    # instead of a DETOUR so it never outranks a true retreat.
    return _verdict(
        verdict=CONSUME_NOW, variable="poison", severity=45,
        p_survive=0.85, ticks_to_lethal=ticks,
        reason=f"Poisoned, no antipoison, {ticks} ticks to lethal; antidote soon.",
        recommended_action="buy_antidote_soon", nearest_restore=FEROX,
    )


# ---------------------------------------------------------------------------
# 4. Desert heat
# ---------------------------------------------------------------------------

@_fail_closed("desert")
def evaluate_desert(
    snapshot: Mapping[str, Any],
    *,
    nearby_npcs: Optional[Sequence[Mapping[str, Any]]] = None,
    task_context: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    snap = snapshot or {}
    if _is_not_logged_in(snap):
        return _not_logged_in_verdict("desert")
    if not bool(_get(snap, "in_desert", False)):
        return _verdict(
            verdict=CONTINUE_SAFE, variable="desert", severity=2,
            p_survive=1.0, ticks_to_lethal=None,
            reason="Not in the desert.",
            recommended_action="continue_task", nearest_restore=SHANTAY,
        )
    sips = _int_field(snap, "waterskin_sips", 0)
    knife = bool(_get(snap, "has_knife_for_cactus", False))
    max_hp = _int_field(snap, "max_hp", 99)
    if max_hp <= 0:
        max_hp = 99
    hp = _int_field(snap, "hp", max_hp)
    food_heal = _int_field(snap, "food_total_heal", 0)
    total_hp_budget = hp + food_heal
    ticks = sips * DESERT_SIP_TICKS + total_hp_budget * DESERT_TICKS_PER_HP

    if sips > 0:
        # Healthy heat budget: keep sipping in place (CONSUME), never detour.
        # Threshold 60 ticks (~36s) preserved from CRN baseline; raising it
        # only converts cheap in-place CONSUMEs into retreats.
        if ticks > 60:
            return _verdict(
                verdict=CONTINUE_SAFE, variable="desert", severity=30,
                p_survive=0.90, ticks_to_lethal=ticks,
                reason=f"Desert heat budget {ticks} ticks ({sips} sips).",
                recommended_action="continue_task",
                nearest_restore=SHANTAY,
            )
        return _verdict(
            verdict=CONSUME_NOW, variable="desert", severity=55,
            p_survive=0.65, ticks_to_lethal=ticks,
            reason=f"Desert heat budget only {ticks} ticks ({sips} sips); sustain now.",
            recommended_action="eat_food",
            nearest_restore=SHANTAY,
        )
    # No sips left. Tuned (CRN seed 20261127): a healthy food-inflated budget
    # (>=300 ticks, ~3 min) is survivable to the next checkpoint -- walking it
    # out is cheaper than a false retreat. Detour/tele only on tight budgets.
    if knife:
        if ticks > 300:
            return _verdict(
                verdict=CONTINUE_SAFE, variable="desert", severity=15,
                p_survive=0.97, ticks_to_lethal=ticks,
                reason=f"No sips but {ticks} ticks of heat budget; cactus refill can wait.",
                recommended_action="continue_task", nearest_restore=SHANTAY,
            )
        return _verdict(
            verdict=DETOUR_RESTORE, variable="desert", severity=65,
            p_survive=0.70, ticks_to_lethal=ticks,
            reason=f"No waterskin sips; {ticks} ticks to lethal but knife enables cactus refill.",
            recommended_action="detour_shantay_cactus", nearest_restore=SHANTAY,
        )
    if ticks <= 30:
        return _verdict(
            verdict=EMERGENCY_TELE, variable="desert", severity=90,
            p_survive=0.20, ticks_to_lethal=ticks,
            reason=f"No sips, no knife, {ticks} ticks to desert-heat lethal.",
            recommended_action="teleport_out", nearest_restore=POH,
        )
    if ticks > 300:
        return _verdict(
            verdict=CONTINUE_SAFE, variable="desert", severity=15,
            p_survive=0.97, ticks_to_lethal=ticks,
            reason=f"No sips and no knife but {ticks} ticks of heat budget; ride it out.",
            recommended_action="continue_task", nearest_restore=POH,
        )
    return _verdict(
        verdict=DETOUR_RESTORE, variable="desert", severity=70,
        p_survive=0.60, ticks_to_lethal=ticks,
        reason=f"No sips and no knife; {ticks} ticks to lethal.",
        recommended_action="teleport_out", nearest_restore=POH,
    )


# ---------------------------------------------------------------------------
# 5. Run energy / stamina / weight
# ---------------------------------------------------------------------------

@_fail_closed("run")
def evaluate_run(
    snapshot: Mapping[str, Any],
    *,
    nearby_npcs: Optional[Sequence[Mapping[str, Any]]] = None,
    task_context: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    snap = snapshot or {}
    if _is_not_logged_in(snap):
        return _not_logged_in_verdict("run")
    run = _int_field(snap, "run_energy", 10000)
    stamina = _int_field(snap, "stamina_doses", 0)
    weight = _number_field(snap, "weight_kg", 0.0)
    agility = _int_field(snap, "agility", 26)
    tiles = _int_field(snap, "remaining_walk_tiles", 0)
    if tiles <= 0:
        return _verdict(
            verdict=CONTINUE_SAFE, variable="run", severity=2,
            p_survive=1.0, ticks_to_lethal=None,
            reason="No walking remaining.",
            recommended_action="continue_task", nearest_restore=FEROX,
        )
    drain = drain_per_tick(weight, agility)
    ticks_needed = math.ceil(tiles / RUNNING_TILES_PER_TICK)
    total_cost = ticks_needed * drain
    # A dose contributes its 20% instant restore plus the energy saved by the
    # 70% drain reduction over its 200-tick active window. Cap the reduction
    # contribution to the path's remaining running ticks.
    stamina_ticks = min(ticks_needed, STAMINA_EFFECT_TICKS)
    effective_stamina_gain = (
        STAMINA_INSTANT_RESTORE
        + math.floor(drain * STAMINA_DRAIN_REDUCTION * stamina_ticks)
    )
    available = run + stamina * effective_stamina_gain
    if available >= total_cost:
        severity = 10 if available < total_cost * 1.5 else 5
        return _verdict(
            verdict=CONTINUE_SAFE, variable="run", severity=severity,
            p_survive=0.98, ticks_to_lethal=None,
            reason=f"Run budget {available} covers {total_cost:.0f} needed ({tiles} tiles at {weight:.1f}kg, agility {agility}).",
            recommended_action="continue_task", nearest_restore=FEROX,
        )
    shortfall = total_cost - available
    if stamina > 0:
        return _verdict(
            verdict=CONSUME_NOW, variable="run", severity=60,
            p_survive=0.70, ticks_to_lethal=None,
            reason=f"Run shortfall {shortfall:.0f} with stamina available ({effective_stamina_gain}/dose); sip now.",
            recommended_action="drink_stamina", nearest_restore=FEROX,
        )
    engaged_run = bool(_get(snap, "in_combat", False)) or bool(_hostiles(nearby_npcs))
    if weight >= 20.0:
        if not engaged_run:
            # Tuned: overweight out of combat is slow, not lethal -- walk it.
            return _verdict(
                verdict=CONTINUE_SAFE, variable="run", severity=25,
                p_survive=0.97, ticks_to_lethal=None,
                reason=f"Overweight ({weight:.1f}kg) shortfall {shortfall:.0f} but not engaged; walk it out.",
                recommended_action="continue_task", nearest_restore=BANK,
            )
        return _verdict(
            verdict=RETREAT_RESTOCK, variable="run", severity=75,
            p_survive=0.55, ticks_to_lethal=None,
            reason=f"Overweight ({weight:.1f}kg) and run shortfall {shortfall:.0f}; shed weight/restock.",
            recommended_action="retreat_shed_weight", nearest_restore=BANK,
        )
    # Tuned (CRN seed 20261127): out of combat a run shortfall is a time cost,
    # not a death risk -- walk it. Only detour to restore run when danger is
    # actually engaged (in combat or aggressive hostiles nearby), and even
    # then a small gap is walked: only a deep shortfall justifies a detour.
    engaged = engaged_run
    if not engaged or shortfall < 3000:
        return _verdict(
            verdict=CONTINUE_SAFE, variable="run", severity=20,
            p_survive=0.97, ticks_to_lethal=None,
            reason=f"Run shortfall {shortfall:.0f} over {tiles} tiles but not engaged; walk it out.",
            recommended_action="continue_task", nearest_restore=FEROX,
        )
    return _verdict(
        verdict=DETOUR_RESTORE, variable="run", severity=70,
        p_survive=0.60, ticks_to_lethal=None,
        reason=f"Run shortfall {shortfall:.0f} over {tiles} tiles at {weight:.1f}kg while engaged.",
        recommended_action="detour_restore_run", nearest_restore=POH,
    )


# ---------------------------------------------------------------------------
# 6. Escape & quest-item readiness
# ---------------------------------------------------------------------------

@_fail_closed("escape")
def evaluate_escape(
    snapshot: Mapping[str, Any],
    *,
    nearby_npcs: Optional[Sequence[Mapping[str, Any]]] = None,
    task_context: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    snap = snapshot or {}
    ctx = task_context or {}
    if _is_not_logged_in(snap):
        return _not_logged_in_verdict("escape")
    # Absent escape telemetry is not evidence of unreadiness: stay silent so
    # partial snapshots (e.g. prayer-only feeds) don't false-retreat.
    if ("escape_teles" not in snap and "free_inv_slots" not in snap
            and "ammo_or_rune_casts_left" not in snap
            and not ctx.get("is_boss") and not ctx.get("requires_escape")
            and not ctx.get("needs_pickup") and not ctx.get("requires_combat")):
        return _verdict(
            verdict=CONTINUE_SAFE, variable="escape", severity=2,
            p_survive=1.0, ticks_to_lethal=None,
            reason="No escape telemetry provided; assuming ready.",
            recommended_action="continue_task", nearest_restore=BANK,
        )
    teles = _int_field(snap, "escape_teles", 0)
    if "has_escape_tele" in snap and bool(snap.get("has_escape_tele")) and teles == 0:
        teles = 1
    free = _int_field(snap, "free_inv_slots", 28)
    required_default = ctx.get("required_free_slots", 0) or 0
    required = _int_field(snap, "required_free_slots", required_default)
    ammo = _get(snap, "ammo_or_rune_casts_left", None)
    ammo_left: Optional[int] = None
    if ammo is not None:
        ammo_left = int(_require_number(ammo))
    needs_escape = bool(ctx.get("requires_escape", ctx.get("is_boss", False)))
    needs_pickup = bool(ctx.get("needs_pickup", False)) or required > 0
    boss = bool(ctx.get("is_boss", False)) or bool(ctx.get("requires_combat", False))
    # Tuned (CRN seed 20261127): escape/bag readiness is only actionable when
    # danger is engaged or explicitly imminent. Non-combat questing with 0 teles
    # is a restock-soon note (CONTINUE), not a detour -- detouring there is
    # the dominant false-retreat source on partial telemetry.
    in_combat = bool(_get(snap, "in_combat", False))
    engaged = in_combat or bool(_hostiles(nearby_npcs))
    combat_imminent = boss or needs_escape or bool(ctx.get("requires_combat", False))

    if (needs_escape or boss) and teles <= 0:
        if engaged:
            return _verdict(
                verdict=RETREAT_RESTOCK, variable="escape", severity=80,
                p_survive=0.40, ticks_to_lethal=None,
                reason="Engaged in combat/boss with 0 escape teles; do not enter.",
                recommended_action="retreat_restock_escape", nearest_restore=BANK,
            )
        if combat_imminent:
            # Not yet engaged: stocking teles is a pre-engage errand, not a
            # retreat -- continue to the next checkpoint and top up there.
            return _verdict(
                verdict=CONTINUE_SAFE, variable="escape", severity=25,
                p_survive=0.90, ticks_to_lethal=None,
                reason="Boss/combat imminent with 0 escape teles; top up before engaging.",
                recommended_action="continue_task", nearest_restore=BANK,
            )
        return _verdict(
            verdict=CONTINUE_SAFE, variable="escape", severity=10,
            p_survive=0.99, ticks_to_lethal=None,
            reason="No escape teles but no combat imminent; continue questing.",
            recommended_action="continue_task", nearest_restore=BANK,
        )
    if needs_pickup and free < required:
        # Tuned: a full bag only blocks the *next pickup*, not survival.
        # Dropping low-value junk in place (CONSUME) unblocks the task without
        # a full retreat-to-bank; reserve RETREAT_RESTOCK for engaged danger.
        return _verdict(
            verdict=CONSUME_NOW, variable="escape", severity=50,
            p_survive=0.70, ticks_to_lethal=None,
            reason=f"Bag has {free} free slots but pickup needs {required}; drop junk to free space.",
            recommended_action="drop_junk_free_slots", nearest_restore=BANK,
        )
    if teles <= 0 and not boss:
        if engaged or combat_imminent:
            return _verdict(
                verdict=DETOUR_RESTORE, variable="escape", severity=35,
                p_survive=0.90, ticks_to_lethal=None,
                reason="No escape teles though no boss imminently; restock soon.",
                recommended_action="restock_escape", nearest_restore=BANK,
            )
        return _verdict(
            verdict=CONTINUE_SAFE, variable="escape", severity=10,
            p_survive=0.99, ticks_to_lethal=None,
            reason="No escape teles and no combat imminent; note to restock later.",
            recommended_action="continue_task", nearest_restore=BANK,
        )
    if ammo_left is not None and ammo_left <= 0:
        if boss and engaged:
            return _verdict(
                verdict=RETREAT_RESTOCK, variable="escape", severity=70,
                p_survive=0.50, ticks_to_lethal=None,
                reason="No ammo/rune casts remaining while engaged.",
                recommended_action="retreat_restock_ammo", nearest_restore=BANK,
            )
        if engaged or combat_imminent:
            return _verdict(
                verdict=DETOUR_RESTORE, variable="escape", severity=40,
                p_survive=0.80, ticks_to_lethal=None,
                reason="No ammo/rune casts remaining.",
                recommended_action="retreat_restock_ammo", nearest_restore=BANK,
            )
        return _verdict(
            verdict=CONTINUE_SAFE, variable="escape", severity=10,
            p_survive=0.99, ticks_to_lethal=None,
            reason="No ammo/rune casts but no combat imminent; continue.",
            recommended_action="continue_task", nearest_restore=BANK,
        )
    # Tuned: a single tele is still an escape -- detouring to top up from 1
    # to 2 was a nag, not a survival gap. Fall through to CONTINUE below.
    return _verdict(
        verdict=CONTINUE_SAFE, variable="escape", severity=5,
        p_survive=0.99, ticks_to_lethal=None,
        reason=f"Escape ready ({teles} teles, {free} free slots).",
        recommended_action="continue_task", nearest_restore=BANK,
    )


# ---------------------------------------------------------------------------
# Aggregator
# ---------------------------------------------------------------------------

EVALUATORS = {
    "prayer": evaluate_prayer,
    "hp_food": evaluate_hp_food,
    "poison": evaluate_poison,
    "desert": evaluate_desert,
    "run": evaluate_run,
    "escape": evaluate_escape,
}


def evaluate_contingencies(
    snapshot: Mapping[str, Any],
    *,
    nearby_npcs: Optional[Sequence[Mapping[str, Any]]] = None,
    task_context: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    """Run all six evaluators; return highest-severity verdict + all verdicts.

    Returns {"primary": <winning verdict dict>, "all": {var: verdict},
    "verdicts": [<verdicts sorted by (severity, verdict-rank) desc>]}.
    Deterministic: ties broken by verdict rank then variable order (stable).
    """
    results: Dict[str, Dict[str, Any]] = {}
    for name in VARIABLES:
        results[name] = EVALUATORS[name](snapshot, nearby_npcs=nearby_npcs, task_context=task_context)
    ranked = sorted(
        results.values(),
        key=lambda v: (v["severity"], _VERDICT_RANK.get(v["verdict"], 0)),
        reverse=True,
    )
    # noqa: stable tie-break — sorted() is stable so VARIABLES order wins ties.
    return {"primary": ranked[0], "all": results, "verdicts": ranked}
