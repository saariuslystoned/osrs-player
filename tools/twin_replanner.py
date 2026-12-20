#!/usr/bin/env python3
"""Event-Driven Version-Stamped `osrs-twin` Replanner (Phase 2).

Runs asynchronously ONLY on coarse milestone/shock events—never on per-tick
heartbeats, XP ticks, or movement steps:
  - `session_start`
  - `quest_complete`
  - `diary_complete`
  - `level_up`
  - `death`
  - `retreat`
  - `ge_fill`
  - `bank_shock_gt_10pct`

Produces:
  - Version-stamped `BudgetPolicy` with explicit `survival_reserve_gp`
    strictly prioritized ahead of `working_capital_floor_gp`, dynamically
    adapting to live liquid GP (e.g. post-Bond ~1.0M GP).
  - Hysteresis-stabilized `ObjectiveQueue` preventing goal thrashing on minor
    score fluctuations while permitting immediate pivot on `death`/`retreat`
    or objective inadmissibility.
  - Optimistic-concurrency `commit_plan(ledger, plan)` rejecting any stale
    plan whose `source_plan_version != ledger.get_domain_version("plan")`.

Python 3.12+ stdlib only.
"""
from __future__ import annotations

import sys
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple

_TOOLS_DIR = Path(__file__).resolve().parent
if str(_TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(_TOOLS_DIR))

try:
    from .state_ledger import StateLedger
except ImportError:  # pragma: no cover - direct script execution
    from state_ledger import StateLedger  # type: ignore[no-redef]


ALLOWED_TRIGGERS = frozenset({
    "session_start",
    "quest_complete",
    "diary_complete",
    "level_up",
    "death",
    "retreat",
    "ge_fill",
    "bank_shock_gt_10pct",
})

# Triggers that bypass hysteresis so safety/recovery objectives immediately lead.
HYSTERESIS_BYPASS_TRIGGERS = frozenset({"death", "retreat"})

DEFAULT_HYSTERESIS_MARGIN = 0.15
DEFAULT_CARRIED_GP_CAP = 100_000


class UnsupportedTriggerError(ValueError):
    """Raised when replanning is invoked with a non-milestone/non-shock event."""


class PlanStaleError(RuntimeError):
    """Raised when committing a plan whose `source_plan_version` is stale."""

    def __init__(self, plan_id: str, source_version: int, current_version: int) -> None:
        self.plan_id = plan_id
        self.source_plan_version = source_version
        self.current_plan_version = current_version
        super().__init__(
            f"Stale plan {plan_id!r}: source_plan_version={source_version} "
            f"!= ledger plan_version={current_version}"
        )


def should_replan(trigger_event: str) -> bool:
    """Return True iff `trigger_event` is an allowed coarse milestone/shock trigger."""
    return str(trigger_event) in ALLOWED_TRIGGERS


@dataclass(frozen=True)
class BudgetPolicy:
    """Version-stamped liquidity policy prioritizing survival ahead of GP floors."""

    source_plan_version: int
    total_liquid_gp: int
    reserved_gp: int
    available_liquid_gp: int
    survival_reserve_gp: int
    working_capital_floor_gp: int
    discretionary_spend_gp: int
    carried_gp_cap: int = DEFAULT_CARRIED_GP_CAP
    survival_overrides_gp_floor: bool = True
    regime: str = "post_bond_recovery"

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class ObjectiveCandidate:
    """Declarative candidate objective scored by the event-driven replanner."""

    objective_id: str
    title: str
    category: str  # survival | quest | diary | skill | unlock
    roi_score: float
    estimated_gp_cost: int = 0
    encounter_contract: Optional[str] = None
    quest_key: Optional[str] = None
    required_skills: Mapping[str, int] = field(default_factory=dict)
    required_quests: Tuple[str, ...] = ()
    inadmissible: bool = False
    inadmissible_reason: str = ""


@dataclass(frozen=True)
class QueuedObjective:
    """Ranked objective entry emitted inside a version-stamped `ObjectiveQueue`."""

    objective_id: str
    title: str
    category: str
    base_score: float
    effective_score: float
    estimated_gp_cost: int
    encounter_contract: Optional[str]
    hysteresis_retained: bool = False

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class TwinPlan:
    """Version-stamped output of an event-driven `osrs-twin` replan cycle."""

    plan_id: str
    source_plan_version: int
    trigger_event: str
    created_tick: int
    budget_policy: BudgetPolicy
    objective_queue: Tuple[QueuedObjective, ...]
    read_set_versions: Dict[str, int]
    hysteresis_retained_id: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "plan_id": self.plan_id,
            "source_plan_version": self.source_plan_version,
            "trigger_event": self.trigger_event,
            "created_tick": self.created_tick,
            "budget_policy": self.budget_policy.to_dict(),
            "objective_queue": [o.to_dict() for o in self.objective_queue],
            "read_set_versions": dict(self.read_set_versions),
            "hysteresis_retained_id": self.hysteresis_retained_id,
        }


@dataclass(frozen=True)
class CommitPlanResult:
    """Result of optimistic-concurrency plan commit into `StateLedger`."""

    accepted: bool
    reason: str
    plan_id: str
    source_plan_version: int
    current_plan_version: int


# Default roadmap-aligned candidate catalog used when caller does not supply a custom set.
DEFAULT_OBJECTIVE_CATALOG: Tuple[ObjectiveCandidate, ...] = (
    ObjectiveCandidate(
        objective_id="diary_ardougne_easy",
        title="Complete Ardougne Easy Diary (Cloak 1)",
        category="diary",
        roi_score=95.0,
        estimated_gp_cost=5_000,
    ),
    ObjectiveCandidate(
        objective_id="quest_shadow_of_the_storm",
        title="Shadow of the Storm (10k Ranged lamp)",
        category="quest",
        roi_score=90.0,
        estimated_gp_cost=25_000,
        encounter_contract="agrith_naar",
        quest_key="shadow_of_the_storm",
    ),
    ObjectiveCandidate(
        objective_id="quest_horror_from_the_deep",
        title="Horror from the Deep (God Book)",
        category="quest",
        roi_score=88.0,
        estimated_gp_cost=35_000,
        encounter_contract="dagannoth_mother",
        quest_key="horror_from_the_deep",
    ),
    ObjectiveCandidate(
        objective_id="quest_monkey_madness_1",
        title="Monkey Madness I (Dragon Scimitar unlock)",
        category="quest",
        roi_score=86.0,
        estimated_gp_cost=45_000,
        encounter_contract="ape_atoll",
        quest_key="monkey_madness_1",
    ),
    ObjectiveCandidate(
        objective_id="skill_magic_55",
        title="Magic 55 (High Alch + Teleports)",
        category="skill",
        roi_score=84.0,
        estimated_gp_cost=120_000,
    ),
    ObjectiveCandidate(
        objective_id="quest_desert_treasure_1",
        title="Desert Treasure I (Ancient Magicks)",
        category="quest",
        roi_score=80.0,
        estimated_gp_cost=80_000,
        encounter_contract="kamil",
        quest_key="desert_treasure_1",
        required_skills={"Magic": 50, "Firemaking": 50, "Thieving": 53, "Slayer": 10},
    ),
    ObjectiveCandidate(
        objective_id="upgrade_osmumtens_fang",
        title="Buy Osmumten's Fang (when liquid)",
        category="unlock",
        roi_score=75.0,
        estimated_gp_cost=14_000_000,
        required_skills={"Attack": 82},
    ),
)


def compute_budget_policy(ledger: StateLedger) -> BudgetPolicy:
    """Compute a dynamic version-stamped `BudgetPolicy` from live ledger liquidity.

    `survival_reserve_gp` is strictly allocated first, ahead of
    `working_capital_floor_gp`. In post-Bond ~1.0M GP balances, the working
    capital floor dynamically drops to <= 500k GP instead of freezing on a
    stale 12M GP prose rule.
    """
    source_pv = ledger.get_domain_version("plan")
    raw_total = ledger.get_fact_value("liquidity", "total_liquid_gp")
    if raw_total is None:
        bank_gp = int(ledger.get_fact_value("bank", "liquid_gp", 0) or 0)
        inv_gp = int(ledger.get_fact_value("liquidity", "inventory_gp", 0) or 0)
        ge_gp = int(ledger.get_fact_value("ge", "claimable_gp", 0) or 0)
        total_liquid_gp = max(0, bank_gp + inv_gp + ge_gp)
    else:
        total_liquid_gp = max(0, int(raw_total))

    reserved_gp = ledger.get_reserved_gp()
    available = max(0, total_liquid_gp - reserved_gp)

    # Priority 1: Survival reserve (strictly prioritized ahead of working capital floor)
    target_survival = 500_000 if available >= 5_000_000 else 250_000
    survival_reserve_gp = min(available, target_survival)
    post_survival = max(0, available - survival_reserve_gp)

    # Priority 2: Dynamic working capital floor adapted to current liquidity regime
    if total_liquid_gp < 500_000:
        regime = "emergency_low_gp"
        working_floor_gp = 0
    elif total_liquid_gp < 2_000_000:
        regime = "post_bond_recovery"
        working_floor_gp = min(500_000, post_survival)
    elif total_liquid_gp < 15_000_000:
        regime = "growth"
        working_floor_gp = min(10_000_000, int(post_survival * 0.55))
    else:
        regime = "high_liquid"
        working_floor_gp = min(30_000_000, int(post_survival * 0.60))

    # Priority 3: Discretionary spend above survival reserve + working capital floor
    discretionary_spend_gp = max(0, post_survival - working_floor_gp)

    return BudgetPolicy(
        source_plan_version=source_pv,
        total_liquid_gp=total_liquid_gp,
        reserved_gp=reserved_gp,
        available_liquid_gp=available,
        survival_reserve_gp=survival_reserve_gp,
        working_capital_floor_gp=working_floor_gp,
        discretionary_spend_gp=discretionary_spend_gp,
        carried_gp_cap=DEFAULT_CARRIED_GP_CAP,
        survival_overrides_gp_floor=True,
        regime=regime,
    )


def mark_objective_inadmissible(
    ledger: StateLedger,
    objective_id: str,
    *,
    reason: str,
    tick: int,
) -> int:
    """Persist an objective as inadmissible in the ledger (planning-material)."""
    existing = ledger.get_fact_value("combat", "inadmissible_objectives", {})
    updated = dict(existing) if isinstance(existing, Mapping) else {}
    updated[objective_id] = {"reason": reason, "tick": int(tick)}
    return ledger.put_fact(
        "combat",
        "inadmissible_objectives",
        updated,
        source="twin_replanner",
        observed_tick=int(tick),
        bump_plan_reason=f"objective_inadmissible:{objective_id}",
    )


def _is_quest_completed(quest_states: Mapping[str, Any], quest_key: str) -> bool:
    val = quest_states.get(quest_key)
    if isinstance(val, bool):
        return val
    if isinstance(val, str):
        return val.strip().lower() in ("completed", "finished", "done", "complete")
    return False


def _meets_skill_reqs(
    levels: Mapping[str, Any],
    required_skills: Mapping[str, int],
) -> bool:
    for skill, req_lvl in required_skills.items():
        have = levels.get(skill)
        if not isinstance(have, int) or have < int(req_lvl):
            return False
    return True


def compute_objective_queue(
    ledger: StateLedger,
    budget_policy: BudgetPolicy,
    *,
    trigger_event: str,
    candidates: Optional[Sequence[ObjectiveCandidate]] = None,
    hysteresis_margin: float = DEFAULT_HYSTERESIS_MARGIN,
    inadmissible_ids: Iterable[str] = (),
) -> Tuple[Tuple[QueuedObjective, ...], Optional[str]]:
    """Rank admissible objectives with hysteresis to prevent goal thrashing."""
    pool = list(candidates) if candidates is not None else list(DEFAULT_OBJECTIVE_CATALOG)
    levels = ledger.get_fact_value("skills", "levels", {}) or {}
    quest_states = ledger.get_fact_value("quests", "states", {}) or {}
    persisted_inadmissible = ledger.get_fact_value("combat", "inadmissible_objectives", {}) or {}
    blocked: Set[str] = set(inadmissible_ids)
    if isinstance(persisted_inadmissible, Mapping):
        blocked.update(str(k) for k in persisted_inadmissible.keys())

    # Identify previous top objective for hysteresis stability.
    active_plan = ledger.get_active_plan()
    prev_top_id: Optional[str] = None
    if active_plan and active_plan.get("objective_queue"):
        first = active_plan["objective_queue"][0]
        if isinstance(first, Mapping) and first.get("objective_id"):
            prev_top_id = str(first["objective_id"])

    eligible: List[Tuple[ObjectiveCandidate, float]] = []
    for cand in pool:
        if cand.inadmissible or cand.objective_id in blocked:
            continue
        if cand.quest_key and _is_quest_completed(quest_states, cand.quest_key):
            continue
        if cand.required_quests and not all(
            _is_quest_completed(quest_states, qk) for qk in cand.required_quests
        ):
            continue
        if cand.required_skills and not _meets_skill_reqs(levels, cand.required_skills):
            continue

        # Affordability gating: survival objectives draw from total liquid GP
        # (overriding working capital floor); non-survival objectives draw from
        # discretionary spend (or survival reserve if encounter supply prep <= survival_reserve).
        if cand.category == "survival":
            if cand.estimated_gp_cost > budget_policy.total_liquid_gp:
                continue
        else:
            # Encounter-backed quest/diary supply costs may tap survival reserve;
            # luxury/skill/unlock spend must fit inside discretionary_spend_gp.
            spend_cap = (
                budget_policy.discretionary_spend_gp + budget_policy.survival_reserve_gp
                if cand.encounter_contract is not None
                else budget_policy.discretionary_spend_gp
            )
            if cand.estimated_gp_cost > spend_cap:
                continue

        score = float(cand.roi_score)
        eligible.append((cand, score))

    if not eligible:
        return (), None

    eligible.sort(key=lambda pair: (-pair[1], pair[0].objective_id))

    # Apply hysteresis unless bypassed by a safety/recovery trigger (death / retreat).
    hysteresis_retained_id: Optional[str] = None
    margin = max(0.0, float(hysteresis_margin))
    if prev_top_id and trigger_event not in HYSTERESIS_BYPASS_TRIGGERS:
        prev_entry = next(
            ((c, s) for c, s in eligible if c.objective_id == prev_top_id),
            None,
        )
        if prev_entry is not None:
            prev_cand, prev_score = prev_entry
            top_cand, top_score = eligible[0]
            if top_cand.objective_id != prev_top_id:
                threshold = prev_score * (1.0 + margin)
                if top_score <= threshold:
                    # Challenger did not clear hysteresis threshold -> keep active objective on top!
                    hysteresis_retained_id = prev_top_id
                    eligible = [prev_entry] + [
                        pair for pair in eligible if pair[0].objective_id != prev_top_id
                    ]

    queue: List[QueuedObjective] = []
    for cand, base_score in eligible:
        retained = cand.objective_id == hysteresis_retained_id
        eff_score = round(base_score * (1.0 + margin), 4) if retained else round(base_score, 4)
        queue.append(
            QueuedObjective(
                objective_id=cand.objective_id,
                title=cand.title,
                category=cand.category,
                base_score=round(base_score, 4),
                effective_score=eff_score,
                estimated_gp_cost=int(cand.estimated_gp_cost),
                encounter_contract=cand.encounter_contract,
                hysteresis_retained=retained,
            )
        )
    return tuple(queue), hysteresis_retained_id


def plan_from_ledger(
    ledger: StateLedger,
    trigger_event: str,
    *,
    current_tick: int,
    candidates: Optional[Sequence[ObjectiveCandidate]] = None,
    hysteresis_margin: float = DEFAULT_HYSTERESIS_MARGIN,
    inadmissible_ids: Iterable[str] = (),
    plan_id: Optional[str] = None,
) -> TwinPlan:
    """Generate a version-stamped `TwinPlan` on an allowed coarse trigger event."""
    if not should_replan(trigger_event):
        raise UnsupportedTriggerError(
            f"Trigger {trigger_event!r} is not a coarse milestone/shock event. "
            f"Allowed triggers: {sorted(ALLOWED_TRIGGERS)}"
        )

    read_set_versions = ledger.get_all_domain_versions()
    source_pv = read_set_versions.get("plan", ledger.get_domain_version("plan"))
    budget_policy = compute_budget_policy(ledger)
    queue, retained_id = compute_objective_queue(
        ledger,
        budget_policy,
        trigger_event=trigger_event,
        candidates=candidates,
        hysteresis_margin=hysteresis_margin,
        inadmissible_ids=inadmissible_ids,
    )
    pid = plan_id or f"plan_v{source_pv}_{trigger_event}_{uuid.uuid4().hex[:8]}"
    return TwinPlan(
        plan_id=pid,
        source_plan_version=source_pv,
        trigger_event=trigger_event,
        created_tick=int(current_tick),
        budget_policy=budget_policy,
        objective_queue=queue,
        read_set_versions=read_set_versions,
        hysteresis_retained_id=retained_id,
    )


def commit_plan(
    ledger: StateLedger,
    plan: TwinPlan,
    *,
    current_tick: Optional[int] = None,
    raise_on_stale: bool = False,
) -> CommitPlanResult:
    """Commit a version-stamped `TwinPlan` iff `plan.source_plan_version` is still current.

    Rejects stale plans cleanly (`accepted=False`, or raises `PlanStaleError`
    when `raise_on_stale=True`) without mutating the active plan.
    """
    tick = int(current_tick) if current_tick is not None else plan.created_tick
    res = ledger.save_plan(
        plan.plan_id,
        source_plan_version=plan.source_plan_version,
        trigger_event=plan.trigger_event,
        objective_queue=[o.to_dict() for o in plan.objective_queue],
        budget_policy=plan.budget_policy.to_dict(),
        tick=tick,
        read_set_versions=plan.read_set_versions,
    )
    if not res["accepted"]:
        if raise_on_stale:
            raise PlanStaleError(
                plan.plan_id,
                int(res["source_plan_version"]),
                int(res["current_plan_version"]),
            )
        return CommitPlanResult(
            accepted=False,
            reason=str(res["reason"]),
            plan_id=plan.plan_id,
            source_plan_version=int(res["source_plan_version"]),
            current_plan_version=int(res["current_plan_version"]),
        )
    return CommitPlanResult(
        accepted=True,
        reason="committed",
        plan_id=plan.plan_id,
        source_plan_version=int(res["source_plan_version"]),
        current_plan_version=int(res["current_plan_version"]),
    )
