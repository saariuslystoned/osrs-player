#!/usr/bin/env python3
"""Phase 4 Exception-Driven Executive Supervisor Interface.

Removes the Cloud Strategist (`gpt-6.3-astra` / `gpt-6.1-sol`) from routine
clicking, loadouts, budgets, and per-step execution:
- Clear, admissible state -> deterministic dispatch to Phase 3 async local
  tactical runners (`action="dispatch_runner"`, `cloud_escalation=False`,
  `llm_calls=0`).
- Healthy active async job -> deterministic poll (`action="poll_runner"`,
  `cloud_escalation=False`, `llm_calls=0`).
- True exceptions ONLY -> escalate to Cloud Strategist (`action="escalate_strategist"`):
    * `AMBIGUOUS_STATE`
    * `VARBIT_CONFLICT_UNKNOWN`
    * `INTERRUPTED_MODAL`
    * `OBJECTIVE_INADMISSIBLE`
    * `NOVEL_UNMAPPED_UI` (the SOLE exception permitting `allow_game_image=True`)
- Automatic deterministic replay fixture recording
  (`record_failed_transition_fixture`) so every failure compounds into
  regression coverage.

Python 3.12+ stdlib only.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import json
from pathlib import Path
import re
from typing import Any, Mapping, Sequence

# Exception taxonomy (the ONLY reasons the Cloud Strategist is woken)
EXC_AMBIGUOUS_STATE = "AMBIGUOUS_STATE"
EXC_VARBIT_CONFLICT_UNKNOWN = "VARBIT_CONFLICT_UNKNOWN"
EXC_INTERRUPTED_MODAL = "INTERRUPTED_MODAL"
EXC_OBJECTIVE_INADMISSIBLE = "OBJECTIVE_INADMISSIBLE"
EXC_NOVEL_UNMAPPED_UI = "NOVEL_UNMAPPED_UI"

VALID_EXCEPTION_KINDS = frozenset(
    {
        EXC_AMBIGUOUS_STATE,
        EXC_VARBIT_CONFLICT_UNKNOWN,
        EXC_INTERRUPTED_MODAL,
        EXC_OBJECTIVE_INADMISSIBLE,
        EXC_NOVEL_UNMAPPED_UI,
    }
)

SUPPORTED_STRATEGIST_MODELS = ("gpt-6.1-sol", "gpt-6.3-astra")

FIXTURE_SCHEMA_VERSION = 1

_SAFE_NAME_RE = re.compile(r"[^a-z0-9_]+")

# Allowed actions the Cloud Strategist may return (zero raw HID clicks!)
ALLOWED_STRATEGIST_RESPONSES = (
    "reconcile_stage",
    "select_objective",
    "propose_spec_patch",
    "dismiss_modal_rule",
    "defer_objective",
)


@dataclass(frozen=True)
class SupervisorDecision:
    action: str  # dispatch_runner | poll_runner | escalate_strategist | idle_complete
    cloud_escalation: bool
    llm_calls: int
    allow_game_image: bool
    reason: str
    exception_kind: str | None = None
    strategist_model: str | None = None
    runner_dispatch: dict[str, Any] | None = None
    strategist_packet: dict[str, Any] | None = None
    fixture_path: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "action": self.action,
            "cloud_escalation": self.cloud_escalation,
            "llm_calls": self.llm_calls,
            "allow_game_image": self.allow_game_image,
            "reason": self.reason,
            "exception_kind": self.exception_kind,
            "strategist_model": self.strategist_model,
            "runner_dispatch": self.runner_dispatch,
            "strategist_packet": self.strategist_packet,
            "fixture_path": self.fixture_path,
            "metadata": dict(self.metadata),
        }


def _to_mapping(obj: Any) -> dict[str, Any] | None:
    if obj is None:
        return None
    if isinstance(obj, Mapping):
        return dict(obj)
    if hasattr(obj, "to_dict") and callable(obj.to_dict):
        return dict(obj.to_dict())
    raise TypeError(f"Expected mapping or object with .to_dict(), got {type(obj).__name__}")


def _canonical_json(payload: Any) -> str:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)


def _deterministic_idempotency_key(
    *,
    objective_id: str,
    stage_id: str | None,
    plan_version: Any,
    fencing_epoch: Any,
) -> str:
    raw = _canonical_json(
        {
            "objective_id": objective_id,
            "stage_id": stage_id,
            "plan_version": plan_version,
            "fencing_epoch": fencing_epoch,
        }
    )
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]
    safe_obj = _SAFE_NAME_RE.sub("_", objective_id.lower()).strip("_") or "obj"
    return f"p4_{safe_obj}_{digest}"


def _build_strategist_packet(
    *,
    strategist_model: str,
    exception_kind: str,
    reason: str,
    ledger_view: Mapping[str, Any],
    objective_queue: Sequence[Mapping[str, Any]],
    active_job_status: Mapping[str, Any] | None,
    quest_resolution: Mapping[str, Any] | None,
) -> dict[str, Any]:
    allow_image = exception_kind == EXC_NOVEL_UNMAPPED_UI
    return {
        "model": strategist_model,
        "exception_kind": exception_kind,
        "reason": reason,
        "allow_game_image": allow_image,
        "allowed_responses": list(ALLOWED_STRATEGIST_RESPONSES),
        "ledger_summary": {
            "plan_version": ledger_view.get("plan_version"),
            "fencing_epoch": ledger_view.get("fencing_epoch"),
            "tick": ledger_view.get("tick"),
            "player_tile": ledger_view.get("player_tile"),
            "danger_tier": ledger_view.get("danger_tier"),
            "critical_state_stale": bool(ledger_view.get("critical_state_stale", False)),
        },
        "objective_queue_head": [dict(obj) for obj in list(objective_queue)[:3]],
        "active_job_status": None if active_job_status is None else dict(active_job_status),
        "quest_resolution": None if quest_resolution is None else dict(quest_resolution),
    }


def record_failed_transition_fixture(
    fixture_dir: str | Path,
    *,
    incident_kind: str,
    pre_state: Mapping[str, Any],
    intent: Mapping[str, Any],
    observed_outcome: Mapping[str, Any],
    notes: str = "",
) -> Path:
    """Write a deterministic, content-addressed replay fixture for a failed transition.

    Identical `(incident_kind, pre_state, intent, observed_outcome)` inputs
    produce byte-for-byte identical filenames and JSON payloads so failure
    capture deduplicates cleanly and feeds regression suites directly.
    """
    norm_kind = str(incident_kind).strip().upper()
    core_payload = {
        "incident_kind": norm_kind,
        "pre_state": dict(pre_state),
        "intent": dict(intent),
        "observed_outcome": dict(observed_outcome),
    }
    digest = hashlib.sha256(_canonical_json(core_payload).encode("utf-8")).hexdigest()[:12]
    safe_kind = _SAFE_NAME_RE.sub("_", norm_kind.lower()).strip("_") or "incident"
    fixture_id = f"{safe_kind}_{digest}"

    expected_exception = (
        norm_kind if norm_kind in VALID_EXCEPTION_KINDS else EXC_AMBIGUOUS_STATE
    )
    fixture_doc: dict[str, Any] = {
        "schema_version": FIXTURE_SCHEMA_VERSION,
        "fixture_id": fixture_id,
        "incident_kind": norm_kind,
        "pre_state": dict(pre_state),
        "intent": dict(intent),
        "observed_outcome": dict(observed_outcome),
        "expected": {
            "action": "escalate_strategist",
            "cloud_escalation": True,
            "exception_kind": expected_exception,
            "allow_game_image": expected_exception == EXC_NOVEL_UNMAPPED_UI,
        },
        "notes": notes,
    }

    target_dir = Path(fixture_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    out_path = target_dir / f"{fixture_id}.json"
    out_path.write_text(
        json.dumps(fixture_doc, indent=2, sort_keys=True, default=str) + "\n",
        encoding="utf-8",
    )
    return out_path


def _select_runner_kind(
    objective: Mapping[str, Any],
    quest_res: Mapping[str, Any] | None,
) -> str:
    if objective.get("runner_kind"):
        return str(objective["runner_kind"])
    stage = (quest_res or {}).get("stage") or {}
    if stage.get("puzzle_solver"):
        return "puzzle_solver_runner"
    obj_kind = str(objective.get("kind", "")).lower()
    if obj_kind in ("bank", "ge", "restock", "bank_ge"):
        return "bank_ge"
    if obj_kind in ("combat", "boss"):
        return "combat"
    if obj_kind in ("walk", "travel"):
        return "walk"
    return "quest_stage_runner"


def next_supervisor_decision(
    ledger_view: Mapping[str, Any],
    objective_queue: Sequence[Mapping[str, Any]],
    active_job_status: Mapping[str, Any] | None,
    quest_resolution: Any | None,
    *,
    strategist_model: str = "gpt-6.1-sol",
    fixture_dir: str | Path | None = None,
) -> SupervisorDecision:
    """Decide whether to dispatch/poll a deterministic local runner or escalate to Cloud Strategist.

    Guarantees:
    - Routine clear & admissible states return `action="dispatch_runner"` (or
      `"poll_runner"` for healthy in-flight jobs) with `cloud_escalation=False`,
      `llm_calls=0`, and `allow_game_image=False`.
    - Cloud Strategist escalation occurs ONLY for true exceptions:
      `AMBIGUOUS_STATE`, `VARBIT_CONFLICT_UNKNOWN`, `INTERRUPTED_MODAL`,
      `OBJECTIVE_INADMISSIBLE`, `NOVEL_UNMAPPED_UI`.
    - `allow_game_image` is `True` strictly for `NOVEL_UNMAPPED_UI` and
      `False` for every other outcome.
    """
    qres = _to_mapping(quest_resolution)
    job = _to_mapping(active_job_status)
    queue = [dict(item) for item in objective_queue]

    def _escalate(
        exception_kind: str,
        reason: str,
        *,
        intent: Mapping[str, Any],
        observed_outcome: Mapping[str, Any],
    ) -> SupervisorDecision:
        allow_img = exception_kind == EXC_NOVEL_UNMAPPED_UI
        packet = _build_strategist_packet(
            strategist_model=strategist_model,
            exception_kind=exception_kind,
            reason=reason,
            ledger_view=ledger_view,
            objective_queue=queue,
            active_job_status=job,
            quest_resolution=qres,
        )
        fpath: str | None = None
        if fixture_dir is not None:
            saved = record_failed_transition_fixture(
                fixture_dir,
                incident_kind=exception_kind,
                pre_state={
                    "ledger_view": dict(ledger_view),
                    "objective_queue": queue[:3],
                },
                intent=intent,
                observed_outcome=observed_outcome,
                notes=reason,
            )
            fpath = str(saved)
        return SupervisorDecision(
            action="escalate_strategist",
            cloud_escalation=True,
            llm_calls=1,
            allow_game_image=allow_img,
            reason=reason,
            exception_kind=exception_kind,
            strategist_model=strategist_model,
            strategist_packet=packet,
            fixture_path=fpath,
        )

    # 1. Active Phase 3 runner job interrupts & exceptions take priority
    if job is not None:
        j_status = str(job.get("status", "")).strip().upper()
        if j_status == EXC_NOVEL_UNMAPPED_UI or bool(job.get("unmapped_ui")):
            return _escalate(
                EXC_NOVEL_UNMAPPED_UI,
                str(job.get("reason") or "Active runner encountered unmapped UI widget/screen."),
                intent={"job_id": job.get("job_id"), "runner_kind": job.get("runner_kind")},
                observed_outcome=job,
            )
        if j_status == EXC_INTERRUPTED_MODAL or bool(job.get("interrupted_modal")):
            return _escalate(
                EXC_INTERRUPTED_MODAL,
                str(job.get("reason") or "Active runner interrupted by unexpected modal dialog."),
                intent={"job_id": job.get("job_id"), "runner_kind": job.get("runner_kind")},
                observed_outcome=job,
            )
        if j_status in ("UNKNOWN", "AMBIGUOUS_STATE", "SUBMISSION_TIMEOUT_UNKNOWN"):
            return _escalate(
                EXC_AMBIGUOUS_STATE,
                str(
                    job.get("reason")
                    or f"Active runner ended in {j_status}; refusing blind retry."
                ),
                intent={"job_id": job.get("job_id"), "idempotency_key": job.get("idempotency_key")},
                observed_outcome=job,
            )
        if j_status in ("INADMISSIBLE", "ADMISSION_DENIED", EXC_OBJECTIVE_INADMISSIBLE):
            return _escalate(
                EXC_OBJECTIVE_INADMISSIBLE,
                str(job.get("reason") or "Runner reported objective admission denied."),
                intent={"job_id": job.get("job_id"), "objective_id": job.get("objective_id")},
                observed_outcome=job,
            )
        if j_status in ("RUNNING", "IN_PROGRESS", "PENDING"):
            return SupervisorDecision(
                action="poll_runner",
                cloud_escalation=False,
                llm_calls=0,
                allow_game_image=False,
                reason=f"Async runner job {job.get('job_id')!r} is healthy ({j_status}); polling locally.",
                runner_dispatch={
                    "job_id": job.get("job_id"),
                    "idempotency_key": job.get("idempotency_key"),
                    "runner_kind": job.get("runner_kind"),
                },
            )

    # 2. Ledger-level unmapped UI / modal / ambiguity checks
    if bool(ledger_view.get("unmapped_ui")):
        return _escalate(
            EXC_NOVEL_UNMAPPED_UI,
            str(ledger_view.get("unmapped_ui_reason") or "Unmapped UI state reported by observer."),
            intent={"phase": "ledger_observation"},
            observed_outcome={"unmapped_ui": True, "widget_ids": ledger_view.get("widget_ids")},
        )
    if bool(ledger_view.get("unexpected_modal")):
        return _escalate(
            EXC_INTERRUPTED_MODAL,
            str(ledger_view.get("modal_reason") or "Unexpected modal open before dispatch."),
            intent={"phase": "pre_dispatch_check"},
            observed_outcome={"unexpected_modal": True, "modal_text": ledger_view.get("modal_text")},
        )
    if bool(ledger_view.get("state_ambiguous")) or bool(ledger_view.get("critical_state_stale")):
        return _escalate(
            EXC_AMBIGUOUS_STATE,
            str(ledger_view.get("ambiguity_reason") or "Ledger critical state is stale or ambiguous."),
            intent={"phase": "ledger_read"},
            observed_outcome={
                "state_ambiguous": bool(ledger_view.get("state_ambiguous")),
                "critical_state_stale": bool(ledger_view.get("critical_state_stale")),
            },
        )

    # 3. Quest/Diary multi-evidence resolution exceptions (NEVER silently reset stage 0!)
    if qres is not None:
        q_status = str(qres.get("status", "")).strip().upper()
        if q_status == EXC_VARBIT_CONFLICT_UNKNOWN:
            return _escalate(
                EXC_VARBIT_CONFLICT_UNKNOWN,
                (
                    f"Quest stage var conflict for {qres.get('quest_name') or qres.get('quest_id')}: "
                    f"refusing stage-0 reset; escalating to reconcile."
                ),
                intent={
                    "quest_id": qres.get("quest_id"),
                    "var_type": qres.get("var_type"),
                    "var_id": qres.get("var_id"),
                },
                observed_outcome=qres,
            )
        if q_status in (EXC_AMBIGUOUS_STATE, "UNKNOWN_QUEST"):
            return _escalate(
                EXC_AMBIGUOUS_STATE,
                f"Quest stage resolution returned {q_status} for {qres.get('quest_id')!r}.",
                intent={"quest_id": qres.get("quest_id")},
                observed_outcome=qres,
            )

    # 4. Objective queue selection & plan_version / admissibility verification
    if not queue:
        return SupervisorDecision(
            action="idle_complete",
            cloud_escalation=False,
            llm_calls=0,
            allow_game_image=False,
            reason="Objective queue is empty; no runner dispatch required.",
        )

    ledger_plan_ver = ledger_view.get("plan_version")
    inadmissible_reasons: list[dict[str, Any]] = []
    chosen: dict[str, Any] | None = None

    for obj in queue:
        obj_status = str(obj.get("status", "PENDING")).strip().upper()
        if obj_status in ("COMPLETE", "COMPLETED", "DONE"):
            continue
        obj_plan_ver = obj.get("plan_version")
        if (
            ledger_plan_ver is not None
            and obj_plan_ver is not None
            and int(obj_plan_ver) != int(ledger_plan_ver)
        ):
            inadmissible_reasons.append(
                {
                    "objective_id": obj.get("id") or obj.get("objective_id"),
                    "reason": f"stale_plan_version:obj={obj_plan_ver},ledger={ledger_plan_ver}",
                }
            )
            continue
        if obj.get("admissible") is False or obj_status == "INADMISSIBLE":
            inadmissible_reasons.append(
                {
                    "objective_id": obj.get("id") or obj.get("objective_id"),
                    "reason": obj.get("inadmissible_reason") or "admission_gate_denied",
                }
            )
            continue
        chosen = obj
        break

    if chosen is None:
        if inadmissible_reasons:
            return _escalate(
                EXC_OBJECTIVE_INADMISSIBLE,
                f"No admissible objectives remain in queue ({len(inadmissible_reasons)} blocked).",
                intent={"queue_size": len(queue)},
                observed_outcome={"inadmissible_objectives": inadmissible_reasons},
            )
        return SupervisorDecision(
            action="idle_complete",
            cloud_escalation=False,
            llm_calls=0,
            allow_game_image=False,
            reason="All objectives in queue are already complete.",
        )

    # 5. Clear & admissible state -> Deterministic Phase 3 async runner dispatch (0 LLM calls!)
    obj_id = str(chosen.get("id") or chosen.get("objective_id") or chosen.get("quest_id") or "objective")
    stage = (qres or {}).get("stage") or {}
    stage_id = (qres or {}).get("stage_id") or chosen.get("stage_id")
    runner_kind = _select_runner_kind(chosen, qres)
    idem_key = _deterministic_idempotency_key(
        objective_id=obj_id,
        stage_id=stage_id,
        plan_version=ledger_plan_ver,
        fencing_epoch=ledger_view.get("fencing_epoch"),
    )

    dispatch_payload: dict[str, Any] = {
        "runner_kind": runner_kind,
        "objective_id": obj_id,
        "stage_id": stage_id,
        "idempotency_key": idem_key,
        "plan_version": ledger_plan_ver,
        "fencing_epoch": ledger_view.get("fencing_epoch"),
        "target_tile": stage.get("target_tile") or chosen.get("target_tile"),
        "target_npc_or_object": stage.get("target_npc_or_object")
        or chosen.get("target_npc_or_object"),
        "puzzle_solver": stage.get("puzzle_solver") or chosen.get("puzzle_solver"),
        "encounter_contract": (qres or {}).get("encounter_contract")
        or chosen.get("encounter_contract"),
    }

    return SupervisorDecision(
        action="dispatch_runner",
        cloud_escalation=False,
        llm_calls=0,
        allow_game_image=False,
        reason=(
            f"Clear & admissible state for {obj_id!r} (stage={stage_id!r}); "
            f"dispatching deterministic {runner_kind!r} locally with 0 LLM calls."
        ),
        runner_dispatch=dispatch_payload,
        metadata={"skipped_inadmissible_count": len(inadmissible_reasons)},
    )


def replay_transition_fixture(
    fixture_path: str | Path,
    *,
    strategist_model: str = "gpt-6.1-sol",
) -> tuple[bool, SupervisorDecision, dict[str, Any]]:
    """Replay a recorded transition fixture through `next_supervisor_decision` and verify expectations."""
    doc = json.loads(Path(fixture_path).read_text(encoding="utf-8"))
    pre = doc["pre_state"]
    obs = doc["observed_outcome"]
    kind = doc["incident_kind"]

    ledger = dict(pre.get("ledger_view", {}))
    queue = list(pre.get("objective_queue", []))
    active_job = None
    qres = None

    if kind == EXC_VARBIT_CONFLICT_UNKNOWN:
        qres = obs
    elif kind in (EXC_INTERRUPTED_MODAL, EXC_NOVEL_UNMAPPED_UI):
        active_job = obs if "job_id" in obs or "status" in obs else None
        if active_job is None:
            if kind == EXC_INTERRUPTED_MODAL:
                ledger["unexpected_modal"] = True
            else:
                ledger["unmapped_ui"] = True
    elif kind == EXC_OBJECTIVE_INADMISSIBLE:
        if not queue or all(o.get("admissible", True) for o in queue):
            queue = [{"id": "fixture_blocked_obj", "admissible": False, "inadmissible_reason": "fixture_replay"}]
    else:
        if isinstance(obs, Mapping) and obs.get("status") in ("UNKNOWN", "AMBIGUOUS_STATE", "SUBMISSION_TIMEOUT_UNKNOWN"):
            active_job = obs
        else:
            ledger["state_ambiguous"] = True

    decision = next_supervisor_decision(
        ledger,
        queue,
        active_job,
        qres,
        strategist_model=strategist_model,
    )
    expected = doc["expected"]
    matched = (
        decision.action == expected["action"]
        and decision.cloud_escalation == expected["cloud_escalation"]
        and decision.exception_kind == expected["exception_kind"]
        and decision.allow_game_image == expected["allow_game_image"]
    )
    return matched, decision, doc
