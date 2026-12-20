#!/usr/bin/env python3
"""Cutover 1: Background SQLite WAL State Ledger reconciler + event-driven osrs-twin daemon.

Continuously reconciles live Layer-1 RuneLite RPC telemetry (snapshot, /v1/vars,
quests, equipment, open bank/GE) into the authoritative SQLite WAL StateLedger,
invokes `twin_replanner` on coarse milestone/shock boundaries, and atomically writes
a non-authoritative live summary JSON for sub-millisecond reads by `pi-player.ts`.
Python 3.12+ stdlib only.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path
from typing import Any, Callable, Dict, Mapping, Optional, Sequence

_TOOLS_DIR = Path(__file__).resolve().parent
if str(_TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(_TOOLS_DIR))

try:
    from . import cua_backend
    from . import state_ledger
    from . import twin_replanner
except ImportError:  # pragma: no cover - direct script execution
    import cua_backend  # type: ignore[no-redef]
    import state_ledger  # type: ignore[no-redef]
    import twin_replanner  # type: ignore[no-redef]

DEFAULT_LEDGER_DB = Path(
    os.environ.get(
        "OSRS_STATE_LEDGER_DB",
        str(Path.home() / "Developer/_machine-runs/osrs-pi-player/state_ledger.sqlite"),
    )
)
DEFAULT_SUMMARY_PATH = Path(
    os.environ.get(
        "OSRS_LEDGER_SUMMARY_PATH",
        str(Path.home() / "Developer/_machine-runs/osrs-pi-player/ledger_live_summary.json"),
    )
)

# Core Strategy C varbits & varps polled via Phase 1A `/v1/vars`
TRACKED_VARBITS: Sequence[int] = (
    276,    # AUTOCAST_SPELL
    4102,   # QUICK_PRAYER_MASK
    4103,   # QUICK_PRAYER_ACTIVE
    3337,   # TOWER_OF_LIFE
    3985,   # FAIRY_RING_LEFT
    3986,   # FAIRY_RING_MIDDLE
    3987,   # FAIRY_RING_RIGHT
    4070,   # SPELLBOOK
    2187,   # POH_OWNED
)
TRACKED_VARPS: Sequence[int] = (
    172,    # AUTO_RETALIATE
    365,    # MONKEY_MADNESS_I
    69,     # DWARF_CANNON
    147,    # LOST_CITY
    180,    # FAIRYTALE_I
    307,    # NATURE_SPIRIT
    351,    # HORROR_FROM_THE_DEEP
)


def _atomic_write_json(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + f".tmp.{os.getpid()}")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _select_trigger_event(
    *,
    first_logged_in: bool,
    plan_bump_reasons: Sequence[str],
) -> Optional[str]:
    if first_logged_in:
        return "session_start"
    if not plan_bump_reasons:
        return None
    joined = " ".join(str(r).lower() for r in plan_bump_reasons)
    if "death" in joined:
        return "death"
    if "bank" in joined or "gp" in joined or "liquid" in joined:
        return "bank_shock_gt_10pct"
    if "quest" in joined or "varbit" in joined or "varp" in joined:
        return "quest_complete"
    if "skill" in joined or "level" in joined:
        return "level_up"
    if "ge" in joined:
        return "ge_fill"
    return "session_start"


class LedgerReconciler:
    """Stateful Layer-1 -> SQLite WAL ledger reconciler and event-driven twin driver."""

    def __init__(
        self,
        ledger: state_ledger.StateLedger,
        *,
        summary_path: Optional[Path] = DEFAULT_SUMMARY_PATH,
        vars_every_n: int = 3,
        quests_every_n: int = 12,
        equipment_every_n: int = 5,
    ) -> None:
        self.ledger = ledger
        self.summary_path = Path(summary_path) if summary_path is not None else None
        self.vars_every_n = max(1, int(vars_every_n))
        self.quests_every_n = max(1, int(quests_every_n))
        self.equipment_every_n = max(1, int(equipment_every_n))
        self._polls = 0
        self._saw_logged_in = False
        self._last_committed_plan_version: Optional[int] = None

    def _safe_rpc_get(self, rpc: Any, endpoint: str) -> Optional[Dict[str, Any]]:
        try:
            res = rpc.get(endpoint)
            return dict(res) if isinstance(res, Mapping) else None
        except Exception:
            return None

    def poll_once(self, rpc: Any) -> Dict[str, Any]:
        self._polls += 1
        snap = rpc.snapshot() if hasattr(rpc, "snapshot") else rpc.get("/v1/snapshot")
        if not isinstance(snap, Mapping):
            return {"ok": False, "status": "invalid_snapshot"}
        logged_in = bool(snap.get("logged_in"))
        tick = int(snap.get("tick") or 0)
        if not logged_in:
            plan_version = int(self.ledger.get_domain_version("plan"))
            budget = twin_replanner.compute_budget_policy(self.ledger).to_dict()
            if self.summary_path is not None:
                _atomic_write_json(
                    self.summary_path,
                    {
                        "ok": True,
                        "tick": tick,
                        "logged_in": False,
                        "plan_version": plan_version,
                        "budget_policy": budget,
                        "top_objectives": [],
                        "plan_committed": False,
                        "plan_bump_reasons": [],
                        "updated_ts_ms": int(time.time() * 1000),
                        "db_path": str(self.ledger.db_path),
                    },
                )
            return {"ok": True, "status": "not_logged_in", "tick": tick, "logged_in": False}

        first_logged_in = not self._saw_logged_in
        self._saw_logged_in = True

        vars_payload: Optional[Dict[str, Any]] = None
        if first_logged_in or (self._polls % self.vars_every_n == 0):
            vb_arg = ",".join(str(x) for x in TRACKED_VARBITS)
            vp_arg = ",".join(str(x) for x in TRACKED_VARPS)
            vars_payload = self._safe_rpc_get(rpc, f"/v1/vars?varbits={vb_arg}&varps={vp_arg}")

        quests_payload: Optional[Dict[str, Any]] = None
        if first_logged_in or (self._polls % self.quests_every_n == 0):
            quests_payload = self._safe_rpc_get(rpc, "/v1/quests")

        equip_payload: Optional[Dict[str, Any]] = None
        if first_logged_in or (self._polls % self.equipment_every_n == 0):
            equip_payload = (
                rpc.equipment()
                if hasattr(rpc, "equipment")
                else self._safe_rpc_get(rpc, "/v1/equipment")
            )
            if isinstance(equip_payload, Mapping) and isinstance(equip_payload.get("equipment"), Mapping):
                snap = dict(snap)
                snap["equipment"] = equip_payload["equipment"]

        bank_payload: Optional[Dict[str, Any]] = None
        if isinstance(snap.get("bank"), Mapping) and snap["bank"].get("open"):
            fetched_bank = self._safe_rpc_get(rpc, "/v1/bank")
            if isinstance(fetched_bank, Mapping) and fetched_bank.get("open") is not False:
                bank_payload = fetched_bank
        elif isinstance(snap.get("bank_cache"), Mapping):
            bank_payload = dict(snap["bank_cache"])

        ge_payload: Optional[Dict[str, Any]] = None
        if isinstance(snap.get("ge"), Mapping) and snap["ge"].get("open"):
            ge_payload = self._safe_rpc_get(rpc, "/v1/ge")

        rec = self.ledger.reconcile_rpc_snapshot(
            snap,
            bank=bank_payload,
            ge=ge_payload,
            vars_payload=vars_payload,
            quests=quests_payload,
            source="ledger_reconciler",
        )
        bump_reasons = list(rec.get("plan_bump_reasons") or ())
        plan_version = int(self.ledger.get_domain_version("plan"))

        trigger = _select_trigger_event(
            first_logged_in=first_logged_in,
            plan_bump_reasons=bump_reasons,
        )
        plan_committed = False
        plan_dict: Optional[Dict[str, Any]] = None
        if trigger is not None or self._last_committed_plan_version != plan_version:
            eff_trigger = trigger or "session_start"
            plan = twin_replanner.plan_from_ledger(
                self.ledger,
                trigger_event=eff_trigger,
                current_tick=tick,
            )
            commit_res = twin_replanner.commit_plan(self.ledger, plan, raise_on_stale=False)
            if commit_res.accepted:
                plan_committed = True
                self._last_committed_plan_version = plan_version
                plan_dict = plan.to_dict()

        budget = twin_replanner.compute_budget_policy(self.ledger).to_dict()
        latest_plan = self.ledger.get_active_plan()
        objectives = []
        if isinstance(latest_plan, Mapping):
            raw_obj = latest_plan.get("objective_queue") or (latest_plan.get("plan") or {}).get("objective_queue") or []
            if isinstance(raw_obj, list):
                objectives = raw_obj[:5]

        summary = {
            "ok": True,
            "tick": tick,
            "logged_in": True,
            "plan_version": plan_version,
            "budget_policy": budget,
            "top_objectives": objectives,
            "plan_committed": plan_committed,
            "plan_bump_reasons": bump_reasons,
            "updated_ts_ms": int(time.time() * 1000),
            "db_path": str(self.ledger.db_path),
        }
        if self.summary_path is not None:
            _atomic_write_json(self.summary_path, summary)
        return {
            "ok": True,
            "status": "reconciled",
            "tick": tick,
            "plan_version": plan_version,
            "plan_committed": plan_committed,
            "plan_bump_reasons": bump_reasons,
            "budget_policy": budget,
            "plan": plan_dict,
        }


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Cutover 1 background SQLite WAL StateLedger reconciler.")
    parser.add_argument("--db", default=str(DEFAULT_LEDGER_DB), help="SQLite WAL StateLedger path")
    parser.add_argument("--summary-path", default=str(DEFAULT_SUMMARY_PATH), help="Atomic JSON summary path")
    parser.add_argument("--poll-s", type=float, default=1.5, help="Poll interval seconds (default: 1.5)")
    parser.add_argument("--once", action="store_true", help="Reconcile once and exit")
    parser.add_argument("--log-file", default=None, help="Optional JSONL log path")
    args = parser.parse_args(argv)

    ledger = state_ledger.StateLedger(Path(args.db))
    reconciler = LedgerReconciler(ledger, summary_path=Path(args.summary_path))
    rpc = cua_backend.RpcHttpClient(timeout=2.0)

    def _emit(rec: Mapping[str, Any]) -> None:
        line = json.dumps(rec, ensure_ascii=False)
        if args.log_file:
            with open(args.log_file, "a", encoding="utf-8") as fh:
                fh.write(line + "\n")
        else:
            print(line, flush=True)

    while True:
        try:
            out = reconciler.poll_once(rpc)
            if args.once or out.get("plan_committed") or out.get("plan_bump_reasons") or not out.get("ok"):
                _emit(out)
        except Exception as exc:
            _emit({"ok": False, "status": "error", "reason": str(exc), "ts_ms": int(time.time() * 1000)})
        if args.once:
            return 0
        time.sleep(max(0.25, float(args.poll_s)))


if __name__ == "__main__":
    raise SystemExit(main())
