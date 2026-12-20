#!/usr/bin/env python3
"""Charter v8.10 Stage 0: Per-Turn Telemetry Instrumentation & A->B Evaluator.

Tags >= 95% of cloud/runner turns with:
  - arm (`A` baseline vs `B` Stage-0 deterministic vs `C` Reflex v8)
  - intent_class (`read_only`, `runner_start`, `runner_await`, `runner_poll`,
                  `compiled_macro`, `raw_click`, `dialogue`, `checkpoint`, `vision`, `other`)
  - tool, elapsed_ms, ok, fencing_epoch, ui_generation, ledger_version, verified_progress

Python 3.12+ standard library only.
"""
from __future__ import annotations

import argparse
from collections import Counter
import json
import os
from pathlib import Path
import time
from typing import Any, Dict, Mapping, Optional, Sequence

DEFAULT_TELEMETRY_LOG = Path(
    os.environ.get(
        "OSRS_STAGE0_TELEMETRY_LOG",
        str(Path.home() / "Developer/_machine-runs/osrs-pi-player/stage0_turn_telemetry.jsonl"),
    )
)


def classify_tool_intent(source: str, args: Sequence[str]) -> str:
    """Classify a `game_call` or `game_image` invocation into a preregistered Stage-0 intent class."""
    src = str(source or "").strip().lower()
    a0 = str(args[0]).strip().lower() if args else ""
    a1 = str(args[1]).strip().lower() if len(args) > 1 else ""
    if src == "game_image":
        return "vision"
    if src == "handoff" or src == "roadmap":
        return "checkpoint" if a0 == "checkpoint" else "handoff_read"
    if src == "terminal":
        if a0 in ("dialogue-next", "dialogue"):
            return "dialogue"
        if a0 == "wait":
            return "wait"
        return "read_only"
    if src == "rs":
        if a0 == "runner":
            if a1 == "start":
                return "runner_start"
            if a1 == "await":
                return "runner_await"
            if a1 == "poll":
                return "runner_poll"
            return "runner_control"
        if a0 in ("fast-step", "interact", "use-object", "use-item-on-object", "click-npc", "pickpocket", "pray", "cast", "autocast"):
            return "compiled_macro"
        if a0 in ("verified-click", "click-box", "batch-steps", "menu-row"):
            return "raw_click"
        if a0 in ("ledger", "admit", "world-route", "quest-dag", "puzzle", "driver", "state", "sense"):
            return "read_only"
        return "rs_other"
    if src == "pointer":
        return "raw_click"
    return "other"


def record_turn_telemetry(
    *,
    source: str,
    args: Sequence[str],
    elapsed_ms: float,
    ok: bool = True,
    arm: str = "B",
    fencing_epoch: Optional[int] = None,
    ui_generation: Optional[int] = None,
    ledger_version: Optional[int] = None,
    tick: Optional[int] = None,
    verified_progress: bool = False,
    tool_status: Optional[str] = None,
    log_path: Path = DEFAULT_TELEMETRY_LOG,
) -> Dict[str, Any]:
    """Append a single structured Stage-0 turn record (fail-open on I/O errors)."""
    rec: Dict[str, Any] = {
        "schema": "osrs.stage0_turn.v1",
        "ts_ms": int(time.time() * 1000),
        "arm": str(arm or "B"),
        "source": str(source),
        "cmd": f"{source}:{args[0]}" if args else str(source),
        "subcmd": str(args[1]) if len(args) > 1 else None,
        "intent_class": classify_tool_intent(source, args),
        "elapsed_ms": round(float(elapsed_ms), 1),
        "ok": bool(ok),
        "fencing_epoch": fencing_epoch,
        "ui_generation": ui_generation,
        "ledger_version": ledger_version,
        "tick": tick,
        "verified_progress": bool(verified_progress),
        "tool_status": tool_status,
    }
    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        with log_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, separators=(",", ":")) + "\n")
    except OSError:
        pass
    return rec


def summarize_stage0_telemetry(
    log_path: Path = DEFAULT_TELEMETRY_LOG,
    *,
    arm: Optional[str] = None,
    window_hours: Optional[float] = None,
) -> Dict[str, Any]:
    """Summarize Stage-0 turn volume, intent-class mix, tagging coverage, and polling share."""
    if not log_path.is_file():
        return {"exists": False, "total_turns": 0}
    cutoff_ms = int((time.time() - window_hours * 3600.0) * 1000) if window_hours else 0
    rows = []
    with log_path.open("r", encoding="utf-8", errors="replace") as fh:
        for ln in fh:
            ln = ln.strip()
            if not ln.startswith("{"):
                continue
            try:
                d = json.loads(ln)
            except Exception:
                continue
            if arm and d.get("arm") != arm:
                continue
            if cutoff_ms and int(d.get("ts_ms") or 0) < cutoff_ms:
                continue
            rows.append(d)
    total = len(rows)
    if total == 0:
        return {"exists": True, "total_turns": 0}
    tagged = sum(1 for r in rows if r.get("intent_class") and r.get("intent_class") != "other")
    by_class = Counter(str(r.get("intent_class") or "other") for r in rows)
    by_cmd = Counter(str(r.get("cmd") or "unknown") for r in rows)
    poll_turns = by_class["runner_poll"] + by_class["read_only"]
    verified_prog = sum(1 for r in rows if r.get("verified_progress"))
    elapsed_vals = sorted(float(r.get("elapsed_ms") or 0.0) for r in rows)
    p50 = elapsed_vals[len(elapsed_vals) // 2]
    p95 = elapsed_vals[min(len(elapsed_vals) - 1, int(len(elapsed_vals) * 0.95))]
    span_h = max(0.001, (int(rows[-1].get("ts_ms") or 0) - int(rows[0].get("ts_ms") or 0)) / 3_600_000.0)
    return {
        "exists": True,
        "total_turns": total,
        "tagged_pct": round(100.0 * tagged / total, 1),
        "span_hours": round(span_h, 2),
        "turns_per_hour": round(total / span_h, 1) if span_h >= 0.05 else None,
        "poll_and_readonly_pct": round(100.0 * poll_turns / total, 1),
        "verified_progress_turns": verified_prog,
        "elapsed_p50_ms": round(p50, 1),
        "elapsed_p95_ms": round(p95, 1),
        "by_intent_class": dict(by_class.most_common()),
        "top_cmds": by_cmd.most_common(12),
    }


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Summarize Charter v8 Stage-0 turn telemetry")
    parser.add_argument("--log", type=Path, default=DEFAULT_TELEMETRY_LOG)
    parser.add_argument("--arm", default=None)
    parser.add_argument("--hours", type=float, default=None)
    args = parser.parse_args(argv)
    print(json.dumps(summarize_stage0_telemetry(args.log, arm=args.arm, window_hours=args.hours), indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
