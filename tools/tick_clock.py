"""Phase-gated 600ms OSRS server-tick clock (zero-dependency, injectable).

Tracks (last_tick, last_tick_ts) from RPC snapshots and provides
phase-gated waits: fire immediately when early in the tick, otherwise
wait for the next tick + offset. EWMA tick length stays resilient to
W330 lag spikes (570..850ms).
"""
from __future__ import annotations

import time
from typing import Any, Callable, Mapping, Optional

_POLL_S = 0.025
_MAX_ITERS = 500


def extract_tick(snapshot: Any) -> Optional[int]:
    """Extract server tick from int, snapshot dict, or player dict."""
    if isinstance(snapshot, bool):
        return None
    if isinstance(snapshot, int):
        return snapshot
    if isinstance(snapshot, Mapping):
        t = snapshot.get("tick")
        if isinstance(t, int) and not isinstance(t, bool):
            return t
        player = snapshot.get("player")
        if isinstance(player, Mapping):
            t = player.get("tick")
            if isinstance(t, int) and not isinstance(t, bool):
                return t
    return None


class TickClock:
    """Injectable OSRS tick phase tracker with EWMA tick length."""

    def __init__(
        self,
        tick_len_ms: float = 600.0,
        *,
        default_tick_len_ms: Optional[float] = None,
        ewma_alpha: float = 0.3,
        alpha: Optional[float] = None,
        min_tick_len_ms: float = 400.0,
        max_tick_len_ms: float = 1000.0,
    ) -> None:
        base = default_tick_len_ms if default_tick_len_ms is not None else tick_len_ms
        self._tick_len_ms = float(base)
        self._alpha = float(alpha if alpha is not None else ewma_alpha)
        if not (0 < self._alpha <= 1):
            self._alpha = 0.3
        self._min_tick_len_ms = float(min_tick_len_ms)
        self._max_tick_len_ms = float(max_tick_len_ms)
        self.last_tick: Optional[int] = None
        self.last_tick_ts: Optional[float] = None
        self.last_snapshot: Any = None

    @property
    def tick_len_ms(self) -> float:
        return self._tick_len_ms

    # alias for callers/tests that use different name
    @property
    def tick_length_ms(self) -> float:
        return self._tick_len_ms

    def observe(self, tick: Any, now: Optional[float] = None) -> Optional[int]:
        """Update (last_tick, last_tick_ts) when tick increments.

        Accepts an int tick or a snapshot mapping. ``now`` is monotonic
        seconds; defaults to time.monotonic().
        """
        t = extract_tick(tick)
        if t is None:
            return self.last_tick
        ts = float(time.monotonic() if now is None else now)
        if self.last_tick is None:
            self.last_tick = t
            self.last_tick_ts = ts
            return self.last_tick
        if t > self.last_tick:
            prev_ts = self.last_tick_ts
            dt_ticks = t - self.last_tick
            if prev_ts is not None and ts > prev_ts:
                interval_ms = (ts - prev_ts) * 1000.0 / dt_ticks
                if 250.0 <= interval_ms <= 1500.0:
                    blended = (1.0 - self._alpha) * self._tick_len_ms + self._alpha * interval_ms
                    self._tick_len_ms = max(self._min_tick_len_ms, min(self._max_tick_len_ms, blended))
            self.last_tick = t
            self.last_tick_ts = ts
        return self.last_tick

    def observe_snapshot(self, snapshot: Any, now: Optional[float] = None) -> Optional[int]:
        self.last_snapshot = snapshot
        return self.observe(snapshot, now=now)

    def phase_ms(self, now: Optional[float] = None) -> float:
        """Ms elapsed since current tick started, clamped to [0, tick_len]."""
        if self.last_tick is None or self.last_tick_ts is None:
            return float(self._tick_len_ms)
        ts = float(time.monotonic() if now is None else now)
        elapsed = (ts - self.last_tick_ts) * 1000.0
        return max(0.0, min(float(self._tick_len_ms), elapsed))

    def wait_phase_gate(
        self,
        reader: Callable[[], Any],
        *,
        max_safe_phase_ms: float = 360.0,
        offset_ms: float = 35.0,
        max_wait_s: float = 0.9,
        sleeper: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
        poll_interval_s: float = _POLL_S,
    ) -> Optional[int]:
        """Return immediately if early in tick, else wait for next tick + offset."""
        if self.last_tick is not None and self.phase_ms(clock()) <= float(max_safe_phase_ms):
            return self.last_tick
        start_tick = self.last_tick
        if start_tick is None:
            try:
                snap = reader()
            except Exception:
                return None
            self.last_snapshot = snap
            start_tick = self.observe(snap, now=clock())
            if start_tick is None:
                return None
            # freshly observed tick just started -> phase ~0, fire immediately
            if self.phase_ms(clock()) <= float(max_safe_phase_ms):
                return start_tick
        deadline = clock() + max(0.0, float(max_wait_s))
        iters = 0
        while iters < _MAX_ITERS:
            if clock() >= deadline:
                break
            remaining = deadline - clock()
            step = min(float(poll_interval_s), remaining) if remaining > 0 else float(poll_interval_s)
            try:
                sleeper(step)
            except Exception:
                break
            iters += 1
            try:
                snap = reader()
            except Exception:
                continue
            self.last_snapshot = snap
            tick = self.observe(snap, now=clock())
            if tick is not None and tick > start_tick:
                try:
                    sleeper(float(offset_ms) / 1000.0)
                except Exception:
                    pass
                return tick
            if clock() >= deadline:
                break
        return self.last_tick

    def wait_ticks(
        self,
        reader: Callable[[], Any],
        n_ticks: Any = 1,
        *,
        offset_ms: float = 35.0,
        max_wait_s: float = 3.0,
        sleeper: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
        predicate: Optional[Callable[[Any], bool]] = None,
        early_exit: Optional[Callable[[Any], bool]] = None,
        early_predicate: Optional[Callable[[Any], bool]] = None,
        poll_interval_s: float = _POLL_S,
    ) -> Optional[int]:
        """Wait until tick >= start_tick + n_ticks (or predicate True), then offset."""
        try:
            n = int(n_ticks)
        except (TypeError, ValueError):
            n = 1
        if n <= 0:
            return self.last_tick
        pred = predicate if predicate is not None else (early_exit if early_exit is not None else early_predicate)
        start_tick = self.last_tick
        snap: Any = self.last_snapshot
        if start_tick is None:
            try:
                snap = reader()
            except Exception:
                return None
            self.last_snapshot = snap
            start_tick = self.observe(snap, now=clock())
            if start_tick is None:
                return None
            if pred is not None:
                try:
                    if pred(snap):
                        sleeper(float(offset_ms) / 1000.0)
                        return start_tick
                except Exception:
                    pass
        target = start_tick + n
        if self.last_tick is not None and self.last_tick >= target:
            sleeper(float(offset_ms) / 1000.0)
            return self.last_tick
        deadline = clock() + max(0.0, float(max_wait_s))
        iters = 0
        success = False
        while iters < _MAX_ITERS:
            if clock() >= deadline:
                break
            remaining = deadline - clock()
            step = min(float(poll_interval_s), remaining) if remaining > 0 else float(poll_interval_s)
            try:
                sleeper(step)
            except Exception:
                break
            iters += 1
            try:
                snap = reader()
            except Exception:
                continue
            self.last_snapshot = snap
            tick = self.observe(snap, now=clock())
            if pred is not None:
                try:
                    if pred(snap):
                        success = True
                        break
                except Exception:
                    pass
            if tick is not None and tick >= target:
                success = True
                break
            if clock() >= deadline:
                break
        if success:
            try:
                sleeper(float(offset_ms) / 1000.0)
            except Exception:
                pass
        return self.last_tick

    def wait_next_tick(
        self,
        reader: Callable[[], Any],
        *,
        offset_ms: float = 25.0,
        max_wait_s: float = 0.9,
        sleeper: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
        poll_interval_s: float = _POLL_S,
    ) -> Optional[int]:
        """Event-driven wait for the next tick + offset."""
        return self.wait_ticks(
            reader,
            1,
            offset_ms=offset_ms,
            max_wait_s=max_wait_s,
            sleeper=sleeper,
            clock=clock,
            poll_interval_s=poll_interval_s,
        )

    def reset(self) -> None:
        self.last_tick = None
        self.last_tick_ts = None
        self.last_snapshot = None


__all__ = ["TickClock", "extract_tick"]
