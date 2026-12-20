#!/usr/bin/env python3
"""Pre-Edge Staged, Non-Bypassable Expedition Admission Gate (Phase 2).

Enforced at the Runner/Actuator boundary for any `DANGER_TIER >= 1` zone,
dungeon (`y >= 6400`), hostile island (e.g. Ape Atoll), wilderness edge,
or quest/PvM boss chamber.

Key Invariants:
  - Pre-edge staging: bounded movement commands MUST stage safely outside the
    danger boundary before committing the single crossing step. Multi-step
    autonomous walks across a danger edge are rejected (`staging_required`).
  - Fail-closed telemetry: unknown or stale (`> max_telemetry_age_ticks`,
    default 5) inventory/equipment/varbit state rejects admission
    (`stale_or_unknown_telemetry`).
  - Survival strictly overrides economic GP floors: missing survival supplies
    divert to restock even when spending crosses a stale or active
    `working_capital_floor_gp` (e.g. stale 12M floor on a 1M post-Bond bank),
    failing closed ONLY if actual liquid GP cannot afford the survival restock.
  - Bounded restock retries: capped at `max_restock_attempts=2` per objective
    so failed restocks can NEVER drain the bank (`mark_inadmissible_escalate`).
  - Preemption re-validation: any `fencing_epoch` jump (P0/P1 preemption)
    re-validates cleanly up to `max_revalidations=3`, then fails closed to
    prevent infinite starvation.
  - Live target NPC HP telemetry binds post-entry (never deadlocks instanced
    boss entry before the boss spawns/loads).

Python 3.12+ stdlib only.
"""
from __future__ import annotations

import math
import re
import sys
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

_TOOLS_DIR = Path(__file__).resolve().parent
if str(_TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(_TOOLS_DIR))

try:
    from .state_ledger import DEFAULT_MAX_AGE_TICKS, StateLedger
except ImportError:  # pragma: no cover - direct script execution
    from state_ledger import DEFAULT_MAX_AGE_TICKS, StateLedger  # type: ignore[no-redef]


DEFAULT_MAX_REVALIDATIONS = 3
DEFAULT_MAX_RESTOCK_ATTEMPTS = 2
AUTOCAST_VARBIT_ID = "276"

_EXCLUDED_FOOD_NAMES = frozenset({
    "dwarven rock cake",
    "locator orb",
    "poison karambwan",
    "raw karambwan",
    "raw monkfish",
    "raw shark",
    "raw salmon",
    "raw trout",
    "raw lobster",
    "raw swordfish",
})

# Standard OSRS solid & combo food heal amounts (HP per unit).
FOOD_HEAL_VALUES: Dict[str, int] = {
    "shrimp": 3,
    "shrimps": 3,
    "anchovies": 1,
    "cooked chicken": 3,
    "cooked meat": 3,
    "sardine": 4,
    "bread": 5,
    "herring": 5,
    "mackerel": 6,
    "trout": 7,
    "cod": 7,
    "pike": 8,
    "salmon": 9,
    "tuna": 10,
    "jug of wine": 11,
    "cake": 4,
    "2/3 cake": 4,
    "slice of cake": 4,
    "lobster": 12,
    "bass": 13,
    "swordfish": 14,
    "potato with butter": 14,
    "potato with cheese": 16,
    "monkfish": 16,
    "cooked karambwan": 18,
    "karambwan": 18,
    "curry": 19,
    "ugthanki kebab": 19,
    "shark": 20,
    "sea turtle": 21,
    "pineapple pizza": 11,
    "manta ray": 22,
    "dark crab": 22,
    "anglerfish": 22,
    "tuna potato": 22,
    "summer pie": 11,
    "cooked moonlight antelope": 26,
}

_FOOD_KEYS_BY_LEN: Tuple[Tuple[str, int], ...] = tuple(
    sorted(FOOD_HEAL_VALUES.items(), key=lambda kv: -len(kv[0]))
)

# Conservative GE unit-cost estimates (GP) for survival restock affordability checks.
UNIT_COST_ESTIMATES_GP: Dict[str, int] = {
    "Monkfish": 450,
    "Shark": 700,
    "Cooked karambwan": 550,
    "Prayer potion(4)": 9_500,
    "Superantipoison(4)": 1_200,
    "Varrock teleport": 600,
    "Teleport to house": 600,
    "Anti-dragon shield": 1_500,
    "Antifire potion(4)": 1_600,
}

_PRAYER_POT_RE = re.compile(
    r"^(prayer potion|super restore|blighted super restore|sanfew serum|moonlight moth mix)\s*\((\d+)\)$",
    re.IGNORECASE,
)
_ANTIPOISON_RE = re.compile(
    r"^(antipoison|superantipoison|antidote\+|antidote\+\+|anti-venom|anti-venom\+|sanfew serum)\s*\((\d+)\)$",
    re.IGNORECASE,
)
_ANTIFIRE_RE = re.compile(
    r"^(extended\s+super\s+antifire|super\s+antifire\s+potion|extended\s+antifire|antifire\s+potion)\s*\((\d+)\)$",
    re.IGNORECASE,
)
_TWO_HANDED_WEAPON_TOKENS = (
    "2h sword",
    "two-handed",
    "godsword",
    "halberd",
    "spear",
    "hasta",
    "shortbow",
    "longbow",
    "crossbow" + "__never_match__",
    "dark bow",
    "crystal bow",
    "greataxe",
    "maul",
    "warhammer" + "__never_match__",
    "elder maul",
    "granite maul",
    "obsidian maul",
    "tzhaar-ket-om",
    "barrelchest anchor",
    "saradomin sword",
    "blessed saradomin sword",
    "colossal blade",
    "claws",
)
_ONE_CLICK_TELE_ACTIONS = frozenset({"break", "empty", "commune", "teleport"})
_ONE_CLICK_TELE_NAMES = (
    "teleport to house",
    "varrock teleport",
    "falador teleport",
    "lumbridge teleport",
    "camelot teleport",
    "ardougne teleport",
    "watchtower teleport",
    "kourend castle teleport",
    "royal seed pod",
    "grand seed pod",
    "ectophial",
    "teleport crystal",
    "teletab",
)


@dataclass(frozen=True)
class TileBounds:
    """Inclusive axis-aligned OSRS tile rectangle (optional plane constraint)."""

    x_min: int
    y_min: int
    x_max: int
    y_max: int
    plane: Optional[int] = None

    def contains(self, tile: Tuple[int, int, int]) -> bool:
        x, y, p = tile
        if self.plane is not None and p != self.plane:
            return False
        return self.x_min <= x <= self.x_max and self.y_min <= y <= self.y_max


@dataclass(frozen=True)
class EncounterContract:
    """Declarative admission contract for a hazardous zone, island, dungeon, or boss."""

    contract_id: str
    display_name: str
    danger_tier: int
    staging_safe_bounds: Tuple[TileBounds, ...]
    danger_bounds: Tuple[TileBounds, ...]
    min_total_healing: int
    min_food_heal_each: int
    require_combo_food: bool
    min_prayer_doses: int
    require_one_click_escape: bool
    require_antipoison: bool
    required_gear_any: Tuple[str, ...] = ()
    require_equipped_gear_any: Tuple[str, ...] = ()
    require_antifire: bool = False
    forbid_two_handed: bool = False
    mandatory_entry_prayer: Optional[str] = None
    require_autocast_varbit: bool = False
    max_telemetry_age_ticks: int = DEFAULT_MAX_AGE_TICKS
    is_portal_edge: bool = False
    max_crossing_step_tiles: int = 6
    live_target_npc_hp_binds_post_entry: bool = True


ENCOUNTER_CONTRACTS: Dict[str, EncounterContract] = {
    "ape_atoll": EncounterContract(
        contract_id="ape_atoll",
        display_name="Ape Atoll (Monkey Madness I)",
        danger_tier=2,
        staging_safe_bounds=(
            TileBounds(2880, 2690, 2945, 2750, 0),  # Crash Island staging
            TileBounds(2380, 9860, 2670, 9920, 0),  # Gnome Hangar (underground)
            TileBounds(2620, 4490, 2670, 4540, 0),  # Gnome Hangar instance
            TileBounds(2435, 3470, 2495, 3520, None),  # Grand Tree
        ),
        danger_bounds=(
            TileBounds(2688, 2688, 2820, 2815, None),  # Ape Atoll island
            TileBounds(2688, 9088, 2820, 9160, None),  # Ape Atoll dungeon/tunnels
        ),
        min_total_healing=160,
        min_food_heal_each=16,
        require_combo_food=True,
        min_prayer_doses=8,
        require_one_click_escape=True,
        require_antipoison=True,
        required_gear_any=(),
        require_autocast_varbit=False,
        max_telemetry_age_ticks=5,
        is_portal_edge=True,
    ),
    "dagannoth_mother": EncounterContract(
        contract_id="dagannoth_mother",
        display_name="Dagannoth Mother (Horror from the Deep)",
        danger_tier=2,
        staging_safe_bounds=(
            TileBounds(2511, 4643, 2522, 4658, 0),  # Safe corridor north of boss door
        ),
        danger_bounds=(
            TileBounds(2511, 4632, 2522, 4642, 0),  # Boss chamber
        ),
        min_total_healing=200,
        min_food_heal_each=16,
        require_combo_food=True,
        min_prayer_doses=8,
        require_one_click_escape=True,
        require_antipoison=False,
        required_gear_any=(
            "staff of air",
            "staff of water",
            "staff of earth",
            "staff of fire",
            "air battlestaff",
            "water battlestaff",
            "earth battlestaff",
            "fire battlestaff",
            "mystic",
            "iban's staff",
            "ancient staff",
        ),
        require_autocast_varbit=True,
        mandatory_entry_prayer="missiles",
        max_telemetry_age_ticks=5,
        is_portal_edge=False,
        max_crossing_step_tiles=6,
    ),
    "agrith_naar": EncounterContract(
        contract_id="agrith_naar",
        display_name="Agrith-Naar (Shadow of the Storm)",
        danger_tier=2,
        staging_safe_bounds=(
            TileBounds(3465, 3075, 3510, 3115, 0),  # Ruins of Uzer surface staging
            TileBounds(2700, 4926, 2765, 4950, 0),  # Basement outer safe vestibule
        ),
        danger_bounds=(
            TileBounds(2700, 4870, 2765, 4925, 0),  # Agrith-Naar ritual chamber
        ),
        min_total_healing=160,
        min_food_heal_each=14,
        require_combo_food=True,
        min_prayer_doses=6,
        require_one_click_escape=True,
        require_antipoison=False,
        required_gear_any=("darklight", "silverlight"),
        require_autocast_varbit=False,
        max_telemetry_age_ticks=5,
        is_portal_edge=True,
    ),
    "jungle_demon": EncounterContract(
        contract_id="jungle_demon",
        display_name="Jungle Demon (Monkey Madness I)",
        danger_tier=3,
        staging_safe_bounds=(
            TileBounds(2435, 3470, 2495, 3520, None),
            TileBounds(2380, 9860, 2670, 9920, 0),
            TileBounds(2620, 4490, 2670, 4540, 0),
        ),
        danger_bounds=(
            TileBounds(2680, 4545, 2750, 4605, None),
        ),
        min_total_healing=220,
        min_food_heal_each=16,
        require_combo_food=True,
        min_prayer_doses=12,
        require_one_click_escape=True,
        require_antipoison=False,
        required_gear_any=(),
        require_autocast_varbit=False,
        mandatory_entry_prayer="magic",
        max_telemetry_age_ticks=5,
        is_portal_edge=True,
    ),
    "chronozon": EncounterContract(
        contract_id="chronozon",
        display_name="Chronozon (Family Crest)",
        danger_tier=2,
        staging_safe_bounds=(
            TileBounds(3075, 9895, 3115, 9919, 0),
        ),
        danger_bounds=(
            TileBounds(3075, 9920, 3105, 9955, 0),
        ),
        min_total_healing=160,
        min_food_heal_each=16,
        require_combo_food=True,
        min_prayer_doses=8,
        require_one_click_escape=True,
        require_antipoison=False,
        required_gear_any=(),
        require_autocast_varbit=True,
        mandatory_entry_prayer="missiles",
        max_telemetry_age_ticks=5,
        is_portal_edge=False,
        max_crossing_step_tiles=6,
    ),
    "kamil": EncounterContract(
        contract_id="kamil",
        display_name="Kamil (Desert Treasure I)",
        danger_tier=3,
        staging_safe_bounds=(
            TileBounds(2850, 3715, 2890, 3744, 0),
        ),
        danger_bounds=(
            TileBounds(2825, 3745, 2905, 3815, 0),
        ),
        min_total_healing=220,
        min_food_heal_each=16,
        require_combo_food=True,
        min_prayer_doses=12,
        require_one_click_escape=True,
        require_antipoison=False,
        required_gear_any=(),
        require_autocast_varbit=True,
        mandatory_entry_prayer="missiles",
        max_telemetry_age_ticks=5,
        is_portal_edge=False,
        max_crossing_step_tiles=6,
    ),
    "damis": EncounterContract(
        contract_id="damis",
        display_name="Damis (Desert Treasure I)",
        danger_tier=3,
        staging_safe_bounds=(
            TileBounds(2615, 5055, 2719, 5115, 0),
            TileBounds(2540, 3430, 2565, 3460, 0),
        ),
        danger_bounds=(
            TileBounds(2720, 5055, 2775, 5115, 0),
        ),
        min_total_healing=200,
        min_food_heal_each=16,
        require_combo_food=True,
        min_prayer_doses=16,
        require_one_click_escape=True,
        require_antipoison=False,
        required_gear_any=("ring of visibility",),
        require_autocast_varbit=False,
        max_telemetry_age_ticks=5,
        is_portal_edge=False,
        max_crossing_step_tiles=6,
    ),
    "fareed": EncounterContract(
        contract_id="fareed",
        display_name="Fareed (Desert Treasure I)",
        danger_tier=2,
        staging_safe_bounds=(
            TileBounds(3280, 9360, 3299, 9395, 0),
            TileBounds(3295, 9340, 3330, 9359, 0),
        ),
        danger_bounds=(
            TileBounds(3300, 9360, 3330, 9395, 0),
        ),
        min_total_healing=180,
        min_food_heal_each=16,
        require_combo_food=True,
        min_prayer_doses=8,
        require_one_click_escape=True,
        require_antipoison=False,
        required_gear_any=("ice gloves",),
        require_autocast_varbit=False,
        max_telemetry_age_ticks=5,
        is_portal_edge=False,
        max_crossing_step_tiles=6,
    ),
    "dessous": EncounterContract(
        contract_id="dessous",
        display_name="Dessous (Desert Treasure I)",
        danger_tier=2,
        staging_safe_bounds=(
            TileBounds(3545, 3385, 3561, 3420, 0),
            TileBounds(3562, 3413, 3585, 3430, 0),
        ),
        danger_bounds=(
            TileBounds(3562, 3395, 3580, 3412, 0),
        ),
        min_total_healing=180,
        min_food_heal_each=16,
        require_combo_food=True,
        min_prayer_doses=8,
        require_one_click_escape=True,
        require_antipoison=False,
        required_gear_any=(),
        require_autocast_varbit=False,
        max_telemetry_age_ticks=5,
        is_portal_edge=False,
        max_crossing_step_tiles=6,
    ),
    "elvarg": EncounterContract(
        contract_id="elvarg",
        display_name="Elvarg (Dragon Slayer I)",
        danger_tier=2,
        staging_safe_bounds=(
            TileBounds(2830, 9620, 2844, 9655, 0),
            TileBounds(2845, 9651, 2865, 9670, 0),
        ),
        danger_bounds=(
            TileBounds(2845, 9625, 2865, 9650, 0),
        ),
        min_total_healing=180,
        min_food_heal_each=14,
        require_combo_food=False,
        min_prayer_doses=4,
        require_one_click_escape=True,
        require_antipoison=False,
        required_gear_any=(
            "anti-dragon shield",
            "dragonfire shield",
            "dragonfire ward",
            "ancient wyvern shield",
        ),
        require_equipped_gear_any=(
            "anti-dragon shield",
            "dragonfire shield",
            "dragonfire ward",
            "ancient wyvern shield",
        ),
        require_antifire=True,
        forbid_two_handed=True,
        mandatory_entry_prayer="melee",
        require_autocast_varbit=False,
        max_telemetry_age_ticks=5,
        is_portal_edge=False,
        max_crossing_step_tiles=6,
    ),
    "generic_dungeon": EncounterContract(
        contract_id="generic_dungeon",
        display_name="Generic Underground Dungeon (y >= 6400)",
        danger_tier=1,
        staging_safe_bounds=(
            TileBounds(0, 0, 16383, 6399, None),
        ),
        danger_bounds=(
            TileBounds(0, 6400, 16383, 16383, None),
        ),
        min_total_healing=100,
        min_food_heal_each=12,
        require_combo_food=False,
        min_prayer_doses=4,
        require_one_click_escape=True,
        require_antipoison=False,
        required_gear_any=(),
        require_autocast_varbit=False,
        max_telemetry_age_ticks=5,
        is_portal_edge=True,
    ),
    "wilderness": EncounterContract(
        contract_id="wilderness",
        display_name="Wilderness (North of Ditch y >= 3521)",
        danger_tier=3,
        staging_safe_bounds=(
            TileBounds(2944, 3510, 3392, 3520, 0),
        ),
        danger_bounds=(
            TileBounds(2944, 3521, 3392, 3967, 0),
        ),
        min_total_healing=180,
        min_food_heal_each=16,
        require_combo_food=True,
        min_prayer_doses=4,
        require_one_click_escape=True,
        require_antipoison=False,
        required_gear_any=(),
        require_autocast_varbit=False,
        max_telemetry_age_ticks=5,
        is_portal_edge=False,
        max_crossing_step_tiles=4,
    ),
}


@dataclass(frozen=True)
class AdmissionDecision:
    """Structured admission verdict returned by `evaluate_crossing_admission`."""

    admitted: bool
    action: str  # allow_crossing | stage_at_edge | refresh_telemetry | divert_restock | mark_inadmissible_escalate
    reason: str
    contract_id: str
    danger_tier: int
    fencing_epoch: int
    evaluated_tick: int
    revalidation_count: int = 0
    restock_attempts: int = 0
    missing_supplies: Tuple[Dict[str, Any], ...] = ()
    gp_floor_overridden: bool = False
    estimated_restock_cost_gp: int = 0
    post_entry_bindings: Tuple[str, ...] = ()
    diagnostics: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        data = asdict(self)
        data["missing_supplies"] = list(self.missing_supplies)
        data["post_entry_bindings"] = list(self.post_entry_bindings)
        return data


def _parse_tile(raw: Optional[Sequence[int]]) -> Optional[Tuple[int, int, int]]:
    if raw is None or isinstance(raw, (str, bytes)) or len(raw) < 2:
        return None
    try:
        x = int(raw[0])
        y = int(raw[1])
        p = int(raw[2]) if len(raw) >= 3 else 0
    except (TypeError, ValueError):
        return None
    if x < 0 or y < 0 or p < 0 or p > 3:
        return None
    return (x, y, p)


def _in_any_bounds(tile: Tuple[int, int, int], bounds: Sequence[TileBounds]) -> bool:
    return any(b.contains(tile) for b in bounds)


def _chebyshev(a: Tuple[int, int, int], b: Tuple[int, int, int]) -> int:
    return max(abs(a[0] - b[0]), abs(a[1] - b[1]))


def infer_contract_for_crossing(
    player_tile: Optional[Sequence[int]],
    crossing_dest_tile: Optional[Sequence[int]],
) -> Optional[str]:
    """Identify the strictest EncounterContract triggered by a proposed crossing."""
    dest = _parse_tile(crossing_dest_tile)
    if dest is None:
        return None
    src = _parse_tile(player_tile)
    # Check specific boss/island/wilderness contracts ahead of generic_dungeon.
    specific_order = [k for k in ENCOUNTER_CONTRACTS if k != "generic_dungeon"] + ["generic_dungeon"]
    for cid in specific_order:
        contract = ENCOUNTER_CONTRACTS[cid]
        if _in_any_bounds(dest, contract.danger_bounds):
            # Already inside the same contract bounds is not a fresh outer-edge crossing
            # unless caller explicitly asks for contract validation.
            if src is not None and _in_any_bounds(src, contract.danger_bounds):
                return cid
            return cid
    return None


def _item_heal_value(item: Mapping[str, Any]) -> int:
    if item.get("noted"):
        return 0
    name = str(item.get("name") or "").strip().lower()
    if not name or name in _EXCLUDED_FOOD_NAMES:
        return 0
    if name in FOOD_HEAL_VALUES:
        return FOOD_HEAL_VALUES[name]
    for food_key, heal in _FOOD_KEYS_BY_LEN:
        if food_key in name and "raw " not in name and "burnt " not in name and "poison" not in name:
            return heal
    return 0


def _is_combo_food(item: Mapping[str, Any]) -> bool:
    if item.get("noted"):
        return False
    name = str(item.get("name") or "").strip().lower()
    if name in _EXCLUDED_FOOD_NAMES or "raw " in name or "poison" in name:
        return False
    return "karambwan" in name


def _prayer_doses(item: Mapping[str, Any]) -> int:
    if item.get("noted"):
        return 0
    name = str(item.get("name") or "").strip()
    m = _PRAYER_POT_RE.match(name)
    if not m:
        return 0
    qty = int(item.get("quantity") or 1)
    return int(m.group(2)) * max(1, qty)


def _antipoison_doses(item: Mapping[str, Any]) -> int:
    if item.get("noted"):
        return 0
    name = str(item.get("name") or "").strip()
    m = _ANTIPOISON_RE.match(name)
    if not m:
        return 0
    qty = int(item.get("quantity") or 1)
    return int(m.group(2)) * max(1, qty)


def _antifire_doses(item: Mapping[str, Any]) -> int:
    if item.get("noted"):
        return 0
    name = str(item.get("name") or "").strip()
    m = _ANTIFIRE_RE.match(name)
    if not m:
        return 0
    qty = int(item.get("quantity") or 1)
    return int(m.group(2)) * max(1, qty)


def _has_equipped_gear(
    required_gear_any: Sequence[str],
    equipment: Sequence[Mapping[str, Any]],
) -> bool:
    if not required_gear_any:
        return True
    needles = tuple(g.strip().lower() for g in required_gear_any if g.strip())
    for item in equipment:
        if not isinstance(item, Mapping) or item.get("noted"):
            continue
        name = str(item.get("name") or "").strip().lower()
        if any(needle in name for needle in needles):
            return True
    return False


def _find_two_handed_weapon(equipment: Sequence[Mapping[str, Any]]) -> Optional[str]:
    for item in equipment:
        if not isinstance(item, Mapping) or item.get("noted"):
            continue
        name = str(item.get("name") or "").strip()
        nlow = name.lower()
        if not nlow:
            continue
        if any(tok in nlow for tok in _TWO_HANDED_WEAPON_TOKENS):
            return name
    return None


def _is_one_click_escape(item: Mapping[str, Any]) -> bool:
    if item.get("noted"):
        return False
    name = str(item.get("name") or "").strip().lower()
    if not name:
        return False
    actions = [str(a).strip().lower() for a in (item.get("actions") or []) if a]
    default_act = actions[0] if actions else ""
    if default_act in _ONE_CLICK_TELE_ACTIONS and (
        "teleport" in name or "teletab" in name or "seed pod" in name or "ectophial" in name
    ):
        return True
    if any(tok in name for tok in _ONE_CLICK_TELE_NAMES):
        # If actions are explicitly supplied and first action is NOT a 1-click tele (e.g. Wear),
        # only accept if a 1-click action is present or actions list was omitted in compact telemetry.
        if not actions or default_act in _ONE_CLICK_TELE_ACTIONS:
            return True
    return False


def _has_required_gear(
    required_gear_any: Sequence[str],
    equipment: Sequence[Mapping[str, Any]],
    inventory: Sequence[Mapping[str, Any]],
) -> bool:
    if not required_gear_any:
        return True
    needles = tuple(g.strip().lower() for g in required_gear_any if g.strip())
    for item in list(equipment) + list(inventory):
        if not isinstance(item, Mapping) or item.get("noted"):
            continue
        name = str(item.get("name") or "").strip().lower()
        if any(needle in name for needle in needles):
            return True
    return False


def get_restock_attempts(ledger: StateLedger, objective_id: str) -> int:
    """Read bounded restock attempt counter for an objective from the ledger."""
    val = ledger.get_fact_value("combat", f"restock_attempts:{objective_id}", 0)
    return int(val) if isinstance(val, int) and val >= 0 else 0


def record_restock_attempt(
    ledger: StateLedger,
    objective_id: str,
    *,
    tick: int,
    contract_id: str,
    missing_supplies: Sequence[Mapping[str, Any]] = (),
) -> int:
    """Increment and persist the restock attempt counter for an objective."""
    new_count = get_restock_attempts(ledger, objective_id) + 1
    ledger.put_fact(
        "combat",
        f"restock_attempts:{objective_id}",
        new_count,
        source="admission_gate",
        observed_tick=tick,
    )
    ledger.record_event(
        "restock_diverted",
        "combat",
        tick=tick,
        payload={
            "objective_id": objective_id,
            "contract_id": contract_id,
            "attempt": new_count,
            "missing_count": len(missing_supplies),
        },
        bump_plan=False,
    )
    return new_count


def reset_restock_attempts(ledger: StateLedger, objective_id: str, *, tick: int) -> None:
    """Reset the restock attempt counter once an objective clears admission."""
    ledger.put_fact(
        "combat",
        f"restock_attempts:{objective_id}",
        0,
        source="admission_gate",
        observed_tick=tick,
    )


def evaluate_crossing_admission(
    contract_id: str,
    ledger: StateLedger,
    *,
    current_tick: int,
    fencing_epoch: int,
    player_tile: Optional[Sequence[int]],
    crossing_dest_tile: Optional[Sequence[int]],
    prev_admission_epoch: Optional[int] = None,
    revalidation_count: int = 0,
    max_revalidations: int = DEFAULT_MAX_REVALIDATIONS,
    restock_attempts: Optional[int] = None,
    max_restock_attempts: int = DEFAULT_MAX_RESTOCK_ATTEMPTS,
    objective_id: Optional[str] = None,
    estimated_restock_cost_gp: Optional[int] = None,
) -> AdmissionDecision:
    """Evaluate pre-edge staged admission for crossing into a hazardous encounter.

    Fail-closed on unknown contract, invalid/stale telemetry, missing staging,
    exhausted preemption re-validations, exhausted restock retries, or genuine
    inability to afford survival supplies.
    """
    contract = ENCOUNTER_CONTRACTS.get(contract_id)
    if contract is None:
        return AdmissionDecision(
            admitted=False,
            action="mark_inadmissible_escalate",
            reason="unknown_contract",
            contract_id=contract_id,
            danger_tier=0,
            fencing_epoch=fencing_epoch,
            evaluated_tick=current_tick,
            revalidation_count=revalidation_count,
        )

    prior_restock_attempts = (
        int(restock_attempts)
        if restock_attempts is not None
        else (get_restock_attempts(ledger, objective_id) if objective_id else 0)
    )

    # 1. Preemption / fencing_epoch re-validation cap check (fail-closed against starvation)
    if (
        isinstance(fencing_epoch, bool)
        or isinstance(current_tick, bool)
        or fencing_epoch < 0
        or current_tick < 0
    ):
        return AdmissionDecision(
            admitted=False,
            action="mark_inadmissible_escalate",
            reason="invalid_epoch_or_tick",
            contract_id=contract_id,
            danger_tier=contract.danger_tier,
            fencing_epoch=-1 if isinstance(fencing_epoch, bool) else int(fencing_epoch),
            evaluated_tick=-1 if isinstance(current_tick, bool) else int(current_tick),
            revalidation_count=int(revalidation_count),
            restock_attempts=prior_restock_attempts,
        )

    preempted = prev_admission_epoch is not None and int(fencing_epoch) != int(prev_admission_epoch)
    effective_revalidations = int(revalidation_count) + (1 if preempted else 0)

    if effective_revalidations > int(max_revalidations):
        return AdmissionDecision(
            admitted=False,
            action="mark_inadmissible_escalate",
            reason="revalidation_cap_exceeded",
            contract_id=contract_id,
            danger_tier=contract.danger_tier,
            fencing_epoch=fencing_epoch,
            evaluated_tick=current_tick,
            revalidation_count=effective_revalidations,
            restock_attempts=prior_restock_attempts,
            diagnostics={
                "prev_admission_epoch": prev_admission_epoch,
                "max_revalidations": max_revalidations,
                "preempted": preempted,
            },
        )

    # 2. Pre-edge staging enforcement
    src_tile = _parse_tile(player_tile)
    dest_tile = _parse_tile(crossing_dest_tile)
    if src_tile is None or dest_tile is None:
        return AdmissionDecision(
            admitted=False,
            action="stage_at_edge",
            reason="staging_required",
            contract_id=contract_id,
            danger_tier=contract.danger_tier,
            fencing_epoch=fencing_epoch,
            evaluated_tick=current_tick,
            revalidation_count=effective_revalidations,
            restock_attempts=prior_restock_attempts,
            diagnostics={"detail": "missing_or_invalid_tile"},
        )

    if _in_any_bounds(src_tile, contract.danger_bounds):
        return AdmissionDecision(
            admitted=False,
            action="stage_at_edge",
            reason="staging_required",
            contract_id=contract_id,
            danger_tier=contract.danger_tier,
            fencing_epoch=fencing_epoch,
            evaluated_tick=current_tick,
            revalidation_count=effective_revalidations,
            restock_attempts=prior_restock_attempts,
            diagnostics={"detail": "player_inside_danger_bounds_not_staged", "player_tile": src_tile},
        )

    if contract.staging_safe_bounds and not _in_any_bounds(src_tile, contract.staging_safe_bounds):
        return AdmissionDecision(
            admitted=False,
            action="stage_at_edge",
            reason="staging_required",
            contract_id=contract_id,
            danger_tier=contract.danger_tier,
            fencing_epoch=fencing_epoch,
            evaluated_tick=current_tick,
            revalidation_count=effective_revalidations,
            restock_attempts=prior_restock_attempts,
            diagnostics={"detail": "player_outside_staging_safe_bounds", "player_tile": src_tile},
        )

    if (
        not contract.is_portal_edge
        and src_tile[2] == dest_tile[2]
        and _chebyshev(src_tile, dest_tile) > contract.max_crossing_step_tiles
    ):
        return AdmissionDecision(
            admitted=False,
            action="stage_at_edge",
            reason="staging_required",
            contract_id=contract_id,
            danger_tier=contract.danger_tier,
            fencing_epoch=fencing_epoch,
            evaluated_tick=current_tick,
            revalidation_count=effective_revalidations,
            restock_attempts=prior_restock_attempts,
            diagnostics={
                "detail": "crossing_step_exceeds_single_edge_limit",
                "distance": _chebyshev(src_tile, dest_tile),
                "max_crossing_step_tiles": contract.max_crossing_step_tiles,
            },
        )

    # 3. Fail-closed telemetry freshness check (< max_telemetry_age_ticks, default 5)
    required_domains = ["inventory", "equipment"]
    if contract.require_autocast_varbit:
        required_domains.append("vars")

    stale_reports: Dict[str, Any] = {}
    for dom in required_domains:
        rep = ledger.get_domain_freshness(dom, current_tick, contract.max_telemetry_age_ticks)
        if not rep["fresh"]:
            stale_reports[dom] = rep

    vitals = ledger.get_fact_value("vitals", "player")
    if isinstance(vitals, Mapping) and vitals.get("logged_in") is False:
        stale_reports["vitals"] = {"fresh": False, "reason": "not_logged_in"}

    if stale_reports:
        return AdmissionDecision(
            admitted=False,
            action="refresh_telemetry",
            reason="stale_or_unknown_telemetry",
            contract_id=contract_id,
            danger_tier=contract.danger_tier,
            fencing_epoch=fencing_epoch,
            evaluated_tick=current_tick,
            revalidation_count=effective_revalidations,
            restock_attempts=prior_restock_attempts,
            diagnostics={"stale_domains": stale_reports},
        )

    # 4. Evaluate supplies, escape, antipoison, gear, and autocast varbit
    inventory = ledger.get_fact_value("inventory", "items")
    equipment = ledger.get_fact_value("equipment", "items")
    if not isinstance(inventory, list) or not isinstance(equipment, list):
        return AdmissionDecision(
            admitted=False,
            action="refresh_telemetry",
            reason="stale_or_unknown_telemetry",
            contract_id=contract_id,
            danger_tier=contract.danger_tier,
            fencing_epoch=fencing_epoch,
            evaluated_tick=current_tick,
            revalidation_count=effective_revalidations,
            restock_attempts=prior_restock_attempts,
            diagnostics={"detail": "inventory_or_equipment_missing"},
        )

    qualifying_healing = 0
    raw_healing = 0
    under_tier_foods: List[str] = []
    combo_food_count = 0
    prayer_doses = 0
    antipoison_doses = 0
    antifire_doses = 0
    has_escape = False

    for item in inventory:
        if not isinstance(item, Mapping):
            continue
        qty = int(item.get("quantity") or 1)
        heal_each = _item_heal_value(item)
        if heal_each > 0:
            raw_healing += heal_each * qty
            if heal_each >= contract.min_food_heal_each:
                qualifying_healing += heal_each * qty
            else:
                under_tier_foods.append(str(item.get("name") or "unknown"))
        if _is_combo_food(item):
            combo_food_count += qty
        prayer_doses += _prayer_doses(item)
        antipoison_doses += _antipoison_doses(item)
        antifire_doses += _antifire_doses(item)
        if _is_one_click_escape(item):
            has_escape = True

    missing_supplies: List[Dict[str, Any]] = []

    if qualifying_healing < contract.min_total_healing:
        deficit_hp = contract.min_total_healing - qualifying_healing
        suggested_food = "Shark" if contract.min_food_heal_each >= 20 else "Monkfish"
        unit_heal = FOOD_HEAL_VALUES[suggested_food.lower()]
        units_needed = max(1, math.ceil(deficit_hp / unit_heal))
        unit_cost = UNIT_COST_ESTIMATES_GP[suggested_food]
        missing_supplies.append({
            "kind": "qualifying_food",
            "required": {
                "min_total_healing": contract.min_total_healing,
                "min_food_heal_each": contract.min_food_heal_each,
            },
            "have": {
                "qualifying_total_healing": qualifying_healing,
                "raw_total_healing": raw_healing,
                "under_tier_food_count": len(under_tier_foods),
            },
            "deficit": deficit_hp,
            "suggested_item": suggested_food,
            "suggested_quantity": units_needed,
            "estimated_unit_cost_gp": unit_cost,
            "estimated_cost_gp": units_needed * unit_cost,
        })

    if contract.require_combo_food and combo_food_count < 1:
        units_needed = 4
        unit_cost = UNIT_COST_ESTIMATES_GP["Cooked karambwan"]
        missing_supplies.append({
            "kind": "combo_food",
            "required": 1,
            "have": combo_food_count,
            "deficit": 1,
            "suggested_item": "Cooked karambwan",
            "suggested_quantity": units_needed,
            "estimated_unit_cost_gp": unit_cost,
            "estimated_cost_gp": units_needed * unit_cost,
        })

    if prayer_doses < contract.min_prayer_doses:
        deficit_doses = contract.min_prayer_doses - prayer_doses
        pots_needed = max(1, math.ceil(deficit_doses / 4))
        unit_cost = UNIT_COST_ESTIMATES_GP["Prayer potion(4)"]
        missing_supplies.append({
            "kind": "prayer_doses",
            "required": contract.min_prayer_doses,
            "have": prayer_doses,
            "deficit": deficit_doses,
            "suggested_item": "Prayer potion(4)",
            "suggested_quantity": pots_needed,
            "estimated_unit_cost_gp": unit_cost,
            "estimated_cost_gp": pots_needed * unit_cost,
        })

    if contract.require_one_click_escape and not has_escape:
        unit_cost = UNIT_COST_ESTIMATES_GP["Varrock teleport"]
        missing_supplies.append({
            "kind": "one_click_escape",
            "required": 1,
            "have": 0,
            "deficit": 1,
            "suggested_item": "Varrock teleport",
            "suggested_quantity": 2,
            "estimated_unit_cost_gp": unit_cost,
            "estimated_cost_gp": 2 * unit_cost,
        })

    if contract.require_antipoison and antipoison_doses < 1:
        unit_cost = UNIT_COST_ESTIMATES_GP["Superantipoison(4)"]
        missing_supplies.append({
            "kind": "antipoison",
            "required": 4,
            "have": antipoison_doses,
            "deficit": 4 - antipoison_doses,
            "suggested_item": "Superantipoison(4)",
            "suggested_quantity": 1,
            "estimated_unit_cost_gp": unit_cost,
            "estimated_cost_gp": unit_cost,
        })

    if contract.require_antifire and antifire_doses < 1:
        unit_cost = UNIT_COST_ESTIMATES_GP["Antifire potion(4)"]
        missing_supplies.append({
            "kind": "antifire",
            "required": 4,
            "have": antifire_doses,
            "deficit": 4 - antifire_doses,
            "suggested_item": "Antifire potion(4)",
            "suggested_quantity": 1,
            "estimated_unit_cost_gp": unit_cost,
            "estimated_cost_gp": unit_cost,
        })

    if contract.require_equipped_gear_any and not _has_equipped_gear(
        contract.require_equipped_gear_any, equipment
    ):
        suggested_gear = contract.require_equipped_gear_any[0]
        unit_cost = UNIT_COST_ESTIMATES_GP.get(suggested_gear.title(), 1_500)
        missing_supplies.append({
            "kind": "required_equipped_gear",
            "required": list(contract.require_equipped_gear_any),
            "have": [],
            "deficit": 1,
            "suggested_item": suggested_gear,
            "suggested_quantity": 1,
            "estimated_unit_cost_gp": unit_cost,
            "estimated_cost_gp": unit_cost,
        })

    if contract.forbid_two_handed:
        bad_2h = _find_two_handed_weapon(equipment)
        if bad_2h is not None:
            missing_supplies.append({
                "kind": "two_handed_weapon_forbidden",
                "required": "one_handed_weapon",
                "have": bad_2h,
                "deficit": 1,
                "suggested_item": "Dragon scimitar",
                "suggested_quantity": 1,
                "estimated_unit_cost_gp": 0,
                "estimated_cost_gp": 0,
            })

    if contract.required_gear_any and not _has_required_gear(
        contract.required_gear_any, equipment, inventory
    ):
        suggested_gear = contract.required_gear_any[0]
        unit_cost = UNIT_COST_ESTIMATES_GP.get(suggested_gear.title(), 5_000)
        missing_supplies.append({
            "kind": "required_gear",
            "required": list(contract.required_gear_any),
            "have": [],
            "deficit": 1,
            "suggested_item": suggested_gear,
            "suggested_quantity": 1,
            "estimated_unit_cost_gp": unit_cost,
            "estimated_cost_gp": unit_cost,
        })

    varbit_276: Optional[int] = None
    if contract.require_autocast_varbit:
        vb_val = ledger.get_fact_value("vars", f"varbit:{AUTOCAST_VARBIT_ID}")
        if vb_val is None:
            vbs = ledger.get_fact_value("vars", "varbits", {})
            if isinstance(vbs, Mapping):
                vb_val = vbs.get(AUTOCAST_VARBIT_ID)
        varbit_276 = int(vb_val) if isinstance(vb_val, int) else None
        if varbit_276 is None or varbit_276 <= 0:
            missing_supplies.append({
                "kind": "autocast_varbit_276",
                "required": ">0",
                "have": varbit_276,
                "deficit": 1,
                "suggested_item": "configure_autocast_spell",
                "suggested_quantity": 1,
                "estimated_unit_cost_gp": 0,
                "estimated_cost_gp": 0,
            })

    # 5. Missing supplies -> bounded restock vs escalation; survival overrides GP floor!
    if missing_supplies:
        restock_cost = (
            int(estimated_restock_cost_gp)
            if estimated_restock_cost_gp is not None
            else sum(int(m["estimated_cost_gp"]) for m in missing_supplies)
        )
        next_attempt = prior_restock_attempts + 1

        if next_attempt > int(max_restock_attempts):
            return AdmissionDecision(
                admitted=False,
                action="mark_inadmissible_escalate",
                reason="restock_attempts_exhausted",
                contract_id=contract_id,
                danger_tier=contract.danger_tier,
                fencing_epoch=fencing_epoch,
                evaluated_tick=current_tick,
                revalidation_count=effective_revalidations,
                restock_attempts=prior_restock_attempts,
                missing_supplies=tuple(missing_supplies),
                estimated_restock_cost_gp=restock_cost,
                diagnostics={
                    "max_restock_attempts": max_restock_attempts,
                    "attempted_next": next_attempt,
                    "objective_id": objective_id,
                },
            )

        total_liquid_gp = ledger.get_fact_value("liquidity", "total_liquid_gp")
        if total_liquid_gp is None:
            bank_gp = ledger.get_fact_value("bank", "liquid_gp", 0) or 0
            inv_gp = ledger.get_fact_value("liquidity", "inventory_gp", 0) or 0
            total_liquid_gp = int(bank_gp) + int(inv_gp)
        else:
            total_liquid_gp = int(total_liquid_gp)

        active_plan = ledger.get_active_plan() or {}
        budget_policy = active_plan.get("budget_policy") or {}
        working_floor_gp = int(budget_policy.get("working_capital_floor_gp") or 0)

        # Survival strictly overrides economic GP floors; reject ONLY if actual liquid GP
        # genuinely cannot afford the survival restock.
        if restock_cost > total_liquid_gp:
            return AdmissionDecision(
                admitted=False,
                action="mark_inadmissible_escalate",
                reason="insufficient_liquid_gp_for_survival",
                contract_id=contract_id,
                danger_tier=contract.danger_tier,
                fencing_epoch=fencing_epoch,
                evaluated_tick=current_tick,
                revalidation_count=effective_revalidations,
                restock_attempts=prior_restock_attempts,
                missing_supplies=tuple(missing_supplies),
                gp_floor_overridden=False,
                estimated_restock_cost_gp=restock_cost,
                diagnostics={
                    "total_liquid_gp": total_liquid_gp,
                    "working_capital_floor_gp": working_floor_gp,
                },
            )

        gp_floor_overridden = (
            working_floor_gp > 0 and (total_liquid_gp - restock_cost) < working_floor_gp
        )
        return AdmissionDecision(
            admitted=False,
            action="divert_restock",
            reason="missing_survival_supplies",
            contract_id=contract_id,
            danger_tier=contract.danger_tier,
            fencing_epoch=fencing_epoch,
            evaluated_tick=current_tick,
            revalidation_count=effective_revalidations,
            restock_attempts=prior_restock_attempts,
            missing_supplies=tuple(missing_supplies),
            gp_floor_overridden=gp_floor_overridden,
            estimated_restock_cost_gp=restock_cost,
            diagnostics={
                "total_liquid_gp": total_liquid_gp,
                "working_capital_floor_gp": working_floor_gp,
                "survival_overrides_gp_floor": True,
                "next_restock_attempt": next_attempt,
                "max_restock_attempts": max_restock_attempts,
            },
        )

    # 6. All pre-entry checks passed! Live target NPC HP binds post-entry.
    return AdmissionDecision(
        admitted=True,
        action="allow_crossing",
        reason="admitted",
        contract_id=contract_id,
        danger_tier=contract.danger_tier,
        fencing_epoch=fencing_epoch,
        evaluated_tick=current_tick,
        revalidation_count=effective_revalidations,
        restock_attempts=prior_restock_attempts,
        missing_supplies=(),
        gp_floor_overridden=False,
        estimated_restock_cost_gp=0,
        post_entry_bindings=("target_npc_hp",) if contract.live_target_npc_hp_binds_post_entry else (),
        diagnostics={
            "qualifying_total_healing": qualifying_healing,
            "combo_food_count": combo_food_count,
            "prayer_doses": prayer_doses,
            "antipoison_doses": antipoison_doses,
            "has_one_click_escape": has_escape,
            "varbit_276": varbit_276,
            "preempted_revalidation": preempted,
        },
    )


def main(argv: Optional[Sequence[str]] = None) -> int:
    import argparse
    import dataclasses
    import json

    parser = argparse.ArgumentParser(description="Pre-edge staged Expedition Admission Gate contracts.")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("list", help="List all declarative EncounterContracts.")
    p_show = sub.add_parser("show", help="Show full contract requirements for a boss/zone.")
    p_show.add_argument("contract_id")
    args = parser.parse_args(argv)
    if args.cmd == "list":
        print(json.dumps({"contracts": sorted(ENCOUNTER_CONTRACTS.keys())}, indent=2))
        return 0
    c = ENCOUNTER_CONTRACTS.get(args.contract_id)
    if c is None:
        print(json.dumps({"ok": False, "error": f"unknown_contract:{args.contract_id}", "known": sorted(ENCOUNTER_CONTRACTS.keys())}))
        return 1
    print(json.dumps(dataclasses.asdict(c), indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
