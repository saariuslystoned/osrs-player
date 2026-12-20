#!/usr/bin/env python3
"""Minimal (<220 LOC) E2E OSRS Benchmark Ledger & Scoreboard Renderer."""
from __future__ import annotations
import argparse, fcntl, json, math, os, re, time
from datetime import datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
LEDGER_DIR, SCOREBOARD_PATH = ROOT / "ledger", ROOT / "BENCHMARK_SCOREBOARD.md"
MAX_TICK_STEP, DEATH_DEBOUNCE_TICKS = 500, 15
SESSION_KEYS = ("run_id", "session_id", "finalized", "source_bytes", "start_ts", "end_ts", "harness_sha", "model", "turns", "game_ticks", "cost_usd", "deaths", "guard_interventions", "vision_calls", "verified_clicks", "click_attempts", "tool_errors", "tool_calls", "end_qp", "end_total_level", "end_total_xp", "human_assisted")
MILESTONE_KEYS = ("run_id", "milestone_type", "milestone_key", "session_id", "turn_idx", "achieved_ts", "cum_turns", "cum_game_ticks", "cum_cost_usd", "cum_deaths", "human_assisted")
_INT_KEYS = frozenset({"source_bytes", "turns", "game_ticks", "deaths", "guard_interventions", "vision_calls", "verified_clicks", "click_attempts", "tool_errors", "tool_calls", "end_qp", "end_total_level", "end_total_xp", "turn_idx", "cum_turns", "cum_game_ticks", "cum_deaths"})
_RE = {
    "run_id": re.compile(r"^[a-z0-9_-]{1,32}$"), "session_id": re.compile(r"^[A-Za-z0-9._-]{1,80}$"),
    "harness_sha": re.compile(r"^[0-9a-f]{7,40}$"), "model": re.compile(r"^[A-Za-z0-9._:/-]{1,64}$"),
    "milestone_key": re.compile(r"^[a-z0-9_]{1,48}$"), "iso": re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})$"),
}
SKILL_THRESHOLDS = (("Prayer", 43, "prayer_43"), ("Attack", 30, "attack_30"), ("Strength", 30, "strength_30"), ("Attack", 40, "attack_40"), ("Hitpoints", 25, "hitpoints_25"))
QUEST_VARPS = ((65, 10, "waterfall_quest"), (111, 9, "tree_gnome_village"), (17, 14, "fight_arena"), (29, 2, "cooks_assistant"))

def _iso_epoch(ts: str | None) -> float | None:
    try: return datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp() if ts else None
    except ValueError: return None

def _atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / f".{path.name}.tmp.{os.getpid()}.{time.time_ns()}"
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(text); fh.flush(); os.fsync(fh.fileno())
    os.replace(tmp, path)

def validate_row(row: dict[str, Any], kind: str) -> dict[str, Any]:
    keys = SESSION_KEYS if kind == "session" else MILESTONE_KEYS
    if set(row.keys()) != set(keys): raise ValueError(f"{kind} keys mismatch")
    for k, v in row.items():
        if v is None: continue
        if k in ("finalized", "human_assisted"):
            if not isinstance(v, bool): raise ValueError(f"{k} must be bool")
        elif k in ("cost_usd", "cum_cost_usd"):
            if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(float(v)) or v < 0: raise ValueError(f"{k} num")
        elif k in _INT_KEYS:
            if not isinstance(v, int) or isinstance(v, bool) or v < 0: raise ValueError(f"{k} int")
        elif k == "milestone_type":
            if v not in ("quest", "skill", "cape"): raise ValueError(f"bad milestone_type {v}")
        elif k in ("start_ts", "end_ts", "achieved_ts"):
            if not isinstance(v, str) or not _RE["iso"].fullmatch(v): raise ValueError(f"bad iso {k}")
        elif k in _RE:
            if not isinstance(v, str) or not _RE[k].fullmatch(v): raise ValueError(f"PII reject {k}={v!r}")
        else: raise ValueError(f"unexpected field {k}")
    return {k: row[k] for k in keys}

def _parse_json_prefix(text: str) -> dict[str, Any] | None:
    s = text.split("\n[")[0].strip()
    if not s.startswith("{"): return None
    try: obj = json.loads(s); return obj if isinstance(obj, dict) else None
    except ValueError: return None

def extract_session(jsonl_path: Path, run_id: str, *, harness_sha: str | None = None, human_assisted: bool = False,
                    guard_interventions: int | None = None, session_id_override: str | None = None) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    raw_bytes, sid = jsonl_path.read_bytes(), session_id_override or jsonl_path.stem
    first_ts = last_ts = model = prev_hp = last_death_tick = end_qp = end_tl = end_tx = None
    finalized = False
    turns = tool_calls = tool_errors = vision_calls = click_attempts = verified_clicks = deaths = 0
    cost_usd, ticks, vc_ids, raw_ms, seen_ms = 0.0, [], set(), [], set()
    def _rec_ms(mt: str, mk: str, ts: str | None) -> None:
        if (mt, mk) not in seen_ms:
            seen_ms.add((mt, mk)); raw_ms.append({"milestone_type": mt, "milestone_key": mk, "turn_idx": turns, "achieved_ts": ts})
    for line in raw_bytes.decode("utf-8", errors="replace").splitlines():
        if not line.strip(): continue
        try: obj = json.loads(line)
        except ValueError: continue
        ts = obj.get("timestamp")
        if isinstance(ts, str) and _RE["iso"].fullmatch(ts): first_ts, last_ts = first_ts or ts, ts
        if obj.get("type") == "custom" and obj.get("customType") == "session_exit": finalized = True
        if obj.get("type") != "message": continue
        msg = obj.get("message") or {}; role = msg.get("role")
        if role == "assistant":
            turns += 1
            if isinstance(msg.get("model"), str) and _RE["model"].fullmatch(msg["model"]): model = msg["model"]
            piece = ((msg.get("usage") or {}).get("cost") or {}).get("total")
            amount = 0.0 if piece is None else piece
            if isinstance(amount, bool) or not isinstance(amount, (int, float)) or not math.isfinite(float(amount)) or float(amount) < 0:
                raise ValueError("cost_usd num")
            cost_usd += float(amount)
            for b in (msg.get("content") or []):
                if not isinstance(b, dict) or b.get("type") != "toolCall": continue
                tool_calls += 1
                if b.get("name") == "game_image": vision_calls += 1
                args = b.get("arguments") or {}; al = args.get("args") or []
                if b.get("name") == "game_call" and args.get("source") == "rs" and al and al[0] == "verified-click":
                    click_attempts += 1
                    if b.get("id"): vc_ids.add(str(b["id"]))
        elif role == "toolResult":
            if msg.get("isError"): tool_errors += 1
            txt = " ".join(b.get("text", "") for b in (msg.get("content") or []) if isinstance(b, dict) and b.get("type") == "text")
            low = txt.lower()
            if str(msg.get("toolCallId") or "") in vc_ids and any(k in low for k in ('"status":"verified"', '"status": "verified"', '"verified":true', '"verified": true')):
                verified_clicks += 1
            j, cur_tick = _parse_json_prefix(txt), None
            if j:
                snap = j.get("snapshot") if isinstance(j.get("snapshot"), dict) else j
                tval = snap.get("tick") or j.get("tick") or (j.get("delta") or {}).get("end_tick")
                if isinstance(tval, int) and tval > 0: cur_tick = tval; ticks.append(tval)
                pl = snap.get("player") if isinstance(snap.get("player"), dict) else (j.get("vitals") if isinstance(j.get("vitals"), dict) else {})
                hp, mhp = pl.get("hp"), pl.get("max_hp")
                if isinstance(hp, int) and not (hp == 0 and mhp == 0):
                    if prev_hp is not None and prev_hp > 0 and hp == 0 and (last_death_tick is None or cur_tick is None or (cur_tick - last_death_tick) >= DEATH_DEBOUNCE_TICKS):
                        deaths += 1; last_death_tick = cur_tick if cur_tick is not None else -1
                    prev_hp = hp
                sk = snap.get("skills")
                if isinstance(sk, dict) and sk:
                    end_tl = sum(int(v.get("level") or 0) for v in sk.values() if isinstance(v, dict))
                    end_tx = sum(int(v.get("xp") or 0) for v in sk.values() if isinstance(v, dict))
                    for sn, lvl, mk in SKILL_THRESHOLDS:
                        if int((sk.get(sn) or {}).get("level") or 0) >= lvl: _rec_ms("skill", mk, ts)
                    if end_tl >= 2376: _rec_ms("cape", "max_cape", ts)
                varps = snap.get("varps") if isinstance(snap.get("varps"), dict) else {}
                qp = snap.get("quest_points") if isinstance(snap.get("quest_points"), int) else (varps.get("101") if isinstance(varps.get("101"), int) else None)
                if qp is not None:
                    end_qp = qp
                    if qp >= 330: _rec_ms("cape", "quest_cape", ts)
                for vid, dv, qs in QUEST_VARPS:
                    if isinstance(varps.get(str(vid)), int) and varps[str(vid)] >= dv: _rec_ms("quest", qs, ts)
            if "oh dear, you are dead" in low and (last_death_tick is None or cur_tick is None or abs(cur_tick - last_death_tick) >= DEATH_DEBOUNCE_TICKS):
                deaths += 1; last_death_tick = cur_tick if cur_tick is not None else -1
    gt = sum(b - a for a, b in zip(ticks, ticks[1:]) if 0 < (b - a) <= MAX_TICK_STEP)
    row = validate_row({"run_id": run_id, "session_id": sid, "finalized": finalized, "source_bytes": len(raw_bytes), "start_ts": first_ts, "end_ts": last_ts, "harness_sha": harness_sha, "model": model, "turns": turns, "game_ticks": gt, "cost_usd": round(cost_usd, 4), "deaths": deaths, "guard_interventions": guard_interventions, "vision_calls": vision_calls, "verified_clicks": verified_clicks, "click_attempts": click_attempts, "tool_errors": tool_errors, "tool_calls": tool_calls, "end_qp": end_qp, "end_total_level": end_tl, "end_total_xp": end_tx, "human_assisted": bool(human_assisted)}, "session")
    return row, raw_ms

def merge_session(old: dict[str, Any] | None, new: dict[str, Any]) -> dict[str, Any]:
    if old is None: return new
    keep_old = (new["source_bytes"] < old["source_bytes"]) or (new["turns"] < old["turns"])
    base, other = dict(old if keep_old else new), (new if keep_old else old)
    base["finalized"], base["human_assisted"] = bool(old["finalized"] or new["finalized"]), bool(old["human_assisted"] or new["human_assisted"])
    for k in ("guard_interventions", "end_qp", "end_total_level", "end_total_xp", "harness_sha", "model"):
        if base[k] is None and other[k] is not None: base[k] = other[k]
    return validate_row(base, "session")

def _load_jsonl(path: Path) -> list[dict[str, Any]]:
    return [json.loads(ln) for ln in path.read_text(encoding="utf-8").splitlines() if ln.strip()] if path.exists() else []

def upsert_ledger(ledger_dir: Path, sessions_in: list[dict[str, Any]], milestones_in: list[dict[str, Any]] | None = None,
                  runs_meta: dict[str, Any] | None = None) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    ledger_dir.mkdir(parents=True, exist_ok=True)
    with open(ledger_dir / ".ledger.lock", "a+", encoding="utf-8") as lfh:
        fcntl.flock(lfh.fileno(), fcntl.LOCK_EX)
        try:
            runs_p, sess_p, ms_p = ledger_dir / "runs.json", ledger_dir / "sessions.jsonl", ledger_dir / "milestones.jsonl"
            runs = json.loads(runs_p.read_text(encoding="utf-8")) if runs_p.exists() else {}
            if not isinstance(runs, dict):
                raise ValueError("runs.json must be a JSON object")
            for rid, meta in (runs_meta or {}).items(): runs.setdefault(rid, {}).update(meta)
            s_map = {(r["run_id"], r["session_id"]): r for r in _load_jsonl(sess_p)}
            for s in sessions_in: s_map[(s["run_id"], s["session_id"])] = merge_session(s_map.get((s["run_id"], s["session_id"])), validate_row(s, "session"))
            ordered_s = sorted(s_map.values(), key=lambda r: (r["run_id"], r["start_ts"] or "", r["session_id"]))
            m_map = {(r["run_id"], r["milestone_type"], r["milestone_key"]): r for r in _load_jsonl(ms_p)}
            for m in (milestones_in or []):
                k = (m["run_id"], m["milestone_type"], m["milestone_key"])
                if k not in m_map: m_map[k] = validate_row(m, "milestone")
            ordered_m = sorted(m_map.values(), key=lambda r: (r["run_id"], r["achieved_ts"] or "", r["milestone_type"], r["milestone_key"]))
            _atomic_write(runs_p, json.dumps(runs, indent=2, sort_keys=True, allow_nan=False) + "\n")
            _atomic_write(sess_p, "".join(json.dumps(r, separators=(",", ":"), allow_nan=False) + "\n" for r in ordered_s))
            _atomic_write(ms_p, "".join(json.dumps(r, separators=(",", ":"), allow_nan=False) + "\n" for r in ordered_m))
            return ordered_s, ordered_m
        finally:
            fcntl.flock(lfh.fileno(), fcntl.LOCK_UN)

def render_scoreboard(ledger_dir: Path = LEDGER_DIR, out_path: Path = SCOREBOARD_PATH) -> str:
    runs = json.loads((ledger_dir / "runs.json").read_text(encoding="utf-8")) if (ledger_dir / "runs.json").exists() else {}
    sessions, milestones = _load_jsonl(ledger_dir / "sessions.jsonl"), _load_jsonl(ledger_dir / "milestones.jsonl")
    by_run: dict[str, list[dict[str, Any]]] = {}
    for s in sessions: by_run.setdefault(s["run_id"], []).append(s)
    lines = ["# OSRS E2E Benchmark Scoreboard", "", "_Rendered deterministically from `ledger/sessions.jsonl` + `ledger/milestones.jsonl`. Run totals are `SUM(sessions)` only; percentages are computed at render time._", "", "## Run Totals & Cape Progress", "", "| Run | Chunks | Turns | Wall Min | Game Ticks | Cost USD | $/Turn | Deaths | Guard Int. | Vision | Verified Click % | Tool Err % | Quest Cape (QP/330) | Max Cape (Lvl/2376) | Total XP | Human-Assisted |", "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|"]
    for rid in sorted(set(runs.keys()) | set(by_run.keys())):
        rs = by_run.get(rid, [])
        turns, cost, gt, deaths = sum(r["turns"] for r in rs), sum(r["cost_usd"] for r in rs), sum(r["game_ticks"] for r in rs), sum(r["deaths"] for r in rs)
        vis, vc_ok, vc_att, terr, tcalls = sum(r["vision_calls"] for r in rs), sum(r["verified_clicks"] for r in rs), sum(r["click_attempts"] for r in rs), sum(r["tool_errors"] for r in rs), sum(r["tool_calls"] for r in rs)
        g_vals = [r["guard_interventions"] for r in rs if r["guard_interventions"] is not None]
        wall_m = sum(max(0.0, (_iso_epoch(r["end_ts"]) or 0) - (_iso_epoch(r["start_ts"]) or 0)) / 60.0 for r in rs if r["start_ts"] and r["end_ts"])
        vc_s = f"{100.0 * vc_ok / vc_att:.1f}% ({vc_ok}/{vc_att})" if vc_att else "n/a"
        er_s = f"{100.0 * terr / tcalls:.2f}% ({terr}/{tcalls})" if tcalls else "n/a"
        eqp = next((r["end_qp"] for r in reversed(rs) if r["end_qp"] is not None), None)
        etl = next((r["end_total_level"] for r in reversed(rs) if r["end_total_level"] is not None), None)
        etx = next((r["end_total_xp"] for r in reversed(rs) if r["end_total_xp"] is not None), None)
        qc_s = f"{eqp}/330 ({100.0*eqp/330:.1f}%)" if eqp is not None else "n/a"
        mc_s = f"{etl}/2376 ({100.0*etl/2376:.1f}%)" if etl is not None else "n/a"
        lines.append(f"| `{rid}` | {len(rs)} | {turns} | {wall_m:.1f} | {gt} | ${cost:.2f} | ${cost/turns if turns else 0:.4f} | {deaths} | {sum(g_vals) if g_vals else 'n/a'} | {vis} | {vc_s} | {er_s} | {qc_s} | {mc_s} | {etx if etx is not None else 'n/a'} | {sum(1 for r in rs if r['human_assisted'])} |")
    lines += ["", "## Milestones (Write-Once Cumulative Watermarks)", "", "| Run | Type | Milestone | Session | Turn | Cum Turns | Cum Ticks | Cum Cost | Cum Deaths | Human-Assisted |", "|---|---|---|---|---:|---:|---:|---:|---:|---|"]
    for m in milestones:
        cc = f"${m['cum_cost_usd']:.2f}" if m["cum_cost_usd"] is not None else "n/a"
        lines.append(f"| `{m['run_id']}` | `{m['milestone_type']}` | `{m['milestone_key']}` | `{m['session_id'] or 'n/a'}` | {m['turn_idx'] if m['turn_idx'] is not None else 'n/a'} | {m['cum_turns'] if m['cum_turns'] is not None else 'n/a'} | {m['cum_game_ticks'] if m['cum_game_ticks'] is not None else 'n/a'} | {cc} | {m['cum_deaths'] if m['cum_deaths'] is not None else 'n/a'} | `{m['human_assisted']}` |")
    if not milestones: lines.append("| _none_ | — | — | — | — | — | — | — | — | — |")
    lines += ["", "## Sessions (`ledger/sessions.jsonl`)", "", "| Run | Session | Final | Turns | Wall Min | Ticks | Cost | Deaths | VC % | Err % | Human |", "|---|---|---|---:|---:|---:|---:|---:|---:|---:|---|"]
    for r in sessions:
        wm = max(0.0, (_iso_epoch(r["end_ts"]) or 0) - (_iso_epoch(r["start_ts"]) or 0)) / 60.0 if r["start_ts"] and r["end_ts"] else 0.0
        vp = f"{100.0 * r['verified_clicks'] / r['click_attempts']:.1f}%" if r["click_attempts"] else "n/a"
        ep = f"{100.0 * r['tool_errors'] / r['tool_calls']:.1f}%" if r["tool_calls"] else "n/a"
        lines.append(f"| `{r['run_id']}` | `{r['session_id'][:34]}` | `{r['finalized']}` | {r['turns']} | {wm:.1f} | {r['game_ticks']} | ${r['cost_usd']:.2f} | {r['deaths']} | {vp} | {ep} | `{r['human_assisted']}` |")
    text = "\n".join(lines) + "\n"; _atomic_write(out_path, text); return text

def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="OSRS E2E Benchmark Ledger"); sub = p.add_subparsers(dest="cmd", required=True)
    ig = sub.add_parser("ingest"); ig.add_argument("--run-id", required=True); ig.add_argument("--session-file", type=Path, required=True)
    ig.add_argument("--harness-sha", default=None); ig.add_argument("--human-assisted", action="store_true")
    ig.add_argument("--guard-interventions", type=int, default=None); ig.add_argument("--ledger-dir", type=Path, default=LEDGER_DIR)
    rn = sub.add_parser("render"); rn.add_argument("--ledger-dir", type=Path, default=LEDGER_DIR); rn.add_argument("--out", type=Path, default=SCOREBOARD_PATH)
    args = p.parse_args(argv)
    if args.cmd == "ingest":
        row, _ = extract_session(args.session_file, args.run_id, harness_sha=args.harness_sha, human_assisted=args.human_assisted, guard_interventions=args.guard_interventions)
        upsert_ledger(args.ledger_dir, [row], runs_meta={args.run_id: {"start_ts": row["start_ts"]}})
        render_scoreboard(args.ledger_dir, args.ledger_dir.parent / "BENCHMARK_SCOREBOARD.md")
    elif args.cmd == "render": render_scoreboard(args.ledger_dir, args.out)
    return 0

if __name__ == "__main__": raise SystemExit(main())
