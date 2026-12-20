#!/usr/bin/env python3
"""Minimal ~18h/24h unpredictable OSRS session supervisor (#16 + 5-block renewal).

Enforces every 3/3 roundtable P0 invariant:
- Single lifetime flock (/tmp/osrs-session-supervisor.lock)
- Single atomic writer (tmp + fsync + os.replace) of schedule_state.json
- Zero-DB 5-block memoryless renewal (~18.0h/24h play, zero daily calendar)
- login_ts persisted ONLY on observed logged_in False -> True (never reset on restart/rotation;
  unknown login_ts while logged_in=True enters DRAINING immediately!)
- Hard 5h00m drain_by_ts cap (60m buffer before Jagex 6.0h forced logout)
- Safe Logout under /tmp/osrs-cua-input.lock after 8 consecutive safe advancing ticks
  (in_combat=False, tile.y < 6400, !bank.open, !dialogue.open, CHECKPOINT.md flushed)
  and logged_in=False confirmed x2 BEFORE writing ON_BREAK
- Hands-off #16 RESUMING: max 1 zero-keystroke Play/Welcome click attempt;
  any credential/MFA/CAPTCHA/unknown screen or resume_by_ts expiry -> WAITING_FOR_HUMAN
- Unexpected logout while ACTIVE NEVER enters RESUMING -> WAITING_FOR_HUMAN
- NEVER stops or touches combat_guard.py (runs 24/7 untouched)
"""

from __future__ import annotations

import argparse
from contextlib import nullcontext
from dataclasses import dataclass, field
from datetime import datetime, timezone
import fcntl
import hashlib
import inspect
import json
import math
import os
from pathlib import Path
import random
import re
import signal
import subprocess
import sys
import time
from typing import Any, Callable, Mapping

TOOLS_DIR = Path(__file__).resolve().parent
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import cua_backend  # noqa: E402
try:
    import actuator_kernel  # noqa: E402
except ImportError:  # pragma: no cover
    actuator_kernel = None  # type: ignore[assignment]
try:
    import combat_guard  # noqa: E402
except ImportError:  # pragma: no cover
    combat_guard = None  # type: ignore[assignment]

SCHEMA_VERSION = 1

STATE_ACTIVE = "ACTIVE"
STATE_DRAINING = "DRAINING"
STATE_ON_BREAK = "ON_BREAK"
STATE_RESUMING = "RESUMING"
STATE_RECOVERING = "RECOVERING"
STATE_WAITING_FOR_HUMAN = "WAITING_FOR_HUMAN"
VALID_STATES = frozenset({
    STATE_ACTIVE,
    STATE_DRAINING,
    STATE_ON_BREAK,
    STATE_RESUMING,
    STATE_RECOVERING,
    STATE_WAITING_FOR_HUMAN,
})

# Zero-DB 5-block organic renewal (~18.0h/24h, mean 3.60h x 5 = 18.0h play; 4x35m + 3.67h = 6.0h break)
PLAY_MIN_S = 2.8 * 3600.0        # 10,080s
PLAY_MAX_S = 4.4 * 3600.0        # 15,840s
SHORT_BREAK_MIN_S = 20.0 * 60.0  # 1,200s
SHORT_BREAK_MAX_S = 50.0 * 60.0  # 3,000s
LONG_BREAK_MIN_S = 2.8 * 3600.0  # 10,080s
LONG_BREAK_MAX_S = 4.53 * 3600.0 # 16,308s

HARD_DRAIN_AT_CAP_S = 4 * 3600.0 + 25 * 60.0  # 4h25m (15,900s)
HARD_DRAIN_BY_CAP_S = 5 * 3600.0              # 5h00m (18,000s; 60m buffer before 6.0h forced DC)
DRAIN_WINDOW_S = 30.0 * 60.0                  # 30m max drain
LOGOUT_WINDOW_S = 45.0                        # 45s max for single logout click + confirm
RESUME_WINDOW_S = 180.0                       # 180s max for single #16 reconnect
HEARTBEAT_INTERVAL_S = 30.0
SAFE_TICKS_REQUIRED = 8
COMBAT_LOGOUT_CLEAR_TICKS = 17                  # OSRS 10s combat-logout timer (>= 17 ticks clear)
DRAIN_ESCALATION_GRACE_S = 90.0                 # Bounded safe-logout window after P0 escape teleport
DRAIN_AGGRO_RADIUS = 7                          # Non-aggro safe-tile hostile proximity floor
LOGOUT_CONFIRM_READS = 2
DUNGEON_Y_MIN = 6400
SPAWN_GRACE_S = 15.0
OMP_PGREP_PATTERN = "omp --config"
DEFAULT_OMP_STALL_S = 180.0
OMP_STALL_SUSPECT_S = 180.0
OMP_STALL_IDLE_LIMIT_S = 360.0
OMP_STALL_INFLIGHT_LIMIT_S = 600.0
GOAL_PAUSED_STALL_GRACE_S = 15.0
TERM_GRACE_DEFAULT_S = 60.0
KILL_GRACE_S = 15.0
INPUT_LOCK_FENCE_TIMEOUT_S = 2.0
SEEN_IDS_CAP = 250_000
MAX_VALID_EPOCH = 4_102_444_800
VALID_TERMINATION_PHASES = frozenset({"none", "grace", "term_due", "kill_due", "dead"})
VALID_PAUSE_STATUSES = frozenset({"paused", "unpaused", "unknown"})
DEFAULT_ACTIVE_LOGOUT_DEBOUNCE_S = 15.0         # Ignore <=15s world-hop logged_in=False blips
DEFAULT_MILESTONE_BREAK_WINDOW_S = 45.0 * 60.0  # 2,700s opportunistic break on clean chunk end
DEFAULT_RECOVERY_BACKOFF_S: tuple[float, ...] = (180.0, 300.0, 600.0, 900.0)  # 3m -> 5m -> 10m -> 15m
DEFAULT_RECOVERY_TRANSIENT_INITIAL_S = 20.0     # Brief settle before first retry on non-update DC
DEFAULT_RECOVERY_MAX_WINDOW_S = 45.0 * 60.0     # 45m cap (covers Wednesday OSRS system updates)
DEFAULT_RECOVERY_HOURLY_CAP = 3                 # Circuit breaker: >=3 recoveries/hr -> human gate
DEFAULT_RPC_DEAD_THRESHOLD_S = 60.0             # Sustained dead/hung RuneLite RPC while ACTIVE

HARD_HUMAN_GATE_REASONS = frozenset({
    "jagex_launcher_login_or_not_ready",
    "jagex_launcher_window_missing",
    "jagex_launcher_invalid_screenshot",
    "unknown_canvas_geometry",
})

DEFAULT_LOCK_PATH = Path("/tmp/osrs-session-supervisor.lock")
DEFAULT_STATE_PATH = Path.home() / "Developer/_machine-runs/osrs-pi-player/schedule_state.json"
DEFAULT_OMP_SESSIONS_DIR = Path.home() / "Developer/_machine-runs/osrs-pi-player/omp-sessions"
DEFAULT_CHECKPOINT_PATH = TOOLS_DIR.parent / "CHECKPOINT.md"

# Fixed-mode RuneLite canvas boxes (765x503)
DISCONNECT_OK_BOX = [310, 295, 145, 34]
PLAY_NOW_BOX = [330, 255, 100, 40]
CLICK_HERE_TO_PLAY_BOX = [310, 305, 145, 55]
LOGOUT_TAB_BOX = [627, 466, 33, 36]
LOGOUT_BUTTON_BOX = [576, 412, 136, 32]


def sample_play_duration_s(rng: random.Random | None = None) -> float:
    r = rng or random
    return float(r.uniform(PLAY_MIN_S, PLAY_MAX_S))


def sample_break_duration_s(block_index: int, rng: random.Random | None = None) -> float:
    r = rng or random
    if (int(block_index) % 5) == 4:
        return float(r.uniform(LONG_BREAK_MIN_S, LONG_BREAK_MAX_S))
    return float(r.uniform(SHORT_BREAK_MIN_S, SHORT_BREAK_MAX_S))


def _valid_epoch(v: Any) -> bool:
    """Overflow-safe epoch validator: rejects bool, NaN, Inf, <=0, and >4_102_444_800."""
    if isinstance(v, bool):
        return False
    if isinstance(v, int):
        return 0 < v <= MAX_VALID_EPOCH
    if isinstance(v, float):
        return math.isfinite(v) and 0.0 < v <= float(MAX_VALID_EPOCH)
    return False


def _init_termination_phase(state: Mapping[str, Any]) -> str:
    """Preserve active/terminal phases; otherwise dead iff no worker/uncertainty."""
    cur = state.get("termination_phase")
    if cur in ("grace", "term_due", "kill_due", "dead"):
        return str(cur)
    if (
        state.get("worker_pgid") is None
        and not state.get("spawn_pending")
        and not state.get("unverifiable_termination")
    ):
        return "dead"
    return "grace"


def _reset_session_fields(state: dict[str, Any]) -> None:
    """Reset per-session lifecycle fields (ONLY used by ON_BREAK commit and --ack --assume-fresh-login)."""
    state.update({
        "login_ts": None,
        "drain_at_ts": None,
        "drain_by_ts": None,
        "logout_by_ts": None,
        "hard_cap_latched": False,
        "fence_entered_ts": None,
        "drain_entered_ts": None,
        "termination_phase": "none",
        "term_due_ts": None,
        "kill_due_ts": None,
        "unverifiable_termination": False,
        "stall_suspect": False,
        "stale_trip_ts": None,
        "stale_trip_cursor": None,
        "goal_paused_since_ts": None,
        "pause_status": "unknown",
        "worker_pgid": None,
        "worker_start_ts": None,
        "spawn_pending": False,
    })


def _earliest_drain_deadline(state: Mapping[str, Any]) -> float | None:
    """Compute min(effective_drain_at, login_ts + HARD_DRAIN_AT_CAP_S) when login_ts is valid."""
    login_ts = state.get("login_ts")
    if not _valid_epoch(login_ts):
        return None
    login_f = float(login_ts)
    cap_at = login_f + HARD_DRAIN_AT_CAP_S
    drain_at = state.get("drain_at_ts")
    eff_drain_at = float(drain_at) if _valid_epoch(drain_at) else cap_at
    return min(eff_drain_at, cap_at)


def _fsync_dir(directory: Path) -> None:
    try:
        dir_fd = os.open(str(directory), os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    except OSError:
        pass


def write_json_atomic_dirsync(path: Path, data: Any) -> None:
    """Crash-safe atomic JSON write: tmp in target dir + flush + fsync(fd) + os.replace + fsync(dir)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp.{os.getpid()}.{time.time_ns()}")
    payload = json.dumps(data, indent=2, sort_keys=False, allow_nan=False) + "\n"
    try:
        with tmp.open("w", encoding="utf-8") as fh:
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
    _fsync_dir(path.parent)


def _copy_fsync_quarantine(src: Path, ts: float) -> Path | None:
    """Copy+fsync a corrupt file to quarantine WITHOUT unlinking src first."""
    if not src.is_file():
        return None
    stamp = int(ts) if _valid_epoch(ts) else int(time.time())
    dest = src.with_name(f"{src.name}.corrupt.{stamp}")
    if dest.exists():
        dest = src.with_name(f"{src.name}.corrupt.{stamp}.{time.time_ns() % 1_000_000}")
    try:
        raw = src.read_bytes()
        with dest.open("wb") as fh:
            fh.write(raw)
            fh.flush()
            os.fsync(fh.fileno())
        _fsync_dir(dest.parent)
        return dest
    except OSError:
        return None


def write_schedule_state_atomic(path: Path, data: dict[str, Any]) -> None:
    """Single-writer atomic persistence: tmp + flush + fsync + os.replace + fsync(dir)."""
    write_json_atomic_dirsync(path, data)


_SCHEDULE_TS_KEYS = (
    "heartbeat_ts",
    "drain_at_ts",
    "drain_by_ts",
    "logout_by_ts",
    "wake_ts",
    "resume_by_ts",
    "recovery_started_ts",
    "next_recovery_ts",
    "fence_entered_ts",
    "drain_entered_ts",
    "term_due_ts",
    "kill_due_ts",
    "worker_start_ts",
    "last_progress_ts",
    "goal_paused_since_ts",
    "stale_trip_ts",
)

_SIDECAR_RE = re.compile(r"^\.seen_ids_v(\d+)\.json$")


def _sidecar_path(state_dir: Path, version: int) -> Path:
    return state_dir / f".seen_ids_v{int(version)}.json"


def _list_sidecar_versions(state_dir: Path) -> list[tuple[int, Path]]:
    out: list[tuple[int, Path]] = []
    if not state_dir.is_dir():
        return out
    try:
        for p in state_dir.iterdir():
            if not p.is_file():
                continue
            m = _SIDECAR_RE.match(p.name)
            if m:
                out.append((int(m.group(1)), p))
    except OSError:
        pass
    out.sort(key=lambda item: item[0])
    return out


def load_seen_ids_sidecar(state_dir: Path, version: int) -> dict[str, Any] | None:
    """Load and validate committed immutable .seen_ids_v<version>.json sidecar."""
    if isinstance(version, bool) or not isinstance(version, int) or version < 1:
        return None
    p = _sidecar_path(state_dir, version)
    if not p.is_file():
        return None
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict):
        return None
    if raw.get("version") != version or isinstance(raw.get("version"), bool):
        return None
    rec_ids = raw.get("seen_record_ids")
    hdr_ids = raw.get("seen_header_session_ids")
    if not isinstance(rec_ids, list) or not isinstance(hdr_ids, list):
        return None
    if not all(isinstance(x, str) and x for x in rec_ids):
        return None
    if not all(isinstance(x, str) and x for x in hdr_ids):
        return None
    return {
        "version": version,
        "seen_record_ids": list(rec_ids),
        "seen_header_session_ids": list(hdr_ids),
    }


def _bad_finite_number(value: Any) -> bool:
    """True when a present number cannot be used in a deadline check (overflow-safe)."""
    if isinstance(value, bool):
        return True
    if value is None or not isinstance(value, (int, float)):
        return False
    if isinstance(value, int):
        return False
    return not math.isfinite(value)


def load_schedule_state(path: Path) -> dict[str, Any] | None:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict) or raw.get("state") not in VALID_STATES:
            return None
        for key in _SCHEDULE_TS_KEYS:
            if _bad_finite_number(raw.get(key)):
                return None
        for key in ("block_index", "block_idx"):
            if key in raw and raw.get(key) is not None and (
                isinstance(raw.get(key), bool) or _bad_finite_number(raw.get(key))
            ):
                return None
        for key in ("gate_generation", "worker_generation", "seen_ids_version", "committed_byte_offset", "committed_record_count"):
            if key in raw and raw.get(key) is not None:
                v = raw.get(key)
                if isinstance(v, bool) or not isinstance(v, int) or v < 0:
                    return None
        if "termination_phase" in raw and raw.get("termination_phase") is not None:
            if raw.get("termination_phase") not in VALID_TERMINATION_PHASES:
                return None
        if "pause_status" in raw and raw.get("pause_status") is not None:
            if raw.get("pause_status") not in VALID_PAUSE_STATUSES:
                return None
        if "consumed_ack_ids" in raw and raw.get("consumed_ack_ids") is not None:
            if not isinstance(raw.get("consumed_ack_ids"), list) or not all(isinstance(x, str) for x in raw["consumed_ack_ids"]):
                return None
        return raw
    except (OSError, ValueError, TypeError):
        return None


def _parse_record_ts(rec: Mapping[str, Any], fallback_ts: float) -> float:
    for key in ("ts", "timestamp", "time"):
        val = rec.get(key)
        if _valid_epoch(val):
            return float(val)
        if isinstance(val, str) and val.strip():
            s = val.strip()
            if s.endswith("Z"):
                s = s[:-1] + "+00:00"
            try:
                dt = datetime.fromisoformat(s)
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                ep = dt.timestamp()
                if _valid_epoch(ep):
                    return float(ep)
            except ValueError:
                pass
    return fallback_ts


def _classify_jsonl_record(rec: Mapping[str, Any]) -> tuple[str, bool | None]:
    """Classify one non-header JSONL record into (pause_status, in_flight_hint)."""
    explicit_ps = rec.get("pause_status")
    explicit_inflight = rec.get("in_flight") if isinstance(rec.get("in_flight"), bool) else None
    rtype = str(rec.get("type") or "")
    if rtype == "mode_change":
        data = rec.get("data") if isinstance(rec.get("data"), Mapping) else {}
        mode_val = str(rec.get("mode") or data.get("mode") or "").strip().lower()
        if mode_val == "goal_paused":
            return "paused", False
        if mode_val:
            return "unpaused", explicit_inflight
        return "unknown", explicit_inflight
    if rtype == "message":
        msg = rec.get("message") if isinstance(rec.get("message"), Mapping) else {}
        role = str(msg.get("role") or "")
        content = msg.get("content")
        pause_hint: str | None = None
        has_tool_call = False
        if isinstance(content, list):
            for block in content:
                if not isinstance(block, Mapping):
                    continue
                btype = str(block.get("type") or "")
                bname = str(block.get("name") or "")
                bargs = block.get("arguments") or block.get("input") or {}
                if bname == "goal" and isinstance(bargs, Mapping):
                    op = str(bargs.get("op") or "").strip().lower()
                    if op == "pause":
                        pause_hint = "paused"
                    elif op in ("resume", "unpause", "continue"):
                        pause_hint = "unpaused"
                elif bname in ("game_call", "game_image") or btype in ("toolCall", "tool_use"):
                    has_tool_call = True
                    pause_hint = "unpaused"
        if explicit_ps in VALID_PAUSE_STATUSES:
            pause_hint = str(explicit_ps)
        if role in ("toolResult", "user"):
            return (pause_hint or "unpaused"), (explicit_inflight if explicit_inflight is not None else True)
        if has_tool_call or str(msg.get("stopReason") or "") == "toolUse":
            return (pause_hint or "unpaused"), (explicit_inflight if explicit_inflight is not None else True)
        if pause_hint is not None:
            return pause_hint, (explicit_inflight if explicit_inflight is not None else False)
        if role == "assistant":
            return "unpaused", (explicit_inflight if explicit_inflight is not None else False)
    if explicit_ps in VALID_PAUSE_STATUSES:
        return str(explicit_ps), explicit_inflight
    return "unknown", explicit_inflight


def _is_header_record(rec: Mapping[str, Any]) -> bool:
    rtype = str(rec.get("type") or "").strip().lower()
    return rtype in ("session", "session_header", "header")


def _header_session_id(rec: Mapping[str, Any]) -> str | None:
    for k in ("id", "session_id"):
        v = rec.get(k)
        if isinstance(v, str) and v.strip():
            return v.strip()
        if isinstance(v, int) and not isinstance(v, bool):
            return str(v)
    return None


def _parse_complete_jsonl_slice(
    raw_bytes: bytes,
    *,
    fallback_ts: float,
) -> tuple[int, str | None, list[dict[str, Any]]]:
    """Parse complete newline-terminated JSONL records from `raw_bytes`.

    Returns (bytes_consumed, header_session_id_or_None, parsed_non_header_records).
    Incomplete trailing lines (no trailing '\\n') are left unconsumed.
    Invalid JSON lines abort parsing cleanly (fail-closed: 0 consumed if corrupt).
    """
    last_nl = raw_bytes.rfind(b"\n")
    if last_nl < 0:
        return 0, None, []
    complete_chunk = raw_bytes[: last_nl + 1]
    consumed = 0
    header_sid: str | None = None
    records: list[dict[str, Any]] = []
    for raw_line in complete_chunk.splitlines(keepends=True):
        consumed += len(raw_line)
        stripped = raw_line.strip()
        if not stripped:
            continue
        try:
            rec = json.loads(stripped.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            return 0, None, []
        if not isinstance(rec, dict):
            return 0, None, []
        if _is_header_record(rec):
            sid = _header_session_id(rec)
            if sid is not None and header_sid is None:
                header_sid = sid
            continue
        if "id" in rec:
            raw_id = rec.get("id")
            if isinstance(raw_id, str) and raw_id.strip():
                rec_id = raw_id.strip()
            elif isinstance(raw_id, int) and not isinstance(raw_id, bool):
                rec_id = str(raw_id)
            else:
                # Present but empty/invalid id -> invalid record, reject batch
                return 0, None, []
        else:
            rec_id = f"sha256:{hashlib.sha256(stripped).hexdigest()}"
        rec_ts = _parse_record_ts(rec, fallback_ts)
        pause_status, in_flight_hint = _classify_jsonl_record(rec)
        records.append({
            "id": rec_id,
            "ts": rec_ts,
            "pause_status": pause_status,
            "in_flight": in_flight_hint,
        })
    return consumed, header_sid, records


def _validate_disjoint_batch(
    records: list[dict[str, Any]],
    committed_seen_ids: set[str],
) -> tuple[bool, list[str]]:
    """Uniform disjoint-batch rule: >=1 valid non-header record, pairwise distinct & disjoint from committed."""
    if not records:
        return False, []
    batch_ids: list[str] = []
    batch_set: set[str] = set()
    for r in records:
        rid = str(r["id"])
        if not rid or rid in batch_set or rid in committed_seen_ids:
            return False, []
        batch_set.add(rid)
        batch_ids.append(rid)
    return True, batch_ids


def enqueue_ack_request(
    state_path: Path,
    *,
    session_id: str | None,
    gate_generation: int,
    expected_reason: str,
    reason: str = "human_ack",
    assume_fresh_login: bool = False,
    ack_id: str | None = None,
    ts: float | None = None,
) -> Path:
    """Atomically enqueue an immutable Rule 7 ack request under ack_requests/ack_<id>.json."""
    now_ts = float(time.time() if ts is None else ts)
    aid = ack_id or f"{int(now_ts * 1000):016d}-{os.getpid()}-{time.time_ns() % 1_000_000:06d}"
    ack_dir = state_path.parent / "ack_requests"
    ack_path = ack_dir / f"ack_{aid}.json"
    payload = {
        "ack_id": str(aid),
        "session_id": session_id,
        "gate_generation": int(gate_generation),
        "expected_reason": str(expected_reason),
        "reason": str(reason),
        "assume_fresh_login": bool(assume_fresh_login),
        "ts": round(now_ts, 3),
    }
    write_json_atomic_dirsync(ack_path, payload)
    return ack_path


def acquire_supervisor_lock(lock_path: Path = DEFAULT_LOCK_PATH) -> int:
    """Acquire non-blocking exclusive lifetime flock; raises BlockingIOError if already held."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BaseException:
        os.close(fd)
        raise
    os.ftruncate(fd, 0)
    os.write(fd, f"{os.getpid()}\n".encode("ascii"))
    return fd


def detect_external_omp_running(pattern: str = OMP_PGREP_PATTERN) -> bool | None:
    """Return True/False when pgrep answers, or None when the probe itself fails.

    A failed probe is not evidence that the player is idle. Callers must not spawn
    a second chunk while the answer is unknown.
    """
    try:
        res = subprocess.run(
            ["pgrep", "-f", pattern],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=3.0,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if res.returncode == 0:
        return True
    if res.returncode == 1:
        return False
    return None


def inspect_omp_session_stall(
    sessions_dir: Path,
    now: float,
    *,
    stall_threshold_s: float = DEFAULT_OMP_STALL_S,
    goal_paused_grace_s: float = GOAL_PAUSED_STALL_GRACE_S,
    min_mtime: float = 0.0,
) -> tuple[bool, str]:
    """Detect zombie `omp` processes via latest session JSONL mtime and `goal_paused` tail."""
    try:
        if not sessions_dir.is_dir():
            return False, "no_sessions_dir"
        candidates = [
            p for p in sessions_dir.iterdir()
            if p.is_file() and p.suffix == ".jsonl" and p.stat().st_mtime >= float(min_mtime)
        ]
        if not candidates:
            return False, "no_current_session_jsonl"
        newest = max(candidates, key=lambda p: p.stat().st_mtime)
        st = newest.stat()
        idle_s = max(0.0, float(now) - float(st.st_mtime))
    except OSError:
        return False, "stat_error"

    goal_paused_tail = False
    try:
        with newest.open("rb") as fh:
            if st.st_size > 16384:
                fh.seek(-16384, os.SEEK_END)
            tail_lines = fh.read().decode("utf-8", errors="replace").splitlines()[-20:]
        for line in tail_lines:
            line = line.strip()
            if not line.startswith("{"):
                continue
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            if not isinstance(rec, dict):
                continue
            rtype = str(rec.get("type") or "")
            if rtype == "mode_change" and str(rec.get("mode") or rec.get("data", {}).get("mode") or "") == "goal_paused":
                goal_paused_tail = True
            elif rtype == "message":
                msg = rec.get("message") or {}
                role = msg.get("role")
                if role == "toolResult" or role == "user":
                    # Subsequent user/tool activity clears an earlier pause unless goal_paused came later
                    pass
                content = msg.get("content") or []
                if isinstance(content, list):
                    for block in content:
                        if not isinstance(block, dict):
                            continue
                        bname = str(block.get("name") or "")
                        bargs = block.get("arguments") or block.get("input") or {}
                        if bname == "goal" and isinstance(bargs, dict) and str(bargs.get("op") or "").lower() == "pause":
                            goal_paused_tail = True
                        elif bname in ("game_call", "game_image"):
                            goal_paused_tail = False
    except OSError:
        pass

    if goal_paused_tail and idle_s >= float(goal_paused_grace_s):
        return True, f"omp_goal_paused_zombie_{int(idle_s)}s"
    if stall_threshold_s > 0 and idle_s >= float(stall_threshold_s):
        return True, f"omp_jsonl_stale_{int(idle_s)}s"
    return False, "ok"


def _opt_int(value: Any) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    return None


def extract_combat_activity_ticks(
    snap: dict[str, Any] | None,
    *,
    last_attacker_tick: int | None = None,
    last_hitsplat_tick: int | None = None,
    last_outgoing_attack_tick: int | None = None,
) -> tuple[int | None, tuple[int | None, int | None, int | None]]:
    """Compute running `max(last_attacker_tick, last_hitsplat_tick, last_outgoing_attack_tick)`."""
    atk_t = _opt_int(last_attacker_tick)
    hit_t = _opt_int(last_hitsplat_tick)
    out_t = _opt_int(last_outgoing_attack_tick)
    if isinstance(snap, dict):
        tick = _opt_int(snap.get("tick"))
        combat = snap.get("combat") if isinstance(snap.get("combat"), dict) else {}
        player = snap.get("player") if isinstance(snap.get("player"), dict) else {}

        cand_atk = _opt_int(combat.get("last_attacker_tick"))
        if cand_atk is not None:
            atk_t = cand_atk if atk_t is None else max(atk_t, cand_atk)
        attackers = combat.get("attackers") if isinstance(combat.get("attackers"), list) else []
        if tick is not None and (combat.get("in_combat") or player.get("in_combat") or attackers):
            atk_t = tick if atk_t is None else max(atk_t, tick)

        cand_hit = _opt_int(combat.get("last_hitsplat_tick"))
        if cand_hit is not None:
            hit_t = cand_hit if hit_t is None else max(hit_t, cand_hit)
        splats = combat.get("recent_hitsplats") if isinstance(combat.get("recent_hitsplats"), list) else []
        for s in splats:
            if isinstance(s, dict):
                st = _opt_int(s.get("tick"))
                if st is not None:
                    hit_t = st if hit_t is None else max(hit_t, st)

        cand_out = _opt_int(combat.get("last_outgoing_attack_tick"))
        if cand_out is None:
            cand_out = _opt_int(player.get("last_outgoing_attack_tick"))
        if cand_out is not None:
            out_t = cand_out if out_t is None else max(out_t, cand_out)
        if tick is not None and (
            combat.get("outgoing_attack")
            or player.get("outgoing_attack")
            or player.get("attacking")
            or combat.get("interacting_hostile")
        ):
            out_t = tick if out_t is None else max(out_t, tick)

    known = [t for t in (atk_t, hit_t, out_t) if t is not None]
    max_t = max(known) if known else None
    return max_t, (atk_t, hit_t, out_t)


def is_safe_logout_snapshot(
    snap: dict[str, Any] | None,
    *,
    last_attacker_tick: int | None = None,
    last_hitsplat_tick: int | None = None,
    last_outgoing_attack_tick: int | None = None,
    combat_clear_ticks: int = COMBAT_LOGOUT_CLEAR_TICKS,
    nearby_npcs: list[dict[str, Any]] | None = None,
) -> tuple[bool, str]:
    """Return (safe, reason) for one RPC snapshot under safe-haven + >=17-tick combat logout gate."""
    if not isinstance(snap, dict):
        return False, "no_snapshot"
    if not snap.get("logged_in"):
        return False, "not_logged_in"
    combat = snap.get("combat") if isinstance(snap.get("combat"), dict) else {}
    player = snap.get("player") if isinstance(snap.get("player"), dict) else {}
    if combat.get("in_combat") or player.get("in_combat") or (combat.get("attackers") or []):
        return False, "in_combat"
    tile = player.get("tile")
    if not (isinstance(tile, (list, tuple)) and len(tile) >= 2):
        return False, "no_player_tile"
    if int(tile[1]) >= DUNGEON_Y_MIN:
        return False, f"in_dungeon_y_{tile[1]}"
    if (snap.get("bank") or {}).get("open"):
        return False, "bank_open"
    if (snap.get("dialogue") or {}).get("open"):
        return False, "dialogue_open"
    if snap.get("aggro_zone") or snap.get("hostile_zone") or player.get("in_aggro_zone"):
        return False, "aggro_tile"

    npcs = nearby_npcs if nearby_npcs is not None else snap.get("nearby_npcs")
    if isinstance(npcs, list) and npcs and combat_guard is not None:
        p_lvl = _opt_int(player.get("combat_level", snap.get("player_combat_level")))
        p_name = str(player.get("name") or "").strip() or None
        nearest_dist, nearest_name, _ = combat_guard.nearest_hostile_npc_info(
            npcs,
            tile,
            overworld=True,
            player_combat_level=p_lvl,
            player_name=p_name,
        )
        if nearest_dist is not None and nearest_dist <= DRAIN_AGGRO_RADIUS:
            return False, f"aggro_hostile_nearby:{nearest_name or 'npc'}:{nearest_dist}"

    max_combat_tick, _ = extract_combat_activity_ticks(
        snap,
        last_attacker_tick=last_attacker_tick,
        last_hitsplat_tick=last_hitsplat_tick,
        last_outgoing_attack_tick=last_outgoing_attack_tick,
    )
    cur_tick = _opt_int(snap.get("tick"))
    if max_combat_tick is not None and cur_tick is not None:
        elapsed = cur_tick - max_combat_tick
        if elapsed < int(combat_clear_ticks):
            return False, f"combat_logout_timer_{elapsed}_lt_{int(combat_clear_ticks)}"
    return True, "safe"


def _warm_runelite_frame(snap: dict[str, Any]) -> dict[str, Any]:
    """Resolve RuneLite window and warm CUA session screenshot context before run_steps.

    If a cached pid/window_id went stale across a RuneLite relaunch (`window_id_not_found`),
    invalidates the frame cache and re-resolves once cleanly.
    """
    frame = cua_backend.resolve_runelite_window(snap)
    try:
        return cua_backend._warm_window_state(
            int(frame["pid"]),
            int(frame["window_id"]),
            frame.get("bounds"),
            title=str(frame.get("title") or ""),
        )
    except Exception as exc:
        if not cua_backend._is_window_gone_error(exc):
            raise
        cua_backend._invalidate_frame_cache()
        frame = cua_backend.resolve_runelite_window(snap)
        return cua_backend._warm_window_state(
            int(frame["pid"]),
            int(frame["window_id"]),
            frame.get("bounds"),
            title=str(frame.get("title") or ""),
        )


def default_cua_logout(snap: dict[str, Any], rpc: Any) -> dict[str, Any]:
    """Single safe logout click sequence under /tmp/osrs-cua-input.lock (zero keystrokes)."""
    win = snap.get("window") or {}
    frame = _warm_runelite_frame(snap)
    tabs = (snap.get("widgets") or {}).get("tabs") or {}
    logout_tab = tabs.get("logout") or LOGOUT_TAB_BOX
    steps = cua_backend.build_cua_steps(
        [
            {"action": "click_box", "box": logout_tab},
            {"action": "click_box", "box": LOGOUT_BUTTON_BOX},
        ],
        win,
        frame,
    )
    payload = {
        "pid": frame["pid"],
        "window_id": frame["window_id"],
        "session": cua_backend._cua_session(),
        "steps": steps,
        "delay_ms": 350,
        "delivery_mode": cua_backend.default_delivery_mode(),
        "foreground_fallback": True,
    }
    with cua_backend.acquire_input_lock():
        res = cua_backend.call("run_steps", payload, timeout=15.0)
    return {"ok": True, "result": res}


def default_cua_p0_escape_teleport(
    snap: dict[str, Any],
    rpc: Any,
    *,
    actuator_kernel_instance: Any | None = None,
) -> dict[str, Any]:
    """Escalate overdue DRAINING to atomic P0 1-click escape teleport (Esc clear + tab click)."""
    inv = snap.get("inventory") if isinstance(snap.get("inventory"), list) else []
    tele_item = combat_guard.find_emergency_tele_item(inv) if combat_guard is not None else None
    if tele_item is None:
        return {"ok": False, "reason": "no_escape_teleport_item"}
    win = snap.get("window") or {}
    frame = _warm_runelite_frame(snap)
    active_tab = snap.get("active_tab")
    raw_steps: list[dict[str, Any]] = []
    if active_tab is not None and active_tab != 3:
        inv_tab = ((snap.get("widgets") or {}).get("tabs") or {}).get("inventory") or [627, 168, 33, 36]
        raw_steps.append({"action": "click_box", "box": inv_tab})
    raw_steps.append({"action": "click_box", "box": tele_item["slot_box"]})

    def _emit_bundle(bundle: list[dict[str, Any]], _epoch: int, _geo: int) -> dict[str, Any]:
        cua_steps = cua_backend.build_cua_steps(bundle, win, frame)
        payload = {
            "pid": frame["pid"],
            "window_id": frame["window_id"],
            "session": cua_backend._cua_session(),
            "steps": cua_steps,
            "delay_ms": 60,
            "delivery_mode": cua_backend.default_delivery_mode(),
            "foreground_fallback": True,
        }
        return cua_backend.call("run_steps", payload, timeout=15.0)

    if actuator_kernel_instance is not None:
        geo = actuator_kernel_instance.get_geometry_epoch()
        bres = actuator_kernel_instance.dispatch_p0_bundle(
            raw_steps,
            expected_geometry_epoch=geo,
            dispatch_fn=_emit_bundle,
            caller_role="session_supervisor",
            reason="drain_deadline_p0_escape_teleport",
        )
        return {"ok": True, "item": tele_item["name"], "fencing_epoch": bres.fencing_epoch, "result": bres.dispatch_result}

    with cua_backend.acquire_fenced_lock(
        priority="P0",
        owner_role="session_supervisor",
        preempt=True,
        reason="drain_deadline_p0_escape_teleport",
    ) as lease:
        bundle = [{"action": "press_key", "key": "escape"}, *raw_steps]
        res = _emit_bundle(bundle, lease.fencing_epoch, lease.geometry_epoch)
    return {"ok": True, "item": tele_item["name"], "fencing_epoch": lease.fencing_epoch, "result": res}


def default_cua_resume(snap: dict[str, Any], rpc: Any) -> dict[str, Any]:
    """Hands-off #16 single zero-keystroke reconnect ([Ok] -> Play Now -> Click here to play).

    Rejects any credential/MFA/CAPTCHA/unknown screen by verifying fixed RuneLite canvas
    and requiring observed logged_in=True after Play Now before clicking Welcome screen.
    """
    win = snap.get("window") or {}
    canvas = win.get("canvas_size") or []
    if snap.get("logged_in"):
        return {"ok": False, "reason": "already_logged_in"}
    if not (isinstance(canvas, list) and len(canvas) == 2 and canvas[0] == 765 and canvas[1] == 503):
        return {"ok": False, "reason": "unknown_canvas_geometry"}
    frame = _warm_runelite_frame(snap)

    def _raw_click(box: list[int]) -> dict[str, Any]:
        steps = cua_backend.build_cua_steps([{"action": "click_box", "box": box}], win, frame)
        payload = {
            "pid": frame["pid"],
            "window_id": frame["window_id"],
            "session": cua_backend._cua_session(),
            "steps": steps,
            "delay_ms": 180,
            "delivery_mode": cua_backend.default_delivery_mode(),
            "foreground_fallback": True,
        }
        with cua_backend.acquire_input_lock():
            return cua_backend.call("run_steps", payload, timeout=15.0)

    # Clear optional "You were disconnected from the server. [Ok]" modal (harmless below Play Now).
    _raw_click(DISCONNECT_OK_BOX)
    time.sleep(0.6)
    _raw_click(PLAY_NOW_BOX)
    logged_in = False
    latest = snap
    for _ in range(16):
        time.sleep(0.5)
        latest = rpc.get("/v1/snapshot")
        if latest.get("logged_in"):
            logged_in = True
            break
    if not logged_in:
        return {"ok": False, "reason": "login_screen_or_mfa_gate"}
    if not ((latest.get("widgets") or {}).get("orbs")):
        time.sleep(0.8)
        _raw_click(CLICK_HERE_TO_PLAY_BOX)
        time.sleep(2.5)
        latest = rpc.get("/v1/snapshot")
    if latest.get("logged_in") and ((latest.get("player") or {}).get("tile") is not None):
        return {"ok": True, "reason": "reconnected"}
    return {"ok": False, "reason": "welcome_screen_not_cleared"}


def _decode_png_rgb_stdlib(png_bytes: bytes) -> tuple[int, int, bytes] | None:
    """Minimal stdlib-only PNG decoder for 8-bit non-interlaced RGB/RGBA images (zero Pillow dependency)."""
    import struct
    import zlib

    if len(png_bytes) < 33 or png_bytes[:8] != b"\x89PNG\r\n\x1a\n":
        return None
    pos = 8
    width = height = bit_depth = color_type = interlace = 0
    idat_parts: list[bytes] = []
    while pos + 12 <= len(png_bytes):
        length, ctype = struct.unpack(">I4s", png_bytes[pos : pos + 8])
        data_start = pos + 8
        data_end = data_start + length
        if data_end + 4 > len(png_bytes):
            return None
        if ctype == b"IHDR":
            width, height, bit_depth, color_type, _comp, _filt, interlace = struct.unpack(
                ">IIBBBBB", png_bytes[data_start : data_start + 13]
            )
        elif ctype == b"IDAT":
            idat_parts.append(png_bytes[data_start:data_end])
        elif ctype == b"IEND":
            break
        pos = data_end + 4
    if width <= 0 or height <= 0 or bit_depth != 8 or interlace != 0 or color_type not in (2, 6):
        return None
    bpp = 3 if color_type == 2 else 4
    raw = zlib.decompress(b"".join(idat_parts))
    stride = width * bpp
    if len(raw) < height * (stride + 1):
        return None
    recon = bytearray(height * stride)
    for y in range(height):
        src = y * (stride + 1)
        ftype = raw[src]
        row_in = raw[src + 1 : src + 1 + stride]
        dst = y * stride
        prev = (y - 1) * stride
        if ftype == 0:
            recon[dst : dst + stride] = row_in
        elif ftype == 1:
            for x in range(stride):
                left = recon[dst + x - bpp] if x >= bpp else 0
                recon[dst + x] = (row_in[x] + left) & 0xFF
        elif ftype == 2:
            for x in range(stride):
                up = recon[prev + x] if y > 0 else 0
                recon[dst + x] = (row_in[x] + up) & 0xFF
        elif ftype == 3:
            for x in range(stride):
                left = recon[dst + x - bpp] if x >= bpp else 0
                up = recon[prev + x] if y > 0 else 0
                recon[dst + x] = (row_in[x] + ((left + up) >> 1)) & 0xFF
        elif ftype == 4:
            for x in range(stride):
                a = recon[dst + x - bpp] if x >= bpp else 0
                b = recon[prev + x] if y > 0 else 0
                c = recon[prev + x - bpp] if (y > 0 and x >= bpp) else 0
                p = a + b - c
                pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
                pr = a if (pa <= pb and pa <= pc) else (b if pb <= pc else c)
                recon[dst + x] = (row_in[x] + pr) & 0xFF
        else:
            return None
    return width, height, bytes(recon) if bpp == 3 else bytes(
        recon[i] for i in range(len(recon)) if (i % 4) != 3
    )


def _is_jagex_play_screen_png(png_bytes: bytes) -> bool:
    """Deterministic fail-closed check that Jagex Launcher is showing the signed-in gold Play button.

    Samples 8 points across the Play button box (x=0.78..0.92, y=0.35..0.38). On the signed-in
    OSRS Play screen all 8/8 pixels are bright gold; LOGIN / MFA / CAPTCHA / game-select screens
    score <= 2/8 and fail closed immediately. Uses pure Python stdlib (no Pillow required).
    """
    if not png_bytes:
        return False
    try:
        decoded = _decode_png_rgb_stdlib(png_bytes)
        if decoded is None:
            return False
        w, h, rgb = decoded
        if w < 400 or h < 300:
            return False
        gold = 0
        for rx in (0.78, 0.82, 0.88, 0.92):
            for ry in (0.35, 0.38):
                px = int(w * rx)
                py = int(h * ry)
                off = (py * w + px) * 3
                r, g, b = rgb[off], rgb[off + 1], rgb[off + 2]
                if r >= 220 and g >= 190 and 80 <= b <= 165:
                    gold += 1
        return gold >= 6
    except Exception:
        return False


def _is_jagex_update_modal_png(png_bytes: bytes) -> bool:
    """Deterministic fail-closed check for Jagex Launcher's 'New launcher update available' modal.

    Requires >=6/8 bright gold pixels across the centered '[Apply & restart]' button
    (x=0.43..0.57, y=0.60..0.64) AND 5/5 dark backdrop pixels (including the top-right Play button
    region so the normal Play screen and login/MFA screens fail closed).
    """
    if not png_bytes:
        return False
    try:
        decoded = _decode_png_rgb_stdlib(png_bytes)
        if decoded is None:
            return False
        w, h, rgb = decoded
        if w < 400 or h < 300:
            return False
        gold = 0
        for rx in (0.43, 0.46, 0.54, 0.57):
            for ry in (0.60, 0.64):
                px = int(w * rx)
                py = int(h * ry)
                off = (py * w + px) * 3
                r, g, b = rgb[off], rgb[off + 1], rgb[off + 2]
                if r >= 220 and g >= 190 and 80 <= b <= 165:
                    gold += 1
        if gold < 6:
            return False
        dark = 0
        for rx, ry in ((0.15, 0.25), (0.85, 0.25), (0.15, 0.80), (0.85, 0.80), (0.85, 0.365)):
            px = int(w * rx)
            py = int(h * ry)
            off = (py * w + px) * 3
            r, g, b = rgb[off], rgb[off + 1], rgb[off + 2]
            if r <= 45 and g <= 45 and b <= 45:
                dark += 1
        return dark >= 5
    except Exception:
        return False


def default_jagex_launcher_relaunch(rpc: Any) -> dict[str, Any]:
    """Reactive single-attempt relaunch of RuneLite via signed-in Jagex Launcher Play button.

    Handles expired session tokens (401 Unauthorized) and weekly Wednesday OSRS updates without
    ever touching credentials or MFA/CAPTCHA screens (strictly fail-closed if gold Play button
    is not verified on screen).
    """
    import base64

    # 1. Gracefully terminate any existing RuneLite Development process so the new launch owns RPC.
    subprocess.run(["pkill", "-TERM", "-f", "RuneLite Development"], check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    cua_backend._invalidate_frame_cache()
    for _ in range(12):
        chk = subprocess.run(["pgrep", "-f", "RuneLite Development"], capture_output=True, text=True)
        if chk.returncode != 0:
            break
        time.sleep(0.5)

    # 2. Ensure Jagex Launcher is open and visible.
    def _find_jl() -> dict[str, Any] | None:
        res = cua_backend.call("list_windows", {})
        for w in (res.get("windows") or []):
            if "jagex" in str(w.get("app_name") or "").lower() and w.get("is_on_screen"):
                return w
        return None

    jl = _find_jl()
    if jl is None:
        subprocess.run(["open", "-a", "/Applications/Jagex Launcher.app"], check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for _ in range(15):
            time.sleep(1.0)
            jl = _find_jl()
            if jl is not None:
                break
    if jl is None:
        return {"ok": False, "reason": "jagex_launcher_window_missing"}

    # 3. Focus Jagex Launcher and deterministically verify the signed-in gold Play button.
    #    If Jagex Launcher itself is showing the 'New launcher update available' [Apply & restart]
    #    modal, click it once and wait up to 45s for the restarted launcher to show Play.
    cua_backend.call("bring_to_front", {"pid": jl["pid"], "window_id": jl["window_id"]})
    time.sleep(0.4)
    st = cua_backend.call(
        "get_window_state",
        {"pid": jl["pid"], "window_id": jl["window_id"], "include_screenshot": True},
    )
    b64 = st.get("screenshot_png_b64") if isinstance(st, dict) else None
    raw_png = base64.b64decode(b64) if isinstance(b64, str) else b""
    if raw_png and _is_jagex_update_modal_png(raw_png):
        uw = int(st.get("screenshot_width") or 0)
        uh = int(st.get("screenshot_height") or 0)
        if uw > 0 and uh > 0:
            with cua_backend.acquire_input_lock():
                cua_backend.call(
                    "click",
                    {
                        "pid": jl["pid"],
                        "window_id": jl["window_id"],
                        "x": int(uw * 0.50),
                        "y": int(uh * 0.62),
                        "delivery_mode": "foreground",
                    },
                    timeout=15.0,
                )
            for _ in range(22):
                time.sleep(2.0)
                jl2 = _find_jl()
                if jl2 is None:
                    continue
                try:
                    st2 = cua_backend.call(
                        "get_window_state",
                        {"pid": jl2["pid"], "window_id": jl2["window_id"], "include_screenshot": True},
                    )
                except Exception:
                    continue
                b64_2 = st2.get("screenshot_png_b64") if isinstance(st2, dict) else None
                png2 = base64.b64decode(b64_2) if isinstance(b64_2, str) else b""
                if png2 and _is_jagex_play_screen_png(png2):
                    jl, st, raw_png = jl2, st2, png2
                    break

    if not raw_png or not _is_jagex_play_screen_png(raw_png):
        return {"ok": False, "reason": "jagex_launcher_login_or_not_ready"}

    w = int(st.get("screenshot_width") or 0)
    h = int(st.get("screenshot_height") or 0)
    if w <= 0 or h <= 0:
        return {"ok": False, "reason": "jagex_launcher_invalid_screenshot"}
    play_x = int(w * 0.85)
    play_y = int(h * 0.365)

    with cua_backend.acquire_input_lock():
        cua_backend.call(
            "click",
            {
                "pid": jl["pid"],
                "window_id": jl["window_id"],
                "x": play_x,
                "y": play_y,
                "delivery_mode": "foreground",
            },
            timeout=15.0,
        )

    # 4. Wait up to 35s for fresh RuneLite Development + osrs-terminal-rpc (765x503 canvas).
    fresh_snap: dict[str, Any] | None = None
    for _ in range(35):
        time.sleep(1.0)
        try:
            client = cua_backend.RpcHttpClient() if isinstance(rpc, cua_backend.RpcHttpClient) else rpc
            cand = client.get("/v1/snapshot")
            win = (cand.get("window") or {}) if isinstance(cand, dict) else {}
            canvas = win.get("canvas_size") or []
            if isinstance(cand, dict) and isinstance(canvas, list) and canvas == [765, 503]:
                fresh_snap = cand
                break
        except Exception:
            continue
    if fresh_snap is None:
        return {"ok": False, "reason": "jagex_relaunch_rpc_timeout"}

    # Give the OSRS client a few seconds to finish "Loading config" onto the Play Now screen.
    time.sleep(6.0)
    try:
        client = cua_backend.RpcHttpClient() if isinstance(rpc, cua_backend.RpcHttpClient) else rpc
        cand2 = client.get("/v1/snapshot")
        if isinstance(cand2, dict):
            fresh_snap = cand2
    except Exception:
        pass
    cua_backend._invalidate_frame_cache()
    return {"ok": True, "reason": "jagex_launcher_relaunched", "snap": fresh_snap}


def default_stop_player(proc: subprocess.Popen[Any] | None = None) -> None:
    """Gracefully SIGTERM lingering omp/pi-player processes ONLY after logged_in=False is confirmed."""
    if proc is not None and proc.poll() is None:
        try:
            proc.terminate()
        except OSError:
            pass
    for pattern in ("omp --config", "pi-player quest"):
        try:
            subprocess.run(
                ["pkill", "-TERM", "-f", pattern],
                check=False,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except OSError:
            pass


def _snap_saw_system_update(snap: dict[str, Any] | None) -> bool:
    """True when recent in-game chat announced a Jagex System Update."""
    if not isinstance(snap, dict):
        return False
    for entry in (snap.get("recent_chat") or []):
        if isinstance(entry, dict):
            txt = str(entry.get("text") or "").lower()
        else:
            txt = str(entry or "").lower()
        if "system update" in txt or "runescape has been updated" in txt:
            return True
    return False


def _is_hard_human_gate_reason(reason: str | None) -> bool:
    raw = str(reason or "").strip().lower()
    if not raw:
        return False
    for tok in HARD_HUMAN_GATE_REASONS:
        if raw == tok or raw.endswith(f":{tok}") or tok in raw:
            return True
    return False


@dataclass
class SupervisorConfig:
    state_path: Path = DEFAULT_STATE_PATH
    lock_path: Path = DEFAULT_LOCK_PATH
    checkpoint_path: Path = DEFAULT_CHECKPOINT_PATH
    omp_sessions_dir: Path = DEFAULT_OMP_SESSIONS_DIR
    omp_stall_threshold_s: float = DEFAULT_OMP_STALL_S
    active_logout_debounce_s: float = DEFAULT_ACTIVE_LOGOUT_DEBOUNCE_S
    milestone_break_window_s: float = DEFAULT_MILESTONE_BREAK_WINDOW_S
    poll_interval_s: float = 2.0
    heartbeat_interval_s: float = HEARTBEAT_INTERVAL_S
    safe_ticks_required: int = SAFE_TICKS_REQUIRED
    combat_logout_clear_ticks: int = COMBAT_LOGOUT_CLEAR_TICKS
    enable_drain_p0_escalation: bool = True
    drain_escalation_grace_s: float = DRAIN_ESCALATION_GRACE_S
    logout_confirm_reads: int = LOGOUT_CONFIRM_READS
    require_checkpoint_flush: bool = True
    enable_jagex_relaunch: bool = True
    auto_recover_outages: bool = False
    recovery_backoff_s: tuple[float, ...] = DEFAULT_RECOVERY_BACKOFF_S
    recovery_transient_initial_s: float = DEFAULT_RECOVERY_TRANSIENT_INITIAL_S
    recovery_max_window_s: float = DEFAULT_RECOVERY_MAX_WINDOW_S
    recovery_hourly_cap: int = DEFAULT_RECOVERY_HOURLY_CAP
    rpc_dead_threshold_s: float = DEFAULT_RPC_DEAD_THRESHOLD_S
    alert_cmd: list[str] = field(default_factory=list)
    player_cmd: list[str] = field(default_factory=list)
    input_lock_path: Path | None = None
    dry_run: bool = False


class SessionSupervisor:
    """Single-host OSRS session lifecycle state machine (never touches combat_guard.py)."""

    def __init__(
        self,
        config: SupervisorConfig,
        *,
        rpc: Any | None = None,
        rng: random.Random | None = None,
        clock: Callable[[], float] = time.time,
        logout_fn: Callable[[dict[str, Any], Any], dict[str, Any]] = default_cua_logout,
        resume_fn: Callable[[dict[str, Any], Any], dict[str, Any]] = default_cua_resume,
        relaunch_fn: Callable[[Any], dict[str, Any]] | None = None,
        escape_teleport_fn: Callable[[dict[str, Any], Any], dict[str, Any]] | None = None,
        actuator_kernel_instance: Any | None = None,
        intent_journal: Any | None = None,
        spawn_player_fn: Callable[..., Any] | None = None,
        is_player_running_fn: Callable[[], bool] | None = None,
        stop_player_fn: Callable[[], None] | None = None,
        human_gate_alert_fn: Callable[[dict[str, Any]], None] | None = None,
        detect_external_omp_fn: Callable[[], bool | None] | None = None,
        input_lock_fn: Callable[[float], Any] | None = None,
        pgid_alive_fn: Callable[[int], bool] | None = None,
        killpg_fn: Callable[[int, int], None] | None = None,
    ) -> None:
        self.cfg = config
        self.rpc = rpc or cua_backend.RpcHttpClient()
        self.rng = rng or random.Random()
        self.clock = clock
        self.logout_fn = logout_fn
        self.resume_fn = resume_fn
        self.actuator_kernel = actuator_kernel_instance
        self.intent_journal = intent_journal
        self._has_custom_escape_fn = escape_teleport_fn is not None
        self.escape_teleport_fn = (
            escape_teleport_fn
            if escape_teleport_fn is not None
            else (lambda s, r: default_cua_p0_escape_teleport(s, r, actuator_kernel_instance=self.actuator_kernel))
        )
        self.relaunch_fn = (
            relaunch_fn
            if relaunch_fn is not None
            else (default_jagex_launcher_relaunch if (config.enable_jagex_relaunch and resume_fn is default_cua_resume) else None)
        )
        self._spawn_player_fn = spawn_player_fn
        self._is_player_running_fn = is_player_running_fn
        self._stop_player_fn = stop_player_fn
        self._human_gate_alert_fn = human_gate_alert_fn
        self._detect_external_omp_fn = detect_external_omp_fn
        self._input_lock_fn = input_lock_fn
        self._pgid_alive_fn = pgid_alive_fn
        self._killpg_fn = killpg_fn
        self._player_proc: subprocess.Popen[Any] | None = None
        self._seen_record_ids: set[str] = set()
        self._seen_header_session_ids: set[str] = set()

        self.state: dict[str, Any] = self._blank_state(self.clock())
        self._last_written_ts: float = 0.0
        self._drain_started_ts: float = 0.0
        self._player_exited_ts: float | None = None
        self._safe_tick_count: int = 0
        self._last_safe_tick: int | None = None
        self._last_attacker_tick: int | None = None
        self._last_hitsplat_tick: int | None = None
        self._last_outgoing_attack_tick: int | None = None
        self._drain_p0_escalated: bool = False
        self._logout_attempted: bool = False
        self._logged_out_reads: int = 0
        self._drain_stop_last_ts: float = 0.0
        self._resume_attempted: bool = False
        self._relaunch_attempted: bool = False
        self._initialized: bool = False
        self._last_spawn_ts: float = 0.0
        self._was_player_running: bool = False
        self._last_seen_qp: int | None = None
        self._active_logged_out_since: float | None = None
        self._active_rpc_err_since: float | None = None
        self._last_logged_in_snap: dict[str, Any] | None = None

    def _blank_state(self, now: float, *, block_index: int = 0) -> dict[str, Any]:
        return {
            "version": SCHEMA_VERSION,
            "state": STATE_ACTIVE,
            "heartbeat_ts": round(now, 3),
            "login_ts": None,
            "drain_at_ts": None,
            "drain_by_ts": None,
            "logout_by_ts": None,
            "wake_ts": None,
            "resume_by_ts": None,
            "block_index": int(block_index) % 5,
            "block_idx": int(block_index) % 5,
            "session_id": None,
            "reason": "init",
            "session_open": False,
            "dispatch_fenced": False,
            "hard_cap_latched": False,
            "gate_generation": 0,
            "fence_entered_ts": None,
            "drain_entered_ts": None,
            "termination_phase": "none",
            "term_due_ts": None,
            "kill_due_ts": None,
            "unverifiable_termination": False,
            "worker_generation": 0,
            "worker_token": None,
            "worker_pgid": None,
            "worker_start_ts": None,
            "spawn_pending": False,
            "owned_session_dir": None,
            "owned_session_path": None,
            "seen_ids_version": 0,
            "committed_byte_offset": 0,
            "committed_record_count": 0,
            "committed_prefix_sha256": None,
            "last_progress_ts": None,
            "current_stall_limit_s": OMP_STALL_IDLE_LIMIT_S,
            "stall_suspect": False,
            "pause_status": "unknown",
            "goal_paused_since_ts": None,
            "stale_trip_ts": None,
            "stale_trip_cursor": None,
            "consumed_ack_ids": [],
        }

    def _normalize_loaded_state(self, loaded: dict[str, Any], now: float, logged_in: bool | None) -> dict[str, Any]:
        idx = int(loaded.get("block_index", loaded.get("block_idx", 0)) or 0) % 5
        base = self._blank_state(now, block_index=idx)
        base.update(loaded)
        base["version"] = int(loaded.get("version") or SCHEMA_VERSION)
        base["block_index"] = idx
        base["block_idx"] = idx
        st = base["state"]
        reason = str(base.get("reason") or "")
        if "session_open" not in loaded:
            if st in (STATE_ACTIVE, STATE_DRAINING):
                base["session_open"] = True
            elif st == STATE_WAITING_FOR_HUMAN:
                base["session_open"] = bool(logged_in is True)
            else:
                base["session_open"] = False
        if "dispatch_fenced" not in loaded:
            if st in (STATE_DRAINING, STATE_ON_BREAK):
                base["dispatch_fenced"] = True
            elif st == STATE_WAITING_FOR_HUMAN:
                base["dispatch_fenced"] = not reason.startswith("omp_jsonl_stale_")
            else:
                base["dispatch_fenced"] = False
        if "hard_cap_latched" not in loaded:
            base["hard_cap_latched"] = bool(st == STATE_WAITING_FOR_HUMAN and reason == "hard_5h_cap_exceeded")
        if "gate_generation" not in loaded:
            base["gate_generation"] = 1 if st == STATE_WAITING_FOR_HUMAN else 0
        if "termination_phase" not in loaded:
            base["termination_phase"] = _init_termination_phase(base) if base["dispatch_fenced"] else "none"
        if "consumed_ack_ids" not in loaded or not isinstance(base.get("consumed_ack_ids"), list):
            base["consumed_ack_ids"] = []
        if base.get("current_stall_limit_s") is None:
            base["current_stall_limit_s"] = OMP_STALL_IDLE_LIMIT_S
        return base

    def _acquire_input_lock_ctx(self, timeout_s: float = INPUT_LOCK_FENCE_TIMEOUT_S) -> Any:
        if self._input_lock_fn is not None:
            return self._input_lock_fn(timeout_s)
        lock_path = self.cfg.input_lock_path
        if lock_path is not None:
            return cua_backend.acquire_input_lock(lock_path=lock_path, timeout_s=timeout_s)
        return cua_backend.acquire_input_lock(timeout_s=timeout_s)

    def _probe_clean_input_lock(self) -> bool:
        try:
            with self._acquire_input_lock_ctx(timeout_s=0.05):
                return True
        except Exception:
            return False

    def _detect_external_omp(self) -> bool | None:
        if self._detect_external_omp_fn is not None:
            return self._detect_external_omp_fn()
        if self._is_player_running_fn is not None:
            return bool(self._is_player_running_fn())
        return detect_external_omp_running()

    def _pgid_alive(self, pgid: int) -> bool:
        if self._pgid_alive_fn is not None:
            return bool(self._pgid_alive_fn(pgid))
        try:
            os.killpg(int(pgid), 0)
            return True
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        except OSError:
            return False

    def _send_killpg(self, pgid: int, sig: int) -> None:
        if self._killpg_fn is not None:
            self._killpg_fn(int(pgid), int(sig))
            return
        try:
            os.killpg(int(pgid), int(sig))
        except ProcessLookupError:
            pass
        except OSError:
            pass

    def _pinned_owned_leader_alive(self) -> bool:
        if self._player_proc is None:
            return False
        try:
            if self._player_proc.poll() is None:
                return True
        except OSError:
            pass
        self._player_proc = None
        return False

    def _group_absent_or_dead(self) -> bool:
        pgid = self.state.get("worker_pgid")
        if pgid is None:
            return True
        return not self._pgid_alive(int(pgid))

    def _unlink_obsolete_sidecars(self, keep_version: int) -> None:
        if self.cfg.dry_run:
            return
        for ver, path in _list_sidecar_versions(self.cfg.state_path.parent):
            if ver != keep_version:
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    pass
        _fsync_dir(self.cfg.state_path.parent)

    def _allocate_next_sidecar_version(self) -> int:
        committed_ver = int(self.state.get("seen_ids_version") or 0)
        existing = [v for v, _ in _list_sidecar_versions(self.cfg.state_path.parent)]
        return max([committed_ver, *existing]) + 1

    def _write_sidecar(self, version: int, rec_ids: list[str], hdr_ids: list[str]) -> Path:
        p = _sidecar_path(self.cfg.state_path.parent, version)
        if not self.cfg.dry_run:
            write_json_atomic_dirsync(
                p,
                {
                    "version": int(version),
                    "seen_record_ids": list(rec_ids),
                    "seen_header_session_ids": list(hdr_ids),
                },
            )
        return p

    def _recover_corrupt_state(self, now: float, logged_in: bool | None, *, committed_ver: int = 0) -> dict[str, Any]:
        """Zero-crash-window corrupt schedule_state.json / sidecar recovery (Charter v13.10)."""
        if not self.cfg.dry_run:
            _copy_fsync_quarantine(self.cfg.state_path, now)
            if committed_ver >= 1:
                _copy_fsync_quarantine(_sidecar_path(self.cfg.state_path.parent, committed_ver), now)
        existing = [v for v, _ in _list_sidecar_versions(self.cfg.state_path.parent)]
        next_ver = max([committed_ver, *existing]) + 1
        self._write_sidecar(next_ver, [], [])
        self._seen_record_ids = set()
        self._seen_header_session_ids = set()

        pinned = self._pinned_owned_leader_alive()
        pinned_pgid: int | None = None
        if pinned and self._player_proc is not None:
            try:
                pinned_pgid = os.getpgid(self._player_proc.pid)
            except OSError:
                pinned_pgid = getattr(self._player_proc, "pid", None)

        fresh = self._blank_state(now)
        fresh.update({
            "session_id": f"sess-corrupt-{int(now)}-{os.getpid()}-{time.time_ns() % 1_000_000}",
            "state": STATE_WAITING_FOR_HUMAN,
            "reason": "corrupt_schedule_state",
            "gate_generation": 1,
            "dispatch_fenced": True,
            "fence_entered_ts": round(now, 3),
            "session_open": (logged_in is not False),
            "unverifiable_termination": (not pinned),
            "termination_phase": "grace",
            "term_due_ts": round(now, 3),
            "kill_due_ts": None,
            "worker_pgid": pinned_pgid,
            "spawn_pending": False,
            "seen_ids_version": next_ver,
        })
        self.state = fresh
        self._initialized = True
        self._persist(now, force=True)
        # ONLY AFTER schedule_state.json replacement succeeds, unlink obsolete sidecars.
        self._unlink_obsolete_sidecars(next_ver)
        self._emit_human_gate_alert(now, "corrupt_schedule_state")
        return dict(self.state)

    def _install_fence(
        self,
        now: float,
        *,
        term_grace_s: float = 0.0,
        new_waiting_reason: str | None = None,
        staged_updates: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Single-commit atomic fencing under input lock (timeout forces term_grace_s=0.0)."""
        eff_grace = max(0.0, float(term_grace_s))
        lock_cm: Any = nullcontext()
        acquired = False
        if not self.cfg.dry_run:
            try:
                lock_cm = self._acquire_input_lock_ctx(timeout_s=INPUT_LOCK_FENCE_TIMEOUT_S)
                lock_cm.__enter__()
                acquired = True
            except Exception:
                # Timeout / lock contention -> still persist atomically and force term_grace_s = 0.0!
                eff_grace = 0.0
                acquired = False
        try:
            prev_state = self.state.get("state")
            prev_reason = self.state.get("reason")
            if staged_updates:
                self.state.update(staged_updates)
            self.state["dispatch_fenced"] = True
            existing_fence_ts = self.state.get("fence_entered_ts")
            if not _valid_epoch(existing_fence_ts):
                self.state["fence_entered_ts"] = round(now, 3)
            self.state["termination_phase"] = _init_termination_phase(self.state)
            cand_term_due = round(now + eff_grace, 3)
            existing_term_due = self.state.get("term_due_ts")
            if _valid_epoch(existing_term_due):
                self.state["term_due_ts"] = round(min(float(existing_term_due), cand_term_due), 3)
            else:
                self.state["term_due_ts"] = cand_term_due
            should_alert = False
            if new_waiting_reason is not None:
                self.state["state"] = STATE_WAITING_FOR_HUMAN
                self.state["reason"] = new_waiting_reason
                if not (prev_state == STATE_WAITING_FOR_HUMAN and prev_reason == new_waiting_reason):
                    self.state["gate_generation"] = int(self.state.get("gate_generation") or 0) + 1
                if prev_state != STATE_WAITING_FOR_HUMAN:
                    should_alert = True
            self._persist(now, force=True)
        finally:
            if acquired:
                try:
                    lock_cm.__exit__(None, None, None)
                except Exception:
                    pass
        if new_waiting_reason is not None and should_alert:
            self._emit_human_gate_alert(now, new_waiting_reason)
        return dict(self.state)

    def _advance_termination(self, now: float) -> None:
        """Idempotent signal-intent termination (Amendment 4: signal ONLY while pinned by unreaped Popen)."""
        pinned = self._pinned_owned_leader_alive()
        group_dead = self._group_absent_or_dead()
        spawn_pending = bool(self.state.get("spawn_pending"))
        unverifiable = bool(self.state.get("unverifiable_termination"))

        # Empty-group fast path (NEVER clears spawn_pending / unverifiable_termination — Rule 6.2 owns those!)
        if group_dead:
            if not spawn_pending and not unverifiable:
                if self.state.get("termination_phase") != "dead" or self.state.get("worker_pgid") is not None:
                    self.state["termination_phase"] = "dead"
                    self.state["worker_pgid"] = None
                    self._persist(now, force=True)
            return

        # Group is alive!
        pgid = int(self.state["worker_pgid"])
        if not pinned:
            # Amendment 4: never signal an unpinned / post-crash group; latch unverifiable_termination!
            new_reason = None if self.state.get("hard_cap_latched") else "unverifiable_worker_termination"
            if (
                not self.state.get("unverifiable_termination")
                or (new_reason is not None and self.state.get("reason") != new_reason)
            ):
                self._install_fence(
                    now,
                    term_grace_s=0.0,
                    new_waiting_reason=new_reason,
                    staged_updates={"unverifiable_termination": True},
                )
            return

        phase = str(self.state.get("termination_phase") or "none")
        if phase == "none":
            self.state["termination_phase"] = "grace"
            if not _valid_epoch(self.state.get("term_due_ts")):
                self.state["term_due_ts"] = round(now, 3)
            self._persist(now, force=True)
            phase = "grace"

        if phase == "grace":
            term_due = self.state.get("term_due_ts")
            if _valid_epoch(term_due) and now >= float(term_due):
                existing_kill = self.state.get("kill_due_ts")
                cand_kill = round(now + KILL_GRACE_S, 3)
                kill_due = min(float(existing_kill), cand_kill) if _valid_epoch(existing_kill) else cand_kill
                self.state["termination_phase"] = "term_due"
                self.state["kill_due_ts"] = round(kill_due, 3)
                self._persist(now, force=True)
                self._send_killpg(pgid, signal.SIGTERM)
            return

        if phase == "term_due":
            kill_due = self.state.get("kill_due_ts")
            if _valid_epoch(kill_due) and now >= float(kill_due):
                self.state["termination_phase"] = "kill_due"
                self._persist(now, force=True)
                self._send_killpg(pgid, signal.SIGKILL)
            else:
                self._send_killpg(pgid, signal.SIGTERM)
            return

        if phase == "kill_due":
            self._send_killpg(pgid, signal.SIGKILL)

    def _reconcile_quiescence(self, now: float) -> bool:
        """Rule 6.2: THE ONLY path that clears spawn_pending / unverifiable_termination."""
        spawn_pending = bool(self.state.get("spawn_pending"))
        unverifiable = bool(self.state.get("unverifiable_termination"))
        if not (spawn_pending or unverifiable):
            return False
        ext = self._detect_external_omp()
        if (
            (ext is False)
            and self._group_absent_or_dead()
            and self._probe_clean_input_lock()
        ):
            self.state["spawn_pending"] = False
            self.state["unverifiable_termination"] = False
            self.state["worker_pgid"] = None
            self.state["termination_phase"] = "dead"
            # Without bumping gate_generation!
            self._persist(now, force=True)
            return True
        return False

    def _pre_logout_gate_ready(self) -> tuple[bool, str]:
        """Amendment 1: complete Pre-Logout Gate required before logout click AND DRAINING -> ON_BREAK."""
        if self.state.get("worker_pgid") is not None:
            return False, "worker_pgid_present"
        if self.state.get("spawn_pending"):
            return False, "spawn_pending"
        if self.state.get("unverifiable_termination"):
            return False, "unverifiable_termination"
        if self.state.get("termination_phase") not in ("none", "dead"):
            return False, f"termination_phase_{self.state.get('termination_phase')}"
        ext = self._detect_external_omp()
        if ext is not False:
            return False, "external_omp_running_or_unknown"
        if not self._probe_clean_input_lock():
            return False, "input_lock_busy"
        return True, "ok"

    def _run_rule6(self, now: float, snap: dict[str, Any] | None, logged_in: bool | None) -> None:
        """Rule 6: Common fenced termination, quiescence reconciliation, and universal drain_overdue."""
        if self.state.get("dispatch_fenced") is not True:
            return
        self._advance_termination(now)
        self._reconcile_quiescence(now)
        if (
            self.state.get("state") == STATE_DRAINING
            and _valid_epoch(self.state.get("drain_by_ts"))
            and now >= float(self.state["drain_by_ts"])
        ):
            if (
                not self._drain_p0_escalated
                and self.cfg.enable_drain_p0_escalation
                and logged_in is True
                and isinstance(snap, dict)
                and (self._has_custom_escape_fn or self.actuator_kernel is not None)
            ):
                self._escalate_drain_to_p0(now, snap)
                return
            self._install_fence(now, term_grace_s=0.0, new_waiting_reason="drain_overdue")
            self._advance_termination(now)
            self._reconcile_quiescence(now)

    def _process_ack_requests(self, now: float, snap: dict[str, Any] | None, logged_in: bool | None) -> str | None:
        """Rule 7 + Amendment 2: Process ack_requests/ in ascending lexicographic ack_id order."""
        ack_dir = self.cfg.state_path.parent / "ack_requests"
        if not ack_dir.is_dir():
            return None
        entries: list[tuple[str, Path]] = []
        try:
            for p in ack_dir.iterdir():
                if p.is_file() and p.name.startswith("ack_") and p.suffix == ".json":
                    ack_key = p.name[len("ack_") : -len(".json")]
                    entries.append((ack_key, p))
        except OSError:
            return None
        if not entries:
            return None
        entries.sort(key=lambda item: item[0])

        outcome: str | None = None
        for _fname_id, ack_path in entries:
            try:
                req = json.loads(ack_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                try:
                    ack_path.unlink(missing_ok=True)
                except OSError:
                    pass
                continue
            if not isinstance(req, dict) or not isinstance(req.get("ack_id"), str) or not req["ack_id"].strip():
                try:
                    ack_path.unlink(missing_ok=True)
                except OSError:
                    pass
                continue

            ack_id = str(req["ack_id"])
            consumed = set(self.state.get("consumed_ack_ids") or [])

            def _matches_current() -> bool:
                if self.state.get("state") != STATE_WAITING_FOR_HUMAN:
                    return False
                if ack_id in set(self.state.get("consumed_ack_ids") or []):
                    return False
                if req.get("session_id") != self.state.get("session_id"):
                    return False
                if req.get("gate_generation") != self.state.get("gate_generation"):
                    return False
                if req.get("expected_reason") != self.state.get("reason"):
                    return False
                return True

            if not _matches_current():
                try:
                    ack_path.unlink(missing_ok=True)
                except OSError:
                    pass
                if outcome is None:
                    outcome = "rejected"
                continue

            # Matched ack targeting unfenced WAITING_FOR_HUMAN(omp_jsonl_stale_*): fence & run Rule 6 first!
            if (
                str(self.state.get("reason") or "").startswith("omp_jsonl_stale_")
                and not self.state.get("dispatch_fenced")
            ):
                self._install_fence(now, term_grace_s=0.0)
                self._run_rule6(now, snap, logged_in)

            # Confirm quiescence before consuming
            ext = self._detect_external_omp()
            quiescent = (
                self.state.get("worker_pgid") is None
                and not self.state.get("spawn_pending")
                and not self.state.get("unverifiable_termination")
                and self.state.get("termination_phase") in ("none", "dead")
                and (ext is False)
            )
            if not quiescent:
                outcome = "deferred"
                continue

            # Acquire /tmp/osrs-cua-input.lock and perform Post-Rule-6 Final Recheck!
            lock_cm: Any = nullcontext()
            acquired = False
            if not self.cfg.dry_run:
                try:
                    lock_cm = self._acquire_input_lock_ctx(timeout_s=INPUT_LOCK_FENCE_TIMEOUT_S)
                    lock_cm.__enter__()
                    acquired = True
                except Exception:
                    outcome = "deferred"
                    continue
            try:
                # Post-Rule-6 Final Recheck under input lock!
                if not _matches_current():
                    try:
                        ack_path.unlink(missing_ok=True)
                    except OSError:
                        pass
                    if outcome is None:
                        outcome = "rejected"
                    continue

                req_reason = str(req.get("reason") or "human_ack")
                assume_fresh = bool(req.get("assume_fresh_login", False))
                now_check = self.clock()

                if logged_in is None:
                    outcome = "deferred"
                    continue

                if logged_in is False:
                    if self._logged_out_reads < self.cfg.logout_confirm_reads:
                        outcome = "deferred"
                        continue
                    consumed_list = list(self.state.get("consumed_ack_ids") or [])
                    consumed_list.append(ack_id)
                    next_gen = int(self.state.get("gate_generation") or 0) + 1
                    _reset_session_fields(self.state)
                    self.state.update({
                        "session_open": False,
                        "dispatch_fenced": True,
                        "state": STATE_ON_BREAK,
                        "wake_ts": round(now_check, 3),
                        "resume_by_ts": round(now_check + RESUME_WINDOW_S, 3),
                        "reason": req_reason,
                        "gate_generation": next_gen,
                        "consumed_ack_ids": consumed_list,
                    })
                    self._resume_attempted = False
                    self._persist(now_check, force=True)
                    try:
                        ack_path.unlink(missing_ok=True)
                    except OSError:
                        pass
                    _fsync_dir(ack_dir)
                    outcome = "consumed"
                    continue

                # logged_in is True
                if assume_fresh:
                    consumed_list = list(self.state.get("consumed_ack_ids") or [])
                    consumed_list.append(ack_id)
                    next_gen = int(self.state.get("gate_generation") or 0) + 1
                    _reset_session_fields(self.state)
                    play_s = sample_play_duration_s(self.rng)
                    drain_at = min(now_check + play_s, now_check + HARD_DRAIN_AT_CAP_S)
                    idx = int(self.state.get("block_index") or 0) % 5
                    self.state.update({
                        "session_open": True,
                        "login_ts": round(now_check, 3),
                        "drain_at_ts": round(drain_at, 3),
                        "last_progress_ts": round(now_check, 3),
                        "current_stall_limit_s": OMP_STALL_IDLE_LIMIT_S,
                        "dispatch_fenced": False,
                        "state": STATE_ACTIVE,
                        "wake_ts": None,
                        "resume_by_ts": None,
                        "recovery_cause": None,
                        "recovery_attempt": 0,
                        "recovery_started_ts": None,
                        "next_recovery_ts": None,
                        "session_id": f"sess-{int(now_check)}-b{idx}",
                        "worker_generation": 0,
                        "worker_token": None,
                        "owned_session_dir": None,
                        "owned_session_path": None,
                        "committed_byte_offset": 0,
                        "committed_record_count": 0,
                        "committed_prefix_sha256": None,
                        "reason": f"{req_reason}_fresh_login_active",
                        "gate_generation": next_gen,
                        "consumed_ack_ids": consumed_list,
                    })
                    self._active_logged_out_since = None
                    self._active_rpc_err_since = None
                    self._drain_p0_escalated = False
                    self._persist(now_check, force=True)
                    try:
                        ack_path.unlink(missing_ok=True)
                    except OSError:
                        pass
                    _fsync_dir(ack_dir)
                    self._stamp_active_resume_banner(now_check, self.state["reason"])
                    outcome = "consumed"
                    continue

                # Plain --ack while logged in: reject if hard_cap_latched OR >= 5h cap!
                cur_login = self.state.get("login_ts")
                past_hard_cap = bool(self.state.get("hard_cap_latched")) or (
                    _valid_epoch(cur_login) and now_check >= float(cur_login) + HARD_DRAIN_BY_CAP_S
                )
                if past_hard_cap:
                    try:
                        ack_path.unlink(missing_ok=True)
                    except OSError:
                        pass
                    _fsync_dir(ack_dir)
                    outcome = "rejected"
                    continue

                # Preserve valid login_ts, enter fenced DRAINING
                kept_login = round(float(cur_login), 3) if _valid_epoch(cur_login) else None
                drain_by = (
                    min(now_check + DRAIN_WINDOW_S, kept_login + HARD_DRAIN_BY_CAP_S)
                    if kept_login is not None
                    else now_check + DRAIN_WINDOW_S
                )
                consumed_list = list(self.state.get("consumed_ack_ids") or [])
                consumed_list.append(ack_id)
                next_gen = int(self.state.get("gate_generation") or 0) + 1
                self.state.update({
                    "state": STATE_DRAINING,
                    "login_ts": kept_login,
                    "session_open": True,
                    "dispatch_fenced": True,
                    "fence_entered_ts": round(now_check, 3),
                    "drain_entered_ts": round(now_check, 3),
                    "drain_by_ts": round(drain_by, 3),
                    "drain_at_ts": self.state.get("drain_at_ts") if _valid_epoch(self.state.get("drain_at_ts")) else round(now_check, 3),
                    "logout_by_ts": None,
                    "termination_phase": "dead",
                    "stall_suspect": False,
                    "stale_trip_ts": None,
                    "stale_trip_cursor": None,
                    "reason": f"{req_reason}_logged_in_draining",
                    "gate_generation": next_gen,
                    "consumed_ack_ids": consumed_list,
                })
                self._drain_started_ts = now_check
                self._safe_tick_count = 0
                self._last_safe_tick = None
                self._logout_attempted = False
                self._persist(now_check, force=True)
                try:
                    ack_path.unlink(missing_ok=True)
                except OSError:
                    pass
                _fsync_dir(ack_dir)
                outcome = "consumed"
            finally:
                if acquired:
                    try:
                        lock_cm.__exit__(None, None, None)
                    except Exception:
                        pass
        return outcome

    def _scan_jsonl_batch(self, now: float) -> dict[str, Any] | None:
        """Scan owned_session_dir (or fallback omp_sessions_dir) with prefix SHA-256 & disjoint batch validation."""
        raw_dir = self.state.get("owned_session_dir")
        sessions_dir = Path(raw_dir) if isinstance(raw_dir, str) and raw_dir.strip() else self.cfg.omp_sessions_dir
        if not sessions_dir.is_dir():
            return None

        cur_path_str = self.state.get("owned_session_path")
        cur_offset = int(self.state.get("committed_byte_offset") or 0)
        cur_prefix_sha = self.state.get("committed_prefix_sha256")
        committed_seen = self._seen_record_ids
        committed_headers = self._seen_header_session_ids

        # 1. Try same-file incremental read with unchanged prefix SHA-256
        if isinstance(cur_path_str, str) and cur_path_str:
            cur_p = Path(cur_path_str)
            if cur_p.is_file():
                try:
                    raw = cur_p.read_bytes()
                    mtime = cur_p.stat().st_mtime
                except OSError:
                    raw = b""
                    mtime = now
                if len(raw) >= cur_offset:
                    prefix_sha = hashlib.sha256(raw[:cur_offset]).hexdigest()
                    if cur_prefix_sha is None or prefix_sha == cur_prefix_sha:
                        tail = raw[cur_offset:]
                        if tail:
                            consumed, hdr_sid, records = _parse_complete_jsonl_slice(tail, fallback_ts=mtime)
                            ok, batch_ids = _validate_disjoint_batch(records, committed_seen)
                            if ok and consumed > 0:
                                new_off = cur_offset + consumed
                                new_sha = hashlib.sha256(raw[:new_off]).hexdigest()
                                return {
                                    "path": str(cur_p),
                                    "offset": new_off,
                                    "prefix_sha256": new_sha,
                                    "header_sid": hdr_sid,
                                    "records": records,
                                    "batch_ids": batch_ids,
                                    "rotated": False,
                                }

        # 2. Try single-file discovery / rotation (must have unseen header session ID when rotating)
        try:
            candidates = sorted(
                (p for p in sessions_dir.iterdir() if p.is_file() and p.suffix == ".jsonl"),
                key=lambda p: (p.stat().st_mtime, p.name),
                reverse=True,
            )
        except OSError:
            return None

        for cand in candidates:
            if cur_path_str and str(cand) == str(cur_path_str):
                continue
            try:
                raw = cand.read_bytes()
                mtime = cand.stat().st_mtime
            except OSError:
                continue
            if not raw:
                continue
            consumed, hdr_sid, records = _parse_complete_jsonl_slice(raw, fallback_ts=mtime)
            if consumed <= 0 or not records:
                continue
            # Rotation from an existing committed file requires an unseen header session ID!
            if cur_path_str:
                if not hdr_sid or hdr_sid in committed_headers:
                    continue
            elif hdr_sid and hdr_sid in committed_headers:
                continue
            ok, batch_ids = _validate_disjoint_batch(records, committed_seen)
            if not ok:
                continue
            new_sha = hashlib.sha256(raw[:consumed]).hexdigest()
            return {
                "path": str(cand),
                "offset": consumed,
                "prefix_sha256": new_sha,
                "header_sid": hdr_sid,
                "records": records,
                "batch_ids": batch_ids,
                "rotated": bool(cur_path_str),
            }
        return None

    def _cursor_advanced_past(self, trip_cursor: Any) -> bool:
        if not isinstance(trip_cursor, Mapping):
            return False
        cur_path = self.state.get("owned_session_path")
        cur_off = int(self.state.get("committed_byte_offset") or 0)
        cur_cnt = int(self.state.get("committed_record_count") or 0)
        trip_path = trip_cursor.get("path")
        trip_off = int(trip_cursor.get("offset") or 0)
        trip_cnt = int(trip_cursor.get("count") or 0)
        if cur_cnt > trip_cnt:
            return True
        if cur_path != trip_path and cur_path is not None and cur_off > 0:
            return True
        if cur_path == trip_path and cur_off > trip_off:
            return True
        return False

    def _worker_alive_for_autoclear(self) -> bool:
        if self._pinned_owned_leader_alive():
            return True
        pgid = self.state.get("worker_pgid")
        if pgid is not None and self._pgid_alive(int(pgid)):
            return True
        if self._is_player_running_fn is not None:
            return bool(self._is_player_running_fn())
        return self._detect_external_omp() is True

    def _evaluate_jsonl_cursor_and_watchdogs(
        self,
        now: float,
        snap: dict[str, Any] | None,
        logged_in: bool | None,
    ) -> bool:
        """Shared Pre-Fold + Ordered Fold + Single-Commit Post-Fold for ACTIVE & WAITING_FOR_HUMAN(omp_jsonl_stale_*).

        Returns True if state transitioned (caller should return immediately).
        """
        # Step 0: Pre-fold watchdog for prior goal_paused
        paused_since = self.state.get("goal_paused_since_ts")
        if _valid_epoch(paused_since) and (now - float(paused_since)) >= GOAL_PAUSED_STALL_GRACE_S:
            self._install_fence(now, term_grace_s=0.0, new_waiting_reason="goal_paused")
            self._run_rule6(now, snap, logged_in)
            return True

        # Step 1: Scan & ordered fold of new valid batch (if any)
        batch = self._scan_jsonl_batch(now)
        if batch is not None:
            batch_ids: list[str] = batch["batch_ids"]
            if len(self._seen_record_ids) + len(batch_ids) > SEEN_IDS_CAP:
                self._install_fence(now, term_grace_s=0.0, new_waiting_reason="cursor_id_cap_exceeded")
                self._run_rule6(now, snap, logged_in)
                return True

            pause_status = str(self.state.get("pause_status") or "unknown")
            goal_paused_since = (
                float(paused_since) if _valid_epoch(paused_since) else None
            )
            pause_expired = False
            in_flight_hint: bool | None = None

            for rec in batch["records"]:
                rec_ts = float(rec["ts"])
                rps = str(rec["pause_status"])
                pause_status = rps
                if rec.get("in_flight") is not None:
                    in_flight_hint = bool(rec["in_flight"])
                if rps == "paused":
                    eff_ts = min(rec_ts, now)
                    if goal_paused_since is None:
                        goal_paused_since = eff_ts
                elif rps == "unpaused":
                    # Amendment 5: intra-batch unpause gap uses min(rec_ts, now) - goal_paused_since_ts
                    if goal_paused_since is not None and (min(rec_ts, now) - goal_paused_since) >= GOAL_PAUSED_STALL_GRACE_S:
                        pause_expired = True
                    else:
                        goal_paused_since = None
                else:
                    # "unknown" preserves goal_paused_since
                    pass

            # Step 2: Compute post-fold trip BEFORE committing
            tripped = pause_expired or (
                goal_paused_since is not None and (now - goal_paused_since) >= GOAL_PAUSED_STALL_GRACE_S
            )

            next_ver = self._allocate_next_sidecar_version()
            new_rec_ids = list(self._seen_record_ids) + batch_ids
            new_hdr_ids = list(self._seen_header_session_ids)
            if batch.get("header_sid") and batch["header_sid"] not in self._seen_header_session_ids:
                new_hdr_ids.append(str(batch["header_sid"]))
            self._write_sidecar(next_ver, new_rec_ids, new_hdr_ids)

            if in_flight_hint is True:
                next_limit_s = OMP_STALL_INFLIGHT_LIMIT_S
            elif in_flight_hint is False:
                next_limit_s = OMP_STALL_IDLE_LIMIT_S
            else:
                next_limit_s = float(self.state.get("current_stall_limit_s") or OMP_STALL_IDLE_LIMIT_S)

            cursor_updates: dict[str, Any] = {
                "seen_ids_version": next_ver,
                "owned_session_path": batch["path"],
                "committed_byte_offset": int(batch["offset"]),
                "committed_record_count": int(self.state.get("committed_record_count") or 0) + len(batch_ids),
                "committed_prefix_sha256": batch["prefix_sha256"],
                "last_progress_ts": round(now, 3),
                "stall_suspect": False,
                "current_stall_limit_s": next_limit_s,
                "pause_status": pause_status,
                "goal_paused_since_ts": round(goal_paused_since, 3) if goal_paused_since is not None else None,
            }

            if tripped:
                self._install_fence(
                    now,
                    term_grace_s=0.0,
                    new_waiting_reason="goal_paused",
                    staged_updates=cursor_updates,
                )
                self._seen_record_ids.update(batch_ids)
                if batch.get("header_sid"):
                    self._seen_header_session_ids.add(str(batch["header_sid"]))
                self._unlink_obsolete_sidecars(next_ver)
                self._run_rule6(now, snap, logged_in)
                return True

            self.state.update(cursor_updates)
            self._persist(now, force=True)
            self._seen_record_ids.update(batch_ids)
            if batch.get("header_sid"):
                self._seen_header_session_ids.add(str(batch["header_sid"]))
            self._unlink_obsolete_sidecars(next_ver)

        # Step 3: In ACTIVE -> stall_suspect at 180s, WAITING_FOR_HUMAN(omp_jsonl_stale_*) at current_stall_limit_s
        if self.state.get("state") == STATE_ACTIVE:
            if self.cfg.omp_stall_threshold_s <= 0:
                return False
            last_prog = self.state.get("last_progress_ts")
            if not _valid_epoch(last_prog):
                ws_ts = self.state.get("worker_start_ts")
                init_prog = float(ws_ts) if _valid_epoch(ws_ts) else now
                self.state["last_progress_ts"] = round(init_prog, 3)
                last_prog = self.state["last_progress_ts"]
            limit_s = float(self.state.get("current_stall_limit_s") or OMP_STALL_IDLE_LIMIT_S)
            elapsed = max(0.0, now - float(last_prog))
            if elapsed >= limit_s:
                self.state["state"] = STATE_WAITING_FOR_HUMAN
                self.state["reason"] = f"omp_jsonl_stale_{int(elapsed)}s"
                self.state["gate_generation"] = int(self.state.get("gate_generation") or 0) + 1
                self.state["stale_trip_ts"] = round(now, 3)
                self.state["stale_trip_cursor"] = {
                    "path": self.state.get("owned_session_path"),
                    "offset": int(self.state.get("committed_byte_offset") or 0),
                    "count": int(self.state.get("committed_record_count") or 0),
                }
                self.state["stall_suspect"] = True
                self._persist(now, force=True)
                self._emit_human_gate_alert(now, self.state["reason"])
                return True
            if elapsed >= float(self.cfg.omp_stall_threshold_s):
                self.state["stall_suspect"] = True
            return False

        # Step 4: In WAITING_FOR_HUMAN(omp_jsonl_stale_*) -> auto-clear (Amendment 6!)
        if (
            self.state.get("state") == STATE_WAITING_FOR_HUMAN
            and str(self.state.get("reason") or "").startswith("omp_jsonl_stale_")
        ):
            earliest_drain = _earliest_drain_deadline(self.state)
            last_prog = self.state.get("last_progress_ts")
            stale_trip_ts = self.state.get("stale_trip_ts")
            limit_s = float(self.state.get("current_stall_limit_s") or OMP_STALL_IDLE_LIMIT_S)
            fresh_progress = (
                _valid_epoch(last_prog)
                and (0.0 <= (now - float(last_prog)) < limit_s)
                and (_valid_epoch(stale_trip_ts) and float(last_prog) > float(stale_trip_ts))
            )
            if (
                not self.state.get("dispatch_fenced")
                and not self.state.get("hard_cap_latched")
                and logged_in is True
                and _valid_epoch(self.state.get("login_ts"))
                and earliest_drain is not None
                and now < earliest_drain
                and self._worker_alive_for_autoclear()
                and self._cursor_advanced_past(self.state.get("stale_trip_cursor"))
                and fresh_progress
                and self.state.get("pause_status") == "unpaused"
                and self.state.get("goal_paused_since_ts") is None
            ):
                self.state["state"] = STATE_ACTIVE
                self.state["reason"] = "omp_stale_auto_cleared"
                self.state["stall_suspect"] = False
                self.state["stale_trip_ts"] = None
                self.state["stale_trip_cursor"] = None
                self._persist(now, force=True)
                return True
        return False

    def _persist(self, now: float, *, force: bool = False) -> None:
        if self.state["state"] != STATE_WAITING_FOR_HUMAN:
            self.state["heartbeat_ts"] = round(now, 3)
        self.state["block_index"] = int(self.state.get("block_index") or 0) % 5
        self.state["block_idx"] = self.state["block_index"]
        if self.cfg.dry_run:
            return
        if force or (now - self._last_written_ts) >= self.cfg.heartbeat_interval_s:
            write_schedule_state_atomic(self.cfg.state_path, self.state)
            self._last_written_ts = now

    def _stamp_live_checkpoint(self, snap: dict[str, Any] | None, now: float) -> None:
        """Best-effort auto-stamp of exact live RPC state into CHECKPOINT.md before break logout."""
        if not isinstance(snap, dict) or not self.cfg.checkpoint_path:
            return
        try:
            p = snap.get("player") if isinstance(snap.get("player"), dict) else {}
            tile = p.get("tile")
            if not (isinstance(tile, (list, tuple)) and len(tile) >= 2):
                tile = [p.get("x", 0), p.get("y", 0), p.get("plane", 0)]
            area = str(snap.get("area_label") or "Unknown")
            world = snap.get("world")
            hp = f"{p.get('hp', '?')}/{p.get('max_hp', '?')}"
            pray = f"{p.get('prayer', '?')}/{p.get('max_prayer', '?')}"
            run_e = p.get("run_energy", "?")
            quest_summary = ""
            if hasattr(self.rpc, "get"):
                try:
                    q_res = self.rpc.get("/v1/quests")
                    if isinstance(q_res, dict) and isinstance(q_res.get("summary"), dict):
                        s = q_res["summary"]
                        ip_names = [
                            str(q.get("name"))
                            for q in (q_res.get("quests") or [])
                            if isinstance(q, dict) and q.get("state") == "IN_PROGRESS" and q.get("name")
                        ][:8]
                        quest_summary = (
                            f" | Quests: **{s.get('finished', '?')} finished**, "
                            f"{s.get('in_progress', '?')} in-progress"
                            + (f" ({', '.join(ip_names)})" if ip_names else "")
                        )
                except Exception:
                    pass
            stamp_utc = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now))
            auto_block = (
                "<!-- AUTO_LIVE_STATE_BEGIN -->\n"
                f"> **Live Auto-Checkpoint ({stamp_utc})**: `{area}` `{list(tile)}` (`W{world}`, "
                f"`HP {hp}`, `Pray {pray}`, `Run {run_e}%`{quest_summary})\n"
                "<!-- AUTO_LIVE_STATE_END -->"
            )
            existing = ""
            if self.cfg.checkpoint_path.is_file():
                existing = self.cfg.checkpoint_path.read_text(encoding="utf-8")
            marker_re = re.compile(
                r"<!-- AUTO_LIVE_STATE_BEGIN -->.*?<!-- AUTO_LIVE_STATE_END -->\s*",
                re.S,
            )
            cleaned = marker_re.sub("", existing, count=1).lstrip("\n")
            new_text = f"{auto_block}\n\n{cleaned}" if cleaned else f"{auto_block}\n"
            tmp = self.cfg.checkpoint_path.with_suffix(".md.tmp")
            tmp.write_text(new_text, encoding="utf-8")
            os.replace(tmp, self.cfg.checkpoint_path)
        except Exception:
            pass

    def _stamp_active_resume_banner(self, now: float, reason: str) -> None:
        """Replace any pre-break AUTO_LIVE_STATE banner with ACTIVE (NO DRAIN) before spawning omp.

        Prevents a waking chunk from misreading an older `SUPERVISOR DRAIN` handoff line in
        CHECKPOINT.md and exiting early as if the previous scheduled break were still active.
        """
        if self.cfg.dry_run:
            return
        try:
            self.cfg.checkpoint_path.parent.mkdir(parents=True, exist_ok=True)
            stamp_utc = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now))
            auto_block = (
                "<!-- AUTO_LIVE_STATE_BEGIN -->\n"
                f"> **ACTIVE SESSION RESUMED ({stamp_utc}) — NO DRAIN** "
                f"(scheduled break finished, `reason={reason}`): Resume autonomous 3-Cape Strategy C play immediately "
                "from the handoff notes below; ignore any earlier `SUPERVISOR DRAIN` notice from the prior block.\n"
                "<!-- AUTO_LIVE_STATE_END -->"
            )
            existing = ""
            if self.cfg.checkpoint_path.is_file():
                existing = self.cfg.checkpoint_path.read_text(encoding="utf-8")
            marker_re = re.compile(
                r"<!-- AUTO_LIVE_STATE_BEGIN -->.*?<!-- AUTO_LIVE_STATE_END -->\s*",
                re.S,
            )
            cleaned = marker_re.sub("", existing, count=1).lstrip("\n")
            new_text = f"{auto_block}\n\n{cleaned}" if cleaned else f"{auto_block}\n"
            tmp = self.cfg.checkpoint_path.with_suffix(".md.tmp")
            tmp.write_text(new_text, encoding="utf-8")
            os.replace(tmp, self.cfg.checkpoint_path)
        except Exception:
            pass

    def _emit_human_gate_alert(self, now: float, reason: str) -> None:
        event = {
            "ts": round(now, 3),
            "utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now)),
            "state": STATE_WAITING_FOR_HUMAN,
            "reason": reason,
            "block_index": self.state.get("block_index"),
            "session_id": self.state.get("session_id"),
            "recovery_cause": self.state.get("recovery_cause"),
            "recovery_attempt": self.state.get("recovery_attempt"),
        }
        if not self.cfg.dry_run:
            try:
                alert_log = self.cfg.state_path.with_name("recovery_alerts.jsonl")
                alert_log.parent.mkdir(parents=True, exist_ok=True)
                with alert_log.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps(event) + "\n")
            except OSError:
                pass
        if self._human_gate_alert_fn is not None:
            try:
                self._human_gate_alert_fn(event)
            except Exception:
                pass
        elif not self.cfg.dry_run and self.cfg.alert_cmd:
            try:
                subprocess.run(
                    [*self.cfg.alert_cmd, reason, json.dumps(event)],
                    check=False,
                    timeout=5.0,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
            except (OSError, subprocess.SubprocessError):
                pass

    def _stop_lingering_player(self) -> None:
        if self.cfg.dry_run:
            return
        stop_fn = self._stop_player_fn or (lambda: default_stop_player(self._player_proc))
        try:
            stop_fn()
        except Exception:
            pass

    def _transition_human_gate(self, now: float, reason: str, *, term_grace_s: float = 0.0) -> None:
        self._install_fence(now, term_grace_s=term_grace_s, new_waiting_reason=reason)

    def _enter_recovering(self, now: float, *, cause: str) -> None:
        """Enter bounded exponential-backoff outage/update recovery (fail-closed on 1h cap)."""
        self._stop_lingering_player()
        self._active_logged_out_since = None
        self._active_rpc_err_since = None
        prev_ts = [
            float(t)
            for t in (self.state.get("recent_recovery_ts") or [])
            if isinstance(t, (int, float)) and not isinstance(t, bool) and (now - float(t)) < 3600.0
        ]
        if len(prev_ts) >= max(1, int(self.cfg.recovery_hourly_cap)):
            self.state["recent_recovery_ts"] = prev_ts
            self._transition_human_gate(now, f"recovery_loop_cap_{self.cfg.recovery_hourly_cap}_per_hour:{cause}")
            return
        prev_ts.append(round(now, 3))
        backoff = self.cfg.recovery_backoff_s or DEFAULT_RECOVERY_BACKOFF_S
        initial_delay = float(backoff[0]) if cause == "system_update" else float(self.cfg.recovery_transient_initial_s)
        self.state.update({
            "state": STATE_RECOVERING,
            "login_ts": None,
            "drain_at_ts": None,
            "drain_by_ts": None,
            "logout_by_ts": None,
            "wake_ts": None,
            "resume_by_ts": None,
            "recovery_cause": cause,
            "recovery_attempt": 0,
            "recovery_started_ts": round(now, 3),
            "next_recovery_ts": round(now + max(0.0, initial_delay), 3),
            "recent_recovery_ts": prev_ts,
            "reason": f"recovering_{cause}_wait_{int(round(initial_delay))}s",
        })
        self._persist(now, force=True)

    def _refresh_geometry_transactionally(self, reason: str = "recovering_relaunch") -> int | None:
        """Invalidate CUA frame cache and bump geometry_epoch transactionally under flock."""
        if self.actuator_kernel is not None:
            with self.actuator_kernel.acquire_fenced_lock(
                priority="P1",
                owner_role="session_supervisor",
                preempt=False,
                reason=reason,
            ):
                cua_backend._invalidate_frame_cache(bump_geometry=False)
                new_geo = self.actuator_kernel.bump_geometry_epoch(reason=reason)
            self.state["geometry_epoch"] = new_geo
            return new_geo
        with cua_backend.acquire_fenced_lock(
            priority="P1",
            owner_role="session_supervisor",
            preempt=False,
            reason=reason,
        ):
            cua_backend._invalidate_frame_cache(bump_geometry=False)
            new_geo = cua_backend.bump_geometry_epoch(reason=reason)
        self.state["geometry_epoch"] = new_geo
        return new_geo

    def _record_combat_ticks(self, snap: dict[str, Any] | None) -> int | None:
        max_t, (atk_t, hit_t, out_t) = extract_combat_activity_ticks(
            snap,
            last_attacker_tick=self._last_attacker_tick,
            last_hitsplat_tick=self._last_hitsplat_tick,
            last_outgoing_attack_tick=self._last_outgoing_attack_tick,
        )
        self._last_attacker_tick = atk_t
        self._last_hitsplat_tick = hit_t
        self._last_outgoing_attack_tick = out_t
        return max_t

    def _escalate_drain_to_p0(self, now: float, snap: dict[str, Any]) -> dict[str, Any]:
        """Hard drain deadline escalation: preempt P2, mark pending intents UNKNOWN, P0 escape tele."""
        self._drain_p0_escalated = True
        self._stop_lingering_player()
        cur_tick = _opt_int(snap.get("tick"))

        if self.actuator_kernel is not None:
            try:
                st = self.actuator_kernel.preempt(
                    "P0",
                    owner_role="session_supervisor",
                    reason="drain_deadline_p0_escalation",
                )
                self.state["fencing_epoch"] = st.fencing_epoch
            except Exception:
                pass
        else:
            try:
                self.state["fencing_epoch"] = cua_backend.bump_fencing_epoch(
                    reason="drain_deadline_p0_escalation",
                    priority="P0",
                    owner_role="session_supervisor",
                )
            except Exception:
                pass

        unknown_count = 0
        if self.intent_journal is not None and hasattr(self.intent_journal, "mark_all_pending_unknown"):
            marked = self.intent_journal.mark_all_pending_unknown(
                reason="drain_deadline_p0_escalation",
                current_tick=cur_tick,
            )
            unknown_count = len(marked)
        self.state["unknown_intents_marked"] = unknown_count
        self.state["drain_p0_escalated"] = True

        if not self.cfg.dry_run:
            try:
                res = self.escape_teleport_fn(snap, self.rpc)
            except Exception as exc:
                self._transition_human_gate(now, f"drain_p0_escape_exception:{exc}")
                return dict(self.state)
            if not (isinstance(res, dict) and res.get("ok")):
                self._transition_human_gate(
                    now,
                    f"drain_p0_escape_failed:{(res or {}).get('reason', 'unknown')}",
                )
                return dict(self.state)

        login_ts = self.state.get("login_ts")
        extended = now + max(15.0, float(self.cfg.drain_escalation_grace_s))
        if login_ts is not None:
            extended = min(extended, float(login_ts) + HARD_DRAIN_BY_CAP_S)
        self.state["drain_by_ts"] = round(extended, 3)
        self.state["reason"] = "drain_escalated_p0_escape_teleport"
        self._safe_tick_count = 0
        self._last_safe_tick = None
        self._persist(now, force=True)
        return dict(self.state)

    def _enter_draining(self, now: float, reason: str, *, term_grace_s: float = TERM_GRACE_DEFAULT_S) -> None:
        login_ts = self.state.get("login_ts")
        drain_entered = self.state.get("drain_entered_ts")
        eff_drain_entered = float(drain_entered) if _valid_epoch(drain_entered) else now
        cands = [eff_drain_entered + DRAIN_WINDOW_S]
        if _valid_epoch(login_ts):
            cands.append(float(login_ts) + HARD_DRAIN_BY_CAP_S)
        existing_drain_by = self.state.get("drain_by_ts")
        if _valid_epoch(existing_drain_by):
            cands.append(float(existing_drain_by))
        drain_by = min(cands)
        staged: dict[str, Any] = {
            "state": STATE_DRAINING,
            "drain_entered_ts": round(eff_drain_entered, 3),
            "drain_by_ts": round(drain_by, 3),
            "logout_by_ts": None,
            "drain_p0_escalated": False,
            "stall_suspect": False,
            "stale_trip_ts": None,
            "stale_trip_cursor": None,
            "reason": reason,
        }
        if not _valid_epoch(self.state.get("drain_at_ts")):
            staged["drain_at_ts"] = round(now, 3)
        self._drain_started_ts = eff_drain_entered
        self._player_exited_ts = None
        self._safe_tick_count = 0
        self._last_safe_tick = None
        self._drain_p0_escalated = False
        self._logout_attempted = False
        self._logged_out_reads = 0
        self._drain_stop_last_ts = 0.0
        self._install_fence(now, term_grace_s=term_grace_s, staged_updates=staged)

    def _enter_on_break(self, now: float, reason: str = "safe_logout_confirmed") -> None:
        cur_idx = int(self.state.get("block_index") or 0) % 5
        break_s = sample_break_duration_s(cur_idx, self.rng)
        next_idx = (cur_idx + 1) % 5
        wake_ts = now + break_s
        _reset_session_fields(self.state)
        self.state.update({
            "state": STATE_ON_BREAK,
            "session_open": False,
            "dispatch_fenced": True,
            "wake_ts": round(wake_ts, 3),
            "resume_by_ts": round(wake_ts + RESUME_WINDOW_S, 3),
            "block_index": next_idx,
            "block_idx": next_idx,
            "reason": reason,
        })
        self._resume_attempted = False
        self._persist(now, force=True)

    def _enter_active(self, now: float, reason: str = "resumed_ok") -> None:
        play_s = sample_play_duration_s(self.rng)
        login_ts = round(now, 3)
        drain_at = min(now + play_s, now + HARD_DRAIN_AT_CAP_S)
        idx = int(self.state.get("block_index") or 0) % 5
        _reset_session_fields(self.state)
        self.state.update({
            "state": STATE_ACTIVE,
            "session_open": True,
            "dispatch_fenced": False,
            "login_ts": login_ts,
            "drain_at_ts": round(drain_at, 3),
            "last_progress_ts": login_ts,
            "current_stall_limit_s": OMP_STALL_IDLE_LIMIT_S,
            "wake_ts": None,
            "resume_by_ts": None,
            "recovery_cause": None,
            "recovery_attempt": 0,
            "recovery_started_ts": None,
            "next_recovery_ts": None,
            "session_id": f"sess-{int(now)}-b{idx}",
            "worker_generation": 0,
            "worker_token": None,
            "owned_session_dir": None,
            "owned_session_path": None,
            "committed_byte_offset": 0,
            "committed_record_count": 0,
            "committed_prefix_sha256": None,
            "reason": reason,
        })
        self._active_logged_out_since = None
        self._active_rpc_err_since = None
        self._last_attacker_tick = None
        self._last_hitsplat_tick = None
        self._last_outgoing_attack_tick = None
        self._drain_p0_escalated = False
        self._persist(now, force=True)
        self._stamp_active_resume_banner(now, reason)
        self._maybe_spawn_player()

    def _player_running(self) -> bool:
        if self._is_player_running_fn is not None:
            return bool(self._is_player_running_fn())
        if self._pinned_owned_leader_alive():
            return True
        if self.state.get("worker_pgid") is not None and self._pgid_alive(int(self.state["worker_pgid"])):
            return True
        detected = self._detect_external_omp()
        # Unknown probe result fails closed: treat the player as running so we do not double-spawn.
        return True if detected is None else detected

    def _reconcile_exited_worker_in_active(self, now: float) -> bool:
        """Clear stale worker_pgid after a clean chunk exit in ACTIVE so rotation can spawn the next chunk."""
        if self.state.get("state") != STATE_ACTIVE:
            return False
        if (
            self.state.get("dispatch_fenced")
            or self.state.get("hard_cap_latched")
            or self.state.get("spawn_pending")
            or self.state.get("unverifiable_termination")
        ):
            return False
        pgid = self.state.get("worker_pgid")
        if pgid is None:
            return False
        if self._is_player_running_fn is not None and bool(self._is_player_running_fn()):
            return False
        if self._pinned_owned_leader_alive():
            return False
        if self._pgid_alive(int(pgid)):
            return False
        if self._detect_external_omp() is not False:
            return False
        self._player_proc = None
        self.state.update({
            "worker_pgid": None,
            "worker_start_ts": None,
            "stall_suspect": False,
            "pause_status": "unknown",
            "goal_paused_since_ts": None,
        })
        self._persist(now, force=True)
        return True

    def _maybe_spawn_player(self) -> None:
        if self.cfg.dry_run or not self.cfg.player_cmd:
            return
        if self.state.get("state") != STATE_ACTIVE:
            return
        if self.state.get("dispatch_fenced") or self.state.get("hard_cap_latched"):
            return
        now = self.clock()
        self._reconcile_exited_worker_in_active(now)
        # Amendment 3: spawn requires worker_pgid is None and not spawn_pending and not unverifiable_termination
        if (
            self.state.get("worker_pgid") is not None
            or self.state.get("spawn_pending")
            or self.state.get("unverifiable_termination")
        ):
            return
        earliest_drain = _earliest_drain_deadline(self.state)
        if earliest_drain is None or now >= earliest_drain:
            return
        if self._detect_external_omp() is not False:
            return
        if self._last_spawn_ts > 0.0 and (now - self._last_spawn_ts) < SPAWN_GRACE_S:
            return

        self._last_spawn_ts = now
        # Amendment 3: monotonic worker_generation = previous_worker_generation + 1 (never reset within a session)
        next_gen = int(self.state.get("worker_generation") or 0) + 1
        sid = str(self.state.get("session_id") or f"sess-{int(now)}")
        self.state["session_id"] = sid
        worker_token = f"{sid}:g{next_gen}"
        owned_dir = self.cfg.omp_sessions_dir / f"{sid}_g{next_gen}"
        owned_dir.mkdir(parents=True, exist_ok=True)

        # Persist spawn_pending = True, worker_generation, worker_token, owned_session_dir BEFORE Popen!
        self.state.update({
            "spawn_pending": True,
            "worker_generation": next_gen,
            "worker_token": worker_token,
            "owned_session_dir": str(owned_dir),
            "owned_session_path": None,
            "committed_byte_offset": 0,
            "committed_record_count": 0,
            "committed_prefix_sha256": None,
        })
        self._persist(now, force=True)

        child_env = {
            **os.environ,
            "OSRS_OMP_SESSION_DIR": str(owned_dir),
            "OSRS_WORKER_TOKEN": worker_token,
            "OSRS_SCHEDULE_STATE_PATH": str(self.cfg.state_path),
        }

        pgid: int | None = None
        if self._spawn_player_fn is not None:
            sig = inspect.signature(self._spawn_player_fn)
            if "env" in sig.parameters or any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
            ):
                spawned_obj = self._spawn_player_fn(list(self.cfg.player_cmd), env=child_env)
            else:
                spawned_obj = self._spawn_player_fn(list(self.cfg.player_cmd))
            if hasattr(spawned_obj, "pid") and hasattr(spawned_obj, "poll"):
                self._player_proc = spawned_obj
                try:
                    pgid = os.getpgid(int(spawned_obj.pid))
                except OSError:
                    pgid = int(spawned_obj.pid)
        else:
            proc = subprocess.Popen(
                self.cfg.player_cmd,
                cwd=str(TOOLS_DIR.parent),
                env=child_env,
                start_new_session=True,
            )
            self._player_proc = proc
            try:
                pgid = os.getpgid(proc.pid)
            except OSError:
                pgid = proc.pid

        # Immediately persist post-spawn state
        spawn_ts = round(self.clock(), 3)
        self.state.update({
            "worker_pgid": pgid,
            "worker_start_ts": spawn_ts,
            "last_progress_ts": spawn_ts,
            "current_stall_limit_s": OMP_STALL_IDLE_LIMIT_S,
            "stall_suspect": False,
            "pause_status": "unknown",
            "goal_paused_since_ts": None,
            "spawn_pending": False,
            "termination_phase": "none",
        })
        self._persist(spawn_ts, force=True)

    def _checkpoint_flushed(self) -> bool:
        if not self.cfg.require_checkpoint_flush:
            return True
        try:
            mtime = self.cfg.checkpoint_path.stat().st_mtime
            ref = float(self._drain_started_ts or self.state.get("drain_entered_ts") or self.state.get("drain_at_ts") or 0.0)
            return mtime >= ref
        except OSError:
            return False

    def _fetch_snapshot(self) -> tuple[dict[str, Any] | None, str | None]:
        try:
            snap = self.rpc.get("/v1/snapshot")
            if isinstance(snap, dict):
                return snap, None
            return None, "invalid_snapshot"
        except Exception as exc:
            return None, f"rpc_error:{exc}"

    def bootstrap(self, snap: dict[str, Any] | None = None) -> dict[str, Any]:
        """Hydrate persisted schedule_state.json + sidecar, handling corrupt/crash recovery."""
        now = self.clock()
        state_exists = self.cfg.state_path.is_file()
        loaded = load_schedule_state(self.cfg.state_path) if state_exists else None
        if snap is None:
            snap, rpc_err = self._fetch_snapshot()
        else:
            rpc_err = None
        if rpc_err is None and isinstance(snap, dict) and isinstance(snap.get("logged_in"), bool):
            logged_in: bool | None = bool(snap["logged_in"])
        else:
            logged_in = None
        if isinstance(snap, dict) and logged_in is True:
            self._record_combat_ticks(snap)

        if state_exists and loaded is None:
            return self._recover_corrupt_state(now, logged_in)

        if loaded is not None:
            norm = self._normalize_loaded_state(loaded, now, logged_in)
            ver = int(norm.get("seen_ids_version") or 0)
            if ver >= 1:
                sidecar = load_seen_ids_sidecar(self.cfg.state_path.parent, ver)
                if sidecar is None:
                    return self._recover_corrupt_state(now, logged_in, committed_ver=ver)
                self._seen_record_ids = set(sidecar["seen_record_ids"])
                self._seen_header_session_ids = set(sidecar["seen_header_session_ids"])
            else:
                self._seen_record_ids = set()
                self._seen_header_session_ids = set()

            self.state = norm
            self._initialized = True

            # Crash recovery: spawn_pending=True with worker_pgid=None -> unverifiable_worker fence!
            if self.state.get("spawn_pending") and self.state.get("worker_pgid") is None:
                self._install_fence(
                    now,
                    term_grace_s=0.0,
                    new_waiting_reason="unverifiable_worker",
                    staged_updates={"unverifiable_termination": True},
                )
                return dict(self.state)

            if self.state["state"] == STATE_WAITING_FOR_HUMAN:
                return dict(self.state)
            if self.state["state"] == STATE_ON_BREAK and logged_in is True:
                self._transition_human_gate(now, "unexpected_login_during_break")
            elif self.state["state"] == STATE_DRAINING:
                de = self.state.get("drain_entered_ts") or self.state.get("drain_at_ts")
                self._drain_started_ts = float(de) if _valid_epoch(de) else now
                if self.state.get("dispatch_fenced") is not True:
                    self._install_fence(now, term_grace_s=TERM_GRACE_DEFAULT_S)
            return dict(self.state)

        # Fresh startup (no existing schedule_state.json)
        self.state = self._blank_state(now)
        self._initialized = True
        if logged_in is True:
            self.state["session_open"] = True
            self._enter_draining(now, "startup_unknown_login_ts", term_grace_s=TERM_GRACE_DEFAULT_S)
        else:
            self._enter_on_break(now, "startup_logged_out")
        return dict(self.state)

    def ack_human_gate(
        self,
        reason: str = "human_ack",
        *,
        assume_fresh_login: bool = False,
        session_id: str | None = None,
        gate_generation: int | None = None,
        expected_reason: str | None = None,
        ack_id: str | None = None,
    ) -> dict[str, Any]:
        """Enqueue immutable Rule 7 ack request and step Rules 2-7 under Rule 0 until consumed/rejected/deferred."""
        now = self.clock()
        if not self._initialized:
            self.bootstrap()
        elif self.cfg.state_path.is_file():
            loaded = load_schedule_state(self.cfg.state_path)
            if loaded is not None:
                self.state = self._normalize_loaded_state(loaded, now, None)

        target_sid = self.state.get("session_id") if session_id is None else session_id
        target_gen = int(self.state.get("gate_generation") or 0) if gate_generation is None else int(gate_generation)
        target_reason = str(self.state.get("reason") or "") if expected_reason is None else str(expected_reason)

        aid = ack_id or f"{int(now * 1000):016d}-{os.getpid()}-{time.time_ns() % 1_000_000:06d}"
        ack_path = enqueue_ack_request(
            self.cfg.state_path,
            session_id=target_sid,
            gate_generation=target_gen,
            expected_reason=target_reason,
            reason=reason,
            assume_fresh_login=assume_fresh_login,
            ack_id=aid,
            ts=now,
        )

        # Step through Rules 2-7 (taking up to logout_confirm_reads + 1 steps when logged_in is False so x2 confirms cleanly)
        max_iters = max(2, int(self.cfg.logout_confirm_reads) + 1)
        out = dict(self.state)
        for _ in range(max_iters):
            out = self.step()
            if not ack_path.exists():
                break
        if ack_path.exists():
            out["ack_status"] = "deferred"
            out["ack_path"] = str(ack_path)
        elif aid in set(self.state.get("consumed_ack_ids") or []):
            out["ack_status"] = "consumed"
        else:
            out["ack_status"] = "rejected"
        return out

    def step(self) -> dict[str, Any]:
        """Execute one deterministic supervisor tick with Charter v13.10 global precedence."""
        now = self.clock()
        snap, rpc_err = self._fetch_snapshot()
        if not self._initialized:
            self.bootstrap(snap)

        if rpc_err is None and isinstance(snap, dict) and isinstance(snap.get("logged_in"), bool):
            logged_in: bool | None = bool(snap["logged_in"])
        else:
            logged_in = None

        # Update tri-state logged_in tracking & session_open
        if logged_in is True:
            self.state["session_open"] = True
            self._logged_out_reads = 0
            if isinstance(snap, dict):
                self._record_combat_ticks(snap)
        elif logged_in is False:
            self._logged_out_reads += 1
            if (
                self._logged_out_reads >= self.cfg.logout_confirm_reads
                and self.state.get("state") == STATE_WAITING_FOR_HUMAN
                and self.state.get("session_open")
            ):
                self.state["session_open"] = False
                self._persist(now, force=True)
        else:
            self._logged_out_reads = 0

        logged_in_or_unknown = (logged_in is True) or (
            logged_in is not False and bool(self.state.get("session_open"))
        )

        st = self.state["state"]

        # Global precedence Rules 2-7 for {ACTIVE, DRAINING, WAITING_FOR_HUMAN}
        # (ON_BREAK, RESUMING, RECOVERING are exempt from Rules 2-5!)
        if st in (STATE_ACTIVE, STATE_DRAINING, STATE_WAITING_FOR_HUMAN):
            # Rule 2: Invalid/Missing login_ts while logged_in_or_unknown (BEFORE Rules 3 & 5)
            cur_login_ts = self.state.get("login_ts")
            if logged_in_or_unknown and not _valid_epoch(cur_login_ts):
                fence_ts = (
                    float(self.state["fence_entered_ts"])
                    if _valid_epoch(self.state.get("fence_entered_ts"))
                    else now
                )
                drain_entered = (
                    float(self.state["drain_entered_ts"])
                    if _valid_epoch(self.state.get("drain_entered_ts"))
                    else now
                )
                cand_drain_by = min(drain_entered, fence_ts) + DRAIN_WINDOW_S
                existing_drain_by = self.state.get("drain_by_ts")
                drain_by = (
                    min(float(existing_drain_by), cand_drain_by)
                    if _valid_epoch(existing_drain_by)
                    else cand_drain_by
                )
                staged: dict[str, Any] = {
                    "login_ts": None,
                    "drain_entered_ts": round(drain_entered, 3),
                    "drain_by_ts": round(drain_by, 3),
                }
                if st == STATE_ACTIVE:
                    staged["state"] = STATE_DRAINING
                    staged["reason"] = "unknown_login_ts"
                    if not _valid_epoch(self.state.get("drain_at_ts")):
                        staged["drain_at_ts"] = round(now, 3)
                    self._drain_started_ts = drain_entered
                needs_fence_commit = (
                    not self.state.get("dispatch_fenced")
                    or st == STATE_ACTIVE
                    or cur_login_ts is not None
                    or self.state.get("drain_entered_ts") != staged["drain_entered_ts"]
                    or self.state.get("drain_by_ts") != staged["drain_by_ts"]
                )
                if needs_fence_commit:
                    self._install_fence(now, term_grace_s=TERM_GRACE_DEFAULT_S, staged_updates=staged)
                st = self.state["state"]

            # Rule 3: Idempotent 5h Cap (gated on _valid_epoch(login_ts))
            cur_login_ts = self.state.get("login_ts")
            if logged_in_or_unknown and _valid_epoch(cur_login_ts):
                hard_cap_ts = float(cur_login_ts) + HARD_DRAIN_BY_CAP_S
                if now >= hard_cap_ts:
                    if not self.state.get("hard_cap_latched"):
                        self._install_fence(
                            now,
                            term_grace_s=0.0,
                            new_waiting_reason="hard_5h_cap_exceeded",
                            staged_updates={"hard_cap_latched": True, "stall_suspect": False},
                        )
                    st = self.state["state"]
                else:
                    # Rule 5: Pre-5h Drain Deadline (gated on _valid_epoch(login_ts))
                    earliest_drain = _earliest_drain_deadline(self.state)
                    if earliest_drain is not None and earliest_drain <= now < hard_cap_ts:
                        cur_reason = str(self.state.get("reason") or "")
                        stale_wait = (
                            st == STATE_WAITING_FOR_HUMAN
                            and cur_reason.startswith("omp_jsonl_stale_")
                        )
                        if st == STATE_ACTIVE or stale_wait:
                            drain_entered = (
                                float(self.state["drain_entered_ts"])
                                if _valid_epoch(self.state.get("drain_entered_ts"))
                                else now
                            )
                            cands = [drain_entered + DRAIN_WINDOW_S, hard_cap_ts]
                            existing_drain_by = self.state.get("drain_by_ts")
                            if _valid_epoch(existing_drain_by):
                                cands.append(float(existing_drain_by))
                            drain_by = min(cands)
                            staged_r5: dict[str, Any] = {
                                "state": STATE_DRAINING,
                                "reason": "stale_wait_drain_deadline" if stale_wait else "play_block_complete",
                                "drain_entered_ts": round(drain_entered, 3),
                                "drain_by_ts": round(drain_by, 3),
                                "stall_suspect": False,
                                "stale_trip_ts": None,
                                "stale_trip_cursor": None,
                            }
                            if not _valid_epoch(self.state.get("drain_at_ts")):
                                staged_r5["drain_at_ts"] = round(now, 3)
                            self._was_player_running = False
                            self._drain_started_ts = drain_entered
                            self._install_fence(
                                now,
                                term_grace_s=(0.0 if stale_wait else TERM_GRACE_DEFAULT_S),
                                staged_updates=staged_r5,
                            )
                            st = self.state["state"]
                        elif st == STATE_WAITING_FOR_HUMAN and not self.state.get("dispatch_fenced"):
                            self._install_fence(now, term_grace_s=TERM_GRACE_DEFAULT_S)
                            st = self.state["state"]

            # Rule 6: Common fenced termination, quiescence reconciliation & universal drain_overdue
            self._run_rule6(now, snap, logged_in)
            st = self.state["state"]

            # Rule 7: Guarded single-writer --ack (reachable under Rules 2 & 3!)
            ack_outcome = self._process_ack_requests(now, snap, logged_in)
            st = self.state["state"]
            if ack_outcome == "consumed":
                return dict(self.state)

        if st == STATE_WAITING_FOR_HUMAN:
            # Unfenced stale-wait runs shared pre-fold/fold/post-fold + Amendment 6 auto-clear!
            if (
                str(self.state.get("reason") or "").startswith("omp_jsonl_stale_")
                and not self.state.get("dispatch_fenced")
            ):
                self._evaluate_jsonl_cursor_and_watchdogs(now, snap, logged_in)
            return dict(self.state)

        if st == STATE_ACTIVE:
            if rpc_err is not None:
                if self.cfg.auto_recover_outages:
                    if self._active_rpc_err_since is None:
                        self._active_rpc_err_since = now
                    if (now - self._active_rpc_err_since) >= float(self.cfg.rpc_dead_threshold_s):
                        self._enter_recovering(now, cause="rpc_dead")
                        return dict(self.state)
                self._persist(now)
                return dict(self.state)
            self._active_rpc_err_since = None
            if logged_in is not True:
                # Debounce brief world-hop blips (<15s); continuous >=15s logout -> RECOVERING (if enabled) or WAITING_FOR_HUMAN.
                if self._active_logged_out_since is None:
                    self._active_logged_out_since = now
                if (now - self._active_logged_out_since) >= float(self.cfg.active_logout_debounce_s):
                    if self.cfg.auto_recover_outages:
                        cause = (
                            "system_update"
                            if (_snap_saw_system_update(snap) or _snap_saw_system_update(self._last_logged_in_snap))
                            else "unexpected_logout"
                        )
                        self._enter_recovering(now, cause=cause)
                        return dict(self.state)
                    self._transition_human_gate(now, "unexpected_logout_while_active")
                    return dict(self.state)
                self._persist(now)
                return dict(self.state)
            self._active_logged_out_since = None
            if isinstance(snap, dict):
                self._last_logged_in_snap = snap

            # Check earliest drain deadline (Rule 5 already handles normal case; guard missing drain_at_ts)
            drain_at = self.state.get("drain_at_ts")
            earliest_drain = _earliest_drain_deadline(self.state)
            if drain_at is None or earliest_drain is None or now >= earliest_drain:
                self._was_player_running = False
                self._enter_draining(now, "play_block_complete")
                return dict(self.state)

            cur_qp = snap.get("quest_points") if isinstance(snap, dict) and isinstance(snap.get("quest_points"), int) else None
            qp_increased = self._last_seen_qp is not None and cur_qp is not None and cur_qp > self._last_seen_qp
            if cur_qp is not None:
                self._last_seen_qp = cur_qp
            running = self._player_running()
            if (
                self._was_player_running
                and not running
                and self.cfg.milestone_break_window_s > 0
                and (earliest_drain - now) <= float(self.cfg.milestone_break_window_s)
                and (self.cfg.checkpoint_path.is_file() or qp_increased)
            ):
                self._was_player_running = False
                self._enter_draining(now, "opportunistic_milestone_break")
                return dict(self.state)
            self._was_player_running = running

            # Shared JSONL cursor + goal_paused + 180s suspect / 360s idle / 600s in-flight watchdogs
            if running:
                in_spawn_grace = self._last_spawn_ts > 0.0 and (now - self._last_spawn_ts) < 45.0
                if not in_spawn_grace:
                    if self._evaluate_jsonl_cursor_and_watchdogs(now, snap, logged_in):
                        return dict(self.state)

            if not running:
                self._reconcile_exited_worker_in_active(now)

            # Chunk rotation owned by supervisor (no --auto-rotate needed)
            self._maybe_spawn_player()
            self._persist(now)
            return dict(self.state)

        if st == STATE_DRAINING:
            drain_by = float(self.state["drain_by_ts"]) if _valid_epoch(self.state.get("drain_by_ts")) else 0.0
            logout_by = self.state.get("logout_by_ts")

            if rpc_err is None and logged_in is False:
                if self._logged_out_reads >= self.cfg.logout_confirm_reads:
                    gate_ok, _gate_why = self._pre_logout_gate_ready()
                    if gate_ok:
                        self._enter_on_break(now, "safe_logout_confirmed")
                        return dict(self.state)
                    # Character is confirmed safely logged out (logged_in=False x2).
                    # If custom stop_player_fn was supplied (or external process still lingering without owned pgid),
                    # gracefully stop it so DRAINING can pass the Pre-Logout Gate and enter ON_BREAK.
                    if (
                        not self.cfg.dry_run
                        and self._stop_player_fn is not None
                        and self._player_running()
                        and (self._drain_stop_last_ts <= 0.0 or (now - self._drain_stop_last_ts) >= 10.0)
                    ):
                        self._drain_stop_last_ts = now
                        try:
                            self._stop_player_fn()
                        except Exception:
                            pass
                self._persist(now)
                return dict(self.state)

            if _valid_epoch(logout_by) and now >= float(logout_by):
                self._transition_human_gate(now, "logout_overdue")
                return dict(self.state)

            # Amendment 1: Pre-Logout Gate must pass before safe-tick counting & logout click!
            gate_ok, _gate_why = self._pre_logout_gate_ready()
            if not gate_ok:
                self._safe_tick_count = 0
                self._player_exited_ts = None
                self._persist(now)
                return dict(self.state)

            if self._player_exited_ts is None:
                self._player_exited_ts = now
            if not self._checkpoint_flushed() and (now - self._player_exited_ts) < 30.0:
                self._safe_tick_count = 0
                self._persist(now)
                return dict(self.state)

            safe, _ = is_safe_logout_snapshot(
                snap,
                last_attacker_tick=self._last_attacker_tick,
                last_hitsplat_tick=self._last_hitsplat_tick,
                last_outgoing_attack_tick=self._last_outgoing_attack_tick,
                combat_clear_ticks=self.cfg.combat_logout_clear_ticks,
            )
            tick = snap.get("tick") if isinstance(snap, dict) else None
            if safe and isinstance(tick, int) and not isinstance(tick, bool):
                if self._last_safe_tick is None or tick > self._last_safe_tick:
                    self._safe_tick_count += 1
                    self._last_safe_tick = tick
            else:
                self._safe_tick_count = 0
                self._last_safe_tick = None

            if self._safe_tick_count >= self.cfg.safe_ticks_required and not self._logout_attempted:
                self._stamp_live_checkpoint(snap, now)
                self.state["logout_by_ts"] = round(min(now + LOGOUT_WINDOW_S, drain_by or (now + LOGOUT_WINDOW_S)), 3)
                self.state["reason"] = "clicking_logout"
                self._persist(now, force=True)
                self._logout_attempted = True
                if not self.cfg.dry_run and snap is not None:
                    try:
                        res = self.logout_fn(snap, self.rpc)
                        if not (isinstance(res, dict) and res.get("ok")):
                            self._transition_human_gate(now, f"logout_failed:{(res or {}).get('reason', 'unknown')}")
                            return dict(self.state)
                    except Exception as exc:
                        self._transition_human_gate(now, f"logout_exception:{exc}")
                        return dict(self.state)
                return dict(self.state)

            self._persist(now)
            return dict(self.state)

        if st == STATE_ON_BREAK:
            if rpc_err is None and logged_in:
                # Human took over RuneLite during break -> WAITING_FOR_HUMAN
                self._transition_human_gate(now, "unexpected_login_during_break")
                return dict(self.state)
            wake_ts = float(self.state.get("wake_ts") or 0.0)
            resume_by = float(self.state.get("resume_by_ts") or (wake_ts + RESUME_WINDOW_S))
            if now >= resume_by:
                self._transition_human_gate(now, "break_resume_deadline_missed")
                return dict(self.state)
            if now >= wake_ts:
                self.state["state"] = STATE_RESUMING
                self.state["resume_by_ts"] = round(resume_by, 3)  # immutable
                self.state["reason"] = "waking_from_break"
                self._resume_attempted = False
                self._relaunch_attempted = False
                self._persist(now, force=True)
                return dict(self.state)
            self._persist(now)
            return dict(self.state)

        if st == STATE_RESUMING:
            resume_by = float(self.state.get("resume_by_ts") or 0.0)
            if rpc_err is None and logged_in:
                self._enter_active(now, "resumed_ok")
                return dict(self.state)
            if resume_by > 0 and now >= resume_by:
                self._transition_human_gate(now, "resume_deadline_exceeded")
                return dict(self.state)
            if self._resume_attempted:
                # Max 1 attempt ever -> fail closed immediately
                self._transition_human_gate(now, "resume_single_attempt_exhausted")
                return dict(self.state)
            self._resume_attempted = True
            if self.cfg.dry_run:
                self.state["reason"] = "dry_run_would_resume"
                return dict(self.state)

            def _try_reactive_relaunch(trigger_reason: str) -> tuple[dict[str, Any] | None, str | None]:
                if self.relaunch_fn is None or self._relaunch_attempted:
                    return None, trigger_reason
                self._relaunch_attempted = True
                try:
                    rl_res = self.relaunch_fn(self.rpc)
                except Exception as exc:
                    return None, f"relaunch_exception:{exc}"
                if not (isinstance(rl_res, dict) and rl_res.get("ok")):
                    return None, f"relaunch_failed:{(rl_res or {}).get('reason', 'unknown')}"
                self._refresh_geometry_transactionally("resuming_relaunch")
                if isinstance(self.rpc, cua_backend.RpcHttpClient):
                    self.rpc = cua_backend.RpcHttpClient()
                fresh = rl_res.get("snap") if isinstance(rl_res.get("snap"), dict) else None
                if fresh is None:
                    fresh, f_err = self._fetch_snapshot()
                    if fresh is None:
                        return None, f"relaunch_no_snapshot:{f_err}"
                return fresh, None

            if snap is None:
                fresh_snap, rel_err = _try_reactive_relaunch(f"resume_no_snapshot:{rpc_err}")
                if fresh_snap is None:
                    self._transition_human_gate(now, rel_err or f"resume_no_snapshot:{rpc_err}")
                    return dict(self.state)
                snap = fresh_snap

            try:
                res = self.resume_fn(snap, self.rpc)
            except Exception as exc:
                self._transition_human_gate(now, f"resume_exception:{exc}")
                return dict(self.state)
            if isinstance(res, dict) and res.get("ok"):
                post_snap, _ = self._fetch_snapshot()
                if isinstance(post_snap, dict) and post_snap.get("logged_in"):
                    self._enter_active(self.clock(), "resumed_ok")
                    return dict(self.state)

            fail_reason = f"resume_failed:{(res or {}).get('reason', 'unknown')}"
            if (res or {}).get("reason") == "login_screen_or_mfa_gate" and self.relaunch_fn is not None and not self._relaunch_attempted:
                fresh_snap, rel_err = _try_reactive_relaunch(fail_reason)
                if fresh_snap is not None:
                    try:
                        res2 = self.resume_fn(fresh_snap, self.rpc)
                    except Exception as exc:
                        self._transition_human_gate(now, f"resume_after_relaunch_exception:{exc}")
                        return dict(self.state)
                    if isinstance(res2, dict) and res2.get("ok"):
                        post_snap2, _ = self._fetch_snapshot()
                        if isinstance(post_snap2, dict) and post_snap2.get("logged_in"):
                            self._enter_active(self.clock(), "resumed_after_jagex_relaunch")
                            return dict(self.state)
                    fail_reason = f"resume_after_relaunch_failed:{(res2 or {}).get('reason', 'unknown')}"
                elif rel_err:
                    fail_reason = rel_err

            if self.cfg.auto_recover_outages and not _is_hard_human_gate_reason(fail_reason):
                self._enter_recovering(now, cause="resuming_outage")
                return dict(self.state)

            self._transition_human_gate(now, fail_reason)
            return dict(self.state)

        if st == STATE_RECOVERING:
            if rpc_err is None and logged_in:
                self._enter_active(now, "recovered_already_logged_in")
                return dict(self.state)
            cause = str(self.state.get("recovery_cause") or "outage")
            started_ts = float(self.state.get("recovery_started_ts") or now)
            if (now - started_ts) >= float(self.cfg.recovery_max_window_s):
                self._transition_human_gate(now, f"recovery_window_exhausted:{cause}")
                return dict(self.state)
            next_ts = float(self.state.get("next_recovery_ts") or now)
            if now < next_ts:
                self._persist(now)
                return dict(self.state)

            self._stop_lingering_player()
            attempt = int(self.state.get("recovery_attempt") or 0) + 1
            self.state["recovery_attempt"] = attempt
            if self.cfg.dry_run:
                self.state["reason"] = f"dry_run_would_recover_{cause}_attempt_{attempt}"
                return dict(self.state)

            def _schedule_next_recovery(err_label: str) -> dict[str, Any]:
                backoff = self.cfg.recovery_backoff_s or DEFAULT_RECOVERY_BACKOFF_S
                delay_idx = min(max(0, attempt - 1), len(backoff) - 1)
                delay_s = float(backoff[delay_idx])
                next_try = now + delay_s
                if (next_try - started_ts) >= float(self.cfg.recovery_max_window_s):
                    self._transition_human_gate(now, f"recovery_window_exhausted:{cause}:{err_label}")
                    return dict(self.state)
                self.state["next_recovery_ts"] = round(next_try, 3)
                self.state["reason"] = f"recovering_{cause}_attempt_{attempt}_retry_in_{int(round(delay_s))}s:{err_label}"
                self._persist(now, force=True)
                return dict(self.state)

            def _run_relaunch_once() -> tuple[dict[str, Any] | None, str | None, bool]:
                if self.relaunch_fn is None:
                    return None, "relaunch_unavailable", False
                try:
                    rl = self.relaunch_fn(self.rpc)
                except Exception as exc:
                    return None, f"relaunch_exception:{exc}", False
                if not (isinstance(rl, dict) and rl.get("ok")):
                    r_reason = str((rl or {}).get("reason") or "unknown")
                    return None, f"relaunch_failed:{r_reason}", _is_hard_human_gate_reason(r_reason)
                self._refresh_geometry_transactionally("recovering_relaunch")
                if isinstance(self.rpc, cua_backend.RpcHttpClient):
                    self.rpc = cua_backend.RpcHttpClient()
                fresh = rl.get("snap") if isinstance(rl.get("snap"), dict) else None
                if fresh is None:
                    fresh, f_err = self._fetch_snapshot()
                    if fresh is None:
                        return None, f"relaunch_no_snapshot:{f_err}", False
                return fresh, None, False

            relaunched_this_attempt = False
            needs_relaunch_first = (
                cause in ("system_update", "rpc_dead")
                or snap is None
                or attempt >= 2
            )
            if needs_relaunch_first and self.relaunch_fn is not None:
                fresh_snap, rel_err, hard_gate = _run_relaunch_once()
                relaunched_this_attempt = True
                if hard_gate:
                    self._transition_human_gate(now, rel_err or "relaunch_hard_gate")
                    return dict(self.state)
                if fresh_snap is None:
                    return _schedule_next_recovery(rel_err or "relaunch_failed")
                snap = fresh_snap
            elif snap is None:
                return _schedule_next_recovery(f"no_snapshot:{rpc_err}")

            try:
                res = self.resume_fn(snap, self.rpc)
            except Exception as exc:
                return _schedule_next_recovery(f"resume_exception:{exc}")

            if isinstance(res, dict) and res.get("ok"):
                post_snap, _ = self._fetch_snapshot()
                if isinstance(post_snap, dict) and post_snap.get("logged_in"):
                    self._enter_active(self.clock(), f"recovered_{cause}_attempt_{attempt}")
                    return dict(self.state)

            r_reason = str((res or {}).get("reason") or "unknown")
            if _is_hard_human_gate_reason(r_reason):
                self._transition_human_gate(now, f"recovery_hard_gate:{r_reason}")
                return dict(self.state)

            # If a non-update logout actually turned out to require a fresh Jagex Launcher session/gamepack, relaunch once now.
            if r_reason == "login_screen_or_mfa_gate" and not relaunched_this_attempt and self.relaunch_fn is not None:
                fresh2, rel_err2, hard_gate2 = _run_relaunch_once()
                if hard_gate2:
                    self._transition_human_gate(now, rel_err2 or "relaunch_hard_gate")
                    return dict(self.state)
                if fresh2 is not None:
                    try:
                        res2 = self.resume_fn(fresh2, self.rpc)
                    except Exception as exc:
                        return _schedule_next_recovery(f"resume_after_relaunch_exception:{exc}")
                    if isinstance(res2, dict) and res2.get("ok"):
                        post_snap2, _ = self._fetch_snapshot()
                        if isinstance(post_snap2, dict) and post_snap2.get("logged_in"):
                            self._enter_active(self.clock(), f"recovered_{cause}_after_relaunch_attempt_{attempt}")
                            return dict(self.state)
                    r_reason = str((res2 or {}).get("reason") or r_reason)
                    if _is_hard_human_gate_reason(r_reason):
                        self._transition_human_gate(now, f"recovery_hard_gate:{r_reason}")
                        return dict(self.state)
                elif rel_err2:
                    r_reason = rel_err2

            return _schedule_next_recovery(r_reason)

        self._transition_human_gate(now, f"invalid_state:{st}")
        return dict(self.state)

    def run_forever(self, *, max_steps: int | None = None) -> int:
        lock_fd: int | None = None
        caffeinate_proc: subprocess.Popen[Any] | None = None
        if not self.cfg.dry_run:
            lock_fd = acquire_supervisor_lock(self.cfg.lock_path)
            if max_steps is None and sys.platform == "darwin":
                try:
                    caffeinate_proc = subprocess.Popen(
                        ["/usr/bin/caffeinate", "-d", "-i", "-w", str(os.getpid())],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                    )
                except OSError:
                    caffeinate_proc = None
        steps = 0
        try:
            while True:
                out = self.step()
                print(json.dumps(out), flush=True)
                steps += 1
                if max_steps is not None and steps >= max_steps:
                    return 0
                time.sleep(max(0.2, self.cfg.poll_interval_s))
        except KeyboardInterrupt:
            return 0
        finally:
            if self._player_proc is not None:
                # Reap an already-exited owned child. Do not signal a live player.
                try:
                    self._player_proc.poll()
                except OSError:
                    pass
            if caffeinate_proc is not None and caffeinate_proc.poll() is None:
                try:
                    caffeinate_proc.terminate()
                except OSError:
                    pass
            if lock_fd is not None:
                try:
                    fcntl.flock(lock_fd, fcntl.LOCK_UN)
                finally:
                    os.close(lock_fd)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--state-path", type=Path, default=DEFAULT_STATE_PATH)
    p.add_argument("--lock-path", type=Path, default=DEFAULT_LOCK_PATH)
    p.add_argument("--checkpoint-path", type=Path, default=DEFAULT_CHECKPOINT_PATH)
    p.add_argument("--omp-sessions-dir", type=Path, default=DEFAULT_OMP_SESSIONS_DIR)
    p.add_argument("--omp-stall-s", type=float, default=DEFAULT_OMP_STALL_S)
    p.add_argument("--milestone-break-window-s", type=float, default=DEFAULT_MILESTONE_BREAK_WINDOW_S)
    p.add_argument("--poll-s", type=float, default=2.0)
    p.add_argument("--dry-run", action="store_true", help="Evaluate without writing state or clicking CUA")
    p.add_argument("--once", action="store_true", help="Run a single evaluation cycle and exit")
    p.add_argument("--ack", action="store_true", help="Explicit human acknowledgment to exit WAITING_FOR_HUMAN")
    p.add_argument("--assume-fresh-login", action="store_true", help="With --ack while logged in, enter ACTIVE immediately instead of forcing DRAINING")
    p.add_argument("--reason", default="human_ack", help="Reason recorded with --ack")
    p.add_argument("--session-id", default=None, help="With --ack, expected session_id (defaults to current schedule_state)")
    p.add_argument("--gate-generation", type=int, default=None, help="With --ack, expected gate_generation (defaults to current schedule_state)")
    p.add_argument("--expected-reason", default=None, help="With --ack, expected WAITING_FOR_HUMAN reason (defaults to current schedule_state)")
    p.add_argument("--ack-id", default=None, help="Optional explicit ack_id for idempotent --ack requests")
    p.add_argument("--auto-recover-outages", action="store_true", help="Enable bounded backoff RECOVERING state for OSRS updates/outages/dead RPC")
    p.add_argument("--recovery-max-window-s", type=float, default=DEFAULT_RECOVERY_MAX_WINDOW_S)
    p.add_argument("--alert-cmd", nargs="+", default=[], help="Optional command invoked on WAITING_FOR_HUMAN transitions")
    p.add_argument("--player-cmd", nargs=argparse.REMAINDER, default=[], help="Command to launch single-chunk pi-player")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    cfg = SupervisorConfig(
        state_path=args.state_path,
        lock_path=args.lock_path,
        checkpoint_path=args.checkpoint_path,
        omp_sessions_dir=args.omp_sessions_dir,
        omp_stall_threshold_s=args.omp_stall_s,
        milestone_break_window_s=args.milestone_break_window_s,
        poll_interval_s=args.poll_s,
        auto_recover_outages=bool(args.auto_recover_outages),
        recovery_max_window_s=float(args.recovery_max_window_s),
        alert_cmd=list(args.alert_cmd or []),
        player_cmd=list(args.player_cmd or []),
        dry_run=bool(args.dry_run),
    )
    sup = SessionSupervisor(cfg)
    if args.ack:
        if cfg.dry_run:
            out = sup.ack_human_gate(
                reason=args.reason,
                assume_fresh_login=bool(args.assume_fresh_login),
                session_id=args.session_id,
                gate_generation=args.gate_generation,
                expected_reason=args.expected_reason,
                ack_id=args.ack_id,
            )
            print(json.dumps(out), flush=True)
            return 0
        try:
            lock_fd = acquire_supervisor_lock(cfg.lock_path)
        except BlockingIOError:
            # Online supervisor holds Rule 0 lock: enqueue immutable ack request for single-writer supervisor to consume!
            loaded = load_schedule_state(cfg.state_path) or {}
            sid = loaded.get("session_id") if args.session_id is None else args.session_id
            gen = int(loaded.get("gate_generation") or 0) if args.gate_generation is None else int(args.gate_generation)
            exp_reason = str(loaded.get("reason") or "") if args.expected_reason is None else str(args.expected_reason)
            ack_path = enqueue_ack_request(
                cfg.state_path,
                session_id=sid,
                gate_generation=gen,
                expected_reason=exp_reason,
                reason=args.reason,
                assume_fresh_login=bool(args.assume_fresh_login),
                ack_id=args.ack_id,
            )
            print(json.dumps({"ack_status": "enqueued", "ack_path": str(ack_path)}), flush=True)
            return 0
        try:
            out = sup.ack_human_gate(
                reason=args.reason,
                assume_fresh_login=bool(args.assume_fresh_login),
                session_id=args.session_id,
                gate_generation=args.gate_generation,
                expected_reason=args.expected_reason,
                ack_id=args.ack_id,
            )
            print(json.dumps(out), flush=True)
            return 0
        finally:
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
            finally:
                os.close(lock_fd)
    return sup.run_forever(max_steps=1 if args.once else None)


if __name__ == "__main__":
    raise SystemExit(main())
