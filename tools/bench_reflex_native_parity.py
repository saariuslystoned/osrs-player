#!/usr/bin/env python3
"""Parity + latency bench: native ARM64 SME2 `RFLXQ8V2` vs PyTorch MPS on held-out OSRS turns.

Reads held-out `reflex.candidates` rows (read-only, `0400` vault), scores each turn with both
backends through the shared `encode_reflex_turn` encoder, and writes an aggregate JSON (`0600`)
under `_machine-runs`. Never prints or writes raw goals; per-turn output is row index + top-1 ids.

Example:
  python3 tools/bench_reflex_native_parity.py --n 20 \
    --pt ~/Developer/_machine-runs/reflex-v2/osrs_qwen3_0_6b_bidir_v2_1_best.pt \
    --native-model ~/Developer/_machine-runs/reflex-v2/osrs_qwen3_0_6b_bidir_v2_1_best.rflxq8v2
"""
from __future__ import annotations

import argparse
import json
import os
import resource
import statistics
import subprocess
import sys
import time
from pathlib import Path

TOOLS_DIR = Path(__file__).resolve().parent
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import reflex_fastpath as rf  # noqa: E402

RUNS = Path.home() / "Developer/_machine-runs/reflex-v2"


def _pct(xs: list[float], q: float) -> float:
    s = sorted(xs)
    if not s:
        return 0.0
    k = min(len(s) - 1, max(0, int(round(q * (len(s) - 1)))))
    return round(s[k], 2)


def _rss_mb(pid: int) -> float:
    out = subprocess.run(["ps", "-o", "rss=", "-p", str(pid)], capture_output=True, text=True)
    try:
        return round(int(out.stdout.strip()) / 1024.0, 1)
    except ValueError:
        return 0.0


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--vault", type=Path, default=RUNS / "v2_1_blind_vault.jsonl")
    ap.add_argument("--pt", type=Path, default=RUNS / "osrs_qwen3_0_6b_bidir_v2_1_best.pt")
    ap.add_argument("--native-model", type=Path, default=rf.DEFAULT_NATIVE_RFLXQ8_MODEL)
    ap.add_argument("--native-bin", type=Path, default=rf.DEFAULT_NATIVE_RFLXQ8_BIN)
    ap.add_argument("--n", type=int, default=20)
    ap.add_argument("--cold-n", type=int, default=3, help="per-call spawn (cold-start) samples")
    ap.add_argument("--temperature", type=float, default=1.25)
    ap.add_argument("--timeout-s", type=float, default=15.0, help="per-request native timeout")
    ap.add_argument("--out", type=Path, default=None)
    args = ap.parse_args()

    rows = [json.loads(l) for l in args.vault.read_text().splitlines() if l.strip()]
    step = max(1, len(rows) // args.n)
    picks = list(range(0, len(rows), step))[: args.n]
    turns = [(i, rows[i]["goal"], [{"label": c["label"]} for c in rows[i]["candidates"]], int(rows[i]["gold_idx"])) for i in picks]

    # Native persistent (load first so MPS memory does not skew its RSS)
    t0 = time.perf_counter()
    nat = rf.NativeRflxq8ReflexScorer(args.native_model, binary=args.native_bin, timeout_s=args.timeout_s)
    nat_load_s = time.perf_counter() - t0
    nat_wall, nat_core, nat_probs = [], [], []
    for _, goal, cands, _ in turns:
        t = time.perf_counter()
        nat_probs.append(nat.score_all(goal, cands))
        nat_wall.append((time.perf_counter() - t) * 1000.0)
        nat_core.append(nat.last_native_ms)
    nat_rss = nat.rss_mb() or 0.0
    nat_sme2_hits = nat.sme2_hits
    nat.close()

    # Native per-call cold spawn (what a per-turn CLI invocation would cost)
    cold_ms = []
    for _, goal, cands, _ in turns[: args.cold_n]:
        t = time.perf_counter()
        c = rf.NativeRflxq8ReflexScorer(args.native_model, binary=args.native_bin, tokenizer=nat.tokenizer, warmup=False, timeout_s=args.timeout_s)
        c.score_all(goal, cands)
        cold_ms.append((time.perf_counter() - t) * 1000.0)
        c.close()

    # PyTorch MPS reference
    t0 = time.perf_counter()
    mps = rf.Qwen3BidirReflexScorer(args.pt, temperature=args.temperature)
    mps_load_s = time.perf_counter() - t0
    mps_wall, mps_probs = [], []
    for _, goal, cands, _ in turns:
        t = time.perf_counter()
        mps_probs.append(mps.score_all(goal, cands))
        mps_wall.append((time.perf_counter() - t) * 1000.0)
    mps_rss = _rss_mb(os.getpid())
    peak_rss = round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / (1024.0 * 1024.0), 1)

    per_turn, agree, diffs, nat_gold, mps_gold = [], 0, [], 0, 0
    for (ri, _, _, gold), pn, pm in zip(turns, nat_probs, mps_probs):
        tn = max(range(len(pn)), key=lambda k: pn[k])
        tm = max(range(len(pm)), key=lambda k: pm[k])
        agree += int(tn == tm)
        nat_gold += int(tn == gold)
        mps_gold += int(tm == gold)
        d = max(abs(a - b) for a, b in zip(pn, pm))
        diffs.append(d)
        per_turn.append({"row": ri, "top1_native": tn, "top1_mps": tm, "gold": gold,
                         "p_native": round(pn[tn], 4), "p_mps": round(pm[tm], 4), "max_abs_diff": round(d, 5)})

    res = {
        "schema": "osrs.reflex.native_parity.v1",
        "ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "n_turns": len(turns),
        "vault": args.vault.name,
        "native_model_bytes": args.native_model.stat().st_size,
        "top1_agreement_pct": round(100.0 * agree / len(turns), 2),
        "max_prob_diff": round(max(diffs), 5),
        "mean_max_prob_diff": round(statistics.fmean(diffs), 5),
        "gold_top1_pct": {"native": round(100.0 * nat_gold / len(turns), 2), "mps": round(100.0 * mps_gold / len(turns), 2)},
        "native_persistent": {
            "load_s": round(nat_load_s, 2),
            "wall_ms_p50": _pct(nat_wall, 0.5), "wall_ms_p95": _pct(nat_wall, 0.95),
            "core_ms_p50": _pct(nat_core, 0.5), "core_ms_p95": _pct(nat_core, 0.95),
            "rss_mb": nat_rss, "sme2_hits_last": nat_sme2_hits,
        },
        "native_bin": args.native_bin.name,
        "native_per_call_spawn": {"n": len(cold_ms), "wall_ms_p50": _pct(cold_ms, 0.5), "wall_ms_max": round(max(cold_ms), 2) if cold_ms else 0.0},
        "mps": {
            "load_s": round(mps_load_s, 2),
            "wall_ms_p50": _pct(mps_wall, 0.5), "wall_ms_p95": _pct(mps_wall, 0.95),
            "process_rss_mb": mps_rss, "process_peak_rss_mb": peak_rss,
        },
        "per_turn": per_turn,
    }
    out = args.out or (RUNS / "native" / f"parity_v2_1_{time.strftime('%Y%m%dT%H%M%S')}.json")
    out.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(out), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        json.dump(res, fh, indent=2)
    summary = {k: v for k, v in res.items() if k != "per_turn"}
    summary["out"] = str(out)
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()
