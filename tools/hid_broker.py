#!/usr/bin/env python3
"""Charter v6.11 Singleton Single-Writer HID Broker & Control Plane (`osrs_control.sqlite`).

Consolidates ALL control-plane mutations into ONE SQLite WAL file (`osrs_control.sqlite`)
owned by ONE singleton `hid_broker` daemon (persistent-dir `flock` + Unix domain socket):
  - Priority tiers: Tier B (emergency retreat/teleport) > Tier A (eat/drink/prayer) >
    Reaper > Runner.
  - Per-action boot-scoped monotonic survival leases (`time.monotonic_ns()` + `boot_id`),
    Tier A incrementing `ui_generation` without cancelling combat jobs, Tier B atomically
    bumping `fencing_epoch` and marking active older-epoch jobs `ABORTED_EPOCH_JUMP`.
  - Write-ahead session-scoped `A->B->C` prayer settle fence (`in_flight_prayer` kept on
    timeout/kill; cleared immediately only on pre-dispatch spawn error).
  - Dirty-gate single-claim chained `bank_ge` reconciliation latch (`bank_ge_dirty_job_id`)
    with broker-verified CAS `reconcile_ack`.
  - Crash-safe startup recovery (live PGID member reaping, atomic `broker_pgid` +
    `failover_pending` persistence before spawning any recovery child, loop-watermark
    `/health` endpoint).

Python 3.12+ standard library only.
"""
from __future__ import annotations

import dataclasses
import fcntl
import json
import os
import signal
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Dict, Mapping, Optional, Tuple

DEFAULT_RUN_DIR = Path(
    os.environ.get(
        "OSRS_RUN_DIR",
        str(Path.home() / "Developer/_machine-runs/osrs-pi-player"),
    )
)
DEFAULT_CONTROL_DB = DEFAULT_RUN_DIR / "osrs_control.sqlite"
DEFAULT_LOCK_PATH = DEFAULT_RUN_DIR / "hid_broker.lock"
DEFAULT_SOCK_PATH = DEFAULT_RUN_DIR / "hid_broker.sock"

TIER_B_PRIORITY = 0
TIER_A_PRIORITY = 1
REAPER_PRIORITY = 2
RUNNER_PRIORITY = 3

NON_COMPLETED_BANK_GE_TERMINALS = frozenset({
    "FAILED",
    "CANCELLED",
    "ABORTED_EPOCH_JUMP",
    "ABORTED_UI_PREEMPT",
    "INTERRUPTED_MODAL",
    "RECONCILE_REQUIRED",
})


def _get_boot_id() -> str:
    """Return a stable OS boot identifier (macOS kern.boottime or Linux boot_id)."""
    env_bid = os.environ.get("OSRS_BOOT_ID")
    if env_bid:
        return env_bid
    try:
        out = subprocess.check_output(
            ["sysctl", "-n", "kern.boottime"],
            text=True,
            timeout=1.5,
            stderr=subprocess.DEVNULL,
        ).strip()
        if out:
            return out
    except Exception:
        pass
    try:
        p = Path("/proc/sys/kernel/random/boot_id")
        if p.is_file():
            return p.read_text(encoding="utf-8").strip()
    except Exception:
        pass
    return f"fallback-{os.getuid()}"


def _mono_ms() -> int:
    return time.monotonic_ns() // 1_000_000


class HidBrokerError(RuntimeError):
    """Base error for HID broker invariants."""


class FencedRejectError(HidBrokerError):
    """Raised when an HID emit or mutation fails epoch/ui_gen/lease/token fencing."""


class DirtyBankGeError(HidBrokerError):
    """Raised when a fresh bank_ge job is blocked by an unreconciled dirty latch."""


class ControlPlaneStore:
    """Single-writer SQLite WAL control-plane state machine (`osrs_control.sqlite`)."""

    def __init__(
        self,
        db_path: str | Path = DEFAULT_CONTROL_DB,
        *,
        boot_id: Optional[str] = None,
        mono_clock_ms: Callable[[], int] = _mono_ms,
    ) -> None:
        self.db_path = Path(db_path)
        if str(self.db_path) != ":memory:":
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.boot_id = boot_id or _get_boot_id()
        self._mono_ms = mono_clock_ms
        self._lock = threading.RLock()
        self._mem_conn: Optional[sqlite3.Connection] = None
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        if str(self.db_path) == ":memory:":
            if self._mem_conn is None:
                c = sqlite3.connect(":memory:", isolation_level=None, check_same_thread=False)
                c.row_factory = sqlite3.Row
                self._mem_conn = c
            return self._mem_conn
        c = sqlite3.connect(str(self.db_path), timeout=5.0, isolation_level=None, check_same_thread=False)
        c.row_factory = sqlite3.Row
        c.execute("PRAGMA journal_mode=WAL")
        c.execute("PRAGMA synchronous=FULL")
        c.execute("PRAGMA busy_timeout=150")
        return c

    def _close_if_file(self, conn: sqlite3.Connection) -> None:
        if str(self.db_path) != ":memory:":
            conn.close()

    def _init_schema(self) -> None:
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute("CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS survival_lease (
                        id INTEGER PRIMARY KEY CHECK (id = 1),
                        holder_id TEXT NOT NULL,
                        tier TEXT NOT NULL,
                        lease_token TEXT NOT NULL,
                        holder_pid INTEGER NOT NULL,
                        holder_start_ts TEXT NOT NULL,
                        boot_id TEXT NOT NULL,
                        acquired_mono_ms INTEGER NOT NULL,
                        expires_mono_ms INTEGER NOT NULL,
                        ceiling_mono_ms INTEGER NOT NULL
                    )
                    """
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS prayer_fence (
                        id INTEGER PRIMARY KEY CHECK (id = 1),
                        session_id TEXT NOT NULL,
                        boot_id TEXT NOT NULL,
                        desired_prayer TEXT NOT NULL,
                        in_flight_prayer TEXT,
                        click_tick INTEGER NOT NULL,
                        settle_until_tick INTEGER NOT NULL,
                        settle_until_mono_ms INTEGER NOT NULL
                    )
                    """
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS job_tokens (
                        job_id TEXT PRIMARY KEY,
                        kind TEXT NOT NULL,
                        fencing_epoch INTEGER NOT NULL,
                        job_fence_token TEXT NOT NULL,
                        status TEXT NOT NULL,
                        resume_from_job_id TEXT UNIQUE,
                        root_baseline_json TEXT,
                        terminal_tick INTEGER,
                        terminal_session_id TEXT,
                        terminal_mono_ms INTEGER
                    )
                    """
                )
                defaults = {
                    "fencing_epoch": "1",
                    "ui_generation": "1",
                    "failover_pause": "0",
                    "failover_pending": "0",
                    "failover_escalated": "0",
                    "failover_boot_id": "",
                    "broker_pgid": "0",
                    "broker_start_ts": "",
                    "broker_boot_id": "",
                    "pending_kill_pid": "0",
                    "pending_kill_start_ts": "",
                    "pending_kill_boot_id": "",
                    "bank_ge_dirty_job_id": "",
                }
                for k, v in defaults.items():
                    conn.execute("INSERT OR IGNORE INTO meta(key, value) VALUES (?, ?)", (k, v))
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
            finally:
                self._close_if_file(conn)

    def _get_meta(self, conn: sqlite3.Connection, key: str, default: str = "") -> str:
        row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return str(row["value"]) if row is not None else default

    def _set_meta(self, conn: sqlite3.Connection, key: str, value: Any) -> None:
        conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)", (key, str(value)))

    def get_state(self) -> Dict[str, Any]:
        with self._lock:
            conn = self._connect()
            try:
                meta = {r["key"]: r["value"] for r in conn.execute("SELECT key, value FROM meta").fetchall()}
                lease = conn.execute("SELECT * FROM survival_lease WHERE id = 1").fetchone()
                pf = conn.execute("SELECT * FROM prayer_fence WHERE id = 1").fetchone()
                return {
                    "fencing_epoch": int(meta.get("fencing_epoch", "1")),
                    "ui_generation": int(meta.get("ui_generation", "1")),
                    "failover_pause": meta.get("failover_pause") == "1",
                    "failover_pending": meta.get("failover_pending") == "1",
                    "failover_escalated": meta.get("failover_escalated") == "1",
                    "bank_ge_dirty_job_id": meta.get("bank_ge_dirty_job_id") or None,
                    "survival_lease": dict(lease) if lease is not None else None,
                    "prayer_fence": dict(pf) if pf is not None else None,
                    "boot_id": self.boot_id,
                }
            finally:
                self._close_if_file(conn)

    # ------------------------------------------------------------------
    # Survival Lease (Tier A vs Tier B) & Fencing
    # ------------------------------------------------------------------
    def acquire_survival_lease(
        self,
        *,
        tier: str,
        holder_id: str = "combat_guard",
        holder_pid: Optional[int] = None,
        holder_start_ts: str = "live",
        ttl_ms: Optional[int] = None,
        ceiling_ms: Optional[int] = None,
    ) -> Dict[str, Any]:
        tier_u = tier.strip().upper()
        if tier_u not in ("TIER_A", "TIER_B"):
            raise ValueError(f"Unsupported survival tier: {tier!r}")
        now = self._mono_ms()
        eff_ttl = int(ttl_ms if ttl_ms is not None else (2500 if tier_u == "TIER_A" else 3000))
        eff_ceil = int(ceiling_ms if ceiling_ms is not None else (5000 if tier_u == "TIER_A" else 12000))
        pid = int(holder_pid if holder_pid is not None else os.getpid())
        token = f"lease_{tier_u.lower()}_{uuid.uuid4().hex[:12]}"

        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                existing = conn.execute("SELECT * FROM survival_lease WHERE id = 1").fetchone()
                if existing is not None:
                    same_holder = existing["holder_id"] == holder_id
                    if not same_holder:
                        conn.execute("ROLLBACK")
                        raise FencedRejectError(f"Survival lease already held by {existing['holder_id']!r}")
                    if existing["tier"] == "TIER_B" and tier_u == "TIER_A":
                        conn.execute("ROLLBACK")
                        raise FencedRejectError("Tier A cannot preempt active Tier B lease")
                epoch = int(self._get_meta(conn, "fencing_epoch", "1"))
                ui_gen = int(self._get_meta(conn, "ui_generation", "1"))
                aborted_jobs: list[str] = []
                if tier_u == "TIER_A":
                    ui_gen += 1
                    self._set_meta(conn, "ui_generation", ui_gen)
                    # Tier A UI preemption terminates active bank_ge jobs with ABORTED_UI_PREEMPT & latches dirty gate
                    rows = conn.execute(
                        "SELECT job_id, root_baseline_json FROM job_tokens WHERE kind = 'bank_ge' AND status IN ('PENDING','RUNNING')"
                    ).fetchall()
                    for r in rows:
                        conn.execute(
                            "UPDATE job_tokens SET status = 'ABORTED_UI_PREEMPT', terminal_mono_ms = ? WHERE job_id = ? AND status IN ('PENDING','RUNNING')",
                            (now, r["job_id"]),
                        )
                        if r["root_baseline_json"]:
                            self._set_meta(conn, "bank_ge_dirty_job_id", r["job_id"])
                        aborted_jobs.append(r["job_id"])
                else:
                    epoch += 1
                    ui_gen += 1
                    self._set_meta(conn, "fencing_epoch", epoch)
                    self._set_meta(conn, "ui_generation", ui_gen)
                    rows = conn.execute(
                        "SELECT job_id, kind, root_baseline_json FROM job_tokens WHERE status IN ('PENDING','RUNNING') AND fencing_epoch < ?",
                        (epoch,),
                    ).fetchall()
                    for r in rows:
                        conn.execute(
                            "UPDATE job_tokens SET status = 'ABORTED_EPOCH_JUMP', terminal_mono_ms = ? WHERE job_id = ? AND status IN ('PENDING','RUNNING')",
                            (now, r["job_id"]),
                        )
                        if r["kind"] == "bank_ge" and r["root_baseline_json"]:
                            self._set_meta(conn, "bank_ge_dirty_job_id", r["job_id"])
                        aborted_jobs.append(r["job_id"])

                conn.execute(
                    """
                    INSERT OR REPLACE INTO survival_lease
                    (id, holder_id, tier, lease_token, holder_pid, holder_start_ts, boot_id, acquired_mono_ms, expires_mono_ms, ceiling_mono_ms)
                    VALUES (1, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (holder_id, tier_u, token, pid, holder_start_ts, self.boot_id, now, now + eff_ttl, now + eff_ceil),
                )
                conn.execute("COMMIT")
                return {
                    "ok": True,
                    "tier": tier_u,
                    "lease_token": token,
                    "fencing_epoch": epoch,
                    "ui_generation": ui_gen,
                    "expires_mono_ms": now + eff_ttl,
                    "aborted_jobs": aborted_jobs,
                }
            except Exception:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.OperationalError:
                    pass
                raise
            finally:
                self._close_if_file(conn)

    def release_survival_lease(self, lease_token: str) -> bool:
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                cur = conn.execute("DELETE FROM survival_lease WHERE id = 1 AND lease_token = ?", (lease_token,))
                conn.execute("COMMIT")
                return cur.rowcount > 0
            except Exception:
                conn.execute("ROLLBACK")
                raise
            finally:
                self._close_if_file(conn)

    def validate_runner_emit(
        self,
        *,
        caller_epoch: int,
        caller_ui_gen: int,
        job_id: Optional[str] = None,
        job_fence_token: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Enforce Charter v6.11 fail-closed HID gate check for runner emissions (no ui_gen bypass)."""
        if caller_ui_gen is None:
            raise FencedRejectError("caller_ui_gen is mandatory for runner HID emission")
        with self._lock:
            conn = self._connect()
            try:
                if self._get_meta(conn, "failover_pause", "0") == "1":
                    raise FencedRejectError("HID gate paused for failover recovery")
                lease = conn.execute("SELECT * FROM survival_lease WHERE id = 1").fetchone()
                if lease is not None:
                    raise FencedRejectError(f"HID gate fail-closed: survival lease active ({lease['tier']})")
                cur_epoch = int(self._get_meta(conn, "fencing_epoch", "1"))
                cur_ui = int(self._get_meta(conn, "ui_generation", "1"))
                if int(caller_epoch) != cur_epoch:
                    raise FencedRejectError(f"Stale fencing_epoch: caller={caller_epoch} != current={cur_epoch}")
                if int(caller_ui_gen) != cur_ui:
                    raise FencedRejectError(f"Stale ui_generation: caller={caller_ui_gen} != current={cur_ui}")
                if job_id is not None:
                    row = conn.execute("SELECT status, job_fence_token FROM job_tokens WHERE job_id = ?", (job_id,)).fetchone()
                    if row is None or row["status"] not in ("PENDING", "RUNNING"):
                        raise FencedRejectError(f"Job {job_id!r} is not active")
                    if job_fence_token is not None and row["job_fence_token"] != job_fence_token:
                        raise FencedRejectError(f"Revoked job_fence_token for {job_id!r}")
                return {"ok": True, "fencing_epoch": cur_epoch, "ui_generation": cur_ui}
            finally:
                self._close_if_file(conn)

    # ------------------------------------------------------------------
    # Write-Ahead Ambiguity-Safe A->B->C Prayer Fence
    # ------------------------------------------------------------------
    def can_click_prayer(
        self,
        *,
        desired_prayer: str,
        active_prayers: Sequence[str] | set[str],
        current_tick: int,
        session_id: str,
        stale_ms: float = 0.0,
    ) -> Tuple[bool, str]:
        """Check whether clicking `desired_prayer` is safe against write-ahead prayer_fence."""
        desired_u = desired_prayer.strip().upper()
        active_set = {str(p).strip().upper() for p in active_prayers}
        if stale_ms >= 500.0:
            return False, "stale_rpc_telemetry"
        now = self._mono_ms()
        with self._lock:
            conn = self._connect()
            try:
                pf = conn.execute("SELECT * FROM prayer_fence WHERE id = 1").fetchone()
                if pf is not None and pf["in_flight_prayer"]:
                    same_scope = (pf["session_id"] == session_id and pf["boot_id"] == self.boot_id)
                    in_flight = str(pf["in_flight_prayer"]).upper()
                    settled = (
                        not same_scope
                        or (in_flight in active_set)
                        or (current_tick >= int(pf["settle_until_tick"]))
                        or (now >= int(pf["settle_until_mono_ms"]))
                    )
                    if not settled:
                        return False, f"waiting_settle:{in_flight}"
                    # Clear settled in-flight fence cleanly
                    conn.execute("BEGIN IMMEDIATE")
                    conn.execute("UPDATE prayer_fence SET in_flight_prayer = NULL WHERE id = 1")
                    conn.execute("COMMIT")
                if desired_u in active_set:
                    return False, "already_active"
                return True, "click_required"
            finally:
                self._close_if_file(conn)

    def record_prayer_click_intent(
        self,
        *,
        desired_prayer: str,
        current_tick: int,
        session_id: str,
        settle_ticks: int = 3,
        settle_ms: int = 2000,
    ) -> None:
        """Persist write-ahead prayer_fence BEFORE dispatching HID click."""
        desired_u = desired_prayer.strip().upper()
        now = self._mono_ms()
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(
                    """
                    INSERT OR REPLACE INTO prayer_fence
                    (id, session_id, boot_id, desired_prayer, in_flight_prayer, click_tick, settle_until_tick, settle_until_mono_ms)
                    VALUES (1, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        session_id,
                        self.boot_id,
                        desired_u,
                        desired_u,
                        int(current_tick),
                        int(current_tick) + int(settle_ticks),
                        now + int(settle_ms),
                    ),
                )
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
            finally:
                self._close_if_file(conn)

    def clear_prayer_intent_on_spawn_failure(self) -> None:
        """ONLY call when cua-driver failed BEFORE dispatch (never on timeout/kill!)."""
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute("UPDATE prayer_fence SET in_flight_prayer = NULL WHERE id = 1")
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
            finally:
                self._close_if_file(conn)

    # ------------------------------------------------------------------
    # Dirty-Gate bank_ge Latch & Broker-Verified CAS reconcile_ack
    # ------------------------------------------------------------------
    def register_job_token(
        self,
        *,
        job_id: str,
        kind: str,
        fencing_epoch: int,
        resume_from_job_id: Optional[str] = None,
        root_baseline: Optional[Mapping[str, Any]] = None,
    ) -> str:
        token = f"jtok_{uuid.uuid4().hex[:12]}"
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                inherited_baseline_json: Optional[str] = (
                    json.dumps(dict(root_baseline), sort_keys=True) if root_baseline is not None else None
                )
                if kind == "bank_ge":
                    active = conn.execute(
                        "SELECT job_id FROM job_tokens WHERE kind = 'bank_ge' AND status IN ('PENDING','RUNNING','REAPING')"
                    ).fetchone()
                    if active is not None:
                        conn.execute("ROLLBACK")
                        raise DirtyBankGeError(f"Another bank_ge job is non-terminal: {active['job_id']}")
                    dirty = self._get_meta(conn, "bank_ge_dirty_job_id", "")
                    if dirty:
                        if resume_from_job_id != dirty:
                            conn.execute("ROLLBACK")
                            raise DirtyBankGeError(
                                f"Fresh bank_ge blocked by dirty latch {dirty!r}; pass resume_from_job_id={dirty!r} or reconcile_ack"
                            )
                        parent = conn.execute(
                            "SELECT root_baseline_json FROM job_tokens WHERE job_id = ?", (dirty,)
                        ).fetchone()
                        if parent is not None and parent["root_baseline_json"]:
                            inherited_baseline_json = parent["root_baseline_json"]
                conn.execute(
                    """
                    INSERT INTO job_tokens
                    (job_id, kind, fencing_epoch, job_fence_token, status, resume_from_job_id, root_baseline_json)
                    VALUES (?, ?, ?, ?, 'RUNNING', ?, ?)
                    """,
                    (job_id, kind, int(fencing_epoch), token, resume_from_job_id, inherited_baseline_json),
                )
                conn.execute("COMMIT")
                return token
            except Exception:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.OperationalError:
                    pass
                raise
            finally:
                self._close_if_file(conn)

    def commit_job_terminal(
        self,
        *,
        job_id: str,
        job_fence_token: str,
        new_status: str,
        terminal_tick: Optional[int] = None,
        terminal_session_id: Optional[str] = None,
    ) -> str:
        """Strictly absorbing, token-checked single-DB terminal CAS."""
        now = self._mono_ms()
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute("SELECT * FROM job_tokens WHERE job_id = ?", (job_id,)).fetchone()
                if row is None:
                    conn.execute("ROLLBACK")
                    raise KeyError(f"Unknown job_id: {job_id!r}")
                if row["status"] not in ("PENDING", "RUNNING"):
                    conn.execute("COMMIT")
                    return str(row["status"])  # Strictly absorbing!
                cur_epoch = int(self._get_meta(conn, "fencing_epoch", "1"))
                if row["job_fence_token"] != job_fence_token:
                    conn.execute("COMMIT")
                    return str(row["status"])  # Revoked worker cannot commit COMPLETED!
                eff_status = new_status
                if new_status == "COMPLETED" and cur_epoch > int(row["fencing_epoch"]):
                    eff_status = "ABORTED_EPOCH_JUMP"
                conn.execute(
                    """
                    UPDATE job_tokens
                    SET status = ?, terminal_tick = ?, terminal_session_id = ?, terminal_mono_ms = ?
                    WHERE job_id = ? AND status IN ('PENDING','RUNNING') AND job_fence_token = ?
                    """,
                    (eff_status, terminal_tick, terminal_session_id, now, job_id, job_fence_token),
                )
                if row["kind"] == "bank_ge":
                    if eff_status == "COMPLETED":
                        self._set_meta(conn, "bank_ge_dirty_job_id", "")
                    elif eff_status in NON_COMPLETED_BANK_GE_TERMINALS and row["root_baseline_json"]:
                        self._set_meta(conn, "bank_ge_dirty_job_id", job_id)
                conn.execute("COMMIT")
                return eff_status
            except Exception:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.OperationalError:
                    pass
                raise
            finally:
                self._close_if_file(conn)

    def reconcile_ack(
        self,
        *,
        job_id: str,
        live_session_id: str,
        live_tick: int,
        stale_ms: float = 0.0,
    ) -> bool:
        """Broker-verified CAS clearing of bank_ge_dirty_job_id."""
        if stale_ms >= 500.0:
            raise FencedRejectError("reconcile_ack requires fresh live RPC snapshot (stale_ms < 500)")
        now = self._mono_ms()
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                dirty = self._get_meta(conn, "bank_ge_dirty_job_id", "")
                if dirty != job_id:
                    conn.execute("ROLLBACK")
                    return False
                active = conn.execute(
                    "SELECT job_id FROM job_tokens WHERE kind = 'bank_ge' AND status IN ('PENDING','RUNNING','REAPING')"
                ).fetchone()
                if active is not None:
                    conn.execute("ROLLBACK")
                    raise DirtyBankGeError(f"Cannot reconcile_ack while {active['job_id']} is active")
                row = conn.execute("SELECT * FROM job_tokens WHERE job_id = ?", (job_id,)).fetchone()
                if row is None:
                    conn.execute("ROLLBACK")
                    return False
                term_sess = row["terminal_session_id"]
                term_tick = row["terminal_tick"]
                term_mono = int(row["terminal_mono_ms"] or 0)
                settled = (
                    (term_sess is not None and term_sess != live_session_id)
                    or (term_tick is not None and int(live_tick) >= int(term_tick) + 3)
                    or (term_tick is None and now >= term_mono + 2000)
                )
                if not settled:
                    conn.execute("ROLLBACK")
                    raise FencedRejectError("reconcile_ack rejected: < 3 ticks settled since dirty terminal")
                self._set_meta(conn, "bank_ge_dirty_job_id", "")
                conn.execute("COMMIT")
                return True
            except Exception:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.OperationalError:
                    pass
                raise
            finally:
                self._close_if_file(conn)

    # ------------------------------------------------------------------
    # Crash-Safe Startup Recovery (Charter v6.11 Strict Order)
    # ------------------------------------------------------------------
    def run_startup_recovery(
        self,
        *,
        broker_pgid: int,
        broker_start_ts: str,
        kill_fn: Optional[Callable[[int, str], None]] = None,
        failover_teleport_fn: Optional[Callable[[], bool]] = None,
    ) -> Dict[str, Any]:
        """Execute strict crash-loop-safe startup recovery transaction."""
        killed_pids: list[int] = []
        teleported = False
        escalated = False

        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                prior_boot = self._get_meta(conn, "broker_boot_id", "")
                prior_failover_boot = self._get_meta(conn, "failover_boot_id", "")
                # Persist NEW broker identity BEFORE spawning any recovery child!
                self._set_meta(conn, "broker_pgid", int(broker_pgid))
                self._set_meta(conn, "broker_start_ts", broker_start_ts)
                self._set_meta(conn, "broker_boot_id", self.boot_id)

                # Clear stale prior-boot flags (never signal PIDs or trigger teleport from a previous OS boot)
                if prior_failover_boot and prior_failover_boot != self.boot_id:
                    self._set_meta(conn, "failover_pending", "0")
                    self._set_meta(conn, "failover_escalated", "0")
                if self._get_meta(conn, "pending_kill_boot_id", "") != self.boot_id:
                    self._set_meta(conn, "pending_kill_pid", "0")
                    self._set_meta(conn, "pending_kill_start_ts", "")
                    self._set_meta(conn, "pending_kill_boot_id", "")

                epoch = int(self._get_meta(conn, "fencing_epoch", "1")) + 1
                self._set_meta(conn, "fencing_epoch", epoch)
                self._set_meta(conn, "failover_pause", "1")

                # Abort any active jobs from prior epoch inside the same transaction
                conn.execute(
                    "UPDATE job_tokens SET status = 'ABORTED_EPOCH_JUMP', terminal_mono_ms = ? WHERE status IN ('PENDING','RUNNING') AND fencing_epoch < ?",
                    (self._mono_ms(), epoch),
                )

                # Handle leftover survival lease atomically WITH failover_pending=1
                lease = conn.execute("SELECT * FROM survival_lease WHERE id = 1").fetchone()
                if lease is not None:
                    if lease["boot_id"] == self.boot_id:
                        self._set_meta(conn, "failover_pending", "1")
                        self._set_meta(conn, "failover_boot_id", self.boot_id)
                        self._set_meta(conn, "pending_kill_pid", int(lease["holder_pid"]))
                        self._set_meta(conn, "pending_kill_start_ts", str(lease["holder_start_ts"]))
                        self._set_meta(conn, "pending_kill_boot_id", self.boot_id)
                    conn.execute("DELETE FROM survival_lease WHERE id = 1")

                pk_pid = int(self._get_meta(conn, "pending_kill_pid", "0"))
                pk_start = self._get_meta(conn, "pending_kill_start_ts", "")
                need_failover = (
                    self._get_meta(conn, "failover_pending", "0") == "1"
                    and self._get_meta(conn, "failover_boot_id", "") == self.boot_id
                )
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
            finally:
                self._close_if_file(conn)

        if pk_pid > 0 and kill_fn is not None:
            kill_fn(pk_pid, pk_start)
            killed_pids.append(pk_pid)

        if need_failover and failover_teleport_fn is not None:
            teleported = bool(failover_teleport_fn())
            if not teleported:
                escalated = True

        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                self._set_meta(conn, "pending_kill_pid", "0")
                self._set_meta(conn, "pending_kill_start_ts", "")
                self._set_meta(conn, "failover_pending", "0")
                if escalated:
                    self._set_meta(conn, "failover_escalated", "1")
                    self._set_meta(conn, "failover_pause", "1")
                else:
                    self._set_meta(conn, "failover_escalated", "0")
                    self._set_meta(conn, "failover_pause", "0")
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
            finally:
                self._close_if_file(conn)

        return {
            "ok": True,
            "fencing_epoch": epoch,
            "prior_boot_same": prior_boot == self.boot_id,
            "killed_pids": killed_pids,
            "need_failover": need_failover,
            "teleported": teleported,
            "failover_escalated": escalated,
        }
