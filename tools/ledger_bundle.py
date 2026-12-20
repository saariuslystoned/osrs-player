#!/usr/bin/env python3
"""Charter v8.10 Stage 0: Atomic Versioned `state_ledger` Observation Bundle.

Eliminates redundant cloud read-only polling turns (`terminal:player`,
`terminal:inventory`, `terminal:bank`, `terminal:entities`) by returning a
compact, versioned observation + delta bundle with every runner receipt and
tool response.

Python 3.12+ standard library only.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence

_TOOLS_DIR = Path(__file__).resolve().parent
if str(_TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(_TOOLS_DIR))

DEFAULT_LEDGER_SUMMARY_PATH = Path(
    os.environ.get(
        "OSRS_LEDGER_SUMMARY_PATH",
        str(Path.home() / "Developer/_machine-runs/osrs-pi-player/ledger_live_summary.json"),
    )
)

_PRAYER_POT_RE = re.compile(
    r"^(prayer potion|super restore|blighted super restore|sanfew serum)\s*\((\d+)\)$",
    re.IGNORECASE,
)
_FOOD_HINTS = (
    "karambwan",
    "monkfish",
    "shark",
    "manta ray",
    "anglerfish",
    "swordfish",
    "lobster",
    "tuna potato",
    "bass",
    "salmon",
    "trout",
)


def option_text_hash(option_text: str) -> str:
    """Deterministic SHA-256 prefix hash for dialogue option text (Charter v8.10 §1)."""
    norm = " ".join(str(option_text or "").strip().lower().split())
    return hashlib.sha256(norm.encode("utf-8")).hexdigest()[:16]


def _extract_inventory_summary(items: Sequence[Mapping[str, Any]]) -> Dict[str, Any]:
    counts: Dict[str, int] = {}
    food_count = 0
    prayer_doses = 0
    gp = 0
    used_slots = 0
    for it in items:
        if not isinstance(it, Mapping):
            continue
        name = str(it.get("name") or "").strip()
        if not name:
            continue
        used_slots += 1
        qty = max(1, int(it.get("quantity") or it.get("qty") or 1))
        low = name.lower()
        counts[name] = counts.get(name, 0) + qty
        if low == "coins":
            gp += qty
        if not it.get("noted"):
            m = _PRAYER_POT_RE.match(name)
            if m:
                prayer_doses += int(m.group(2)) * qty
            actions = [str(a).strip().lower() for a in (it.get("actions") or []) if a]
            if ("eat" in actions or any(h in low for h in _FOOD_HINTS)) and "raw " not in low and "poison" not in low:
                food_count += qty
    return {
        "used_slots": used_slots,
        "free_slots": max(0, 28 - used_slots),
        "food_count": food_count,
        "prayer_doses": prayer_doses,
        "coins": gp,
        "counts": counts,
    }


def _read_ledger_version(summary_path: Path = DEFAULT_LEDGER_SUMMARY_PATH) -> int:
    try:
        if summary_path.is_file():
            data = json.loads(summary_path.read_text(encoding="utf-8"))
            if isinstance(data, Mapping) and data.get("plan_version") is not None:
                return int(data["plan_version"])
    except Exception:
        pass
    return 0


def _extract_nearby_summary(entities: Optional[Mapping[str, Any]], *, max_each: int = 4) -> Dict[str, List[str]]:
    if not isinstance(entities, Mapping):
        return {"npcs": [], "objects": []}
    npcs_out: List[str] = []
    seen_n: set[str] = set()
    for n in (entities.get("npcs") or []):
        if not isinstance(n, Mapping):
            continue
        nm = str(n.get("name") or "").strip()
        if not nm or nm.lower() in seen_n:
            continue
        seen_n.add(nm.lower())
        d = n.get("distance")
        npcs_out.append(f"{nm}@{int(d)}" if isinstance(d, (int, float)) else nm)
        if len(npcs_out) >= max_each:
            break
    objs_out: List[str] = []
    seen_o: set[str] = set()
    for o in (entities.get("objects") or []):
        if not isinstance(o, Mapping):
            continue
        nm = str(o.get("name") or "").strip()
        acts = [str(a).strip() for a in (o.get("actions") or []) if a and str(a).strip().lower() != "examine"]
        if not nm or not acts:
            continue
        key = f"{nm.lower()}:{acts[0].lower()}"
        if key in seen_o:
            continue
        seen_o.add(key)
        d = o.get("distance")
        tag = f"{nm}({acts[0]})"
        objs_out.append(f"{tag}@{int(d)}" if isinstance(d, (int, float)) else tag)
        if len(objs_out) >= max_each:
            break
    return {"npcs": npcs_out, "objects": objs_out}


def build_ledger_bundle(
    snap: Optional[Mapping[str, Any]],
    *,
    prev_bundle: Optional[Mapping[str, Any]] = None,
    entities: Optional[Mapping[str, Any]] = None,
    fencing_epoch: Optional[int] = None,
    ui_generation: Optional[int] = None,
    ledger_version: Optional[int] = None,
    summary_path: Path = DEFAULT_LEDGER_SUMMARY_PATH,
) -> Dict[str, Any]:
    """Build an atomic, versioned observation + delta bundle from a live RPC snapshot."""
    s = snap if isinstance(snap, Mapping) else {}
    pl = s.get("player") if isinstance(s.get("player"), Mapping) else {}
    cbt = s.get("combat") if isinstance(s.get("combat"), Mapping) else {}
    raw_inv = s.get("inventory") if isinstance(s.get("inventory"), list) else []
    inv_sum = _extract_inventory_summary(raw_inv)
    dlg = s.get("dialogue") if isinstance(s.get("dialogue"), Mapping) else {}
    bank = s.get("bank") if isinstance(s.get("bank"), Mapping) else {}
    modals = s.get("ui_modals") if isinstance(s.get("ui_modals"), Mapping) else {}

    tile_raw = pl.get("tile")
    tile = (
        [int(tile_raw[0]), int(tile_raw[1]), int(tile_raw[2]) if len(tile_raw) >= 3 else 0]
        if isinstance(tile_raw, (list, tuple)) and len(tile_raw) >= 2
        else None
    )
    lv = int(ledger_version) if ledger_version is not None else _read_ledger_version(summary_path)
    attackers = cbt.get("attackers") if isinstance(cbt.get("attackers"), list) else []
    bundle: Dict[str, Any] = {
        "schema": "osrs.ledger_bundle.v1",
        "ts_ms": int(time.time() * 1000),
        "ledger_version": lv,
        "tick": int(s.get("tick") or 0),
        "logged_in": bool(s.get("logged_in", True)),
        "fencing_epoch": int(fencing_epoch) if fencing_epoch is not None else None,
        "ui_generation": int(ui_generation) if ui_generation is not None else None,
        "tile": tile,
        "hp": pl.get("hp"),
        "max_hp": pl.get("max_hp"),
        "prayer": pl.get("prayer"),
        "max_prayer": pl.get("max_prayer"),
        "run_energy": pl.get("run_energy"),
        "in_combat": bool(cbt.get("in_combat")),
        "attackers": len(attackers),
        "dialogue_open": bool(dlg.get("open") or modals.get("dialogue_open")),
        "bank_open": bool(bank.get("open") or modals.get("bank_open")),
        "active_tab": s.get("active_tab"),
        "free_slots": inv_sum["free_slots"],
        "food_count": inv_sum["food_count"],
        "prayer_doses": inv_sum["prayer_doses"],
        "coins": inv_sum["coins"],
        "inv_counts": inv_sum["counts"],
    }
    if entities is not None:
        bundle["nearby"] = _extract_nearby_summary(entities)

    if isinstance(prev_bundle, Mapping):
        prev_counts = prev_bundle.get("inv_counts") if isinstance(prev_bundle.get("inv_counts"), Mapping) else {}
        cur_counts = inv_sum["counts"]
        added: Dict[str, int] = {}
        removed: Dict[str, int] = {}
        for k in set(prev_counts.keys()) | set(cur_counts.keys()):
            d = int(cur_counts.get(k, 0)) - int(prev_counts.get(k, 0))
            if d > 0:
                added[k] = d
            elif d < 0:
                removed[k] = -d
        delta: Dict[str, Any] = {
            "tick_delta": int(bundle["tick"]) - int(prev_bundle.get("tick") or 0),
            "tile_changed": bundle["tile"] != prev_bundle.get("tile"),
            "hp_delta": (
                int(bundle["hp"]) - int(prev_bundle["hp"])
                if isinstance(bundle["hp"], int) and isinstance(prev_bundle.get("hp"), int)
                else 0
            ),
            "prayer_delta": (
                int(bundle["prayer"]) - int(prev_bundle["prayer"])
                if isinstance(bundle["prayer"], int) and isinstance(prev_bundle.get("prayer"), int)
                else 0
            ),
            "inv_added": added,
            "inv_removed": removed,
            "dialogue_changed": bundle["dialogue_open"] != bool(prev_bundle.get("dialogue_open")),
            "bank_changed": bundle["bank_open"] != bool(prev_bundle.get("bank_open")),
        }
        bundle["delta"] = delta
    return bundle


def format_bundle_line(bundle: Mapping[str, Any]) -> str:
    """Format a single compact token-efficient status line for tool outputs."""
    tile = bundle.get("tile")
    tile_str = f"{tile[0]},{tile[1]},{tile[2]}" if isinstance(tile, list) and len(tile) >= 3 else "?"
    flags: List[str] = []
    if bundle.get("in_combat"):
        flags.append(f"COMBAT({bundle.get('attackers', 0)})")
    if bundle.get("dialogue_open"):
        flags.append("DLG")
    if bundle.get("bank_open"):
        flags.append("BANK")
    flag_part = f" flags={','.join(flags)}" if flags else ""
    ep_part = f" ep={bundle['fencing_epoch']}" if bundle.get("fencing_epoch") is not None else ""
    ui_part = f" ui={bundle['ui_generation']}" if bundle.get("ui_generation") is not None else ""
    near_parts: List[str] = []
    nearby = bundle.get("nearby")
    if isinstance(nearby, Mapping):
        if nearby.get("npcs"):
            near_parts.append("npcs=" + ",".join(str(x) for x in nearby["npcs"][:4]))
        if nearby.get("objects"):
            near_parts.append("objs=" + ",".join(str(x) for x in nearby["objects"][:4]))
    near_str = (" " + " ".join(near_parts)) if near_parts else ""
    return (
        f"[LEDGER_BUNDLE v={bundle.get('ledger_version', 0)} t={bundle.get('tick', 0)}"
        f"{ep_part}{ui_part} tile={tile_str} hp={bundle.get('hp')}/{bundle.get('max_hp')} "
        f"pray={bundle.get('prayer')}/{bundle.get('max_prayer')} free={bundle.get('free_slots')} "
        f"food={bundle.get('food_count')} pdose={bundle.get('prayer_doses')}{flag_part}{near_str}]"
    )


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Emit live versioned OSRS ledger observation bundle")
    parser.add_argument("--format", choices=("json", "line"), default="json")
    parser.add_argument("--with-nearby", action="store_true", help="Include compact top-4 nearby NPCs & interactive objects (radius=8)")
    args = parser.parse_args(argv)
    try:
        from . import cua_backend
    except ImportError:
        import cua_backend  # type: ignore[no-redef]
    rpc = cua_backend.RpcHttpClient(timeout=1.0)
    snap = rpc.snapshot()
    ents = None
    if args.with_nearby:
        try:
            ents = rpc.entities(radius=8) if hasattr(rpc, "entities") else rpc.get("/v1/entities?radius=8")
        except Exception:
            ents = None
    ep = cua_backend.get_fencing_epoch() if hasattr(cua_backend, "get_fencing_epoch") else None
    bundle = build_ledger_bundle(snap, entities=ents, fencing_epoch=ep)
    if args.format == "line":
        print(format_bundle_line(bundle))
    else:
        compact = {k: v for k, v in bundle.items() if k != "inv_counts"}
        print(json.dumps(compact))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
