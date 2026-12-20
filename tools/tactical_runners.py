#!/usr/bin/env python3
"""Idempotent Async Local Tactical Job Manager (Phase 3).

Decouples long-running tactical OSRS execution (`combat`, `walk`, `bank_ge`,
`dialogue_modal`) from the 30-second cloud tool timeout using a durable
SQLite WAL job registry (`start / poll / cancel / reconcile`).

Hard invariants enforced:
1. Durable idempotency (`0` duplicate jobs):
   - Every `start_job` requires a caller-generated `idempotency_key`.
   - Submission timeout is classified as `UNKNOWN` (never blindly retried).
   - `reconcile_submission_timeout(idempotency_key)` checks durable acceptance
     before resubmission; repeating `start_job` with the same `idempotency_key`
     returns the existing job handle without spawning a duplicate worker.
2. Linearizable epoch fencing (`0` stale-epoch dispatches):
   - Every job binds to a `fencing_epoch`.
   - If the authoritative `fencing_epoch` jumps (e.g. P0 emergency teleport or
     supervisor drain), all active jobs bound to older epochs transition
     immediately to `ABORTED_EPOCH_JUMP` and paused workers resuming later
     abort before dispatching any further step.
3. Global unexpected-modal interrupt:
   - If telemetry reports an unexpected blocking confirmation/warning modal
     while a runner is executing, the job transitions cleanly to
     `INTERRUPTED_MODAL` with the exact modal payload rather than blind-clicking.

Python 3.12+ standard library only.
"""
from __future__ import annotations

import argparse
import dataclasses
import json
import sqlite3
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Mapping

SUPPORTED_RUNNER_KINDS: frozenset[str] = frozenset({
    "combat",
    "walk",
    "bank_ge",
    "dialogue_modal",
    "interact",
})

# Job lifecycle states
STATUS_PENDING = "PENDING"
STATUS_RUNNING = "RUNNING"
STATUS_SUSPENDED_TIER_A = "SUSPENDED_TIER_A"
STATUS_COMPLETED = "COMPLETED"
STATUS_FAILED = "FAILED"
STATUS_CANCELLED = "CANCELLED"
STATUS_ABORTED_EPOCH_JUMP = "ABORTED_EPOCH_JUMP"
STATUS_INTERRUPTED_MODAL = "INTERRUPTED_MODAL"
STATUS_UNKNOWN = "UNKNOWN"

ACTIVE_STATES: frozenset[str] = frozenset({STATUS_PENDING, STATUS_RUNNING, STATUS_SUSPENDED_TIER_A})
TERMINAL_STATES: frozenset[str] = frozenset({
    STATUS_COMPLETED,
    STATUS_FAILED,
    STATUS_CANCELLED,
    STATUS_ABORTED_EPOCH_JUMP,
    STATUS_INTERRUPTED_MODAL,
})

# Domain result statuses that MUST NOT masquerade as STATUS_COMPLETED (Charter v6 B1.1)
NON_COMPLETED_RESULT_STATUSES: frozenset[str] = frozenset({
    "stuck",
    "admission_denied",
    "staging_blocked",
    "escalated",
    "step_limit_reached",
    "boss_not_found",
    "no_casts_timeout",
    "error",
    "aborted",
    "reconcile_required",
    "obstacle",
    "minimap_click_unwalkable",
    "walk_stopped",
    "transition_stopped",
    "stopped",
    "low_hp_abort",
})

# Submission reconciliation outcomes
RECONCILE_ACCEPTED = "ACCEPTED"
RECONCILE_NOT_ACCEPTED = "NOT_ACCEPTED"

DEFAULT_DB_PATH = Path(__file__).resolve().parent.parent / "ledger" / "tactical_jobs.sqlite3"


class TacticalRunnerError(RuntimeError):
    """Base error for tactical job management."""


class UnsupportedRunnerKindError(TacticalRunnerError):
    """Raised when an unsupported runner kind is requested."""


class IdempotencyConflictError(TacticalRunnerError):
    """Raised when an existing idempotency key is reused with a different kind or spec."""


class StaleEpochError(TacticalRunnerError):
    """Raised when a caller attempts to start a job under a stale fencing epoch."""


class JobNotFoundError(KeyError):
    """Raised when a job ID or idempotency key cannot be found."""


class SubmissionTimeoutError(TimeoutError):
    """Raised when a job submission acknowledgement times out (outcome UNKNOWN)."""

    def __init__(self, idempotency_key: str, message: str = "submission acknowledgement timed out") -> None:
        super().__init__(message)
        self.idempotency_key = idempotency_key
        self.outcome = STATUS_UNKNOWN


class _EpochJumpAbort(Exception):
    def __init__(self, current_epoch: int, job_epoch: int, reason: str = "fencing_epoch_jump") -> None:
        super().__init__(f"epoch jumped from {job_epoch} to {current_epoch}: {reason}")
        self.current_epoch = current_epoch
        self.job_epoch = job_epoch
        self.reason = reason


class _UnexpectedModalInterrupt(Exception):
    def __init__(self, modal_payload: dict[str, Any]) -> None:
        super().__init__("unexpected blocking modal detected")
        self.modal_payload = modal_payload


class _JobCancelled(Exception):
    def __init__(self, reason: str = "caller_cancelled") -> None:
        super().__init__(reason)
        self.reason = reason


def _canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def _now_ms() -> int:
    return int(time.time() * 1000)


@dataclasses.dataclass(frozen=True)
class JobRecord:
    """Immutable snapshot of a durable tactical job."""

    job_id: str
    idempotency_key: str
    kind: str
    status: str
    fencing_epoch: int
    spec: dict[str, Any]
    created_at_ms: int
    updated_at_ms: int
    steps_completed: int = 0
    execution_count: int = 0
    tier_a_suspensions: int = 0
    deduplicated: bool = False
    progress: dict[str, Any] = dataclasses.field(default_factory=dict)
    result: dict[str, Any] | None = None
    error: str | None = None
    abort_reason: str | None = None
    aborted_at_epoch: int | None = None
    modal_payload: dict[str, Any] | None = None

    @property
    def is_terminal(self) -> bool:
        return self.status in TERMINAL_STATES

    @property
    def is_active(self) -> bool:
        return self.status in ACTIVE_STATES

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)


@dataclasses.dataclass(frozen=True)
class ReconciliationResult:
    """Outcome of reconciling a timed-out (`UNKNOWN`) job submission."""

    idempotency_key: str
    outcome: str  # RECONCILE_ACCEPTED | RECONCILE_NOT_ACCEPTED
    exists: bool
    safe_to_resubmit: bool
    job: JobRecord | None = None

    def to_dict(self) -> dict[str, Any]:
        data = dataclasses.asdict(self)
        if self.job is not None:
            data["job"] = self.job.to_dict()
        return data


@dataclasses.dataclass(frozen=True)
class SubmissionReceipt:
    """Result returned by `submit_job` which explicitly models `UNKNOWN` timeouts."""

    idempotency_key: str
    outcome: str  # RECONCILE_ACCEPTED | STATUS_UNKNOWN
    job: JobRecord | None = None
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "idempotency_key": self.idempotency_key,
            "outcome": self.outcome,
            "job": self.job.to_dict() if self.job is not None else None,
            "error": self.error,
        }


def detect_unexpected_modal(
    telemetry: Mapping[str, Any] | None,
    *,
    job_kind: str,
    spec: Mapping[str, Any],
) -> dict[str, Any] | None:
    """Inspect telemetry for an unexpected blocking modal dialog.

    Returns the exact normalized modal payload if a blocking modal is present
    and does NOT match an explicit expected-modal contract in `spec`.
    Returns `None` when no unexpected modal is active.
    """
    if not telemetry:
        return None
    modal = telemetry.get("modal") or telemetry.get("blocking_modal")
    if not isinstance(modal, Mapping):
        # Also support `/v1/ui-modals` list-style telemetry payloads
        modals = telemetry.get("modals") or telemetry.get("ui_modals")
        if isinstance(modals, list):
            for candidate in modals:
                if isinstance(candidate, Mapping) and candidate.get("open", True) and candidate.get("blocking", True):
                    modal = candidate
                    break
    if not isinstance(modal, Mapping):
        return None
    if not modal.get("open", True):
        return None
    if modal.get("blocking") is False:
        return None

    payload = {
        "open": True,
        "kind": str(modal.get("kind") or "BLOCKING_MODAL"),
        "title": str(modal.get("title") or ""),
        "text": str(modal.get("text") or ""),
        "options": list(modal.get("options") or []),
        "widget_id": modal.get("widget_id"),
        "tick": telemetry.get("tick"),
    }

    # Check whether the job explicitly contracted for this exact modal
    expected = spec.get("expected_modal")
    if isinstance(expected, Mapping):
        expected_confirm = str(expected.get("confirm_option") or "").strip().casefold()
        expected_title = str(expected.get("title") or "").strip().casefold()
        options_lower = [str(opt).strip().casefold() for opt in payload["options"]]
        title_match = (not expected_title) or (expected_title in payload["title"].casefold())
        option_match = (not expected_confirm) or (expected_confirm in options_lower)
        if title_match and option_match and job_kind in ("walk", "dialogue_modal"):
            return None

    return payload


class RunnerContext:
    """Execution context handed to each local tactical runner worker."""

    def __init__(
        self,
        manager: "TacticalJobManager",
        job_id: str,
        idempotency_key: str,
        kind: str,
        spec: dict[str, Any],
        fencing_epoch: int,
        cancel_event: threading.Event,
    ) -> None:
        self._manager = manager
        self.job_id = job_id
        self.idempotency_key = idempotency_key
        self.kind = kind
        self.spec = dict(spec)
        self.fencing_epoch = fencing_epoch
        self._cancel_event = cancel_event

    def check_guard(self) -> None:
        """Enforce epoch fencing, Tier A survival suspend/re-bind, cancellation, and unexpected-modal interrupts."""
        if self._cancel_event.is_set() or self._manager._is_db_cancelled(self.job_id):
            raise _JobCancelled(self._manager._get_cancel_reason(self.job_id))
        # Charter v8.10 Stage 0: Tier A survival pause/resume (eat/pray) WITHOUT cancelling the runner!
        if self._manager._is_tier_a_survival_active():
            self._manager.suspend_job_tier_a(self.job_id, reason="tier_a_survival_lease")
            deadline = time.monotonic() + 5.5
            while time.monotonic() < deadline and self._manager._is_tier_a_survival_active():
                if self._cancel_event.is_set() or self._manager._is_db_cancelled(self.job_id):
                    raise _JobCancelled(self._manager._get_cancel_reason(self.job_id))
                live_ep = self._manager.current_fencing_epoch()
                if live_ep > self.fencing_epoch and not self._manager._is_tier_a_survival_active():
                    raise _EpochJumpAbort(live_ep, self.fencing_epoch)
                self._cancel_event.wait(0.05)
            # Re-check cancellation & Tier B epoch jump before re-binding
            if self._cancel_event.is_set() or self._manager._is_db_cancelled(self.job_id):
                raise _JobCancelled(self._manager._get_cancel_reason(self.job_id))
            live_ep = self._manager.current_fencing_epoch()
            if live_ep > self.fencing_epoch:
                # Tier B advanced fencing_epoch while suspended -> revoke/abort cleanly!
                raise _EpochJumpAbort(live_ep, self.fencing_epoch, reason="tier_b_epoch_jump_during_suspend")
            self._manager.rebind_job_tier_a(self.job_id, new_epoch=live_ep)
            self.fencing_epoch = live_ep
        current_epoch = self._manager.current_fencing_epoch()
        if current_epoch > self.fencing_epoch:
            raise _EpochJumpAbort(current_epoch, self.fencing_epoch)
        telemetry = self._manager._read_telemetry()
        modal_payload = detect_unexpected_modal(telemetry, job_kind=self.kind, spec=self.spec)
        if modal_payload is not None:
            raise _UnexpectedModalInterrupt(modal_payload)

    def dispatch_step(
        self,
        step_name: str,
        action_fn: Callable[[], dict[str, Any] | None],
        *,
        tick: int | None = None,
    ) -> dict[str, Any]:
        """Atomically fence, execute a single tactical step, and persist progress.

        Holds the manager's dispatch fence across the pre-dispatch epoch/modal
        check and action invocation so a concurrent `notify_epoch_jump` cannot
        interleave a stale-epoch dispatch.
        """
        with self._manager._dispatch_fence:
            self.check_guard()
            outcome = action_fn() or {}
            self._manager._record_step_dispatch(
                job_id=self.job_id,
                step_name=step_name,
                epoch_at_dispatch=self.fencing_epoch,
                tick=tick,
                progress=outcome,
            )
        # Re-check guards immediately after step completion
        self.check_guard()
        return outcome

    def sleep(self, seconds: float) -> None:
        """Interruptible sleep that wakes early on cancel or epoch jump."""
        deadline = time.monotonic() + max(0.0, seconds)
        while time.monotonic() < deadline:
            self.check_guard()
            remaining = deadline - time.monotonic()
            self._cancel_event.wait(min(0.02, max(0.0, remaining)))


RunnerExecutor = Callable[[RunnerContext], dict[str, Any]]


def _default_combat_executor(ctx: RunnerContext) -> dict[str, Any]:
    max_steps = int(ctx.spec.get("max_steps", 3))
    target = str(ctx.spec.get("target_name", "target"))
    step_delay = float(ctx.spec.get("step_delay_s", 0.0))
    hits = 0
    for idx in range(1, max_steps + 1):
        ctx.dispatch_step(
            f"combat_tick_{idx}",
            lambda i=idx: {"target": target, "cycle": i, "action": "attack_or_cast"},
        )
        hits += 1
        if step_delay > 0:
            ctx.sleep(step_delay)
    return {"kind": "combat", "target": target, "cycles_completed": hits}


def _default_walk_executor(ctx: RunnerContext) -> dict[str, Any]:
    waypoints = list(ctx.spec.get("waypoints") or [])
    if not waypoints:
        goal = ctx.spec.get("goal_tile", [0, 0, 0])
        waypoints = [goal]
    step_delay = float(ctx.spec.get("step_delay_s", 0.0))
    reached: list[Any] = []
    for idx, wp in enumerate(waypoints, start=1):
        ctx.dispatch_step(
            f"walk_waypoint_{idx}",
            lambda tile=wp, i=idx: {"waypoint": tile, "index": i},
        )
        reached.append(wp)
        if step_delay > 0:
            ctx.sleep(step_delay)
    return {"kind": "walk", "waypoints_reached": len(reached), "final_tile": reached[-1]}


def _default_bank_ge_executor(ctx: RunnerContext) -> dict[str, Any]:
    operations = list(ctx.spec.get("operations") or [{"op": "reconcile_inventory"}])
    step_delay = float(ctx.spec.get("step_delay_s", 0.0))
    applied: list[Any] = []
    for idx, op in enumerate(operations, start=1):
        ctx.dispatch_step(
            f"bank_ge_op_{idx}",
            lambda item=op, i=idx: {"operation": item, "index": i},
        )
        applied.append(op)
        if step_delay > 0:
            ctx.sleep(step_delay)
    return {"kind": "bank_ge", "operations_completed": len(applied)}


def _default_dialogue_modal_executor(ctx: RunnerContext) -> dict[str, Any]:
    choices = list(ctx.spec.get("choices") or ["continue"])
    step_delay = float(ctx.spec.get("step_delay_s", 0.0))
    for idx, choice in enumerate(choices, start=1):
        ctx.dispatch_step(
            f"dialogue_step_{idx}",
            lambda c=choice, i=idx: {"choice": c, "index": i},
        )
        if step_delay > 0:
            ctx.sleep(step_delay)
    return {"kind": "dialogue_modal", "choices_processed": len(choices)}


def _default_interact_executor(ctx: RunnerContext) -> dict[str, Any]:
    steps = list(ctx.spec.get("steps") or [{"action": ctx.spec.get("action") or "interact", "target": ctx.spec.get("target") or "object"}])
    step_delay = float(ctx.spec.get("step_delay_s", 0.0))
    for idx, st in enumerate(steps, start=1):
        ctx.dispatch_step(
            f"interact_step_{idx}",
            lambda s=st, i=idx: {"step": s, "index": i},
        )
        if step_delay > 0:
            ctx.sleep(step_delay)
    return {"kind": "interact", "status": "completed", "steps_executed": len(steps)}


DEFAULT_EXECUTORS: dict[str, RunnerExecutor] = {
    "combat": _default_combat_executor,
    "walk": _default_walk_executor,
    "bank_ge": _default_bank_ge_executor,
    "dialogue_modal": _default_dialogue_modal_executor,
    "interact": _default_interact_executor,
}


class TacticalJobManager:
    """Durable SQLite-WAL-backed idempotent async tactical job manager."""

    def __init__(
        self,
        db_path: str | Path = DEFAULT_DB_PATH,
        *,
        initial_epoch: int = 1,
        epoch_provider: Callable[[], int] | None = None,
        telemetry_provider: Callable[[], Mapping[str, Any] | None] | None = None,
        survival_state_provider: Callable[[], Mapping[str, Any] | None] | None = None,
        executors: Mapping[str, RunnerExecutor] | None = None,
        async_execution: bool = True,
    ) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._dispatch_fence = threading.RLock()
        self._epoch_provider = epoch_provider
        self._telemetry_provider = telemetry_provider
        self._survival_state_provider = survival_state_provider
        self._async_execution = async_execution

        merged_executors = dict(DEFAULT_EXECUTORS)
        if executors:
            for k, fn in executors.items():
                if k not in SUPPORTED_RUNNER_KINDS:
                    raise UnsupportedRunnerKindError(f"Unsupported runner kind: {k!r}")
                merged_executors[k] = fn
        self._executors = merged_executors

        self._cancel_events: dict[str, threading.Event] = {}
        self._cancel_reasons: dict[str, str] = {}
        self._threads: dict[str, threading.Thread] = {}
        self._done_events: dict[str, threading.Event] = {}

        self._init_db(initial_epoch=int(initial_epoch))

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(
            str(self.db_path),
            timeout=10.0,
            isolation_level=None,
            check_same_thread=False,
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=FULL")
        conn.execute("PRAGMA busy_timeout=5000")
        return conn

    def _init_db(self, *, initial_epoch: int) -> None:
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS meta (
                        key TEXT PRIMARY KEY,
                        value TEXT NOT NULL
                    )
                    """
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS jobs (
                        job_id TEXT PRIMARY KEY,
                        idempotency_key TEXT NOT NULL UNIQUE,
                        kind TEXT NOT NULL,
                        status TEXT NOT NULL,
                        fencing_epoch INTEGER NOT NULL,
                        spec_json TEXT NOT NULL,
                        created_at_ms INTEGER NOT NULL,
                        updated_at_ms INTEGER NOT NULL,
                        steps_completed INTEGER NOT NULL DEFAULT 0,
                        execution_count INTEGER NOT NULL DEFAULT 0,
                        tier_a_suspensions INTEGER NOT NULL DEFAULT 0,
                        progress_json TEXT NOT NULL DEFAULT '{}',
                        result_json TEXT,
                        error TEXT,
                        abort_reason TEXT,
                        aborted_at_epoch INTEGER,
                        modal_payload_json TEXT
                    )
                    """
                )
                # Safe online migration for pre-Stage-0 live databases
                cols = {r["name"] for r in conn.execute("PRAGMA table_info(jobs)").fetchall()}
                if "tier_a_suspensions" not in cols:
                    conn.execute("ALTER TABLE jobs ADD COLUMN tier_a_suspensions INTEGER NOT NULL DEFAULT 0")
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS job_receipts (
                        cursor_id INTEGER PRIMARY KEY AUTOINCREMENT,
                        job_id TEXT NOT NULL UNIQUE,
                        idempotency_key TEXT NOT NULL,
                        kind TEXT NOT NULL,
                        status TEXT NOT NULL,
                        fencing_epoch INTEGER NOT NULL,
                        result_json TEXT,
                        error TEXT,
                        abort_reason TEXT,
                        created_at_ms INTEGER NOT NULL,
                        FOREIGN KEY(job_id) REFERENCES jobs(job_id)
                    )
                    """
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS step_dispatches (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        job_id TEXT NOT NULL,
                        step_name TEXT NOT NULL,
                        epoch_at_dispatch INTEGER NOT NULL,
                        tick INTEGER,
                        ts_ms INTEGER NOT NULL,
                        FOREIGN KEY(job_id) REFERENCES jobs(job_id)
                    )
                    """
                )
                row = conn.execute(
                    "SELECT value FROM meta WHERE key = 'fencing_epoch'"
                ).fetchone()
                if row is None:
                    conn.execute(
                        "INSERT INTO meta(key, value) VALUES ('fencing_epoch', ?)",
                        (str(max(0, initial_epoch)),),
                    )
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

    def _row_to_record(self, row: sqlite3.Row, *, deduplicated: bool = False) -> JobRecord:
        return JobRecord(
            job_id=row["job_id"],
            idempotency_key=row["idempotency_key"],
            kind=row["kind"],
            status=row["status"],
            fencing_epoch=int(row["fencing_epoch"]),
            spec=json.loads(row["spec_json"]),
            created_at_ms=int(row["created_at_ms"]),
            updated_at_ms=int(row["updated_at_ms"]),
            steps_completed=int(row["steps_completed"]),
            execution_count=int(row["execution_count"]),
            tier_a_suspensions=int(row["tier_a_suspensions"]) if "tier_a_suspensions" in row.keys() else 0,
            deduplicated=deduplicated,
            progress=json.loads(row["progress_json"] or "{}"),
            result=json.loads(row["result_json"]) if row["result_json"] is not None else None,
            error=row["error"],
            abort_reason=row["abort_reason"],
            aborted_at_epoch=int(row["aborted_at_epoch"]) if row["aborted_at_epoch"] is not None else None,
            modal_payload=(
                json.loads(row["modal_payload_json"])
                if row["modal_payload_json"] is not None
                else None
            ),
        )

    def current_fencing_epoch(self) -> int:
        """Return the highest known fencing epoch (monotonic across DB & provider)."""
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute(
                    "SELECT value FROM meta WHERE key = 'fencing_epoch'"
                ).fetchone()
                stored = int(row["value"]) if row is not None else 0
            finally:
                conn.close()
        if self._epoch_provider is not None:
            external = int(self._epoch_provider())
            if external > stored:
                return external
        return stored

    def _read_telemetry(self) -> Mapping[str, Any] | None:
        if self._telemetry_provider is None:
            return None
        return self._telemetry_provider()

    def _is_tier_a_survival_active(self) -> bool:
        if self._survival_state_provider is None:
            return False
        try:
            st = self._survival_state_provider()
            if isinstance(st, Mapping):
                return bool(st.get("active")) and str(st.get("tier") or "").upper() == "A"
        except Exception:
            pass
        return False

    def _persist_terminal_receipt(self, conn: sqlite3.Connection, job_id: str, now: int) -> None:
        """Atomically persist a deduped terminal receipt (`UNIQUE(job_id)`) with monotonic `cursor_id`."""
        jrow = conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
        if jrow is None or jrow["status"] not in TERMINAL_STATES:
            return
        conn.execute(
            """
            INSERT OR IGNORE INTO job_receipts (
                job_id, idempotency_key, kind, status, fencing_epoch,
                result_json, error, abort_reason, created_at_ms
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                jrow["job_id"],
                jrow["idempotency_key"],
                jrow["kind"],
                jrow["status"],
                int(jrow["fencing_epoch"]),
                jrow["result_json"],
                jrow["error"],
                jrow["abort_reason"],
                now,
            ),
        )

    def suspend_job_tier_a(self, job_id: str, *, reason: str = "tier_a_survival") -> JobRecord | None:
        """Charter v8.10 Stage 0: Suspend an active runner during Tier A eat/pray without cancelling."""
        now = _now_ms()
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
                if row is None or row["status"] not in (STATUS_PENDING, STATUS_RUNNING):
                    conn.execute("COMMIT")
                    return self._row_to_record(row) if row is not None else None
                conn.execute(
                    """
                    UPDATE jobs
                    SET status = ?,
                        tier_a_suspensions = tier_a_suspensions + 1,
                        updated_at_ms = ?
                    WHERE job_id = ? AND status IN (?, ?)
                    """,
                    (STATUS_SUSPENDED_TIER_A, now, job_id, STATUS_PENDING, STATUS_RUNNING),
                )
                updated = conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
                conn.execute("COMMIT")
                return self._row_to_record(updated) if updated is not None else None
            finally:
                conn.close()

    def rebind_job_tier_a(self, job_id: str, *, new_epoch: int | None = None) -> JobRecord | None:
        """Charter v8.10 Stage 0: Re-bind a Tier-A-suspended runner back to RUNNING under new_epoch."""
        now = _now_ms()
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
                if row is None or row["status"] != STATUS_SUSPENDED_TIER_A:
                    conn.execute("COMMIT")
                    return self._row_to_record(row) if row is not None else None
                eff_epoch = int(new_epoch) if new_epoch is not None else int(row["fencing_epoch"])
                conn.execute(
                    """
                    UPDATE jobs
                    SET status = ?,
                        fencing_epoch = ?,
                        updated_at_ms = ?
                    WHERE job_id = ? AND status = ?
                    """,
                    (STATUS_RUNNING, eff_epoch, now, job_id, STATUS_SUSPENDED_TIER_A),
                )
                updated = conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
                conn.execute("COMMIT")
                return self._row_to_record(updated) if updated is not None else None
            finally:
                conn.close()

    def list_receipts_since(self, since_cursor: int = 0, *, limit: int = 50) -> list[dict[str, Any]]:
        """Return durable terminal job receipts strictly after `since_cursor` (zero lost wakeups)."""
        with self._lock:
            conn = self._connect()
            try:
                rows = conn.execute(
                    """
                    SELECT * FROM job_receipts
                    WHERE cursor_id > ?
                    ORDER BY cursor_id ASC
                    LIMIT ?
                    """,
                    (int(since_cursor), max(1, min(500, int(limit)))),
                ).fetchall()
            finally:
                conn.close()
        out: list[dict[str, Any]] = []
        for r in rows:
            out.append({
                "cursor_id": int(r["cursor_id"]),
                "job_id": r["job_id"],
                "idempotency_key": r["idempotency_key"],
                "kind": r["kind"],
                "status": r["status"],
                "fencing_epoch": int(r["fencing_epoch"]),
                "result": json.loads(r["result_json"]) if r["result_json"] is not None else None,
                "error": r["error"],
                "abort_reason": r["abort_reason"],
                "created_at_ms": int(r["created_at_ms"]),
            })
        return out

    def await_job(
        self,
        job_id_or_key: str,
        *,
        since_cursor: int = 0,
        timeout_s: float = 45.0,
        poll_interval_s: float = 0.12,
    ) -> dict[str, Any]:
        """Charter v8.10 Stage 0: Cursor-based blocking await until terminal receipt or timeout.

        Never strands a waiter if the job already completed before subscribe (`job_receipts` lookup),
        and NEVER cancels the job on timeout (returns non-terminal state cleanly).
        """
        clamped_timeout = max(0.0, min(115.0, float(timeout_s or 0.0)))
        deadline = time.monotonic() + clamped_timeout
        while True:
            live_epoch = self.current_fencing_epoch()
            with self._lock:
                conn = self._connect()
                try:
                    row = self._lookup_row(conn, job_id_or_key)
                    if row is None:
                        raise JobNotFoundError(f"Unknown job_id or idempotency_key: {job_id_or_key!r}")
                    rec = self._row_to_record(row)
                    rcpt_row = conn.execute(
                        "SELECT * FROM job_receipts WHERE job_id = ?",
                        (rec.job_id,),
                    ).fetchone()
                    max_cur_row = conn.execute("SELECT COALESCE(MAX(cursor_id), 0) AS c FROM job_receipts").fetchone()
                    head_cursor = int(max_cur_row["c"]) if max_cur_row else 0
                finally:
                    conn.close()

            if rec.is_active and live_epoch > rec.fencing_epoch and not self._is_tier_a_survival_active():
                self.notify_epoch_jump(live_epoch, reason="observed_live_epoch_jump")
                continue

            if rec.is_terminal:
                cursor_id = int(rcpt_row["cursor_id"]) if rcpt_row is not None else head_cursor
                return {
                    "ok": rec.status == STATUS_COMPLETED,
                    "terminal": True,
                    "timed_out": False,
                    "cancelled": rec.status == STATUS_CANCELLED,
                    "cursor_id": cursor_id,
                    "replayed_from_receipt": rcpt_row is not None and cursor_id > int(since_cursor),
                    "job": rec.to_dict(),
                }

            if time.monotonic() >= deadline:
                return {
                    "ok": False,
                    "terminal": False,
                    "timed_out": True,
                    "cancelled": False,  # Charter v8.10: timeout returns non-terminal state, NEVER cancels!
                    "cursor_id": head_cursor,
                    "replayed_from_receipt": False,
                    "job": rec.to_dict(),
                }
            time.sleep(min(poll_interval_s, max(0.01, deadline - time.monotonic())))

    def _get_cancel_reason(self, job_id: str) -> str:
        with self._lock:
            return self._cancel_reasons.get(job_id, "caller_cancelled")

    def _lookup_row(self, conn: sqlite3.Connection, job_id_or_key: str) -> sqlite3.Row | None:
        return conn.execute(
            "SELECT * FROM jobs WHERE job_id = ? OR idempotency_key = ?",
            (job_id_or_key, job_id_or_key),
        ).fetchone()

    def start_job(
        self,
        kind: str,
        spec: Mapping[str, Any],
        *,
        idempotency_key: str,
        fencing_epoch: int,
        on_before_accept: Callable[[str], None] | None = None,
        on_after_accept: Callable[[JobRecord], None] | None = None,
        spawn_worker: bool = True,
    ) -> JobRecord:
        """Durably accept and launch a local tactical runner job idempotently.

        Fault-injection hooks (`on_before_accept`, `on_after_accept`) allow
        deterministic tests to simulate lost acknowledgements strictly before
        or after durable acceptance without flakiness.
        """
        if kind not in SUPPORTED_RUNNER_KINDS:
            raise UnsupportedRunnerKindError(
                f"Unsupported runner kind {kind!r}; expected one of {sorted(SUPPORTED_RUNNER_KINDS)}"
            )
        if not idempotency_key or not isinstance(idempotency_key, str):
            raise ValueError("idempotency_key must be a non-empty string")
        if not isinstance(spec, Mapping):
            raise TypeError("spec must be a mapping")

        epoch = int(fencing_epoch)
        spec_dict = dict(spec)
        spec_json = _canonical_json(spec_dict)
        now = _now_ms()

        should_launch = False
        record: JobRecord | None = None

        with self._lock:
            # First synchronize any external epoch jump before accepting new work.
            live_epoch = self.current_fencing_epoch()
            if epoch < live_epoch:
                raise StaleEpochError(
                    f"Refusing start_job for stale fencing_epoch={epoch} < current_epoch={live_epoch}"
                )

            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                existing = conn.execute(
                    "SELECT * FROM jobs WHERE idempotency_key = ?",
                    (idempotency_key,),
                ).fetchone()
                if existing is not None:
                    if existing["kind"] != kind or existing["spec_json"] != spec_json:
                        conn.execute("ROLLBACK")
                        raise IdempotencyConflictError(
                            f"idempotency_key={idempotency_key!r} already exists with different kind/spec"
                        )
                    record = self._row_to_record(existing, deduplicated=True)
                    conn.execute("COMMIT")
                else:
                    if on_before_accept is not None:
                        # Fault injection before durable commit (simulates lost request/ack pre-acceptance)
                        try:
                            on_before_accept(idempotency_key)
                        except Exception:
                            conn.execute("ROLLBACK")
                            raise

                    # Advance stored epoch if caller brought a newer valid epoch
                    row_epoch = conn.execute(
                        "SELECT value FROM meta WHERE key = 'fencing_epoch'"
                    ).fetchone()
                    stored_epoch = int(row_epoch["value"]) if row_epoch else 0
                    if epoch > stored_epoch:
                        conn.execute(
                            "INSERT OR REPLACE INTO meta(key, value) VALUES ('fencing_epoch', ?)",
                            (str(epoch),),
                        )

                    job_id = f"job_{kind}_{uuid.uuid4().hex[:12]}"
                    conn.execute(
                        """
                        INSERT INTO jobs (
                            job_id, idempotency_key, kind, status, fencing_epoch,
                            spec_json, created_at_ms, updated_at_ms,
                            steps_completed, execution_count, progress_json
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, 1, '{}')
                        """,
                        (job_id, idempotency_key, kind, STATUS_PENDING, epoch, spec_json, now, now),
                    )
                    inserted = conn.execute(
                        "SELECT * FROM jobs WHERE job_id = ?", (job_id,)
                    ).fetchone()
                    conn.execute("COMMIT")
                    record = self._row_to_record(inserted, deduplicated=False)
                    should_launch = True
                    self._cancel_events[job_id] = threading.Event()
                    self._done_events[job_id] = threading.Event()
            except Exception:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.OperationalError:
                    pass
                raise
            finally:
                conn.close()

        assert record is not None
        if should_launch and spawn_worker:
            if self._async_execution:
                thread = threading.Thread(
                    target=self._run_worker,
                    args=(record.job_id,),
                    name=f"tactical-{record.kind}-{record.job_id[-6:]}",
                    daemon=True,
                )
                with self._lock:
                    self._threads[record.job_id] = thread
                thread.start()
            else:
                self._run_worker(record.job_id)
                record = self.poll_job(record.job_id)

            if on_after_accept is not None:
                # Fault injection AFTER durable acceptance (simulates lost ack post-acceptance)
                on_after_accept(record)
        elif should_launch and on_after_accept is not None:
            on_after_accept(record)

        return record

    def _is_db_cancelled(self, job_id: str) -> bool:
        """Check cross-process cancellation persisted in SQLite WAL."""
        conn = self._connect()
        try:
            row = conn.execute("SELECT status, abort_reason FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
            if row is not None and row["status"] == STATUS_CANCELLED:
                with self._lock:
                    self._cancel_reasons[job_id] = str(row["abort_reason"] or "db_cancelled")
                return True
            return False
        finally:
            conn.close()

    def run_recorded_job(self, job_id: str) -> JobRecord:
        """Execute a durably recorded PENDING job synchronously in the current process."""
        self._run_worker(job_id)
        return self.poll_job(job_id)

    def submit_job(
        self,
        kind: str,
        spec: Mapping[str, Any],
        *,
        idempotency_key: str,
        fencing_epoch: int,
        on_before_accept: Callable[[str], None] | None = None,
        on_after_accept: Callable[[JobRecord], None] | None = None,
    ) -> SubmissionReceipt:
        """High-level submission wrapper converting timeout errors to `UNKNOWN`."""
        try:
            job = self.start_job(
                kind,
                spec,
                idempotency_key=idempotency_key,
                fencing_epoch=fencing_epoch,
                on_before_accept=on_before_accept,
                on_after_accept=on_after_accept,
            )
            return SubmissionReceipt(
                idempotency_key=idempotency_key,
                outcome=RECONCILE_ACCEPTED,
                job=job,
            )
        except SubmissionTimeoutError as exc:
            return SubmissionReceipt(
                idempotency_key=idempotency_key,
                outcome=STATUS_UNKNOWN,
                job=None,
                error=str(exc),
            )

    def reconcile_submission_timeout(self, idempotency_key: str) -> ReconciliationResult:
        """Reconcile an `UNKNOWN` submission timeout against the durable registry."""
        if not idempotency_key:
            raise ValueError("idempotency_key must be non-empty")
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute(
                    "SELECT * FROM jobs WHERE idempotency_key = ?",
                    (idempotency_key,),
                ).fetchone()
            finally:
                conn.close()
        if row is None:
            return ReconciliationResult(
                idempotency_key=idempotency_key,
                outcome=RECONCILE_NOT_ACCEPTED,
                exists=False,
                safe_to_resubmit=True,
                job=None,
            )
        return ReconciliationResult(
            idempotency_key=idempotency_key,
            outcome=RECONCILE_ACCEPTED,
            exists=True,
            safe_to_resubmit=False,
            job=self._row_to_record(row),
        )

    def poll_job(self, job_id_or_key: str, *, wait_s: float = 0.0) -> JobRecord:
        """Return the latest durable state of a job, optionally long-polling up to 15s."""
        clamped_wait = max(0.0, min(15.0, float(wait_s or 0.0)))
        deadline = time.monotonic() + clamped_wait
        while True:
            live_epoch = self.current_fencing_epoch()
            with self._lock:
                conn = self._connect()
                try:
                    row = self._lookup_row(conn, job_id_or_key)
                    if row is None:
                        raise JobNotFoundError(f"Unknown job_id or idempotency_key: {job_id_or_key!r}")
                    record = self._row_to_record(row)
                finally:
                    conn.close()

            if record.is_active and live_epoch > record.fencing_epoch:
                self.notify_epoch_jump(live_epoch, reason="observed_live_epoch_jump")
                return self.poll_job(record.job_id, wait_s=0.0)

            if record.is_terminal or time.monotonic() >= deadline:
                return record
            time.sleep(min(0.20, max(0.01, deadline - time.monotonic())))

    def cancel_job(self, job_id_or_key: str, *, reason: str = "caller_cancelled") -> JobRecord:
        """Cancel an active job cleanly; idempotent if already in a terminal state."""
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                row = self._lookup_row(conn, job_id_or_key)
                if row is None:
                    conn.execute("ROLLBACK")
                    raise JobNotFoundError(f"Unknown job_id or idempotency_key: {job_id_or_key!r}")
                job_id = row["job_id"]
                status = row["status"]
                if status in ACTIVE_STATES:
                    self._cancel_reasons[job_id] = reason
                    ev = self._cancel_events.get(job_id)
                    if ev is not None:
                        ev.set()
                    now = _now_ms()
                    conn.execute(
                        """
                        UPDATE jobs
                        SET status = ?, abort_reason = ?, updated_at_ms = ?
                        WHERE job_id = ? AND status IN (?, ?, ?)
                        """,
                        (STATUS_CANCELLED, reason, now, job_id, STATUS_PENDING, STATUS_RUNNING, STATUS_SUSPENDED_TIER_A),
                    )
                    self._persist_terminal_receipt(conn, job_id, now)
                updated = conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
                conn.execute("COMMIT")
                return self._row_to_record(updated)
            except Exception:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.OperationalError:
                    pass
                raise
            finally:
                conn.close()

    def notify_epoch_jump(self, new_epoch: int, *, reason: str = "p0_fencing_epoch_jump") -> list[JobRecord]:
        """Advance fencing_epoch and immediately abort all active jobs from older epochs."""
        target_epoch = int(new_epoch)
        aborted_ids: list[str] = []
        with self._dispatch_fence:
            with self._lock:
                conn = self._connect()
                try:
                    conn.execute("BEGIN IMMEDIATE")
                    row_epoch = conn.execute(
                        "SELECT value FROM meta WHERE key = 'fencing_epoch'"
                    ).fetchone()
                    stored_epoch = int(row_epoch["value"]) if row_epoch else 0
                    effective_epoch = max(stored_epoch, target_epoch)
                    conn.execute(
                        "INSERT OR REPLACE INTO meta(key, value) VALUES ('fencing_epoch', ?)",
                        (str(effective_epoch),),
                    )
                    stale_rows = conn.execute(
                        """
                        SELECT job_id FROM jobs
                        WHERE status IN (?, ?, ?) AND fencing_epoch < ?
                        """,
                        (STATUS_PENDING, STATUS_RUNNING, STATUS_SUSPENDED_TIER_A, effective_epoch),
                    ).fetchall()
                    now = _now_ms()
                    for r in stale_rows:
                        jid = r["job_id"]
                        aborted_ids.append(jid)
                        ev = self._cancel_events.get(jid)
                        if ev is not None:
                            ev.set()
                        conn.execute(
                            """
                            UPDATE jobs
                            SET status = ?, abort_reason = ?, aborted_at_epoch = ?, updated_at_ms = ?
                            WHERE job_id = ? AND status IN (?, ?, ?)
                            """,
                            (
                                STATUS_ABORTED_EPOCH_JUMP,
                                reason,
                                effective_epoch,
                                now,
                                jid,
                                STATUS_PENDING,
                                STATUS_RUNNING,
                                STATUS_SUSPENDED_TIER_A,
                            ),
                        )
                        self._persist_terminal_receipt(conn, jid, now)
                    aborted_records = [
                        self._row_to_record(
                            conn.execute("SELECT * FROM jobs WHERE job_id = ?", (jid,)).fetchone()
                        )
                        for jid in aborted_ids
                    ]
                    conn.execute("COMMIT")
                    return aborted_records
                except Exception:
                    try:
                        conn.execute("ROLLBACK")
                    except sqlite3.OperationalError:
                        pass
                    raise
                finally:
                    conn.close()

    def notify_unexpected_modal(
        self,
        modal_payload: Mapping[str, Any],
        *,
        job_id_or_key: str | None = None,
    ) -> list[JobRecord]:
        """Global modal interrupt: pause matching (or all) active jobs into `INTERRUPTED_MODAL`."""
        payload_dict = dict(modal_payload)
        payload_json = _canonical_json(payload_dict)
        interrupted_ids: list[str] = []
        with self._dispatch_fence:
            with self._lock:
                conn = self._connect()
                try:
                    conn.execute("BEGIN IMMEDIATE")
                    if job_id_or_key is not None:
                        rows = conn.execute(
                            """
                            SELECT job_id FROM jobs
                            WHERE (job_id = ? OR idempotency_key = ?) AND status IN (?, ?)
                            """,
                            (job_id_or_key, job_id_or_key, STATUS_PENDING, STATUS_RUNNING),
                        ).fetchall()
                    else:
                        rows = conn.execute(
                            "SELECT job_id FROM jobs WHERE status IN (?, ?)",
                            (STATUS_PENDING, STATUS_RUNNING),
                        ).fetchall()
                    now = _now_ms()
                    for r in rows:
                        jid = r["job_id"]
                        interrupted_ids.append(jid)
                        ev = self._cancel_events.get(jid)
                        if ev is not None:
                            ev.set()
                        conn.execute(
                            """
                            UPDATE jobs
                            SET status = ?, modal_payload_json = ?, abort_reason = ?, updated_at_ms = ?
                            WHERE job_id = ? AND status IN (?, ?)
                            """,
                            (
                                STATUS_INTERRUPTED_MODAL,
                                payload_json,
                                "unexpected_blocking_modal",
                                now,
                                jid,
                                STATUS_PENDING,
                                STATUS_RUNNING,
                            ),
                        )
                    records = [
                        self._row_to_record(
                            conn.execute("SELECT * FROM jobs WHERE job_id = ?", (jid,)).fetchone()
                        )
                        for jid in interrupted_ids
                    ]
                    conn.execute("COMMIT")
                    return records
                except Exception:
                    try:
                        conn.execute("ROLLBACK")
                    except sqlite3.OperationalError:
                        pass
                    raise
                finally:
                    conn.close()

    def list_jobs(self, *, status: str | None = None) -> list[JobRecord]:
        """List durable jobs, optionally filtered by status."""
        with self._lock:
            conn = self._connect()
            try:
                if status is not None:
                    rows = conn.execute(
                        "SELECT * FROM jobs WHERE status = ? ORDER BY created_at_ms ASC",
                        (status,),
                    ).fetchall()
                else:
                    rows = conn.execute(
                        "SELECT * FROM jobs ORDER BY created_at_ms ASC"
                    ).fetchall()
                return [self._row_to_record(r) for r in rows]
            finally:
                conn.close()

    def get_dispatch_log(self, job_id_or_key: str) -> list[dict[str, Any]]:
        """Return durable per-step dispatch audit entries for a job."""
        rec = self.poll_job(job_id_or_key)
        with self._lock:
            conn = self._connect()
            try:
                rows = conn.execute(
                    """
                    SELECT id, job_id, step_name, epoch_at_dispatch, tick, ts_ms
                    FROM step_dispatches WHERE job_id = ? ORDER BY id ASC
                    """,
                    (rec.job_id,),
                ).fetchall()
                return [dict(r) for r in rows]
            finally:
                conn.close()

    def wait_for_job(self, job_id_or_key: str, *, timeout: float = 5.0) -> JobRecord:
        """Wait for an async job (and its worker thread) to finish cleanly."""
        rec = self.poll_job(job_id_or_key)
        ev = self._done_events.get(rec.job_id)
        if ev is not None:
            ev.wait(timeout=timeout)
        thread = self._threads.get(rec.job_id)
        if thread is not None and thread.is_alive():
            thread.join(timeout=max(0.05, timeout))
        return self.poll_job(rec.job_id)

    def _record_step_dispatch(
        self,
        *,
        job_id: str,
        step_name: str,
        epoch_at_dispatch: int,
        tick: int | None,
        progress: Mapping[str, Any],
    ) -> None:
        now = _now_ms()
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute("SELECT status FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
                if row is None or row["status"] not in ACTIVE_STATES:
                    conn.execute("ROLLBACK")
                    return
                conn.execute(
                    """
                    INSERT INTO step_dispatches(job_id, step_name, epoch_at_dispatch, tick, ts_ms)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (job_id, step_name, epoch_at_dispatch, tick, now),
                )
                conn.execute(
                    """
                    UPDATE jobs
                    SET steps_completed = steps_completed + 1,
                        progress_json = ?,
                        updated_at_ms = ?
                    WHERE job_id = ? AND status IN (?, ?, ?)
                    """,
                    (_canonical_json(dict(progress)), now, job_id, STATUS_PENDING, STATUS_RUNNING, STATUS_SUSPENDED_TIER_A),
                )
                conn.execute("COMMIT")
            except Exception:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.OperationalError:
                    pass
                raise
            finally:
                conn.close()

    def _transition_job(
        self,
        job_id: str,
        new_status: str,
        *,
        result: dict[str, Any] | None = None,
        error: str | None = None,
        abort_reason: str | None = None,
        aborted_at_epoch: int | None = None,
        modal_payload: dict[str, Any] | None = None,
    ) -> None:
        now = _now_ms()
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute("SELECT status, fencing_epoch FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
                if row is None or row["status"] not in ACTIVE_STATES:
                    conn.execute("COMMIT")
                    return
                # Strictly absorbing single-DB CAS: if fencing_epoch already advanced, ABORTED_EPOCH_JUMP wins!
                meta_ep_row = conn.execute("SELECT value FROM meta WHERE key = 'fencing_epoch'").fetchone()
                meta_epoch = int(meta_ep_row["value"]) if meta_ep_row is not None else 0
                if new_status == STATUS_COMPLETED and meta_epoch > int(row["fencing_epoch"]):
                    new_status = STATUS_ABORTED_EPOCH_JUMP
                    abort_reason = abort_reason or "cas_fencing_epoch_advanced"
                    aborted_at_epoch = meta_epoch
                conn.execute(
                    """
                    UPDATE jobs
                    SET status = ?,
                        result_json = COALESCE(?, result_json),
                        error = COALESCE(?, error),
                        abort_reason = COALESCE(?, abort_reason),
                        aborted_at_epoch = COALESCE(?, aborted_at_epoch),
                        modal_payload_json = COALESCE(?, modal_payload_json),
                        updated_at_ms = ?
                    WHERE job_id = ? AND status IN (?, ?, ?)
                    """,
                    (
                        new_status,
                        _canonical_json(result) if result is not None else None,
                        error,
                        abort_reason,
                        aborted_at_epoch,
                        _canonical_json(modal_payload) if modal_payload is not None else None,
                        now,
                        job_id,
                        STATUS_PENDING,
                        STATUS_RUNNING,
                        STATUS_SUSPENDED_TIER_A,
                    ),
                )
                if new_status in TERMINAL_STATES:
                    self._persist_terminal_receipt(conn, job_id, now)
                conn.execute("COMMIT")
            except Exception:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.OperationalError:
                    pass
                raise
            finally:
                conn.close()

    def _run_worker(self, job_id: str) -> None:
        done_event = self._done_events.setdefault(job_id, threading.Event())
        cancel_event = self._cancel_events.setdefault(job_id, threading.Event())
        try:
            rec = self.poll_job(job_id)
            if rec.is_terminal:
                return
            self._transition_job(job_id, STATUS_RUNNING)
            ctx = RunnerContext(
                manager=self,
                job_id=rec.job_id,
                idempotency_key=rec.idempotency_key,
                kind=rec.kind,
                spec=rec.spec,
                fencing_epoch=rec.fencing_epoch,
                cancel_event=cancel_event,
            )
            ctx.check_guard()
            executor = self._executors[rec.kind]
            result = executor(ctx)
            # Final guard check before marking completed so stale-epoch or modal interrupts win.
            ctx.check_guard()
            res_dict = dict(result or {})
            res_status = str(res_dict.get("status") or "").strip().lower()
            if res_status in NON_COMPLETED_RESULT_STATUSES or res_dict.get("ok") is False:
                err_reason = str(res_dict.get("reason") or res_status or "domain_outcome_failed")
                self._transition_job(
                    job_id,
                    STATUS_FAILED,
                    result=res_dict,
                    error=f"outcome:{res_status or 'failed'}:{err_reason}",
                )
            else:
                self._transition_job(job_id, STATUS_COMPLETED, result=res_dict)
        except _EpochJumpAbort as exc:
            self._transition_job(
                job_id,
                STATUS_ABORTED_EPOCH_JUMP,
                abort_reason=exc.reason,
                aborted_at_epoch=exc.current_epoch,
            )
        except _UnexpectedModalInterrupt as exc:
            self._transition_job(
                job_id,
                STATUS_INTERRUPTED_MODAL,
                abort_reason="unexpected_blocking_modal",
                modal_payload=exc.modal_payload,
            )
        except _JobCancelled as exc:
            self._transition_job(
                job_id,
                STATUS_CANCELLED,
                abort_reason=exc.reason,
            )
        except Exception as exc:
            self._transition_job(
                job_id,
                STATUS_FAILED,
                error=f"{type(exc).__name__}: {exc}",
            )
        finally:
            done_event.set()


def _cli(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Idempotent Async Local Tactical Job Manager CLI")
    parser.add_argument("--db", type=Path, default=None, help="Path to SQLite WAL registry")
    parser.add_argument("--live", action="store_true", help="Use live Layer-1/2/3 executors, fencing_epoch, and persistent live jobs DB")
    parser.add_argument("--dry-run", action="store_true", help="Dry-run live executors (zero HID clicks)")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_start = sub.add_parser("start", help="Start a tactical job")
    p_start.add_argument("--kind", required=True, choices=sorted(SUPPORTED_RUNNER_KINDS))
    p_start.add_argument("--spec", default="{}", help="JSON spec object")
    p_start.add_argument("--idempotency-key", required=True)
    p_start.add_argument("--epoch", type=int, default=None, help="Fencing epoch (auto-read from live kernel when --live)")
    p_start.add_argument("--sync", action="store_true", help="Run synchronously before returning")
    p_start.add_argument("--await-s", type=float, default=0.0, help="Block up to N seconds (<=115s) awaiting terminal receipt in 1 turn")
    p_start.add_argument("--live", dest="cmd_live", action="store_true", help="Use live executors and persistent live DB")
    p_start.add_argument("--dry-run", dest="cmd_dry_run", action="store_true", help="Dry-run live executors")

    p_await = sub.add_parser("await", help="Await terminal receipt for a job since cursor without cancelling on timeout")
    p_await.add_argument("target")
    p_await.add_argument("--since-cursor", type=int, default=0)
    p_await.add_argument("--timeout-s", type=float, default=45.0)
    p_await.add_argument("--live", dest="cmd_live", action="store_true")

    p_receipts = sub.add_parser("receipts", help="List persisted terminal job receipts strictly after cursor")
    p_receipts.add_argument("--since-cursor", type=int, default=0)
    p_receipts.add_argument("--limit", type=int, default=50)
    p_receipts.add_argument("--live", dest="cmd_live", action="store_true")

    p_poll = sub.add_parser("poll", help="Poll a job by job_id or idempotency_key")
    p_poll.add_argument("target")
    p_poll.add_argument("--wait-s", type=float, default=0.0, help="Blocking long-poll up to 15s for terminal state")
    p_poll.add_argument("--live", dest="cmd_live", action="store_true")

    p_cancel = sub.add_parser("cancel", help="Cancel an active job")
    p_cancel.add_argument("target")
    p_cancel.add_argument("--reason", default="cli_cancelled")
    p_cancel.add_argument("--live", dest="cmd_live", action="store_true")

    p_reconcile = sub.add_parser("reconcile", help="Reconcile a timed-out submission by idempotency_key")
    p_reconcile.add_argument("idempotency_key")
    p_reconcile.add_argument("--live", dest="cmd_live", action="store_true")

    p_epoch = sub.add_parser("epoch-jump", help="Advance fencing_epoch and abort older active jobs")
    p_epoch.add_argument("new_epoch", type=int)
    p_epoch.add_argument("--reason", default="cli_epoch_jump")
    p_epoch.add_argument("--live", dest="cmd_live", action="store_true")

    p_list = sub.add_parser("list", help="List jobs")
    p_list.add_argument("--status", default=None)
    p_list.add_argument("--live", dest="cmd_live", action="store_true")

    p_worker = sub.add_parser("_worker", help=argparse.SUPPRESS)
    p_worker.add_argument("--job-id", required=True)
    p_worker.add_argument("--live", dest="cmd_live", action="store_true")
    p_worker.add_argument("--dry-run", dest="cmd_dry_run", action="store_true")

    args = parser.parse_args(argv)
    use_live = bool(args.live or getattr(args, "cmd_live", False))
    dry_run = bool(args.dry_run or getattr(args, "cmd_dry_run", False))

    if use_live:
        try:
            from . import live_runners
        except ImportError:
            import live_runners  # type: ignore[no-redef]
        db_path = args.db if args.db is not None else live_runners.DEFAULT_LIVE_JOBS_DB
        mgr = live_runners.create_live_job_manager(
            db_path=db_path,
            async_execution=False,
            default_dry_run=dry_run,
        )
    else:
        db_path = args.db if args.db is not None else DEFAULT_DB_PATH
        mgr = TacticalJobManager(db_path=db_path, async_execution=not getattr(args, "sync", False))

    if args.cmd == "start":
        epoch = int(args.epoch) if args.epoch is not None else mgr.current_fencing_epoch()
        spec_obj = json.loads(args.spec)
        if dry_run:
            spec_obj["dry_run"] = True
        if use_live:
            try:
                spec_obj = live_runners.normalize_and_validate_spec(args.kind, spec_obj)
            except live_runners.InvalidSpecError as exc:
                print(json.dumps({"ok": False, "status": "INVALID_SPEC", "kind": args.kind, "error": str(exc)}, indent=2))
                return 2
        if use_live and not args.sync:
            rec = mgr.start_job(
                args.kind,
                spec_obj,
                idempotency_key=args.idempotency_key,
                fencing_epoch=epoch,
                spawn_worker=False,
            )
            if not rec.deduplicated and rec.status == STATUS_PENDING:
                worker_cmd = [
                    sys.executable,
                    str(Path(__file__).resolve()),
                    "--db",
                    str(db_path),
                    "_worker",
                    "--job-id",
                    rec.job_id,
                    "--live",
                ]
                if dry_run:
                    worker_cmd.append("--dry-run")
                subprocess.Popen(
                    worker_cmd,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    start_new_session=True,
                )
            await_s = float(getattr(args, "await_s", 0.0) or 0.0)
            if await_s > 0.0:
                print(json.dumps(mgr.await_job(rec.job_id, timeout_s=await_s), indent=2))
            else:
                print(json.dumps(rec.to_dict(), indent=2))
        else:
            rec = mgr.start_job(
                args.kind,
                spec_obj,
                idempotency_key=args.idempotency_key,
                fencing_epoch=epoch,
            )
            print(json.dumps(rec.to_dict(), indent=2))
    elif args.cmd == "_worker":
        mgr.run_recorded_job(args.job_id)
    elif args.cmd == "await":
        print(json.dumps(mgr.await_job(args.target, since_cursor=args.since_cursor, timeout_s=args.timeout_s), indent=2))
    elif args.cmd == "receipts":
        print(json.dumps(mgr.list_receipts_since(since_cursor=args.since_cursor, limit=args.limit), indent=2))
    elif args.cmd == "poll":
        print(json.dumps(mgr.poll_job(args.target, wait_s=getattr(args, "wait_s", 0.0)).to_dict(), indent=2))
    elif args.cmd == "cancel":
        print(json.dumps(mgr.cancel_job(args.target, reason=args.reason).to_dict(), indent=2))
    elif args.cmd == "reconcile":
        print(json.dumps(mgr.reconcile_submission_timeout(args.idempotency_key).to_dict(), indent=2))
    elif args.cmd == "epoch-jump":
        aborted = mgr.notify_epoch_jump(args.new_epoch, reason=args.reason)
        print(json.dumps({"new_epoch": args.new_epoch, "aborted": [r.to_dict() for r in aborted]}, indent=2))
    elif args.cmd == "list":
        print(json.dumps([r.to_dict() for r in mgr.list_jobs(status=args.status)], indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(_cli())
