#!/usr/bin/env python3
"""Cutover 2: Live Async Tactical Runner Executors (`walk`, `bank_ge`, `combat`, `dialogue_modal`).

Plugs real Layer-1/2/3 execution into `tools/tactical_runners.py` (`TacticalJobManager`):
- `walk`: plans global multi-modal routes via `world_graph.plan_global_route`, enforces
  Phase 2 `admission_gate` at every `PRE_EDGE_STAGING_STOP`, and executes hops/transitions
  via `fast_step.run_fast_steps` under linearizable epoch & modal fencing.
- `bank_ge`: runs verified `fast_step` bank loadout / GE buy-sell operations with optional
  pre-dispatch non-idempotent `IntentJournal` (`APPLIED / NOT_APPLIED / UNKNOWN`).
- `combat`: wraps `combat_t0.run_cast_loop` into bounded slices inside a long-running async
  job (eliminating the 30s cloud tool timeout), aborting cleanly on `fencing_epoch` jumps,
  unexpected modals, cancellation, boss defeat, or low-HP interrupt.
- `dialogue_modal`: runs `fast_step` `dialogue` / `modal` steps under epoch fencing.

Python 3.12+ standard library only.
"""
from __future__ import annotations

import os
import sys
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

_TOOLS_DIR = Path(__file__).resolve().parent
if str(_TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(_TOOLS_DIR))

try:
    from . import admission_gate
    from . import boss_state_machines
    from . import click_npc
    from . import combat_guard
    from . import combat_t0
    from . import cua_backend
    from . import fast_step
    from . import hid_broker
    from . import ledger_bundle
    from . import state_ledger
    from . import tactical_runners
    from . import use_object
    from . import world_graph
except ImportError:  # pragma: no cover - direct script execution
    import admission_gate  # type: ignore[no-redef]
    import boss_state_machines  # type: ignore[no-redef]
    import click_npc  # type: ignore[no-redef]
    import combat_guard  # type: ignore[no-redef]
    import combat_t0  # type: ignore[no-redef]
    import cua_backend  # type: ignore[no-redef]
    import fast_step  # type: ignore[no-redef]
    import hid_broker  # type: ignore[no-redef]
    import ledger_bundle  # type: ignore[no-redef]
    import state_ledger  # type: ignore[no-redef]
    import tactical_runners  # type: ignore[no-redef]
    import use_object  # type: ignore[no-redef]
    import world_graph  # type: ignore[no-redef]

DEFAULT_LIVE_LEDGER_DB = Path(
    os.environ.get(
        "OSRS_STATE_LEDGER_DB",
        str(Path.home() / "Developer/_machine-runs/osrs-pi-player/state_ledger.sqlite"),
    )
)
DEFAULT_LIVE_JOBS_DB = Path(
    os.environ.get(
        "OSRS_TACTICAL_JOBS_DB",
        str(Path.home() / "Developer/_machine-runs/osrs-pi-player/tactical_jobs.sqlite3"),
    )
)


class InvalidSpecError(ValueError):
    """Raised before HID acquisition when a runner spec has unknown, missing, or colliding fields."""


_COMBAT_ALLOWED_KEYS = frozenset({
    "target_name", "target", "boss", "npc_id", "spell", "tier", "encounter", "prayer",
    "style", "max_total_seconds", "max_seconds", "slice_seconds", "max_slices",
    "min_distance", "kite_tile", "melee_block_tile", "safespot_tile",
    "prefer_autocast", "no_autocast", "emergency_hp", "dry_run",
})
_WALK_ALLOWED_KEYS = frozenset({
    "dest", "goal_tile", "max_steps", "max_steps_per_hop", "hop", "lead", "arrive",
    "time_budget_s", "kite", "allow_low_hp", "minimap_only", "force_admit",
    "use_world_graph", "blocked_edges", "max_danger_tier", "state_caps", "dry_run",
})
_BANK_GE_ALLOWED_KEYS = frozenset({
    "operations", "mode", "action", "loadout", "keep", "item", "items", "qty",
    "price", "budget_cap", "bump", "slot", "max_steps", "resume_from_job_id", "dry_run",
})
_DIALOGUE_ALLOWED_KEYS = frozenset({
    "mode", "choices", "option_text_hashes", "target", "action", "max_steps", "dry_run",
})
_INTERACT_ALLOWED_KEYS = frozenset({
    "steps", "op", "action", "verb", "target", "object_name", "object_id", "npc_name",
    "npc_index", "item", "tile", "x", "y", "plane", "radius", "key", "dest", "choices",
    "max_steps", "max_retries", "expected_ui_generation", "dry_run",
})
_ENCOUNTER_TO_BOSS_NAME: Dict[str, str] = {
    "dagannoth_mother": "Dagannoth mother",
    "agrith_naar": "Agrith-Naar",
    "jungle_demon": "Jungle Demon",
    "elvarg": "Elvarg",
}
_SAFESPOT_FORBIDDEN_TARGETS = frozenset(
    {
        name.strip().lower()
        for name, prof in combat_guard.BOSS_PROFILES.items()
        if prof.get("safespot_supported") is False
    }
    | {
        name.strip().lower().replace(" ", "_").replace("-", "_")
        for name, prof in combat_guard.BOSS_PROFILES.items()
        if prof.get("safespot_supported") is False
    }
)


def normalize_and_validate_spec(kind: str, raw_spec: Mapping[str, Any]) -> Dict[str, Any]:
    """Validate and normalize a tactical runner spec fail-fast BEFORE acquiring HID.

    Rejects unknown keys, colliding alias pairs, invalid types, and safespot tiles
    on bosses where static safespotting is forbidden (`safespot_supported=False`).
    """
    if not isinstance(raw_spec, Mapping):
        raise InvalidSpecError("spec must be a JSON object")
    spec = dict(raw_spec)
    allowed_by_kind = {
        "combat": _COMBAT_ALLOWED_KEYS,
        "walk": _WALK_ALLOWED_KEYS,
        "bank_ge": _BANK_GE_ALLOWED_KEYS,
        "dialogue_modal": _DIALOGUE_ALLOWED_KEYS,
        "interact": _INTERACT_ALLOWED_KEYS,
    }
    allowed = allowed_by_kind.get(kind)
    if allowed is None:
        raise InvalidSpecError(f"Unsupported runner kind: {kind!r}")
    unknown = sorted(set(spec.keys()) - allowed)
    if unknown:
        raise InvalidSpecError(f"Unknown {kind} spec keys: {unknown}")

    if kind == "combat":
        # Colliding target alias checks
        if "target_name" in spec and ("target" in spec or "boss" in spec):
            raise InvalidSpecError("Conflicting combat target aliases: pass only one of target_name, target, or boss")
        if "target" in spec and "boss" in spec and str(spec["target"]).strip().casefold() != str(spec["boss"]).strip().casefold():
            raise InvalidSpecError("Conflicting combat target and boss values")
        if "max_total_seconds" in spec and "max_seconds" in spec:
            raise InvalidSpecError("Conflicting duration aliases: pass only one of max_total_seconds or max_seconds")
        if "prefer_autocast" in spec and "no_autocast" in spec:
            raise InvalidSpecError("Conflicting autocast aliases: pass only one of prefer_autocast or no_autocast")
        if "melee_block_tile" in spec and "safespot_tile" in spec:
            raise InvalidSpecError("Conflicting tile aliases: pass only one of melee_block_tile or safespot_tile")

        if "npc_id" in spec and spec["npc_id"] is not None:
            if isinstance(spec["npc_id"], bool) or not isinstance(spec["npc_id"], int):
                raise InvalidSpecError("npc_id must be a typed integer (never coerced into target_name)")

        raw_target = spec.pop("target", None)
        raw_boss = spec.pop("boss", None)
        if "target_name" not in spec:
            chosen = raw_target if raw_target is not None else raw_boss
            if chosen is None and spec.get("encounter"):
                chosen = _ENCOUNTER_TO_BOSS_NAME.get(str(spec["encounter"]).strip().lower())
            if chosen is not None:
                if isinstance(chosen, (int, bool)):
                    raise InvalidSpecError("target/boss must be a string NPC name; use npc_id for integer IDs")
                spec["target_name"] = str(chosen).strip()

        if "max_seconds" in spec:
            spec["max_total_seconds"] = float(spec.pop("max_seconds"))
        if "no_autocast" in spec:
            spec["prefer_autocast"] = not bool(spec.pop("no_autocast"))
        if "safespot_tile" in spec:
            spec["melee_block_tile"] = spec.pop("safespot_tile")

        # Manual spell_on_npc is mandatory for rapid elemental phase shifts (`spell="auto"`)
        if str(spec.get("spell") or "").strip().lower() == "auto":
            spec["prefer_autocast"] = False

        # Reject static safespot/melee_block_tile on bosses where safespot_supported=False
        t_norm = str(spec.get("target_name") or spec.get("encounter") or "").strip().lower()
        if spec.get("melee_block_tile") is not None and t_norm in _SAFESPOT_FORBIDDEN_TARGETS:
            raise InvalidSpecError(
                f"melee_block_tile/safespot_tile is forbidden for {t_norm!r} (safespot_supported=False)"
            )

        if not spec.get("dry_run") and not spec.get("target_name") and spec.get("npc_id") is None:
            raise InvalidSpecError("combat spec requires target_name/target/boss, encounter, or npc_id")
        return spec

    if kind == "walk":
        if "dest" not in spec and "goal_tile" not in spec:
            raise InvalidSpecError("walk spec requires 'dest' or 'goal_tile'")
        if "max_steps" in spec and "max_steps_per_hop" not in spec:
            spec["max_steps_per_hop"] = int(spec["max_steps"])
        return spec

    if kind == "bank_ge":
        has_ops = bool(spec.get("operations"))
        has_loadout = bool(spec.get("loadout"))
        has_action = bool(spec.get("action"))
        if not (has_ops or has_loadout or has_action):
            raise InvalidSpecError("bank_ge spec requires 'operations', 'loadout', or an 'action' (e.g. deposit_all / buy / sell)")
        return spec

    if kind == "interact":
        has_steps = isinstance(spec.get("steps"), list) and len(spec["steps"]) > 0
        has_single = bool(
            spec.get("target")
            or spec.get("object_name")
            or spec.get("object_id") is not None
            or spec.get("npc_name")
            or spec.get("npc_index") is not None
            or spec.get("key")
            or spec.get("dest")
        )
        if not (has_steps or has_single):
            raise InvalidSpecError(
                "interact spec requires 'steps' or a target/object_name/object_id/npc_name/key/dest"
            )
        return spec

    return spec


def _extract_player_tile(snap: Mapping[str, Any]) -> Optional[Tuple[int, int, int]]:
    pl = snap.get("player") if isinstance(snap.get("player"), Mapping) else {}
    raw = pl.get("tile")
    if isinstance(raw, (list, tuple)) and len(raw) >= 2:
        return (int(raw[0]), int(raw[1]), int(raw[2]) if len(raw) >= 3 else 0)
    if pl.get("x") is not None and pl.get("y") is not None:
        return (int(pl["x"]), int(pl["y"]), int(pl.get("plane") or 0))
    return None


def _parse_dest_tile(
    raw_dest: Any,
    *,
    graph: Optional[world_graph.WorldGraph] = None,
) -> Tuple[int, int, int]:
    if isinstance(raw_dest, (list, tuple)) and len(raw_dest) >= 2:
        return (int(raw_dest[0]), int(raw_dest[1]), int(raw_dest[2]) if len(raw_dest) >= 3 else 0)
    if isinstance(raw_dest, Mapping) and "x" in raw_dest and "y" in raw_dest:
        return (int(raw_dest["x"]), int(raw_dest["y"]), int(raw_dest.get("plane", 0)))
    if isinstance(raw_dest, str):
        s = raw_dest.strip()
        parts = [p.strip() for p in s.split(",")]
        if len(parts) in (2, 3) and all(p.lstrip("-").isdigit() for p in parts):
            return (int(parts[0]), int(parts[1]), int(parts[2]) if len(parts) == 3 else 0)
        wg = graph if graph is not None else world_graph.load_default_world_graph()
        return wg.landmark(s)
    raise ValueError(f"Unsupported destination specification: {raw_dest!r}")


def _state_caps_from_snapshot(
    snap: Mapping[str, Any],
    *,
    equipment: Any = None,
    quests: Any = None,
) -> Dict[str, Any]:
    skills: Dict[str, int] = {}
    raw_skills = snap.get("skills")
    if isinstance(raw_skills, Mapping):
        for k, v in raw_skills.items():
            if isinstance(v, Mapping):
                lvl = v.get("level") or v.get("base_level")
                if lvl is not None:
                    skills[str(k)] = int(lvl)
            elif isinstance(v, (int, float)):
                skills[str(k)] = int(v)
    items: List[str] = []
    for it in (snap.get("inventory") or []):
        if isinstance(it, Mapping) and it.get("name"):
            items.append(str(it["name"]))
    eq_list = equipment.get("equipment") if isinstance(equipment, Mapping) and "equipment" in equipment else equipment
    if isinstance(eq_list, Mapping):
        for v in eq_list.values():
            if isinstance(v, Mapping) and v.get("name"):
                items.append(str(v["name"]))
    elif isinstance(eq_list, list):
        for v in eq_list:
            if isinstance(v, Mapping) and v.get("name"):
                items.append(str(v["name"]))
    completed_quests: List[str] = []
    q_list = quests.get("quests") if isinstance(quests, Mapping) else quests
    if isinstance(q_list, list):
        for q in q_list:
            if isinstance(q, Mapping) and str(q.get("state", "")).upper() == "FINISHED":
                if q.get("name"):
                    completed_quests.append(str(q["name"]))
    return {
        "members": True,
        "skills": skills,
        "items": items,
        "quests": completed_quests,
    }


def _reconcile_live_ledger(
    ledger: state_ledger.StateLedger,
    snap: Mapping[str, Any],
    *,
    equipment: Any = None,
) -> int:
    rec_snap = dict(snap)
    if "equipment" not in rec_snap:
        if isinstance(equipment, Mapping) and "equipment" in equipment:
            rec_snap["equipment"] = equipment["equipment"]
        elif isinstance(equipment, (list, Mapping)):
            rec_snap["equipment"] = equipment
        else:
            rec_snap["equipment"] = []
    bank_payload = rec_snap.get("bank_cache") if isinstance(rec_snap.get("bank_cache"), Mapping) else None
    cbt = rec_snap.get("combat") if isinstance(rec_snap.get("combat"), Mapping) else {}
    vars_payload = {"varbits": {"276": int(cbt["autocast_spell"])}} if cbt.get("autocast_spell") is not None else None
    ledger.reconcile_rpc_snapshot(
        rec_snap,
        bank=bank_payload,
        vars_payload=vars_payload,
        source="live_runner",
    )
    return int(rec_snap.get("tick") or 0)


def build_live_executors(
    *,
    rpc: Optional[Any] = None,
    ledger: Optional[state_ledger.StateLedger] = None,
    ledger_db: Optional[Path] = None,
    world_graph_obj: Optional[world_graph.WorldGraph] = None,
    fast_step_fn: Optional[Callable[..., Dict[str, Any]]] = None,
    combat_fn: Optional[Callable[..., Dict[str, Any]]] = None,
    use_object_fn: Optional[Callable[..., Dict[str, Any]]] = None,
    use_item_fn: Optional[Callable[..., Dict[str, Any]]] = None,
    click_npc_fn: Optional[Callable[..., Dict[str, Any]]] = None,
    key_fn: Optional[Callable[[str], Dict[str, Any]]] = None,
    default_dry_run: bool = False,
) -> Dict[str, tactical_runners.RunnerExecutor]:
    """Build real live executors for all 4 tactical runner kinds."""

    def _get_rpc() -> Any:
        return rpc if rpc is not None else cua_backend.RpcHttpClient(timeout=1.0)

    def _get_ledger() -> state_ledger.StateLedger:
        if ledger is not None:
            return ledger
        db = ledger_db if ledger_db is not None else DEFAULT_LIVE_LEDGER_DB
        if db != Path(":memory:") and db.parent.exists():
            return state_ledger.StateLedger(db)
        return state_ledger.StateLedger(":memory:")

    def _run_fast(mode: str, **kwargs: Any) -> Dict[str, Any]:
        fn = fast_step_fn if fast_step_fn is not None else fast_step.run_fast_steps
        return fn(mode, **kwargs)

    def _run_combat(**kwargs: Any) -> Dict[str, Any]:
        fn = combat_fn if combat_fn is not None else combat_t0.run_cast_loop
        return fn(**kwargs)

    def _read_snap_and_equip(rpc_cli: Any) -> Tuple[Dict[str, Any], Any]:
        snap = dict(rpc_cli.snapshot() or {})
        equip: Any = None
        try:
            if hasattr(rpc_cli, "equipment"):
                equip = rpc_cli.equipment()
            elif hasattr(rpc_cli, "get"):
                equip = rpc_cli.get("/v1/equipment")
        except Exception:
            equip = None
        return snap, equip

    # 1. WALK / GLOBAL WORLD-GRAPH EXECUTOR
    def live_walk_executor(ctx: tactical_runners.RunnerContext) -> Dict[str, Any]:
        spec = normalize_and_validate_spec("walk", ctx.spec)
        dry_run = bool(spec.get("dry_run", default_dry_run))
        force_admit = bool(spec.get("force_admit", False))
        use_world_graph = bool(spec.get("use_world_graph", True))
        max_steps_per_hop = int(spec.get("max_steps_per_hop", spec.get("max_steps", 20)))
        walk_extra_opts: Dict[str, Any] = {}
        for opt_k in ("hop", "lead", "arrive", "time_budget_s", "minimap_only"):
            if spec.get(opt_k) is not None:
                walk_extra_opts[opt_k] = spec[opt_k]
        if spec.get("kite") or spec.get("allow_low_hp"):
            walk_extra_opts["allow_low_hp"] = True
            walk_extra_opts["kite"] = True
        raw_dest = spec.get("dest", spec.get("goal_tile"))

        rpc_cli = _get_rpc()
        wg = world_graph_obj if world_graph_obj is not None else world_graph.load_default_world_graph()
        dest_tile = _parse_dest_tile(raw_dest, graph=wg)

        snap, equip = _read_snap_and_equip(rpc_cli)
        start_tile = _extract_player_tile(snap)
        if start_tile is None:
            return {"kind": "walk", "status": "error", "reason": "player_tile_unavailable"}

        quests = None
        try:
            if hasattr(rpc_cli, "get"):
                quests = rpc_cli.get("/v1/quests")
        except Exception:
            quests = None

        planned_steps: List[world_graph.RouteStep] = []
        route_summary: Dict[str, Any] = {}
        if use_world_graph:
            caps = spec.get("state_caps") or _state_caps_from_snapshot(snap, equipment=equip, quests=quests)
            route = world_graph.plan_global_route(
                start_tile,
                dest_tile,
                graph=wg,
                state_caps=caps,
                live_blocked_edges=spec.get("blocked_edges"),
                max_danger_tier=int(spec.get("max_danger_tier", 2)),
            )
            route_summary = {
                "found": route.found,
                "total_cost_ticks": route.total_cost_ticks,
                "max_danger_tier_crossed": route.max_danger_tier_crossed,
                "num_steps": len(route.steps),
            }
            if route.found:
                planned_steps = list(route.steps)

        if not planned_steps:
            planned_steps = [
                world_graph.RouteStep(
                    step_type=world_graph.STEP_WALK,
                    src_tile=start_tile,
                    dst_tile=dest_tile,
                    kind="WALK_LINK",
                    cost_ticks=world_graph.walk_cost_ticks(start_tile, dest_tile),
                )
            ]

        active_ledger = _get_ledger()
        executed: List[Dict[str, Any]] = []
        for idx, step in enumerate(planned_steps, start=1):
            step_dest_str = f"{step.dst_tile[0]},{step.dst_tile[1]},{step.dst_tile[2]}"
            if step.step_type == world_graph.STEP_PRE_EDGE_STAGING_STOP:
                # Stage at pre-edge tile, refresh telemetry, and enforce Admission Gate before crossing!
                def _do_staging(s: world_graph.RouteStep = step, ds: str = step_dest_str) -> Dict[str, Any]:
                    cur_snap, cur_equip = _read_snap_and_equip(rpc_cli)
                    cur_pt = _extract_player_tile(cur_snap)
                    if cur_pt is not None and world_graph.chebyshev_distance(cur_pt, s.dst_tile) > 4:
                        walk_res = _run_fast(
                            "walk",
                            dest=ds,
                            max_steps=max_steps_per_hop,
                            dry_run=dry_run,
                            force_admit=True,
                        )
                        if not dry_run and walk_res.get("status") not in ("completed", "arrived", "dry_run"):
                            return {"phase": "staging_walk_incomplete", "walk_result": walk_res}
                        cur_snap, cur_equip = _read_snap_and_equip(rpc_cli)
                        cur_pt = _extract_player_tile(cur_snap)

                    tick = _reconcile_live_ledger(active_ledger, cur_snap, equipment=cur_equip)
                    next_dst = s.contract.dst_tile if s.contract is not None else dest_tile
                    cid = (
                        (s.contract.interaction.get("contract_id") if s.contract and isinstance(s.contract.interaction, Mapping) else None)
                        or admission_gate.infer_contract_for_crossing(cur_pt or s.dst_tile, next_dst)
                    )
                    if cid and not force_admit:
                        dec = admission_gate.evaluate_crossing_admission(
                            str(cid),
                            active_ledger,
                            current_tick=tick,
                            fencing_epoch=ctx.fencing_epoch,
                            player_tile=cur_pt or s.dst_tile,
                            crossing_dest_tile=next_dst,
                        )
                        if not dec.admitted:
                            return {
                                "phase": "admission_denied",
                                "admitted": False,
                                "contract_id": dec.contract_id,
                                "action": dec.action,
                                "reason": dec.reason,
                                "missing_supplies": list(dec.missing_supplies),
                                "gp_floor_overridden": dec.gp_floor_overridden,
                                "estimated_restock_cost_gp": dec.estimated_restock_cost_gp,
                            }
                    return {"phase": "staged_and_admitted", "admitted": True, "tile": list(s.dst_tile)}

                outcome = ctx.dispatch_step(f"staging_{idx}_{step.edge_id or 'edge'}", _do_staging)
                executed.append(outcome)
                if outcome.get("phase") == "admission_denied":
                    return {
                        "kind": "walk",
                        "status": "admission_denied",
                        "restock_needed": True,
                        "contract_id": outcome.get("contract_id"),
                        "action": outcome.get("action"),
                        "reason": outcome.get("reason"),
                        "missing_supplies": outcome.get("missing_supplies") or [],
                        "route": route_summary,
                        "steps_executed": executed,
                    }
                if outcome.get("phase") == "staging_walk_incomplete":
                    return {
                        "kind": "walk",
                        "status": "staging_blocked",
                        "route": route_summary,
                        "steps_executed": executed,
                    }
                continue

            if step.step_type == world_graph.STEP_WALK:
                def _do_walk(ds: str = step_dest_str) -> Dict[str, Any]:
                    return _run_fast(
                        "walk",
                        dest=ds,
                        max_steps=max_steps_per_hop,
                        dry_run=dry_run,
                        force_admit=force_admit,
                        **walk_extra_opts,
                    )

                res = ctx.dispatch_step(f"walk_{idx}_{step_dest_str}", _do_walk)
                executed.append({"step": "WALK", "dest": list(step.dst_tile), "result": res})
                st = res.get("status")
                if st == "admission_denied":
                    return {
                        "kind": "walk",
                        "status": "admission_denied",
                        "restock_needed": True,
                        "contract_id": res.get("contract_id"),
                        "action": res.get("action"),
                        "reason": res.get("reason"),
                        "missing_supplies": res.get("missing_supplies") or [],
                        "route": route_summary,
                        "steps_executed": executed,
                    }
                if not dry_run and st not in ("completed", "arrived", "dry_run", "time_budget_reached"):
                    return {
                        "kind": "walk",
                        "status": st or "walk_stopped",
                        "reason": res.get("reason"),
                        "route": route_summary,
                        "steps_executed": executed,
                    }
                continue

            # STEP_TRANSITION
            def _do_transition(s: world_graph.RouteStep = step, ds: str = step_dest_str) -> Dict[str, Any]:
                inter = dict(s.contract.interaction) if (s.contract and isinstance(s.contract.interaction, Mapping)) else {}
                kind = s.kind.upper()
                if kind in ("TELEPORT", "FAIRY_RING", "SPIRIT_TREE", "CHARTER_BOAT"):
                    target = str(inter.get("target") or inter.get("code") or (s.contract.name if s.contract else ds))
                    return _run_fast("travel", target=target, max_steps=6, dry_run=dry_run)
                if kind == "WARNING_MODAL_GATE":
                    target = str(inter.get("object") or inter.get("target") or (s.contract.name if s.contract else "pass"))
                    return _run_fast("modal", target=target, max_steps=6, dry_run=dry_run)
                return _run_fast("walk", dest=ds, max_steps=max_steps_per_hop, dry_run=dry_run, force_admit=force_admit)

            res = ctx.dispatch_step(f"transition_{idx}_{step.kind}_{step.edge_id or 'edge'}", _do_transition)
            executed.append({"step": "TRANSITION", "kind": step.kind, "edge_id": step.edge_id, "result": res})
            st = res.get("status")
            if not dry_run and st not in ("completed", "arrived", "dry_run"):
                return {
                    "kind": "walk",
                    "status": st or "transition_stopped",
                    "edge_id": step.edge_id,
                    "reason": res.get("reason"),
                    "route": route_summary,
                    "steps_executed": executed,
                }

        return {
            "kind": "walk",
            "status": "dry_run" if dry_run else "completed",
            "dest": list(dest_tile),
            "route": route_summary,
            "steps_executed": executed,
        }

    # 2. BANK / GE RESTOCK EXECUTOR
    def live_bank_ge_executor(ctx: tactical_runners.RunnerContext) -> Dict[str, Any]:
        spec = normalize_and_validate_spec("bank_ge", ctx.spec)
        dry_run = bool(spec.get("dry_run", default_dry_run))
        operations = list(spec.get("operations") or [])
        if not operations:
            if spec.get("loadout"):
                op_entry: Dict[str, Any] = {
                    "mode": "bank",
                    "loadout": spec["loadout"],
                    "keep": spec.get("keep"),
                }
                if spec.get("max_steps") is not None:
                    op_entry["max_steps"] = int(spec["max_steps"])
                operations = [op_entry]
            elif spec.get("action"):
                mode = str(spec.get("mode") or ("ge" if spec.get("price") is not None else "bank"))
                op_entry = {"mode": mode, "action": spec["action"]}
                for k in ("item", "items", "qty", "price", "budget_cap", "bump", "slot", "max_steps"):
                    if spec.get(k) is not None:
                        op_entry[k] = spec[k]
                operations = [op_entry]
            else:
                raise InvalidSpecError("bank_ge spec requires 'operations', 'loadout', or 'action'")

        results: List[Dict[str, Any]] = []
        for idx, op in enumerate(operations, start=1):
            op_map = dict(op)
            mode = str(op_map.pop("mode", "bank"))
            if mode not in ("bank", "ge", "equip"):
                raise ValueError(f"Unsupported bank_ge op mode: {mode!r}")
            op_dry = bool(op_map.pop("dry_run", dry_run))

            def _do_op(m: str = mode, kw: Dict[str, Any] = op_map, dr: bool = op_dry) -> Dict[str, Any]:
                return _run_fast(m, dry_run=dr, **kw)

            res = ctx.dispatch_step(f"bank_ge_{idx}_{mode}", _do_op)
            results.append({"index": idx, "mode": mode, "result": res})
            if not op_dry and res.get("status") not in ("completed", "dry_run"):
                return {
                    "kind": "bank_ge",
                    "status": res.get("status") or "stopped",
                    "reason": res.get("reason"),
                    "operations_completed": idx - 1,
                    "results": results,
                }
        return {
            "kind": "bank_ge",
            "status": "dry_run" if dry_run else "completed",
            "operations_completed": len(results),
            "results": results,
        }

    # 3. CONTINUOUS ASYNC BOSS / COMBAT EXECUTOR (NO 30s TIMEOUT!)
    def live_combat_executor(ctx: tactical_runners.RunnerContext) -> Dict[str, Any]:
        spec = normalize_and_validate_spec("combat", ctx.spec)
        dry_run = bool(spec.get("dry_run", default_dry_run))
        spell = str(spec.get("spell") or "Water Blast")
        target_name = spec.get("target_name")
        npc_id = spec.get("npc_id")
        tier = spec.get("tier")
        max_total_s = max(5.0, float(spec.get("max_total_seconds", 180.0)))
        slice_s = max(3.0, min(25.0, float(spec.get("slice_seconds", 20.0))))
        min_distance = int(spec.get("min_distance", 2))
        raw_melee_block = spec.get("melee_block_tile")
        melee_block_tile = tuple(raw_melee_block) if isinstance(raw_melee_block, (list, tuple)) else None
        raw_kite = spec.get("kite_tile")
        kite_tile = tuple(raw_kite) if isinstance(raw_kite, (list, tuple)) else None
        prefer_autocast = bool(spec.get("prefer_autocast", True))
        emergency_hp = int(spec.get("emergency_hp", 12))
        max_slices = max(1, int(spec.get("max_slices", max(1, int((max_total_s + slice_s - 1) // slice_s)))))

        t0 = time.monotonic()
        slices_done = 0
        total_casts = 0
        last_res: Dict[str, Any] = {}
        rpc_cli = _get_rpc()

        # Resolve typed npc_id to canonical NPC name before combat_t0 / BOSS_PROFILES lookup
        if target_name is None and npc_id is not None:
            try:
                ents = rpc_cli.entities(radius=24) if hasattr(rpc_cli, "entities") else (rpc_cli.get("/v1/entities?radius=24") or {})
                npcs = ents.get("npcs") if isinstance(ents, Mapping) else []
                for n in (npcs or []):
                    if isinstance(n, Mapping) and (n.get("id") == npc_id or n.get("index") == npc_id) and n.get("name"):
                        target_name = str(n["name"])
                        break
            except Exception:
                pass
            if target_name is None and not dry_run:
                return {
                    "kind": "combat",
                    "status": "boss_not_found",
                    "reason": f"npc_id_{npc_id}_not_found",
                    "npc_id": npc_id,
                    "slices_completed": 0,
                    "total_casts": 0,
                }

        # Re-check safespot_supported after resolving npc_id -> canonical target_name
        if melee_block_tile is not None and target_name:
            t_resolved = target_name.strip().lower()
            if t_resolved in _SAFESPOT_FORBIDDEN_TARGETS:
                raise InvalidSpecError(
                    f"melee_block_tile/safespot_tile is forbidden for {target_name!r} (safespot_supported=False)"
                )

        if dry_run:
            snap, _ = _read_snap_and_equip(rpc_cli)
            out = ctx.dispatch_step(
                "combat_dry_run",
                lambda: {
                    "dry_run": True,
                    "spell": spell,
                    "target_name": target_name,
                    "npc_id": npc_id,
                    "prefer_autocast": prefer_autocast,
                    "melee_block_tile": list(melee_block_tile) if melee_block_tile else None,
                    "kite_tile": list(kite_tile) if kite_tile else None,
                    "tick": snap.get("tick"),
                    "hp": (snap.get("player") or {}).get("hp"),
                },
            )
            return {"kind": "combat", "status": "dry_run", "slices": 0, "preview": out}

        # Charter v6.11 Batch 2: hard pre-engagement PRECHECK for gated bosses (Elvarg / Jungle Demon)
        t_low = str(target_name or spec.get("encounter") or "").strip().lower().replace("-", "_").replace(" ", "_")
        if t_low in ("elvarg", "jungle_demon"):
            snap0, equip0 = _read_snap_and_equip(rpc_cli)
            inv0 = snap0.get("inventory") if isinstance(snap0.get("inventory"), list) else []
            eq_raw = equip0.get("equipment") if isinstance(equip0, Mapping) and "equipment" in equip0 else equip0
            eq_list = list(eq_raw.values()) if isinstance(eq_raw, Mapping) else (list(eq_raw) if isinstance(eq_raw, list) else [])
            if t_low == "elvarg":
                sm = boss_state_machines.ElvargStateMachine()
                dec = sm.step(
                    in_lair=False,
                    player_tile=_extract_player_tile(snap0),
                    boss_tile=None,
                    equipment=eq_list,
                    inventory=inv0,
                )
                if dec.action == "block_precheck":
                    return {
                        "kind": "combat",
                        "status": "admission_denied",
                        "reason": dec.reason,
                        "missing": dec.details.get("missing", []),
                        "target_name": target_name,
                        "slices_completed": 0,
                        "total_casts": 0,
                    }
            elif t_low == "jungle_demon":
                sm = boss_state_machines.JungleDemonStateMachine()
                dec = sm.step(
                    in_arena=False,
                    player_tile=_extract_player_tile(snap0),
                    boss_tile=None,
                    boss_hp_pct=100.0,
                    inventory=inv0,
                )
                if dec.action == "block_precheck":
                    return {
                        "kind": "combat",
                        "status": "admission_denied",
                        "reason": dec.reason,
                        "missing": dec.details.get("missing", []),
                        "target_name": target_name,
                        "slices_completed": 0,
                        "total_casts": 0,
                    }

        for slice_idx in range(1, max_slices + 1):
            remaining = max_total_s - (time.monotonic() - t0)
            if remaining <= 0.5:
                break
            this_slice = min(slice_s, remaining)

            def _do_slice(dur: float = this_slice) -> Dict[str, Any]:
                combat_kwargs: Dict[str, Any] = {
                    "spell": spell,
                    "target_name": target_name,
                    "tier": tier,
                    "max_seconds": dur,
                    "hard_cap_seconds": dur + 2.0,
                    "min_distance": min_distance,
                    "kite_tile": kite_tile,
                    "prefer_autocast": prefer_autocast,
                    "emergency_hp": emergency_hp,
                    "rpc": rpc_cli,
                }
                if melee_block_tile is not None:
                    combat_kwargs["melee_block_tile"] = melee_block_tile
                return _run_combat(**combat_kwargs)

            last_res = ctx.dispatch_step(f"combat_slice_{slice_idx}", _do_slice)
            slices_done += 1
            total_casts += int(
                last_res.get("casts_confirmed")
                or last_res.get("casts")
                or last_res.get("casts_attempted")
                or 0
            )
            reason = str(last_res.get("reason") or "")
            status = str(last_res.get("status") or "")
            if status in ("boss_not_found", "target_dead", "target_gone", "defeated", "low_hp_abort", "error", "aborted"):
                return {
                    "kind": "combat",
                    "status": status,
                    "reason": reason or status,
                    "target_name": target_name,
                    "slices_completed": slices_done,
                    "total_casts": total_casts,
                    "last_slice": last_res,
                }
            if reason in ("boss_not_found", "target_dead", "target_defeated", "target_not_found", "low_hp", "out_of_runes", "fencing_epoch_changed"):
                return {
                    "kind": "combat",
                    "status": "completed" if reason in ("target_dead", "target_defeated") else reason,
                    "reason": reason,
                    "target_name": target_name,
                    "slices_completed": slices_done,
                    "total_casts": total_casts,
                    "last_slice": last_res,
                }

        return {
            "kind": "combat",
            "status": "no_casts_timeout" if total_casts == 0 else "max_duration_reached",
            "reason": "zero_casts_before_timeout" if total_casts == 0 else "max_duration_reached",
            "target_name": target_name,
            "slices_completed": slices_done,
            "total_casts": total_casts,
            "last_slice": last_res,
        }

    def _current_ui_generation() -> Optional[int]:
        try:
            if hid_broker.DEFAULT_CONTROL_DB.is_file():
                store = hid_broker.ControlPlaneStore(hid_broker.DEFAULT_CONTROL_DB)
                return int(store.snapshot_meta().get("ui_generation") or 0)
        except Exception:
            pass
        return None

    def _safe_bundle(
        rpc_cli: Any,
        *,
        prev_bundle: Optional[Mapping[str, Any]] = None,
        keep_inv_counts: bool = False,
    ) -> Optional[Dict[str, Any]]:
        try:
            snap = rpc_cli.snapshot()
            ep = cua_backend.get_fencing_epoch() if hasattr(cua_backend, "get_fencing_epoch") else None
            ui_gen = _current_ui_generation()
            b = ledger_bundle.build_ledger_bundle(snap, prev_bundle=prev_bundle, fencing_epoch=ep, ui_generation=ui_gen)
            if not keep_inv_counts:
                b.pop("inv_counts", None)
            return b
        except Exception:
            return None

    def _press_key_step(key_name: str, rpc_cli: Any) -> Dict[str, Any]:
        if key_fn is not None:
            return key_fn(key_name)
        cua_backend.run_steps([{"action": "key", "key": str(key_name)}], delay_ms=0, foreground_fallback=True, rpc=rpc_cli)
        return {"ok": True, "status": "completed", "key": str(key_name)}

    def _resolve_object_target(
        rpc_cli: Any,
        *,
        object_id: Optional[int],
        object_query: Optional[str],
        tile: Optional[Tuple[int, int, int]],
        verb: Optional[str],
        radius: int = 20,
    ) -> Tuple[Optional[int], Optional[Tuple[int, int, int]], Optional[str]]:
        if object_id is not None and tile is not None:
            return int(object_id), tile, object_query
        ents = rpc_cli.entities(radius=radius) if hasattr(rpc_cli, "entities") else (rpc_cli.get(f"/v1/entities?radius={radius}") or {})
        objs = ents.get("objects") if isinstance(ents, Mapping) else []
        snap = rpc_cli.snapshot() if hasattr(rpc_cli, "snapshot") else {}
        canvas_size = snap.get("canvas_size") if isinstance(snap, Mapping) else None
        if object_query and hasattr(use_object, "find_visible_object_by_query"):
            cand = use_object.find_visible_object_by_query(ents, str(object_query), canvas_size, verb=verb)
            if isinstance(cand, Mapping) and cand.get("id") is not None and isinstance(cand.get("tile"), (list, tuple)) and len(cand["tile"]) >= 2:
                ct = cand["tile"]
                return int(cand["id"]), (int(ct[0]), int(ct[1]), int(ct[2]) if len(ct) >= 3 else 0), str(cand.get("name") or object_query)
        q_low = str(object_query or "").strip().lower()
        for obj in (objs or []):
            if not isinstance(obj, Mapping):
                continue
            oid = obj.get("id")
            oname = str(obj.get("name") or "").strip()
            otile = obj.get("tile")
            if not isinstance(otile, (list, tuple)) or len(otile) < 2:
                continue
            if object_id is not None and oid == int(object_id):
                return int(oid), (int(otile[0]), int(otile[1]), int(otile[2]) if len(otile) >= 3 else 0), oname or object_query
            if q_low and q_low in oname.lower():
                acts = [str(a).strip().lower() for a in (obj.get("actions") or []) if a]
                if not verb or verb.lower() in acts or not acts:
                    return int(oid), (int(otile[0]), int(otile[1]), int(otile[2]) if len(otile) >= 3 else 0), oname
        return object_id, tile, object_query

    # 4. DIALOGUE / MODAL EXECUTOR (Charter v8.10: option-text-hash bound + group-229 Space fallback + atomic ledger bundle)
    def live_dialogue_modal_executor(ctx: tactical_runners.RunnerContext) -> Dict[str, Any]:
        spec = normalize_and_validate_spec("dialogue_modal", ctx.spec)
        dry_run = bool(spec.get("dry_run", default_dry_run))
        mode = str(spec.get("mode", "dialogue"))
        if mode not in ("dialogue", "modal"):
            raise ValueError(f"Unsupported dialogue_modal mode: {mode!r}")
        rpc_cli = _get_rpc()
        before_bundle = _safe_bundle(rpc_cli, keep_inv_counts=True)
        kwargs: Dict[str, Any] = {
            "dry_run": dry_run,
            "max_steps": int(spec.get("max_steps", 25)),
        }
        choices = list(spec["choices"]) if spec.get("choices") else []
        choice_hashes = [ledger_bundle.option_text_hash(c) for c in choices]
        if choices:
            kwargs["choices"] = choices
        if spec.get("target"):
            kwargs["target"] = spec["target"]
        if spec.get("action"):
            kwargs["action"] = spec["action"]
        res = ctx.dispatch_step(f"{mode}_run", lambda: _run_fast(mode, **kwargs))

        # Bounded Space-key fallback for non-standard group-229 message-box continue dialogs
        space_fallbacks = 0
        if not dry_run and mode == "dialogue" and str(res.get("status") or "").lower() == "escalated":
            for _ in range(3):
                try:
                    snap_chk = rpc_cli.snapshot()
                except Exception:
                    break
                dlg_chk = snap_chk.get("dialogue") if isinstance(snap_chk.get("dialogue"), Mapping) else {}
                dlg_open = bool(dlg_chk.get("open"))
                opts = dlg_chk.get("options") if isinstance(dlg_chk.get("options"), list) else []
                if not dlg_open or len(opts) > 0:
                    break
                ctx.dispatch_step(f"dialogue_space_fallback_{space_fallbacks + 1}", lambda: _press_key_step("space", rpc_cli))
                space_fallbacks += 1
                time.sleep(0.65)
            if space_fallbacks > 0:
                try:
                    snap_after = rpc_cli.snapshot()
                    dlg_after = snap_after.get("dialogue") if isinstance(snap_after.get("dialogue"), Mapping) else {}
                    if not dlg_after.get("open"):
                        res = {**res, "status": "completed", "space_fallbacks": space_fallbacks}
                except Exception:
                    pass

        after_bundle = _safe_bundle(rpc_cli, prev_bundle=before_bundle)
        return {
            "kind": "dialogue_modal",
            "status": res.get("status") or ("dry_run" if dry_run else "completed"),
            "option_text_hashes": choice_hashes,
            "space_fallbacks": space_fallbacks,
            "result": res,
            "ledger_bundle": after_bundle,
        }

    # 5. COMPILED UI_GENERATION-FENCED INTERACT RUNNER (Charter v8.10 Stage 0B: real use_object/click_npc/use_item/dialogue/walk/key)
    def live_interact_executor(ctx: tactical_runners.RunnerContext) -> Dict[str, Any]:
        spec = normalize_and_validate_spec("interact", ctx.spec)
        dry_run = bool(spec.get("dry_run", default_dry_run))
        rpc_cli = _get_rpc()
        before_bundle = _safe_bundle(rpc_cli, keep_inv_counts=True)
        expected_ui_gen = spec.get("expected_ui_generation")
        if expected_ui_gen is None:
            expected_ui_gen = _current_ui_generation()

        raw_steps = spec.get("steps")
        if isinstance(raw_steps, list) and raw_steps:
            steps = [dict(s) for s in raw_steps if isinstance(s, Mapping)]
        else:
            if spec.get("op"):
                inferred_op = str(spec["op"])
            elif spec.get("item"):
                inferred_op = "use_item_on_object"
            elif spec.get("npc_name") or spec.get("npc_index") is not None:
                inferred_op = "click_npc"
            elif spec.get("key"):
                inferred_op = "key"
            elif spec.get("dest"):
                inferred_op = "walk"
            else:
                inferred_op = "use_object"
            steps = [{
                "op": inferred_op,
                "target": spec.get("target") or spec.get("object_name") or spec.get("npc_name"),
                "object_name": spec.get("object_name"),
                "object_id": spec.get("object_id"),
                "npc_name": spec.get("npc_name"),
                "npc_index": spec.get("npc_index"),
                "action": spec.get("action") or spec.get("verb"),
                "item": spec.get("item"),
                "tile": spec.get("tile") or ([spec["x"], spec["y"], spec.get("plane", 0)] if "x" in spec and "y" in spec else None),
                "radius": spec.get("radius", 20),
                "key": spec.get("key"),
                "dest": spec.get("dest"),
                "choices": spec.get("choices"),
                "max_steps": spec.get("max_steps"),
            }]

        executed: List[Dict[str, Any]] = []
        for idx, st in enumerate(steps, start=1):
            cur_ui_gen = _current_ui_generation()
            if expected_ui_gen is not None and cur_ui_gen is not None and int(cur_ui_gen) != int(expected_ui_gen):
                return {
                    "kind": "interact",
                    "status": "aborted",
                    "reason": "ui_generation_changed_mid_interact",
                    "expected_ui_generation": int(expected_ui_gen),
                    "observed_ui_generation": int(cur_ui_gen),
                    "steps_executed": len(executed),
                    "steps": executed,
                    "ledger_bundle": _safe_bundle(rpc_cli, prev_bundle=before_bundle),
                }
            op = str(st.get("op") or "use_object").strip().lower().replace("-", "_")
            target = st.get("target") or st.get("object_name") or st.get("npc_name")
            action = st.get("action") or st.get("verb")
            item = st.get("item")

            def _exec_one(
                _op: str = op,
                _st: Dict[str, Any] = st,
                _target: Any = target,
                _action: Any = action,
                _item: Any = item,
            ) -> Dict[str, Any]:
                if dry_run:
                    return {"dry_run": True, "op": _op, "target": _target, "action": _action, "item": _item, "status": "dry_run"}
                if _op in ("dialogue", "modal", "walk"):
                    kw: Dict[str, Any] = {"dry_run": False, "max_steps": int(_st.get("max_steps") or 20)}
                    if _st.get("choices"):
                        kw["choices"] = list(_st["choices"])
                    if _st.get("dest"):
                        kw["dest"] = _parse_dest_tile(_st["dest"], graph=world_graph_obj)
                    if _target:
                        kw["target"] = str(_target)
                    if _action:
                        kw["action"] = str(_action)
                    return _run_fast(_op, **kw)
                if _op in ("key", "press_key", "space"):
                    k = str(_st.get("key") or ("space" if _op == "space" else "space"))
                    return _press_key_step(k, rpc_cli)
                if _op == "wait":
                    secs = max(0.2, min(10.0, float(_st.get("seconds") or 0.65)))
                    time.sleep(secs)
                    return {"ok": True, "status": "completed", "waited_s": secs}
                if _op == "use_item_on_object":
                    if not _item or not _target:
                        return {"ok": False, "status": "error", "reason": "use_item_on_object_requires_item_and_target"}
                    if use_item_fn is not None:
                        return use_item_fn(str(_item), str(_target), rpc=rpc_cli)
                    out = use_object.use_item_on_object_rpc(
                        str(_item),
                        str(_target),
                        radius=int(_st.get("radius") or 20),
                        rpc=rpc_cli,
                    )
                    return dict(out) if isinstance(out, Mapping) else {"ok": True, "status": "completed"}
                if _op == "click_npc":
                    npc_name = str(_st.get("npc_name") or _target or "").strip() or None
                    npc_idx = int(_st["npc_index"]) if _st.get("npc_index") is not None else None
                    verb = str(_action or "Talk-to")
                    step_radius = int(_st["radius"]) if _st.get("radius") is not None else 16
                    step_max_dist = (
                        float(_st["max_dist"])
                        if _st.get("max_dist") is not None
                        else (8.0 if verb.strip().lower() == "attack" else None)
                    )
                    allow_fb = bool(_st.get("allow_index_fallback", False))
                    if click_npc_fn is not None:
                        return click_npc_fn(
                            name=npc_name,
                            verb=verb,
                            index=npc_idx,
                            radius=step_radius,
                            max_dist=step_max_dist,
                            allow_index_fallback=allow_fb,
                            rpc=rpc_cli,
                        )
                    out = click_npc.click_npc(
                        name=npc_name,
                        verb=verb,
                        index=npc_idx,
                        radius=step_radius,
                        max_dist=step_max_dist,
                        allow_index_fallback=allow_fb,
                        rpc=rpc_cli,
                    )
                    return dict(out) if isinstance(out, Mapping) else {"ok": True, "status": "completed"}
                # Default: use_object (resolves object_name via live /v1/entities automatically!)
                raw_tile = _st.get("tile")
                explicit_tile = (
                    (int(raw_tile[0]), int(raw_tile[1]), int(raw_tile[2]) if len(raw_tile) >= 3 else 0)
                    if isinstance(raw_tile, (list, tuple)) and len(raw_tile) >= 2
                    else ((int(_st["x"]), int(_st["y"]), int(_st.get("plane", 0))) if "x" in _st and "y" in _st else None)
                )
                oid = int(_st["object_id"]) if _st.get("object_id") is not None else None
                oquery = str(_st.get("object_name") or _target or "").strip() or None
                verb = str(_action or "Open")
                if use_object_fn is not None:
                    return use_object_fn(ident=oid, tile=explicit_tile, verb=verb, object_name=oquery, rpc=rpc_cli)
                resolved_id, resolved_tile, resolved_name = _resolve_object_target(
                    rpc_cli,
                    object_id=oid,
                    object_query=oquery,
                    tile=explicit_tile,
                    verb=verb,
                    radius=int(_st.get("radius") or 20),
                )
                if resolved_id is None or resolved_tile is None:
                    return {
                        "ok": False,
                        "status": "error",
                        "reason": f"object_not_found:{oquery or oid}",
                        "object_query": oquery,
                        "verb": verb,
                    }
                out = use_object.use_object_rpc(
                    resolved_id,
                    resolved_tile,
                    verb,
                    rpc=rpc_cli,
                )
                res_d = dict(out) if isinstance(out, Mapping) else {"ok": True, "status": "completed"}
                res_d.setdefault("resolved_object_id", resolved_id)
                res_d.setdefault("resolved_object_name", resolved_name)
                return res_d

            step_res = ctx.dispatch_step(f"interact_step_{idx}_{op}", _exec_one)
            executed.append({"index": idx, "op": op, "target": target, "result": step_res})
            st_status = str(step_res.get("status") or "").strip().lower()
            if st_status in tactical_runners.NON_COMPLETED_RESULT_STATUSES or step_res.get("ok") is False:
                return {
                    "kind": "interact",
                    "status": st_status or "error",
                    "reason": str(step_res.get("reason") or st_status or "interact_step_failed"),
                    "steps_executed": len(executed),
                    "steps": executed,
                    "ledger_bundle": _safe_bundle(rpc_cli, prev_bundle=before_bundle),
                }

        return {
            "kind": "interact",
            "status": "dry_run" if dry_run else "completed",
            "steps_executed": len(executed),
            "steps": executed,
            "ledger_bundle": _safe_bundle(rpc_cli, prev_bundle=before_bundle),
        }

    return {
        "walk": live_walk_executor,
        "bank_ge": live_bank_ge_executor,
        "combat": live_combat_executor,
        "dialogue_modal": live_dialogue_modal_executor,
        "interact": live_interact_executor,
    }


def create_live_job_manager(
    *,
    db_path: Optional[Path] = None,
    ledger_db: Optional[Path] = None,
    rpc: Optional[Any] = None,
    async_execution: bool = True,
    default_dry_run: bool = False,
) -> tactical_runners.TacticalJobManager:
    """Create a `TacticalJobManager` wired to live fencing_epoch, Tier A survival leases, RPC telemetry, and live executors."""
    rpc_cli = rpc if rpc is not None else cua_backend.RpcHttpClient(timeout=0.8)

    def _epoch_provider() -> int:
        if hasattr(cua_backend, "get_fencing_epoch"):
            return int(cua_backend.get_fencing_epoch())
        return 1

    def _telemetry_provider() -> Optional[Mapping[str, Any]]:
        try:
            snap = rpc_cli.snapshot()
            return snap if isinstance(snap, Mapping) else None
        except Exception:
            return None

    def _survival_state_provider() -> Optional[Mapping[str, Any]]:
        try:
            if not hid_broker.DEFAULT_CONTROL_DB.is_file():
                return None
            store = hid_broker.ControlPlaneStore(hid_broker.DEFAULT_CONTROL_DB)
            meta = store.snapshot_meta()
            tier = meta.get("survival_lease_tier")
            exp = meta.get("survival_lease_expires_mono_ms")
            if tier and exp and int(exp) > hid_broker._mono_ms():
                return {"active": True, "tier": str(tier)}
        except Exception:
            pass
        return {"active": False, "tier": None}

    executors = build_live_executors(
        rpc=rpc_cli,
        ledger_db=ledger_db,
        default_dry_run=default_dry_run,
    )
    return tactical_runners.TacticalJobManager(
        db_path=db_path if db_path is not None else DEFAULT_LIVE_JOBS_DB,
        initial_epoch=_epoch_provider(),
        epoch_provider=_epoch_provider,
        telemetry_provider=_telemetry_provider,
        survival_state_provider=_survival_state_provider,
        executors=executors,
        async_execution=async_execution,
    )
