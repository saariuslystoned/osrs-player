#!/usr/bin/env python3
"""Phase 4 Declarative Varbit-Keyed Quest & Achievement Diary DAG.

Provides:
- Typed declarative schema for OSRS quests and achievement diary tiers.
- Multi-evidence stage reconciliation (`resolve_quest_stage`) that cross-checks
  `/v1/vars` varbits/varps against quest state, inventory, player tile/zone,
  and active dialogue text.
- Hard anti-reset invariant: never silently resets an in-progress quest to
  stage 0 when a coarse or aliased varp/varbit returns 0; emits
  `VARBIT_CONFLICT_UNKNOWN` with structured conflicting evidence instead.
- Prerequisite & DAG topological planning helpers.

Python 3.12+ stdlib only.
"""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
import json
from pathlib import Path
from typing import Any, Mapping, Sequence

SCHEMA_VERSION = 1

VALID_KINDS = frozenset({"quest", "diary"})
VALID_VAR_TYPES = frozenset({"varbit", "varp"})
VALID_QUEST_STATES = frozenset({"NOT_STARTED", "IN_PROGRESS", "FINISHED"})

DEFAULT_DAG_PATH = Path(__file__).resolve().parent.parent / "data" / "quest_dag.json"


@dataclass(frozen=True)
class ZoneBounds:
    name: str
    min_x: int
    max_x: int
    min_y: int
    max_y: int
    plane: int | None = None

    def contains(self, tile: tuple[int, int, int] | None) -> bool:
        if tile is None:
            return False
        x, y, plane = tile
        if self.plane is not None and plane != self.plane:
            return False
        return self.min_x <= x <= self.max_x and self.min_y <= y <= self.max_y

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> "ZoneBounds":
        return cls(
            name=str(raw.get("name", "unnamed_zone")),
            min_x=int(raw["min_x"]),
            max_x=int(raw["max_x"]),
            min_y=int(raw["min_y"]),
            max_y=int(raw["max_y"]),
            plane=None if raw.get("plane") is None else int(raw["plane"]),
        )

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "name": self.name,
            "min_x": self.min_x,
            "max_x": self.max_x,
            "min_y": self.min_y,
            "max_y": self.max_y,
        }
        if self.plane is not None:
            out["plane"] = self.plane
        return out


@dataclass(frozen=True)
class EvidenceRules:
    inventory_has: tuple[str, ...] = ()
    inventory_any: tuple[str, ...] = ()
    inventory_missing: tuple[str, ...] = ()
    zone_bounds: tuple[ZoneBounds, ...] = ()
    quest_state_is: str | None = None
    dialogue_keywords: tuple[str, ...] = ()

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any] | None) -> "EvidenceRules":
        if not raw:
            return cls()
        qstate = raw.get("quest_state_is")
        return cls(
            inventory_has=tuple(str(x) for x in raw.get("inventory_has", ())),
            inventory_any=tuple(str(x) for x in raw.get("inventory_any", ())),
            inventory_missing=tuple(str(x) for x in raw.get("inventory_missing", ())),
            zone_bounds=tuple(ZoneBounds.from_dict(z) for z in raw.get("zone_bounds", ())),
            quest_state_is=None if qstate is None else str(qstate).upper(),
            dialogue_keywords=tuple(str(x) for x in raw.get("dialogue_keywords", ())),
        )

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        if self.inventory_has:
            out["inventory_has"] = list(self.inventory_has)
        if self.inventory_any:
            out["inventory_any"] = list(self.inventory_any)
        if self.inventory_missing:
            out["inventory_missing"] = list(self.inventory_missing)
        if self.zone_bounds:
            out["zone_bounds"] = [z.to_dict() for z in self.zone_bounds]
        if self.quest_state_is is not None:
            out["quest_state_is"] = self.quest_state_is
        if self.dialogue_keywords:
            out["dialogue_keywords"] = list(self.dialogue_keywords)
        return out

    def specificity(self) -> int:
        score = 0
        if self.inventory_has:
            score += 2 * len(self.inventory_has)
        if self.inventory_any:
            score += 2
        if self.inventory_missing:
            score += len(self.inventory_missing)
        if self.zone_bounds:
            score += 2
        if self.quest_state_is is not None:
            score += 1
        if self.dialogue_keywords:
            score += 2
        return score

    def is_empty(self) -> bool:
        return self.specificity() == 0


@dataclass(frozen=True)
class QuestStage:
    stage_id: str
    var_range: tuple[int, int]
    evidence_rules: EvidenceRules = field(default_factory=EvidenceRules)
    required_items: tuple[str, ...] = ()
    target_tile: dict[str, int] | None = None
    target_npc_or_object: str | None = None
    dialogue_options: tuple[str, ...] = ()
    puzzle_solver: str | None = None
    next_stage_id: str | None = None
    description: str = ""

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> "QuestStage":
        vr = raw["var_range"]
        if not isinstance(vr, (list, tuple)) or len(vr) != 2:
            raise ValueError(f"stage {raw.get('stage_id')!r}: var_range must be [min, max]")
        tile_raw = raw.get("target_tile")
        target_tile = (
            None
            if tile_raw is None
            else {
                "x": int(tile_raw["x"]),
                "y": int(tile_raw["y"]),
                "plane": int(tile_raw.get("plane", 0)),
            }
        )
        return cls(
            stage_id=str(raw["stage_id"]),
            var_range=(int(vr[0]), int(vr[1])),
            evidence_rules=EvidenceRules.from_dict(raw.get("evidence_rules")),
            required_items=tuple(str(x) for x in raw.get("required_items", ())),
            target_tile=target_tile,
            target_npc_or_object=(
                None
                if raw.get("target_npc_or_object") is None
                else str(raw["target_npc_or_object"])
            ),
            dialogue_options=tuple(str(x) for x in raw.get("dialogue_options", ())),
            puzzle_solver=(
                None if raw.get("puzzle_solver") is None else str(raw["puzzle_solver"])
            ),
            next_stage_id=(
                None if raw.get("next_stage_id") is None else str(raw["next_stage_id"])
            ),
            description=str(raw.get("description", "")),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "stage_id": self.stage_id,
            "var_range": [self.var_range[0], self.var_range[1]],
            "evidence_rules": self.evidence_rules.to_dict(),
            "required_items": list(self.required_items),
            "target_tile": self.target_tile,
            "target_npc_or_object": self.target_npc_or_object,
            "dialogue_options": list(self.dialogue_options),
            "puzzle_solver": self.puzzle_solver,
            "next_stage_id": self.next_stage_id,
            "description": self.description,
        }


@dataclass(frozen=True)
class QuestEntry:
    id: str
    name: str
    kind: str
    var_type: str
    var_id: int
    complete_value: int
    prereq_quests: tuple[str, ...]
    prereq_skills: dict[str, int]
    encounter_contract: dict[str, Any]
    stages: tuple[QuestStage, ...]
    in_progress_evidence: EvidenceRules = field(default_factory=EvidenceRules)
    metadata: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> "QuestEntry":
        return cls(
            id=str(raw["id"]),
            name=str(raw["name"]),
            kind=str(raw["kind"]),
            var_type=str(raw["var_type"]),
            var_id=int(raw["var_id"]),
            complete_value=int(raw["complete_value"]),
            prereq_quests=tuple(str(x) for x in raw.get("prereq_quests", ())),
            prereq_skills={str(k).lower(): int(v) for k, v in raw.get("prereq_skills", {}).items()},
            encounter_contract=dict(raw.get("encounter_contract", {})),
            stages=tuple(QuestStage.from_dict(s) for s in raw.get("stages", ())),
            in_progress_evidence=EvidenceRules.from_dict(raw.get("in_progress_evidence")),
            metadata=dict(raw.get("metadata", {})),
        )

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "id": self.id,
            "name": self.name,
            "kind": self.kind,
            "var_type": self.var_type,
            "var_id": self.var_id,
            "complete_value": self.complete_value,
            "prereq_quests": list(self.prereq_quests),
            "prereq_skills": dict(sorted(self.prereq_skills.items())),
            "encounter_contract": self.encounter_contract,
            "stages": [s.to_dict() for s in self.stages],
        }
        if not self.in_progress_evidence.is_empty():
            out["in_progress_evidence"] = self.in_progress_evidence.to_dict()
        if self.metadata:
            out["metadata"] = self.metadata
        return out


@dataclass(frozen=True)
class PrereqCheck:
    quest_id: str
    admissible: bool
    missing_quests: tuple[str, ...] = ()
    missing_skills: dict[str, tuple[int, int]] = field(default_factory=dict)


@dataclass(frozen=True)
class QuestResolution:
    quest_id: str
    quest_name: str
    status: str  # RESOLVED | COMPLETE | VARBIT_CONFLICT_UNKNOWN | AMBIGUOUS_STATE | UNKNOWN_QUEST
    stage_id: str | None = None
    stage: QuestStage | None = None
    var_type: str | None = None
    var_id: int | None = None
    raw_var: int | None = None
    quest_state: str | None = None
    conflicts: tuple[dict[str, Any], ...] = ()
    matched_evidence: tuple[str, ...] = ()
    candidate_stage_ids: tuple[str, ...] = ()
    encounter_contract: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "quest_id": self.quest_id,
            "quest_name": self.quest_name,
            "status": self.status,
            "stage_id": self.stage_id,
            "stage": None if self.stage is None else self.stage.to_dict(),
            "var_type": self.var_type,
            "var_id": self.var_id,
            "raw_var": self.raw_var,
            "quest_state": self.quest_state,
            "conflicts": list(self.conflicts),
            "matched_evidence": list(self.matched_evidence),
            "candidate_stage_ids": list(self.candidate_stage_ids),
            "encounter_contract": self.encounter_contract,
        }


def _normalize_text(value: str) -> str:
    return " ".join(value.strip().lower().split())


def _normalize_tile(
    player_tile: tuple[int, int, int] | Sequence[int] | Mapping[str, Any] | None,
) -> tuple[int, int, int] | None:
    if player_tile is None:
        return None
    if isinstance(player_tile, Mapping):
        return (
            int(player_tile["x"]),
            int(player_tile["y"]),
            int(player_tile.get("plane", 0)),
        )
    if len(player_tile) == 2:
        return (int(player_tile[0]), int(player_tile[1]), 0)
    if len(player_tile) >= 3:
        return (int(player_tile[0]), int(player_tile[1]), int(player_tile[2]))
    raise ValueError(f"Unsupported player_tile format: {player_tile!r}")


def _item_present(needle: str, inv_normalized: Sequence[str]) -> bool:
    target = _normalize_text(needle)
    for item in inv_normalized:
        if item == target or target in item:
            return True
    return False


def _extract_var_value(
    vars_map: Mapping[Any, Any] | None,
    var_type: str,
    var_id: int,
) -> int | None:
    if not vars_map:
        return None
    # 1. Nested {"varp": {365: 0}, "varbit": {3337: 6}}
    nested = vars_map.get(var_type)
    if isinstance(nested, Mapping):
        if var_id in nested and nested[var_id] is not None:
            return int(nested[var_id])
        if str(var_id) in nested and nested[str(var_id)] is not None:
            return int(nested[str(var_id)])
    # 2. Namespaced string keys: "varp:365", "varbit:3337", "varp_365"
    for key in (
        f"{var_type}:{var_id}",
        f"{var_type}_{var_id}",
        (var_type, var_id),
        var_id,
        str(var_id),
    ):
        if key in vars_map and vars_map[key] is not None:
            val = vars_map[key]
            if not isinstance(val, Mapping):
                return int(val)
    return None


def _extract_quest_state(
    quest_states: Mapping[str, str] | None,
    entry: QuestEntry,
) -> str | None:
    if not quest_states:
        return None
    for direct_key in (entry.name, entry.id):
        if direct_key in quest_states and quest_states[direct_key]:
            return str(quest_states[direct_key]).strip().upper()
    norm_targets = {_normalize_text(entry.name), _normalize_text(entry.id)}
    for k, v in quest_states.items():
        if _normalize_text(str(k)) in norm_targets and v:
            return str(v).strip().upper()
    return None


def _evaluate_evidence_rules(
    rules: EvidenceRules,
    *,
    inv_normalized: Sequence[str],
    tile: tuple[int, int, int] | None,
    quest_state: str | None,
    dialogue_norm: str,
) -> tuple[bool, list[str], list[str]]:
    """Evaluate all clauses in `rules`.

    Returns `(passed, matched_reasons, failed_reasons)`.
    """
    matched: list[str] = []
    failed: list[str] = []

    for req_item in rules.inventory_has:
        if _item_present(req_item, inv_normalized):
            matched.append(f"inventory_has:{req_item}")
        else:
            failed.append(f"missing_inventory_item:{req_item}")

    if rules.inventory_any:
        hits = [item for item in rules.inventory_any if _item_present(item, inv_normalized)]
        if hits:
            matched.append(f"inventory_any:{','.join(hits)}")
        else:
            failed.append(f"missing_any_inventory_item:{','.join(rules.inventory_any)}")

    for absent_item in rules.inventory_missing:
        if _item_present(absent_item, inv_normalized):
            failed.append(f"unexpected_inventory_item:{absent_item}")
        else:
            matched.append(f"inventory_missing:{absent_item}")

    if rules.zone_bounds:
        zone_hits = [z.name for z in rules.zone_bounds if z.contains(tile)]
        if zone_hits:
            matched.append(f"zone:{','.join(zone_hits)}")
        else:
            failed.append(
                f"outside_zones:{','.join(z.name for z in rules.zone_bounds)}"
            )

    if rules.quest_state_is is not None:
        if quest_state == rules.quest_state_is:
            matched.append(f"quest_state:{quest_state}")
        else:
            failed.append(
                f"quest_state_mismatch:expected={rules.quest_state_is},got={quest_state}"
            )

    if rules.dialogue_keywords:
        kw_hits = [
            kw for kw in rules.dialogue_keywords if _normalize_text(kw) in dialogue_norm
        ]
        if kw_hits:
            matched.append(f"dialogue:{','.join(kw_hits)}")
        else:
            failed.append(
                f"dialogue_missing_keywords:{','.join(rules.dialogue_keywords)}"
            )

    return (len(failed) == 0, matched, failed)


def _collect_in_progress_evidence(
    entry: QuestEntry,
    *,
    inv_normalized: Sequence[str],
    tile: tuple[int, int, int] | None,
    quest_state: str | None,
    dialogue_norm: str,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Collect any secondary evidence proving a quest/diary is already underway."""
    signals: list[dict[str, Any]] = []
    candidate_stages: list[str] = []

    if quest_state == "IN_PROGRESS":
        signals.append(
            {
                "kind": "quest_state_in_progress",
                "detail": f"quest_states reports {entry.name!r} as IN_PROGRESS",
            }
        )

    ipe = entry.in_progress_evidence
    if ipe.inventory_any or ipe.inventory_has:
        check_items = tuple(dict.fromkeys((*ipe.inventory_any, *ipe.inventory_has)))
        inv_hits = [it for it in check_items if _item_present(it, inv_normalized)]
        if inv_hits:
            signals.append(
                {
                    "kind": "in_progress_inventory_items",
                    "items": inv_hits,
                    "detail": f"Inventory holds mid-quest item(s): {', '.join(inv_hits)}",
                }
            )
    if ipe.zone_bounds:
        zone_hits = [z.name for z in ipe.zone_bounds if z.contains(tile)]
        if zone_hits:
            signals.append(
                {
                    "kind": "in_progress_zone",
                    "zones": zone_hits,
                    "tile": list(tile) if tile is not None else None,
                    "detail": f"Player is inside quest-gated zone(s): {', '.join(zone_hits)}",
                }
            )
    if ipe.dialogue_keywords and dialogue_norm:
        kw_hits = [
            kw for kw in ipe.dialogue_keywords if _normalize_text(kw) in dialogue_norm
        ]
        if kw_hits:
            signals.append(
                {
                    "kind": "in_progress_dialogue",
                    "keywords": kw_hits,
                    "detail": f"Dialogue matches mid-quest keyword(s): {', '.join(kw_hits)}",
                }
            )

    # Check whether any non-initial stage (var_range[0] > 0) matches positive evidence
    for st in entry.stages:
        if st.var_range[0] <= 0:
            continue
        rules = st.evidence_rules
        has_positive_rule = bool(
            rules.inventory_has
            or rules.inventory_any
            or rules.zone_bounds
            or rules.dialogue_keywords
        )
        if not has_positive_rule:
            continue
        passed, matched, _ = _evaluate_evidence_rules(
            rules,
            inv_normalized=inv_normalized,
            tile=tile,
            quest_state=quest_state,
            dialogue_norm=dialogue_norm,
        )
        if passed:
            candidate_stages.append(st.stage_id)
            signals.append(
                {
                    "kind": "non_initial_stage_evidence_match",
                    "stage_id": st.stage_id,
                    "matched": matched,
                    "detail": (
                        f"Evidence matches non-initial stage {st.stage_id!r} "
                        f"(expected var {st.var_range[0]}..{st.var_range[1]})"
                    ),
                }
            )

    return signals, candidate_stages


class QuestDAG:
    """In-memory queryable declarative Quest & Diary DAG."""

    def __init__(
        self,
        entries: Sequence[QuestEntry],
        *,
        schema_version: int = SCHEMA_VERSION,
        metadata: Mapping[str, Any] | None = None,
    ) -> None:
        self.schema_version = schema_version
        self.metadata = dict(metadata or {})
        self._by_id: dict[str, QuestEntry] = {}
        self._by_name_norm: dict[str, QuestEntry] = {}
        for entry in entries:
            if entry.id in self._by_id:
                raise ValueError(f"Duplicate quest DAG entry id: {entry.id!r}")
            self._by_id[entry.id] = entry
            self._by_name_norm[_normalize_text(entry.name)] = entry

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "QuestDAG":
        raw_entries = data.get("entries", [])
        if isinstance(raw_entries, Mapping):
            entries = [QuestEntry.from_dict(v) for v in raw_entries.values()]
        else:
            entries = [QuestEntry.from_dict(v) for v in raw_entries]
        return cls(
            entries,
            schema_version=int(data.get("schema_version", SCHEMA_VERSION)),
            metadata=data.get("metadata", {}),
        )

    @classmethod
    def load(cls, path: str | Path = DEFAULT_DAG_PATH) -> "QuestDAG":
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
        return cls.from_dict(raw)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "metadata": self.metadata,
            "entries": [self._by_id[k].to_dict() for k in sorted(self._by_id)],
        }

    def get(self, quest_id_or_name: str) -> QuestEntry | None:
        if quest_id_or_name in self._by_id:
            return self._by_id[quest_id_or_name]
        norm = _normalize_text(quest_id_or_name)
        if norm in self._by_name_norm:
            return self._by_name_norm[norm]
        # Also tolerate normalized IDs (e.g. hyphen vs underscore)
        alt_id = norm.replace(" ", "_").replace("-", "_")
        return self._by_id.get(alt_id)

    def list_entries(self, kind: str | None = None) -> list[QuestEntry]:
        items = [self._by_id[k] for k in sorted(self._by_id)]
        if kind is not None:
            items = [e for e in items if e.kind == kind]
        return items

    def validate(self) -> list[str]:
        """Validate schema & DAG invariants; returns list of errors (empty == valid)."""
        errors: list[str] = []
        for entry in self._by_id.values():
            if entry.kind not in VALID_KINDS:
                errors.append(f"{entry.id}: invalid kind {entry.kind!r}")
            if entry.var_type not in VALID_VAR_TYPES:
                errors.append(f"{entry.id}: invalid var_type {entry.var_type!r}")
            if entry.var_id < 0:
                errors.append(f"{entry.id}: negative var_id {entry.var_id}")
            if entry.complete_value <= 0:
                errors.append(f"{entry.id}: complete_value must be > 0")
            if not entry.stages:
                errors.append(f"{entry.id}: must define at least one stage")
            stage_ids = {s.stage_id for s in entry.stages}
            if len(stage_ids) != len(entry.stages):
                errors.append(f"{entry.id}: duplicate stage_id found")
            for st in entry.stages:
                lo, hi = st.var_range
                if lo > hi:
                    errors.append(f"{entry.id}.{st.stage_id}: inverted var_range {st.var_range}")
                if st.next_stage_id is not None and st.next_stage_id not in stage_ids:
                    if st.next_stage_id != "COMPLETE":
                        errors.append(
                            f"{entry.id}.{st.stage_id}: dangling next_stage_id {st.next_stage_id!r}"
                        )
                if (
                    st.evidence_rules.quest_state_is is not None
                    and st.evidence_rules.quest_state_is not in VALID_QUEST_STATES
                ):
                    errors.append(
                        f"{entry.id}.{st.stage_id}: invalid quest_state_is "
                        f"{st.evidence_rules.quest_state_is!r}"
                    )
            if "danger_tier" not in entry.encounter_contract:
                errors.append(f"{entry.id}: encounter_contract missing danger_tier")

        # Cycle detection across internal prereq edges
        try:
            self.topological_order()
        except ValueError as exc:
            errors.append(str(exc))
        return errors

    def topological_order(self, target_ids: Sequence[str] | None = None) -> list[str]:
        """Return a deterministic topological order respecting `prereq_quests`."""
        if target_ids is None:
            scope = set(self._by_id.keys())
        else:
            scope = set()
            stack = list(target_ids)
            while stack:
                cur = stack.pop()
                entry = self.get(cur)
                if entry is None or entry.id in scope:
                    continue
                scope.add(entry.id)
                for pre in entry.prereq_quests:
                    pre_entry = self.get(pre)
                    if pre_entry is not None and pre_entry.id not in scope:
                        stack.append(pre_entry.id)

        indegree: dict[str, int] = {qid: 0 for qid in scope}
        dependents: dict[str, list[str]] = {qid: [] for qid in scope}

        for qid in scope:
            entry = self._by_id[qid]
            for pre in entry.prereq_quests:
                pre_entry = self.get(pre)
                if pre_entry is not None and pre_entry.id in scope:
                    dependents[pre_entry.id].append(qid)
                    indegree[qid] += 1

        ready = deque(sorted(qid for qid, deg in indegree.items() if deg == 0))
        order: list[str] = []
        while ready:
            qid = ready.popleft()
            order.append(qid)
            for dep in sorted(dependents[qid]):
                indegree[dep] -= 1
                if indegree[dep] == 0:
                    ready.append(dep)
            ready = deque(sorted(ready))

        if len(order) != len(scope):
            remaining = sorted(scope - set(order))
            raise ValueError(f"Cycle detected in quest prerequisites: {remaining}")
        return order

    def check_prerequisites(
        self,
        quest_id: str,
        *,
        completed_quests: Sequence[str] | Mapping[str, str],
        skills: Mapping[str, int],
    ) -> PrereqCheck:
        entry = self.get(quest_id)
        if entry is None:
            raise KeyError(f"Unknown quest/diary id: {quest_id!r}")

        completed_norm: set[str] = set()
        if isinstance(completed_quests, Mapping):
            for k, v in completed_quests.items():
                if str(v).strip().upper() == "FINISHED":
                    completed_norm.add(_normalize_text(str(k)))
                    e = self.get(str(k))
                    if e is not None:
                        completed_norm.add(_normalize_text(e.id))
                        completed_norm.add(_normalize_text(e.name))
        else:
            for q in completed_quests:
                completed_norm.add(_normalize_text(str(q)))
                e = self.get(str(q))
                if e is not None:
                    completed_norm.add(_normalize_text(e.id))
                    completed_norm.add(_normalize_text(e.name))

        missing_quests: list[str] = []
        for pre in entry.prereq_quests:
            pre_entry = self.get(pre)
            keys = {_normalize_text(pre)}
            if pre_entry is not None:
                keys.add(_normalize_text(pre_entry.id))
                keys.add(_normalize_text(pre_entry.name))
            if not (keys & completed_norm):
                missing_quests.append(pre_entry.name if pre_entry is not None else pre)

        skills_norm = {_normalize_text(k): int(v) for k, v in skills.items()}
        missing_skills: dict[str, tuple[int, int]] = {}
        for sk, req_lvl in entry.prereq_skills.items():
            cur_lvl = skills_norm.get(_normalize_text(sk), 1)
            if cur_lvl < req_lvl:
                missing_skills[sk] = (cur_lvl, req_lvl)

        return PrereqCheck(
            quest_id=entry.id,
            admissible=(not missing_quests and not missing_skills),
            missing_quests=tuple(missing_quests),
            missing_skills=missing_skills,
        )

    def resolve_stage(
        self,
        quest_id: str,
        *,
        vars_map: Mapping[Any, Any] | None,
        quest_states: Mapping[str, str] | None,
        inventory_names: Sequence[str],
        player_tile: tuple[int, int, int] | Sequence[int] | Mapping[str, Any] | None,
        dialogue_text: str = "",
    ) -> QuestResolution:
        """Resolve current quest/diary stage via multi-evidence reconciliation."""
        entry = self.get(quest_id)
        if entry is None:
            return QuestResolution(
                quest_id=quest_id,
                quest_name=quest_id,
                status="UNKNOWN_QUEST",
                conflicts=({"kind": "unknown_quest_id", "detail": f"No DAG entry for {quest_id!r}"},),
            )

        raw_var = _extract_var_value(vars_map, entry.var_type, entry.var_id)
        quest_state = _extract_quest_state(quest_states, entry)
        inv_normalized = [_normalize_text(x) for x in inventory_names if x]
        tile = _normalize_tile(player_tile)
        dialogue_norm = _normalize_text(dialogue_text)

        base_kwargs: dict[str, Any] = {
            "quest_id": entry.id,
            "quest_name": entry.name,
            "var_type": entry.var_type,
            "var_id": entry.var_id,
            "raw_var": raw_var,
            "quest_state": quest_state,
            "encounter_contract": entry.encounter_contract,
        }

        # 1. Check completion & completion-vs-var conflicts
        if quest_state == "FINISHED":
            if raw_var is not None and raw_var < entry.complete_value:
                return QuestResolution(
                    **base_kwargs,
                    status="VARBIT_CONFLICT_UNKNOWN",
                    conflicts=(
                        {
                            "kind": "finished_quest_low_var",
                            "var_type": entry.var_type,
                            "var_id": entry.var_id,
                            "raw_var": raw_var,
                            "complete_value": entry.complete_value,
                            "detail": (
                                f"quest_states reports FINISHED for {entry.name!r} "
                                f"but {entry.var_type} {entry.var_id} == {raw_var} "
                                f"(< {entry.complete_value})"
                            ),
                        },
                    ),
                )
            return QuestResolution(
                **base_kwargs,
                status="COMPLETE",
                stage_id="COMPLETE",
                matched_evidence=("quest_state:FINISHED",),
            )

        if raw_var is not None and raw_var >= entry.complete_value:
            if quest_state in ("NOT_STARTED", "IN_PROGRESS"):
                return QuestResolution(
                    **base_kwargs,
                    status="VARBIT_CONFLICT_UNKNOWN",
                    conflicts=(
                        {
                            "kind": "complete_var_unfinished_state",
                            "var_type": entry.var_type,
                            "var_id": entry.var_id,
                            "raw_var": raw_var,
                            "complete_value": entry.complete_value,
                            "quest_state": quest_state,
                            "detail": (
                                f"{entry.var_type} {entry.var_id} == {raw_var} (>= {entry.complete_value}) "
                                f"contradicts quest_state={quest_state}"
                            ),
                        },
                    ),
                )
            return QuestResolution(
                **base_kwargs,
                status="COMPLETE",
                stage_id="COMPLETE",
                matched_evidence=(f"{entry.var_type}:{entry.var_id}>={entry.complete_value}",),
            )

        # 2. Check missing var telemetry
        if raw_var is None:
            signals, candidates = _collect_in_progress_evidence(
                entry,
                inv_normalized=inv_normalized,
                tile=tile,
                quest_state=quest_state,
                dialogue_norm=dialogue_norm,
            )
            if signals:
                return QuestResolution(
                    **base_kwargs,
                    status="VARBIT_CONFLICT_UNKNOWN",
                    conflicts=tuple(
                        [
                            {
                                "kind": "missing_var_while_in_progress",
                                "var_type": entry.var_type,
                                "var_id": entry.var_id,
                                "detail": (
                                    f"Missing {entry.var_type} {entry.var_id} while secondary "
                                    f"evidence shows {entry.name!r} is in progress"
                                ),
                            },
                            *signals,
                        ]
                    ),
                    candidate_stage_ids=tuple(candidates),
                )
            return QuestResolution(
                **base_kwargs,
                status="AMBIGUOUS_STATE",
                conflicts=(
                    {
                        "kind": "missing_var_value",
                        "var_type": entry.var_type,
                        "var_id": entry.var_id,
                        "detail": f"No value provided for {entry.var_type} {entry.var_id}",
                    },
                ),
            )

        # 3. Hard anti-reset invariant: var == 0 MUST NOT reset an in-progress quest to stage 0!
        if raw_var == 0:
            signals, candidates = _collect_in_progress_evidence(
                entry,
                inv_normalized=inv_normalized,
                tile=tile,
                quest_state=quest_state,
                dialogue_norm=dialogue_norm,
            )
            if signals:
                conflicts = [
                    {
                        "kind": "zero_var_in_progress_conflict",
                        "var_type": entry.var_type,
                        "var_id": entry.var_id,
                        "raw_var": 0,
                        "quest_state": quest_state,
                        "detail": (
                            f"{entry.var_type} {entry.var_id} returned 0 for {entry.name!r}, "
                            f"contradicting {len(signals)} in-progress evidence signal(s); "
                            "refusing silent reset to stage 0"
                        ),
                    },
                    *signals,
                ]
                return QuestResolution(
                    **base_kwargs,
                    status="VARBIT_CONFLICT_UNKNOWN",
                    conflicts=tuple(conflicts),
                    candidate_stage_ids=tuple(dict.fromkeys(candidates)),
                )

        # 4. Nonzero var while quest_state says NOT_STARTED is also a var/state conflict
        if raw_var > 0 and quest_state == "NOT_STARTED":
            return QuestResolution(
                **base_kwargs,
                status="VARBIT_CONFLICT_UNKNOWN",
                conflicts=(
                    {
                        "kind": "nonzero_var_not_started_conflict",
                        "var_type": entry.var_type,
                        "var_id": entry.var_id,
                        "raw_var": raw_var,
                        "quest_state": quest_state,
                        "detail": (
                            f"{entry.var_type} {entry.var_id} == {raw_var} (> 0) "
                            f"contradicts quest_state=NOT_STARTED for {entry.name!r}"
                        ),
                    },
                ),
            )

        # 5. Match candidate stages by var_range + multi-evidence rules
        in_range = [
            st for st in entry.stages if st.var_range[0] <= raw_var <= st.var_range[1]
        ]
        if not in_range:
            return QuestResolution(
                **base_kwargs,
                status="VARBIT_CONFLICT_UNKNOWN",
                conflicts=(
                    {
                        "kind": "unmapped_var_value",
                        "var_type": entry.var_type,
                        "var_id": entry.var_id,
                        "raw_var": raw_var,
                        "detail": (
                            f"No stage covers {entry.var_type} {entry.var_id} == {raw_var} "
                            f"for {entry.name!r}"
                        ),
                    },
                ),
            )

        admissible: list[tuple[int, QuestStage, list[str]]] = []
        rejected_reasons: list[dict[str, Any]] = []
        for st in in_range:
            passed, matched, failed = _evaluate_evidence_rules(
                st.evidence_rules,
                inv_normalized=inv_normalized,
                tile=tile,
                quest_state=quest_state,
                dialogue_norm=dialogue_norm,
            )
            if passed:
                admissible.append((st.evidence_rules.specificity(), st, matched))
            else:
                rejected_reasons.append(
                    {
                        "kind": "stage_evidence_rejected",
                        "stage_id": st.stage_id,
                        "failed": failed,
                    }
                )

        if not admissible:
            return QuestResolution(
                **base_kwargs,
                status="VARBIT_CONFLICT_UNKNOWN",
                conflicts=tuple(
                    [
                        {
                            "kind": "no_stage_evidence_satisfied",
                            "var_type": entry.var_type,
                            "var_id": entry.var_id,
                            "raw_var": raw_var,
                            "detail": (
                                f"{len(in_range)} stage(s) matched var {raw_var} for {entry.name!r} "
                                "but none satisfied evidence_rules"
                            ),
                        },
                        *rejected_reasons,
                    ]
                ),
                candidate_stage_ids=tuple(st.stage_id for st in in_range),
            )

        max_spec = max(score for score, _, _ in admissible)
        top_matches = [(st, matched) for score, st, matched in admissible if score == max_spec]

        if len(top_matches) > 1:
            return QuestResolution(
                **base_kwargs,
                status="AMBIGUOUS_STATE",
                conflicts=(
                    {
                        "kind": "ambiguous_stage_tie",
                        "var_type": entry.var_type,
                        "var_id": entry.var_id,
                        "raw_var": raw_var,
                        "candidates": [st.stage_id for st, _ in top_matches],
                        "detail": (
                            f"Multiple stages tied at specificity {max_spec} for "
                            f"{entry.name!r} at {entry.var_type} {entry.var_id} == {raw_var}"
                        ),
                    },
                ),
                candidate_stage_ids=tuple(st.stage_id for st, _ in top_matches),
            )

        winner, matched = top_matches[0]
        return QuestResolution(
            **base_kwargs,
            status="RESOLVED",
            stage_id=winner.stage_id,
            stage=winner,
            matched_evidence=tuple([f"{entry.var_type}:{entry.var_id}={raw_var}", *matched]),
            candidate_stage_ids=(winner.stage_id,),
        )


_DEFAULT_DAG_CACHE: QuestDAG | None = None


def load_default_dag(path: str | Path = DEFAULT_DAG_PATH) -> QuestDAG:
    global _DEFAULT_DAG_CACHE
    resolved = Path(path).resolve()
    if resolved == DEFAULT_DAG_PATH.resolve():
        if _DEFAULT_DAG_CACHE is None:
            _DEFAULT_DAG_CACHE = QuestDAG.load(resolved)
        return _DEFAULT_DAG_CACHE
    return QuestDAG.load(resolved)


def resolve_quest_stage(
    quest_id: str,
    *,
    vars_map: Mapping[Any, Any] | None,
    quest_states: Mapping[str, str] | None,
    inventory_names: Sequence[str],
    player_tile: tuple[int, int, int] | Sequence[int] | Mapping[str, Any] | None,
    dialogue_text: str = "",
    dag: QuestDAG | None = None,
) -> QuestResolution:
    """Resolve a quest or diary stage using multi-evidence reconciliation."""
    active_dag = dag if dag is not None else load_default_dag()
    return active_dag.resolve_stage(
        quest_id,
        vars_map=vars_map,
        quest_states=quest_states,
        inventory_names=inventory_names,
        player_tile=player_tile,
        dialogue_text=dialogue_text,
    )


def main(argv: Sequence[str] | None = None) -> int:
    import argparse
    import dataclasses
    import json

    parser = argparse.ArgumentParser(description="Declarative varbit-keyed Quest/Diary DAG lookup.")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("list", help="List all quests and diaries in the compiled DAG.")
    p_show = sub.add_parser("show", help="Show full stage spec for a quest or diary ID/name.")
    p_show.add_argument("quest_id")
    args = parser.parse_args(argv)
    dag = load_default_dag()
    if args.cmd == "list":
        print(json.dumps({"entries": [{"id": e.id, "name": e.name, "kind": e.kind, "var_type": e.var_type, "var_id": e.var_id} for e in dag.list_entries()]}, indent=2))
        return 0
    entry = dag.get(args.quest_id)
    if entry is None:
        print(json.dumps({"ok": False, "error": f"unknown_quest:{args.quest_id}"}))
        return 1
    print(json.dumps(entry.to_dict(), indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
