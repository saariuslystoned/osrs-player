"""Single tick-fenced OSRS Actuator Kernel (Phase 1 Core).

Provides:
  - Kernel-backed `fcntl.flock` exclusive HID lock + durable atomic JSON epoch store
    (`fencing_epoch`, `geometry_epoch`, `owner_pid`, `owner_priority`, `held_buttons`,
    `heartbeat_ts`).
  - Priority tiers: `P0` (survival) > `P1` (safe drain) > `P2` (local runner) > `P3` (strategist).
  - Linearizable `(epoch_check + OS HID syscall)` inside one held `flock` critical section
    (zero validate-then-dispatch TOCTOU). Stale callers raise `StaleEpochError` before any HID call.
  - Linearizable emergency failover (`emergency_failover_takeover`): verifies termination of the
    stalled Actuator PID (`SIGKILL` + confirmed exit) before atomically acquiring `flock` and
    bumping `fencing_epoch`.
  - Atomic `P0` survival bundle (`dispatch_p0_bundle`): gated on current `geometry_epoch`,
    bundles cursor-target/modal clear (`Esc`/cancel) + blind P0 click under ONE `flock` + epoch check.
  - Durable pre-dispatch non-idempotent intent log (`IntentJournal` SQLite WAL): records
    `intent_id`, `kind` (`withdraw`/`ge_offer`/`cast`), `dispatch_tick`, `fencing_epoch`, `status`
    (`PENDING`/`APPLIED`/`NOT_APPLIED`/`UNKNOWN`) BEFORE OS click, and enforces `>= dispatch_tick + 2`
    (plus GE settle ticks) reconciliation where `can_auto_retry` is True ONLY for `NOT_APPLIED`.
  - SSE `GameTick` stream consumer (`GameTickClock`) with 900 ms HTTP poll freeze fallback.

Python 3.12+ stdlib only. Zero credential access.
"""

from __future__ import annotations

import contextlib
from dataclasses import dataclass, field
from enum import IntEnum, StrEnum
import fcntl
import http.client
import json
import os
from pathlib import Path
import signal
import sqlite3
import tempfile
import threading
import time
from typing import Any, Callable, Iterable, Iterator, Mapping, Sequence

DEFAULT_LOCK_PATH = Path(tempfile.gettempdir()) / "osrs-cua-input.lock"
DEFAULT_EPOCH_PATH = Path(tempfile.gettempdir()) / "osrs-actuator-epoch.json"
DEFAULT_JOURNAL_PATH = Path(tempfile.gettempdir()) / "osrs-actuator-intents.sqlite3"
EPOCH_SCHEMA_VERSION = 1

DEFAULT_HEARTBEAT_TTL_S = 2.0
DEFAULT_SSE_FREEZE_MS = 900.0
DEFAULT_MIN_RECONCILE_TICKS = 2
DEFAULT_GE_SETTLE_TICKS = 2
_URGENT_SENTINEL_TTL_S = 3.0

# Shared per-thread reentrant lock state so same-thread nested helpers (e.g.
# window refresh inside an active lock) never self-deadlock while cross-thread
# and cross-process callers strictly serialize via kernel fcntl.flock.
_THREAD_LOCK_STATE = threading.local()


class Priority(IntEnum):
    """Strict HID actuator priority tiers (lower integer = higher priority)."""

    P0 = 0  # Survival (combat_guard / P0 escape)
    P1 = 1  # Safe drain (session_supervisor)
    P2 = 2  # Local tactical runner
    P3 = 3  # Cloud strategist / low-priority


def normalize_priority(priority: Priority | int | str) -> Priority:
    """Normalize Priority enum, int 0..3, or string ('P0'..'P3', 'urgent', 'normal')."""
    if isinstance(priority, Priority):
        return priority
    if isinstance(priority, int) and not isinstance(priority, bool):
        if 0 <= priority <= 3:
            return Priority(priority)
        raise ValueError(f"Priority int out of range 0..3: {priority}")
    token = str(priority).strip().upper()
    aliases = {
        "P0": Priority.P0,
        "SURVIVAL": Priority.P0,
        "URGENT": Priority.P0,
        "EMERGENCY": Priority.P0,
        "P1": Priority.P1,
        "DRAIN": Priority.P1,
        "SUPERVISOR": Priority.P1,
        "P2": Priority.P2,
        "RUNNER": Priority.P2,
        "NORMAL": Priority.P2,
        "P3": Priority.P3,
        "STRATEGIST": Priority.P3,
        "LOW": Priority.P3,
    }
    if token in aliases:
        return aliases[token]
    raise ValueError(f"Unknown priority tier: {priority!r}")


class IntentKind(StrEnum):
    WITHDRAW = "withdraw"
    GE_OFFER = "ge_offer"
    CAST = "cast"


VALID_INTENT_KINDS = frozenset(k.value for k in IntentKind)


class IntentStatus(StrEnum):
    PENDING = "PENDING"
    APPLIED = "APPLIED"
    NOT_APPLIED = "NOT_APPLIED"
    UNKNOWN = "UNKNOWN"


VALID_INTENT_STATUSES = frozenset(s.value for s in IntentStatus)


class ActuatorError(RuntimeError):
    """Base error for tick-fenced actuator invariants."""


class StaleEpochError(ActuatorError):
    """Raised inside held flock when caller's fencing_epoch is stale."""

    def __init__(
        self,
        expected_epoch: int,
        actual_epoch: int,
        *,
        owner_pid: int | None = None,
        reason: str = "stale_fencing_epoch",
    ) -> None:
        self.expected_epoch = int(expected_epoch)
        self.actual_epoch = int(actual_epoch)
        self.owner_pid = owner_pid
        self.reason = reason
        super().__init__(
            f"{reason}: expected fencing_epoch={self.expected_epoch}, "
            f"actual={self.actual_epoch}, owner_pid={self.owner_pid}"
        )


class GeometryEpochMismatchError(ActuatorError):
    """Raised inside held flock when caller's geometry_epoch is stale."""

    def __init__(
        self,
        expected_geometry_epoch: int,
        actual_geometry_epoch: int,
        *,
        reason: str = "stale_geometry_epoch",
    ) -> None:
        self.expected_geometry_epoch = int(expected_geometry_epoch)
        self.actual_geometry_epoch = int(actual_geometry_epoch)
        self.reason = reason
        super().__init__(
            f"{reason}: expected geometry_epoch={self.expected_geometry_epoch}, "
            f"actual={self.actual_geometry_epoch}"
        )


class PriorityPreemptionError(ActuatorError):
    """Raised when a lower-priority caller tries to preempt a higher-priority active owner."""


class FailoverError(ActuatorError):
    """Raised when linearizable emergency failover cannot verify stalled PID exit."""


@dataclass(frozen=True)
class EpochState:
    version: int = EPOCH_SCHEMA_VERSION
    fencing_epoch: int = 1
    geometry_epoch: int = 1
    owner_pid: int | None = None
    owner_role: str = "unowned"
    owner_priority: int = int(Priority.P3)
    heartbeat_ts: float = 0.0
    held_buttons: tuple[str, ...] = ()
    last_preempt_reason: str = ""
    updated_ts: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": int(self.version),
            "fencing_epoch": int(self.fencing_epoch),
            "geometry_epoch": int(self.geometry_epoch),
            "owner_pid": int(self.owner_pid) if isinstance(self.owner_pid, int) else None,
            "owner_role": str(self.owner_role),
            "owner_priority": int(self.owner_priority),
            "heartbeat_ts": round(float(self.heartbeat_ts), 6),
            "held_buttons": list(self.held_buttons),
            "last_preempt_reason": str(self.last_preempt_reason),
            "updated_ts": round(float(self.updated_ts), 6),
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> EpochState:
        held_raw = raw.get("held_buttons")
        held: tuple[str, ...] = (
            tuple(str(b) for b in held_raw if str(b).strip())
            if isinstance(held_raw, (list, tuple))
            else ()
        )
        owner_pid = raw.get("owner_pid")
        parsed_pid = int(owner_pid) if isinstance(owner_pid, int) and not isinstance(owner_pid, bool) else None
        prio = raw.get("owner_priority", int(Priority.P3))
        try:
            prio_int = int(normalize_priority(prio))
        except ValueError:
            prio_int = int(Priority.P3)
        return cls(
            version=int(raw.get("version", EPOCH_SCHEMA_VERSION)),
            fencing_epoch=max(1, int(raw.get("fencing_epoch", 1))),
            geometry_epoch=max(1, int(raw.get("geometry_epoch", 1))),
            owner_pid=parsed_pid,
            owner_role=str(raw.get("owner_role") or "unowned"),
            owner_priority=prio_int,
            heartbeat_ts=float(raw.get("heartbeat_ts") or 0.0),
            held_buttons=held,
            last_preempt_reason=str(raw.get("last_preempt_reason") or ""),
            updated_ts=float(raw.get("updated_ts") or 0.0),
        )


@dataclass(frozen=True)
class FencedLease:
    fencing_epoch: int
    geometry_epoch: int
    owner_pid: int | None
    priority: Priority
    lock_path: Path
    epoch_path: Path
    released_buttons: tuple[str, ...] = ()


@dataclass(frozen=True)
class FailoverResult:
    ok: bool
    previous_pid: int | None
    new_owner_pid: int
    previous_epoch: int
    new_epoch: int
    killed_pid: bool
    released_buttons: tuple[str, ...] = ()
    reason: str = ""


@dataclass(frozen=True)
class P0BundleResult:
    ok: bool
    fencing_epoch: int
    geometry_epoch: int
    bundle_steps: list[dict[str, Any]]
    dispatch_result: Any
    released_buttons: tuple[str, ...] = ()


@dataclass(frozen=True)
class IntentRecord:
    intent_id: str
    kind: str
    dispatch_tick: int
    fencing_epoch: int
    status: str
    settle_ticks: int
    dispatched_to_os: bool
    created_ts: float
    updated_ts: float
    reconcile_tick: int | None = None
    reason: str = ""
    payload: dict[str, Any] = field(default_factory=dict)
    pre_state: dict[str, Any] = field(default_factory=dict)
    evidence: dict[str, Any] = field(default_factory=dict)

    @property
    def min_reconcile_tick(self) -> int:
        return int(self.dispatch_tick) + int(self.settle_ticks)

    @property
    def can_auto_retry(self) -> bool:
        return self.status == IntentStatus.NOT_APPLIED.value


@dataclass(frozen=True)
class ReconcileResult:
    intent_id: str
    kind: str
    status: str
    can_auto_retry: bool
    ready: bool
    current_tick: int
    min_reconcile_tick: int
    ticks_remaining: int
    reason: str = ""
    record: IntentRecord | None = None


def resolve_epoch_path(epoch_path: Path | str | None = None) -> Path:
    if epoch_path is not None:
        return Path(epoch_path).expanduser()
    override = (os.environ.get("OSRS_ACTUATOR_EPOCH_PATH") or "").strip()
    return Path(override).expanduser() if override else DEFAULT_EPOCH_PATH


def resolve_lock_path(lock_path: Path | str | None = None) -> Path:
    if lock_path is not None:
        return Path(lock_path).expanduser()
    override = (os.environ.get("OSRS_CUA_INPUT_LOCK") or "").strip()
    return Path(override).expanduser() if override else DEFAULT_LOCK_PATH


def default_is_pid_alive(pid: int) -> bool:
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def default_kill_pid(pid: int, sig: int = signal.SIGKILL) -> None:
    try:
        os.kill(int(pid), sig)
    except ProcessLookupError:
        return


def _write_json_atomic(path: Path, data: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp.{os.getpid()}.{threading.get_ident()}")
    payload = json.dumps(dict(data), indent=2, sort_keys=False) + "\n"
    fd = os.open(str(tmp), os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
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
    try:
        dir_fd = os.open(str(path.parent), os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    except OSError:
        pass


def read_epoch_state(epoch_path: Path | str | None = None) -> EpochState:
    """Read durable epoch JSON state (returns initial EpochState if absent)."""
    target = resolve_epoch_path(epoch_path)
    try:
        if not target.is_file():
            return EpochState()
        raw = json.loads(target.read_text(encoding="utf-8"))
        if isinstance(raw, Mapping):
            return EpochState.from_dict(raw)
    except (OSError, ValueError, TypeError):
        pass
    return EpochState()


def _urgent_sentinel_path(lock_path: Path) -> Path:
    return lock_path.with_name(f"{lock_path.name}.urgent")


def _urgent_sentinel_active(sentinel: Path) -> bool:
    try:
        st = sentinel.stat()
    except OSError:
        return False
    return (time.time() - st.st_mtime) < _URGENT_SENTINEL_TTL_S


def _thread_held_paths() -> dict[Path, int]:
    held = getattr(_THREAD_LOCK_STATE, "held", None)
    if held is None:
        held = {}
        _THREAD_LOCK_STATE.held = held
    return held


class ActuatorKernel:
    """Single linearizable tick-fenced HID owner over kernel flock + durable epoch JSON."""

    def __init__(
        self,
        *,
        lock_path: Path | str | None = None,
        epoch_path: Path | str | None = None,
        heartbeat_ttl_s: float = DEFAULT_HEARTBEAT_TTL_S,
        clock: Callable[[], float] = time.time,
        mono_clock: Callable[[], float] = time.monotonic,
        sleeper: Callable[[float], None] = time.sleep,
        pid_fn: Callable[[], int] = os.getpid,
        is_pid_alive_fn: Callable[[int], bool] = default_is_pid_alive,
        kill_pid_fn: Callable[[int, int], None] = default_kill_pid,
        release_buttons_fn: Callable[[Sequence[str]], Any] | None = None,
        hid_dispatch_fn: Callable[[list[dict[str, Any]], int, int], Any] | None = None,
    ) -> None:
        self.lock_path = resolve_lock_path(lock_path)
        self.epoch_path = resolve_epoch_path(epoch_path)
        self.heartbeat_ttl_s = max(0.05, float(heartbeat_ttl_s))
        self.clock = clock
        self.mono_clock = mono_clock
        self.sleeper = sleeper
        self.pid_fn = pid_fn
        self.is_pid_alive_fn = is_pid_alive_fn
        self.kill_pid_fn = kill_pid_fn
        self.release_buttons_fn = release_buttons_fn
        self.hid_dispatch_fn = hid_dispatch_fn

    def read_state(self) -> EpochState:
        return read_epoch_state(self.epoch_path)

    def get_fencing_epoch(self) -> int:
        return self.read_state().fencing_epoch

    def get_geometry_epoch(self) -> int:
        return self.read_state().geometry_epoch

    def is_heartbeat_stale(self, *, now: float | None = None) -> bool:
        st = self.read_state()
        cur = float(self.clock() if now is None else now)
        if st.heartbeat_ts <= 0.0:
            return True
        return (cur - st.heartbeat_ts) > self.heartbeat_ttl_s

    def _write_state_locked(self, state: EpochState) -> EpochState:
        _write_json_atomic(self.epoch_path, state.to_dict())
        return state

    def _release_held_buttons_locked(self, state: EpochState) -> tuple[str, ...]:
        if not state.held_buttons:
            return ()
        released = tuple(state.held_buttons)
        if self.release_buttons_fn is not None:
            self.release_buttons_fn(released)
        return released

    @contextlib.contextmanager
    def _raw_flock(
        self,
        *,
        priority: Priority = Priority.P2,
        timeout_s: float = 4.0,
    ) -> Iterator[Path]:
        target = self.lock_path.resolve()
        held_map = _thread_held_paths()
        if held_map.get(target, 0) > 0:
            held_map[target] += 1
            try:
                yield target
            finally:
                held_map[target] -= 1
                if held_map[target] <= 0:
                    held_map.pop(target, None)
            return

        urgent = priority <= Priority.P1
        target.parent.mkdir(parents=True, exist_ok=True)
        sentinel = _urgent_sentinel_path(target)
        if urgent:
            try:
                sfd = os.open(str(sentinel), os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
                try:
                    os.write(sfd, f"{self.pid_fn()}\n".encode("ascii"))
                finally:
                    os.close(sfd)
            except OSError:
                pass

        fd = os.open(str(target), os.O_CREAT | os.O_RDWR, 0o600)
        deadline = self.mono_clock() + max(0.05, float(timeout_s))
        acquired = False
        try:
            while True:
                if not urgent and _urgent_sentinel_active(sentinel):
                    if self.mono_clock() < deadline:
                        self.sleeper(0.02)
                        continue
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    acquired = True
                    break
                except BlockingIOError:
                    if self.mono_clock() >= deadline:
                        raise TimeoutError(
                            f"Timed out after {timeout_s:.1f}s waiting for actuator flock {target}"
                        )
                    self.sleeper(0.005 if urgent else 0.02)
            held_map[target] = 1
            try:
                try:
                    os.utime(target, None)
                except OSError:
                    pass
                yield target
            finally:
                try:
                    os.utime(target, None)
                except OSError:
                    pass
                held_map.pop(target, None)
        finally:
            if urgent:
                try:
                    sentinel.unlink(missing_ok=True)
                except OSError:
                    pass
            if acquired:
                try:
                    fcntl.flock(fd, fcntl.LOCK_UN)
                except OSError:
                    pass
            try:
                os.close(fd)
            except OSError:
                pass

    def claim_ownership(
        self,
        *,
        priority: Priority | int | str = Priority.P2,
        owner_role: str = "actuator",
        owner_pid: int | None = None,
        reason: str = "claim_ownership",
        timeout_s: float = 4.0,
    ) -> EpochState:
        """Atomically claim primary HID ownership under flock and bump fencing_epoch."""
        prio = normalize_priority(priority)
        pid = self.pid_fn() if owner_pid is None else int(owner_pid)
        with self._raw_flock(priority=prio, timeout_s=timeout_s):
            cur = self.read_state()
            self._release_held_buttons_locked(cur)
            now = float(self.clock())
            nxt = EpochState(
                version=EPOCH_SCHEMA_VERSION,
                fencing_epoch=cur.fencing_epoch + 1,
                geometry_epoch=cur.geometry_epoch,
                owner_pid=pid,
                owner_role=owner_role,
                owner_priority=int(prio),
                heartbeat_ts=now,
                held_buttons=(),
                last_preempt_reason=reason,
                updated_ts=now,
            )
            return self._write_state_locked(nxt)

    def record_heartbeat(
        self,
        *,
        expected_epoch: int | None = None,
        owner_role: str | None = None,
        owner_pid: int | None = None,
        timeout_s: float = 2.0,
    ) -> EpochState:
        """Refresh durable Actuator heartbeat timestamp under flock."""
        pid = self.pid_fn() if owner_pid is None else int(owner_pid)
        with self._raw_flock(priority=Priority.P2, timeout_s=timeout_s):
            cur = self.read_state()
            if expected_epoch is not None and cur.fencing_epoch != int(expected_epoch):
                raise StaleEpochError(int(expected_epoch), cur.fencing_epoch, owner_pid=cur.owner_pid)
            now = float(self.clock())
            nxt = EpochState(
                version=cur.version,
                fencing_epoch=cur.fencing_epoch,
                geometry_epoch=cur.geometry_epoch,
                owner_pid=pid if cur.owner_pid is None or cur.owner_pid == pid else cur.owner_pid,
                owner_role=owner_role or cur.owner_role,
                owner_priority=cur.owner_priority,
                heartbeat_ts=now,
                held_buttons=cur.held_buttons,
                last_preempt_reason=cur.last_preempt_reason,
                updated_ts=now,
            )
            return self._write_state_locked(nxt)

    def set_held_buttons(
        self,
        buttons: Sequence[str],
        *,
        expected_epoch: int,
        priority: Priority | int | str = Priority.P2,
        timeout_s: float = 2.0,
    ) -> EpochState:
        """Durably record currently held mouse/keyboard buttons for release on preemption."""
        prio = normalize_priority(priority)
        cleaned = tuple(str(b) for b in buttons if str(b).strip())
        with self._raw_flock(priority=prio, timeout_s=timeout_s):
            cur = self.read_state()
            if cur.fencing_epoch != int(expected_epoch):
                raise StaleEpochError(int(expected_epoch), cur.fencing_epoch, owner_pid=cur.owner_pid)
            now = float(self.clock())
            nxt = EpochState(
                version=cur.version,
                fencing_epoch=cur.fencing_epoch,
                geometry_epoch=cur.geometry_epoch,
                owner_pid=cur.owner_pid,
                owner_role=cur.owner_role,
                owner_priority=cur.owner_priority,
                heartbeat_ts=cur.heartbeat_ts or now,
                held_buttons=cleaned,
                last_preempt_reason=cur.last_preempt_reason,
                updated_ts=now,
            )
            return self._write_state_locked(nxt)

    def bump_geometry_epoch(
        self,
        reason: str = "window_refresh",
        *,
        timeout_s: float = 2.0,
    ) -> int:
        """Atomically increment geometry_epoch under flock (e.g. after RuneLite relaunch/resize)."""
        with self._raw_flock(priority=Priority.P1, timeout_s=timeout_s):
            cur = self.read_state()
            now = float(self.clock())
            nxt = EpochState(
                version=cur.version,
                fencing_epoch=cur.fencing_epoch,
                geometry_epoch=cur.geometry_epoch + 1,
                owner_pid=cur.owner_pid,
                owner_role=cur.owner_role,
                owner_priority=cur.owner_priority,
                heartbeat_ts=cur.heartbeat_ts,
                held_buttons=cur.held_buttons,
                last_preempt_reason=reason or cur.last_preempt_reason,
                updated_ts=now,
            )
            self._write_state_locked(nxt)
            return nxt.geometry_epoch

    def preempt(
        self,
        priority: Priority | int | str,
        *,
        owner_role: str = "preemptor",
        reason: str = "preempt",
        enforce_priority_order: bool = True,
        timeout_s: float = 2.0,
    ) -> EpochState:
        """Preempt current owner: release held buttons, bump fencing_epoch, record new owner."""
        prio = normalize_priority(priority)
        pid = self.pid_fn()
        with self._raw_flock(priority=prio, timeout_s=timeout_s):
            cur = self.read_state()
            if (
                enforce_priority_order
                and prio != Priority.P0
                and cur.owner_pid is not None
                and cur.owner_pid != pid
                and int(prio) > int(cur.owner_priority)
                and self.is_pid_alive_fn(cur.owner_pid)
            ):
                raise PriorityPreemptionError(
                    f"Cannot preempt P{cur.owner_priority} owner pid={cur.owner_pid} with P{int(prio)}"
                )
            self._release_held_buttons_locked(cur)
            now = float(self.clock())
            nxt = EpochState(
                version=EPOCH_SCHEMA_VERSION,
                fencing_epoch=cur.fencing_epoch + 1,
                geometry_epoch=cur.geometry_epoch,
                owner_pid=pid,
                owner_role=owner_role,
                owner_priority=int(prio),
                heartbeat_ts=now,
                held_buttons=(),
                last_preempt_reason=reason,
                updated_ts=now,
            )
            return self._write_state_locked(nxt)

    @contextlib.contextmanager
    def acquire_fenced_lock(
        self,
        *,
        expected_epoch: int | None = None,
        expected_geometry_epoch: int | None = None,
        priority: Priority | int | str = Priority.P2,
        owner_role: str = "caller",
        preempt: bool = False,
        reason: str = "",
        timeout_s: float = 4.0,
    ) -> Iterator[FencedLease]:
        """Hold kernel flock while verifying (or preempting) fencing_epoch and geometry_epoch."""
        prio = normalize_priority(priority)
        with self._raw_flock(priority=prio, timeout_s=timeout_s) as target:
            cur = self.read_state()
            released: tuple[str, ...] = ()
            if preempt:
                released = self._release_held_buttons_locked(cur)
                now = float(self.clock())
                cur = self._write_state_locked(
                    EpochState(
                        version=EPOCH_SCHEMA_VERSION,
                        fencing_epoch=cur.fencing_epoch + 1,
                        geometry_epoch=cur.geometry_epoch,
                        owner_pid=self.pid_fn(),
                        owner_role=owner_role,
                        owner_priority=int(prio),
                        heartbeat_ts=now,
                        held_buttons=(),
                        last_preempt_reason=reason or f"preempt_P{int(prio)}",
                        updated_ts=now,
                    )
                )
            else:
                if expected_epoch is not None and cur.fencing_epoch != int(expected_epoch):
                    raise StaleEpochError(
                        int(expected_epoch),
                        cur.fencing_epoch,
                        owner_pid=cur.owner_pid,
                    )
                if expected_geometry_epoch is not None and cur.geometry_epoch != int(expected_geometry_epoch):
                    raise GeometryEpochMismatchError(
                        int(expected_geometry_epoch),
                        cur.geometry_epoch,
                    )
            yield FencedLease(
                fencing_epoch=cur.fencing_epoch,
                geometry_epoch=cur.geometry_epoch,
                owner_pid=cur.owner_pid,
                priority=prio,
                lock_path=target,
                epoch_path=self.epoch_path,
                released_buttons=released,
            )

    def dispatch_fenced(
        self,
        dispatch_fn: Callable[[FencedLease], Any],
        *,
        expected_epoch: int,
        priority: Priority | int | str = Priority.P2,
        expected_geometry_epoch: int | None = None,
        held_buttons: Sequence[str] | None = None,
        owner_role: str = "runner",
        timeout_s: float = 4.0,
    ) -> Any:
        """Linearizable (epoch_check + OS HID syscall) inside ONE held flock critical section."""
        with self.acquire_fenced_lock(
            expected_epoch=expected_epoch,
            expected_geometry_epoch=expected_geometry_epoch,
            priority=priority,
            owner_role=owner_role,
            preempt=False,
            timeout_s=timeout_s,
        ) as lease:
            if held_buttons is not None:
                cur = self.read_state()
                self._write_state_locked(
                    EpochState(
                        version=cur.version,
                        fencing_epoch=cur.fencing_epoch,
                        geometry_epoch=cur.geometry_epoch,
                        owner_pid=cur.owner_pid,
                        owner_role=cur.owner_role,
                        owner_priority=cur.owner_priority,
                        heartbeat_ts=float(self.clock()),
                        held_buttons=tuple(str(b) for b in held_buttons if str(b).strip()),
                        last_preempt_reason=cur.last_preempt_reason,
                        updated_ts=float(self.clock()),
                    )
                )
            return dispatch_fn(lease)

    def _terminate_and_confirm_dead(self, pid: int, *, kill_grace_s: float) -> bool:
        """Verify stalled PID is dead, or send SIGKILL and confirm exit before takeover."""
        if not self.is_pid_alive_fn(pid):
            return False
        self.kill_pid_fn(pid, signal.SIGKILL)
        deadline = self.mono_clock() + max(0.05, float(kill_grace_s))
        while self.is_pid_alive_fn(pid):
            if self.mono_clock() >= deadline:
                raise FailoverError(f"failed_to_confirm_pid_exit:{pid}")
            self.sleeper(0.01)
        return True

    def emergency_failover_takeover(
        self,
        *,
        caller_role: str = "combat_guard",
        reason: str = "actuator_heartbeat_lost",
        kill_grace_s: float = 0.5,
        lock_timeout_s: float = 2.0,
        require_stale_heartbeat: bool = False,
    ) -> FailoverResult:
        """Linearizable emergency failover when Actuator heartbeat is lost.

        1. Inspects durable owner_pid; if alive and != self, sends SIGKILL and confirms exit.
        2. Atomically acquires kernel flock.
        3. Re-checks owner_pid inside flock (closes any race with a newly spawned owner).
        4. Releases held buttons, bumps fencing_epoch, records self as P0 owner, persists atomically.
        """
        my_pid = self.pid_fn()
        pre_state = self.read_state()
        if require_stale_heartbeat and not self.is_heartbeat_stale():
            raise FailoverError("heartbeat_not_stale")

        killed_any = False
        prev_pid = pre_state.owner_pid
        if prev_pid is not None and prev_pid != my_pid:
            if self._terminate_and_confirm_dead(prev_pid, kill_grace_s=kill_grace_s):
                killed_any = True

        with self._raw_flock(priority=Priority.P0, timeout_s=lock_timeout_s):
            cur = self.read_state()
            if cur.owner_pid is not None and cur.owner_pid != my_pid:
                if self._terminate_and_confirm_dead(cur.owner_pid, kill_grace_s=kill_grace_s):
                    killed_any = True
                prev_pid = cur.owner_pid
            released = self._release_held_buttons_locked(cur)
            now = float(self.clock())
            nxt = EpochState(
                version=EPOCH_SCHEMA_VERSION,
                fencing_epoch=cur.fencing_epoch + 1,
                geometry_epoch=cur.geometry_epoch,
                owner_pid=my_pid,
                owner_role=caller_role,
                owner_priority=int(Priority.P0),
                heartbeat_ts=now,
                held_buttons=(),
                last_preempt_reason=reason,
                updated_ts=now,
            )
            self._write_state_locked(nxt)
            return FailoverResult(
                ok=True,
                previous_pid=prev_pid,
                new_owner_pid=my_pid,
                previous_epoch=cur.fencing_epoch,
                new_epoch=nxt.fencing_epoch,
                killed_pid=killed_any,
                released_buttons=released,
                reason=reason,
            )

    def dispatch_p0_bundle(
        self,
        steps: Sequence[Mapping[str, Any]],
        *,
        expected_geometry_epoch: int,
        dispatch_fn: Callable[[list[dict[str, Any]], int, int], Any] | None = None,
        clear_modal_key: str = "escape",
        pre_clear: bool = True,
        caller_role: str = "combat_guard",
        reason: str = "p0_survival_bundle",
        timeout_s: float = 2.0,
    ) -> P0BundleResult:
        """Atomic P0 bundle: Esc/modal clear + blind P0 click under ONE flock + geometry_epoch gate.

        Exempt from /v1/menu hover round-trip latency; bumps fencing_epoch so any paused
        P1/P2/P3 caller is immediately fenced out.
        """
        if not steps:
            raise ValueError("dispatch_p0_bundle requires at least one step")
        emitter = dispatch_fn or self.hid_dispatch_fn
        if emitter is None:
            raise ValueError("dispatch_p0_bundle requires dispatch_fn or kernel hid_dispatch_fn")

        bundle: list[dict[str, Any]] = [dict(s) for s in steps]
        if pre_clear:
            first = bundle[0]
            first_is_esc = (
                str(first.get("action") or first.get("tool") or "").lower() in ("press_key", "key")
                and str(first.get("key") or "").strip().lower() in ("esc", "escape")
            )
            if not first_is_esc:
                bundle.insert(0, {"action": "press_key", "key": clear_modal_key})

        with self._raw_flock(priority=Priority.P0, timeout_s=timeout_s):
            cur = self.read_state()
            if cur.geometry_epoch != int(expected_geometry_epoch):
                raise GeometryEpochMismatchError(int(expected_geometry_epoch), cur.geometry_epoch)
            released = self._release_held_buttons_locked(cur)
            now = float(self.clock())
            nxt = EpochState(
                version=EPOCH_SCHEMA_VERSION,
                fencing_epoch=cur.fencing_epoch + 1,
                geometry_epoch=cur.geometry_epoch,
                owner_pid=self.pid_fn(),
                owner_role=caller_role,
                owner_priority=int(Priority.P0),
                heartbeat_ts=now,
                held_buttons=(),
                last_preempt_reason=reason,
                updated_ts=now,
            )
            self._write_state_locked(nxt)
            res = emitter(bundle, nxt.fencing_epoch, nxt.geometry_epoch)
            return P0BundleResult(
                ok=True,
                fencing_epoch=nxt.fencing_epoch,
                geometry_epoch=nxt.geometry_epoch,
                bundle_steps=bundle,
                dispatch_result=res,
                released_buttons=released,
            )


class IntentJournal:
    """Durable pre-dispatch SQLite WAL log for non-idempotent intents (withdraw/ge_offer/cast).

    Every non-idempotent intent MUST be durably recorded as PENDING *before* OS click dispatch.
    Reconciliation enforces waiting >= dispatch_tick + 2 (+ GE settle ticks) and classifies
    strictly into APPLIED, NOT_APPLIED, or UNKNOWN. `can_auto_retry` is True ONLY for NOT_APPLIED
    backed by authoritative evidence (never unchanged telemetry alone).
    """

    def __init__(
        self,
        db_path: Path | str | None = None,
        *,
        clock: Callable[[], float] = time.time,
        min_reconcile_ticks: int = DEFAULT_MIN_RECONCILE_TICKS,
        ge_settle_ticks: int = DEFAULT_GE_SETTLE_TICKS,
    ) -> None:
        self.db_path = Path(db_path).expanduser() if db_path is not None else DEFAULT_JOURNAL_PATH
        self.clock = clock
        self.min_reconcile_ticks = max(2, int(min_reconcile_ticks))
        self.ge_settle_ticks = max(0, int(ge_settle_ticks))
        self._lock = threading.Lock()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=5.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=FULL")
        return conn

    def _init_db(self) -> None:
        with self._lock:
            conn = self._connect()
            try:
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS intent_journal (
                        intent_id TEXT PRIMARY KEY,
                        kind TEXT NOT NULL,
                        dispatch_tick INTEGER NOT NULL,
                        fencing_epoch INTEGER NOT NULL,
                        status TEXT NOT NULL,
                        settle_ticks INTEGER NOT NULL,
                        dispatched_to_os INTEGER NOT NULL DEFAULT 0,
                        created_ts REAL NOT NULL,
                        updated_ts REAL NOT NULL,
                        reconcile_tick INTEGER,
                        reason TEXT NOT NULL DEFAULT '',
                        payload_json TEXT NOT NULL DEFAULT '{}',
                        pre_state_json TEXT NOT NULL DEFAULT '{}',
                        evidence_json TEXT NOT NULL DEFAULT '{}'
                    )
                    """
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_intent_status ON intent_journal(status, dispatch_tick)"
                )
            finally:
                conn.close()

    @staticmethod
    def _row_to_record(row: sqlite3.Row) -> IntentRecord:
        return IntentRecord(
            intent_id=str(row["intent_id"]),
            kind=str(row["kind"]),
            dispatch_tick=int(row["dispatch_tick"]),
            fencing_epoch=int(row["fencing_epoch"]),
            status=str(row["status"]),
            settle_ticks=int(row["settle_ticks"]),
            dispatched_to_os=bool(row["dispatched_to_os"]),
            created_ts=float(row["created_ts"]),
            updated_ts=float(row["updated_ts"]),
            reconcile_tick=int(row["reconcile_tick"]) if row["reconcile_tick"] is not None else None,
            reason=str(row["reason"] or ""),
            payload=json.loads(row["payload_json"] or "{}"),
            pre_state=json.loads(row["pre_state_json"] or "{}"),
            evidence=json.loads(row["evidence_json"] or "{}"),
        )

    def required_settle_ticks(self, kind: str | IntentKind) -> int:
        k = kind.value if isinstance(kind, IntentKind) else str(kind).strip().lower()
        if k not in VALID_INTENT_KINDS:
            raise ValueError(f"Unsupported non-idempotent intent kind: {kind!r}")
        extra = self.ge_settle_ticks if k == IntentKind.GE_OFFER.value else 0
        return self.min_reconcile_ticks + extra

    def get(self, intent_id: str) -> IntentRecord | None:
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute(
                    "SELECT * FROM intent_journal WHERE intent_id = ?",
                    (str(intent_id),),
                ).fetchone()
                return self._row_to_record(row) if row is not None else None
            finally:
                conn.close()

    def list_by_status(self, status: str | IntentStatus) -> list[IntentRecord]:
        st = status.value if isinstance(status, IntentStatus) else str(status).upper()
        with self._lock:
            conn = self._connect()
            try:
                rows = conn.execute(
                    "SELECT * FROM intent_journal WHERE status = ? ORDER BY created_ts ASC",
                    (st,),
                ).fetchall()
                return [self._row_to_record(r) for r in rows]
            finally:
                conn.close()

    def record_pre_dispatch(
        self,
        intent_id: str,
        kind: str | IntentKind,
        dispatch_tick: int,
        fencing_epoch: int,
        *,
        payload: Mapping[str, Any] | None = None,
        pre_state: Mapping[str, Any] | None = None,
        settle_ticks: int | None = None,
        allow_retry_not_applied: bool = False,
    ) -> IntentRecord:
        """Durably insert PENDING intent BEFORE OS click dispatch (idempotent by intent_id)."""
        k = kind.value if isinstance(kind, IntentKind) else str(kind).strip().lower()
        if k not in VALID_INTENT_KINDS:
            raise ValueError(f"Unsupported non-idempotent intent kind: {kind!r}")
        req_settle = self.required_settle_ticks(k) if settle_ticks is None else max(2, int(settle_ticks))
        now = float(self.clock())
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                existing = conn.execute(
                    "SELECT * FROM intent_journal WHERE intent_id = ?",
                    (str(intent_id),),
                ).fetchone()
                if existing is not None:
                    rec = self._row_to_record(existing)
                    if allow_retry_not_applied and rec.status == IntentStatus.NOT_APPLIED.value:
                        conn.execute(
                            """
                            UPDATE intent_journal
                            SET dispatch_tick = ?, fencing_epoch = ?, status = ?,
                                settle_ticks = ?, dispatched_to_os = 0, updated_ts = ?,
                                reconcile_tick = NULL, reason = 'retry_after_not_applied',
                                payload_json = ?, pre_state_json = ?
                            WHERE intent_id = ?
                            """,
                            (
                                int(dispatch_tick),
                                int(fencing_epoch),
                                IntentStatus.PENDING.value,
                                req_settle,
                                now,
                                json.dumps(dict(payload or rec.payload), sort_keys=True),
                                json.dumps(dict(pre_state or rec.pre_state), sort_keys=True),
                                str(intent_id),
                            ),
                        )
                        refreshed = conn.execute(
                            "SELECT * FROM intent_journal WHERE intent_id = ?",
                            (str(intent_id),),
                        ).fetchone()
                        conn.execute("COMMIT")
                        assert refreshed is not None
                        return self._row_to_record(refreshed)
                    conn.execute("COMMIT")
                    return rec
                conn.execute(
                    """
                    INSERT INTO intent_journal (
                        intent_id, kind, dispatch_tick, fencing_epoch, status,
                        settle_ticks, dispatched_to_os, created_ts, updated_ts,
                        reconcile_tick, reason, payload_json, pre_state_json, evidence_json
                    ) VALUES (?, ?, ?, ?, ?, ?, 0, ?, ?, NULL, 'pre_dispatch', ?, ?, '{}')
                    """,
                    (
                        str(intent_id),
                        k,
                        int(dispatch_tick),
                        int(fencing_epoch),
                        IntentStatus.PENDING.value,
                        req_settle,
                        now,
                        now,
                        json.dumps(dict(payload or {}), sort_keys=True),
                        json.dumps(dict(pre_state or {}), sort_keys=True),
                    ),
                )
                row = conn.execute(
                    "SELECT * FROM intent_journal WHERE intent_id = ?",
                    (str(intent_id),),
                ).fetchone()
                conn.execute("COMMIT")
                assert row is not None
                return self._row_to_record(row)
            except BaseException:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise
            finally:
                conn.close()

    def mark_dispatched_to_os(self, intent_id: str) -> IntentRecord:
        now = float(self.clock())
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(
                    "UPDATE intent_journal SET dispatched_to_os = 1, updated_ts = ? WHERE intent_id = ?",
                    (now, str(intent_id)),
                )
                row = conn.execute(
                    "SELECT * FROM intent_journal WHERE intent_id = ?",
                    (str(intent_id),),
                ).fetchone()
                conn.execute("COMMIT")
                if row is None:
                    raise KeyError(f"Unknown intent_id: {intent_id}")
                return self._row_to_record(row)
            finally:
                conn.close()

    def mark_unknown(
        self,
        intent_id: str,
        *,
        reason: str = "interrupted_unknown",
        current_tick: int | None = None,
        evidence: Mapping[str, Any] | None = None,
    ) -> IntentRecord:
        now = float(self.clock())
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute(
                    "SELECT * FROM intent_journal WHERE intent_id = ?",
                    (str(intent_id),),
                ).fetchone()
                if row is None:
                    conn.execute("ROLLBACK")
                    raise KeyError(f"Unknown intent_id: {intent_id}")
                cur = self._row_to_record(row)
                if cur.status in (IntentStatus.APPLIED.value, IntentStatus.NOT_APPLIED.value):
                    conn.execute("COMMIT")
                    return cur
                merged_ev = dict(cur.evidence)
                if evidence:
                    merged_ev.update(dict(evidence))
                conn.execute(
                    """
                    UPDATE intent_journal
                    SET status = ?, updated_ts = ?, reconcile_tick = ?, reason = ?, evidence_json = ?
                    WHERE intent_id = ?
                    """,
                    (
                        IntentStatus.UNKNOWN.value,
                        now,
                        int(current_tick) if current_tick is not None else cur.reconcile_tick,
                        reason,
                        json.dumps(merged_ev, sort_keys=True),
                        str(intent_id),
                    ),
                )
                updated = conn.execute(
                    "SELECT * FROM intent_journal WHERE intent_id = ?",
                    (str(intent_id),),
                ).fetchone()
                conn.execute("COMMIT")
                assert updated is not None
                return self._row_to_record(updated)
            finally:
                conn.close()

    def mark_all_pending_unknown(
        self,
        *,
        reason: str = "p0_escalation",
        current_tick: int | None = None,
        max_fencing_epoch: int | None = None,
    ) -> list[IntentRecord]:
        """Mark every PENDING non-idempotent intent UNKNOWN (e.g. on P1 -> P0 drain escalation)."""
        now = float(self.clock())
        out: list[IntentRecord] = []
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                if max_fencing_epoch is not None:
                    rows = conn.execute(
                        "SELECT * FROM intent_journal WHERE status = ? AND fencing_epoch <= ?",
                        (IntentStatus.PENDING.value, int(max_fencing_epoch)),
                    ).fetchall()
                else:
                    rows = conn.execute(
                        "SELECT * FROM intent_journal WHERE status = ?",
                        (IntentStatus.PENDING.value,),
                    ).fetchall()
                for row in rows:
                    iid = str(row["intent_id"])
                    conn.execute(
                        """
                        UPDATE intent_journal
                        SET status = ?, updated_ts = ?, reconcile_tick = ?, reason = ?
                        WHERE intent_id = ?
                        """,
                        (
                            IntentStatus.UNKNOWN.value,
                            now,
                            int(current_tick) if current_tick is not None else row["reconcile_tick"],
                            reason,
                            iid,
                        ),
                    )
                    refreshed = conn.execute(
                        "SELECT * FROM intent_journal WHERE intent_id = ?",
                        (iid,),
                    ).fetchone()
                    if refreshed is not None:
                        out.append(self._row_to_record(refreshed))
                conn.execute("COMMIT")
                return out
            finally:
                conn.close()

    def reconcile_intent(
        self,
        intent_id: str,
        *,
        current_tick: int,
        applied_evidence: Any = None,
        not_applied_evidence: Any = None,
        telemetry_unchanged_only: bool = False,
        reason: str = "",
    ) -> ReconcileResult:
        """Reconcile a non-idempotent intent strictly after >= dispatch_tick + 2 (+ GE settle).

        Classification rules (fail-closed):
          - If `current_tick < dispatch_tick + settle_ticks`: stays PENDING (`ready=False`,
            `can_auto_retry=False`). Never classifies prematurely on `dispatch_tick` or `+1`!
          - If authoritative `applied_evidence` is present -> `APPLIED` (`can_auto_retry=False`).
          - Else if authoritative `not_applied_evidence` is present AND NOT `telemetry_unchanged_only`
            -> `NOT_APPLIED` (`can_auto_retry=True`).
          - Else (unchanged telemetry alone, missing/conflicting evidence, or interrupted)
            -> `UNKNOWN` (`can_auto_retry=False`).
        """
        cur_tick = int(current_tick)
        now = float(self.clock())
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute(
                    "SELECT * FROM intent_journal WHERE intent_id = ?",
                    (str(intent_id),),
                ).fetchone()
                if row is None:
                    conn.execute("ROLLBACK")
                    raise KeyError(f"Unknown intent_id: {intent_id}")
                rec = self._row_to_record(row)
                min_tick = rec.min_reconcile_tick

                # Already terminal APPLIED or NOT_APPLIED -> return idempotently without re-allowing duplicate.
                if rec.status == IntentStatus.APPLIED.value:
                    conn.execute("COMMIT")
                    return ReconcileResult(
                        intent_id=rec.intent_id,
                        kind=rec.kind,
                        status=rec.status,
                        can_auto_retry=False,
                        ready=True,
                        current_tick=cur_tick,
                        min_reconcile_tick=min_tick,
                        ticks_remaining=0,
                        reason=rec.reason or "already_applied",
                        record=rec,
                    )

                if cur_tick < min_tick:
                    conn.execute("COMMIT")
                    return ReconcileResult(
                        intent_id=rec.intent_id,
                        kind=rec.kind,
                        status=rec.status,
                        can_auto_retry=False,
                        ready=False,
                        current_tick=cur_tick,
                        min_reconcile_tick=min_tick,
                        ticks_remaining=min_tick - cur_tick,
                        reason=f"waiting_settle_tick_{min_tick}",
                        record=rec,
                    )

                has_applied = bool(applied_evidence)
                has_not_applied = bool(not_applied_evidence) and not bool(telemetry_unchanged_only)

                if has_applied and has_not_applied:
                    new_status = IntentStatus.UNKNOWN.value
                    eff_reason = reason or "conflicting_reconcile_evidence"
                elif has_applied:
                    new_status = IntentStatus.APPLIED.value
                    eff_reason = reason or "authoritative_applied_evidence"
                elif has_not_applied:
                    new_status = IntentStatus.NOT_APPLIED.value
                    eff_reason = reason or "authoritative_not_applied_evidence"
                else:
                    new_status = IntentStatus.UNKNOWN.value
                    eff_reason = reason or (
                        "unchanged_telemetry_not_authoritative"
                        if telemetry_unchanged_only
                        else "insufficient_evidence_unknown"
                    )

                ev_blob = dict(rec.evidence)
                if applied_evidence is not None:
                    ev_blob["applied_evidence"] = applied_evidence
                if not_applied_evidence is not None:
                    ev_blob["not_applied_evidence"] = not_applied_evidence
                ev_blob["telemetry_unchanged_only"] = bool(telemetry_unchanged_only)

                conn.execute(
                    """
                    UPDATE intent_journal
                    SET status = ?, updated_ts = ?, reconcile_tick = ?, reason = ?, evidence_json = ?
                    WHERE intent_id = ?
                    """,
                    (
                        new_status,
                        now,
                        cur_tick,
                        eff_reason,
                        json.dumps(ev_blob, sort_keys=True, default=str),
                        rec.intent_id,
                    ),
                )
                updated_row = conn.execute(
                    "SELECT * FROM intent_journal WHERE intent_id = ?",
                    (rec.intent_id,),
                ).fetchone()
                conn.execute("COMMIT")
                assert updated_row is not None
                updated = self._row_to_record(updated_row)
                return ReconcileResult(
                    intent_id=updated.intent_id,
                    kind=updated.kind,
                    status=updated.status,
                    can_auto_retry=(updated.status == IntentStatus.NOT_APPLIED.value),
                    ready=True,
                    current_tick=cur_tick,
                    min_reconcile_tick=min_tick,
                    ticks_remaining=0,
                    reason=eff_reason,
                    record=updated,
                )
            except BaseException:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise
            finally:
                conn.close()


def dispatch_non_idempotent_intent(
    kernel: ActuatorKernel,
    journal: IntentJournal,
    *,
    intent_id: str,
    kind: str | IntentKind,
    dispatch_tick: int,
    expected_epoch: int,
    dispatch_fn: Callable[[FencedLease], Any],
    priority: Priority | int | str = Priority.P2,
    expected_geometry_epoch: int | None = None,
    payload: Mapping[str, Any] | None = None,
    pre_state: Mapping[str, Any] | None = None,
    owner_role: str = "runner",
) -> tuple[IntentRecord, Any]:
    """Durably log PENDING intent BEFORE OS click, then dispatch inside fenced flock.

    Prevents duplicate dispatch if intent_id is already PENDING/APPLIED/UNKNOWN.
    Only permits execution if intent_id is brand-new (or explicitly NOT_APPLIED).
    """
    existing = journal.get(intent_id)
    if existing is not None:
        if existing.status != IntentStatus.NOT_APPLIED.value:
            raise ActuatorError(
                f"Refusing duplicate non-idempotent dispatch for intent_id={intent_id!r} "
                f"(current status={existing.status})"
            )

    rec = journal.record_pre_dispatch(
        intent_id=intent_id,
        kind=kind,
        dispatch_tick=dispatch_tick,
        fencing_epoch=expected_epoch,
        payload=payload,
        pre_state=pre_state,
        allow_retry_not_applied=True,
    )

    def _wrapped(lease: FencedLease) -> Any:
        journal.mark_dispatched_to_os(intent_id)
        return dispatch_fn(lease)

    result = kernel.dispatch_fenced(
        _wrapped,
        expected_epoch=expected_epoch,
        priority=priority,
        expected_geometry_epoch=expected_geometry_epoch,
        owner_role=owner_role,
    )
    return journal.get(intent_id) or rec, result


def parse_sse_tick_lines(lines: Iterable[str]) -> Iterator[dict[str, Any]]:
    """Parse SSE event stream frames into JSON event dicts (handles `event:` + `data:` lines)."""
    event_name = ""
    data_lines: list[str] = []
    for raw in lines:
        line = raw.rstrip("\r\n")
        if line == "":
            if data_lines:
                blob = "\n".join(data_lines).strip()
                data_lines = []
                ev = event_name
                event_name = ""
                if not blob:
                    continue
                try:
                    parsed = json.loads(blob)
                except ValueError:
                    continue
                if isinstance(parsed, dict):
                    if ev and "event" not in parsed:
                        parsed = {**parsed, "event": ev}
                    yield parsed
                elif isinstance(parsed, int):
                    yield {"event": ev or "tick", "tick": parsed}
            else:
                event_name = ""
            continue
        if line.startswith(":"):
            continue
        if line.startswith("event:"):
            event_name = line[6:].strip()
        elif line.startswith("data:"):
            data_lines.append(line[5:].lstrip())
    if data_lines:
        blob = "\n".join(data_lines).strip()
        try:
            parsed = json.loads(blob)
            if isinstance(parsed, dict):
                if event_name and "event" not in parsed:
                    parsed = {**parsed, "event": event_name}
                yield parsed
            elif isinstance(parsed, int):
                yield {"event": event_name or "tick", "tick": parsed}
        except ValueError:
            pass


def _extract_tick_int(obj: Any) -> int | None:
    if isinstance(obj, bool):
        return None
    if isinstance(obj, int):
        return obj
    if isinstance(obj, Mapping):
        t = obj.get("tick")
        if isinstance(t, int) and not isinstance(t, bool):
            return t
        player = obj.get("player")
        if isinstance(player, Mapping):
            t2 = player.get("tick")
            if isinstance(t2, int) and not isinstance(t2, bool):
                return t2
    return None


class GameTickClock:
    """Layer 1 SSE `GameTick` stream consumer with 900 ms HTTP poll freeze fallback."""

    def __init__(
        self,
        *,
        http_poll_fn: Callable[[], Mapping[str, Any]] | None = None,
        sse_stream_fn: Callable[[], Iterator[Mapping[str, Any]]] | None = None,
        freeze_timeout_ms: float = DEFAULT_SSE_FREEZE_MS,
        clock: Callable[[], float] = time.monotonic,
        sleeper: Callable[[float], None] = time.sleep,
    ) -> None:
        self.http_poll_fn = http_poll_fn
        self.sse_stream_fn = sse_stream_fn
        self.freeze_timeout_ms = max(50.0, float(freeze_timeout_ms))
        self.clock = clock
        self.sleeper = sleeper

        self._sse_iter: Iterator[Mapping[str, Any]] | None = None
        self.last_tick: int | None = None
        self.last_tick_ts: float | None = None
        self.last_sse_ts: float | None = None
        self.last_event: dict[str, Any] | None = None
        self.freeze_fallback_active: bool = False
        self.sse_ticks: int = 0
        self.fallback_polls: int = 0

    def observe_sse_event(self, event: Mapping[str, Any], *, now: float | None = None) -> int | None:
        ts = float(self.clock() if now is None else now)
        tick = _extract_tick_int(event)
        if tick is None:
            return self.last_tick
        self.last_sse_ts = ts
        if self.last_tick is None or tick > self.last_tick:
            self.last_tick = tick
            self.last_tick_ts = ts
            self.last_event = dict(event)
            self.sse_ticks += 1
            self.freeze_fallback_active = False
        return self.last_tick

    def observe_http_snapshot(self, snap: Mapping[str, Any], *, now: float | None = None) -> int | None:
        ts = float(self.clock() if now is None else now)
        tick = _extract_tick_int(snap)
        if tick is None:
            return self.last_tick
        if self.last_tick is None or tick > self.last_tick:
            self.last_tick = tick
            self.last_tick_ts = ts
            self.last_event = dict(snap)
        return self.last_tick

    def is_sse_frozen(self, *, now: float | None = None) -> bool:
        ts = float(self.clock() if now is None else now)
        ref = self.last_tick_ts if self.last_tick_ts is not None else self.last_sse_ts
        if ref is None:
            return False
        return ((ts - ref) * 1000.0) >= self.freeze_timeout_ms

    def _next_sse_event(self) -> tuple[Mapping[str, Any] | None, bool]:
        """Attempt one non-blocking / bounded read from SSE iterator. Returns (event, stream_failed)."""
        if self.sse_stream_fn is None:
            return None, True
        if self._sse_iter is None:
            try:
                self._sse_iter = iter(self.sse_stream_fn())
            except Exception:
                self._sse_iter = None
                return None, True
        try:
            ev = next(self._sse_iter)
            return ev, False
        except StopIteration:
            self._sse_iter = None
            return None, True
        except Exception:
            self._sse_iter = None
            return None, True

    def poll_tick(self, *, now: float | None = None) -> int | None:
        """Advance clock from SSE; if SSE fails or stalls >= 900 ms, fall back to HTTP poll."""
        ts = float(self.clock() if now is None else now)
        ev, failed = self._next_sse_event()
        if not failed and isinstance(ev, Mapping):
            self.observe_sse_event(ev, now=ts)
            if not self.is_sse_frozen(now=ts):
                return self.last_tick

        need_fallback = failed or self.is_sse_frozen(now=ts) or (ev is None)
        if need_fallback and self.http_poll_fn is not None:
            self.freeze_fallback_active = True
            self.fallback_polls += 1
            snap = self.http_poll_fn()
            if isinstance(snap, Mapping):
                self.observe_http_snapshot(snap, now=float(self.clock() if now is None else now))
        return self.last_tick

    def wait_next_tick(self, *, max_wait_s: float = 1.2, poll_step_s: float = 0.025) -> int | None:
        """Wait until server tick advances past `last_tick`, with 900 ms SSE freeze fallback."""
        start_tick = self.last_tick
        deadline = self.clock() + max(0.05, float(max_wait_s))
        if self.last_sse_ts is None and self.last_tick_ts is None:
            self.last_sse_ts = self.clock()
        while True:
            tick = self.poll_tick()
            if tick is not None and (start_tick is None or tick > start_tick):
                return tick
            if self.clock() >= deadline:
                return self.last_tick
            self.sleeper(min(poll_step_s, max(0.0, deadline - self.clock())))

    @staticmethod
    def open_http_sse_stream(
        port: int,
        token: str,
        *,
        endpoint: str = "/v1/events",
        timeout_s: float = 0.9,
    ) -> Iterator[dict[str, Any]]:
        """Loopback-only stdlib SSE reader for RuneLiteRpcPlugin (never exposes token)."""
        conn = http.client.HTTPConnection("127.0.0.1", int(port), timeout=float(timeout_s))
        try:
            conn.request(
                "GET",
                endpoint,
                headers={
                    "Authorization": f"Bearer {token}",
                    "Accept": "text/event-stream",
                    "Cache-Control": "no-cache",
                },
            )
            resp = conn.getresponse()
            if resp.status != 200:
                raise ValueError(f"SSE HTTP {resp.status} on {endpoint}")

            def _line_iter() -> Iterator[str]:
                while True:
                    raw = resp.readline()
                    if not raw:
                        break
                    yield raw.decode("utf-8", errors="replace")

            yield from parse_sse_tick_lines(_line_iter())
        finally:
            conn.close()


__all__ = [
    "ActuatorError",
    "ActuatorKernel",
    "DEFAULT_EPOCH_PATH",
    "DEFAULT_GE_SETTLE_TICKS",
    "DEFAULT_HEARTBEAT_TTL_S",
    "DEFAULT_JOURNAL_PATH",
    "DEFAULT_LOCK_PATH",
    "DEFAULT_MIN_RECONCILE_TICKS",
    "DEFAULT_SSE_FREEZE_MS",
    "EPOCH_SCHEMA_VERSION",
    "EpochState",
    "FailoverError",
    "FailoverResult",
    "FencedLease",
    "GameTickClock",
    "GeometryEpochMismatchError",
    "IntentJournal",
    "IntentKind",
    "IntentRecord",
    "IntentStatus",
    "P0BundleResult",
    "Priority",
    "PriorityPreemptionError",
    "ReconcileResult",
    "StaleEpochError",
    "VALID_INTENT_KINDS",
    "VALID_INTENT_STATUSES",
    "default_is_pid_alive",
    "default_kill_pid",
    "dispatch_non_idempotent_intent",
    "normalize_priority",
    "parse_sse_tick_lines",
    "read_epoch_state",
    "resolve_epoch_path",
    "resolve_lock_path",
]
