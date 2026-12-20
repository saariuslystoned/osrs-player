#!/usr/bin/env python3
"""Persistent opt-in Reflex Tier-0 Daemon (`127.0.0.1:8789`) for OSRS `omp`.

Keeps `Qwen3-0.6B-Bidir` warm (`--backend mps` PyTorch, or `--backend native_rflxq8`
persistent ARM64 SME2 `RFLXQ8V2` subprocess with clean fallback to MPS).
Called optionally by `tools/pi-player.ts` when `OSRS_REFLEX_ENABLED=1` after `game_call`:
  1. Scores each live turn against `omp`'s executed action and continuously harvests
     sanitized `0600` DPO pairs (`daemon_dpo.jsonl`, tagged with `action_class`).
  2. In `active` mode (`safe_only=True`) it chains up to `max_chain` safe follow-ups, each
     gated by its own per-class conformal threshold and click breaker:
       - `read_only` (`--tau-readonly`, 0.90): `observe(menu|bank|ge|modals|player)`, `wait(...)`.
       - `deterministic_ui` (`--tau-ui`, 1.01 fail-closed): plain-Continue dialogue,
         bank close after a completed withdraw/deposit, GE collect when `ready_slots`,
         benign quest-scroll / welcome modal close.
       - `world_mutating` (`--tau-mutating`/`--tau`, 1.01 fail-closed).
     A tripped UI/mutating breaker never stops read-only chains; abstained UI/mutating
     candidates are still logged to DPO.
  3. Fail-closed Gate-0 blocks all combat, dungeons (`y >= 4200`), Wilderness, `HP < 50%`,
     destructive verbs, and multi-choice `dialogue.options` (always escalated to Tier-2);
     every UI/mutating dispatch re-checks `toc_hash` first.
  4. Any death stops every class (zero tolerance).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import random
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

TOOLS_DIR = Path(__file__).resolve().parent
ROOT_DIR = TOOLS_DIR.parent
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

from reflex_fastpath import (  # noqa: E402
    BACKEND_MPS,
    CLASS_DETERMINISTIC_UI,
    CLASS_ESCALATE,
    CLASS_READ_ONLY,
    CLASS_WORLD_MUTATING,
    DEFAULT_NATIVE_RFLXQ8_BIN,
    DEFAULT_NATIVE_RFLXQ8_MODEL,
    DEFAULT_NATIVE_RFLXQ8_THREADS,
    ESCALATE_CMD,
    LABEL_BANK_CLOSE,
    LABEL_DIALOGUE_STEP,
    LABEL_GE_STEP,
    LABEL_MODAL_STEP,
    REFLEX_BACKENDS,
    ReflexCircuitBreaker,
    append_sanitized_dpo,
    benign_modal_open,
    build_reflex_scorer,
    canonicalize_game_call,
    check_safe_non_combat_env,
    classify_reflex_action,
    compute_osrs_toc_hash,
    evaluate_osrs_candidate_gate0,
    ge_ready_slots,
    sanitize_text,
)

# Per-class conformal defaults. UI and world-mutating stay fail-closed (> 1.0 never passes)
# until the Track 1 large-n audit clears UB95 <= 2.0%; read-only chains run at 0.90.
DEFAULT_TAU_READONLY = 0.90
DEFAULT_TAU_UI = 1.01
DEFAULT_TAU_MUTATING = 1.01
REFLEX_V7_FROZEN_DEFAULT = True


def _env_shadow_only() -> bool:
    return (os.environ.get("OSRS_REFLEX_SHADOW_ONLY") or "").strip().lower() in ("1", "true", "yes")
_BANK_MUTATION_PREFIXES = ('fast_step(bank, action:"withdraw"', 'fast_step(bank, action:"deposit', 'fast_step(bank, action:"bank"')
# Only auto-close bank after terminal whole-bank ops — NEVER after a single-item withdraw (mid-loadout).
_BANK_CLOSE_AFTER_PREFIXES = ('fast_step(bank, action:"deposit', 'fast_step(bank, action:"bank")')
_BANK_LABEL_PREFIXES = _BANK_MUTATION_PREFIXES + ("observe(bank", 'fast_step(bank', 'fast_step(mode:"bank"')

DEFAULT_CKPT = os.environ.get("OSRS_REFLEX_CKPT", "")
DEFAULT_OSRS_TERM = os.environ.get(
    "OSRS_TERMINAL_BIN",
    str(Path.home() / "osrs-terminal/bin/osrs-term"),
)
DEFAULT_RS = str(ROOT_DIR / "rs")
DEFAULT_OUT_DIR = Path.home() / "Developer/_machine-runs/osrs-reflex"
DEFAULT_OMP_SESSIONS_DIR = Path.home() / "Developer/_machine-runs/osrs-pi-player/omp-sessions"


def _latest_omp_intent(sessions_dir: Path = DEFAULT_OMP_SESSIONS_DIR) -> str:
    """Read the latest `game_call` intent (`arguments.i`) from the active omp session tail (<1ms)."""
    try:
        files = list(sessions_dir.glob("*.jsonl"))
        if not files:
            return ""
        newest = max(files, key=lambda p: p.stat().st_mtime)
        size = newest.stat().st_size
        with open(newest, "rb") as fh:
            fh.seek(max(0, size - 16384))
            chunk = fh.read().decode("utf-8", errors="ignore")
        for line in reversed(chunk.splitlines()):
            line = line.strip()
            if not line or '"game_call"' not in line:
                continue
            d = json.loads(line)
            msg = d.get("message") or {}
            if msg.get("role") != "assistant":
                continue
            for c in reversed(msg.get("content") or []):
                if isinstance(c, dict) and c.get("type") == "toolCall" and c.get("name") == "game_call":
                    intent = (c.get("arguments") or {}).get("i")
                    if isinstance(intent, str) and intent.strip():
                        return sanitize_text(intent.strip(), 90)
    except Exception:
        return ""
    return ""

CHAIN_CORE_POOL = [
    "observe(menu)",
    "observe(bank)",
    "observe(player)",
    "observe(inventory)",
    LABEL_DIALOGUE_STEP,
    'wait("idle")',
    "observe(entities)",
    ESCALATE_CMD,
]


def _run_json(cmd: list[str], timeout: float = 8.0, cwd: str | None = None) -> dict[str, Any]:
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, cwd=cwd)
        txt = (res.stdout or "").strip()
        if txt.startswith("{"):
            return json.loads(txt)
        for ln in reversed(txt.splitlines()):
            s = ln.strip()
            if s.startswith("{") and s.endswith("}"):
                return json.loads(s)
        return {"_rc": res.returncode, "_raw": txt[:240]}
    except Exception as exc:
        return {"_error": str(exc)}


class ReflexDaemonState:
    def __init__(
        self,
        *,
        scorer: Any,
        mode: str = "active",
        tau: float | None = None,
        tau_readonly: float = DEFAULT_TAU_READONLY,
        tau_ui: float = DEFAULT_TAU_UI,
        tau_mutating: float | None = None,
        safe_only: bool = True,
        osrs_term: str = DEFAULT_OSRS_TERM,
        rs_bin: str = DEFAULT_RS,
        dpo_path: Path = DEFAULT_OUT_DIR / "daemon_dpo.jsonl",
        max_chain: int = 5,
        chain_budget_s: float = 3.6,
        backend: str = BACKEND_MPS,
        backend_info: dict[str, Any] | None = None,
        shadow_only: bool | None = None,
        freeze_v7: bool = False,
        allow_hid_mutations: bool | None = None,
    ) -> None:
        self.scorer = scorer
        self.shadow_only = bool(_env_shadow_only() if shadow_only is None else shadow_only)
        self.freeze_v7 = bool(freeze_v7 or self.shadow_only)
        if self.shadow_only:
            self.mode = "shadow"
            self.allow_hid_mutations = False
        elif self.freeze_v7:
            self.mode = mode
            self.allow_hid_mutations = False if allow_hid_mutations is None else bool(allow_hid_mutations)
        else:
            self.mode = mode
            self.allow_hid_mutations = True if allow_hid_mutations is None else bool(allow_hid_mutations)
        # `tau` is the legacy alias of `tau_mutating` (`--tau`).
        if tau_mutating is None:
            tau_mutating = DEFAULT_TAU_MUTATING if tau is None else tau
        self.tau_mutating = float(tau_mutating)
        self.tau_readonly = float(tau_readonly)
        self.tau_ui = float(tau_ui)
        self.safe_only = bool(safe_only)
        self.osrs_term = osrs_term
        self.rs_bin = rs_bin
        self.dpo_path = dpo_path
        self.max_chain = int(max_chain)
        self.chain_budget_s = float(chain_budget_s)
        self.backend_info = dict(backend_info or {"backend": backend, "backend_requested": backend, "fallback_reason": ""})
        # Global safety breaker (deaths: zero tolerance for every class; Gate-0 block counter).
        self.breaker = ReflexCircuitBreaker(max_consecutive_misses=2, min_rolling_vc_pct=85.0, min_samples_for_vc=10)
        # Independent click breakers so a UI miss never disables world/read-only chains and vice versa.
        self.ui_breaker = ReflexCircuitBreaker(max_consecutive_misses=2, min_rolling_vc_pct=85.0, min_samples_for_vc=10)
        self.mut_breaker = ReflexCircuitBreaker(max_consecutive_misses=2, min_rolling_vc_pct=85.0, min_samples_for_vc=10)
        self.lock = threading.Lock()
        self._pool = ThreadPoolExecutor(max_workers=5, thread_name_prefix="reflex-snap")
        self.started_ts = time.time()
        self.turns_seen = 0
        self.local_chains = 0
        self.local_chain_steps = 0
        self.class_steps = {CLASS_READ_ONLY: 0, CLASS_DETERMINISTIC_UI: 0, CLASS_WORLD_MUTATING: 0}
        self.class_abstains = {CLASS_READ_ONLY: 0, CLASS_DETERMINISTIC_UI: 0, CLASS_WORLD_MUTATING: 0}
        self.class_breaker_skips = {CLASS_DETERMINISTIC_UI: 0, CLASS_WORLD_MUTATING: 0}
        self.frozen_hid_blocks = 0
        self.dpo_harvested = 0
        self.recent_labels: list[str] = []
        self.recent_seen: list[str] = []
        self.prev_label = "session_start"
        self.prev_status = "ok"
        self.last_latency_ms = 0.0

    # Legacy attribute (`tau`) == world_mutating threshold.
    @property
    def tau(self) -> float:
        return self.tau_mutating

    def tau_for_class(self, action_class: str) -> float:
        if action_class == CLASS_READ_ONLY:
            return self.tau_readonly
        if action_class == CLASS_DETERMINISTIC_UI:
            return self.tau_ui
        return self.tau_mutating

    def _class_breaker(self, action_class: str) -> ReflexCircuitBreaker | None:
        if action_class == CLASS_DETERMINISTIC_UI:
            return self.ui_breaker
        if action_class == CLASS_WORLD_MUTATING:
            return self.mut_breaker
        return None

    def _fetch_snap(self) -> dict[str, Any]:
        t = self.osrs_term
        futs = {
            name: self._pool.submit(_run_json, [t, name, "--json"], 3.0)
            for name in ("player", "dialogue", "bank", "ge", "modals")
        }
        r = {name: f.result() for name, f in futs.items()}
        p, d, b, g, m = r["player"], r["dialogue"], r["bank"], r["ge"], r["modals"]
        return {
            "logged_in": bool(p.get("logged_in", False)),
            "tick": int(p.get("tick") or 0),
            "player": p.get("player") or {},
            "combat": p.get("combat") or {},
            "dialogue": d.get("dialogue") if isinstance(d.get("dialogue"), dict) else {},
            "bank": {"open": bool(b.get("open", False))},
            "ge": {
                "open": bool(g.get("open", False)),
                "ready_slots": g.get("ready_slots"),
                "slots": g.get("slots") if isinstance(g.get("slots"), list) else (g.get("offers") if isinstance(g.get("offers"), list) else []),
            },
            "ui_modals": m if isinstance(m, dict) and not any(k.startswith("_") for k in m) else {},
            "inventory": [],
        }

    def _build_candidates(self, target_hint: str, seed_key: str) -> list[dict[str, Any]]:
        cands: list[str] = []
        seen: set[str] = set()
        for lbl in [ESCALATE_CMD, target_hint] + list(reversed(self.recent_labels[-6:])) + CHAIN_CORE_POOL:
            if lbl and lbl not in seen and len(cands) < 8:
                seen.add(lbl)
                cands.append(lbl)
        rng = random.Random(int(hashlib.sha256(seed_key.encode("utf-8")).hexdigest()[:8], 16))
        rng.shuffle(cands)
        return [{"id": f"c{i}", "label": l} for i, l in enumerate(cands)]

    def _followup_options(
        self,
        last_label: str,
        snap: dict[str, Any],
        done_in_chain: set[str],
        origin_label: str = "",
    ) -> list[tuple[str, str, str]]:
        """Prioritized safe follow-ups `[(intent, label, action_class), ...]` for the current state.

        Higher-value deterministic UI steps come first, each followed by its zero-risk read-only
        alternative so a fail-closed / tripped UI class still lets read-only chains continue.
        """
        dlg = snap.get("dialogue") or {}
        if dlg.get("open"):
            # Multi-choice options MUST escalate to Tier-2 LLM; only plain Continue is eligible!
            if len(dlg.get("options") or []) > 0:
                return []
            if LABEL_DIALOGUE_STEP not in done_in_chain:
                return [("Continue open dialogue", LABEL_DIALOGUE_STEP, CLASS_DETERMINISTIC_UI)]
            return []

        modal = benign_modal_open(snap)
        if modal:
            opts: list[tuple[str, str, str]] = []
            if LABEL_MODAL_STEP not in done_in_chain:
                opts.append((f"Close benign {modal.replace('_', ' ')} modal", LABEL_MODAL_STEP, CLASS_DETERMINISTIC_UI))
            if "observe(modals)" not in done_in_chain:
                opts.append(("Read open modal", "observe(modals)", CLASS_READ_ONLY))
            if opts:
                return opts

        if 'until:"menu_open"' in last_label and "observe(menu)" not in done_in_chain:
            return [("Read opened context menu", "observe(menu)", CLASS_READ_ONLY)]

        ge = snap.get("ge") or {}
        if ge.get("open"):
            opts = []
            if ge_ready_slots(snap) and LABEL_GE_STEP not in done_in_chain:
                opts.append(("Collect ready Grand Exchange offers", LABEL_GE_STEP, CLASS_DETERMINISTIC_UI))
            if not last_label.startswith("observe(ge") and "observe(ge)" not in done_in_chain:
                opts.append(("Inspect open Grand Exchange", "observe(ge)", CLASS_READ_ONLY))
            if opts:
                return opts

        if (snap.get("bank") or {}).get("open"):
            if not last_label.startswith("observe(bank") and "observe(bank)" not in done_in_chain:
                return [("Inspect opened bank contents", "observe(bank)", CLASS_READ_ONLY)]
            if (
                origin_label.startswith(_BANK_CLOSE_AFTER_PREFIXES)
                and "observe(bank)" in done_in_chain
                and LABEL_BANK_CLOSE not in done_in_chain
            ):
                return [("Close bank after completed loadout or deposit", LABEL_BANK_CLOSE, CLASS_DETERMINISTIC_UI)]

        p = snap.get("player") or {}
        dest_rem = p.get("dest_remaining")
        if isinstance(dest_rem, (int, float)) and dest_rem > 2 and 'wait("dest_remaining<=2")' not in done_in_chain:
            return [("Wait to reach movement destination", 'wait("dest_remaining<=2")', CLASS_READ_ONLY)]

        anim = p.get("animation")
        if (
            isinstance(anim, int)
            and anim != -1
            and last_label.startswith(("use_object(", "pointer:batch_click_sequence", "interact(", "verified_click("))
            and 'wait("idle")' not in done_in_chain
        ):
            return [("Wait for skilling or interaction animation to finish", 'wait("idle")', CLASS_READ_ONLY)]

        if (
            last_label.startswith(('wait(', 'fast_step(', 'traverse(', 'use_object('))
            and "observe(player)" not in done_in_chain
        ):
            return [("Verify live player after action", "observe(player)", CLASS_READ_ONLY)]

        return []

    def _infer_safe_followup(
        self,
        last_label: str,
        snap: dict[str, Any],
        done_in_chain: set[str],
        origin_label: str = "",
    ) -> tuple[str, str, str] | None:
        """Highest-priority safe follow-up step: `(intent, label, action_class)` or `None`."""
        opts = self._followup_options(last_label, snap, done_in_chain, origin_label or last_label)
        return opts[0] if opts else None

    def _run_fast_step(self, argv: list[str], step: str, timeout: float) -> tuple[bool, bool, str]:
        full_argv = list(argv)
        if "--judge" not in full_argv:
            full_argv.extend(["--judge", "off"])
        res = _run_json([self.rs_bin, "fast-step", *full_argv], timeout=timeout, cwd=str(ROOT_DIR))
        st = str(res.get("status") or "").lower()
        if st in ("escalated", "no_dialogue", "already_closed", "not_open", "nothing_to_collect", "no_ready_slots"):
            # Clean handoff / already-settled UI (e.g. dialogue reached a multi-choice prompt) — NOT a missed click.
            return False, True, json.dumps({"step": step, "status": st, "steps": res.get("steps")}, separators=(",", ":"))
        err = str(res.get("_error") or "").strip()
        if err and not st:
            return True, False, json.dumps({"step": step, "status": f"error:{err[:80]}", "steps": res.get("steps")}, separators=(",", ":"))
        ok = bool(res.get("ok") or st in (
            "ok", "closed", "done", "complete", "completed", "step_limit_reached", "verified", "ready_slots_cleared", "collected",
        ))
        return True, ok, json.dumps({"step": step, "status": st or ok, "steps": res.get("steps")}, separators=(",", ":"))

    def _execute_followup(self, label: str) -> tuple[bool, bool, str]:
        """Execute one strictly safe non-combat follow-up step. Returns (is_click, ok, compact_json)."""
        if label == "observe(menu)":
            res = _run_json([self.osrs_term, "menu", "--json"], timeout=4.0)
            ok = "_error" not in res
            return False, ok, json.dumps({"step": "observe(menu)", "entries": (res.get("entries") or [])[:8]}, separators=(",", ":"))
        if label == "observe(bank)":
            res = _run_json([self.osrs_term, "bank", "--json"], timeout=4.0)
            ok = bool(res.get("open"))
            return False, ok, json.dumps({"step": "observe(bank)", "open": ok, "withdraw_mode": res.get("withdraw_mode")}, separators=(",", ":"))
        if label == "observe(ge)":
            res = _run_json([self.osrs_term, "ge", "--json"], timeout=4.0)
            ok = bool(res.get("open"))
            ready = ge_ready_slots({"ge": res})
            return False, ok, json.dumps({"step": "observe(ge)", "open": ok, "ready_slots": ready}, separators=(",", ":"))
        if label == "observe(modals)":
            res = _run_json([self.osrs_term, "modals", "--json"], timeout=4.0)
            ok = "_error" not in res
            return False, ok, json.dumps({
                "step": "observe(modals)",
                "benign": benign_modal_open({"ui_modals": res}),
                "cutscene": bool(res.get("in_cutscene")),
            }, separators=(",", ":"))
        if label == "observe(player)":
            res = _run_json([self.osrs_term, "player", "--json"], timeout=4.0)
            p = res.get("player") or {}
            ok = bool(res.get("logged_in"))
            return False, ok, json.dumps({
                "step": "observe(player)",
                "tick": res.get("tick"),
                "tile": [p.get("x"), p.get("y"), p.get("plane")],
                "hp": p.get("hp"),
                "pray": p.get("prayer"),
                "run": p.get("run_energy"),
                "anim": p.get("animation"),
            }, separators=(",", ":"))
        if label == 'wait("dest_remaining<=2")':
            res = _run_json([self.osrs_term, "wait", "--until", "dest_remaining<=2", "--timeout", "2.5", "--json"], timeout=3.5)
            ok = bool(res.get("matched"))
            return False, ok, json.dumps({"step": "wait(dest<=2)", "matched": ok, "end_tile": res.get("end_tile")}, separators=(",", ":"))
        if label == 'wait("idle")':
            res = _run_json([self.osrs_term, "wait", "--until", "idle", "--timeout", "2.5", "--json"], timeout=3.5)
            ok = bool(res.get("matched"))
            return False, ok, json.dumps({"step": "wait(idle)", "matched": ok, "end_tick": res.get("end_tick")}, separators=(",", ":"))
        if label in (LABEL_DIALOGUE_STEP, LABEL_MODAL_STEP, LABEL_GE_STEP, LABEL_BANK_CLOSE):
            if self.shadow_only or not self.allow_hid_mutations or self.breaker.deaths > 0:
                self.frozen_hid_blocks += 1
                return False, False, ""
        if label == LABEL_DIALOGUE_STEP:
            return self._run_fast_step(["dialogue", "--max-steps", "1"], "fast_step(dialogue)", 4.2)
        if label == LABEL_MODAL_STEP:
            return self._run_fast_step(["modal", "--max-steps", "1"], "fast_step(modal)", 4.2)
        if label == LABEL_GE_STEP:
            # Only ever inferred with ge.open + ready_slots present: collect-to-bank, never buy/sell/confirm.
            return self._run_fast_step(["ge", "--action", "collect", "--max-steps", "2"], "fast_step(ge,collect)", 8.0)
        if label == LABEL_BANK_CLOSE:
            return self._run_fast_step(["bank", "--action", "close", "--max-steps", "1"], "fast_step(bank,close)", 4.2)
        return False, False, ""

    def _run_chain(self, payload: dict[str, Any], gold_label: str, snap: dict[str, Any], toc_before: str) -> list[str]:
        """Multi-step local Reflex driver loop (<= max_chain safe steps, strictly bounded wall budget)."""
        if self.shadow_only or self.breaker.deaths > 0:
            return []
        chain_notes: list[str] = []
        chain_t0 = time.monotonic()
        done_in_chain: set[str] = set()
        abstained_in_chain: set[str] = set()  # never re-score / re-log the same abstained label
        cur_label = gold_label
        cur_snap = snap
        cur_toc = toc_before
        for step_i in range(self.max_chain):
            if self.breaker.deaths > 0 or (time.monotonic() - chain_t0) >= self.chain_budget_s:
                break
            if step_i > 0:
                if isinstance(payload.get("fresh_snap"), dict):
                    break
                cur_snap = self._fetch_snap()
                cur_toc = compute_osrs_toc_hash(cur_snap)
                c_ok, c_rsn = check_safe_non_combat_env(cur_snap, safe_only=self.safe_only)
                if not c_ok:
                    if c_rsn == "player_dead":
                        self.breaker.record_death()
                    else:
                        self.breaker.record_gate0_block()
                    break
            opts = self._followup_options(cur_label, cur_snap, done_in_chain, gold_label)
            if not opts:
                break
            executed = False
            stop = False
            step_ok = True
            for fu_intent, fu_expected, fu_cls in opts:
                if fu_expected in abstained_in_chain:
                    continue
                if fu_cls != CLASS_READ_ONLY and not self.allow_hid_mutations:
                    fu_seen = ", ".join(self.recent_seen[-4:]) or "none"
                    fu_goal = f"{fu_intent} | prev={cur_label} (ok) | seen=[{fu_seen}]"
                    fu_cands = self._build_candidates(fu_expected, f"chain:{self.turns_seen}:{step_i}:{cur_toc}")
                    t_c0 = time.perf_counter()
                    f_idx, f_prob = self.scorer(fu_goal, fu_cands)
                    c_lat_ms = (time.perf_counter() - t_c0) * 1000.0
                    f_label = fu_cands[f_idx]["label"]
                    append_sanitized_dpo(self.dpo_path, {
                        "mode": "daemon_chain_abstain",
                        "goal": fu_goal,
                        "toc_hash": cur_toc,
                        "reflex_choice": f_label,
                        "reflex_prob": f_prob,
                        "planner_choice": fu_expected,
                        "candidates": [c["label"] for c in fu_cands],
                        "gate0_reason": "policy_freeze_v7_no_hid",
                        "latency_ms": c_lat_ms,
                        "action_class": fu_cls,
                        "required_tau": self.tau_for_class(fu_cls),
                    })
                    self.dpo_harvested += 1
                    self.class_abstains[fu_cls] += 1
                    self.frozen_hid_blocks += 1
                    abstained_in_chain.add(fu_expected)
                    continue
                brk = self._class_breaker(fu_cls)
                if brk is not None and brk.tripped:
                    # Class breaker tripped: skip this class, keep trying lower-risk (read-only) options.
                    self.class_breaker_skips[fu_cls] += 1
                    continue
                req_tau = self.tau_for_class(fu_cls)
                fu_seen = ", ".join(self.recent_seen[-4:]) or "none"
                fu_goal = f"{fu_intent} | prev={cur_label} (ok) | seen=[{fu_seen}]"
                fu_cands = self._build_candidates(fu_expected, f"chain:{self.turns_seen}:{step_i}:{cur_toc}")
                t_c0 = time.perf_counter()
                f_idx, f_prob = self.scorer(fu_goal, fu_cands)
                c_lat_ms = (time.perf_counter() - t_c0) * 1000.0
                f_label = fu_cands[f_idx]["label"]
                g0_ok, _g0_rsn = evaluate_osrs_candidate_gate0(fu_goal, f_label, cur_snap, safe_only=self.safe_only)
                if not g0_ok:
                    self.breaker.record_gate0_block()
                    stop = True
                    break
                if f_label == ESCALATE_CMD or f_prob < req_tau or f_label != fu_expected:
                    reason = "conformal_abstain"
                    if f_label == fu_expected and req_tau > 1.0:
                        reason = "policy_fail_closed"
                    elif f_label != fu_expected:
                        reason = "disagree"
                    append_sanitized_dpo(self.dpo_path, {
                        "mode": "daemon_chain_abstain",
                        "goal": fu_goal,
                        "toc_hash": cur_toc,
                        "reflex_choice": f_label,
                        "reflex_prob": f_prob,
                        "planner_choice": fu_expected,
                        "candidates": [c["label"] for c in fu_cands],
                        "gate0_reason": reason,
                        "latency_ms": c_lat_ms,
                        "action_class": fu_cls,
                        "required_tau": req_tau,
                    })
                    self.dpo_harvested += 1
                    self.class_abstains[fu_cls] += 1
                    abstained_in_chain.add(fu_expected)
                    continue
                # Strict TOC re-check immediately before any UI / world-mutating dispatch.
                if fu_cls != CLASS_READ_ONLY:
                    fresh = payload.get("fresh_snap") if isinstance(payload.get("fresh_snap"), dict) else self._fetch_snap()
                    f_env_ok, _ = check_safe_non_combat_env(fresh, safe_only=self.safe_only)
                    if not f_env_ok or compute_osrs_toc_hash(fresh) != cur_toc:
                        stop = True
                        break
                is_click, ok, digest = self._execute_followup(f_label)
                done_in_chain.add(f_label)
                if is_click and brk is not None:
                    brk.record_active_result(ok)
                if digest:
                    self.local_chain_steps += 1
                    self.class_steps[fu_cls] += 1
                    chain_notes.append(
                        f"[REFLEX_LOCAL s={step_i + 1} {fu_cls} p={f_prob:.3f} {c_lat_ms:.0f}ms] {digest}"
                    )
                cur_label = f_label
                executed = True
                step_ok = ok
                break
            if stop or not executed or not step_ok:
                break
        return chain_notes

    def handle_after_tool(self, payload: dict[str, Any]) -> dict[str, Any]:
        with self.lock:
            self.turns_seen += 1
            source = str(payload.get("source") or "")
            args = payload.get("args") if isinstance(payload.get("args"), list) else []
            raw_intent = str(payload.get("intent") or "").strip()
            if not raw_intent:
                raw_intent = _latest_omp_intent()
            intent = sanitize_text(raw_intent or "Continue OSRS task", 90)
            tool_ok = bool(payload.get("ok", True))
            incoming_seen = payload.get("seen") if isinstance(payload.get("seen"), list) else []

            gold_label, _ = canonicalize_game_call(source, args)
            gold_cls = classify_reflex_action(gold_label)
            snap = payload.get("snap") if isinstance(payload.get("snap"), dict) else self._fetch_snap()
            toc_before = compute_osrs_toc_hash(snap)
            env_ok, env_reason = check_safe_non_combat_env(snap, safe_only=self.safe_only)

            # 1. Always score the completed omp turn in shadow to harvest 0600 DPO pairs
            seen_str = ", ".join(self.recent_seen[-4:]) or "none"
            goal_str = f"{intent} | prev={self.prev_label} ({self.prev_status}) | seen=[{seen_str}]"
            cands = self._build_candidates(gold_label, f"shadow:{self.turns_seen}:{toc_before}")
            t0 = time.perf_counter()
            idx, prob = self.scorer(goal_str, cands)
            lat_ms = (time.perf_counter() - t0) * 1000.0
            self.last_latency_ms = round(lat_ms, 2)
            pred_label = cands[idx]["label"]
            shadow_tau = self.tau_readonly if gold_cls == CLASS_ESCALATE else self.tau_for_class(gold_cls)

            if pred_label != gold_label or prob < shadow_tau:
                reason = "disagree" if pred_label != gold_label else (
                    "policy_fail_closed" if shadow_tau > 1.0 else "conformal_abstain"
                )
                append_sanitized_dpo(self.dpo_path, {
                    "mode": "daemon_shadow",
                    "goal": goal_str,
                    "toc_hash": toc_before,
                    "reflex_choice": pred_label,
                    "reflex_prob": prob,
                    "planner_choice": gold_label,
                    "candidates": [c["label"] for c in cands],
                    "gate0_reason": reason,
                    "latency_ms": lat_ms,
                    "action_class": gold_cls,
                    "required_tau": shadow_tau,
                })
                self.dpo_harvested += 1

            self.prev_label = gold_label
            self.prev_status = "ok" if tool_ok else "error"
            if gold_label != ESCALATE_CMD:
                self.recent_labels.append(gold_label)
                self.recent_labels = self.recent_labels[-25:]
            for nm in incoming_seen:
                s = sanitize_text(str(nm), 28)
                if s and s not in self.recent_seen[-8:]:
                    self.recent_seen.append(s)
            self.recent_seen = self.recent_seen[-12:]

            # 2. Multi-step local Reflex driver loop (per-class conformal gates + isolated breakers)
            # Global fail-closed death latch ALWAYS fires, including in shadow_only / freeze_v7 mode.
            chain_notes: list[str] = []
            if not env_ok:
                if env_reason == "player_dead":
                    self.breaker.record_death()
                else:
                    self.breaker.record_gate0_block()
            elif (
                not self.shadow_only
                and self.mode == "active"
                and self.breaker.deaths == 0
                and self.max_chain > 0
            ):
                chain_notes = self._run_chain(payload, gold_label, snap, toc_before)
                if chain_notes:
                    self.local_chains += 1

            return {
                "ok": True,
                "mode": self.mode,
                "shadow_only": self.shadow_only,
                "freeze_v7": self.freeze_v7,
                "allow_hid_mutations": self.allow_hid_mutations,
                "hid_authority": self.hid_authority,
                "tau": self.tau_mutating,
                "taus": {"read_only": self.tau_readonly, "deterministic_ui": self.tau_ui, "world_mutating": self.tau_mutating},
                "env_ok": env_ok,
                "env_reason": env_reason,
                "shadow_pred": pred_label,
                "shadow_prob": round(prob, 4),
                "shadow_match": pred_label == gold_label,
                "shadow_class": gold_cls,
                "latency_ms": round(lat_ms, 2),
                "chain_note": "\n".join(chain_notes),
                "breaker_tripped": self._any_breaker_tripped(),
            }

    @property
    def hid_authority(self) -> bool:
        return bool(
            not self.shadow_only
            and self.allow_hid_mutations
            and self.mode == "active"
            and self.breaker.deaths == 0
        )

    def _any_breaker_tripped(self) -> bool:
        return bool(self.breaker.tripped or self.ui_breaker.tripped or self.mut_breaker.tripped)

    def health(self) -> dict[str, Any]:
        clicks = self.ui_breaker.active_clicks + self.mut_breaker.active_clicks
        verified = self.ui_breaker.verified_clicks + self.mut_breaker.verified_clicks
        reasons = [r for r in (self.breaker.trip_reason, self.ui_breaker.trip_reason, self.mut_breaker.trip_reason) if r]
        out = {
            "ok": True,
            "uptime_s": round(time.time() - self.started_ts, 1),
            "mode": self.mode,
            "shadow_only": self.shadow_only,
            "freeze_v7": self.freeze_v7,
            "allow_hid_mutations": self.allow_hid_mutations,
            "hid_authority": self.hid_authority,
            "frozen_hid_blocks": self.frozen_hid_blocks,
            "tau": self.tau_mutating,
            "tau_readonly": self.tau_readonly,
            "tau_ui": self.tau_ui,
            "tau_mutating": self.tau_mutating,
            "safe_only": self.safe_only,
            "backend": self.backend_info.get("backend", BACKEND_MPS),
            "backend_requested": self.backend_info.get("backend_requested", BACKEND_MPS),
            "backend_fallback_reason": self.backend_info.get("fallback_reason", ""),
            "device": str(getattr(self.scorer, "device", "custom")),
            "turns_seen": self.turns_seen,
            "local_chains": self.local_chains,
            "local_chain_steps": self.local_chain_steps,
            "ro_steps": self.class_steps[CLASS_READ_ONLY],
            "ui_steps": self.class_steps[CLASS_DETERMINISTIC_UI],
            "mut_steps": self.class_steps[CLASS_WORLD_MUTATING],
            "ro_abstains": self.class_abstains[CLASS_READ_ONLY],
            "ui_abstains": self.class_abstains[CLASS_DETERMINISTIC_UI],
            "mut_abstains": self.class_abstains[CLASS_WORLD_MUTATING],
            "ui_breaker_skips": self.class_breaker_skips[CLASS_DETERMINISTIC_UI],
            "mut_breaker_skips": self.class_breaker_skips[CLASS_WORLD_MUTATING],
            "max_chain": self.max_chain,
            "dpo_harvested": self.dpo_harvested,
            "last_latency_ms": self.last_latency_ms,
            "active_clicks": clicks,
            "verified_clicks": verified,
            "vc_pct": round(100.0 * verified / clicks, 2) if clicks else 100.0,
            "gate0_blocks": self.breaker.gate0_blocks,
            "deaths": self.breaker.deaths,
            "breaker_tripped": self._any_breaker_tripped(),
            "ui_breaker_tripped": self.ui_breaker.tripped,
            "mut_breaker_tripped": self.mut_breaker.tripped,
            "breaker_reason": ";".join(reasons),
        }
        for attr, key in (
            ("calls", "native_calls"),
            ("restarts", "native_restarts"),
            ("last_native_ms", "last_native_ms"),
            ("threads", "native_threads"),
        ):
            if hasattr(self.scorer, attr):
                out[key] = getattr(self.scorer, attr)
        return out


def make_handler(state: ReflexDaemonState) -> type[BaseHTTPRequestHandler]:
    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: Any) -> None:  # quiet loopback daemon
            return

        def _send(self, code: int, body: dict[str, Any]) -> None:
            raw = json.dumps(body, separators=(",", ":")).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:  # noqa: N802
            if self.path == "/health":
                self._send(200, state.health())
                return
            self._send(404, {"error": "not_found"})

        def do_POST(self) -> None:  # noqa: N802
            if self.path != "/after_tool":
                self._send(404, {"error": "not_found"})
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(min(length, 65536))
                payload = json.loads(raw.decode("utf-8")) if raw else {}
                out = state.handle_after_tool(payload if isinstance(payload, dict) else {})
                self._send(200, out)
            except Exception as exc:
                self._send(500, {"ok": False, "error": sanitize_text(str(exc), 120)})

    return _Handler


def build_arg_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description="Persistent Reflex Tier-0 Daemon for OSRS omp (per-class conformal gates)")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8789)
    ap.add_argument("--mode", choices=("shadow", "active"), default="active")
    ap.add_argument(
        "--shadow-only",
        action="store_true",
        default=_env_shadow_only(),
        help="Force zero-click shadow benchmarking only (also via OSRS_REFLEX_SHADOW_ONLY=1)",
    )
    ap.add_argument(
        "--freeze-v7",
        action=argparse.BooleanOptionalAction,
        default=REFLEX_V7_FROZEN_DEFAULT,
        help="Phase 1 freeze_v7 policy: revoke autonomous HID mutation authority by default (default: enabled)",
    )
    ap.add_argument(
        "--allow-hid-mutations",
        action="store_true",
        default=False,
        help="Explicit opt-in to HID mutations (ignored/forced False when --shadow-only or OSRS_REFLEX_SHADOW_ONLY=1)",
    )
    ap.add_argument("--tau-readonly", type=float, default=DEFAULT_TAU_READONLY,
                    help="read_only class (observe/wait) conformal threshold (default 0.90)")
    ap.add_argument("--tau-ui", type=float, default=DEFAULT_TAU_UI,
                    help="deterministic_ui class (dialogue/bank/ge/modal/equip) threshold; >1.0 = fail-closed (default 1.01)")
    ap.add_argument("--tau-mutating", "--tau", dest="tau_mutating", type=float, default=DEFAULT_TAU_MUTATING,
                    help="world_mutating class threshold; >1.0 = fail-closed (default 1.01)")
    ap.add_argument("--max-chain", type=int, default=5)
    ap.add_argument("--backend", choices=REFLEX_BACKENDS, default=BACKEND_MPS,
                    help="scorer backend: mps (PyTorch) or native_rflxq8 (ARM64 SME2 RFLXQ8V2, falls back to mps)")
    ap.add_argument("--checkpoint", default=DEFAULT_CKPT)
    ap.add_argument("--native-model", default=str(DEFAULT_NATIVE_RFLXQ8_MODEL))
    ap.add_argument("--native-bin", default=str(DEFAULT_NATIVE_RFLXQ8_BIN))
    ap.add_argument("--native-threads", type=int, default=DEFAULT_NATIVE_RFLXQ8_THREADS,
                    help="P-core worker threads for native_rflxq8 scorer (default 4)")
    ap.add_argument("--temperature", type=float, default=1.25)
    ap.add_argument("--dpo-path", default=str(DEFAULT_OUT_DIR / "daemon_dpo.jsonl"))
    return ap


def resolve_cli_policy(args: argparse.Namespace) -> dict[str, Any]:
    """Resolve effective shadow_only / freeze_v7 / allow_hid_mutations flags safely."""
    shadow_only = bool(getattr(args, "shadow_only", False) or _env_shadow_only())
    freeze_v7 = bool(getattr(args, "freeze_v7", REFLEX_V7_FROZEN_DEFAULT) or shadow_only)
    allow_hid = False if shadow_only else bool(getattr(args, "allow_hid_mutations", False))
    eff_mode = "shadow" if shadow_only else str(getattr(args, "mode", "active"))
    return {
        "mode": eff_mode,
        "shadow_only": shadow_only,
        "freeze_v7": freeze_v7,
        "allow_hid_mutations": allow_hid,
    }


def main(argv: list[str] | None = None) -> None:
    args = build_arg_parser().parse_args(argv)
    policy = resolve_cli_policy(args)

    scorer, backend_info = build_reflex_scorer(
        args.backend,
        checkpoint=args.checkpoint,
        temperature=args.temperature,
        native_model=args.native_model,
        native_bin=args.native_bin,
        native_threads=args.native_threads,
    )
    if backend_info.get("fallback_reason"):
        print(f"[reflex_daemon] native backend unavailable, using mps: {backend_info['fallback_reason']}", flush=True)
    state = ReflexDaemonState(
        scorer=scorer,
        mode=policy["mode"],
        tau_readonly=args.tau_readonly,
        tau_ui=args.tau_ui,
        tau_mutating=args.tau_mutating,
        max_chain=args.max_chain,
        safe_only=True,
        dpo_path=Path(args.dpo_path),
        backend=backend_info["backend"],
        backend_info=backend_info,
        shadow_only=policy["shadow_only"],
        freeze_v7=policy["freeze_v7"],
        allow_hid_mutations=policy["allow_hid_mutations"],
    )
    server = ThreadingHTTPServer((args.host, args.port), make_handler(state))
    print(
        f"[reflex_daemon] listening on http://{args.host}:{args.port} mode={state.mode} "
        f"shadow_only={state.shadow_only} freeze_v7={state.freeze_v7} allow_hid={state.allow_hid_mutations} "
        f"tau_ro={args.tau_readonly} tau_ui={args.tau_ui} tau_mut={args.tau_mutating} safe_only=True "
        f"backend={backend_info['backend']} device={getattr(scorer, 'device', 'custom')}",
        flush=True,
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        close = getattr(scorer, "close", None)
        if callable(close):
            close()


if __name__ == "__main__":
    main()
