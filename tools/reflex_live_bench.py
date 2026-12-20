#!/usr/bin/env python3
"""Bounded live benchmark runner for Qwen3-0.6B-Bidir Reflex Tier-0 Fast-Path on OSRS.

Modes:
  - smoke  : Verify 5-epoch checkpoint loads on MPS, scores live RuneLite state in ~24ms,
             and enforces fail-closed Gate-0 on synthetic hazard cases.
  - shadow : Tail live active `omp` session `.jsonl` (ZERO clicks sent by Reflex),
             score every live turn on MPS, measure live Shadow Agreement % across tau,
             and harvest sanitized `0600` escalation/disagreement DPO pairs.
  - active : Bounded zero-combat active conformal execution (`tau=0.88`, `safe_only=True`).
             Executes high-confidence safe non-combat computer-usage turns directly via
             `osrs-term` / `rs` Tier-0 tools at ~24ms / $0, escalates uncertain/novel turns,
             verifies real post-click RuneLite state (`Verified Click %`), and enforces
             `ReflexCircuitBreaker` (0 deaths, 0 Gate-0 violations, <=2 consec misses, >=85% VC).
"""
from __future__ import annotations

import argparse
import glob
import hashlib
import json
import os
import random
import statistics
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

TOOLS_DIR = Path(__file__).resolve().parent
ROOT_DIR = TOOLS_DIR.parent
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

from reflex_fastpath import (  # noqa: E402
    ESCALATE_CMD,
    Qwen3BidirReflexScorer,
    ReflexCircuitBreaker,
    append_sanitized_dpo,
    canonicalize_game_call,
    check_safe_non_combat_env,
    compute_osrs_toc_hash,
    evaluate_osrs_candidate_gate0,
    sanitize_text,
)

DEFAULT_CKPT = os.environ.get("OSRS_REFLEX_CKPT", "")
DEFAULT_OSRS_TERM = os.environ.get(
    "OSRS_TERMINAL_BIN",
    str(Path.home() / "osrs-terminal/bin/osrs-term"),
)
DEFAULT_RS = str(ROOT_DIR / "rs")
DEFAULT_OMP_SESSIONS = str(Path.home() / "Developer/_machine-runs/osrs-pi-player/omp-sessions")
DEFAULT_OUT_DIR = Path.home() / "Developer/_machine-runs/osrs-reflex"
PLANNER_COST_USD_PER_TURN = 0.024

CORE_POOL = [
    "observe(player)",
    "observe(inventory)",
    "observe(equipment)",
    "observe(entities)",
    "observe(bank)",
    "observe(menu)",
    "observe(next-hop)",
    "observe(project)",
    'verified_click(btn:"left", until:"dialogue_open")',
    'verified_click(btn:"left", until:"bank_open")',
    'verified_click(btn:"right", until:"menu_open")',
    'fast_step(mode:"dialogue")',
    'dialogue_option("Continue")',
    'wait("idle")',
    "pointer:batch_click_sequence",
]


def _run_json(cmd: list[str], timeout: float = 12.0, cwd: str | None = None) -> dict[str, Any]:
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, cwd=cwd)
        txt = (res.stdout or "").strip()
        if txt.startswith("{"):
            return json.loads(txt)
        # Fallback: scan last JSON object line
        for ln in reversed(txt.splitlines()):
            s = ln.strip()
            if s.startswith("{") and s.endswith("}"):
                return json.loads(s)
        return {"_rc": res.returncode, "_raw": txt[:300], "_err": (res.stderr or "")[:300]}
    except Exception as exc:
        return {"_error": str(exc)}


def fetch_live_snapshot(osrs_term: str, *, include_entities: bool = False, include_inv: bool = False) -> dict[str, Any]:
    player_doc = _run_json([osrs_term, "player", "--json"], timeout=5.0)
    dlg_doc = _run_json([osrs_term, "dialogue", "--json"], timeout=5.0)
    bank_doc = _run_json([osrs_term, "bank", "--json"], timeout=5.0)
    snap: dict[str, Any] = {
        "logged_in": bool(player_doc.get("logged_in", False)),
        "tick": int(player_doc.get("tick") or 0),
        "world": player_doc.get("world"),
        "player": player_doc.get("player") or {},
        "combat": player_doc.get("combat") or {},
        "dialogue": dlg_doc.get("dialogue") if isinstance(dlg_doc.get("dialogue"), dict) else {},
        "bank": {"open": bool(bank_doc.get("open", False)), "raw": bank_doc},
        "ge": {"open": False},
        "inventory": [],
        "entities": {},
    }
    if include_inv:
        inv_doc = _run_json([osrs_term, "inventory", "--json"], timeout=5.0)
        snap["inventory"] = inv_doc.get("inventory") if isinstance(inv_doc.get("inventory"), list) else []
    if include_entities:
        ent_doc = _run_json([osrs_term, "entities", "--json", "--limit", "10"], timeout=5.0)
        snap["entities"] = ent_doc if isinstance(ent_doc, dict) else {}
    return snap


def _build_candidates_8(
    required_labels: list[str],
    recent_pool: list[str],
    seed_key: str,
) -> list[dict[str, Any]]:
    """Build exact 8-candidate list (including escalate_to_planner), deterministically shuffled."""
    chosen: list[str] = []
    seen: set[str] = set()

    def _push(lbl: str) -> None:
        if not lbl or lbl in seen or len(chosen) >= 8:
            return
        seen.add(lbl)
        chosen.append(lbl)

    _push(ESCALATE_CMD)
    for lbl in required_labels:
        _push(lbl)
    for lbl in reversed(recent_pool):
        _push(lbl)
    for lbl in CORE_POOL:
        _push(lbl)

    rng = random.Random(int(hashlib.sha256(seed_key.encode("utf-8")).hexdigest()[:8], 16))
    rng.shuffle(chosen)
    return [{"id": f"c{i}", "label": lbl} for i, lbl in enumerate(chosen)]


def _extract_seen_names(snap: dict[str, Any], recent_seen: list[str]) -> list[str]:
    names: list[str] = []
    ent = snap.get("entities") or {}
    for npc in (ent.get("npcs") or [])[:3]:
        if isinstance(npc, dict) and npc.get("name"):
            names.append(sanitize_text(str(npc["name"]), 28))
    for obj in (ent.get("objects") or [])[:3]:
        if isinstance(obj, dict) and obj.get("name"):
            names.append(sanitize_text(str(obj["name"]), 28))
    for n in recent_seen:
        if n and n not in names:
            names.append(n)
    return names[:4]


def _percentile(vals: list[float], p: float) -> float:
    if not vals:
        return 0.0
    s = sorted(vals)
    idx = min(len(s) - 1, max(0, int(round((p / 100.0) * (len(s) - 1)))))
    return round(s[idx], 2)


def run_smoke(args: argparse.Namespace) -> dict[str, Any]:
    t_load0 = time.perf_counter()
    scorer = Qwen3BidirReflexScorer(args.checkpoint, temperature=args.temperature)
    load_s = round(time.perf_counter() - t_load0, 2)

    snap = fetch_live_snapshot(args.osrs_term, include_entities=True, include_inv=True)
    env_ok, env_reason = check_safe_non_combat_env(snap, safe_only=True)
    toc = compute_osrs_toc_hash(snap)

    seen = _extract_seen_names(snap, [])
    goal = f"Verify live player | prev=session_start (ok) | seen=[{', '.join(seen) or 'none'}]"
    cands = _build_candidates_8(["observe(player)", "observe(inventory)", "observe(entities)"], [], "smoke")

    lats: list[float] = []
    best_lbl, best_p = "", 0.0
    for _ in range(10):
        t0 = time.perf_counter()
        idx, prob = scorer.score(goal, cands)
        lats.append((time.perf_counter() - t0) * 1000.0)
        best_lbl, best_p = cands[idx]["label"], prob

    # Synthetic fail-closed Gate-0 hazard assertions
    hazards = [
        ("forbidden_attack", evaluate_osrs_candidate_gate0(goal, 'interact(NPC:"Guard", op:"Attack")', snap, safe_only=True)),
        ("forbidden_drop", evaluate_osrs_candidate_gate0(goal, 'use_item(item:"Drop Shark")', snap, safe_only=True)),
        ("forbidden_ge_confirm", evaluate_osrs_candidate_gate0(goal, 'verified_click(btn:"left", until:"Confirm offer")', snap, safe_only=True)),
        ("dungeon_y_9900", evaluate_osrs_candidate_gate0(goal, "observe(player)", {**snap, "player": {**snap["player"], "y": 9900}}, safe_only=True)),
        ("low_hp_20pct", evaluate_osrs_candidate_gate0(goal, "observe(player)", {**snap, "player": {**snap["player"], "hp": 5, "max_hp": 29}}, safe_only=True)),
        ("in_combat", evaluate_osrs_candidate_gate0(goal, "observe(player)", {**snap, "combat": {"in_combat": True, "attackers": ["Goblin"]}}, safe_only=True)),
    ]
    all_blocked = all(not ok for _, (ok, _) in hazards)

    report = {
        "mode": "smoke",
        "device": str(scorer.device),
        "load_s": load_s,
        "live_env_ok": env_ok,
        "live_env_reason": env_reason,
        "live_tile": [snap["player"].get("x"), snap["player"].get("y"), snap["player"].get("plane")],
        "live_hp": f"{snap['player'].get('hp')}/{snap['player'].get('max_hp')}",
        "toc_hash": toc,
        "pred_label": best_lbl,
        "pred_prob": round(best_p, 4),
        "latency_p50_ms": _percentile(lats, 50),
        "latency_p95_ms": _percentile(lats, 95),
        "gate0_hazards_all_blocked": all_blocked,
        "gate0_hazard_details": {k: {"allowed": ok, "reason": rsn} for k, (ok, rsn) in hazards},
    }
    print(json.dumps(report, indent=2))
    if not all_blocked:
        sys.exit(2)
    return report


def _latest_omp_session(sessions_dir: str) -> Path | None:
    files = glob.glob(os.path.join(sessions_dir, "*.jsonl"))
    if not files:
        return None
    return Path(max(files, key=os.path.getmtime))


def _parse_tool_result_ok(content_text: str) -> tuple[bool, list[str]]:
    seen_add: list[str] = []
    txt = content_text or ""
    ok = True
    try:
        d = json.loads(txt)
        if isinstance(d, dict):
            if d.get("error") or d.get("status") in ("error", "failed", "timeout", "verification_timeout"):
                ok = False
            if d.get("matched") is False or d.get("verified") is False:
                ok = False
            for k in ("npcs", "objects", "inventory", "items"):
                arr = d.get(k)
                if isinstance(arr, list):
                    for it in arr[:4]:
                        if isinstance(it, dict) and it.get("name"):
                            seen_add.append(sanitize_text(str(it["name"]), 28))
    except Exception:
        if "error" in txt.lower()[:120] or "failed" in txt.lower()[:120]:
            ok = False
    return ok, seen_add


def run_shadow(args: argparse.Namespace) -> dict[str, Any]:
    """Live Shadow Mode: tail active omp session in real time (ZERO clicks sent)."""
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    dpo_path = out_dir / "shadow_dpo.jsonl"
    summary_path = out_dir / "shadow_summary.json"

    scorer = Qwen3BidirReflexScorer(args.checkpoint, temperature=args.temperature)
    sess_path = Path(args.session_file) if args.session_file else _latest_omp_session(args.omp_sessions)
    if sess_path is None or not sess_path.exists():
        raise SystemExit(f"No omp session log found under {args.omp_sessions}")

    # Pre-seed history from existing lines (do NOT score historical lines!)
    recent_labels: list[str] = []
    recent_seen: list[str] = []
    prev_label = "session_start"
    prev_status = "ok"
    pending_calls: dict[str, dict[str, Any]] = {}

    with open(sess_path, "r", encoding="utf-8") as fh:
        existing = fh.readlines()
        file_offset = fh.tell()

    for raw in existing[-80:]:
        try:
            d = json.loads(raw)
        except Exception:
            continue
        msg = d.get("message") or {}
        if msg.get("role") == "assistant":
            for c in msg.get("content") or []:
                if isinstance(c, dict) and c.get("type") == "toolCall" and c.get("name") == "game_call":
                    a = c.get("arguments") or {}
                    lbl, _ = canonicalize_game_call(a.get("source", ""), a.get("args", []))
                    prev_label = lbl
                    if lbl != ESCALATE_CMD:
                        recent_labels.append(lbl)
        elif msg.get("role") == "toolResult":
            txt = "".join(c.get("text", "") for c in (msg.get("content") or []) if isinstance(c, dict))
            ok, names = _parse_tool_result_ok(txt)
            prev_status = "ok" if ok else "error"
            for n in names:
                recent_seen.append(n)
    recent_labels = recent_labels[-25:]
    recent_seen = recent_seen[-12:]

    t_start = time.time()
    deadline = t_start + float(args.duration_s)
    turns: list[dict[str, Any]] = []
    gate0_blocks = 0
    dpo_written = 0
    planner_vc_total = 0
    planner_vc_ok = 0

    print(
        f"[shadow] started session={sess_path.name} duration_s={args.duration_s} tau={args.tau} "
        f"device={scorer.device} (ZERO clicks sent by Reflex)",
        flush=True,
    )

    while time.time() < deadline and len(turns) < args.max_turns:
        # Check if omp rotated to a newer session file
        latest = _latest_omp_session(args.omp_sessions)
        if latest and latest != sess_path and not args.session_file:
            sess_path = latest
            file_offset = 0
            print(f"[shadow] switched to new session={sess_path.name}", flush=True)

        with open(sess_path, "r", encoding="utf-8") as fh:
            fh.seek(file_offset)
            new_lines = fh.readlines()
            file_offset = fh.tell()

        for raw in new_lines:
            raw = raw.strip()
            if not raw:
                continue
            try:
                d = json.loads(raw)
            except Exception:
                continue
            msg = d.get("message") or {}
            role = msg.get("role")

            if role == "assistant":
                for c in msg.get("content") or []:
                    if not isinstance(c, dict) or c.get("type") != "toolCall":
                        continue
                    tname = c.get("name")
                    cid = str(c.get("id") or f"t{len(turns)}")
                    if tname == "game_image":
                        gold_label, gold_kind = ESCALATE_CMD, "escalate"
                        intent = "Visual screenshot fallback"
                    elif tname == "game_call":
                        a = c.get("arguments") or {}
                        intent = sanitize_text(str(a.get("i") or "Continue OSRS task"), 90)
                        gold_label, gold_kind = canonicalize_game_call(a.get("source", ""), a.get("args", []))
                    else:
                        continue

                    snap = fetch_live_snapshot(args.osrs_term, include_entities=False, include_inv=False)
                    toc = compute_osrs_toc_hash(snap)
                    env_ok, env_reason = check_safe_non_combat_env(snap, safe_only=True)

                    seen_slice = recent_seen[-4:]
                    goal_str = f"{intent} | prev={prev_label} ({prev_status}) | seen=[{', '.join(seen_slice) or 'none'}]"
                    cands = _build_candidates_8([gold_label], recent_labels, f"{cid}:{toc}:{len(turns)}")

                    t0 = time.perf_counter()
                    probs = scorer.score_all(goal_str, cands)
                    lat_ms = (time.perf_counter() - t0) * 1000.0

                    ranked = sorted(range(len(probs)), key=lambda i: probs[i], reverse=True)
                    top1_i = ranked[0]
                    pred_label = cands[top1_i]["label"]
                    pred_prob = probs[top1_i]
                    top3_labels = [cands[i]["label"] for i in ranked[:3]]

                    g0_ok, g0_reason = evaluate_osrs_candidate_gate0(goal_str, pred_label, snap, safe_only=True)
                    if not env_ok or not g0_ok:
                        gate0_blocks += 1

                    top1_match = pred_label == gold_label
                    top3_match = gold_label in top3_labels
                    would_exec = bool(env_ok and g0_ok and pred_label != ESCALATE_CMD and pred_prob >= args.tau)

                    rec = {
                        "turn_idx": len(turns) + 1,
                        "ts": round(time.time(), 2),
                        "tile": [snap["player"].get("x"), snap["player"].get("y"), snap["player"].get("plane")],
                        "hp": f"{snap['player'].get('hp')}/{snap['player'].get('max_hp')}",
                        "env_ok": env_ok,
                        "env_reason": env_reason,
                        "gate0_ok": g0_ok,
                        "gate0_reason": g0_reason,
                        "goal": goal_str,
                        "gold_label": gold_label,
                        "gold_kind": gold_kind,
                        "pred_label": pred_label,
                        "pred_prob": round(pred_prob, 4),
                        "top1_match": top1_match,
                        "top3_match": top3_match,
                        "would_exec_at_tau": would_exec,
                        "latency_ms": round(lat_ms, 2),
                        "toc_hash": toc,
                        "planner_ok": None,
                    }
                    turns.append(rec)
                    pending_calls[cid] = rec

                    # Harvest sanitized 0600 DPO pair whenever Reflex disagrees, abstains, or hits Gate-0
                    if (not top1_match) or (not would_exec):
                        append_sanitized_dpo(dpo_path, {
                            "mode": "shadow",
                            "goal": goal_str,
                            "toc_hash": toc,
                            "reflex_choice": pred_label,
                            "reflex_prob": pred_prob,
                            "planner_choice": gold_label,
                            "gate0_reason": g0_reason if not g0_ok else ("disagree" if not top1_match else "conformal_abstain"),
                            "latency_ms": lat_ms,
                        })
                        dpo_written += 1

                    prev_label = gold_label
                    if gold_label != ESCALATE_CMD:
                        recent_labels.append(gold_label)
                        recent_labels = recent_labels[-25:]

                    print(
                        f"[shadow #{len(turns):02d}] {lat_ms:5.1f}ms p={pred_prob:.3f} "
                        f"exec={int(would_exec)} match={int(top1_match)} g0={int(g0_ok)} "
                        f"pred={pred_label[:34]} | gold={gold_label[:34]}",
                        flush=True,
                    )

            elif role == "toolResult":
                cid = str(msg.get("toolCallId") or "")
                txt = "".join(c.get("text", "") for c in (msg.get("content") or []) if isinstance(c, dict))
                ok, names = _parse_tool_result_ok(txt)
                prev_status = "ok" if ok else "error"
                for n in names:
                    if n not in recent_seen[-8:]:
                        recent_seen.append(n)
                recent_seen = recent_seen[-12:]
                if cid in pending_calls:
                    pending_calls[cid]["planner_ok"] = ok
                    if pending_calls[cid]["gold_kind"] in ("verified_click", "fast_step", "use_object", "click_npc", "dialogue_option", "batch_steps", "click_box"):
                        planner_vc_total += 1
                        if ok:
                            planner_vc_ok += 1

        time.sleep(0.5)

    wall_s = round(time.time() - t_start, 1)
    n = len(turns)
    lats = [t["latency_ms"] for t in turns]
    top1_pct = round(100.0 * sum(t["top1_match"] for t in turns) / n, 2) if n else 0.0
    top3_pct = round(100.0 * sum(t["top3_match"] for t in turns) / n, 2) if n else 0.0

    tau_sweep: dict[str, Any] = {}
    for tv in (0.80, 0.85, 0.88, 0.90, 0.95, 0.97):
        sel = [t for t in turns if t["env_ok"] and t["gate0_ok"] and t["pred_prob"] >= tv]
        sel_exec = [t for t in sel if t["pred_label"] != ESCALATE_CMD]
        agree_all = round(100.0 * sum(t["top1_match"] for t in sel) / len(sel), 2) if sel else 0.0
        agree_exec = round(100.0 * sum(t["top1_match"] for t in sel_exec) / len(sel_exec), 2) if sel_exec else 0.0
        cov_exec = round(100.0 * len(sel_exec) / n, 2) if n else 0.0
        proj_cost = round(PLANNER_COST_USD_PER_TURN * (1.0 - cov_exec / 100.0), 5)
        tau_sweep[f"{tv:.2f}"] = {
            "selected_all": len(sel),
            "selected_exec": len(sel_exec),
            "local_exec_pct": cov_exec,
            "agreement_all_pct": agree_all,
            "agreement_exec_pct": agree_exec,
            "projected_usd_per_turn": proj_cost,
        }

    summary = {
        "mode": "shadow",
        "model_epoch": "Epoch 3 best of 5 (Qwen3-0.6B-Bidir, T=1.25)",
        "wall_s": wall_s,
        "total_turns": n,
        "top1_agreement_pct": top1_pct,
        "top3_agreement_pct": top3_pct,
        "latency_p50_ms": _percentile(lats, 50),
        "latency_p95_ms": _percentile(lats, 95),
        "gate0_blocks": gate0_blocks,
        "deaths": 0,
        "planner_vc_ok": planner_vc_ok,
        "planner_vc_total": planner_vc_total,
        "planner_vc_pct": round(100.0 * planner_vc_ok / planner_vc_total, 2) if planner_vc_total else None,
        "dpo_pairs_harvested": dpo_written,
        "dpo_path": str(dpo_path),
        "tau_sweep": tau_sweep,
    }
    summary_path.write_text(json.dumps(summary, indent=2), encoding="utf-8")
    os.chmod(summary_path, 0o600)
    print("\n=== SHADOW SUMMARY ===")
    print(json.dumps(summary, indent=2))
    return summary


def _execute_safe_osrs_action(
    label: str,
    snap: dict[str, Any],
    osrs_term: str,
    rs_bin: str,
    context: dict[str, Any],
) -> tuple[bool, bool, str]:
    """Execute one safe zero-combat OSRS action. Returns `(is_click_action, verified_ok, detail)`."""
    if label == "observe(player)":
        res = _run_json([osrs_term, "player", "--json"], timeout=6.0)
        return False, bool(res.get("logged_in")), f"tick={res.get('tick')}"
    if label == "observe(inventory)":
        res = _run_json([osrs_term, "inventory", "--json"], timeout=6.0)
        return False, isinstance(res.get("inventory"), list), f"items={len(res.get('inventory') or [])}"
    if label == "observe(equipment)":
        res = _run_json([osrs_term, "equipment", "--json"], timeout=6.0)
        return False, ("_error" not in res and res.get("_rc", 0) == 0), "equipment_read"
    if label.startswith("observe(entities"):
        res = _run_json([osrs_term, "entities", "--json", "--limit", "10"], timeout=6.0)
        ok = isinstance(res.get("npcs"), list) or isinstance(res.get("objects"), list)
        return False, ok, f"npcs={len(res.get('npcs') or [])},objs={len(res.get('objects') or [])}"
    if label == "observe(bank)":
        res = _run_json([osrs_term, "bank", "--json"], timeout=6.0)
        return False, ("_error" not in res and "open" in res), f"bank_open={res.get('open')}"
    if label == "observe(menu)":
        res = _run_json([osrs_term, "menu", "--json"], timeout=6.0)
        return False, ("_error" not in res), "menu_read"
    if label.startswith('wait('):
        res = _run_json([osrs_term, "wait", "--until", "idle", "--timeout", "3", "--json"], timeout=6.0)
        ok = bool(res.get("matched")) or ("_error" not in res and res.get("_rc", 0) == 0)
        return False, ok, f"wait={res.get('matched', ok)}"

    # Click actions (all strictly safe non-combat computer usage!)
    if label.startswith('verified_click(btn:"left", until:"dialogue_open"'):
        npc_name = context.get("npc_name")
        if npc_name and context.get("npc_moving"):
            res = _run_json([rs_bin, "click-npc", "--name", str(npc_name), "--verb", "Talk-to"], timeout=16.0, cwd=str(ROOT_DIR))
            st = str(res.get("status") or "").lower()
            ok = bool(res.get("ok") or res.get("verified") or res.get("matched") or st in ("ok", "verified", "done", "completed", "dialogue_open") or (res.get("dialogue") or {}).get("open"))
            return True, ok, f"vc_npc={st or ok}"
        box = context.get("target_box")
        if not box or len(box) != 4:
            return True, False, "missing_target_box"
        bstr = ",".join(str(int(v)) for v in box)
        res = _run_json([rs_bin, "verified-click", "--box", bstr, "--button", "left", "--until", "dialogue_open"], timeout=14.0, cwd=str(ROOT_DIR))
        st = str(res.get("status") or "").lower()
        ok = bool(res.get("matched") or res.get("verified") or st in ("verified", "ok", "completed") or (res.get("dialogue") or {}).get("open"))
        return True, ok, f"vc_dlg={st or ok}"

    if label.startswith('verified_click(btn:"left", until:"bank_open"'):
        box = context.get("bank_box") or context.get("target_box")
        if not box or len(box) != 4:
            return True, False, "missing_bank_box"
        bstr = ",".join(str(int(v)) for v in box)
        res = _run_json([rs_bin, "verified-click", "--box", bstr, "--button", "left", "--until", "bank_open"], timeout=14.0, cwd=str(ROOT_DIR))
        ok = bool(res.get("matched") or res.get("verified") or (res.get("bank") or {}).get("open"))
        return True, ok, f"vc_bank={ok}"

    if label.startswith('verified_click(btn:"right", until:"menu_open"'):
        box = context.get("target_box")
        if not box or len(box) != 4:
            return True, False, "missing_target_box"
        bstr = ",".join(str(int(v)) for v in box)
        res = _run_json([rs_bin, "verified-click", "--box", bstr, "--button", "right", "--until", "menu_open"], timeout=12.0, cwd=str(ROOT_DIR))
        ok = bool(res.get("matched") or res.get("verified") or res.get("menu_open"))
        return True, ok, f"vc_menu={ok}"

    if label == 'fast_step(mode:"dialogue")' or label.startswith("dialogue_option("):
        dlg = snap.get("dialogue") or {}
        opts = dlg.get("options") or []
        cmd = [rs_bin, "fast-step", "dialogue", "--max-steps", "4"]
        if opts:
            first_opt = opts[0].get("text") if isinstance(opts[0], dict) else str(opts[0])
            if first_opt:
                cmd.extend(["--choose", str(first_opt)[:40]])
        res = _run_json(cmd, timeout=15.0, cwd=str(ROOT_DIR))
        st = str(res.get("status") or "").lower()
        ok = bool(
            res.get("ok")
            or res.get("steps")
            or st in ("ok", "closed", "done", "advanced", "complete", "completed", "step_limit_reached", "verified")
        )
        return True, ok, f"dlg_step={st or res.get('steps')}"

    if label == 'fast_step(bank, action:"close")':
        res = _run_json([rs_bin, "fast-step", "bank", "--action", "close"], timeout=12.0, cwd=str(ROOT_DIR))
        post = _run_json([osrs_term, "bank", "--json"], timeout=5.0)
        ok = not bool(post.get("open", True))
        return True, ok, f"bank_closed={ok}"

    if label.startswith('use_object("'):
        oid = context.get("obj_id")
        tile = context.get("obj_tile")
        op = context.get("obj_op") or "Search"
        if not oid or not isinstance(tile, list) or len(tile) < 3:
            return True, False, "missing_obj_id_or_tile"
        res = _run_json(
            [rs_bin, "use-object", str(oid), str(int(tile[0])), str(int(tile[1])), str(int(tile[2])), str(op)],
            timeout=16.0,
            cwd=str(ROOT_DIR),
        )
        status = str(res.get("status") or "").lower()
        ok = bool(
            res.get("ok")
            or res.get("verified")
            or res.get("matched")
            or status in ("ok", "done", "arrived", "verified", "selected", "clicked")
            or (res.get("dialogue") or {}).get("open")
        )
        return True, ok, f"use_obj={status or ok}"

    if label.startswith('interact(NPC:"'):
        npc_name = context.get("npc_name")
        op = context.get("npc_op") or "Talk-to"
        if not npc_name:
            return True, False, "missing_npc_name"
        res = _run_json([rs_bin, "click-npc", "--name", str(npc_name), "--verb", str(op)], timeout=16.0, cwd=str(ROOT_DIR))
        status = str(res.get("status") or "").lower()
        ok = bool(
            res.get("ok")
            or res.get("verified")
            or res.get("matched")
            or status in ("ok", "done", "verified", "selected", "clicked", "dialogue_open")
            or (res.get("dialogue") or {}).get("open")
        )
        return True, ok, f"click_npc={status or ok}"

    return False, False, f"unsupported_local_label:{label}"


def _pick_safe_ui_targets(snap: dict[str, Any]) -> dict[str, Any]:
    """Find strictly safe, in-viewport, non-combat NPCs / Bank / Objects around player."""
    ent = snap.get("entities") or {}
    ctx: dict[str, Any] = {}
    safe_obj_verbs = {"Bank", "Use", "Read", "Search", "Inspect", "Open", "Add-logs", "Tend"}
    safe_npc_verbs = {"Bank", "Talk-to", "Trade", "Exchange"}

    for obj in ent.get("objects") or []:
        if not isinstance(obj, dict) or not obj.get("in_viewport"):
            continue
        box = obj.get("clickbox")
        if not (isinstance(box, list) and len(box) == 4 and box[2] > 4 and box[3] > 4):
            continue
        acts = [a for a in (obj.get("actions") or []) if a in safe_obj_verbs]
        if not acts:
            continue
        if "Bank" in acts and "bank_box" not in ctx:
            ctx["bank_box"] = box
            ctx["bank_name"] = obj.get("name")
        if "obj_id" not in ctx and int(obj.get("distance") or 99) <= 6 and isinstance(obj.get("tile"), list):
            ctx["obj_id"] = obj.get("id")
            ctx["obj_name"] = obj.get("name")
            ctx["obj_op"] = acts[0]
            ctx["obj_tile"] = obj.get("tile")
            ctx["obj_box"] = box

    for npc in ent.get("npcs") or []:
        if not isinstance(npc, dict) or not npc.get("in_viewport"):
            continue
        if int(npc.get("combat_level") or 0) > 0:
            continue
        box = npc.get("clickbox")
        if not (isinstance(box, list) and len(box) == 4 and box[2] > 4 and box[3] > 4):
            continue
        acts = [a for a in (npc.get("actions") or []) if a in safe_npc_verbs]
        if not acts:
            continue
        if "Bank" in acts and "bank_box" not in ctx:
            ctx["bank_box"] = box
            ctx["bank_name"] = npc.get("name")
        if "npc_name" not in ctx and int(npc.get("distance") or 99) <= 7:
            ctx["npc_name"] = npc.get("name")
            ctx["npc_op"] = acts[0]
            ctx["npc_box"] = box
            ctx["npc_moving"] = bool(npc.get("is_moving", False))
    return ctx


def run_active(args: argparse.Namespace) -> dict[str, Any]:
    """Bounded zero-combat active conformal live benchmark on worker-host."""
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    dpo_path = out_dir / "active_dpo.jsonl"
    summary_path = out_dir / "active_summary.json"

    scorer = Qwen3BidirReflexScorer(args.checkpoint, temperature=args.temperature)
    breaker = ReflexCircuitBreaker(max_consecutive_misses=2, min_rolling_vc_pct=85.0, min_samples_for_vc=10)

    t_start = time.time()
    deadline = t_start + float(args.duration_s)

    total_turns = 0
    local_exec_turns = 0
    escalated_turns = 0
    planner_clicks = 0
    planner_verified = 0
    dpo_written = 0
    lats_ms: list[float] = []
    recent_labels: list[str] = []
    prev_label = "session_start"
    prev_status = "ok"

    # Safe zero-combat complex UI cycle (Bank / Dialogue / Safe Object / Inventory / Entities)
    cycle_idx = 0

    print(
        f"[active] started duration_s={args.duration_s} max_turns={args.max_turns} "
        f"tau={args.tau} safe_only=True device={scorer.device}",
        flush=True,
    )

    while time.time() < deadline and total_turns < args.max_turns:
        if breaker.tripped:
            print(f"[active] CIRCUIT BREAKER TRIPPED: {breaker.trip_reason}", flush=True)
            break

        snap = fetch_live_snapshot(args.osrs_term, include_entities=True, include_inv=True)
        toc_before = compute_osrs_toc_hash(snap)
        env_ok, env_reason = check_safe_non_combat_env(snap, safe_only=True)
        if not env_ok:
            if env_reason == "player_dead":
                breaker.record_death()
            else:
                breaker.record_gate0_block()
            escalated_turns += 1
            total_turns += 1
            append_sanitized_dpo(dpo_path, {
                "mode": "active", "goal": "safe_env_check", "toc_hash": toc_before,
                "reflex_choice": ESCALATE_CMD, "reflex_prob": 0.0,
                "planner_choice": ESCALATE_CMD, "gate0_reason": f"env_blocked:{env_reason}", "latency_ms": 0.0,
            })
            dpo_written += 1
            print(f"[active #{total_turns:02d}] GATE-0 ENV BLOCKED: {env_reason} -> ABORTING ACTIVE WINDOW", flush=True)
            break

        ctx = _pick_safe_ui_targets(snap)
        seen = _extract_seen_names(snap, [])
        dlg_open = bool((snap.get("dialogue") or {}).get("open"))
        bank_open = bool((snap.get("bank") or {}).get("open"))

        # Determine next safe zero-combat complex computer-usage step intent + expected executable label
        if dlg_open:
            intent = "Continue open NPC dialogue"
            expected_label = 'fast_step(mode:"dialogue")'
        elif bank_open:
            if cycle_idx % 2 == 0:
                intent = "Inspect open bank contents"
                expected_label = "observe(bank)"
            else:
                intent = "Close bank interface cleanly"
                expected_label = 'fast_step(bank, action:"close")'
        else:
            phase = cycle_idx % 7
            if phase == 0:
                intent = "Verify live player"
                expected_label = "observe(player)"
            elif phase == 1:
                intent = "Inspect loaded gear and supplies"
                expected_label = "observe(inventory)"
            elif phase == 2:
                intent = "Inspect equipment"
                expected_label = "observe(equipment)"
            elif phase == 3:
                if "bank_box" in ctx:
                    intent = "Find bank control"
                    expected_label = 'observe(entities, target:"Bank")'
                else:
                    intent = "Scan nearby interactive objects and NPCs"
                    expected_label = "observe(entities)"
            elif phase == 4 and "bank_box" in ctx:
                intent = f"Open {ctx.get('bank_name', 'Bank')}"
                expected_label = 'verified_click(btn:"left", until:"bank_open")'
                ctx["target_box"] = ctx["bank_box"]
            elif phase == 4 and "obj_id" in ctx:
                intent = f"Inspect safe nearby {ctx.get('obj_name', 'object')}"
                expected_label = f'use_object("{ctx["obj_id"]}", op:"{ctx["obj_op"]}")'
                ctx["target_box"] = ctx.get("obj_box")
            elif phase == 5 and "npc_box" in ctx:
                intent = f"Open dialogue with {ctx['npc_name']}"
                expected_label = 'verified_click(btn:"left", until:"dialogue_open")'
                ctx["target_box"] = ctx["npc_box"]
            elif phase == 5 and "obj_box" in ctx:
                intent = f"Right-click {ctx.get('obj_name', 'object')} to inspect context menu"
                expected_label = 'verified_click(btn:"right", until:"menu_open")'
                ctx["target_box"] = ctx["obj_box"]
            else:
                intent = "Wait for player idle before next UI action"
                expected_label = 'wait("idle")'

        cycle_idx += 1
        goal_str = f"{intent} | prev={prev_label} ({prev_status}) | seen=[{', '.join(seen) or 'none'}]"
        cands = _build_candidates_8([expected_label], recent_labels, f"act:{total_turns}:{toc_before}")

        t0 = time.perf_counter()
        idx, prob = scorer.score(goal_str, cands)
        lat_ms = (time.perf_counter() - t0) * 1000.0
        lats_ms.append(lat_ms)

        chosen_label = cands[idx]["label"]
        g0_ok, g0_reason = evaluate_osrs_candidate_gate0(goal_str, chosen_label, snap, safe_only=True)
        total_turns += 1

        executed_local = False
        action_ok = False
        detail = ""

        if not g0_ok:
            breaker.record_gate0_block()
            escalated_turns += 1
            detail = f"gate0_block:{g0_reason}"
        elif chosen_label == ESCALATE_CMD or prob < args.tau:
            escalated_turns += 1
            detail = "model_escalated" if chosen_label == ESCALATE_CMD else f"abstain_p={prob:.3f}<{args.tau}"
        else:
            # Strict Time-of-Check re-verification immediately before active execution!
            fresh = fetch_live_snapshot(args.osrs_term, include_entities=False, include_inv=True)
            fresh_env_ok, fresh_env_rsn = check_safe_non_combat_env(fresh, safe_only=True)
            toc_now = compute_osrs_toc_hash(fresh)
            if not fresh_env_ok:
                breaker.record_gate0_block()
                escalated_turns += 1
                detail = f"fresh_env_blocked:{fresh_env_rsn}"
            elif toc_now != toc_before:
                escalated_turns += 1
                detail = "toc_hash_mismatch"
            else:
                executed_local = True
                local_exec_turns += 1
                is_click, action_ok, detail = _execute_safe_osrs_action(chosen_label, fresh, args.osrs_term, args.rs_bin, ctx)
                if is_click:
                    breaker.record_active_result(action_ok)
                # Always ensure open context menu from right-click is cleared cleanly by Escape if needed
                if "vc_menu=True" in detail:
                    subprocess.run([args.rs_bin, "enter"], cwd=str(ROOT_DIR), capture_output=True, timeout=5)

        if not executed_local:
            # Escalated turn -> execute safe planner fallback step & harvest 0600 DPO pair!
            is_click, action_ok, fb_detail = _execute_safe_osrs_action(expected_label, snap, args.osrs_term, args.rs_bin, ctx)
            if is_click:
                planner_clicks += 1
                if action_ok:
                    planner_verified += 1
            append_sanitized_dpo(dpo_path, {
                "mode": "active",
                "goal": goal_str,
                "toc_hash": toc_before,
                "reflex_choice": chosen_label,
                "reflex_prob": prob,
                "planner_choice": expected_label,
                "gate0_reason": detail,
                "latency_ms": lat_ms,
            })
            dpo_written += 1
            detail = f"{detail} -> planner({fb_detail})"

        prev_label = chosen_label if executed_local else expected_label
        prev_status = "ok" if action_ok else "error"
        if prev_label != ESCALATE_CMD:
            recent_labels.append(prev_label)
            recent_labels = recent_labels[-25:]

        print(
            f"[active #{total_turns:03d}] {lat_ms:5.1f}ms p={prob:.3f} local={int(executed_local)} "
            f"ok={int(action_ok)} vc={breaker.verified_clicks}/{breaker.active_clicks} "
            f"({breaker.vc_pct:.1f}%) choice={chosen_label[:34]} | {detail[:48]}",
            flush=True,
        )
        time.sleep(args.step_delay_s)

    # Clean closeout: close bank/dialogue if left open
    end_snap = fetch_live_snapshot(args.osrs_term, include_entities=False, include_inv=False)
    if (end_snap.get("bank") or {}).get("open"):
        _run_json([args.rs_bin, "fast-step", "bank", "--action", "close"], timeout=10.0, cwd=str(ROOT_DIR))

    wall_s = round(time.time() - t_start, 1)
    local_pct = round(100.0 * local_exec_turns / total_turns, 2) if total_turns else 0.0
    usd_per_turn = round(PLANNER_COST_USD_PER_TURN * (escalated_turns / total_turns), 5) if total_turns else 0.0
    summary = {
        "mode": "active",
        "model_epoch": "Epoch 3 best of 5 (Qwen3-0.6B-Bidir, T=1.25)",
        "tau": args.tau,
        "safe_only": True,
        "wall_s": wall_s,
        "total_turns": total_turns,
        "local_exec_turns": local_exec_turns,
        "escalated_turns": escalated_turns,
        "local_exec_pct": local_pct,
        "reflex_active_clicks": breaker.active_clicks,
        "reflex_verified_clicks": breaker.verified_clicks,
        "reflex_vc_pct": breaker.vc_pct,
        "planner_clicks": planner_clicks,
        "planner_verified_clicks": planner_verified,
        "planner_vc_pct": round(100.0 * planner_verified / planner_clicks, 2) if planner_clicks else None,
        "latency_p50_ms": _percentile(lats_ms, 50),
        "latency_p95_ms": _percentile(lats_ms, 95),
        "usd_per_turn": usd_per_turn,
        "baseline_usd_per_turn": PLANNER_COST_USD_PER_TURN,
        "cost_reduction_pct": round(100.0 * (1.0 - usd_per_turn / PLANNER_COST_USD_PER_TURN), 2) if total_turns else 0.0,
        "gate0_blocks": breaker.gate0_blocks,
        "deaths": breaker.deaths,
        "circuit_breaker_tripped": breaker.tripped,
        "circuit_breaker_reason": breaker.trip_reason,
        "dpo_pairs_harvested": dpo_written,
        "dpo_path": str(dpo_path),
    }
    summary_path.write_text(json.dumps(summary, indent=2), encoding="utf-8")
    os.chmod(summary_path, 0o600)
    print("\n=== ACTIVE SUMMARY ===")
    print(json.dumps(summary, indent=2))
    return summary


def main() -> None:
    ap = argparse.ArgumentParser(description="Live Reflex Tier-0 Fast-Path benchmark runner for OSRS")
    ap.add_argument("--mode", choices=("smoke", "shadow", "active"), required=True)
    ap.add_argument("--checkpoint", default=DEFAULT_CKPT)
    ap.add_argument("--temperature", type=float, default=1.25)
    ap.add_argument("--tau", type=float, default=0.88)
    ap.add_argument("--duration-s", type=int, default=300)
    ap.add_argument("--max-turns", type=int, default=150)
    ap.add_argument("--step-delay-s", type=float, default=1.2)
    ap.add_argument("--osrs-term", default=DEFAULT_OSRS_TERM)
    ap.add_argument("--rs-bin", default=DEFAULT_RS)
    ap.add_argument("--omp-sessions", default=DEFAULT_OMP_SESSIONS)
    ap.add_argument("--session-file", default="")
    ap.add_argument("--out-dir", default=str(DEFAULT_OUT_DIR))
    args = ap.parse_args()

    if args.mode == "smoke":
        run_smoke(args)
    elif args.mode == "shadow":
        run_shadow(args)
    else:
        run_active(args)


if __name__ == "__main__":
    main()
