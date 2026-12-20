"""Read-only loopback osrs-terminal HTTP client and cua-driver 0.64+ actuator backend.

Python 3.12 stdlib only. Never prints, logs, or exposes bearer tokens.
"""

from __future__ import annotations

import contextlib
import fcntl
import http.client
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Iterator, Mapping, Optional

_TOOLS_DIR = Path(__file__).resolve().parent
if str(_TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(_TOOLS_DIR))

try:
    from . import actuator_kernel
except ImportError:  # pragma: no cover - direct script execution
    import actuator_kernel  # type: ignore[no-redef]

DEFAULT_RPC_DISCOVERY_PATHS: tuple[Path, ...] = (
    Path.home()
    / "Library"
    / "Application Support"
    / "FreeRunescape"
    / "RuneLite Development"
    / ".runelite"
    / "osrs-terminal-rpc.json",
    Path.home() / ".runelite" / "osrs-terminal-rpc.json",
)
DEFAULT_CUA_BIN = Path.home() / ".local" / "bin" / "cua-driver"
DEFAULT_FRAME_CACHE = Path(tempfile.gettempdir()) / "osrs-cua-window-frame.json"
DEFAULT_INPUT_LOCK = Path(tempfile.gettempdir()) / "osrs-cua-input.lock"
DEFAULT_CUA_SESSION = "osrs-player"
_URGENT_SENTINEL_TTL_S = 3.0
_LOCK_STATE = threading.local()


def input_lock_path() -> Path:
    override = (os.environ.get("OSRS_CUA_INPUT_LOCK") or "").strip()
    return Path(override).expanduser() if override else DEFAULT_INPUT_LOCK


def epoch_state_path(epoch_path: Path | str | None = None) -> Path:
    return actuator_kernel.resolve_epoch_path(epoch_path)


def _compat_kernel(
    *,
    lock_path: Path | str | None = None,
    epoch_path: Path | str | None = None,
) -> actuator_kernel.ActuatorKernel:
    return actuator_kernel.ActuatorKernel(
        lock_path=lock_path if lock_path is not None else input_lock_path(),
        epoch_path=epoch_path if epoch_path is not None else epoch_state_path(),
    )


def get_fencing_epoch(*, epoch_path: Path | str | None = None) -> int:
    """Return current durable HID fencing_epoch (monotonic across preemptions/failovers)."""
    return actuator_kernel.read_epoch_state(epoch_state_path(epoch_path)).fencing_epoch


def bump_fencing_epoch(
    *,
    reason: str = "compat_bump",
    priority: actuator_kernel.Priority | int | str = actuator_kernel.Priority.P0,
    owner_role: str = "cua_backend",
    lock_path: Path | str | None = None,
    epoch_path: Path | str | None = None,
    timeout_s: float = 4.0,
) -> int:
    """Atomically bump fencing_epoch under kernel flock and return the new epoch."""
    state = _compat_kernel(lock_path=lock_path, epoch_path=epoch_path).preempt(
        priority,
        owner_role=owner_role,
        reason=reason,
        enforce_priority_order=False,
        timeout_s=timeout_s,
    )
    return state.fencing_epoch


def get_geometry_epoch(*, epoch_path: Path | str | None = None) -> int:
    """Return current durable window geometry_epoch."""
    return actuator_kernel.read_epoch_state(epoch_state_path(epoch_path)).geometry_epoch


def bump_geometry_epoch(
    *,
    reason: str = "window_refresh",
    lock_path: Path | str | None = None,
    epoch_path: Path | str | None = None,
    timeout_s: float = 2.0,
) -> int:
    """Atomically increment geometry_epoch under kernel flock and return the new epoch."""
    return _compat_kernel(lock_path=lock_path, epoch_path=epoch_path).bump_geometry_epoch(
        reason=reason,
        timeout_s=timeout_s,
    )


@contextlib.contextmanager
def acquire_fenced_lock(
    *,
    expected_epoch: int | None = None,
    expected_geometry_epoch: int | None = None,
    priority: actuator_kernel.Priority | int | str = "normal",
    owner_role: str = "cua_backend",
    preempt: bool = False,
    reason: str = "",
    lock_path: Path | str | None = None,
    epoch_path: Path | str | None = None,
    timeout_s: float = 4.0,
) -> Iterator[actuator_kernel.FencedLease]:
    """Acquire kernel flock with fencing_epoch / geometry_epoch enforcement inside the critical section."""
    kernel = _compat_kernel(lock_path=lock_path, epoch_path=epoch_path)
    with kernel.acquire_fenced_lock(
        expected_epoch=expected_epoch,
        expected_geometry_epoch=expected_geometry_epoch,
        priority=priority,
        owner_role=owner_role,
        preempt=preempt,
        reason=reason,
        timeout_s=timeout_s,
    ) as lease:
        yield lease


def urgent_lock_sentinel_path(lock_path: Path | None = None) -> Path:
    target = lock_path or input_lock_path()
    return target.with_name(f"{target.name}.urgent")


def last_input_lock_mtime(lock_path: Path | None = None) -> float | None:
    """Return wall-clock mtime (seconds) of the shared CUA input lock, or None if absent."""
    target = lock_path or input_lock_path()
    try:
        return float(target.stat().st_mtime)
    except OSError:
        return None


def _urgent_sentinel_active(sentinel: Path) -> bool:
    try:
        st = sentinel.stat()
    except OSError:
        return False
    return (time.time() - st.st_mtime) < _URGENT_SENTINEL_TTL_S


@contextlib.contextmanager
def acquire_input_lock(
    *,
    lock_path: Path | None = None,
    timeout_s: float = 4.0,
    priority: str = "normal",
    expected_epoch: int | None = None,
    expected_geometry_epoch: int | None = None,
    epoch_path: Path | str | None = None,
) -> Iterator[Path]:
    """Acquire shared cross-process fcntl lock serializing CUA clicks across player & combat_guard.

    When `priority == "urgent"` (used by combat_guard survival clicks and Tier-0 `rs pray`),
    posts a short-TTL urgent sentinel so normal callers yield the next lock slot immediately.
    Optionally enforces `expected_epoch` / `expected_geometry_epoch` inside the held flock
    through the Phase 1 tick-fenced Actuator compatibility shim.
    """
    target = lock_path or input_lock_path()
    prio = actuator_kernel.normalize_priority(priority)
    if expected_epoch is not None or expected_geometry_epoch is not None:
        with acquire_fenced_lock(
            expected_epoch=expected_epoch,
            expected_geometry_epoch=expected_geometry_epoch,
            priority=prio,
            lock_path=target,
            epoch_path=epoch_path,
            timeout_s=timeout_s,
        ):
            yield target
        return

    resolved = target.resolve()
    held_map = actuator_kernel._thread_held_paths()
    depth = getattr(_LOCK_STATE, "depth", 0)
    held_path = getattr(_LOCK_STATE, "path", None)
    if (depth > 0 and held_path == target) or held_map.get(resolved, 0) > 0:
        _LOCK_STATE.depth = depth + 1
        _LOCK_STATE.path = target
        held_map[resolved] = held_map.get(resolved, 0) + 1
        try:
            yield target
        finally:
            _LOCK_STATE.depth = depth
            _LOCK_STATE.path = held_path
            held_map[resolved] = max(0, held_map.get(resolved, 1) - 1)
            if held_map[resolved] <= 0:
                held_map.pop(resolved, None)
        return

    urgent = prio <= actuator_kernel.Priority.P1
    target.parent.mkdir(parents=True, exist_ok=True)
    sentinel = urgent_lock_sentinel_path(target)
    urgent_fd: int | None = None
    if urgent:
        try:
            urgent_fd = os.open(str(sentinel), os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
            os.write(urgent_fd, f"{os.getpid()}\n".encode("ascii"))
            os.close(urgent_fd)
            urgent_fd = None
        except OSError:
            if urgent_fd is not None:
                try:
                    os.close(urgent_fd)
                except OSError:
                    pass
                urgent_fd = None

    fd = os.open(str(target), os.O_CREAT | os.O_RDWR, 0o600)
    deadline = time.monotonic() + max(0.05, float(timeout_s))
    acquired = False
    try:
        while True:
            if not urgent and _urgent_sentinel_active(sentinel):
                if time.monotonic() < deadline:
                    time.sleep(0.02)
                    continue
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"Timed out after {timeout_s:.1f}s waiting for CUA input lock {target}")
                time.sleep(0.005 if urgent else 0.02)
        _LOCK_STATE.depth = 1
        _LOCK_STATE.path = target
        held_map[resolved] = 1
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
            _LOCK_STATE.depth = 0
            _LOCK_STATE.path = None
            held_map.pop(resolved, None)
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
_SESSION_TOOLS = frozenset({
    "get_window_state",
    "click",
    "right_click",
    "double_click",
    "drag",
    "move_cursor",
    "run_steps",
    "type_text",
    "press_key",
    "hotkey",
})
_CONTEXT_RETRY_REASONS = (
    "screenshot_context_missing",
    "window_never_read",
    "stale_capture_id",
    "window_id_not_found",
    "window_not_found",
    "not_found",
)
_WINDOW_GONE_REASONS = (
    "window_id_not_found",
    "window_not_found",
    "not_found",
)


def _cua_session() -> str:
    return (os.environ.get("OSRS_CUA_SESSION") or DEFAULT_CUA_SESSION).strip() or DEFAULT_CUA_SESSION


def default_delivery_mode() -> str:
    """Default to 'foreground' for Java AWT/Swing RuneLite; override with OSRS_CUA_DELIVERY_MODE."""
    mode = (os.environ.get("OSRS_CUA_DELIVERY_MODE") or "foreground").strip().lower()
    return "background" if mode == "background" else "foreground"


def no_focus_peekaboo_requested() -> bool:
    """True when caller explicitly requests zero-fronting background mode via Peekaboo 1px drag."""
    return (
        (os.environ.get("OSRS_CUA_DELIVERY_MODE") or "").strip().lower() == "background"
        and (os.environ.get("OSRS_CUA_NO_FOCUS") or "").strip() == "1"
    )


def _cua_bin() -> str | None:
    explicit = os.environ.get("CUA_DRIVER_BIN")
    if explicit:
        return explicit if Path(explicit).is_file() else None
    for candidate in (
        DEFAULT_CUA_BIN,
        Path("/opt/homebrew/bin/cua-driver"),
        Path("/Applications/CuaDriver.app/Contents/MacOS/cua-driver"),
    ):
        if candidate.is_file():
            return str(candidate)
    return shutil.which("cua-driver")


class RpcHttpClient:
    """Loopback-only HTTP client for RuneLiteRpcPlugin (reads 0600 discovery token in memory)."""

    def __init__(self, discovery_path: Path | None = None, timeout: float = 0.5) -> None:
        self._explicit_path = discovery_path
        self._timeout = max(0.2, float(timeout))
        self._port: int | None = None
        self._token: str = ""

    def _discover(self) -> bool:
        if self._port is not None and self._token:
            return True
        env_path = os.environ.get("OSRS_TERMINAL_RPC_JSON")
        candidates = (
            [self._explicit_path]
            if self._explicit_path is not None
            else ([Path(env_path).expanduser()] if env_path else list(DEFAULT_RPC_DISCOVERY_PATHS))
        )
        for path in candidates:
            try:
                if not path.is_file():
                    continue
                raw = json.loads(path.read_text(encoding="utf-8"))
                port = int(raw["port"])
                token = str(raw["token"]).strip()
                if token and 1 <= port <= 65535:
                    self._port = port
                    self._token = token
                    return True
            except (OSError, ValueError, KeyError, TypeError):
                continue
        return False

    def get(self, endpoint: str) -> dict[str, Any]:
        for attempt in range(2):
            if not self._discover():
                raise ValueError("RuneLite RPC discovery file unavailable")
            assert self._port is not None
            conn = http.client.HTTPConnection("127.0.0.1", self._port, timeout=self._timeout)
            try:
                conn.request(
                    "GET",
                    endpoint,
                    headers={"Authorization": f"Bearer {self._token}", "Accept": "application/json"},
                )
                resp = conn.getresponse()
                body = resp.read().decode("utf-8", errors="replace")
                if resp.status == 401 and attempt == 0:
                    self._port = None
                    self._token = ""
                    continue
                if resp.status != 200:
                    raise ValueError(f"RuneLite RPC HTTP {resp.status} on {endpoint}")
                data = json.loads(body)
                if not isinstance(data, dict):
                    raise ValueError(f"Unexpected RPC payload on {endpoint}")
                return data
            except (OSError, http.client.HTTPException):
                if attempt == 0:
                    self._port = None
                    self._token = ""
                    continue
                raise
            finally:
                conn.close()
        raise ValueError(f"RuneLite RPC failed on {endpoint}")

    def snapshot(self) -> dict[str, Any]:
        return self.get("/v1/snapshot")

    def player(self) -> dict[str, Any]:
        return self.get("/v1/player")

    def inventory(self) -> dict[str, Any]:
        return self.get("/v1/inventory")

    def menu(self) -> dict[str, Any]:
        return self.get("/v1/menu")

    def prayer(self) -> dict[str, Any]:
        return self.get("/v1/prayer")

    def spells(self) -> dict[str, Any]:
        return self.get("/v1/spells")

    def combat(self) -> dict[str, Any]:
        return self.get("/v1/combat")

    def equipment(self) -> dict[str, Any]:
        return self.get("/v1/equipment")

    def varbits(self, ids: list[int] | tuple[int, ...]) -> dict[str, Any]:
        joined = ",".join(str(int(i)) for i in ids)
        return self.get(f"/v1/varbits?ids={joined}")

    def ge(self) -> dict[str, Any]:
        return self.get("/v1/ge")

    def project(self, tiles: list[tuple[int, int, int]] | list[list[int]]) -> dict[str, Any]:
        parts = [f"{int(t[0])},{int(t[1])},{int(t[2])}" if len(t) >= 3 else f"{int(t[0])},{int(t[1])}" for t in tiles]
        return self.get(f"/v1/project?tiles={';'.join(parts)}")

    def entities(
        self,
        *,
        radius: int = 24,
        tile: list[int] | tuple[int, int, int] | None = None,
        name: str | None = None,
        kind: str | None = None,
    ) -> dict[str, Any]:
        import urllib.parse

        params = [f"radius={max(1, int(radius))}"]
        if tile is not None and len(tile) >= 3:
            params.append(f"tile={int(tile[0])},{int(tile[1])},{int(tile[2])}")
        if name:
            params.append(f"name={urllib.parse.quote(str(name))}")
        if kind:
            params.append(f"kind={urllib.parse.quote(str(kind))}")
        return self.get(f"/v1/entities?{'&'.join(params)}")

    def delta(self, settle_s: float = 0.05) -> dict[str, Any]:
        if settle_s > 0:
            time.sleep(settle_s)
        try:
            menu = self.menu()
        except (OSError, ValueError):
            return {"rpc_unavailable": True}
        m = menu.get("menu") or {}
        return {
            "tick": menu.get("tick"),
            "menu_open": bool(m.get("open")),
            "client_pointer": menu.get("client_pointer"),
            "first_action": m.get("first_action"),
            "last_selection": menu.get("last_selection"),
        }


def _format_cua_error(tool: str, detail: str) -> str:
    """Surface failing step error/code/reason cleanly without truncating behind run_steps observation."""
    try:
        parsed = json.loads(detail)
    except ValueError:
        return f"cua-driver {tool} failed: {detail[:1000]}"
    if isinstance(parsed, dict) and "failed_step" in parsed:
        summary: dict[str, Any] = {
            "executed": parsed.get("executed"),
            "failed_step": parsed.get("failed_step"),
        }
        for key in ("code", "reason", "error", "message", "hint"):
            if parsed.get(key) is not None:
                summary[key] = parsed[key]
        steps = parsed.get("steps")
        if isinstance(steps, list):
            idx = parsed.get("failed_step")
            if isinstance(idx, int) and 0 <= idx < len(steps):
                summary["step_detail"] = steps[idx]
            else:
                summary["steps"] = steps[-2:]
        return f"cua-driver {tool} failed: {json.dumps(summary, ensure_ascii=False)}"
    return f"cua-driver {tool} failed: {detail[:1000]}"


def call(tool: str, args: dict[str, Any] | None = None, *, timeout: float = 12.0, screenshot_out: str | None = None) -> dict[str, Any]:
    """Invoke one cua-driver MCP tool via `cua-driver call` and return parsed JSON."""
    binary = _cua_bin()
    if not binary:
        raise ValueError("cua-driver binary not found")
    payload = dict(args or {})
    if tool in _SESSION_TOOLS and "session" not in payload:
        payload["session"] = _cua_session()
    cmd = [binary, "call", tool, json.dumps(payload)]
    if screenshot_out:
        cmd.extend(["--screenshot-out-file", str(screenshot_out)])
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        raise ValueError(_format_cua_error(tool, detail))
    out = proc.stdout.strip()
    if not out:
        return {}
    data = json.loads(out)
    if isinstance(data, dict) and data.get("isError"):
        raise ValueError(f"cua-driver {tool} error: {data}")
    return data if isinstance(data, dict) else {"result": data}


def availability_detail(timeout: float = 4.0) -> tuple[bool, str | None]:
    """Return `(available, reason)` for cua-driver daemon reachability and macOS Accessibility."""
    binary = _cua_bin()
    if not binary:
        return False, "binary_not_found"
    try:
        perms = call("check_permissions", {}, timeout=timeout)
        if bool(perms.get("accessibility")):
            return True, None
        return False, f"accessibility_false:screen_recording={bool(perms.get('screen_recording'))}"
    except subprocess.TimeoutExpired:
        return False, f"timeout_{timeout}s"
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        detail = str(exc).strip().replace("\n", " ")
        return False, (detail[:180] if detail else type(exc).__name__)


def is_available(timeout: float = 4.0) -> bool:
    """Return True when cua-driver daemon responds and macOS Accessibility is granted."""
    available, _ = availability_detail(timeout=timeout)
    return available


def _matches_bounds(win_entry: dict[str, Any], expected_bounds: list[int] | None) -> bool:
    if not expected_bounds or len(expected_bounds) != 4:
        return True
    b = win_entry.get("bounds") or {}
    actual = [round(float(b.get(k, -1))) for k in ("x", "y", "width", "height")]
    return actual == list(expected_bounds)


def _load_frame_cache(cache_path: Path = DEFAULT_FRAME_CACHE) -> dict[str, Any] | None:
    try:
        if cache_path.is_file():
            data = json.loads(cache_path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        pass
    return None


def _save_frame_cache(entry: dict[str, Any], cache_path: Path = DEFAULT_FRAME_CACHE) -> None:
    try:
        with tempfile.NamedTemporaryFile("w", dir=cache_path.parent, delete=False, encoding="utf-8") as tmp:
            json.dump(entry, tmp)
            tmp_name = tmp.name
        os.chmod(tmp_name, 0o600)
        os.replace(tmp_name, cache_path)
    except OSError:
        pass


def _warm_window_state(
    pid: int,
    window_id: int,
    bounds: list[int] | None = None,
    *,
    title: str = "",
    cache_path: Path | None = None,
) -> dict[str, Any]:
    """Capture once to establish session screenshot context + capture_id in cua-driver."""
    target_cache = cache_path or DEFAULT_FRAME_CACHE
    state = call(
        "get_window_state",
        {
            "pid": pid,
            "window_id": window_id,
            "include_accessibility_tree": False,
            "include_screenshot": True,
            "session": _cua_session(),
        },
        timeout=8.0,
    )
    wb = state.get("window_bounds") or {}
    if not bounds:
        if isinstance(wb, dict) and all(k in wb for k in ("x", "y", "width", "height")):
            bounds = [round(float(wb[k])) for k in ("x", "y", "width", "height")]
        else:
            cached = _load_frame_cache(target_cache) or {}
            bounds = list(cached.get("bounds") or [0, 0, 765, 503])
    frame = {
        "pid": pid,
        "window_id": window_id,
        "title": title,
        "bounds": bounds,
        "screenshot_width": int(state.get("screenshot_width") or bounds[2]),
        "screenshot_height": int(state.get("screenshot_height") or bounds[3]),
        "capture_id": state.get("capture_id") or state.get("snapshot_id"),
        "session": _cua_session(),
    }
    try:
        frame["geometry_epoch"] = bump_geometry_epoch(reason="window_state_warmed")
    except (OSError, TimeoutError):
        pass
    _save_frame_cache(frame, target_cache)
    return frame


def _pid_alive(pid: Any) -> bool:
    try:
        pid_int = int(pid)
    except (TypeError, ValueError):
        return False
    if pid_int <= 0:
        return False
    try:
        os.kill(pid_int, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _invalidate_frame_cache(
    cache_path: Path = DEFAULT_FRAME_CACHE,
    *,
    bump_geometry: bool = True,
    epoch_path: Path | str | None = None,
) -> int | None:
    try:
        cache_path.unlink(missing_ok=True)
    except OSError:
        pass
    if bump_geometry:
        try:
            return bump_geometry_epoch(reason="frame_cache_invalidated", epoch_path=epoch_path)
        except (OSError, TimeoutError):
            return None
    return None


def _is_context_retry_error(exc: Exception) -> bool:
    msg = str(exc)
    return any(tok in msg for tok in _CONTEXT_RETRY_REASONS)


def _is_window_gone_error(exc: Exception) -> bool:
    msg = str(exc)
    return any(tok in msg for tok in _WINDOW_GONE_REASONS)


def resolve_runelite_window(rpc_snap: dict[str, Any] | None = None, cache_path: Path = DEFAULT_FRAME_CACHE) -> dict[str, Any]:
    """Resolve RuneLite (pid, window_id, bounds, screenshot frame) with session screenshot warming."""
    rpc_win = (rpc_snap or {}).get("window") or {}
    expected_bounds = rpc_win.get("window_bounds")
    cached = _load_frame_cache(cache_path)
    if cached and not _pid_alive(cached.get("pid")):
        _invalidate_frame_cache(cache_path)
        cached = None
    session_name = _cua_session()
    if (
        cached
        and expected_bounds
        and cached.get("bounds") == expected_bounds
        and cached.get("screenshot_width")
        and cached.get("screenshot_height")
        and cached.get("pid")
        and cached.get("window_id")
        and cached.get("capture_id")
        and cached.get("session") == session_name
    ):
        return cached

    raw = call("list_windows", {})
    windows = raw.get("result") if isinstance(raw.get("result"), list) else raw.get("windows", [])
    candidates = [
        w for w in windows
        if w.get("layer") == 0
        and w.get("is_on_screen")
        and str(w.get("title", "")).startswith("RuneLite")
        and "Inspector" not in str(w.get("title", ""))
    ]
    exact = [w for w in candidates if _matches_bounds(w, expected_bounds)] if expected_bounds else candidates
    matches = exact or candidates
    if len(matches) != 1:
        raise ValueError(f"Expected one visible RuneLite game window, found {len(matches)}")
    win = matches[0]
    b = win["bounds"]
    bounds = [round(float(b["x"])), round(float(b["y"])), round(float(b["width"])), round(float(b["height"]))]
    pid = int(win["pid"])
    wid = int(win["window_id"])

    if (
        cached
        and cached.get("pid") == pid
        and cached.get("window_id") == wid
        and cached.get("bounds") == bounds
        and cached.get("capture_id")
        and cached.get("session") == session_name
    ):
        return cached

    return _warm_window_state(pid, wid, bounds, title=win.get("title", ""), cache_path=cache_path)


def clamp_box_to_canvas(
    box: list[int] | tuple[int, int, int, int],
    rpc_win: Mapping[str, Any] | None,
    *,
    min_w: int = 8,
    min_h: int = 4,
) -> Optional[list[int]]:
    """Intersect `[x, y, w, h]` with live game canvas `[0, 0, cw, ch]`.

    Returns the clamped `[x, y, w, h]` if the intersection has at least `min_w x min_h`
    clickable pixels, else `None` (preventing `ValueError: Target box is outside the live game canvas`).
    """
    if not isinstance(box, (list, tuple)) or len(box) < 4:
        return None
    if not isinstance(rpc_win, Mapping):
        return [int(box[0]), int(box[1]), int(box[2]), int(box[3])]
    cs = rpc_win.get("canvas_size")
    if not isinstance(cs, (list, tuple)) or len(cs) < 2:
        return [int(box[0]), int(box[1]), int(box[2]), int(box[3])]
    cw, ch = int(cs[0]), int(cs[1])
    x1 = max(0, int(box[0]))
    y1 = max(0, int(box[1]))
    x2 = min(cw, int(box[0]) + int(box[2]))
    y2 = min(ch, int(box[1]) + int(box[3]))
    nw, nh = x2 - x1, y2 - y1
    if nw < min_w or nh < min_h:
        return None
    return [x1, y1, nw, nh]


def canvas_box_to_cua_xy(box: list[int] | tuple[int, int, int, int], rpc_win: dict[str, Any], frame: dict[str, Any]) -> list[int]:
    """Convert canvas [x, y, w, h] center to cua-driver window-local screenshot pixel [px, py]."""
    x, y, bw, bh = box
    if bw <= 0 or bh <= 0:
        raise ValueError("Control box must have positive width and height")
    cw, ch = rpc_win["canvas_size"]
    if not (0 <= x and x + bw <= cw and 0 <= y and y + bh <= ch):
        raise ValueError("Target box is outside the live game canvas")
    if rpc_win.get("stretched") is not False:
        raise ValueError("Unscaled RuneLite canvas required")
    origin = rpc_win.get("canvas_origin_in_window")
    if origin is None:
        origin = rpc_win.get("origin")
    if not isinstance(origin, (list, tuple)) or len(origin) < 2:
        raise ValueError("Missing canvas origin in window metadata")
    ox, oy = origin[0], origin[1]
    _, _, lw, lh = frame["bounds"]
    sw, sh = frame["screenshot_width"], frame["screenshot_height"]
    px = round((ox + x + bw / 2) * sw / lw)
    py = round((oy + y + bh / 2) * sh / lh)
    if not (0 <= px < sw and 0 <= py < sh):
        raise ValueError("Converted point outside RuneLite window bounds")
    return [px, py]


def window_px_to_cua_xy(x: int, y: int, frame: dict[str, Any], *, from_width: int | None = None, from_height: int | None = None) -> list[int]:
    """Convert window-local image/logical coordinates to cua-driver screenshot pixels."""
    sw, sh = frame["screenshot_width"], frame["screenshot_height"]
    fw = from_width or frame["bounds"][2]
    fh = from_height or frame["bounds"][3]
    px = round(x * sw / fw)
    py = round(y * sh / fh)
    if not (0 <= px < sw and 0 <= py < sh):
        raise ValueError("Point outside RuneLite window bounds")
    return [px, py]


def _build_single_click_step(
    x: int,
    y: int,
    *,
    button: str,
    max_x: int | None = None,
) -> dict[str, Any]:
    """Build a `run_steps` click/drag payload; right-clicks use 1px right-drag for Java AWT."""
    if button in ("right", "right-drag"):
        to_x = (x + 1) if (max_x is None or x + 1 < max_x) else max(0, x - 1)
        if to_x == x and x > 0:
            to_x = x - 1
        return {
            "tool": "drag",
            "args": {
                "button": "right",
                "from_x": x,
                "from_y": y,
                "to_x": to_x,
                "to_y": y,
                "steps": 2,
                "duration_ms": 80,
            },
        }
    if button == "double":
        return {"tool": "double_click", "args": {"x": x, "y": y, "post_action_wait": "none"}}
    return {"tool": "click", "args": {"x": x, "y": y, "button": "left", "post_action_wait": "none"}}


def _normalize_run_steps_effect(res: dict[str, Any]) -> dict[str, Any]:
    """Preserve top-level `effect` so direct `click()` callers see run_steps outcomes uniformly."""
    if "effect" in res:
        return res
    out = dict(res)
    steps = out.get("steps")
    msg = ""
    if isinstance(steps, list) and steps and isinstance(steps[0], dict):
        step_eff = steps[0].get("effect")
        if step_eff:
            out["effect"] = step_eff
            return out
        msg = str(steps[0].get("message") or "")
    low = msg.lower()
    if "not verified" in low or "unverifiable" in low:
        out["effect"] = "unverifiable"
    elif out.get("ok") is True or out.get("executed"):
        out["effect"] = "dispatched"
    return out


def _dispatch_click_once(
    pid: int,
    window_id: int,
    x: int,
    y: int,
    *,
    button: str,
    delivery_mode: str,
) -> dict[str, Any]:
    """Dispatch a single click through `run_steps` so foreground activation + pointer move hold on Java AWT."""
    session = _cua_session()
    payload: dict[str, Any] = {
        "pid": pid,
        "window_id": window_id,
        "session": session,
        "steps": [_build_single_click_step(x, y, button=button)],
        "delay_ms": 0,
        "delivery_mode": delivery_mode,
    }
    if delivery_mode == "foreground":
        payload["foreground_fallback"] = True
    with acquire_input_lock():
        return _normalize_run_steps_effect(call("run_steps", payload))


def click(
    pid: int,
    window_id: int,
    x: int,
    y: int,
    *,
    button: str = "left",
    delivery_mode: str | None = None,
) -> dict[str, Any]:
    """Execute one click/right-click/drag via cua-driver with auto-warm / re-resolve retry."""
    mode = delivery_mode or default_delivery_mode()
    try:
        return _dispatch_click_once(pid, window_id, x, y, button=button, delivery_mode=mode)
    except ValueError as exc:
        if not _is_context_retry_error(exc):
            raise
        if _is_window_gone_error(exc):
            _invalidate_frame_cache()
            fresh = resolve_runelite_window()
            return _dispatch_click_once(fresh["pid"], fresh["window_id"], x, y, button=button, delivery_mode=mode)
        _warm_window_state(pid, window_id)
        return _dispatch_click_once(pid, window_id, x, y, button=button, delivery_mode=mode)


def move_cursor_canvas(cx: int, cy: int, rpc_snap: dict[str, Any] | None = None) -> dict[str, Any]:
    """Move the shared osrs-player cursor to RuneLite canvas (cx, cy) in screen coordinates."""
    sx, sy = int(cx), int(cy)
    try:
        frame = resolve_runelite_window(rpc_snap=rpc_snap)
        bounds = frame.get("bounds")
        rpc_win = (rpc_snap or {}).get("window") or {}
        origin = rpc_win.get("canvas_origin_in_window") or rpc_win.get("origin") or [0, 0]
        if isinstance(bounds, (list, tuple)) and len(bounds) >= 2:
            wx, wy = float(bounds[0]), float(bounds[1])
            ox = float(origin[0]) if isinstance(origin, (list, tuple)) and len(origin) >= 2 else 0.0
            oy = float(origin[1]) if isinstance(origin, (list, tuple)) and len(origin) >= 2 else 0.0
            sx = int(round(wx + ox + float(cx)))
            sy = int(round(wy + oy + float(cy)))
    except Exception:
        pass
    with acquire_input_lock():
        return call("move_cursor", {"x": sx, "y": sy})


_KEY_ALIASES: dict[str, str] = {
    "arrowup": "up",
    "arrowdown": "down",
    "arrowleft": "left",
    "arrowright": "right",
    "up": "up",
    "down": "down",
    "left": "left",
    "right": "right",
    "enter": "return",
    "return": "return",
    "esc": "escape",
    "escape": "escape",
    "spacebar": "space",
    " ": "space",
    "del": "delete",
    "backspace": "delete",
}
_KEY_PULSE_MS = 120.0
_MAX_HOLD_PULSES = 32


def _normalize_key_name(raw_key: Any) -> str:
    text = str(raw_key)
    key = text.strip()
    if not key and text == " ":
        return "space"
    low = key.lower()
    if low in _KEY_ALIASES:
        return _KEY_ALIASES[low]
    if low.startswith("f") and low[1:].isdigit():
        return low
    if low in ("tab", "space", "delete", "home", "end", "pageup", "pagedown"):
        return low
    return key


def _key_repeat_count(step: dict[str, Any], *, max_steps: int) -> int:
    """Resolve bounded press_key pulse count from optional duration_ms / hold_ms / repeat."""
    cap = max(1, min(int(max_steps), _MAX_HOLD_PULSES))
    hold = step.get("duration_ms")
    if hold is None:
        hold = step.get("hold_ms")
    if hold is not None:
        try:
            hold_ms = float(hold)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"Invalid key duration_ms/hold_ms: {hold!r}") from exc
        if hold_ms < 0:
            raise ValueError("Key duration_ms/hold_ms must be non-negative")
        if hold_ms <= 0:
            return 1
        pulses = max(1, round(hold_ms / _KEY_PULSE_MS))
        if hold_ms >= 150:
            pulses = max(2, pulses)
        return min(pulses, cap)
    repeat = step.get("repeat")
    if repeat is not None:
        try:
            count = int(repeat)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"Invalid key repeat count: {repeat!r}") from exc
        if count < 1:
            raise ValueError("Key repeat count must be >= 1")
        return min(count, cap)
    return 1


def build_cua_steps(steps: list[dict[str, Any]], rpc_win: dict[str, Any], frame: dict[str, Any]) -> list[dict[str, Any]]:
    """Translate OSRS high-level steps into cua-driver `run_steps` payloads (up to 64)."""
    if not steps or len(steps) > 64:
        raise ValueError("batch-steps expects 1..64 steps")
    out: list[dict[str, Any]] = []
    total = len(steps)
    for idx, step in enumerate(steps):
        if not isinstance(step, dict):
            raise ValueError(f"Step {idx} must be an object")
        action = step.get("action") or step.get("tool")
        if action in ("click_box", "click-box"):
            box = step.get("box")
            if not (isinstance(box, list) and len(box) == 4):
                raise ValueError(f"Step {idx} click_box requires 4-int box")
            px, py = canvas_box_to_cua_xy(box, rpc_win, frame)
            btn = step.get("button", "left")
            out.append(_build_single_click_step(px, py, button=btn, max_x=frame.get("screenshot_width")))
        elif action in ("click", "right_click", "double_click"):
            if "box" in step:
                px, py = canvas_box_to_cua_xy(step["box"], rpc_win, frame)
            else:
                x, y = int(step["x"]), int(step["y"])
                if step.get("space", "canvas") == "canvas":
                    px, py = canvas_box_to_cua_xy([x, y, 1, 1], rpc_win, frame)
                else:
                    px, py = window_px_to_cua_xy(x, y, frame)
            btn = "right" if action == "right_click" else ("double" if action == "double_click" else step.get("button", "left"))
            out.append(_build_single_click_step(px, py, button=btn, max_x=frame.get("screenshot_width")))
        elif action in ("drag_box", "drag"):
            space = step.get("space", "canvas")
            if "from_box" in step and "to_box" in step:
                fx, fy = canvas_box_to_cua_xy(step["from_box"], rpc_win, frame)
                tx, ty = canvas_box_to_cua_xy(step["to_box"], rpc_win, frame)
            else:
                if "from" in step and "to" in step:
                    src, dst = step["from"], step["to"]
                    if not (isinstance(src, (list, tuple)) and len(src) >= 2 and isinstance(dst, (list, tuple)) and len(dst) >= 2):
                        raise ValueError(f"Step {idx} drag requires 2-int from/to coordinates")
                    sx, sy, dx_p, dy_p = int(src[0]), int(src[1]), int(dst[0]), int(dst[1])
                else:
                    sx, sy = int(step["from_x"]), int(step["from_y"])
                    dx_p, dy_p = int(step["to_x"]), int(step["to_y"])
                if space == "canvas":
                    fx, fy = canvas_box_to_cua_xy([sx, sy, 1, 1], rpc_win, frame)
                    tx, ty = canvas_box_to_cua_xy([dx_p, dy_p, 1, 1], rpc_win, frame)
                else:
                    fx, fy = window_px_to_cua_xy(sx, sy, frame)
                    tx, ty = window_px_to_cua_xy(dx_p, dy_p, frame)
            out.append({
                "tool": "drag",
                "args": {
                    "button": step.get("button", "left"),
                    "from_x": fx,
                    "from_y": fy,
                    "to_x": tx,
                    "to_y": ty,
                    "steps": int(step.get("steps", 4)),
                    "duration_ms": int(step.get("duration_ms", 120)),
                },
            })
        elif action == "scroll":
            if "box" in step:
                px, py = canvas_box_to_cua_xy(step["box"], rpc_win, frame)
            elif "x" in step and "y" in step:
                sx, sy = int(step["x"]), int(step["y"])
                if step.get("space", "canvas") == "canvas":
                    px, py = canvas_box_to_cua_xy([sx, sy, 1, 1], rpc_win, frame)
                else:
                    px, py = window_px_to_cua_xy(sx, sy, frame)
            else:
                cw, ch = rpc_win["canvas_size"]
                cx = 256 if cw >= 700 else cw // 2
                cy = 167 if ch >= 450 else ch // 2
                px, py = canvas_box_to_cua_xy([cx, cy, 1, 1], rpc_win, frame)

            raw_dir = step.get("direction")
            dy_val = step.get("delta_y") if step.get("delta_y") is not None else step.get("dy")
            dx_val = step.get("delta_x") if step.get("delta_x") is not None else step.get("dx")
            clicks_val = step.get("clicks")
            if raw_dir is not None:
                d_low = str(raw_dir).strip().lower()
                direction = {"in": "up", "out": "down"}.get(d_low, d_low)
                if direction not in ("up", "down", "left", "right"):
                    raise ValueError(f"Step {idx} scroll invalid direction: {raw_dir!r}")
            elif dy_val is not None:
                direction = "down" if float(dy_val) < 0 else "up"
            elif clicks_val is not None:
                direction = "down" if float(clicks_val) < 0 else "up"
            elif dx_val is not None:
                direction = "left" if float(dx_val) < 0 else "right"
            else:
                raise ValueError(f"Step {idx} scroll requires direction or delta_y/dy/clicks")

            mag = step.get("amount")
            if mag is None:
                for cand in (clicks_val, dy_val, dx_val):
                    if cand is not None:
                        mag = abs(float(cand))
                        break
            amount = max(1, min(50, int(round(3 if mag is None else float(mag)))))
            s_args: dict[str, Any] = {
                "direction": direction,
                "amount": amount,
                "x": px,
                "y": py,
                "post_action_wait": "none",
            }
            if step.get("by") in ("line", "page"):
                s_args["by"] = step["by"]
            out.append({"tool": "scroll", "args": s_args})
        elif action in ("type_text", "type"):
            args: dict[str, Any] = {"text": str(step["text"]), "post_action_wait": "none"}
            if "box" in step:
                px, py = canvas_box_to_cua_xy(step["box"], rpc_win, frame)
                args["x"] = px
                args["y"] = py
            out.append({"tool": "type_text", "args": args})
        elif action in ("press_key", "key"):
            args = {"key": _normalize_key_name(step["key"]), "post_action_wait": "none"}
            if step.get("modifiers"):
                args["modifiers"] = list(step["modifiers"])
            remaining_after = total - 1 - idx
            max_here = max(1, 64 - len(out) - remaining_after)
            pulses = _key_repeat_count(step, max_steps=max_here)
            for _ in range(pulses):
                out.append({"tool": "press_key", "args": dict(args)})
        elif action == "hotkey":
            out.append({"tool": "hotkey", "args": {"keys": list(step["keys"]), "post_action_wait": "none"}})
        else:
            raise ValueError(f"Unsupported batch step action: {action!r}")
    return out


def _box_center(box: Any) -> tuple[float, float] | None:
    if isinstance(box, (list, tuple)) and len(box) == 4:
        try:
            x, y, w, h = (float(v) for v in box)
            if w > 0 and h > 0:
                return (x + w / 2.0, y + h / 2.0)
        except (TypeError, ValueError):
            return None
    return None


def _point_in_box(cx: float, cy: float, box: Any) -> bool:
    if not (isinstance(box, (list, tuple)) and len(box) == 4):
        return False
    try:
        x, y, w, h = (float(v) for v in box)
    except (TypeError, ValueError):
        return False
    return w > 0 and h > 0 and (x <= cx <= x + w) and (y <= cy <= y + h)


def _step_left_click_canvas_point(step: dict[str, Any]) -> tuple[float, float] | None:
    action = step.get("action") or step.get("tool")
    if action in ("click_box", "click-box"):
        if str(step.get("button", "left")).lower() != "left":
            return None
        return _box_center(step.get("box"))
    if action == "click":
        if str(step.get("button", "left")).lower() != "left":
            return None
        if "box" in step:
            return _box_center(step.get("box"))
        if step.get("space", "canvas") == "canvas" and "x" in step and "y" in step:
            try:
                return (float(step["x"]), float(step["y"]))
            except (TypeError, ValueError):
                return None
    return None


def dedup_bank_batch_steps(
    steps: list[dict[str, Any]],
    snap: dict[str, Any] | None,
) -> tuple[list[dict[str, Any]], int]:
    """Skip redundant/empty inventory-slot deposits inside `batch-steps` while Bank is open.

    In OSRS Bank `Quantity: All` mode (`withdraw_mode == "all"`), a single left-click on ONE
    inventory slot deposits every copy of that item. Deduplicating by item identity (and
    skipping already-empty inventory slots) eliminates wasted empty-slot clicks without
    affecting bank-panel clicks, right-clicks, keys, drags, or non-All quantity modes.
    """
    if not steps or not isinstance(snap, dict):
        return list(steps), 0
    bank = snap.get("bank") if isinstance(snap.get("bank"), dict) else {}
    if not bank.get("open"):
        return list(steps), 0

    inv_raw = snap.get("inventory")
    if not isinstance(inv_raw, list):
        return list(steps), 0

    inv_items: list[tuple[str, list[Any]]] = []
    for it in inv_raw:
        if not isinstance(it, dict):
            continue
        box = it.get("slot_box")
        if _box_center(box) is None:
            # While Bank is open, RuneLite /v1/inventory reports slot_box=None because widget 15:3
            # overlays standard inventory widget 149:0. Synthesize the exact fixed-mode 4x7 slot box.
            slot = it.get("slot")
            if isinstance(slot, int) and 0 <= slot < 28:
                col, row = slot % 4, slot // 4
                box = [563 + col * 42, 213 + row * 36, 36, 32]
            else:
                continue
        item_id = it.get("id")
        name = str(it.get("name") or "").strip().lower()
        key = f"id:{item_id}" if isinstance(item_id, int) else (f"name:{name}" if name else "")
        if key:
            inv_items.append((key, box))
    # Fail-open: never treat every slot as empty if inventory has items whose boxes couldn't be resolved.
    if inv_raw and not inv_items:
        return list(steps), 0

    controls = bank.get("controls") if isinstance(bank.get("controls"), dict) else {}
    deposit_inv_box = controls.get("deposit_inventory_box") or [424, 294, 36, 36]
    qty_all_box = (
        controls.get("quantity_all_box")
        or controls.get("withdraw_all_box")
        or [251, 294, 36, 36]
    )
    qty_non_all_boxes = [
        b for b in (
            controls.get("quantity_1_box"),
            controls.get("quantity_5_box"),
            controls.get("quantity_10_box"),
            controls.get("quantity_x_box"),
            [148, 294, 102, 36],  # fixed-layout Quantity 1/5/10/X bar left of All
        )
        if _box_center(b) is not None
    ]

    mode_is_all = str(bank.get("withdraw_mode") or "").strip().lower() == "all"
    all_deposited = False
    deposited_keys: set[str] = set()
    kept: list[dict[str, Any]] = []
    dropped = 0

    for step in steps:
        pt = _step_left_click_canvas_point(step) if isinstance(step, dict) else None
        if pt is None:
            kept.append(step)
            continue
        cx, cy = pt
        if _point_in_box(cx, cy, qty_all_box):
            mode_is_all = True
            kept.append(step)
            continue
        if any(_point_in_box(cx, cy, b) for b in qty_non_all_boxes):
            mode_is_all = False
            kept.append(step)
            continue
        if _point_in_box(cx, cy, deposit_inv_box):
            all_deposited = True
            kept.append(step)
            continue
        # Only inspect left-clicks inside the 28-slot fixed inventory grid.
        if 548.0 <= cx <= 740.0 and 204.0 <= cy <= 472.0:
            matched_key: str | None = None
            for key, box in inv_items:
                if _point_in_box(cx, cy, box):
                    matched_key = key
                    break
            if all_deposited or matched_key is None:
                dropped += 1
                continue
            if mode_is_all:
                if matched_key in deposited_keys:
                    dropped += 1
                    continue
                deposited_keys.add(matched_key)
        kept.append(step)

    return kept, dropped


def run_steps(
    steps: list[dict[str, Any]],
    *,
    delay_ms: int = 180,
    delivery_mode: str | None = None,
    foreground_fallback: bool = True,
    rpc: RpcHttpClient | None = None,
) -> dict[str, Any]:
    """Execute 1..64 OSRS steps in a single `cua-driver run_steps` call and read HTTP RPC delta."""
    rpc = rpc or RpcHttpClient()
    snap = rpc.snapshot()
    age = time.time_ns() // 1_000_000 - snap.get("ts_ms", 0)
    if not snap.get("logged_in") or not 0 <= age <= 1500:
        raise ValueError("Need a fresh logged-in RuneLite snapshot for batch-steps")
    eff_steps, deduped_steps = dedup_bank_batch_steps(steps, snap)
    mode = delivery_mode or default_delivery_mode()
    if not eff_steps:
        delta = rpc.delta(settle_s=0.0)
        return {
            "backend": "cua",
            "delivery_mode": mode,
            "step_count": 0,
            "deduped_steps": deduped_steps,
            "cua_result": {"executed": 0, "skipped_reason": "bank_inv_slots_already_empty"},
            **delta,
        }
    frame = resolve_runelite_window(snap)
    cua_steps = build_cua_steps(eff_steps, snap["window"], frame)
    payload: dict[str, Any] = {
        "pid": frame["pid"],
        "window_id": frame["window_id"],
        "session": _cua_session(),
        "steps": cua_steps,
        "delay_ms": max(0, min(2000, int(delay_ms))),
        "delivery_mode": mode,
    }
    if foreground_fallback:
        payload["foreground_fallback"] = True
    call_timeout = max(15.0, len(cua_steps) * 0.5 + 8.0)
    with acquire_input_lock():
        try:
            res = call("run_steps", payload, timeout=call_timeout)
        except ValueError as exc:
            if not _is_context_retry_error(exc):
                raise
            if _is_window_gone_error(exc):
                _invalidate_frame_cache()
                frame = resolve_runelite_window(snap)
                cua_steps = build_cua_steps(eff_steps, snap["window"], frame)
                payload["pid"] = frame["pid"]
                payload["window_id"] = frame["window_id"]
                payload["steps"] = cua_steps
            else:
                _warm_window_state(frame["pid"], frame["window_id"], frame.get("bounds"))
            res = call("run_steps", payload, timeout=call_timeout)
    delta = rpc.delta(settle_s=0.06)
    out_res: dict[str, Any] = {
        "backend": "cua",
        "delivery_mode": mode,
        "step_count": len(cua_steps),
        "cua_result": res,
        **delta,
    }
    if deduped_steps:
        out_res["deduped_steps"] = deduped_steps
    return out_res
