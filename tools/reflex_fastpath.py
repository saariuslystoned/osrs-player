#!/usr/bin/env python3
"""Opt-in Reflex Tier-0 Fast-Path for OSRS (shadow | active conformal execution).

Design invariants:
- Strictly opt-in (`OSRS_REFLEX_ENABLED=1`, `OSRS_REFLEX_MODE=shadow|active`, default OFF).
- Low-risk / zero-combat enforcement (`OSRS_REFLEX_SAFE_ONLY=1` default): fail-closed ABSTAIN
  whenever in_combat, attackers present, dungeon/instance (y >= 6400), Wilderness, HP < 50%,
  or candidate matches Attack/Drop/Destroy/Release/GE-Confirm/Trade/Logout.
- Strict Time-of-Check (`toc_hash`) verification immediately before any active dispatch.
- Auto-circuit-breaker: 0 tolerance for deaths or Gate-0 violations; auto-disables after
  2 consecutive missed clicks or rolling Verified Click % < 85% (after >=10 active clicks).
- Sanitized `0600` escalation/disagreement DPO logger for continuous v4 self-improvement.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping

_REFLEX_SRC = Path(os.environ.get("REFLEX_SRC", ""))
if _REFLEX_SRC.is_dir() and str(_REFLEX_SRC) not in sys.path:
    sys.path.insert(0, str(_REFLEX_SRC))

try:
    from reflex.decision.universal_contract import (
        UniversalCandidate,
        UniversalDecisionRequest,
        evaluate_universal_gate0,
        sanitize_text,
    )
    _HAS_REFLEX_CONTRACT = True
except Exception:  # pragma: no cover
    _HAS_REFLEX_CONTRACT = False
    UniversalCandidate = None  # type: ignore[assignment]
    UniversalDecisionRequest = None  # type: ignore[assignment]

    def sanitize_text(text: str, max_len: int = 240) -> str:
        s = re.sub(r"\b(?:player_name|operator_name)\b", "[USER]", str(text or ""), flags=re.I)
        s = re.sub(r"/Users/[A-Za-z0-9._\-/]+", "[HOME_PATH]", s)
        return s.strip()[:max_len]


ESCALATE_CMD = "escalate_to_planner"
_FORBIDDEN_VERBS_RE = re.compile(
    r"\b(?:attack|drop|destroy|release|confirm\s+offer|confirm\s+trade|accept\s+trade|"
    r"trade\s+with|logout|log\s+out|wilderness|incinerate|high\s+alch)\b",
    re.I,
)

# Per-class conformal action classes (independent tau + breaker per class).
CLASS_READ_ONLY = "read_only"
CLASS_DETERMINISTIC_UI = "deterministic_ui"
CLASS_WORLD_MUTATING = "world_mutating"
CLASS_ESCALATE = "escalate"
ACTION_CLASSES = (CLASS_READ_ONLY, CLASS_DETERMINISTIC_UI, CLASS_WORLD_MUTATING)

# Canonical follow-up labels (match `canonicalize_game_call` output the model was trained on).
LABEL_DIALOGUE_STEP = 'fast_step(mode:"dialogue")'
LABEL_GE_STEP = 'fast_step(mode:"ge")'
LABEL_MODAL_STEP = 'fast_step(mode:"modal")'
LABEL_BANK_CLOSE = 'fast_step(bank, action:"close")'

_DETERMINISTIC_UI_PREFIXES = (
    'fast_step(mode:"dialogue"',
    'fast_step(mode:"bank"',
    'fast_step(bank',
    'fast_step(mode:"ge"',
    'fast_step(ge',
    'fast_step(mode:"modal"',
    'fast_step(mode:"equip"',
    'dialogue_option("Continue")',
    'dialogue_next(opt:"Continue")',
)
_GE_READY_STATES = frozenset({"BOUGHT", "SOLD", "CANCELLED_BUY", "CANCELLED_SELL"})


def classify_reflex_action(label: str) -> str:
    """Map a canonical Reflex label to its conformal action class (fail-closed to world_mutating)."""
    s = str(label or "").strip()
    if not s or s == ESCALATE_CMD:
        return CLASS_ESCALATE
    if s.startswith(("observe(", "wait(")):
        return CLASS_READ_ONLY
    if s.startswith(_DETERMINISTIC_UI_PREFIXES):
        return CLASS_DETERMINISTIC_UI
    return CLASS_WORLD_MUTATING


def ge_ready_slots(snap: Mapping[str, Any]) -> list[int]:
    """Ready-to-collect GE slot ids from `ge.ready_slots` (int count or list) or `ge.slots[].state`."""
    ge = snap.get("ge") if isinstance(snap.get("ge"), Mapping) else {}
    rs = ge.get("ready_slots")
    if isinstance(rs, list):
        return [int(x) for x in rs if isinstance(x, (int, float)) or str(x).isdigit()]
    if isinstance(rs, (int, float)) and not isinstance(rs, bool) and rs > 0:
        return list(range(int(rs)))
    slots = ge.get("slots") if isinstance(ge.get("slots"), list) else []
    out: list[int] = []
    for s in slots:
        if isinstance(s, Mapping) and (s.get("ready_to_collect") or str(s.get("state") or "").upper() in _GE_READY_STATES):
            try:
                out.append(int(s.get("slot", 0)))
            except (TypeError, ValueError):
                continue
    return out


def benign_modal_open(snap: Mapping[str, Any]) -> str:
    """Return the open benign modal kind (`quest_scroll` | `welcome_screen`) or `""`.

    Cutscenes and the World Switcher are never benign (they need planner context).
    """
    m = snap.get("ui_modals") if isinstance(snap.get("ui_modals"), Mapping) else {}
    if not m or m.get("in_cutscene"):
        return ""
    ws = m.get("world_switcher") if isinstance(m.get("world_switcher"), Mapping) else {}
    if ws.get("open"):
        return ""
    for kind in ("quest_scroll", "welcome_screen"):
        sub = m.get(kind) if isinstance(m.get(kind), Mapping) else {}
        if sub.get("open"):
            return kind
    return ""


def is_wilderness_tile(x: int, y: int, plane: int = 0) -> bool:
    return plane == 0 and 2944 <= x <= 3392 and 3520 <= y <= 3975


def compute_osrs_toc_hash(snap: Mapping[str, Any]) -> str:
    """Deterministic Time-of-Check hash of live RuneLite UI & player state."""
    p = snap.get("player") if isinstance(snap.get("player"), Mapping) else {}
    tile = p.get("tile") or p.get("world_point") or [p.get("x", 0), p.get("y", 0), p.get("plane", 0)]
    bank_open = bool((snap.get("bank") or {}).get("open"))
    dlg = snap.get("dialogue") if isinstance(snap.get("dialogue"), Mapping) else {}
    dlg_open = bool(dlg.get("open"))
    ge_open = bool((snap.get("ge") or {}).get("open"))
    hp = int(p.get("hp") or 0)
    inv = snap.get("inventory") if isinstance(snap.get("inventory"), list) else []
    inv_sig = [(it.get("id") or it.get("name"), it.get("qty", 1)) for it in inv[:28] if isinstance(it, Mapping)]
    payload = json.dumps(
        {"tile": list(tile[:3]), "bank": bank_open, "dlg": dlg_open, "ge": ge_open, "hp": hp, "inv": inv_sig},
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def check_safe_non_combat_env(snap: Mapping[str, Any], *, safe_only: bool = True) -> tuple[bool, str]:
    """Fail-closed environment safety gate before neural scoring or execution."""
    if not snap.get("logged_in", True):
        return False, "not_logged_in"
    p = snap.get("player") if isinstance(snap.get("player"), Mapping) else {}
    hp = int(p.get("hp") or 0)
    max_hp = int(p.get("max_hp") or 0)
    if max_hp > 0 and hp <= 0:
        return False, "player_dead"
    if max_hp > 0 and hp < max_hp * 0.50:
        return False, f"hp_below_50pct:{hp}/{max_hp}"
    combat = snap.get("combat") if isinstance(snap.get("combat"), Mapping) else {}
    in_combat = bool(combat.get("in_combat") or p.get("in_combat"))
    attackers = combat.get("attackers") or []
    if safe_only and (in_combat or len(attackers) > 0):
        return False, "in_combat_or_attackers_present"
    tile = p.get("tile") or p.get("world_point") or [p.get("x", 0), p.get("y", 0), p.get("plane", 0)]
    tx, ty, tp = int(tile[0]), int(tile[1]), int(tile[2]) if len(tile) >= 3 else 0
    if is_wilderness_tile(tx, ty, tp):
        return False, "wilderness_zone"
    if safe_only and ty >= 4200:
        return False, f"dungeon_or_instance_y_{ty}"
    return True, "safe_overworld"


def evaluate_osrs_candidate_gate0(
    goal: str,
    label: str,
    snap: Mapping[str, Any],
    *,
    safe_only: bool = True,
) -> tuple[bool, str]:
    """Fail-closed Gate-0 check on both environment and candidate label."""
    env_ok, env_reason = check_safe_non_combat_env(snap, safe_only=safe_only)
    if not env_ok:
        return False, f"env_blocked:{env_reason}"
    if label == ESCALATE_CMD:
        return True, "escalate_allowed"
    dlg = snap.get("dialogue") if isinstance(snap.get("dialogue"), Mapping) else {}
    if dlg.get("open") and len(dlg.get("options") or []) > 0:
        if label.startswith("fast_step(") or label.startswith("dialogue_option(") or label.startswith("dialogue_next("):
            return False, "multichoice_dialogue_options_escalate"
    if _FORBIDDEN_VERBS_RE.search(label):
        return False, f"forbidden_verb:{sanitize_text(label, 64)}"
    if _HAS_REFLEX_CONTRACT and UniversalCandidate is not None and UniversalDecisionRequest is not None:
        req = UniversalDecisionRequest(
            surface="osrs_runelite",
            goal=sanitize_text(goal, 200),
            app_context="osrs_runelite",
            toc_hash=compute_osrs_toc_hash(snap),
            candidates=(
                UniversalCandidate(
                    id="c0",
                    label=sanitize_text(label, 120),
                    action_kind="osrs_action",
                    role="osrs_exec",
                ),
            ),
        )
        verdict = evaluate_universal_gate0(req, 0)
        if not verdict.allowed:
            return False, f"universal_gate0:{verdict.category}:{verdict.reason}"
    return True, "gate0_ok"


def compile_live_osrs_candidates(
    snap: Mapping[str, Any],
    *,
    entities: Mapping[str, Any] | None = None,
    goal: str = "",
    max_candidates: int = 48,
) -> list[dict[str, Any]]:
    """Compile live RuneLite RPC snapshot + entities into executable reflex.candidates.v1 entries."""
    cands: list[dict[str, Any]] = []
    seen: set[str] = set()

    def _add(label: str, kind: str, payload: dict[str, Any]) -> None:
        if len(cands) >= max_candidates - 1 or label in seen:
            return
        seen.add(label)
        cands.append({"id": f"c{len(cands)}", "label": label, "kind": kind, "payload": payload})

    # 1. Open dialogue options / continue
    dlg = snap.get("dialogue") if isinstance(snap.get("dialogue"), Mapping) else {}
    if dlg.get("open"):
        opts = dlg.get("options") or []
        if opts:
            for o in opts[:6]:
                txt = sanitize_text(o.get("text") if isinstance(o, Mapping) else str(o), 48)
                if txt:
                    _add(f'dialogue_next(opt:"{txt}")', "dialogue", {"choose": txt})
        else:
            _add('dialogue_next(opt:"Continue")', "dialogue", {"continue": True})

    # 2. Open bank actions (safe non-blanket actions)
    bank = snap.get("bank") if isinstance(snap.get("bank"), Mapping) else {}
    if bank.get("open"):
        _add('fast_step(mode:"bank", action:"close")', "bank", {"action": "close"})

    # 3. Nearby actionable objects (Forester's Campfire, Bank booth, doors, ladders, stairs)
    ent = entities if isinstance(entities, Mapping) else {}
    for obj in (ent.get("objects") or [])[:14]:
        if not isinstance(obj, Mapping) or not obj.get("in_viewport", True):
            continue
        oname = sanitize_text(str(obj.get("name") or ""), 40)
        if not oname:
            continue
        for act in (obj.get("actions") or [])[:2]:
            op = sanitize_text(str(act or ""), 24)
            if not op or _FORBIDDEN_VERBS_RE.search(op):
                continue
            _add(
                f'use_object(obj:"{oname}", op:"{op}")',
                "use_object",
                {"id": obj.get("id"), "name": oname, "tile": obj.get("tile"), "verb": op},
            )

    # 4. Nearby safe non-combat NPCs
    for npc in (ent.get("npcs") or [])[:12]:
        if not isinstance(npc, Mapping) or not npc.get("in_viewport", True):
            continue
        nname = sanitize_text(str(npc.get("name") or ""), 40)
        if not nname:
            continue
        for act in (npc.get("actions") or [])[:2]:
            op = sanitize_text(str(act or ""), 24)
            if not op or _FORBIDDEN_VERBS_RE.search(op):
                continue
            _add(
                f'interact(NPC:"{nname}", op:"{op}")',
                "click_npc",
                {"index": npc.get("index"), "name": nname, "verb": op},
            )

    # 5. Inventory safe uses (logs, tinderbox, food, teleports — never Drop/Destroy)
    inv = snap.get("inventory") if isinstance(snap.get("inventory"), list) else []
    for it in inv[:12]:
        if not isinstance(it, Mapping):
            continue
        iname = sanitize_text(str(it.get("name") or ""), 40)
        if iname:
            _add(f'use_item(item:"{iname}")', "use_item", {"name": iname, "id": it.get("id")})

    # Always append the conformal escape valve
    cands.append({"id": f"c{len(cands)}", "label": ESCALATE_CMD, "kind": "escalate", "payload": {}})
    return cands


@dataclass
class ReflexCircuitBreaker:
    max_consecutive_misses: int = 2
    min_rolling_vc_pct: float = 85.0
    min_samples_for_vc: int = 10
    tripped: bool = False
    trip_reason: str = ""
    consecutive_misses: int = 0
    active_clicks: int = 0
    verified_clicks: int = 0
    gate0_blocks: int = 0
    deaths: int = 0

    def record_death(self) -> None:
        self.deaths += 1
        self.tripped = True
        self.trip_reason = "death_detected_zero_tolerance"

    def record_gate0_block(self) -> None:
        self.gate0_blocks += 1

    def record_active_result(self, verified: bool) -> None:
        self.active_clicks += 1
        if verified:
            self.verified_clicks += 1
            self.consecutive_misses = 0
        else:
            self.consecutive_misses += 1
            if self.consecutive_misses >= self.max_consecutive_misses:
                self.tripped = True
                self.trip_reason = f"consecutive_misses_{self.consecutive_misses}"
                return
        if self.active_clicks >= self.min_samples_for_vc:
            vc_pct = 100.0 * self.verified_clicks / self.active_clicks
            if vc_pct < self.min_rolling_vc_pct:
                self.tripped = True
                self.trip_reason = f"rolling_vc_below_85pct:{vc_pct:.1f}"

    @property
    def vc_pct(self) -> float:
        return round(100.0 * self.verified_clicks / self.active_clicks, 2) if self.active_clicks else 100.0


def append_sanitized_dpo(path: Path, record: Mapping[str, Any]) -> None:
    """Append one sanitized escalation/shadow DPO record with strict 0600 permissions."""
    path.parent.mkdir(parents=True, exist_ok=True)
    raw_cands = record.get("candidates")
    clean_cands = [sanitize_text(str(c), 120) for c in raw_cands[:16]] if isinstance(raw_cands, list) else []
    clean = {
        "schema": "reflex.escalation_dpo.v1",
        "ts_ms": int(time.time() * 1000),
        "mode": record.get("mode"),
        "goal": sanitize_text(str(record.get("goal") or ""), 200),
        "toc_hash": record.get("toc_hash"),
        "reflex_choice": sanitize_text(str(record.get("reflex_choice") or ""), 120),
        "reflex_prob": round(float(record.get("reflex_prob") or 0.0), 4),
        "planner_choice": sanitize_text(str(record.get("planner_choice") or ""), 120),
        "candidates": clean_cands,
        "gate0_reason": sanitize_text(str(record.get("gate0_reason") or ""), 120),
        "latency_ms": round(float(record.get("latency_ms") or 0.0), 2),
    }
    if record.get("action_class"):
        clean["action_class"] = sanitize_text(str(record.get("action_class")), 24)
    if record.get("required_tau") is not None:
        clean["required_tau"] = round(float(record.get("required_tau") or 0.0), 4)
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    try:
        os.write(fd, (json.dumps(clean, separators=(",", ":")) + "\n").encode("utf-8"))
    finally:
        os.close(fd)


class ReflexFastPath:
    """Bounded Tier-0 local decision gate in front of Nemotron/Cloud planner."""

    def __init__(
        self,
        *,
        scorer: Callable[[str, list[dict[str, Any]]], tuple[int, float]],
        mode: str = "shadow",
        tau: float = 0.88,
        safe_only: bool = True,
        dpo_log_path: Path | None = None,
    ) -> None:
        if mode not in ("shadow", "active"):
            raise ValueError(f"invalid mode: {mode}")
        self.scorer = scorer
        self.mode = mode
        self.tau = float(tau)
        self.safe_only = bool(safe_only)
        self.dpo_log_path = dpo_log_path
        self.breaker = ReflexCircuitBreaker()
        self.turns_seen = 0
        self.local_selected = 0
        self.escalated = 0
        self.latencies_ms: list[float] = []

    def evaluate_turn(
        self,
        *,
        goal: str,
        snap: Mapping[str, Any],
        entities: Mapping[str, Any] | None = None,
        fresh_snap_fn: Callable[[], Mapping[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Score live candidates and return an execute-or-escalate decision (never dispatches in shadow mode)."""
        self.turns_seen += 1
        t0 = time.perf_counter()
        toc_before = compute_osrs_toc_hash(snap)

        if self.breaker.tripped:
            self.escalated += 1
            return {
                "execute_local": False,
                "reason": f"circuit_breaker_tripped:{self.breaker.trip_reason}",
                "toc_hash": toc_before,
                "mode": self.mode,
            }

        env_ok, env_reason = check_safe_non_combat_env(snap, safe_only=self.safe_only)
        if not env_ok:
            if env_reason == "player_dead":
                self.breaker.record_death()
            else:
                self.breaker.record_gate0_block()
            self.escalated += 1
            return {
                "execute_local": False,
                "reason": f"gate0_env_blocked:{env_reason}",
                "toc_hash": toc_before,
                "mode": self.mode,
            }

        cands = compile_live_osrs_candidates(snap, entities=entities, goal=goal)
        idx, prob = self.scorer(goal, cands)
        lat_ms = (time.perf_counter() - t0) * 1000.0
        self.latencies_ms.append(lat_ms)

        chosen = cands[idx] if 0 <= idx < len(cands) else cands[-1]
        label = chosen["label"]

        # Fail-closed Gate-0 on chosen candidate
        g0_ok, g0_reason = evaluate_osrs_candidate_gate0(goal, label, snap, safe_only=self.safe_only)
        if not g0_ok:
            self.breaker.record_gate0_block()
            self.escalated += 1
            if self.dpo_log_path:
                append_sanitized_dpo(self.dpo_log_path, {
                    "mode": self.mode, "goal": goal, "toc_hash": toc_before,
                    "reflex_choice": label, "reflex_prob": prob,
                    "gate0_reason": g0_reason, "latency_ms": lat_ms,
                })
            return {
                "execute_local": False,
                "reason": g0_reason,
                "candidate": chosen,
                "prob": round(prob, 4),
                "latency_ms": round(lat_ms, 2),
                "toc_hash": toc_before,
                "mode": self.mode,
            }

        # Conformal abstain or explicit escalate_to_planner
        if label == ESCALATE_CMD or prob < self.tau:
            self.escalated += 1
            if self.dpo_log_path:
                append_sanitized_dpo(self.dpo_log_path, {
                    "mode": self.mode, "goal": goal, "toc_hash": toc_before,
                    "reflex_choice": label, "reflex_prob": prob,
                    "gate0_reason": "conformal_abstain", "latency_ms": lat_ms,
                })
            return {
                "execute_local": False,
                "reason": "conformal_abstain" if label != ESCALATE_CMD else "model_escalated",
                "candidate": chosen,
                "prob": round(prob, 4),
                "latency_ms": round(lat_ms, 2),
                "toc_hash": toc_before,
                "mode": self.mode,
            }

        # Shadow mode NEVER executes live clicks — logs recommendation only
        if self.mode == "shadow":
            self.local_selected += 1
            if self.dpo_log_path:
                append_sanitized_dpo(self.dpo_log_path, {
                    "mode": "shadow", "goal": goal, "toc_hash": toc_before,
                    "reflex_choice": label, "reflex_prob": prob,
                    "gate0_reason": "shadow_would_execute", "latency_ms": lat_ms,
                })
            return {
                "execute_local": False,
                "would_execute_local": True,
                "reason": "shadow_mode_no_click",
                "candidate": chosen,
                "prob": round(prob, 4),
                "latency_ms": round(lat_ms, 2),
                "toc_hash": toc_before,
                "mode": "shadow",
            }

        # Active mode: strict TOC re-check immediately before execution!
        if fresh_snap_fn is not None:
            toc_now = compute_osrs_toc_hash(fresh_snap_fn())
            if toc_now != toc_before:
                self.escalated += 1
                return {
                    "execute_local": False,
                    "reason": "toc_state_hash_mismatch",
                    "candidate": chosen,
                    "prob": round(prob, 4),
                    "latency_ms": round(lat_ms, 2),
                    "toc_hash": toc_now,
                    "mode": "active",
                }

        self.local_selected += 1
        return {
            "execute_local": True,
            "reason": "active_conformal_pass",
            "candidate": chosen,
            "prob": round(prob, 4),
            "latency_ms": round(lat_ms, 2),
            "toc_hash": toc_before,
            "mode": "active",
        }


def canonicalize_game_call(source: str, args: list[Any] | None) -> tuple[str, str]:
    """Map an omp `game_call(source, args)` into `(canonical_label, kind)` matching osrs_full_exec."""
    src = str(source or "").strip().lower()
    argv = [str(a) for a in (args or [])]
    if src in ("handoff", "roadmap") or not argv:
        return ESCALATE_CMD, "escalate"
    sub = argv[0].lower()

    def _flag(name: str, default: str = "") -> str:
        for i, tok in enumerate(argv):
            if tok == name and i + 1 < len(argv):
                return argv[i + 1]
            if tok.startswith(name + "="):
                return tok.split("=", 1)[1]
        return default

    if src == "terminal":
        if sub in ("player", "inventory", "equipment", "bank", "menu", "next-hop", "project"):
            return f"observe({sub})", f"observe_{sub}"
        if sub == "entities":
            tgt = sanitize_text(_flag("--name") or _flag("--filter") or _flag("--target"), 32)
            if tgt:
                return f'observe(entities, target:"{tgt}")', "observe_entities"
            return "observe(entities)", "observe_entities"
        if sub == "bank-next":
            tgt = sanitize_text(_flag("--item") or _flag("--name") or _flag("--query") or (argv[1] if len(argv) > 1 and not argv[1].startswith("-") else ""), 32)
            return (f'observe(bank-next, target:"{tgt}")' if tgt else "observe(bank-next)"), "observe_bank-next"
        if sub == "wait":
            pred = sanitize_text(_flag("--until") or (argv[1] if len(argv) > 1 else "idle"), 32)
            return f'wait("{pred}")', "wait"
        return ESCALATE_CMD, "escalate"

    if src == "pointer":
        if sub == "batch-steps":
            return "pointer:batch_click_sequence", "batch_steps"
        if sub == "click-box":
            return "pointer:click_box(target)", "click_box"
        return ESCALATE_CMD, "escalate"

    if src == "rs":
        if sub == "verified-click":
            btn = _flag("--button", "left").lower()
            until = sanitize_text(_flag("--until", "any"), 32)
            return f'verified_click(btn:"{btn}", until:"{until}")', "verified_click"
        if sub == "fast-step":
            mode = argv[1].lower() if len(argv) > 1 else "dialogue"
            if mode == "bank":
                if "--deposit-gear" in argv or "deposit-gear" in argv:
                    return 'fast_step(bank, action:"deposit_gear")', "fast_step"
                if "--close" in argv or "close" in argv:
                    return 'fast_step(bank, action:"close")', "fast_step"
                item = sanitize_text(_flag("--withdraw") or _flag("--item") or _flag("--loadout"), 32)
                if item:
                    return f'fast_step(bank, action:"withdraw", item:"{item}")', "fast_step"
                return 'fast_step(bank, action:"bank")', "fast_step"
            return f'fast_step(mode:"{mode}")', "fast_step"
        if sub == "dialogue":
            opt = sanitize_text(_flag("--choose") or _flag("--option") or "Continue", 36)
            return f'dialogue_option("{opt}")', "dialogue_option"
        if sub == "use-object":
            oid = sanitize_text(_flag("--id") or _flag("--name") or (argv[1] if len(argv) > 1 else "object"), 32)
            op = sanitize_text(_flag("--verb") or _flag("--action") or "Use", 24)
            return f'use_object("{oid}", op:"{op}")', "use_object"
        if sub == "click-npc":
            npc = sanitize_text(_flag("--name") or (argv[1] if len(argv) > 1 else "NPC"), 32)
            op = sanitize_text(_flag("--verb") or _flag("--action") or "Talk-to", 24)
            return f'interact(NPC:"{npc}", op:"{op}")', "click_npc"
        if sub == "interact":
            tgt = sanitize_text(argv[1] if len(argv) > 1 else "target", 32)
            op = sanitize_text(argv[2] if len(argv) > 2 else "Use", 24)
            return f'interact("{tgt}", op:"{op}")', "interact"
        if sub == "traverse":
            tgt = sanitize_text(_flag("--to") or _flag("--dest") or (argv[1] if len(argv) > 1 else "waypoint"), 32)
            return f'traverse(target:"{tgt}")', "traverse"
        if sub == "wait":
            pred = sanitize_text(_flag("--until") or (argv[1] if len(argv) > 1 else "idle"), 32)
            return f'wait("{pred}")', "wait"
        if sub == "batch-steps":
            return "pointer:batch_click_sequence", "batch_steps"
        if sub == "click-box":
            return "pointer:click_box(target)", "click_box"
        return ESCALATE_CMD, "escalate"

    return ESCALATE_CMD, "escalate"


def resolve_special_ids(tokenizer: Any) -> tuple[int, int]:
    """BOS/EOS ids exactly as used during OSRS Reflex training (`cls`/`sep` fallback to `bos`/`eos`)."""
    if getattr(tokenizer, "pad_token_id", None) is None:
        try:
            tokenizer.pad_token_id = tokenizer.eos_token_id or 0
        except Exception:
            pass
    cls_id = getattr(tokenizer, "cls_token_id", None)
    sep_id = getattr(tokenizer, "sep_token_id", None)
    bos_id = cls_id if cls_id is not None else (getattr(tokenizer, "bos_token_id", None) or 0)
    eos_id = sep_id if sep_id is not None else (getattr(tokenizer, "eos_token_id", None) or 0)
    return int(bos_id), int(eos_id)


def encode_reflex_turn(
    tokenizer: Any,
    goal: str,
    candidates: list[dict[str, Any]],
    *,
    bos_id: int,
    eos_id: int,
    max_len: int = 192,
) -> tuple[list[int], list[int]]:
    """Shared `(token_ids, anchor_offsets)` encoder for MPS and native RFLXQ8V2 backends."""
    ids = [bos_id]
    ids.extend(tokenizer.encode(f"G: {goal}", add_special_tokens=False)[:76])
    anchors: list[int] = []
    for c in candidates:
        if len(ids) + 4 >= max_len:
            anchors.append(len(ids) - 1)
            continue
        anchors.append(len(ids))
        ids.extend(tokenizer.encode(f" | {c['label']}", add_special_tokens=False)[:13])
    ids = ids[: max_len - 1] + [eos_id]
    anchors = [min(a, len(ids) - 1) for a in anchors]
    return ids, anchors


class Qwen3BidirReflexScorer:
    """Exact 1:1 PyTorch loader for 5-epoch Qwen3-0.6B-Bidir (`ReflexBidirScorer`, T=1.25)."""

    def __init__(
        self,
        checkpoint_path: str | Path,
        model_id: str = "Qwen/Qwen3-0.6B",
        temperature: float = 1.25,
        max_len: int = 192,
        device: str | None = None,
    ) -> None:
        import torch
        import torch.nn as nn
        from transformers import AutoModel, AutoTokenizer

        self._torch = torch
        self.temperature = float(temperature)
        self.max_len = int(max_len)
        if device is None:
            device = "mps" if torch.backends.mps.is_available() else ("cuda" if torch.cuda.is_available() else "cpu")
        self.device = torch.device(device)

        self.tokenizer = AutoTokenizer.from_pretrained(model_id)
        self.bos_id, self.eos_id = resolve_special_ids(self.tokenizer)

        class _ReflexBidirScorer(nn.Module):
            def __init__(self_m) -> None:
                super().__init__()
                self_m.encoder = AutoModel.from_pretrained(
                    model_id, dtype=torch.bfloat16, attn_implementation="sdpa"
                )
                for mod in self_m.encoder.modules():
                    if hasattr(mod, "is_causal"):
                        mod.is_causal = False
                d = int(self_m.encoder.config.hidden_size)
                self_m.cand_head = nn.Linear(d, 1, dtype=torch.bfloat16)

            def forward(
                self_m,
                input_ids: torch.Tensor,
                attention_mask: torch.Tensor,
                anchor_offsets: torch.Tensor,
            ) -> torch.Tensor:
                bsz, seqlen = attention_mask.shape
                pad_ok = attention_mask[:, None, None, :].to(torch.bool)
                attn_4d = torch.where(
                    pad_ok,
                    torch.tensor(0.0, device=input_ids.device, dtype=torch.bfloat16),
                    torch.tensor(-1e4, device=input_ids.device, dtype=torch.bfloat16),
                ).expand(bsz, 1, seqlen, seqlen)
                h = self_m.encoder(input_ids=input_ids, attention_mask=attn_4d, use_cache=False).last_hidden_state
                idx = anchor_offsets.unsqueeze(-1).expand(bsz, anchor_offsets.size(1), h.size(-1))
                gathered = torch.gather(h, 1, idx)
                return self_m.cand_head(gathered).squeeze(-1).float()

        self.model = _ReflexBidirScorer()
        sd = torch.load(str(checkpoint_path), map_location="cpu", weights_only=True)
        self.model.load_state_dict(sd, strict=True)
        self.model.to(self.device)
        self.model.eval()
        # Warm up MPS graph once
        self.score("Warmup | prev=session_start (ok) | seen=[none]", [
            {"label": "observe(player)"},
            {"label": ESCALATE_CMD},
        ])

    def _encode(self, goal: str, candidates: list[dict[str, Any]]) -> tuple[list[int], list[int]]:
        return encode_reflex_turn(
            self.tokenizer, goal, candidates, bos_id=self.bos_id, eos_id=self.eos_id, max_len=self.max_len
        )

    def score_all(self, goal: str, candidates: list[dict[str, Any]]) -> list[float]:
        torch = self._torch
        ids, anchors = self._encode(goal, candidates)
        with torch.no_grad():
            inp = torch.tensor([ids], dtype=torch.long, device=self.device)
            mask = torch.ones_like(inp)
            anc = torch.tensor([anchors], dtype=torch.long, device=self.device)
            logits = self.model(inp, mask, anc)[0]
            probs = torch.softmax(logits / self.temperature, dim=-1).float().cpu().tolist()
            if self.device.type == "mps":
                torch.mps.synchronize()
        return [float(p) for p in probs]

    def score(self, goal: str, candidates: list[dict[str, Any]]) -> tuple[int, float]:
        probs = self.score_all(goal, candidates)
        best_i = max(range(len(probs)), key=lambda i: probs[i])
        return best_i, float(probs[best_i])

    def __call__(self, goal: str, candidates: list[dict[str, Any]]) -> tuple[int, float]:
        return self.score(goal, candidates)


BACKEND_MPS = "mps"
BACKEND_NATIVE_RFLXQ8 = "native_rflxq8"
REFLEX_BACKENDS = (BACKEND_MPS, BACKEND_NATIVE_RFLXQ8)
DEFAULT_NATIVE_RFLXQ8_BIN = Path(
    os.environ.get("OSRS_REFLEX_NATIVE_BIN", str(Path.home() / "Developer/_machine-runs/reflex-v2/native/reflex_osrs_serve"))
)
DEFAULT_NATIVE_RFLXQ8_MODEL = Path(
    os.environ.get(
        "OSRS_REFLEX_NATIVE_MODEL",
        str(Path.home() / "Developer/_machine-runs/reflex-v2/osrs_qwen3_0_6b_bidir_v2_1_best.rflxq8v2"),
    )
)
DEFAULT_NATIVE_RFLXQ8_THREADS = max(1, int(os.environ.get("OSRS_REFLEX_NATIVE_THREADS", "4")))


class NativeRflxq8ReflexScorer:
    """Persistent native ARM64 SME2 `RFLXQ8V2` scorer (one warm `reflex_osrs_serve` subprocess).

    Protocol (`reflex_osrs_serve.v1`): after load the binary prints `{"ready":true,...}`; each
    request line is `<n_cand> <anchor_0..n-1> <tok_0> <tok_1> ...` and each response is one
    `DecisionScorer::ScoreJson` line with `candidate_probs` (softmax at the exported temperature;
    the exported ABSTAIN row carries ~0 mass and is renormalized away). Same tokenizer/encoder
    as `Qwen3BidirReflexScorer`, so it is a drop-in `(goal, candidates) -> (idx, prob)` scorer.
    One automatic respawn on a dead/hung process; a second failure raises.
    """

    device = "native_rflxq8_sme2"

    def __init__(
        self,
        model_path: str | Path = DEFAULT_NATIVE_RFLXQ8_MODEL,
        *,
        binary: str | Path = DEFAULT_NATIVE_RFLXQ8_BIN,
        threads: int = 1,
        tokenizer: Any = None,
        model_id: str = "Qwen/Qwen3-0.6B",
        max_len: int = 192,
        timeout_s: float = 15.0,
        load_timeout_s: float = 90.0,
        popen: Callable[..., Any] | None = None,
        warmup: bool = True,
    ) -> None:
        import subprocess as _sp

        self.model_path = Path(model_path)
        self.binary = Path(binary)
        self.threads = int(threads)
        if self.threads < 1:
            raise ValueError(f"native scorer threads must be >= 1 (got {self.threads})")
        if not self.binary.is_file() or not os.access(self.binary, os.X_OK):
            raise FileNotFoundError(f"native scorer binary missing or not executable: {self.binary}")
        if not self.model_path.is_file():
            raise FileNotFoundError(f"native RFLXQ8V2 model missing: {self.model_path}")
        if tokenizer is None:
            from transformers import AutoTokenizer

            tokenizer = AutoTokenizer.from_pretrained(model_id)
        self.tokenizer = tokenizer
        self.bos_id, self.eos_id = resolve_special_ids(tokenizer)
        self.max_len = int(max_len)
        self.timeout_s = float(timeout_s)
        self.load_timeout_s = float(load_timeout_s)
        self._sp = _sp
        self._popen = popen or _sp.Popen
        self._lock = __import__("threading").Lock()
        self._proc: Any = None
        self._lines: Any = None
        self.restarts = 0
        self.calls = 0
        self.last_native_ms = 0.0
        self.sme2_hits = 0
        self._spawn()
        if warmup:
            self.score("Warmup | prev=session_start (ok) | seen=[none]", [
                {"label": "observe(player)"},
                {"label": ESCALATE_CMD},
            ])

    # -- process management -------------------------------------------------
    def _spawn(self) -> None:
        import queue
        import threading

        cmd = [str(self.binary), str(self.model_path)]
        if self.threads > 1:
            cmd.extend(["--threads", str(self.threads)])
        self._proc = self._popen(
            cmd,
            stdin=self._sp.PIPE,
            stdout=self._sp.PIPE,
            stderr=self._sp.DEVNULL,
            text=True,
            bufsize=1,
        )
        lines: "queue.Queue[str | None]" = queue.Queue()
        stdout = self._proc.stdout

        def _pump() -> None:
            try:
                for ln in stdout:
                    lines.put(ln)
            except Exception:
                pass
            lines.put(None)

        threading.Thread(target=_pump, name="reflex-native-stdout", daemon=True).start()
        self._lines = lines
        try:
            ready = self._readline(self.load_timeout_s)
        except Exception:
            self.close()
            raise
        try:
            info = json.loads(ready)
        except ValueError:
            info = {}
        if not info.get("ready"):
            self.close()
            raise RuntimeError(f"native scorer failed to load: {sanitize_text(ready, 120)}")
        if isinstance(info.get("threads"), int) and info["threads"] >= 1:
            self.threads = info["threads"]

    def _readline(self, timeout: float) -> str:
        import queue

        try:
            ln = self._lines.get(timeout=timeout)
        except queue.Empty as exc:
            raise TimeoutError(f"native scorer timed out after {timeout:.1f}s") from exc
        if ln is None:
            raise RuntimeError("native scorer process exited")
        return str(ln).strip()

    def close(self) -> None:
        proc, self._proc = self._proc, None
        if proc is None:
            return
        try:
            if proc.stdin:
                proc.stdin.close()
        except Exception:
            pass
        try:
            proc.terminate()
            proc.wait(timeout=2.0)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
        try:
            if getattr(proc, "stdout", None) is not None and hasattr(proc.stdout, "close"):
                proc.stdout.close()
        except Exception:
            pass

    @property
    def pid(self) -> int | None:
        return getattr(self._proc, "pid", None)

    def rss_mb(self) -> float | None:
        """Resident set size of the native subprocess (MB) via `ps`."""
        pid = self.pid
        if not pid:
            return None
        try:
            out = self._sp.run(["ps", "-o", "rss=", "-p", str(pid)], capture_output=True, text=True, timeout=2.0)
            return round(int(out.stdout.strip()) / 1024.0, 1)
        except Exception:
            return None

    # -- scoring ------------------------------------------------------------
    def _request(self, line: str) -> dict[str, Any]:
        if self._proc is None:
            self._spawn()
        self._proc.stdin.write(line)
        self._proc.stdin.flush()
        resp = json.loads(self._readline(self.timeout_s))
        if not resp.get("ok"):
            raise RuntimeError(f"native scorer error: {sanitize_text(str(resp.get('error')), 80)}")
        return resp

    def score_all(self, goal: str, candidates: list[dict[str, Any]]) -> list[float]:
        n = len(candidates)
        if n < 1 or n > 48:
            raise ValueError(f"native RFLXQ8V2 supports 1..48 candidates (got {n})")
        ids, anchors = encode_reflex_turn(
            self.tokenizer, goal, candidates, bos_id=self.bos_id, eos_id=self.eos_id, max_len=self.max_len
        )
        line = f"{n} {' '.join(map(str, anchors))} {' '.join(map(str, ids))}\n"
        with self._lock:
            try:
                resp = self._request(line)
            except (BrokenPipeError, OSError, RuntimeError, TimeoutError, ValueError):
                self.close()
                self.restarts += 1
                self._spawn()
                resp = self._request(line)
            self.calls += 1
            self.last_native_ms = float(resp.get("elapsed_ms") or 0.0)
            self.sme2_hits = int(resp.get("sme2_hits") or 0)
        probs = [float(p) for p in (resp.get("candidate_probs") or [])]
        if len(probs) != n:
            raise RuntimeError(f"native scorer returned {len(probs)} probs for {n} candidates")
        total = sum(probs)
        return [p / total for p in probs] if total > 0 else probs

    def score(self, goal: str, candidates: list[dict[str, Any]]) -> tuple[int, float]:
        probs = self.score_all(goal, candidates)
        best_i = max(range(len(probs)), key=lambda i: probs[i])
        return best_i, float(probs[best_i])

    def __call__(self, goal: str, candidates: list[dict[str, Any]]) -> tuple[int, float]:
        return self.score(goal, candidates)

    def __del__(self) -> None:  # pragma: no cover - best effort
        try:
            self.close()
        except Exception:
            pass


def build_reflex_scorer(
    backend: str,
    *,
    checkpoint: str | Path,
    temperature: float = 1.25,
    native_model: str | Path = DEFAULT_NATIVE_RFLXQ8_MODEL,
    native_bin: str | Path = DEFAULT_NATIVE_RFLXQ8_BIN,
    native_threads: int = DEFAULT_NATIVE_RFLXQ8_THREADS,
    mps_factory: Callable[..., Any] | None = None,
    native_factory: Callable[..., Any] | None = None,
) -> tuple[Any, dict[str, Any]]:
    """Build the requested Reflex scorer; `native_rflxq8` falls back cleanly to `mps` on any load failure."""
    if backend not in REFLEX_BACKENDS:
        raise ValueError(f"unknown reflex backend: {backend!r}")
    mps_factory = mps_factory or (lambda: Qwen3BidirReflexScorer(checkpoint, temperature=temperature))
    native_factory = native_factory or (
        lambda: NativeRflxq8ReflexScorer(native_model, binary=native_bin, threads=native_threads)
    )
    info: dict[str, Any] = {"backend": backend, "backend_requested": backend, "fallback_reason": ""}
    if backend == BACKEND_NATIVE_RFLXQ8:
        try:
            return native_factory(), info
        except (FileNotFoundError, RuntimeError, TimeoutError, OSError, ImportError, ValueError) as exc:
            info["backend"] = BACKEND_MPS
            info["fallback_reason"] = sanitize_text(f"{type(exc).__name__}: {exc}", 160)
    return mps_factory(), info
