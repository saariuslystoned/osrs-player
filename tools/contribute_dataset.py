#!/usr/bin/env python3
"""Scrub, package, validate, and optionally open a Hugging Face PR for freesilicon/osrs-agent-corpus.

Examples:
  # 1. Local scrub + validate only (dry run, zero network):
  python3 scripts/contribute.py \
      --input ~/.osrs-player/daemon_dpo.jsonl \
      --handle my_handle \
      --engine osrs-player \
      --redact-name MyRSN \
      --out my_shard.parquet

  # 2. Scrub, validate, and open a Hugging Face Community PR automatically:
  python3 scripts/contribute.py \
      --input ./twin_rollouts.jsonl \
      --handle my_handle \
      --engine osrs-twin \
      --push-pr
"""
from __future__ import annotations

import argparse
import datetime
import hashlib
import json
import re
import secrets
import sys
from pathlib import Path
from typing import Any

import pyarrow as pa
import pyarrow.parquet as pq

# Support running directly from scripts/ or copied into osrs-player/tools/
try:
    from validate_shard import validate_parquet
except ImportError:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from validate_shard import validate_parquet  # type: ignore

DEFAULT_REPO_ID = "freesilicon/osrs-agent-corpus"
ALLOWED_ENGINES = ("osrs-player", "osrs-twin", "osrs-terminal", "human-runelite", "custom")

SCHEMA = pa.schema([
    ("corpus_version", pa.string()),
    ("split", pa.string()),
    ("contributor_id", pa.string()),
    ("source_engine", pa.string()),
    ("anon_session_id", pa.string()),
    ("rel_time_s", pa.float64()),
    ("source", pa.string()),
    ("surface", pa.string()),
    ("goal", pa.string()),
    ("gold_idx", pa.int32()),
    ("gold_cmd", pa.string()),
    ("gold_kind", pa.string()),
    ("rejected_idx", pa.int32()),
    ("num_candidates", pa.int32()),
    ("action_family", pa.string()),
    ("subaction", pa.string()),
    ("v8_stratum", pa.string()),
    ("is_escalate", pa.bool_()),
    ("prev_cmd", pa.string()),
    ("prev_status", pa.string()),
    ("raw_attempted_cmd", pa.string()),
    ("job_kind", pa.string()),
    ("job_status", pa.string()),
    ("job_tier_a_suspensions", pa.int32()),
    ("relabel_reason", pa.string()),
    ("dpo_mode", pa.string()),
    ("gate0_reason", pa.string()),
    ("live_reflex_choice", pa.string()),
    ("live_reflex_prob", pa.float64()),
    ("required_tau", pa.float64()),
    ("hard_failure", pa.bool_()),
    ("outcome_reason", pa.string()),
    ("toc_hash", pa.string()),
    ("shortlist_hash", pa.string()),
    ("candidates_json", pa.string()),
    ("ledger_ctx_json", pa.string()),
    ("static_texts_json", pa.string()),
])

BASE_SCRUB_RULES: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"(?:/Users/|/home/|~/Developer|C:\\Users\\)[^\s\"',\]\)]*", re.I), "[REDACTED_PATH]"),
    (re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}"), "[REDACTED_EMAIL]"),
    (re.compile(r"\b(?:192\.168\.|10\.|100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7])\.)\d+\.\d+\b"), "[REDACTED_IP]"),
    (re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.I), "[REDACTED_UUID]"),
    (re.compile(r"\b[wW](?:3\d\d|4\d\d|5\d\d)\b"), "W_HUB"),
    (
        re.compile(
            r"\b(?:hf_[A-Za-z0-9]{10,}|ghp_[A-Za-z0-9]{10,}|gho_[A-Za-z0-9]{10,}|xoxb-[A-Za-z0-9-]{10,}|"
            r"sk-(?:proj|ant|live|test)-[A-Za-z0-9_-]{10,}|AIza[0-9A-Za-z_-]{20,}|AKIA[0-9A-Z]{16}|"
            r"JX_(?:SESSION|ACCESS|REFRESH|CHARACTER)[A-Z0-9_]*=[^\s\"']+|Bearer\s+[A-Za-z0-9._-]{12,})"
        ),
        "[REDACTED_SECRET]",
    ),
    (re.compile(r"\b202\d-\d{2}-\d{2}(?:[T_]\d{2}[-:]\d{2}[-:]\d{2}(?:\.\d+)?Z?)?\b"), "[DATE]"),
]


def _build_scrubbers(redact_names: list[str]) -> list[tuple[re.Pattern[str], str]]:
    rules = list(BASE_SCRUB_RULES)
    cleaned = [re.escape(x.strip()) for x in redact_names if x.strip()]
    if cleaned:
        rules.insert(0, (re.compile("|".join(cleaned), re.I), "[PLAYER]"))
    return rules


def _scrub_str(val: Any, rules: list[tuple[re.Pattern[str], str]]) -> str:
    if val is None:
        return ""
    s = str(val)
    for rx, rep in rules:
        s = rx.sub(rep, s)
    return s


def _scrub_obj(obj: Any, rules: list[tuple[re.Pattern[str], str]]) -> Any:
    if isinstance(obj, str):
        return _scrub_str(obj, rules)
    if isinstance(obj, list):
        return [_scrub_obj(x, rules) for x in obj]
    if isinstance(obj, dict):
        return {str(k): _scrub_obj(v, rules) for k, v in obj.items()}
    return obj


def _parse_ts_s(row: dict[str, Any]) -> float | None:
    if row.get("rel_time_s") is not None:
        try:
            return float(row["rel_time_s"])
        except Exception:
            pass
    if row.get("ts_ms") is not None:
        try:
            return float(row["ts_ms"]) / 1000.0
        except Exception:
            pass
    ts_utc = row.get("ts_utc")
    if isinstance(ts_utc, str) and ts_utc:
        try:
            return datetime.datetime.fromisoformat(ts_utc.replace("Z", "+00:00")).timestamp()
        except Exception:
            pass
    return None


def _normalize_row(
    row: dict[str, Any],
    *,
    handle: str,
    engine: str,
    t0: float,
    salt: str,
    rules: list[tuple[re.Pattern[str], str]],
) -> dict[str, Any] | None:
    cands = row.get("candidates")
    if isinstance(cands, str):
        try:
            cands = json.loads(cands)
        except Exception:
            cands = None
    if not isinstance(cands, list) or len(cands) < 2:
        return None

    norm_cands: list[dict[str, Any]] = []
    labels: list[str] = []
    for i, c in enumerate(cands):
        if isinstance(c, dict):
            lbl = _scrub_str(c.get("label") or "", rules)
            norm_cands.append(_scrub_obj(c, rules))
        else:
            lbl = _scrub_str(c, rules)
            norm_cands.append({"id": f"c{i}", "label": lbl, "action_kind": "osrs_action"})
        labels.append(lbl)

    gold_cmd = _scrub_str(row.get("gold_cmd") or row.get("planner_choice") or "", rules)
    gold_idx = row.get("gold_idx")
    if gold_idx is None:
        if gold_cmd in labels:
            gold_idx = labels.index(gold_cmd)
        else:
            return None
    gold_idx = int(gold_idx)
    if gold_idx < 0 or gold_idx >= len(labels):
        return None
    if not gold_cmd:
        gold_cmd = labels[gold_idx]

    rej_idx = row.get("rejected_idx")
    if rej_idx is None:
        rc = _scrub_str(row.get("reflex_choice") or "", rules)
        rej_idx = labels.index(rc) if (rc and rc != gold_cmd and rc in labels) else -1
    rej_idx = int(rej_idx)

    ts = _parse_ts_s(row)
    rel_t = round(ts - t0, 3) if ts is not None else -1.0
    sess_raw = str(row.get("anon_session_id") or row.get("session_hash") or row.get("app_context") or "session")
    anon_sess = "anon_sess_" + hashlib.sha256(f"{salt}:{sess_raw}".encode("utf-8")).hexdigest()[:12]

    def _f(v: Any) -> float | None:
        if v is None or v == "":
            return None
        try:
            return float(v)
        except Exception:
            return None

    def _i(v: Any, default: int = 0) -> int:
        if v is None or v == "":
            return default
        try:
            return int(v)
        except Exception:
            return default

    lctx = _scrub_obj(row.get("ledger_ctx"), rules) if row.get("ledger_ctx") is not None else None
    stx = _scrub_obj(row.get("static_texts"), rules) if row.get("static_texts") is not None else None

    return {
        "corpus_version": "community_v1",
        "split": "contributions",
        "contributor_id": handle,
        "source_engine": engine,
        "anon_session_id": anon_sess,
        "rel_time_s": rel_t,
        "source": f"community_{engine}",
        "surface": _scrub_str(row.get("surface") or ("osrs_twin" if engine == "osrs-twin" else "osrs_runelite"), rules),
        "goal": _scrub_str(row.get("goal") or "", rules),
        "gold_idx": gold_idx,
        "gold_cmd": gold_cmd,
        "gold_kind": _scrub_str(row.get("gold_kind") or ("escalate" if gold_cmd == "escalate_to_planner" else "osrs_action"), rules),
        "rejected_idx": rej_idx,
        "num_candidates": len(norm_cands),
        "action_family": _scrub_str(row.get("action_family") or "", rules),
        "subaction": _scrub_str(row.get("subaction") or "", rules),
        "v8_stratum": _scrub_str(row.get("v8_stratum") or "", rules),
        "is_escalate": bool(row.get("is_escalate", gold_cmd == "escalate_to_planner")),
        "prev_cmd": _scrub_str(row.get("prev_cmd") or "", rules),
        "prev_status": _scrub_str(row.get("prev_status") or "", rules),
        "raw_attempted_cmd": _scrub_str(row.get("raw_attempted_cmd") or "", rules),
        "job_kind": _scrub_str(row.get("job_kind") or "", rules),
        "job_status": _scrub_str(row.get("job_status") or "", rules),
        "job_tier_a_suspensions": _i(row.get("job_tier_a_suspensions"), 0),
        "relabel_reason": _scrub_str(row.get("relabel_reason") or "", rules),
        "dpo_mode": _scrub_str(row.get("dpo_mode") or row.get("mode") or "", rules),
        "gate0_reason": _scrub_str(row.get("gate0_reason") or "", rules),
        "live_reflex_choice": _scrub_str(row.get("live_reflex_choice") or row.get("reflex_choice") or "", rules),
        "live_reflex_prob": _f(row.get("live_reflex_prob") if "live_reflex_prob" in row else row.get("reflex_prob")),
        "required_tau": _f(row.get("required_tau")),
        "hard_failure": bool(row.get("hard_failure", False)),
        "outcome_reason": _scrub_str(row.get("outcome_reason") or "", rules),
        "toc_hash": _scrub_str(row.get("toc_hash") or "", rules),
        "shortlist_hash": _scrub_str(row.get("shortlist_hash") or "", rules),
        "candidates_json": json.dumps(norm_cands, separators=(",", ":")),
        "ledger_ctx_json": json.dumps(lctx, separators=(",", ":")) if lctx is not None else "",
        "static_texts_json": json.dumps(stx, separators=(",", ":")) if stx is not None else "",
    }


def main() -> None:
    ap = argparse.ArgumentParser(description="Scrub, validate, and contribute a Parquet shard to freesilicon/osrs-agent-corpus.")
    ap.add_argument("--input", "-i", nargs="+", required=True, help="Input JSONL file(s) to scrub and package")
    ap.add_argument("--handle", required=True, help="Pseudonymous contributor handle (a-z0-9_-)")
    ap.add_argument("--engine", default="osrs-twin", choices=ALLOWED_ENGINES, help="Source engine (default: osrs-twin)")
    ap.add_argument("--redact-name", action="append", default=[], help="Character/RSN/username to scrub (repeatable)")
    ap.add_argument("--out", "-o", default="", help="Output Parquet path (default: ./<handle>_<hash>.parquet)")
    ap.add_argument("--repo-id", default=DEFAULT_REPO_ID, help=f"Target HF dataset repo (default: {DEFAULT_REPO_ID})")
    ap.add_argument("--push-pr", action="store_true", help="Open a Hugging Face Community PR after local validation passes")
    ap.add_argument("--note", default="", help="Optional short PR description (e.g. '2,400 osrs-twin Monkey Madness turns')")
    args = ap.parse_args()

    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{1,31}", args.handle):
        raise SystemExit("Invalid --handle (use 2-32 chars: letters, digits, _, -)")

    rules = _build_scrubbers(args.redact_name)
    salt = secrets.token_hex(16)

    raw_rows: list[dict[str, Any]] = []
    t0: float | None = None
    for inp in args.input:
        p = Path(inp)
        with p.open("r", encoding="utf-8") as f:
            for line in f:
                if not line.strip():
                    continue
                obj = json.loads(line)
                raw_rows.append(obj)
                ts = _parse_ts_s(obj)
                if ts is not None and (t0 is None or ts < t0):
                    t0 = ts
    if t0 is None:
        t0 = 0.0

    cols: dict[str, list[Any]] = {field.name: [] for field in SCHEMA}
    kept = 0
    for obj in raw_rows:
        norm = _normalize_row(obj, handle=args.handle, engine=args.engine, t0=t0, salt=salt, rules=rules)
        if norm is None:
            continue
        kept += 1
        for k, v in norm.items():
            cols[k].append(v)

    if kept == 0:
        raise SystemExit("No valid candidate-selection rows found in input JSONL(s).")

    table = pa.table(cols, schema=SCHEMA)
    shard_hash = hashlib.sha256(f"{args.handle}:{args.engine}:{kept}:{salt}".encode("utf-8")).hexdigest()[:8]
    out_path = Path(args.out) if args.out else Path(f"{args.handle}_{args.engine}_{shard_hash}.parquet")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    pq.write_table(table, out_path, compression="zstd", compression_level=6)
    print(f"Wrote {kept:,} scrubbed rows ({out_path.stat().st_size / 1e6:.2f} MB) -> {out_path}")

    res = validate_parquet(out_path, extra_forbidden=args.redact_name)
    if not res["passed"]:
        print("VALIDATION FAILED — refusing upload:")
        for err in res["errors"]:
            print(f"  - {err}")
        sys.exit(2)
    print(f"Local zero-leak & schema validation PASS ({res['rows']:,} rows).")

    if args.push_pr:
        from huggingface_hub import HfApi

        api = HfApi()
        remote_path = f"data/contributions/{out_path.name}"
        desc = args.note or f"Add {kept:,} scrubbed {args.engine} turns from {args.handle}"
        commit = api.upload_file(
            path_or_fileobj=str(out_path),
            path_in_repo=remote_path,
            repo_id=args.repo_id,
            repo_type="dataset",
            create_pr=True,
            commit_message=f"contrib({args.handle}): {kept:,} {args.engine} turns",
            commit_description=(
                f"{desc}\n\n"
                f"- Contributor: `{args.handle}`\n"
                f"- Engine: `{args.engine}`\n"
                f"- Rows: `{kept:,}`\n"
                f"- Local `validate_shard.py` zero-leak check: **PASS**\n"
            ),
        )
        print(f"Opened Hugging Face Community PR: {commit.pr_url or commit}")


if __name__ == "__main__":
    main()
