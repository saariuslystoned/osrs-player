#!/usr/bin/env python3
"""Cutover 3: Charter v5 Outer-Loop Autonomous Driver (`StrategistSupervisor` + Live Runners).

Drives routine clear & admissible objectives deterministically locally with ZERO
cloud LLM calls:
  1. Reconciles live RuneLite telemetry (`/v1/snapshot`, `/v1/vars`, `/v1/quests`,
     `/v1/equipment`, open `/v1/bank`, `/v1/ge`) into SQLite WAL `state_ledger.sqlite`.
  2. Resolves active quest/diary stage via `quest_dag.QuestDAG.resolve_stage(...)`.
  3. Evaluates `strategist_supervisor.next_supervisor_decision(...)`:
     - `dispatch_runner`: submits idempotent live async tactical runner job (`llm_calls=0`).
     - `poll_runner`: polls active job (`llm_calls=0`).
     - `escalate_strategist`: records a content-addressed deterministic replay fixture
       under `replay_fixtures/` and wakes the Cloud Strategist (`openai-codex/gpt-6.3-astra`)
       strictly for the 5 exception classes (`AMBIGUOUS_STATE`, `VARBIT_CONFLICT_UNKNOWN`,
       `INTERRUPTED_MODAL`, `OBJECTIVE_INADMISSIBLE`, `NOVEL_UNMAPPED_UI`).
  4. Honors `session_supervisor.py` `DRAINING` status cleanly before dispatching any work.

Modes:
  - `observe`: full reconciliation + supervisor decision + telemetry state JSON (0 HID, 0 LLM).
  - `hybrid`: executes clear deterministic objectives via live runners; hands off exceptions
    and unmapped roadmap stages cleanly to bounded `omp` (`gpt-6.3-astra`) strategist slices.
  - `exception-only`: strict Charter v5 outer loop — local deterministic runners only,
    waking Cloud Strategist strictly on the 5 taxonomy exceptions.

Python 3.12+ stdlib only.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence

_TOOLS_DIR = Path(__file__).resolve().parent
_REPO_ROOT = _TOOLS_DIR.parent
if str(_TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(_TOOLS_DIR))

try:
    from . import cua_backend
    from . import ledger_reconciler
    from . import live_runners
    from . import quest_dag
    from . import state_ledger
    from . import strategist_supervisor as sup
    from . import tactical_runners as tr
except ImportError:  # pragma: no cover - direct script execution
    import cua_backend  # type: ignore[no-redef]
    import ledger_reconciler  # type: ignore[no-redef]
    import live_runners  # type: ignore[no-redef]
    import quest_dag  # type: ignore[no-redef]
    import state_ledger  # type: ignore[no-redef]
    import strategist_supervisor as sup  # type: ignore[no-redef]
    import tactical_runners as tr  # type: ignore[no-redef]

DEFAULT_RUN_DIR = Path(
    os.environ.get(
        "OSRS_RUN_DIR",
        str(Path.home() / "Developer/_machine-runs/osrs-pi-player"),
    )
)
DEFAULT_DRIVER_STATE_PATH = DEFAULT_RUN_DIR / "driver_state.json"
DEFAULT_FIXTURE_DIR = DEFAULT_RUN_DIR / "replay_fixtures"
DEFAULT_SUPERVISOR_STATUS_PATH = DEFAULT_RUN_DIR / "status.json"
DEFAULT_STRATEGIST_MODEL = os.environ.get("OSRS_STRATEGIST_MODEL", "gpt-6.3-astra")


def _atomic_write_json(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, indent=2, sort_keys=True, default=str) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _read_supervisor_state(status_path: Path) -> str:
    try:
        if status_path.is_file():
            doc = json.loads(status_path.read_text(encoding="utf-8"))
            if isinstance(doc, Mapping):
                return str(doc.get("state") or doc.get("status") or "ACTIVE").upper()
    except Exception:
        pass
    return "ACTIVE"


def _default_cloud_escalation_handler(
    decision: sup.SupervisorDecision,
    *,
    max_turns: int = 18,
    model: str = "openai-codex/gpt-6.3-astra",
) -> Dict[str, Any]:
    """Invoke a bounded `pi-player` Cloud Strategist slice strictly for one exception packet."""
    pi_player = _REPO_ROOT / "pi-player"
    if not pi_player.is_file():
        return {"ok": False, "reason": "pi_player_missing", "exception_kind": decision.exception_kind}
    pkt_json = json.dumps(decision.strategist_packet or {}, sort_keys=True, default=str)
    goal = (
        f"[CHARTER v5 EXCEPTION HANDOFF: {decision.exception_kind}] "
        f"Reason: {decision.reason}. "
        f"Resolve ONLY this exception (allow_game_image={decision.allow_game_image}), "
        f"update CHECKPOINT.md if needed, and exit cleanly. "
        f"Packet: {pkt_json[:1800]}"
    )
    env = dict(os.environ)
    env["OSRS_PI_MODEL"] = model
    env["OSRS_REFLEX_ENABLED"] = "1"
    env["OSRS_REFLEX_SHADOW_ONLY"] = "1"
    proc = subprocess.run(
        [str(pi_player), "quest", "--max-turns", str(max(1, int(max_turns))), "--goal", goal],
        cwd=str(_REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    return {
        "ok": proc.returncode == 0,
        "returncode": proc.returncode,
        "exception_kind": decision.exception_kind,
        "fixture_path": decision.fixture_path,
    }


def _extract_quest_states(raw_quests: Any) -> Dict[str, str]:
    out: Dict[str, str] = {}
    qlist = raw_quests.get("quests") if isinstance(raw_quests, Mapping) else raw_quests
    if isinstance(qlist, list):
        for q in qlist:
            if isinstance(q, Mapping) and q.get("name"):
                out[str(q["name"])] = str(q.get("state") or "NOT_STARTED")
    elif isinstance(raw_quests, Mapping):
        for k, v in raw_quests.items():
            if isinstance(v, str):
                out[str(k)] = v
    return out


class AutonomousDriver:
    """Event-driven Charter v5 outer-loop driver coordinating Ledger, DAG, Runners, and Strategist."""

    def __init__(
        self,
        *,
        mode: str = "observe",
        rpc: Optional[Any] = None,
        ledger: Optional[state_ledger.StateLedger] = None,
        reconciler: Optional[ledger_reconciler.LedgerReconciler] = None,
        job_manager: Optional[tr.TacticalJobManager] = None,
        dag: Optional[quest_dag.QuestDAG] = None,
        objective_provider: Optional[Callable[[state_ledger.StateLedger, Mapping[str, Any]], Sequence[Mapping[str, Any]]]] = None,
        cloud_handler: Optional[Callable[[sup.SupervisorDecision], Mapping[str, Any]]] = None,
        fixture_dir: Path = DEFAULT_FIXTURE_DIR,
        driver_state_path: Optional[Path] = DEFAULT_DRIVER_STATE_PATH,
        supervisor_status_path: Path = DEFAULT_SUPERVISOR_STATUS_PATH,
        strategist_model: str = DEFAULT_STRATEGIST_MODEL,
        dry_run: bool = False,
    ) -> None:
        if mode not in ("observe", "hybrid", "exception-only"):
            raise ValueError(f"Unsupported mode: {mode!r}")
        self.mode = mode
        self.rpc = rpc if rpc is not None else cua_backend.RpcHttpClient(timeout=1.0)
        self.ledger = ledger if ledger is not None else state_ledger.StateLedger(ledger_reconciler.DEFAULT_LEDGER_DB)
        self.reconciler = reconciler if reconciler is not None else ledger_reconciler.LedgerReconciler(
            self.ledger,
            summary_path=ledger_reconciler.DEFAULT_SUMMARY_PATH,
        )
        self.job_manager = job_manager if job_manager is not None else live_runners.create_live_job_manager(
            ledger_db=Path(self.ledger.db_path) if str(self.ledger.db_path) != ":memory:" else None,
            rpc=self.rpc,
            async_execution=True,
            default_dry_run=dry_run,
        )
        self.dag = dag if dag is not None else quest_dag.load_default_dag()
        self.objective_provider = objective_provider
        self.cloud_handler = cloud_handler
        self.fixture_dir = Path(fixture_dir)
        self.driver_state_path = driver_state_path
        self.supervisor_status_path = Path(supervisor_status_path)
        self.strategist_model = strategist_model
        self.dry_run = bool(dry_run)

        self.active_job_id: Optional[str] = None
        self.steps_total = 0
        self.local_dispatches = 0
        self.local_polls = 0
        self.cloud_escalations = 0
        self.llm_calls_total = 0

    def _build_objectives(self, snap: Mapping[str, Any]) -> List[Dict[str, Any]]:
        if self.objective_provider is not None:
            return [dict(o) for o in self.objective_provider(self.ledger, snap)]
        active_plan = self.ledger.get_active_plan()
        if isinstance(active_plan, Mapping):
            raw_q = active_plan.get("objective_queue") or (active_plan.get("plan") or {}).get("objective_queue") or []
            if isinstance(raw_q, list) and raw_q:
                return [dict(o) for o in raw_q if isinstance(o, Mapping)]
        return []

    def _resolve_active_quest(
        self,
        objectives: Sequence[Mapping[str, Any]],
        snap: Mapping[str, Any],
    ) -> Optional[quest_dag.QuestResolution]:
        if not objectives:
            return None
        head = objectives[0]
        qid = head.get("quest_id") or (head.get("id") if str(head.get("kind", "")).lower() in ("quest", "diary") else None)
        if not qid:
            return None
        vars_map = {
            "varbits": self.ledger.get_fact_value("vars", "varbits", {}) or {},
            "varps": self.ledger.get_fact_value("vars", "varps", {}) or {},
        }
        quest_states = _extract_quest_states(self.ledger.get_fact_value("quests", "states", {}))
        inv_names = [
            str(it["name"])
            for it in (snap.get("inventory") or [])
            if isinstance(it, Mapping) and it.get("name")
        ]
        pl = snap.get("player") if isinstance(snap.get("player"), Mapping) else {}
        dlg = snap.get("dialogue") if isinstance(snap.get("dialogue"), Mapping) else {}
        dlg_text = str(dlg.get("text") or dlg.get("prompt") or "")
        return self.dag.resolve_stage(
            str(qid),
            vars_map=vars_map,
            quest_states=quest_states,
            inventory_names=inv_names,
            player_tile=pl.get("tile"),
            dialogue_text=dlg_text,
        )

    def _active_job_dict(self) -> Optional[Dict[str, Any]]:
        if not self.active_job_id:
            return None
        try:
            rec = self.job_manager.poll_job(self.active_job_id)
        except tr.JobNotFoundError:
            self.active_job_id = None
            return None
        d = rec.to_dict()
        d["runner_kind"] = rec.kind
        # Map live walk admission_denied result onto supervisor's ADMISSION_DENIED status
        if rec.status == tr.STATUS_COMPLETED and isinstance(rec.result, Mapping):
            if rec.result.get("status") == "admission_denied":
                d["status"] = "ADMISSION_DENIED"
                d["reason"] = str(rec.result.get("reason") or "admission_denied")
        if rec.status in (tr.STATUS_COMPLETED, tr.STATUS_CANCELLED, tr.STATUS_ABORTED_EPOCH_JUMP):
            # Clear completed/cancelled healthy handle after surfacing any terminal denial
            if d.get("status") != "ADMISSION_DENIED":
                self.active_job_id = None
                return None
        return d

    def step_once(self) -> Dict[str, Any]:
        """Execute one bounded outer-loop tick: reconcile -> decide -> dispatch/poll/escalate."""
        self.steps_total += 1
        sup_state = _read_supervisor_state(self.supervisor_status_path)
        if sup_state in ("DRAINING", "PAUSED", "BREAK"):
            out = {
                "ok": True,
                "mode": self.mode,
                "action": "paused_supervisor_drain",
                "supervisor_state": sup_state,
                "cloud_escalation": False,
                "llm_calls": 0,
            }
            self._write_state(out)
            return out

        rec_out = self.reconciler.poll_once(self.rpc)
        if not rec_out.get("ok"):
            out = {
                "ok": False,
                "mode": self.mode,
                "action": "wait_logged_in",
                "reconciler": rec_out,
                "cloud_escalation": False,
                "llm_calls": 0,
            }
            self._write_state(out)
            return out

        snap = dict(self.rpc.snapshot() or {})
        pl = snap.get("player") if isinstance(snap.get("player"), Mapping) else {}
        fencing_epoch = self.job_manager.current_fencing_epoch()
        plan_version = int(self.ledger.get_domain_version("plan"))

        ledger_view: Dict[str, Any] = {
            "plan_version": plan_version,
            "fencing_epoch": fencing_epoch,
            "tick": int(snap.get("tick") or 0),
            "player_tile": pl.get("tile"),
            "danger_tier": int(snap.get("danger_tier") or 0),
            "critical_state_stale": bool(snap.get("critical_state_stale", False)),
            "unmapped_ui": bool(snap.get("unmapped_ui", False)),
            "unmapped_ui_reason": snap.get("unmapped_ui_reason"),
            "unexpected_modal": bool(
                tr.detect_unexpected_modal(snap, job_kind="walk", spec={}) is not None
            ),
            "modal_text": (snap.get("modal") or {}).get("title") if isinstance(snap.get("modal"), Mapping) else None,
        }

        objectives = self._build_objectives(snap)
        quest_res = self._resolve_active_quest(objectives, snap)
        active_job = self._active_job_dict()

        decision = sup.next_supervisor_decision(
            ledger_view,
            objectives,
            active_job,
            quest_res,
            strategist_model=self.strategist_model,
            fixture_dir=self.fixture_dir,
        )

        dispatched_job: Optional[Dict[str, Any]] = None
        escalation_result: Optional[Dict[str, Any]] = None

        if decision.action == "dispatch_runner":
            self.local_dispatches += 1
            if self.mode != "observe" and decision.runner_dispatch:
                rd = decision.runner_dispatch
                rkind = str(rd.get("runner_kind") or "walk")
                if rkind in tr.SUPPORTED_RUNNER_KINDS:
                    spec = dict(rd.get("spec") or {})
                    if not spec and objectives:
                        spec = dict(objectives[0].get("spec") or {})
                    if self.dry_run:
                        spec["dry_run"] = True
                    rec_job = self.job_manager.start_job(
                        rkind,
                        spec,
                        idempotency_key=str(rd["idempotency_key"]),
                        fencing_epoch=fencing_epoch,
                    )
                    self.active_job_id = rec_job.job_id
                    dispatched_job = rec_job.to_dict()
        elif decision.action == "poll_runner":
            self.local_polls += 1
        elif decision.action == "escalate_strategist":
            self.cloud_escalations += 1
            self.llm_calls_total += int(decision.llm_calls)
            if self.active_job_id and active_job and active_job.get("status") == "ADMISSION_DENIED":
                self.active_job_id = None
            if self.mode != "observe" and not self.dry_run:
                handler = self.cloud_handler or _default_cloud_escalation_handler
                escalation_result = dict(handler(decision))

        out = {
            "ok": True,
            "mode": self.mode,
            "tick": ledger_view["tick"],
            "plan_version": plan_version,
            "fencing_epoch": fencing_epoch,
            "action": decision.action,
            "cloud_escalation": decision.cloud_escalation,
            "llm_calls": decision.llm_calls,
            "allow_game_image": decision.allow_game_image,
            "exception_kind": decision.exception_kind,
            "reason": decision.reason,
            "fixture_path": decision.fixture_path,
            "dispatched_job": dispatched_job,
            "escalation_result": escalation_result,
            "metrics": {
                "steps_total": self.steps_total,
                "local_dispatches": self.local_dispatches,
                "local_polls": self.local_polls,
                "cloud_escalations": self.cloud_escalations,
                "llm_calls_total": self.llm_calls_total,
            },
            "updated_ts_ms": int(time.time() * 1000),
        }
        self._write_state(out)
        return out

    def _write_state(self, payload: Mapping[str, Any]) -> None:
        if self.driver_state_path is not None:
            _atomic_write_json(self.driver_state_path, payload)

    def run_forever(self, *, poll_s: float = 2.0, max_steps: Optional[int] = None) -> int:
        steps = 0
        while True:
            self.step_once()
            steps += 1
            if max_steps is not None and steps >= max_steps:
                return 0
            time.sleep(max(0.2, float(poll_s)))


def _cli(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Charter v5 Outer-Loop Autonomous Driver")
    sub = parser.add_subparsers(dest="cmd", required=True)

    for name in ("step", "run"):
        p = sub.add_parser(name, help=f"{'Execute one tick' if name == 'step' else 'Run outer loop'}")
        p.add_argument("--mode", choices=["observe", "hybrid", "exception-only"], default="observe")
        p.add_argument("--dry-run", action="store_true", help="Zero HID clicks / zero live LLM spawns")
        p.add_argument("--poll-s", type=float, default=2.0)
        p.add_argument("--max-steps", type=int, default=None)
        p.add_argument("--model", default=DEFAULT_STRATEGIST_MODEL)

    sub.add_parser("status", help="Read latest driver_state.json")

    args = parser.parse_args(argv)
    if args.cmd == "status":
        if DEFAULT_DRIVER_STATE_PATH.is_file():
            print(DEFAULT_DRIVER_STATE_PATH.read_text(encoding="utf-8"))
            return 0
        print(json.dumps({"ok": False, "reason": "driver_state_not_found", "path": str(DEFAULT_DRIVER_STATE_PATH)}, indent=2))
        return 1

    driver = AutonomousDriver(
        mode=args.mode,
        strategist_model=args.model,
        dry_run=args.dry_run,
    )
    if args.cmd == "step":
        print(json.dumps(driver.step_once(), indent=2, default=str))
        return 0
    return driver.run_forever(poll_s=args.poll_s, max_steps=args.max_steps)


if __name__ == "__main__":
    raise SystemExit(_cli())
