#!/usr/bin/env python3
"""Validate a Parquet shard for freesilicon/osrs-agent-corpus (schema + zero-leak check).

Exit code 0 = PASS (safe to merge into data/contributions/ or release splits).
Exit code 2 = FAIL (schema error, corrupt JSON, or privacy/secret leak detected).
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any

import pyarrow as pa
import pyarrow.parquet as pq

REQUIRED_COLUMNS: dict[str, str] = {
    "corpus_version": "string",
    "split": "string",
    "contributor_id": "string",
    "source_engine": "string",
    "anon_session_id": "string",
    "rel_time_s": "double",
    "source": "string",
    "surface": "string",
    "goal": "string",
    "gold_idx": "int32",
    "gold_cmd": "string",
    "gold_kind": "string",
    "rejected_idx": "int32",
    "num_candidates": "int32",
    "action_family": "string",
    "subaction": "string",
    "v8_stratum": "string",
    "is_escalate": "bool",
    "candidates_json": "string",
}

FORBIDDEN_PATTERNS: dict[str, re.Pattern[str]] = {
    "fs_path": re.compile(r"/Users/[A-Za-z0-9_.-]+|/home/[A-Za-z0-9_.-]+|C:\\\\Users\\\\|~/Developer", re.I),
    "email": re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}"),
    "private_ip": re.compile(r"\b(?:192\.168\.|10\.|100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7])\.)\d+\.\d+\b"),
    "uuid": re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.I),
    "world_num": re.compile(r"\b[wW](?:3\d\d|4\d\d|5\d\d)\b"),
    "real_date": re.compile(r"\b202\d-\d{2}-\d{2}\b"),
    "secret_token": re.compile(
        r"\b(?:hf_[A-Za-z0-9]{10,}|ghp_[A-Za-z0-9]{10,}|gho_[A-Za-z0-9]{10,}|xoxb-[A-Za-z0-9-]{10,}|"
        r"sk-(?:proj|ant|live|test)-[A-Za-z0-9_-]{10,}|AIza[0-9A-Za-z_-]{20,}|AKIA[0-9A-Z]{16}|"
        r"JX_(?:SESSION|ACCESS|REFRESH|CHARACTER)[A-Z0-9_]*=|Bearer\s+[A-Za-z0-9._-]{12,})"
    ),
}


def validate_parquet(path: Path, extra_forbidden: list[str] | None = None) -> dict[str, Any]:
    tbl = pq.read_table(path)
    errors: list[str] = []

    if tbl.num_rows == 0:
        errors.append("Parquet shard has 0 rows")

    for col, expected_type in REQUIRED_COLUMNS.items():
        if col not in tbl.column_names:
            errors.append(f"Missing required column: {col}")
            continue
        got = str(tbl.schema.field(col).type)
        if got != expected_type:
            errors.append(f"Column {col} type mismatch: expected {expected_type}, got {got}")

    patterns = dict(FORBIDDEN_PATTERNS)
    if extra_forbidden:
        escaped = [re.escape(x.strip()) for x in extra_forbidden if x.strip()]
        if escaped:
            patterns["custom_redacted_name"] = re.compile("|".join(escaped), re.I)

    # Check string columns for forbidden patterns
    str_cols = [c for c in tbl.column_names if pa.types.is_string(tbl.schema.field(c).type)]
    leak_hits: dict[str, int] = {}
    for col in str_cols:
        for v in tbl[col].to_pylist():
            if not v:
                continue
            for rule, rx in patterns.items():
                if rx.search(v):
                    key = f"{col}:{rule}"
                    leak_hits[key] = leak_hits.get(key, 0) + 1

    for key, cnt in sorted(leak_hits.items()):
        errors.append(f"Privacy/leak check failed for {key}: {cnt} row(s)")

    # Validate candidate JSON & gold_idx bounds on a sample (or all rows if <= 10k)
    if "candidates_json" in tbl.column_names and "gold_idx" in tbl.column_names and tbl.num_rows > 0:
        cands_list = tbl["candidates_json"].to_pylist()
        gold_list = tbl["gold_idx"].to_pylist()
        step = 1 if tbl.num_rows <= 10_000 else max(1, tbl.num_rows // 5_000)
        bad_json = 0
        bad_idx = 0
        for i in range(0, tbl.num_rows, step):
            try:
                c = json.loads(cands_list[i])
                if not isinstance(c, list) or len(c) < 1:
                    bad_json += 1
                    continue
                g = int(gold_list[i])
                if g < 0 or g >= len(c):
                    bad_idx += 1
            except Exception:
                bad_json += 1
        if bad_json:
            errors.append(f"Invalid candidates_json in {bad_json} sampled row(s)")
        if bad_idx:
            errors.append(f"Out-of-bounds gold_idx in {bad_idx} sampled row(s)")

    return {
        "file": str(path),
        "rows": tbl.num_rows,
        "columns": len(tbl.column_names),
        "passed": len(errors) == 0,
        "errors": errors,
    }


def main() -> None:
    ap = argparse.ArgumentParser(description="Validate an OSRS Agent Corpus Parquet shard.")
    ap.add_argument("files", nargs="+", help="Parquet file(s) to validate")
    ap.add_argument("--forbid", action="append", default=[], help="Extra literal string (e.g. RSN) that must not appear")
    args = ap.parse_args()

    all_ok = True
    for fp in args.files:
        res = validate_parquet(Path(fp), extra_forbidden=args.forbid)
        status = "PASS" if res["passed"] else "FAIL"
        print(f"[{status}] {res['file']} ({res['rows']:,} rows, {res['columns']} cols)")
        for err in res["errors"]:
            print(f"  - {err}")
        if not res["passed"]:
            all_ok = False
    sys.exit(0 if all_ok else 2)


if __name__ == "__main__":
    main()
