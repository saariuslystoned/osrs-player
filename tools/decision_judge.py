#!/usr/bin/env python3
"""Provider-agnostic Tier-1 Calibrated Decision Judge for OSRS fast-loop control.

Copyright 2026 FreeRuneScape Contributors
SPDX-License-Identifier: Apache-2.0

Supports three low-latency calibrated decision backends behind one uniform contract:
  1. ``openai_decisions``: OpenAI Decisions API (``POST /v1/decisions``, ``gpt-6-luna``)
     - Native ``predicate``, ``choice``, ``score`` primitives + optional cropped PNG image input.
  2. ``jev_hosted``: TypeSafe JEV (``POST https://api.typesafe.ai/v1/systemone``, ``jev-1.13.0``)
     - structured JSON ``noul``, ``choice``, ``score`` wire protocol (text/JSON only).
  3. ``kev_local``: Loopback TypeSafe Kev (``TYPESAFE_BASE_URL/v1/systemone``, ``kev-latest``)
     - Strictly restricted to loopback origins (127.0.0.1 / localhost / [::1]).

Hard OSRS safety invariants enforced by construction:
  - Deterministic legal-action pre-filter strips mechanically illegal candidates
    (e.g., Protect from Melee below Prayer 43, eating with 0 food, blind GE Confirm
    on stale/missing draft telemetry) BEFORE the judge runs.
  - Every ``choice`` question automatically includes an ``abstain`` option.
  - Confidence & high-stakes gate fails closed to ``escalate`` whenever unavailable,
    timed out, ``abstain``, or below threshold (default 0.80; 0.90 for high-stakes).
  - Never logs, prints, or returns credentials; rejects response bodies echoing a key.

Zero external dependencies (Python 3.12+ stdlib only).
"""

from __future__ import annotations

import argparse
import base64
import json
import math
import os
import re
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

OPENAI_DECISIONS_ENDPOINT = "https://api.openai.com/v1/decisions"
OPENAI_DECISIONS_MODEL = "gpt-6-luna"

TYPESAFE_HOSTED_ENDPOINT = "https://api.typesafe.ai/v1/systemone"
TYPESAFE_HOSTED_MODEL = "jev-1.13.0"
TYPESAFE_LOCAL_MODEL = "kev-latest"
TYPESAFE_KEYCHAIN_SERVICE = "typesafe-jev"

DEFAULT_CALIBRATION_LOG = Path.home() / "Developer/_machine-runs/osrs-pi-player/judge-calibration.jsonl"
ORACLE_CP1_BRIDGE = Path(__file__).resolve().parent / "osrs-judge-bridge"
ORACLE_CP1_MARKER = Path.home() / "Developer/_machine-runs/osrs-pi-player/judge-bridge.enabled"
ORACLE_BIN_CANDIDATES: Tuple[Path, ...] = (
    Path.home() / ".local/bin/osrs-judge",
)
ORACLE_CALLER_ID = "osrs-player"
DEFAULT_TIMEOUT_FAST_S = 1.5
DEFAULT_TIMEOUT_JEV_S = 4.5
DEFAULT_TIMEOUT_ORACLE_S = 6.0
MAX_JSON_BYTES = 1024 * 1024
MAX_IMAGE_BYTES = 512 * 1024
LOOPBACK_RE = re.compile(r"^https?://(?:localhost|127\.0\.0\.1|\[::1\])(?::[0-9]{1,5})?/?$")

DEFAULT_CONFIDENCE_THRESHOLD = 0.80
HIGH_STAKES_CONFIDENCE_THRESHOLD = 0.90

PRAYER_LEVEL_REQS: Mapping[str, int] = {
    "protect_magic": 37,
    "toggle_protect_magic": 37,
    "protect_missiles": 40,
    "toggle_protect_missiles": 40,
    "protect_melee": 43,
    "toggle_protect_melee": 43,
    "eagle_eye": 44,
    "mystic_might": 45,
    "chivalry": 60,
    "piety": 70,
    "rigour": 74,
    "augury": 77,
}

HIGH_STAKES_ACTIONS = frozenset(
    {
        "confirm_offer",
        "confirm_ge_offer",
        "abort_and_bump_5pct",
        "abort_offer",
        "drop_item",
        "high_alch",
        "emergency_teleport",
    }
)


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Fail closed on HTTP redirects so bearer tokens are never forwarded."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        raise urllib.error.HTTPError(req.full_url, code, f"Redirect blocked ({code})", headers, fp)


_OPENER = urllib.request.build_opener(_NoRedirectHandler)


def _is_prob(value: Any) -> bool:
    return isinstance(value, (int, float)) and math.isfinite(float(value)) and 0.0 <= float(value) <= 1.0


def _read_macos_keychain(service: str = TYPESAFE_KEYCHAIN_SERVICE) -> Optional[str]:
    if sys.platform != "darwin":
        return None
    try:
        proc = subprocess.run(
            ["/usr/bin/security", "find-generic-password", "-s", service, "-w"],
            capture_output=True,
            text=True,
            timeout=2.5,
            check=False,
        )
        if proc.returncode == 0:
            val = proc.stdout.strip()
            return val or None
    except (OSError, subprocess.SubprocessError):
        pass
    return None


@dataclass(frozen=True)
class JudgeRoute:
    """Resolved judge backend route (never serialize api_key)."""

    provider: str  # "oracle_decide" | "openai_decisions" | "jev_hosted" | "kev_local" | "none"
    endpoint: Optional[str] = None
    model: Optional[str] = None
    timeout_s: float = DEFAULT_TIMEOUT_FAST_S
    key_source: Optional[str] = None
    reason: Optional[str] = None
    supports_vision: bool = False
    oracle_bin: Optional[str] = None
    oracle_status: Optional[Dict[str, Any]] = None
    _api_key: Optional[str] = field(default=None, repr=False, compare=False)

    def public_info(self) -> Dict[str, Any]:
        return {
            "ready": self.provider != "none",
            "provider": self.provider,
            "model": self.model,
            "timeout_s": self.timeout_s,
            "supports_vision": self.supports_vision,
            "key_source": self.key_source,
            **({"oracle_bin": self.oracle_bin} if self.oracle_bin else {}),
            **({"oracle_status": self.oracle_status} if self.oracle_status else {}),
            **({"reason": self.reason} if self.reason else {}),
        }


def find_oracle_bins(env: Optional[Mapping[str, str]] = None) -> List[Path]:
    """Return ordered candidate `bin/oracle` / remote-judge bridge executables supporting `decide`."""
    e = env if env is not None else os.environ
    if e.get("OSRS_ORACLE_DISABLED") == "1":
        return []
    explicit = (e.get("OSRS_ORACLE_BIN") or e.get("ORACLE_BIN") or "").strip()
    if explicit:
        p = Path(explicit).expanduser()
        return [p] if p.is_file() else []
    bins: List[Path] = []
    for cand in ORACLE_BIN_CANDIDATES:
        if cand.is_file() and (cand.parent.parent / "src" / "decide.mjs").is_file():
            bins.append(cand)
    cp1_enabled = (e.get("OSRS_ORACLE_CP1") == "1") or (env is None and ORACLE_CP1_MARKER.is_file())
    if cp1_enabled and ORACLE_CP1_BRIDGE.is_file():
        bins.append(ORACLE_CP1_BRIDGE)
    return bins


def find_oracle_bin(env: Optional[Mapping[str, str]] = None) -> Optional[Path]:
    """Locate primary `bin/oracle` supporting `decide`."""
    bins = find_oracle_bins(env)
    return bins[0] if bins else None


def probe_oracle_status(oracle_bin: Path, *, timeout_s: float = 5.0) -> Optional[Dict[str, Any]]:
    """Run offline `oracle decide --status --json` (non-secret readiness check, zero network)."""
    try:
        proc = subprocess.run(
            [str(oracle_bin), "decide", "--status", "--json"],
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
        )
        if proc.returncode != 0 or not proc.stdout.strip():
            return None
        data = json.loads(proc.stdout.strip().splitlines()[-1])
        return data if isinstance(data, dict) else None
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def resolve_route(
    preferred: str = "auto",
    *,
    require_vision: bool = False,
    env: Optional[Mapping[str, str]] = None,
    allow_keychain: bool = False,
    timeout_s: Optional[float] = None,
    oracle_status_fn: Optional[Callable[[Path], Optional[Dict[str, Any]]]] = None,
) -> JudgeRoute:
    """Resolve a decision backend without touching the network or logging secrets."""
    e = env if env is not None else os.environ
    pref = (preferred or "auto").strip().lower()

    if e.get("OSRS_JUDGE_DISABLED") == "1":
        return JudgeRoute(provider="none", reason="disabled")

    def _oracle_route() -> Optional[JudgeRoute]:
        for obin in find_oracle_bins(env):
            st = (oracle_status_fn or probe_oracle_status)(obin)
            if not isinstance(st, Mapping) or not st.get("ok"):
                continue
            if not (st.get("openai_ready") or st.get("jev_ready")):
                continue
            model = str(st.get("default_model") if st.get("openai_ready") else st.get("fallback_model") or OPENAI_DECISIONS_MODEL)
            key_src = "osrs-judge-bridge" if obin.name == "osrs-judge-bridge" else "oracle-broker"
            return JudgeRoute(
                provider="oracle_decide",
                endpoint=str(obin),
                model=model,
                timeout_s=timeout_s or DEFAULT_TIMEOUT_ORACLE_S,
                key_source=key_src,
                supports_vision=False,
                oracle_bin=str(obin),
                oracle_status={
                    "openai_ready": bool(st.get("openai_ready")),
                    "jev_ready": bool(st.get("jev_ready")),
                    "default_model": st.get("default_model"),
                    "fallback_model": st.get("fallback_model"),
                },
            )
        return None

    def _kev_route() -> Optional[JudgeRoute]:
        base = (e.get("TYPESAFE_BASE_URL") or "").strip()
        if not base:
            return None
        if not LOOPBACK_RE.match(base):
            return JudgeRoute(provider="none", reason="non_loopback_typesafe_base_url")
        origin = base.rstrip("/")
        return JudgeRoute(
            provider="kev_local",
            endpoint=f"{origin}/v1/systemone",
            model=(e.get("KEV_MODEL") or TYPESAFE_LOCAL_MODEL).strip(),
            timeout_s=timeout_s or DEFAULT_TIMEOUT_FAST_S,
            key_source="loopback",
            supports_vision=False,
        )

    def _openai_route() -> Optional[JudgeRoute]:
        key = (e.get("OPENAI_API_KEY") or "").strip()
        if not key:
            return None
        return JudgeRoute(
            provider="openai_decisions",
            endpoint=(e.get("OPENAI_DECISIONS_URL") or OPENAI_DECISIONS_ENDPOINT).strip(),
            model=(e.get("OPENAI_DECISIONS_MODEL") or OPENAI_DECISIONS_MODEL).strip(),
            timeout_s=timeout_s or DEFAULT_TIMEOUT_FAST_S,
            key_source="env",
            supports_vision=True,
            _api_key=key,
        )

    def _jev_route() -> Optional[JudgeRoute]:
        key = (e.get("TYPESAFE_API_KEY") or "").strip()
        src = "env"
        if not key and allow_keychain:
            key = _read_macos_keychain(e.get("JEV_KEYCHAIN_SERVICE") or TYPESAFE_KEYCHAIN_SERVICE) or ""
            src = "keychain"
        if not key:
            return None
        return JudgeRoute(
            provider="jev_hosted",
            endpoint=TYPESAFE_HOSTED_ENDPOINT,
            model=(e.get("JEV_MODEL") or TYPESAFE_HOSTED_MODEL).strip(),
            timeout_s=timeout_s or DEFAULT_TIMEOUT_JEV_S,
            key_source=src,
            supports_vision=False,
            _api_key=key,
        )

    if pref in ("oracle", "oracle_decide"):
        if require_vision:
            return JudgeRoute(provider="none", reason="vision_unsupported_by_oracle_decide")
        r = _oracle_route()
        return r if r is not None else JudgeRoute(provider="none", reason="oracle_decide_unavailable")
    if pref in ("kev", "kev_local"):
        r = _kev_route()
        return r if r is not None else JudgeRoute(provider="none", reason="kev_not_configured")
    if pref in ("openai", "openai_decisions", "luna"):
        r = _openai_route()
        return r if r is not None else JudgeRoute(provider="none", reason="openai_key_unavailable")
    if pref in ("jev", "jev_hosted", "typesafe"):
        if require_vision:
            return JudgeRoute(provider="none", reason="vision_unsupported_by_jev")
        r = _jev_route()
        return r if r is not None else JudgeRoute(provider="none", reason="jev_key_unavailable")

    if require_vision:
        r = _openai_route()
        return r if r is not None else JudgeRoute(provider="none", reason="vision_requires_openai_decisions")

    # Auto text priority: loopback kev -> oracle_decide broker -> direct env openai -> direct jev
    for fn in (_kev_route, _oracle_route, _openai_route, _jev_route):
        r = fn()
        if r is not None and r.provider != "none":
            return r
    return JudgeRoute(provider="none", reason="no_judge_credentials_configured")


def _finite_number(value: Any) -> Optional[float]:
    """Return a finite float, or None for bools, non-numbers, NaN, and infinities."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    if not math.isfinite(number):
        return None
    return number


def _food_quantity(state: Mapping[str, Any], player: Mapping[str, Any]) -> Optional[float]:
    """Known food count. None means the snapshot did not say; 0 means none or unreadable."""
    if isinstance(player, Mapping) and "food_qty" in player:
        number = _finite_number(player.get("food_qty"))
        return number if number is not None and number > 0 else 0
    inventory = state.get("inventory_food")
    if not isinstance(inventory, Sequence) or isinstance(inventory, (str, bytes)):
        return None
    total = 0.0
    for item in inventory:
        if not isinstance(item, Mapping):
            continue
        if "qty" not in item or item.get("qty") is None:
            total += 1
            continue
        number = _finite_number(item.get("qty"))
        if number is None or number < 0:
            return 0
        total += number
    return total


def _stale_rpc_reason(state: Mapping[str, Any]) -> Optional[str]:
    if "rpc_stale_ms" in state:
        raw = state.get("rpc_stale_ms")
    elif "stale_ms" in state:
        raw = state.get("stale_ms")
    else:
        return None
    if raw is None:
        return None
    number = _finite_number(raw)
    if number is None or number < 0:
        return "stale_rpc_invalidms"
    if number > 2000:
        return f"stale_rpc_{int(number)}ms"
    return None


def _invalid_positive(setup: Mapping[str, Any], key: str) -> bool:
    if key not in setup:
        return False
    number = _finite_number(setup.get(key))
    return number is None or number <= 0


def filter_legal_candidates(
    state: Mapping[str, Any],
    criteria: Mapping[str, str],
    *,
    abstain_desc: str = "State is ambiguous, stale, or unsafe; escalate to frontier planner.",
) -> Tuple[Dict[str, str], Dict[str, str]]:
    """Strip mechanically illegal OSRS actions BEFORE calling any judge."""
    player = state.get("player") if isinstance(state.get("player"), Mapping) else {}
    prayer_level = player.get("prayer_level")
    if prayer_level is None and isinstance(state.get("skills"), Mapping):
        p_skill = state["skills"].get("Prayer")
        if isinstance(p_skill, Mapping):
            prayer_level = p_skill.get("level")
    prayer_level_invalid = prayer_level is not None and _finite_number(prayer_level) is None
    if not prayer_level_invalid:
        prayer_level = _finite_number(prayer_level)
    prayer_points = player.get("prayer")
    prayer_points_invalid = prayer_points is not None and _finite_number(prayer_points) is None
    if not prayer_points_invalid:
        prayer_points = _finite_number(prayer_points)

    food_qty = _food_quantity(state, player)
    stale_reason = _stale_rpc_reason(state)
    ge = state.get("ge") if isinstance(state.get("ge"), Mapping) else {}
    budget_cap = state.get("budget_cap")

    legal: Dict[str, str] = {}
    stripped: Dict[str, str] = {}

    for label, desc in criteria.items():
        low = label.lower()
        if low in PRAYER_LEVEL_REQS:
            req_lv = PRAYER_LEVEL_REQS[low]
            if prayer_level_invalid:
                stripped[label] = f"requires_prayer_level_{req_lv}_have_invalid"
                continue
            if prayer_level is not None and prayer_level < req_lv:
                stripped[label] = f"requires_prayer_level_{req_lv}_have_{int(prayer_level)}"
                continue
            if prayer_points_invalid or (prayer_points is not None and prayer_points <= 0):
                stripped[label] = "prayer_points_depleted" if not prayer_points_invalid else "invalid_prayer_points"
                continue

        if (low == "eat_food" or low.startswith("eat_")) and food_qty is not None and food_qty <= 0:
            stripped[label] = "no_food_in_inventory"
            continue

        if low in ("confirm_offer", "confirm_ge_offer"):
            if stale_reason is not None:
                stripped[label] = stale_reason
                continue
            if "setup" in ge and not isinstance(ge.get("setup"), Mapping):
                stripped[label] = "missing_ge_draft_setup"
                continue
            setup = ge.get("setup") if isinstance(ge.get("setup"), Mapping) else {}
            if setup:
                if setup.get("draft_unverified") is True:
                    stripped[label] = "ge_draft_unverified"
                    continue
                if _invalid_positive(setup, "selected_item_id"):
                    stripped[label] = "invalid_ge_selected_item_id"
                    continue
                if _invalid_positive(setup, "offer_qty"):
                    stripped[label] = "invalid_ge_offer_qty"
                    continue
                if _invalid_positive(setup, "offer_price"):
                    stripped[label] = "invalid_ge_offer_price"
                    continue
            if setup and budget_cap is not None:
                cap = _finite_number(budget_cap)
                if cap is None:
                    stripped[label] = "invalid_budget_cap"
                    continue
                total_cost = setup.get("total_cost")
                if total_cost is None:
                    price = _finite_number(setup.get("offer_price"))
                    qty = _finite_number(setup.get("offer_qty"))
                    if price is not None and qty is not None:
                        total_cost = price * qty
                if total_cost is not None:
                    total = _finite_number(total_cost)
                    if total is None:
                        stripped[label] = "invalid_budget_cap"
                        continue
                    if total > cap:
                        stripped[label] = f"offer_cost_{int(total)}_exceeds_cap_{int(cap)}"
                        continue

        if low in ("cancel_and_retry", "abort_offer", "drop_item", "alch_item", "drop_and_retry"):
            if stale_reason is not None:
                stripped[label] = stale_reason
                continue

        legal[label] = desc

    if "abstain" not in legal:
        legal["abstain"] = abstain_desc

    return legal, stripped


_NON_EXECUTABLE_ACTIONS = frozenset({"", "abstain", "escalate", "none", "null"})


def make_fail_closed_gate(
    reason: str,
    *,
    raw_choice: Optional[str] = None,
    confidence: Optional[float] = None,
    threshold: Optional[float] = None,
) -> Dict[str, Any]:
    """Build a fail-closed gate verdict that never authorizes execution or blind Cancel+retry."""
    gate: Dict[str, Any] = {
        "gated_action": "escalate",
        "should_execute": False,
        "escalate": True,
        "allow_blind_retry": False,
        "fail_closed": True,
        "reason": reason,
    }
    if raw_choice is not None:
        gate["raw_choice"] = raw_choice
    if confidence is not None and _is_prob(confidence):
        gate["confidence"] = round(float(confidence), 4)
    if threshold is not None:
        gate["threshold"] = float(threshold)
    return gate


def apply_confidence_gate(
    choice_answer: Mapping[str, Any],
    *,
    confidence_threshold: Optional[float] = None,
    high_stakes: bool = False,
    deterministic_guard_ok: bool = True,
) -> Dict[str, Any]:
    """Apply fail-closed confidence & safety gating to a judge choice answer."""
    raw_choice = str(choice_answer.get("choice") or "abstain").strip()
    raw_conf = choice_answer.get("confidence", 0.0)
    is_high_stakes = high_stakes or (raw_choice.lower() in HIGH_STAKES_ACTIONS)
    threshold = (
        float(confidence_threshold)
        if confidence_threshold is not None
        else (HIGH_STAKES_CONFIDENCE_THRESHOLD if is_high_stakes else DEFAULT_CONFIDENCE_THRESHOLD)
    )

    if not _is_prob(raw_conf):
        return make_fail_closed_gate(
            "invalid_confidence",
            raw_choice=raw_choice,
            threshold=threshold,
        )
    confidence = float(raw_conf)

    if raw_choice.lower() in _NON_EXECUTABLE_ACTIONS:
        return make_fail_closed_gate(
            "judge_abstained",
            raw_choice=raw_choice,
            confidence=confidence,
            threshold=threshold,
        )

    if is_high_stakes and not deterministic_guard_ok:
        return make_fail_closed_gate(
            "deterministic_guard_failed",
            raw_choice=raw_choice,
            confidence=confidence,
            threshold=threshold,
        )

    if confidence < threshold:
        return make_fail_closed_gate(
            f"low_confidence_{confidence:.2f}_below_{threshold:.2f}",
            raw_choice=raw_choice,
            confidence=confidence,
            threshold=threshold,
        )

    return {
        "gated_action": raw_choice,
        "should_execute": True,
        "escalate": False,
        "allow_blind_retry": False,
        "fail_closed": True,
        "reason": "passed_confidence_gate",
        "raw_choice": raw_choice,
        "confidence": round(confidence, 4),
        "threshold": threshold,
    }


def apply_boolean_gate(
    bool_answer: Mapping[str, Any],
    *,
    confidence_threshold: Optional[float] = None,
    high_stakes: bool = False,
    deterministic_guard_ok: bool = True,
    action_if_true: str = "proceed",
) -> Dict[str, Any]:
    """Apply fail-closed gating to a boolean-only judge answer."""
    prob_true = bool_answer.get("probabilityTrue")
    threshold = (
        float(confidence_threshold)
        if confidence_threshold is not None
        else (HIGH_STAKES_CONFIDENCE_THRESHOLD if high_stakes else DEFAULT_CONFIDENCE_THRESHOLD)
    )
    if not _is_prob(prob_true):
        return make_fail_closed_gate("invalid_boolean_probability", threshold=threshold)
    p = float(prob_true)
    if high_stakes and not deterministic_guard_ok:
        return make_fail_closed_gate("deterministic_guard_failed", confidence=p, threshold=threshold)
    if p < threshold:
        return make_fail_closed_gate(
            f"boolean_below_threshold_{p:.2f}_below_{threshold:.2f}",
            confidence=p,
            threshold=threshold,
        )
    return {
        "gated_action": action_if_true,
        "should_execute": True,
        "escalate": False,
        "allow_blind_retry": False,
        "fail_closed": True,
        "reason": "passed_boolean_gate",
        "confidence": round(p, 4),
        "threshold": threshold,
    }


def is_execution_authorized(
    eval_out: Optional[Mapping[str, Any]],
    *,
    allowed_actions: Optional[Sequence[str]] = None,
) -> Tuple[bool, str]:
    """Strict fail-closed predicate: returns (True, gated_action) ONLY when execution is verified."""
    if not isinstance(eval_out, Mapping):
        return False, "missing_eval_output"
    if eval_out.get("status") != "ok":
        return False, str(eval_out.get("reason") or "judge_status_not_ok")
    gate = eval_out.get("gate")
    if not isinstance(gate, Mapping):
        return False, "missing_gate"
    if gate.get("should_execute") is not True or gate.get("escalate") is not False:
        return False, str(gate.get("reason") or "gate_blocked_execution")
    action = str(gate.get("gated_action") or "").strip()
    if action.lower() in _NON_EXECUTABLE_ACTIONS:
        return False, f"non_executable_action:{action or 'empty'}"
    if allowed_actions is not None and action not in set(allowed_actions):
        return False, f"action_not_in_allowlist:{action}"
    return True, action


def require_verified_gate(
    eval_out: Optional[Mapping[str, Any]],
    *,
    allowed_actions: Optional[Sequence[str]] = None,
) -> Dict[str, Any]:
    """Normalize any judge evaluation into an explicit fail-closed execution verdict."""
    ok, detail = is_execution_authorized(eval_out, allowed_actions=allowed_actions)
    if ok:
        gate = dict(eval_out["gate"])  # type: ignore[index]
        gate.setdefault("allow_blind_retry", False)
        gate.setdefault("fail_closed", True)
        return gate
    return make_fail_closed_gate(detail)


def readiness_probe(
    *,
    provider: str = "auto",
    require_vision: bool = False,
    env: Optional[Mapping[str, str]] = None,
    allow_keychain: bool = False,
    timeout_s: Optional[float] = None,
    oracle_status_fn: Optional[Callable[[Path], Optional[Dict[str, Any]]]] = None,
) -> Dict[str, Any]:
    """Secret-free readiness probe for judge routing (never logs or returns credential values)."""
    route = resolve_route(
        provider,
        require_vision=require_vision,
        env=env,
        allow_keychain=allow_keychain,
        timeout_s=timeout_s,
        oracle_status_fn=oracle_status_fn,
    )
    info = route.public_info()
    info["ready"] = route.provider != "none" and bool(route.endpoint)
    info["fail_closed_default"] = True
    return info


def _encode_image_data_url(image_path: Path) -> str:
    raw = image_path.read_bytes()
    if len(raw) > MAX_IMAGE_BYTES:
        raise ValueError(f"Cropped image exceeds {MAX_IMAGE_BYTES} bytes ({len(raw)} bytes); crop tighter first.")
    b64 = base64.b64encode(raw).decode("ascii")
    suffix = image_path.suffix.lower()
    mime = "image/jpeg" if suffix in (".jpg", ".jpeg") else "image/png"
    return f"data:{mime};base64,{b64}"


def build_openai_decisions_payload(
    state: Any,
    questions: Mapping[str, Mapping[str, Any]],
    *,
    model: str = OPENAI_DECISIONS_MODEL,
    image_data_url: Optional[str] = None,
) -> Dict[str, Any]:
    """Translate uniform judge questions to OpenAI ``POST /v1/decisions`` schema."""
    if image_data_url:
        input_field: Any = [
            {
                "role": "user",
                "content": [
                    {"type": "input_text", "text": json.dumps(state, separators=(",", ":"), ensure_ascii=False)},
                    {"type": "input_image", "image_url": image_data_url},
                ],
            }
        ]
    else:
        input_field = json.dumps(state, separators=(",", ":"), ensure_ascii=False) if not isinstance(state, str) else state

    q_list: List[Dict[str, Any]] = []
    for qid, q in questions.items():
        qtype = q["type"]
        if qtype == "boolean":
            entry: Dict[str, Any] = {
                "name": qid,
                "type": "predicate",
                "instructions": q.get("instructions") or f"Evaluate whether {qid} is true.",
            }
        elif qtype == "choice":
            crit = q["criteria"]
            entry = {
                "name": qid,
                "type": "choice",
                "instructions": q.get("instructions") or f"Select one choice for {qid}.",
                "choices": [{"value": k, "description": v} for k, v in crit.items()],
            }
        elif qtype == "score":
            levels = q["criteria"]
            entry = {
                "name": qid,
                "type": "score",
                "instructions": q.get("instructions") or f"Score {qid} on the provided rubric.",
                "levels": [{"level": i, "description": desc} for i, desc in enumerate(levels)],
            }
        else:
            raise ValueError(f"Unsupported question type: {qtype}")
        q_list.append(entry)

    return {"model": model, "input": input_field, "questions": q_list}


def parse_openai_decisions_response(
    parsed: Mapping[str, Any],
    questions: Mapping[str, Mapping[str, Any]],
) -> Optional[Dict[str, Any]]:
    """Parse OpenAI ``/v1/decisions`` response into the uniform answer contract."""
    raw_answers = parsed.get("answers")
    if isinstance(raw_answers, list):
        by_name = {a.get("name"): a for a in raw_answers if isinstance(a, Mapping) and a.get("name")}
    elif isinstance(raw_answers, Mapping):
        by_name = dict(raw_answers)
    else:
        return None

    answers: Dict[str, Any] = {}
    for qid, q in questions.items():
        a = by_name.get(qid)
        if not isinstance(a, Mapping):
            return None
        qtype = q["type"]
        if qtype == "boolean":
            p = a.get("probability", a.get("probability_true", a.get("probabilityTrue")))
            if not _is_prob(p):
                return None
            answers[qid] = {"type": "boolean", "probabilityTrue": float(p)}
        elif qtype == "choice":
            labels = list(q["criteria"].keys())
            choice = a.get("choice", a.get("value"))
            probs = a.get("probabilities")
            if isinstance(probs, list):
                probs = {item.get("value"): item.get("probability") for item in probs if isinstance(item, Mapping)}
            if choice not in labels or not isinstance(probs, Mapping):
                return None
            if any(not _is_prob(probs.get(lbl)) for lbl in labels):
                return None
            norm_probs = {lbl: float(probs[lbl]) for lbl in labels}
            conf = a.get("confidence")
            if not _is_prob(conf):
                top2 = sorted(norm_probs.values(), reverse=True)
                conf = max(0.0, min(1.0, top2[0] - (top2[1] if len(top2) > 1 else 0.0))) if top2 else 0.0
            answers[qid] = {
                "type": "choice",
                "choice": choice,
                "confidence": float(conf),
                "probabilities": norm_probs,
            }
        elif qtype == "score":
            levels = q["criteria"]
            score_val = a.get("score")
            if not isinstance(score_val, (int, float)) or not (0.0 <= float(score_val) <= len(levels) - 1):
                return None
            raw_probs = a.get("probabilities")
            if isinstance(raw_probs, Mapping):
                prob_list = [float(raw_probs.get(str(i), 0.0)) for i in range(len(levels))]
            elif isinstance(raw_probs, list) and len(raw_probs) == len(levels):
                prob_list = [float(x) for x in raw_probs]
            else:
                prob_list = []
            conf = float(a.get("confidence", max(prob_list) if prob_list else 0.5))
            answers[qid] = {
                "type": "score",
                "score": float(score_val),
                "confidence": conf,
                "probabilities": prob_list,
            }
    usage_raw = parsed.get("usage") if isinstance(parsed.get("usage"), Mapping) else {}
    usage = {
        "inputTokens": int(usage_raw.get("input_tokens", usage_raw.get("inputTokens", 0))),
        "outputTokens": int(usage_raw.get("output_tokens", usage_raw.get("outputTokens", 0))),
    }
    return {"model": parsed.get("model", OPENAI_DECISIONS_MODEL), "answers": answers, "usage": usage}


def build_typesafe_jev_payload(
    state: Any,
    questions: Mapping[str, Mapping[str, Any]],
    *,
    model: str = TYPESAFE_HOSTED_MODEL,
) -> Dict[str, Any]:
    """Translate uniform questions to TypeSafe ``/v1/systemone`` wire schema."""
    wire_q: Dict[str, Any] = {}
    for qid, q in questions.items():
        if q["type"] == "boolean":
            wire_q[qid] = {**q, "type": "noul"}
        else:
            wire_q[qid] = dict(q)
    return {"state": state, "questions": wire_q, "model": model}


def parse_typesafe_jev_response(
    parsed: Mapping[str, Any],
    questions: Mapping[str, Mapping[str, Any]],
) -> Optional[Dict[str, Any]]:
    """Parse TypeSafe ``/v1/systemone`` response into the uniform answer contract."""
    raw_answers = parsed.get("answers")
    if not isinstance(raw_answers, Mapping) or len(raw_answers) != len(questions):
        return None
    answers: Dict[str, Any] = {}
    for qid, q in questions.items():
        a = raw_answers.get(qid)
        if not isinstance(a, Mapping):
            return None
        if q["type"] == "boolean":
            if a.get("type") != "noul" or not _is_prob(a.get("noul")):
                return None
            answers[qid] = {"type": "boolean", "probabilityTrue": float(a["noul"])}
            continue
        if a.get("type") != q["type"] or not isinstance(a.get("probabilities"), Mapping):
            return None
        probs = a["probabilities"]
        if q["type"] == "choice":
            labels = list(q["criteria"].keys())
            if a.get("choice") not in labels or any(not _is_prob(probs.get(l)) for l in labels):
                return None
            answers[qid] = {
                "type": "choice",
                "choice": a["choice"],
                "confidence": float(a.get("confidence", probs[a["choice"]])),
                "probabilities": {l: float(probs[l]) for l in labels},
            }
        else:
            labels = [str(i) for i in range(len(q["criteria"]))]
            if any(not _is_prob(probs.get(l)) for l in labels):
                return None
            score_val = a.get("score")
            if not isinstance(score_val, (int, float)) or not (0.0 <= float(score_val) <= len(labels) - 1):
                return None
            answers[qid] = {
                "type": "score",
                "score": float(score_val),
                "confidence": float(a.get("confidence", max(float(probs[l]) for l in labels))),
                "probabilities": [float(probs[l]) for l in labels],
            }
    usage_raw = parsed.get("usage") if isinstance(parsed.get("usage"), Mapping) else {}
    usage = {
        "inputTokens": int(usage_raw.get("input_tokens", 0)),
        "outputTokens": int(usage_raw.get("output_tokens", 0)),
    }
    return {"model": parsed.get("model", TYPESAFE_HOSTED_MODEL), "answers": answers, "usage": usage}


def build_osrs_template(template_name: str, state: Mapping[str, Any]) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """Build explicit-rubric, legal-filtered questions for a named OSRS decision class."""
    templates: Dict[str, Callable[[Mapping[str, Any]], Dict[str, Any]]] = {
        "verify_post_action": lambda s: {
            "action_succeeded": {
                "type": "boolean",
                "instructions": (
                    "True ONLY if the after_rpc state proves the intended goal transition occurred "
                    "(e.g., prompt opened, offer filled/staged, menu/interface changed as expected). "
                    "False if state is unchanged, stale, or mismatched."
                ),
            },
            "next_action": {
                "type": "choice",
                "instructions": "Choose the single safest immediate next action after inspecting before/after RPC delta.",
                "criteria": {
                    "continue_plan": "Intended state transition verified in after_rpc; proceed to next step.",
                    "retry_exact_box": "Click did not change state (unchanged tick/UI) and verified RPC box is still valid; retry once.",
                    "reobserve_state": "UI mode changed unexpectedly or box missing; re-read fresh RPC before clicking.",
                    "abstain": "Contradictory, stale (>2000ms), or ambiguous state; escalate to frontier planner.",
                },
            },
        },
        "stuck_loop_triage": lambda s: {
            "stuck_severity": {
                "type": "score",
                "instructions": "Rate stuck-loop severity from 0 (steady progress) to 3 (hard stall requiring strategy switch).",
                "criteria": [
                    "Normal progress with advancing ticks/states",
                    "Minor single transient miss",
                    "Repeated identical failure (>=2 times) needing alternate RPC control",
                    "Hard stall or contradictory UI requiring frontier escalation",
                ],
            },
            "recovery_action": {
                "type": "choice",
                "instructions": "Select recovery strategy based on recent history and available RPC controls.",
                "criteria": {
                    "use_direct_rpc_box": "An explicit RPC widget box exists that bypasses the failing menu/click path.",
                    "reposition_camera_or_tile": "Target is occluded/offscreen/unreachable; adjust approach once.",
                    "retry_once": "Single transient miss with fresh valid geometry; retry once.",
                    "abstain": "Repeated failure (>=2 misses) without an alternate RPC control; escalate to frontier.",
                },
            },
        },
        "ge_search_disambiguate": lambda s: {
            "select_search_row": {
                "type": "choice",
                "instructions": (
                    "Pick the exact GE search result row matching the goal item name, variant (trimmed/gilded/noted/charges), "
                    "and item_id if specified. Never pick a trimmed/gilded/top/bottom mismatch."
                ),
                "criteria": {
                    **{
                        f"row_{row.get('idx', i)}": f"{row.get('name', '?')} (id={row.get('item_id', '?')})"
                        for i, row in enumerate(s.get("visible_rows") or [])
                        if isinstance(row, Mapping)
                    },
                    "abstain": "Exact target item is absent from visible_rows or truncated; scroll/re-type or escalate.",
                },
            },
        },
        "ge_reprice_or_limit": lambda s: {
            "slot_action": {
                "type": "choice",
                "instructions": (
                    "Diagnose why a GE buy offer is not filled. Explicit rules: "
                    "(1) if ge_bought_last_4h >= ge_4h_limit -> buy_limit_4h_hit; "
                    "(2) if state == BOUGHT -> collect_to_bank; "
                    "(3) if elapsed_seconds >= 60 and qty_sold == 0 and offer_price < insta_buy_price -> abort_and_bump_5pct; "
                    "(4) if elapsed_seconds < 60 or actively filling -> wait_longer."
                ),
                "criteria": {
                    "collect_to_bank": "Offer is BOUGHT; collect items to bank.",
                    "wait_longer": "Placed <60s ago or actively filling; wait.",
                    "abort_and_bump_5pct": "Stalled >=60s with 0 fills below insta-buy and under 4h buy limit; abort and bump +5%.",
                    "buy_limit_4h_hit": "Bought quantity reached 4h GE buy limit; cannot fill until window resets.",
                    "abstain": "Missing price/limit/elapsed evidence; escalate.",
                },
            },
        },
        "dialogue_select": lambda s: {
            "dialogue_choice": {
                "type": "choice",
                "instructions": "Select the dialogue option that advances the stated quest/NPC goal. If none match, choose abstain.",
                "criteria": {
                    **{
                        f"opt_{opt.get('key', i + 1)}": f"{opt.get('key', i + 1)}. {opt.get('text', '')}"
                        for i, opt in enumerate((s.get("dialogue") or {}).get("options") or [])
                        if isinstance(opt, Mapping)
                    },
                    "abstain": "None of the options advance the stated goal or dialogue context is unclear.",
                },
            },
        },
        "door_obstacle_triage": lambda s: {
            "door_action": {
                "type": "choice",
                "instructions": "Decide how to resolve stopped movement using recent_chat and nearby_objects.",
                "criteria": {
                    "open_closed_door": "Closed door with action 'Open' within 2 tiles and no locked/key chat message.",
                    "reroute_around_locked_door": "Recent chat says door is locked or requires a key/quest item; reroute or fetch key.",
                    "wait_for_walk": "Player is still moving toward destination; wait.",
                    "abstain": "Cause of stall unclear; escalate to frontier.",
                },
            },
        },
        "bank_withdraw_triage": lambda s: {
            "bank_action": {
                "type": "choice",
                "instructions": "Choose the immediate next action to withdraw the goal item from the open bank.",
                "criteria": {
                    "click_item_directly": "Target item is present in visible_items and inventory has free slots.",
                    "use_bank_search": "Bank is open and inventory has space, but target item is not in visible_items.",
                    "deposit_inventory_first": "Inventory is full (28/28); deposit inventory before withdrawing.",
                    "abstain": "Bank closed, item unowned, or ambiguous state; escalate.",
                },
            },
        },
        "random_event_triage": lambda s: {
            "random_event_action": {
                "type": "choice",
                "instructions": "Handle a newly spawned random-event NPC while maximizing EHP.",
                "criteria": {
                    "engage_high_value_event": "High-value XP lamp/book event (Genie or Dunce/Surprise Exam) and safe HP; Talk-to to claim XP.",
                    "dismiss_random_event": "Low-value non-hostile random event (Frog, Beekeeper, Sandwich Lady, etc.); Dismiss or ignore.",
                    "flee_combat": "Hostile combat threat present; ignore event and survive.",
                    "abstain": "Unclear NPC identity or danger; escalate.",
                },
            },
        },
        "widget_visual_check": lambda s: {
            "visual_state_matches": {
                "type": "boolean",
                "instructions": "True ONLY if the attached cropped RuneLite UI image clearly confirms the expected control/state is visible.",
            },
            "visual_action": {
                "type": "choice",
                "instructions": "Classify the visible UI state in the cropped RuneLite widget image.",
                "criteria": {
                    "proceed_expected_control": "Expected button, shop stock, anvil item, or welcome screen is clearly visible and ready.",
                    "close_blocking_modal": "An unexpected modal/popup/scroll is blocking the target interface; close it first.",
                    "abstain": "Image is unclear, cropped wrong, or does not match expected interface; escalate to frontier.",
                },
            },
        },
    }

    if template_name not in templates:
        raise ValueError(f"Unknown OSRS template '{template_name}'. Choose from: {', '.join(sorted(templates))}")

    raw_questions = templates[template_name](state)
    filtered_questions: Dict[str, Any] = {}
    stripped_all: Dict[str, Dict[str, str]] = {}
    for qid, q in raw_questions.items():
        if q["type"] == "choice":
            legal_crit, stripped = filter_legal_candidates(state, q["criteria"])
            filtered_questions[qid] = {**q, "criteria": legal_crit}
            if stripped:
                stripped_all[qid] = stripped
        else:
            filtered_questions[qid] = q
    return filtered_questions, stripped_all


def log_calibration_record(log_path: Path, record: Mapping[str, Any]) -> None:
    """Append one sanitized calibration telemetry record to 0600 JSONL."""
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with log_path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, separators=(",", ":"), ensure_ascii=False) + "\n")
    try:
        os.chmod(log_path, 0o600)
    except OSError:
        pass


def compute_calibration_metrics(records: Sequence[Mapping[str, Any]]) -> Dict[str, Any]:
    """Compute accuracy, Brier score, 5-bin ECE, and thresholded coverage from labeled records."""
    labeled = [r for r in records if isinstance(r.get("verified_correct"), bool) and _is_prob(r.get("prob_pred"))]
    n = len(labeled)
    if n == 0:
        return {"n_labeled": 0, "accuracy": None, "brier_score": None, "ece": None, "thresholds": {}}

    acc = sum(1 for r in labeled if r["verified_correct"]) / n
    brier = sum((float(r["prob_pred"]) - (1.0 if r["verified_correct"] else 0.0)) ** 2 for r in labeled) / n
    bins: List[List[Mapping[str, Any]]] = [[] for _ in range(5)]
    for r in labeled:
        idx = min(4, int(float(r["prob_pred"]) * 5))
        bins[idx].append(r)
    ece = 0.0
    for b in bins:
        if not b:
            continue
        avg_p = sum(float(r["prob_pred"]) for r in b) / len(b)
        avg_acc = sum(1.0 if r["verified_correct"] else 0.0 for r in b) / len(b)
        ece += (len(b) / n) * abs(avg_p - avg_acc)

    thresholds = {}
    for th in (0.75, 0.80, 0.90):
        subset = [r for r in labeled if float(r.get("confidence", r["prob_pred"])) >= th]
        thresholds[f"{th:.2f}"] = {
            "coverage": round(len(subset) / n, 4),
            "accuracy": round(sum(1 for r in subset if r["verified_correct"]) / len(subset), 4) if subset else None,
            "count": len(subset),
        }

    return {
        "n_labeled": n,
        "accuracy": round(acc, 4),
        "brier_score": round(brier, 4),
        "ece": round(ece, 4),
        "thresholds": thresholds,
    }


class OracleDecideClient:
    """Client for `bin/oracle decide` supporting single-shot (--stdin --json) and persistent NDJSON (--serve)."""

    def __init__(self, oracle_bin: Path, *, persistent: bool = False, dry_run: bool = False) -> None:
        self.oracle_bin = Path(oracle_bin)
        self.persistent = persistent
        self.dry_run = dry_run
        self._proc: Optional[subprocess.Popen[str]] = None
        self._req_seq = 0

    def _ensure_proc(self) -> subprocess.Popen[str]:
        if self._proc is not None and self._proc.poll() is None:
            return self._proc
        cmd = [str(self.oracle_bin), "decide", "--serve"]
        if self.dry_run:
            cmd.append("--dry-run")
        self._proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            bufsize=1,
        )
        return self._proc

    def decide(self, request: Mapping[str, Any], *, timeout_s: float = DEFAULT_TIMEOUT_ORACLE_S) -> Dict[str, Any]:
        if self.persistent:
            return self._decide_serve(request, timeout_s=timeout_s)
        return self._decide_oneshot(request, timeout_s=timeout_s)

    def _decide_oneshot(self, request: Mapping[str, Any], *, timeout_s: float) -> Dict[str, Any]:
        cmd = [str(self.oracle_bin), "decide", "--stdin", "--json"]
        if self.dry_run:
            cmd.append("--dry-run")
        proc = subprocess.run(
            cmd,
            input=json.dumps(request, separators=(",", ":"), ensure_ascii=False),
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
        )
        raw = proc.stdout.strip()
        if not raw:
            raise ValueError((proc.stderr or "empty oracle decide response").strip()[:240])
        return json.loads(raw.splitlines()[-1])

    def _read_line(self, proc: subprocess.Popen[str], timeout_s: float) -> str:
        if not math.isfinite(timeout_s) or timeout_s <= 0:
            raise TimeoutError("oracle decide --serve timed out")
        holder: Dict[str, Any] = {}

        def _read() -> None:
            try:
                if proc.stdout is None:
                    holder["error"] = EOFError("oracle decide --serve has no stdout")
                    return
                holder["line"] = proc.stdout.readline()
            except BaseException as exc:  # noqa: BLE001 - handed back to the caller thread
                holder["error"] = exc

        worker = threading.Thread(target=_read, daemon=True)
        worker.start()
        worker.join(timeout_s)
        if worker.is_alive():
            raise TimeoutError("oracle decide --serve timed out")
        if "error" in holder:
            raise holder["error"]
        return str(holder.get("line") or "")

    def _decide_serve(self, request: Mapping[str, Any], *, timeout_s: float) -> Dict[str, Any]:
        for attempt in range(2):
            proc = self._ensure_proc()
            assert proc.stdin is not None and proc.stdout is not None
            self._req_seq += 1
            payload = {**request, "id": f"osrs-{self._req_seq}"}
            try:
                proc.stdin.write(json.dumps(payload, separators=(",", ":"), ensure_ascii=False) + "\n")
                proc.stdin.flush()
                line = self._read_line(proc, timeout_s)
                if not line:
                    raise EOFError("oracle decide --serve exited")
                return json.loads(line)
            except TimeoutError:
                self.close()
                raise
            except (OSError, EOFError, ValueError):
                self.close()
                if attempt == 1:
                    raise
        raise RuntimeError("unreachable")

    def close(self) -> None:
        if self._proc is not None:
            proc = self._proc
            self._proc = None
            try:
                if proc.stdin:
                    proc.stdin.close()
            except OSError:
                pass
            try:
                proc.wait(timeout=1.5)
            except subprocess.TimeoutExpired:
                proc.kill()
                try:
                    proc.wait(timeout=1.5)
                except (OSError, subprocess.TimeoutExpired):
                    pass
            except (OSError, subprocess.SubprocessError):
                try:
                    proc.kill()
                except OSError:
                    pass
                try:
                    proc.wait(timeout=1.5)
                except (OSError, subprocess.TimeoutExpired):
                    pass
            finally:
                for stream in (proc.stdout, proc.stderr):
                    if stream:
                        try:
                            stream.close()
                        except OSError:
                            pass


def parse_oracle_decide_response(
    parsed: Mapping[str, Any],
    questions: Mapping[str, Mapping[str, Any]],
) -> Optional[Dict[str, Any]]:
    """Parse `bin/oracle decide` JSON output into the uniform answer contract."""
    if not parsed.get("ok"):
        return None
    raw_answers = parsed.get("answers")
    if not isinstance(raw_answers, Mapping) or len(raw_answers) != len(questions):
        return None
    answers: Dict[str, Any] = {}
    for qid, q in questions.items():
        a = raw_answers.get(qid)
        if not isinstance(a, Mapping):
            return None
        qtype = q["type"]
        if qtype == "boolean":
            p = a.get("probabilityTrue", a.get("probability"))
            if not _is_prob(p):
                return None
            answers[qid] = {"type": "boolean", "probabilityTrue": float(p)}
        elif qtype == "choice":
            labels = list(q["criteria"].keys())
            choice = a.get("choice")
            probs = a.get("probabilities")
            if choice not in labels or not isinstance(probs, Mapping):
                return None
            if any(not _is_prob(probs.get(lbl)) for lbl in labels):
                return None
            norm_probs = {lbl: float(probs[lbl]) for lbl in labels}
            conf = a.get("confidence")
            if not _is_prob(conf):
                conf = norm_probs[choice]
            answers[qid] = {
                "type": "choice",
                "choice": choice,
                "confidence": float(conf),
                "probabilities": norm_probs,
            }
        elif qtype == "score":
            levels = q["criteria"]
            score_val = a.get("score")
            raw_probs = a.get("probabilities")
            if not isinstance(score_val, (int, float)) or not (0.0 <= float(score_val) <= len(levels) - 1):
                return None
            prob_list = [float(x) for x in raw_probs] if isinstance(raw_probs, list) and len(raw_probs) == len(levels) else []
            conf = float(a.get("confidence", max(prob_list) if prob_list else 0.5))
            answers[qid] = {
                "type": "score",
                "score": float(score_val),
                "confidence": conf,
                "probabilities": prob_list,
            }
    usage_raw = parsed.get("usage") if isinstance(parsed.get("usage"), Mapping) else {}
    usage = {
        "inputTokens": int(usage_raw.get("input", 0)) + int(usage_raw.get("cachedInput", 0)),
        "outputTokens": int(usage_raw.get("output", 0)),
        "cachedInputTokens": int(usage_raw.get("cachedInput", 0)),
    }
    return {
        "model": parsed.get("model"),
        "sub_provider": parsed.get("provider"),
        "fallback_from": parsed.get("fallback_from"),
        "cost_usd": parsed.get("cost_usd"),
        "answers": answers,
        "usage": usage,
    }


class DecisionJudge:
    """Uniform Tier-1 calibrated decision judge with pre-filtering, gating, and calibration logging."""

    def __init__(
        self,
        *,
        provider: str = "auto",
        allow_keychain: bool = False,
        timeout_s: Optional[float] = None,
        calibration_log: Optional[Path] = None,
        http_post: Optional[Callable[[str, Dict[str, str], bytes, float], Tuple[int, bytes]]] = None,
        env: Optional[Mapping[str, str]] = None,
        persistent_oracle: bool = False,
        oracle_client: Optional[OracleDecideClient] = None,
        oracle_status_fn: Optional[Callable[[Path], Optional[Dict[str, Any]]]] = None,
    ) -> None:
        self.preferred_provider = provider
        self.allow_keychain = allow_keychain
        self.timeout_s = timeout_s
        self.calibration_log = calibration_log
        self._http_post = http_post or self._default_http_post
        self._env = env
        self.persistent_oracle = persistent_oracle
        self._oracle_client = oracle_client
        self._oracle_status_fn = oracle_status_fn

    def close(self) -> None:
        if self._oracle_client is not None:
            self._oracle_client.close()

    @staticmethod
    def _default_http_post(url: str, headers: Dict[str, str], body: bytes, timeout_s: float) -> Tuple[int, bytes]:
        req = urllib.request.Request(url, data=body, headers=headers, method="POST")
        try:
            with _OPENER.open(req, timeout=timeout_s) as resp:
                return int(resp.status), resp.read(4 * MAX_JSON_BYTES + 1)
        except urllib.error.HTTPError as exc:
            return int(exc.code), b""

    def status(self, *, require_vision: bool = False) -> Dict[str, Any]:
        return readiness_probe(
            provider=self.preferred_provider,
            require_vision=require_vision,
            env=self._env,
            allow_keychain=self.allow_keychain,
            timeout_s=self.timeout_s,
            oracle_status_fn=self._oracle_status_fn,
        )

    @staticmethod
    def _build_answer_gate(
        answers: Mapping[str, Any],
        *,
        primary_choice_id: Optional[str],
        confidence_threshold: Optional[float],
        high_stakes: bool,
        deterministic_guard_ok: bool,
    ) -> Dict[str, Any]:
        """Always produce a non-null fail-closed gate from parsed answers."""
        if primary_choice_id and primary_choice_id in answers:
            ans = answers[primary_choice_id]
            if isinstance(ans, Mapping) and ans.get("type") == "choice":
                return apply_confidence_gate(
                    ans,
                    confidence_threshold=confidence_threshold,
                    high_stakes=high_stakes,
                    deterministic_guard_ok=deterministic_guard_ok,
                )
            if isinstance(ans, Mapping) and ans.get("type") == "boolean":
                return apply_boolean_gate(
                    ans,
                    confidence_threshold=confidence_threshold,
                    high_stakes=high_stakes,
                    deterministic_guard_ok=deterministic_guard_ok,
                )
            return make_fail_closed_gate("unsupported_primary_answer_type")

        if primary_choice_id is None:
            for ans in answers.values():
                if isinstance(ans, Mapping) and ans.get("type") == "boolean":
                    return apply_boolean_gate(
                        ans,
                        confidence_threshold=confidence_threshold,
                        high_stakes=high_stakes,
                        deterministic_guard_ok=deterministic_guard_ok,
                    )
        return make_fail_closed_gate("missing_primary_choice_answer")

    def evaluate(
        self,
        state: Mapping[str, Any],
        questions: Mapping[str, Mapping[str, Any]],
        *,
        primary_choice_id: Optional[str] = None,
        image_path: Optional[Path] = None,
        high_stakes: bool = False,
        deterministic_guard_ok: bool = True,
        confidence_threshold: Optional[float] = None,
        template_name: Optional[str] = None,
        apply_legal_filter: bool = True,
    ) -> Dict[str, Any]:
        t0 = time.perf_counter()
        require_vision = image_path is not None
        route = resolve_route(
            self.preferred_provider,
            require_vision=require_vision,
            env=self._env,
            allow_keychain=self.allow_keychain,
            timeout_s=self.timeout_s,
            oracle_status_fn=self._oracle_status_fn,
        )

        prepared_q: Dict[str, Any] = {}
        stripped_all: Dict[str, Dict[str, str]] = {}
        for qid, q in questions.items():
            if apply_legal_filter and q.get("type") == "choice":
                legal_crit, stripped = filter_legal_candidates(state, q["criteria"])
                prepared_q[qid] = {**q, "criteria": legal_crit}
                if stripped:
                    stripped_all[qid] = stripped
            else:
                prepared_q[qid] = dict(q)

        if primary_choice_id is None:
            for qid, q in prepared_q.items():
                if q.get("type") == "choice":
                    primary_choice_id = qid
                    break

        if route.provider == "none" or not route.endpoint:
            return {
                "status": "unavailable",
                "reason": route.reason or "not_configured",
                "latency_ms": round((time.perf_counter() - t0) * 1000, 1),
                "stripped_illegal": stripped_all,
                "gate": make_fail_closed_gate(f"judge_unavailable:{route.reason}"),
            }

        if route.provider == "oracle_decide":
            client = self._oracle_client
            if client is None:
                client = OracleDecideClient(Path(route.endpoint), persistent=self.persistent_oracle)
                if self.persistent_oracle:
                    self._oracle_client = client
            req_payload = {
                "state": dict(state) if isinstance(state, Mapping) else state,
                "questions": prepared_q,
                "provider": "auto",
                "model": None,
                "caller": ORACLE_CALLER_ID,
            }
            try:
                raw_resp = client.decide(req_payload, timeout_s=route.timeout_s)
            except Exception:
                return {
                    "status": "unavailable",
                    "reason": "oracle_transport_error",
                    "provenance": route.public_info(),
                    "latency_ms": round((time.perf_counter() - t0) * 1000, 1),
                    "gate": make_fail_closed_gate("oracle_transport_error"),
                }
            latency_ms = round((time.perf_counter() - t0) * 1000, 1)
            result = parse_oracle_decide_response(raw_resp, prepared_q)
            if result is None:
                err_reason = str(raw_resp.get("error") or "invalid_oracle_response")
                return {
                    "status": "unavailable",
                    "reason": err_reason,
                    "provenance": route.public_info(),
                    "latency_ms": latency_ms,
                    "gate": make_fail_closed_gate(err_reason),
                }
            gate = self._build_answer_gate(
                result["answers"],
                primary_choice_id=primary_choice_id,
                confidence_threshold=confidence_threshold,
                high_stakes=high_stakes,
                deterministic_guard_ok=deterministic_guard_ok,
            )
            prov = {
                **route.public_info(),
                "model": result.get("model") or route.model,
                "sub_provider": result.get("sub_provider"),
                **({"fallback_from": result["fallback_from"]} if result.get("fallback_from") else {}),
                **({"cost_usd": result["cost_usd"]} if result.get("cost_usd") is not None else {}),
            }
            out = {
                "status": "ok",
                "provenance": prov,
                "latency_ms": latency_ms,
                "result": result,
                "stripped_illegal": stripped_all,
                "gate": gate,
            }
            if self.calibration_log is not None:
                primary_ans = result["answers"].get(primary_choice_id) if primary_choice_id else None
                log_calibration_record(
                    self.calibration_log,
                    {
                        "ts_ms": int(time.time() * 1000),
                        "provider": route.provider,
                        "sub_provider": result.get("sub_provider"),
                        "model": result.get("model") or route.model,
                        "template": template_name,
                        "latency_ms": latency_ms,
                        "input_tokens": result.get("usage", {}).get("inputTokens", 0),
                        "cost_usd": result.get("cost_usd"),
                        "choice": primary_ans.get("choice") if isinstance(primary_ans, Mapping) else None,
                        "confidence": primary_ans.get("confidence") if isinstance(primary_ans, Mapping) else None,
                        "prob_pred": (
                            primary_ans.get("probabilities", {}).get(primary_ans.get("choice"))
                            if isinstance(primary_ans, Mapping) and primary_ans.get("type") == "choice"
                            else None
                        ),
                        "gated_action": gate.get("gated_action") if gate else None,
                        "stripped_illegal_count": sum(len(v) for v in stripped_all.values()),
                    },
                )
            return out

        try:
            image_data_url = _encode_image_data_url(image_path) if image_path else None
            if route.provider == "openai_decisions":
                payload = build_openai_decisions_payload(
                    state,
                    prepared_q,
                    model=route.model or OPENAI_DECISIONS_MODEL,
                    image_data_url=image_data_url,
                )
            else:
                payload = build_typesafe_jev_payload(
                    state,
                    prepared_q,
                    model=route.model or TYPESAFE_HOSTED_MODEL,
                )
            body = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
            if len(body) > MAX_JSON_BYTES:
                return {
                    "status": "unavailable",
                    "reason": "payload_too_large",
                    "latency_ms": round((time.perf_counter() - t0) * 1000, 1),
                    "gate": make_fail_closed_gate("payload_too_large"),
                }
        except (OSError, ValueError) as exc:
            return {
                "status": "unavailable",
                "reason": "invalid_input",
                "note": str(exc),
                "latency_ms": round((time.perf_counter() - t0) * 1000, 1),
                "gate": make_fail_closed_gate("invalid_input"),
            }

        headers = {"Accept": "application/json", "Content-Type": "application/json"}
        if route._api_key:
            headers["Authorization"] = f"Bearer {route._api_key}"

        try:
            http_status, raw_bytes = self._http_post(route.endpoint, headers, body, route.timeout_s)
        except Exception:
            return {
                "status": "unavailable",
                "reason": "transport_timeout_or_error",
                "provenance": route.public_info(),
                "latency_ms": round((time.perf_counter() - t0) * 1000, 1),
                "gate": make_fail_closed_gate("transport_error"),
            }

        latency_ms = round((time.perf_counter() - t0) * 1000, 1)
        if http_status < 200 or http_status >= 300:
            reason = "authentication" if http_status in (401, 403) else ("rate_limited" if http_status == 429 else f"http_{http_status}")
            return {
                "status": "unavailable",
                "reason": reason,
                "provenance": route.public_info(),
                "latency_ms": latency_ms,
                "gate": make_fail_closed_gate(reason),
            }

        if len(raw_bytes) > 4 * MAX_JSON_BYTES:
            return {
                "status": "unavailable",
                "reason": "response_too_large",
                "provenance": route.public_info(),
                "latency_ms": latency_ms,
                "gate": make_fail_closed_gate("response_too_large"),
            }

        text = raw_bytes.decode("utf-8", errors="replace")
        if route._api_key and route._api_key in text:
            return {
                "status": "unavailable",
                "reason": "credential_echo_rejected",
                "provenance": route.public_info(),
                "latency_ms": latency_ms,
                "gate": make_fail_closed_gate("credential_echo_rejected"),
            }

        try:
            parsed = json.loads(text)
        except ValueError:
            parsed = None

        result = (
            parse_openai_decisions_response(parsed, prepared_q)
            if route.provider == "openai_decisions"
            else parse_typesafe_jev_response(parsed, prepared_q)
        ) if isinstance(parsed, Mapping) else None

        if result is None:
            return {
                "status": "unavailable",
                "reason": "invalid_response_schema",
                "provenance": route.public_info(),
                "latency_ms": latency_ms,
                "gate": make_fail_closed_gate("invalid_response_schema"),
            }

        gate = self._build_answer_gate(
            result["answers"],
            primary_choice_id=primary_choice_id,
            confidence_threshold=confidence_threshold,
            high_stakes=high_stakes,
            deterministic_guard_ok=deterministic_guard_ok,
        )

        out = {
            "status": "ok",
            "provenance": {**route.public_info(), "model": result.get("model", route.model)},
            "latency_ms": latency_ms,
            "result": result,
            "stripped_illegal": stripped_all,
            "gate": gate,
        }

        if self.calibration_log is not None:
            primary_ans = result["answers"].get(primary_choice_id) if primary_choice_id else None
            log_calibration_record(
                self.calibration_log,
                {
                    "ts_ms": int(time.time() * 1000),
                    "provider": route.provider,
                    "model": result.get("model", route.model),
                    "template": template_name,
                    "latency_ms": latency_ms,
                    "input_tokens": result.get("usage", {}).get("inputTokens", 0),
                    "choice": primary_ans.get("choice") if isinstance(primary_ans, Mapping) else None,
                    "confidence": primary_ans.get("confidence") if isinstance(primary_ans, Mapping) else None,
                    "prob_pred": (
                        primary_ans.get("probabilities", {}).get(primary_ans.get("choice"))
                        if isinstance(primary_ans, Mapping) and primary_ans.get("type") == "choice"
                        else None
                    ),
                    "gated_action": gate.get("gated_action") if gate else None,
                    "stripped_illegal_count": sum(len(v) for v in stripped_all.values()),
                },
            )
        return out

    def evaluate_template(
        self,
        template_name: str,
        state: Mapping[str, Any],
        *,
        image_path: Optional[Path] = None,
        high_stakes: bool = False,
        deterministic_guard_ok: bool = True,
        confidence_threshold: Optional[float] = None,
    ) -> Dict[str, Any]:
        questions, _ = build_osrs_template(template_name, state)
        return self.evaluate(
            state,
            questions,
            image_path=image_path,
            high_stakes=high_stakes,
            deterministic_guard_ok=deterministic_guard_ok,
            confidence_threshold=confidence_threshold,
            template_name=template_name,
            apply_legal_filter=False,
        )


def _cli(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="OSRS Tier-1 Calibrated Decision Judge (decision-oracle / OpenAI / JEV / Kev)")
    parser.add_argument("--provider", default="auto", choices=["auto", "oracle", "openai", "jev", "kev"])
    parser.add_argument("--allow-keychain", action="store_true", help="Allow macOS Keychain lookup for typesafe-jev")
    parser.add_argument("--timeout", type=float, default=None)
    parser.add_argument("--calibration-log", type=Path, default=DEFAULT_CALIBRATION_LOG)
    parser.add_argument("--dry-run", action="store_true", help="Validate request & oracle readiness without network calls")

    sub = parser.add_subparsers(dest="cmd", required=True)
    p_st = sub.add_parser("status", help="Inspect active judge route without network calls or secrets")
    p_st.add_argument("--vision", action="store_true")

    p_tpl = sub.add_parser("template", help="Run a built-in OSRS decision template on JSON state")
    p_tpl.add_argument("name", help="Template name (e.g. verify_post_action, ge_search_disambiguate, dialogue_select)")
    p_tpl.add_argument("--state-json", help="Inline JSON state object (or omit to read stdin)")
    p_tpl.add_argument("--image", type=Path, default=None, help="Optional cropped PNG path (OpenAI Decisions only)")
    p_tpl.add_argument("--high-stakes", action="store_true")
    p_tpl.add_argument("--threshold", type=float, default=None)

    p_cal = sub.add_parser("calibrate-report", help="Compute Brier score & ECE from a labeled calibration JSONL")
    p_cal.add_argument("jsonl_path", type=Path)

    args = parser.parse_args(argv)
    judge = DecisionJudge(
        provider=args.provider,
        allow_keychain=args.allow_keychain,
        timeout_s=args.timeout,
        calibration_log=args.calibration_log,
    )

    if args.cmd == "status":
        print(json.dumps(judge.status(require_vision=args.vision), indent=2))
        return 0
    if args.cmd == "template":
        raw = args.state_json if args.state_json is not None else sys.stdin.read()
        state = json.loads(raw)
        if args.dry_run:
            qs, stripped = build_osrs_template(args.name, state)
            st = judge.status(require_vision=args.image is not None)
            obin = find_oracle_bin()
            oracle_dry = None
            if obin is not None and st.get("provider") == "oracle_decide":
                oracle_dry = OracleDecideClient(obin, dry_run=True).decide({
                    "state": state,
                    "questions": qs,
                    "provider": "auto",
                    "model": None,
                    "caller": ORACLE_CALLER_ID,
                })
            print(json.dumps({"status": "dry_run", "route": st, "stripped_illegal": stripped, "oracle_dry_run": oracle_dry}, indent=2))
            return 0
        res = judge.evaluate_template(
            args.name,
            state,
            image_path=args.image,
            high_stakes=args.high_stakes,
            confidence_threshold=args.threshold,
        )
        print(json.dumps(res, indent=2))
        return 0 if res.get("status") == "ok" else 2
    if args.cmd == "calibrate-report":
        recs = [json.loads(line) for line in args.jsonl_path.read_text(encoding="utf-8").splitlines() if line.strip()]
        print(json.dumps(compute_calibration_metrics(recs), indent=2))
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(_cli())
