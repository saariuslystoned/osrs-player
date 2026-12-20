#!/usr/bin/env python3
"""Authoritative SQLite WAL State Ledger for the Autonomous OSRS Player (Phase 2).

Replaces hand-edited prose state/budgets (CHECKPOINT.md / ROADMAP.md / SHOPPING.md)
with a typed, transactionally consistent SQLite WAL ledger reconciled from Layer-1
RuneLite RPC telemetry (`/v1/snapshot`, `/v1/bank`, `/v1/ge`, `/v1/vars`, quests).

Key Invariants:
  - Per-domain monotonic integer version counters (`domain_versions`).
  - `plan_version` (`domain_versions["plan"]`) increments ONLY on planning-material
    transitions:
      * skill level changes (never raw XP tick increments)
      * quest / diary / non-ephemeral varbit or varp changes
      * liquid GP changes > 10% OR >= 50,000 GP relative to the planning baseline
      * owned/equipped gear changes
      * reservation mutations (create / release / consume)
      * death or retreat events
    Per-tick heartbeats, position updates, vitals ticks, raw XP ticks, and ephemeral
    combat varbits NEVER bump `plan_version`.
  - Provenance and tick-based freshness checks (`is_fresh(domain, current_tick, ...)`).
  - Markdown output (`render_checkpoint_view()`) is strictly a generated,
    non-authoritative view.

Python 3.12+ stdlib + sqlite3 only.
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
import time
import urllib.request
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Iterator, List, Mapping, Optional, Sequence, Set, Tuple

DEFAULT_DB_PATH = Path(__file__).resolve().parent.parent / "ledger" / "state_ledger.sqlite3"
DEFAULT_MAX_AGE_TICKS = 5

# Liquidity change thresholds that trigger a planning-material version bump.
LIQUIDITY_SHOCK_PCT = 0.10
LIQUIDITY_SHOCK_ABS_GP = 50_000

# Combat/UI ephemeral varbits that fluctuate tick-to-tick and are NOT planning-material.
# (276=autocast spell, 3985-3987=Fairy Ring dials A/B/C, 4102=quick-prayer preset,
#  4103=quick-prayer active, 5983=combat tab, 6719=special attack orb, 8168=hitpoints orb)
EPHEMERAL_VARBITS = frozenset({276, 3985, 3986, 3987, 4102, 4103, 5983, 6719, 8168})

# Explicit event types that are always planning-material.
PLANNING_MATERIAL_EVENTS = frozenset({
    "death",
    "retreat",
    "quest_complete",
    "diary_complete",
    "level_up",
    "bank_shock_gt_10pct",
    "ge_fill",
    "gear_change",
    "reservation_change",
    "objective_inadmissible",
})

# Coin item ID in OSRS.
COINS_ITEM_ID = 995

# Core domains initialized on ledger creation.
CORE_DOMAINS: Tuple[str, ...] = (
    "plan",
    "tick",
    "vitals",
    "position",
    "skills",
    "quests",
    "vars",
    "inventory",
    "equipment",
    "bank",
    "ge",
    "liquidity",
    "gear",
    "reservations",
    "combat",
)

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS facts (
    domain TEXT NOT NULL,
    key TEXT NOT NULL,
    value_json TEXT NOT NULL,
    source TEXT NOT NULL,
    observed_tick INTEGER NOT NULL,
    observed_ts_ms INTEGER NOT NULL,
    ttl_ticks INTEGER,
    PRIMARY KEY (domain, key)
);

CREATE INDEX IF NOT EXISTS idx_facts_domain_tick
    ON facts (domain, observed_tick);

CREATE TABLE IF NOT EXISTS domain_versions (
    domain TEXT PRIMARY KEY,
    version INTEGER NOT NULL,
    updated_tick INTEGER NOT NULL,
    updated_ts_ms INTEGER NOT NULL,
    last_reason TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS reservations (
    reservation_id TEXT PRIMARY KEY,
    objective_id TEXT NOT NULL,
    resource_type TEXT NOT NULL CHECK (resource_type IN ('gp', 'item')),
    resource_key TEXT NOT NULL,
    amount INTEGER NOT NULL CHECK (amount >= 0),
    status TEXT NOT NULL CHECK (status IN ('active', 'released', 'consumed')),
    created_tick INTEGER NOT NULL,
    updated_tick INTEGER NOT NULL,
    updated_ts_ms INTEGER NOT NULL,
    metadata_json TEXT NOT NULL DEFAULT '{}'
);

CREATE INDEX IF NOT EXISTS idx_reservations_objective_status
    ON reservations (objective_id, status);

CREATE TABLE IF NOT EXISTS plans (
    plan_id TEXT PRIMARY KEY,
    plan_version INTEGER NOT NULL,
    source_plan_version INTEGER NOT NULL,
    trigger_event TEXT NOT NULL,
    objective_queue_json TEXT NOT NULL,
    budget_policy_json TEXT NOT NULL,
    read_set_versions_json TEXT NOT NULL DEFAULT '{}',
    created_tick INTEGER NOT NULL,
    created_ts_ms INTEGER NOT NULL,
    active INTEGER NOT NULL DEFAULT 1
);

CREATE INDEX IF NOT EXISTS idx_plans_active_created
    ON plans (active, created_ts_ms DESC);

CREATE TABLE IF NOT EXISTS events (
    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
    event_type TEXT NOT NULL,
    domain TEXT NOT NULL,
    tick INTEGER NOT NULL,
    ts_ms INTEGER NOT NULL,
    plan_version INTEGER NOT NULL,
    payload_json TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_events_type_tick
    ON events (event_type, tick);

CREATE INDEX IF NOT EXISTS idx_events_domain_tick
    ON events (domain, tick);
"""


def _now_ms() -> int:
    return int(time.time() * 1000)


def _canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def _safe_int(value: Any, default: Optional[int] = None) -> Optional[int]:
    if isinstance(value, bool) or value is None:
        return default
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    if isinstance(value, str):
        try:
            return int(value.strip())
        except ValueError:
            return default
    return default


def _extract_item_coins(items: Sequence[Mapping[str, Any]]) -> int:
    total = 0
    for item in items or []:
        if not isinstance(item, Mapping):
            continue
        item_id = _safe_int(item.get("id"))
        name = str(item.get("name") or "").strip().lower()
        if item_id == COINS_ITEM_ID or name == "coins":
            qty = _safe_int(item.get("quantity"), _safe_int(item.get("qty"), 1))
            if qty and qty > 0:
                total += qty
    return total


def _extract_ge_claimable_gp(ge_payload: Any) -> int:
    """Extract liquid/claimable GP from GE offers payload without double-counting."""
    if not isinstance(ge_payload, Mapping):
        if isinstance(ge_payload, Sequence) and not isinstance(ge_payload, (str, bytes)):
            offers = ge_payload
        else:
            return 0
    else:
        direct = _safe_int(ge_payload.get("claimable_gp"))
        if direct is not None and direct >= 0:
            return direct
        offers = ge_payload.get("offers") or ge_payload.get("slots") or []

    total = 0
    for offer in offers:
        if not isinstance(offer, Mapping):
            continue
        claimable = _safe_int(offer.get("claimable_gp"), 0) or 0
        if claimable > 0:
            total += claimable
    return total


def _normalize_item_list(raw_items: Any) -> List[Dict[str, Any]]:
    if not isinstance(raw_items, Sequence) or isinstance(raw_items, (str, bytes)):
        return []
    out: List[Dict[str, Any]] = []
    for item in raw_items:
        if not isinstance(item, Mapping):
            continue
        name = str(item.get("name") or "").strip()
        item_id = _safe_int(item.get("id"))
        qty = _safe_int(item.get("quantity"), _safe_int(item.get("qty"), 1))
        if qty is None or qty <= 0:
            continue
        entry: Dict[str, Any] = {
            "id": item_id,
            "name": name,
            "quantity": qty,
            "noted": bool(item.get("noted", False)),
        }
        if item.get("slot") is not None:
            entry["slot"] = item.get("slot")
        if item.get("actions"):
            entry["actions"] = [str(a) for a in item["actions"] if a]
        if item.get("slot_box") is not None:
            entry["slot_box"] = item.get("slot_box")
        out.append(entry)
    return out


def _normalize_equipment(raw_equipment: Any) -> List[Dict[str, Any]]:
    """Normalize equipment whether passed as a list of items or slot->item dict."""
    if isinstance(raw_equipment, Mapping):
        items: List[Dict[str, Any]] = []
        for slot_name, val in sorted(raw_equipment.items()):
            if isinstance(val, Mapping):
                entry = dict(val)
                entry.setdefault("slot", str(slot_name))
                items.append(entry)
            elif isinstance(val, str) and val.strip():
                items.append({"slot": str(slot_name), "name": val.strip(), "quantity": 1})
        return _normalize_item_list(items)
    return _normalize_item_list(raw_equipment)


def _gear_signature(equipment: Sequence[Mapping[str, Any]]) -> List[Tuple[str, str]]:
    """Stable canonical signature of worn equipment (slot + lowercase item name)."""
    sig: List[Tuple[str, str]] = []
    for item in equipment:
        slot = str(item.get("slot") or "").strip().lower()
        name = str(item.get("name") or "").strip().lower()
        if name:
            sig.append((slot, name))
    sig.sort()
    return sig


def _is_material_liquidity_change(baseline_gp: Optional[int], new_gp: int) -> bool:
    """Return True iff liquid GP shifted > 10% or >= 50,000 GP from planning baseline."""
    if baseline_gp is None:
        return True
    delta = abs(new_gp - baseline_gp)
    if delta == 0:
        return False
    if delta >= LIQUIDITY_SHOCK_ABS_GP:
        return True
    if baseline_gp > 0 and (delta / float(baseline_gp)) > LIQUIDITY_SHOCK_PCT:
        return True
    return False


@dataclass(frozen=True)
class FactRecord:
    domain: str
    key: str
    value: Any
    source: str
    observed_tick: int
    observed_ts_ms: int
    ttl_ticks: Optional[int]


class StateLedger:
    """Authoritative SQLite WAL state ledger with per-domain versioning."""

    def __init__(self, db_path: Path | str = DEFAULT_DB_PATH) -> None:
        self.db_path = Path(db_path) if str(db_path) != ":memory:" else Path(":memory:")
        self._is_memory = str(db_path) == ":memory:"
        if not self._is_memory:
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(
            ":memory:" if self._is_memory else str(self.db_path),
            timeout=10.0,
            isolation_level=None,  # explicit transaction control
            check_same_thread=False,
        )
        self._conn.row_factory = sqlite3.Row
        self._configure_pragmas()
        self._init_schema()

    def _configure_pragmas(self) -> None:
        if not self._is_memory:
            self._conn.execute("PRAGMA journal_mode=WAL;")
        self._conn.execute("PRAGMA synchronous=NORMAL;")
        self._conn.execute("PRAGMA foreign_keys=ON;")
        self._conn.execute("PRAGMA busy_timeout=5000;")

    def _init_schema(self) -> None:
        now = _now_ms()
        # executescript() implicitly commits any open transaction in sqlite3.
        self._conn.executescript(_SCHEMA_SQL)
        with self._transaction():
            for domain in CORE_DOMAINS:
                self._conn.execute(
                    """
                    INSERT OR IGNORE INTO domain_versions
                        (domain, version, updated_tick, updated_ts_ms, last_reason)
                    VALUES (?, 0, 0, ?, 'init')
                    """,
                    (domain, now),
                )

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        if self._conn.in_transaction:
            yield self._conn
            return
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            yield self._conn
            self._conn.execute("COMMIT")
        except Exception:
            if self._conn.in_transaction:
                self._conn.execute("ROLLBACK")
            raise

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> "StateLedger":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def journal_mode(self) -> str:
        row = self._conn.execute("PRAGMA journal_mode;").fetchone()
        return str(row[0]).lower() if row else ""

    # ------------------------------------------------------------------
    # Domain version helpers
    # ------------------------------------------------------------------
    def get_domain_version(self, domain: str) -> int:
        row = self._conn.execute(
            "SELECT version FROM domain_versions WHERE domain = ?",
            (domain,),
        ).fetchone()
        return int(row["version"]) if row is not None else 0

    def get_all_domain_versions(self) -> Dict[str, int]:
        rows = self._conn.execute(
            "SELECT domain, version FROM domain_versions ORDER BY domain"
        ).fetchall()
        return {str(r["domain"]): int(r["version"]) for r in rows}

    def _bump_domain_version(
        self,
        domain: str,
        *,
        tick: int,
        ts_ms: int,
        reason: str,
    ) -> int:
        self._conn.execute(
            """
            INSERT INTO domain_versions (domain, version, updated_tick, updated_ts_ms, last_reason)
            VALUES (?, 1, ?, ?, ?)
            ON CONFLICT(domain) DO UPDATE SET
                version = version + 1,
                updated_tick = excluded.updated_tick,
                updated_ts_ms = excluded.updated_ts_ms,
                last_reason = excluded.last_reason
            """,
            (domain, tick, ts_ms, reason),
        )
        return self.get_domain_version(domain)

    # ------------------------------------------------------------------
    # Fact CRUD & Freshness
    # ------------------------------------------------------------------
    def _upsert_fact(
        self,
        domain: str,
        key: str,
        value: Any,
        *,
        source: str,
        observed_tick: int,
        observed_ts_ms: int,
        ttl_ticks: Optional[int] = None,
    ) -> None:
        self._conn.execute(
            """
            INSERT INTO facts
                (domain, key, value_json, source, observed_tick, observed_ts_ms, ttl_ticks)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(domain, key) DO UPDATE SET
                value_json = excluded.value_json,
                source = excluded.source,
                observed_tick = excluded.observed_tick,
                observed_ts_ms = excluded.observed_ts_ms,
                ttl_ticks = excluded.ttl_ticks
            """,
            (domain, key, _canonical_json(value), source, observed_tick, observed_ts_ms, ttl_ticks),
        )

    def put_fact(
        self,
        domain: str,
        key: str,
        value: Any,
        *,
        source: str,
        observed_tick: int,
        observed_ts_ms: Optional[int] = None,
        ttl_ticks: Optional[int] = None,
        bump_domain: bool = True,
        bump_plan_reason: Optional[str] = None,
    ) -> int:
        ts_ms = observed_ts_ms if observed_ts_ms is not None else _now_ms()
        with self._transaction():
            self._upsert_fact(
                domain,
                key,
                value,
                source=source,
                observed_tick=observed_tick,
                observed_ts_ms=ts_ms,
                ttl_ticks=ttl_ticks,
            )
            if bump_domain:
                self._bump_domain_version(domain, tick=observed_tick, ts_ms=ts_ms, reason=f"put:{key}")
            if bump_plan_reason:
                pv = self._bump_domain_version(
                    "plan", tick=observed_tick, ts_ms=ts_ms, reason=bump_plan_reason
                )
                self._append_event(
                    "plan_version_bump",
                    domain,
                    tick=observed_tick,
                    ts_ms=ts_ms,
                    plan_version=pv,
                    payload={"reason": bump_plan_reason, "key": key},
                )
            return self.get_domain_version("plan")

    def get_fact(self, domain: str, key: str) -> Optional[FactRecord]:
        row = self._conn.execute(
            """
            SELECT domain, key, value_json, source, observed_tick, observed_ts_ms, ttl_ticks
            FROM facts
            WHERE domain = ? AND key = ?
            """,
            (domain, key),
        ).fetchone()
        if row is None:
            return None
        return FactRecord(
            domain=str(row["domain"]),
            key=str(row["key"]),
            value=json.loads(row["value_json"]),
            source=str(row["source"]),
            observed_tick=int(row["observed_tick"]),
            observed_ts_ms=int(row["observed_ts_ms"]),
            ttl_ticks=int(row["ttl_ticks"]) if row["ttl_ticks"] is not None else None,
        )

    def get_fact_value(self, domain: str, key: str, default: Any = None) -> Any:
        rec = self.get_fact(domain, key)
        return default if rec is None else rec.value

    def get_domain_facts(self, domain: str) -> Dict[str, FactRecord]:
        rows = self._conn.execute(
            """
            SELECT domain, key, value_json, source, observed_tick, observed_ts_ms, ttl_ticks
            FROM facts
            WHERE domain = ?
            ORDER BY key
            """,
            (domain,),
        ).fetchall()
        return {
            str(r["key"]): FactRecord(
                domain=str(r["domain"]),
                key=str(r["key"]),
                value=json.loads(r["value_json"]),
                source=str(r["source"]),
                observed_tick=int(r["observed_tick"]),
                observed_ts_ms=int(r["observed_ts_ms"]),
                ttl_ticks=int(r["ttl_ticks"]) if r["ttl_ticks"] is not None else None,
            )
            for r in rows
        }

    def get_domain_freshness(
        self,
        domain: str,
        current_tick: int,
        max_age_ticks: int = DEFAULT_MAX_AGE_TICKS,
    ) -> Dict[str, Any]:
        """Return structured provenance and freshness report for a domain."""
        if current_tick < 0 or max_age_ticks < 0:
            return {
                "fresh": False,
                "domain": domain,
                "observed_tick": None,
                "age_ticks": None,
                "max_age_ticks": max_age_ticks,
                "source": None,
                "reason": "invalid_tick_argument",
            }
        row = self._conn.execute(
            """
            SELECT MAX(observed_tick) AS latest_tick,
                   MIN(ttl_ticks) AS strictest_ttl,
                   MAX(observed_ts_ms) AS latest_ts_ms
            FROM facts
            WHERE domain = ?
            """,
            (domain,),
        ).fetchone()
        if row is None or row["latest_tick"] is None:
            return {
                "fresh": False,
                "domain": domain,
                "observed_tick": None,
                "age_ticks": None,
                "max_age_ticks": max_age_ticks,
                "source": None,
                "reason": "domain_missing",
            }
        observed_tick = int(row["latest_tick"])
        strictest_ttl = int(row["strictest_ttl"]) if row["strictest_ttl"] is not None else None
        effective_max_age = (
            min(max_age_ticks, strictest_ttl) if strictest_ttl is not None else max_age_ticks
        )
        age = current_tick - observed_tick
        src_row = self._conn.execute(
            "SELECT source FROM facts WHERE domain = ? AND observed_tick = ? LIMIT 1",
            (domain, observed_tick),
        ).fetchone()
        source = str(src_row["source"]) if src_row is not None else None
        if age < 0:
            return {
                "fresh": False,
                "domain": domain,
                "observed_tick": observed_tick,
                "age_ticks": age,
                "max_age_ticks": effective_max_age,
                "source": source,
                "reason": "observed_tick_in_future",
            }
        fresh = age <= effective_max_age
        return {
            "fresh": fresh,
            "domain": domain,
            "observed_tick": observed_tick,
            "age_ticks": age,
            "max_age_ticks": effective_max_age,
            "source": source,
            "reason": "ok" if fresh else "stale",
        }

    def is_fresh(
        self,
        domain: str,
        current_tick: int,
        max_age_ticks: int = DEFAULT_MAX_AGE_TICKS,
    ) -> bool:
        """Fail-closed freshness check for a ledger domain."""
        return bool(self.get_domain_freshness(domain, current_tick, max_age_ticks)["fresh"])

    # ------------------------------------------------------------------
    # Audit events
    # ------------------------------------------------------------------
    def _append_event(
        self,
        event_type: str,
        domain: str,
        *,
        tick: int,
        ts_ms: int,
        plan_version: int,
        payload: Mapping[str, Any],
    ) -> int:
        cur = self._conn.execute(
            """
            INSERT INTO events (event_type, domain, tick, ts_ms, plan_version, payload_json)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (event_type, domain, tick, ts_ms, plan_version, _canonical_json(dict(payload))),
        )
        return int(cur.lastrowid or 0)

    def record_event(
        self,
        event_type: str,
        domain: str,
        *,
        tick: int,
        payload: Optional[Mapping[str, Any]] = None,
        bump_plan: Optional[bool] = None,
        ts_ms: Optional[int] = None,
    ) -> int:
        """Append an audit event; bumps `plan_version` only if planning-material."""
        now = ts_ms if ts_ms is not None else _now_ms()
        should_bump = (
            bump_plan if bump_plan is not None else (event_type in PLANNING_MATERIAL_EVENTS)
        )
        with self._transaction():
            if should_bump:
                self._bump_domain_version(domain, tick=tick, ts_ms=now, reason=event_type)
                pv = self._bump_domain_version("plan", tick=tick, ts_ms=now, reason=event_type)
            else:
                pv = self.get_domain_version("plan")
            return self._append_event(
                event_type,
                domain,
                tick=tick,
                ts_ms=now,
                plan_version=pv,
                payload=payload or {},
            )

    def list_events(
        self,
        *,
        limit: int = 50,
        event_type: Optional[str] = None,
        domain: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        clauses: List[str] = []
        params: List[Any] = []
        if event_type:
            clauses.append("event_type = ?")
            params.append(event_type)
        if domain:
            clauses.append("domain = ?")
            params.append(domain)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(max(1, int(limit)))
        rows = self._conn.execute(
            f"""
            SELECT event_id, event_type, domain, tick, ts_ms, plan_version, payload_json
            FROM events
            {where}
            ORDER BY event_id DESC
            LIMIT ?
            """,
            params,
        ).fetchall()
        return [
            {
                "event_id": int(r["event_id"]),
                "event_type": str(r["event_type"]),
                "domain": str(r["domain"]),
                "tick": int(r["tick"]),
                "ts_ms": int(r["ts_ms"]),
                "plan_version": int(r["plan_version"]),
                "payload": json.loads(r["payload_json"]),
            }
            for r in rows
        ]

    # ------------------------------------------------------------------
    # Benign tick / heartbeat updates (NEVER bump plan_version)
    # ------------------------------------------------------------------
    def record_heartbeat(
        self,
        tick: int,
        *,
        source: str = "rpc_heartbeat",
        player_tile: Optional[Sequence[int]] = None,
        hp: Optional[int] = None,
        prayer: Optional[int] = None,
        ts_ms: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Record a per-tick heartbeat/position update without bumping `plan_version`."""
        now = ts_ms if ts_ms is not None else _now_ms()
        with self._transaction():
            self._upsert_fact(
                "tick",
                "current_tick",
                int(tick),
                source=source,
                observed_tick=int(tick),
                observed_ts_ms=now,
                ttl_ticks=DEFAULT_MAX_AGE_TICKS,
            )
            tv = self._bump_domain_version("tick", tick=int(tick), ts_ms=now, reason="heartbeat")
            if player_tile is not None and len(player_tile) >= 2:
                tile_list = [
                    int(player_tile[0]),
                    int(player_tile[1]),
                    int(player_tile[2]) if len(player_tile) >= 3 else 0,
                ]
                self._upsert_fact(
                    "position",
                    "world_point",
                    tile_list,
                    source=source,
                    observed_tick=int(tick),
                    observed_ts_ms=now,
                    ttl_ticks=DEFAULT_MAX_AGE_TICKS,
                )
                self._bump_domain_version("position", tick=int(tick), ts_ms=now, reason="heartbeat")
            if hp is not None or prayer is not None:
                prev_vitals = self.get_fact_value("vitals", "player", {})
                if not isinstance(prev_vitals, dict):
                    prev_vitals = {}
                updated = dict(prev_vitals)
                if hp is not None:
                    updated["hp"] = int(hp)
                if prayer is not None:
                    updated["prayer"] = int(prayer)
                self._upsert_fact(
                    "vitals",
                    "player",
                    updated,
                    source=source,
                    observed_tick=int(tick),
                    observed_ts_ms=now,
                    ttl_ticks=DEFAULT_MAX_AGE_TICKS,
                )
                self._bump_domain_version("vitals", tick=int(tick), ts_ms=now, reason="heartbeat")
            return {
                "tick": int(tick),
                "tick_version": tv,
                "plan_version": self.get_domain_version("plan"),
            }

    # ------------------------------------------------------------------
    # Reservations (planning-material)
    # ------------------------------------------------------------------
    def create_reservation(
        self,
        objective_id: str,
        resource_type: str,
        resource_key: str,
        amount: int,
        *,
        tick: int,
        reservation_id: Optional[str] = None,
        metadata: Optional[Mapping[str, Any]] = None,
        ts_ms: Optional[int] = None,
    ) -> str:
        if resource_type not in ("gp", "item"):
            raise ValueError(f"Unsupported resource_type: {resource_type!r}")
        if amount < 0:
            raise ValueError("Reservation amount must be >= 0")
        rid = reservation_id or f"res_{uuid.uuid4().hex[:12]}"
        now = ts_ms if ts_ms is not None else _now_ms()
        with self._transaction():
            self._conn.execute(
                """
                INSERT INTO reservations
                    (reservation_id, objective_id, resource_type, resource_key, amount,
                     status, created_tick, updated_tick, updated_ts_ms, metadata_json)
                VALUES (?, ?, ?, ?, ?, 'active', ?, ?, ?, ?)
                """,
                (
                    rid,
                    objective_id,
                    resource_type,
                    resource_key,
                    int(amount),
                    int(tick),
                    int(tick),
                    now,
                    _canonical_json(dict(metadata or {})),
                ),
            )
            self._bump_domain_version("reservations", tick=int(tick), ts_ms=now, reason="create")
            pv = self._bump_domain_version(
                "plan", tick=int(tick), ts_ms=now, reason=f"reservation_create:{objective_id}"
            )
            self._append_event(
                "reservation_change",
                "reservations",
                tick=int(tick),
                ts_ms=now,
                plan_version=pv,
                payload={
                    "op": "create",
                    "reservation_id": rid,
                    "objective_id": objective_id,
                    "resource_type": resource_type,
                    "resource_key": resource_key,
                    "amount": int(amount),
                },
            )
        return rid

    def release_reservation(
        self,
        reservation_id: str,
        *,
        tick: int,
        status: str = "released",
        ts_ms: Optional[int] = None,
    ) -> bool:
        if status not in ("released", "consumed"):
            raise ValueError(f"Invalid terminal reservation status: {status!r}")
        now = ts_ms if ts_ms is not None else _now_ms()
        with self._transaction():
            cur = self._conn.execute(
                """
                UPDATE reservations
                SET status = ?, updated_tick = ?, updated_ts_ms = ?
                WHERE reservation_id = ? AND status = 'active'
                """,
                (status, int(tick), now, reservation_id),
            )
            if cur.rowcount == 0:
                return False
            self._bump_domain_version("reservations", tick=int(tick), ts_ms=now, reason=status)
            pv = self._bump_domain_version(
                "plan", tick=int(tick), ts_ms=now, reason=f"reservation_{status}:{reservation_id}"
            )
            self._append_event(
                "reservation_change",
                "reservations",
                tick=int(tick),
                ts_ms=now,
                plan_version=pv,
                payload={"op": status, "reservation_id": reservation_id},
            )
            return True

    def list_reservations(
        self,
        *,
        objective_id: Optional[str] = None,
        status: Optional[str] = "active",
    ) -> List[Dict[str, Any]]:
        clauses: List[str] = []
        params: List[Any] = []
        if objective_id is not None:
            clauses.append("objective_id = ?")
            params.append(objective_id)
        if status is not None:
            clauses.append("status = ?")
            params.append(status)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        rows = self._conn.execute(
            f"""
            SELECT reservation_id, objective_id, resource_type, resource_key, amount,
                   status, created_tick, updated_tick, updated_ts_ms, metadata_json
            FROM reservations
            {where}
            ORDER BY created_tick ASC, reservation_id ASC
            """,
            params,
        ).fetchall()
        return [
            {
                "reservation_id": str(r["reservation_id"]),
                "objective_id": str(r["objective_id"]),
                "resource_type": str(r["resource_type"]),
                "resource_key": str(r["resource_key"]),
                "amount": int(r["amount"]),
                "status": str(r["status"]),
                "created_tick": int(r["created_tick"]),
                "updated_tick": int(r["updated_tick"]),
                "updated_ts_ms": int(r["updated_ts_ms"]),
                "metadata": json.loads(r["metadata_json"]),
            }
            for r in rows
        ]

    def get_reserved_gp(self) -> int:
        row = self._conn.execute(
            """
            SELECT COALESCE(SUM(amount), 0) AS total
            FROM reservations
            WHERE resource_type = 'gp' AND status = 'active'
            """
        ).fetchone()
        return int(row["total"]) if row is not None else 0

    # ------------------------------------------------------------------
    # Plans (version-stamped optimistic concurrency)
    # ------------------------------------------------------------------
    def save_plan(
        self,
        plan_id: str,
        *,
        source_plan_version: int,
        trigger_event: str,
        objective_queue: Sequence[Mapping[str, Any]],
        budget_policy: Mapping[str, Any],
        tick: int,
        read_set_versions: Optional[Mapping[str, int]] = None,
        ts_ms: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Atomically commit a version-stamped plan iff `source_plan_version` matches."""
        now = ts_ms if ts_ms is not None else _now_ms()
        with self._transaction():
            current_pv = self.get_domain_version("plan")
            if int(source_plan_version) != current_pv:
                self._append_event(
                    "plan_rejected_stale",
                    "plan",
                    tick=int(tick),
                    ts_ms=now,
                    plan_version=current_pv,
                    payload={
                        "plan_id": plan_id,
                        "trigger_event": trigger_event,
                        "source_plan_version": int(source_plan_version),
                        "current_plan_version": current_pv,
                    },
                )
                return {
                    "accepted": False,
                    "reason": "stale_plan_version",
                    "plan_id": plan_id,
                    "source_plan_version": int(source_plan_version),
                    "current_plan_version": current_pv,
                }
            self._conn.execute("UPDATE plans SET active = 0 WHERE active = 1")
            self._conn.execute(
                """
                INSERT INTO plans
                    (plan_id, plan_version, source_plan_version, trigger_event,
                     objective_queue_json, budget_policy_json, read_set_versions_json,
                     created_tick, created_ts_ms, active)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1)
                """,
                (
                    plan_id,
                    current_pv,
                    int(source_plan_version),
                    trigger_event,
                    _canonical_json(list(objective_queue)),
                    _canonical_json(dict(budget_policy)),
                    _canonical_json(dict(read_set_versions or {})),
                    int(tick),
                    now,
                ),
            )
            self._append_event(
                "plan_committed",
                "plan",
                tick=int(tick),
                ts_ms=now,
                plan_version=current_pv,
                payload={
                    "plan_id": plan_id,
                    "trigger_event": trigger_event,
                    "source_plan_version": int(source_plan_version),
                    "objective_count": len(objective_queue),
                },
            )
            return {
                "accepted": True,
                "reason": "committed",
                "plan_id": plan_id,
                "plan_version": current_pv,
                "source_plan_version": int(source_plan_version),
                "current_plan_version": current_pv,
            }

    def get_active_plan(self) -> Optional[Dict[str, Any]]:
        row = self._conn.execute(
            """
            SELECT plan_id, plan_version, source_plan_version, trigger_event,
                   objective_queue_json, budget_policy_json, read_set_versions_json,
                   created_tick, created_ts_ms
            FROM plans
            WHERE active = 1
            ORDER BY created_ts_ms DESC
            LIMIT 1
            """
        ).fetchone()
        if row is None:
            return None
        return {
            "plan_id": str(row["plan_id"]),
            "plan_version": int(row["plan_version"]),
            "source_plan_version": int(row["source_plan_version"]),
            "trigger_event": str(row["trigger_event"]),
            "objective_queue": json.loads(row["objective_queue_json"]),
            "budget_policy": json.loads(row["budget_policy_json"]),
            "read_set_versions": json.loads(row["read_set_versions_json"]),
            "created_tick": int(row["created_tick"]),
            "created_ts_ms": int(row["created_ts_ms"]),
        }

    # ------------------------------------------------------------------
    # Layer-1 RPC Snapshot Reconciliation
    # ------------------------------------------------------------------
    def reconcile_rpc_snapshot(
        self,
        snap: Mapping[str, Any],
        *,
        bank: Optional[Any] = None,
        ge: Optional[Any] = None,
        vars_payload: Optional[Mapping[str, Any]] = None,
        quests: Optional[Mapping[str, Any]] = None,
        source: str = "rpc_snapshot",
        observed_ts_ms: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Reconcile a Layer-1 RuneLite RPC snapshot and auxiliary payloads atomically.

        Updates facts & per-domain versions. Increments `plan_version` ONLY if a
        planning-material transition occurred (skill level change, quest/non-ephemeral
        varbit change, liquid GP shock > 10% or >= 50k, gear change, or death).
        """
        if not isinstance(snap, Mapping):
            raise ValueError("snap must be a mapping")
        now = observed_ts_ms if observed_ts_ms is not None else _now_ms()
        tick = _safe_int(snap.get("tick"))
        if tick is None:
            prev_tick = self.get_fact_value("tick", "current_tick", 0)
            tick = int(prev_tick) if isinstance(prev_tick, int) else 0

        updated_domains: Set[str] = set()
        plan_bump_reasons: List[str] = []

        with self._transaction():
            # 1. Tick domain (non-planning)
            self._upsert_fact(
                "tick",
                "current_tick",
                tick,
                source=source,
                observed_tick=tick,
                observed_ts_ms=now,
                ttl_ticks=DEFAULT_MAX_AGE_TICKS,
            )
            self._bump_domain_version("tick", tick=tick, ts_ms=now, reason="reconcile")
            updated_domains.add("tick")

            # 2. Vitals & Position (non-planning, EXCEPT HP >0 -> 0 death transition)
            player = snap.get("player") if isinstance(snap.get("player"), Mapping) else {}
            logged_in = snap.get("logged_in")
            hp = _safe_int(player.get("hp"), _safe_int(snap.get("hp")))
            max_hp = _safe_int(player.get("max_hp"), _safe_int(snap.get("max_hp")))
            prayer = _safe_int(player.get("prayer"), _safe_int(snap.get("prayer")))
            max_prayer = _safe_int(player.get("max_prayer"), _safe_int(snap.get("max_prayer")))
            run_energy = _safe_int(player.get("run_energy"), _safe_int(snap.get("run_energy")))

            prev_vitals = self.get_fact_value("vitals", "player", {})
            prev_hp = _safe_int(prev_vitals.get("hp")) if isinstance(prev_vitals, Mapping) else None
            vitals_doc: Dict[str, Any] = {
                "logged_in": bool(logged_in) if logged_in is not None else True,
                "hp": hp,
                "max_hp": max_hp,
                "prayer": prayer,
                "max_prayer": max_prayer,
                "run_energy": run_energy,
                "in_combat": bool(player.get("in_combat", snap.get("in_combat", False))),
            }
            self._upsert_fact(
                "vitals",
                "player",
                vitals_doc,
                source=source,
                observed_tick=tick,
                observed_ts_ms=now,
                ttl_ticks=DEFAULT_MAX_AGE_TICKS,
            )
            self._bump_domain_version("vitals", tick=tick, ts_ms=now, reason="reconcile")
            updated_domains.add("vitals")

            # Detect live death transition (HP > 0 -> 0 while logged in with max_hp > 0).
            if (
                vitals_doc["logged_in"]
                and prev_hp is not None
                and prev_hp > 0
                and hp == 0
                and (max_hp is None or max_hp > 0)
            ):
                last_death_tick = self.get_fact_value("combat", "last_death_tick")
                if not isinstance(last_death_tick, int) or (tick - last_death_tick) >= 15:
                    self._upsert_fact(
                        "combat",
                        "last_death_tick",
                        tick,
                        source=source,
                        observed_tick=tick,
                        observed_ts_ms=now,
                    )
                    self._bump_domain_version("combat", tick=tick, ts_ms=now, reason="death")
                    updated_domains.add("combat")
                    plan_bump_reasons.append("death")

            world_point = player.get("world_point") or snap.get("world_point") or snap.get("player_tile")
            if isinstance(world_point, Sequence) and not isinstance(world_point, (str, bytes)) and len(world_point) >= 2:
                tile_list = [
                    int(world_point[0]),
                    int(world_point[1]),
                    int(world_point[2]) if len(world_point) >= 3 else 0,
                ]
                self._upsert_fact(
                    "position",
                    "world_point",
                    tile_list,
                    source=source,
                    observed_tick=tick,
                    observed_ts_ms=now,
                    ttl_ticks=DEFAULT_MAX_AGE_TICKS,
                )
                self._bump_domain_version("position", tick=tick, ts_ms=now, reason="reconcile")
                updated_domains.add("position")

            # 3. Skills (planning-material ONLY on level changes, NEVER raw XP ticks)
            raw_skills = snap.get("skills")
            if isinstance(raw_skills, Mapping):
                prev_levels = self.get_fact_value("skills", "levels", {})
                if not isinstance(prev_levels, Mapping):
                    prev_levels = {}
                new_levels: Dict[str, int] = dict(prev_levels)
                new_xp: Dict[str, int] = dict(self.get_fact_value("skills", "xp", {}) or {})
                level_changed_skills: List[str] = []
                for skill_name, skill_val in raw_skills.items():
                    sname = str(skill_name)
                    if isinstance(skill_val, Mapping):
                        lvl = _safe_int(
                            skill_val.get("real_level"),
                            _safe_int(skill_val.get("level")),
                        )
                        xp = _safe_int(skill_val.get("xp"))
                    else:
                        lvl = _safe_int(skill_val)
                        xp = None
                    if lvl is not None:
                        if prev_levels.get(sname) != lvl:
                            level_changed_skills.append(sname)
                        new_levels[sname] = lvl
                    if xp is not None:
                        new_xp[sname] = xp
                self._upsert_fact(
                    "skills",
                    "levels",
                    new_levels,
                    source=source,
                    observed_tick=tick,
                    observed_ts_ms=now,
                )
                self._upsert_fact(
                    "skills",
                    "xp",
                    new_xp,
                    source=source,
                    observed_tick=tick,
                    observed_ts_ms=now,
                )
                self._bump_domain_version("skills", tick=tick, ts_ms=now, reason="reconcile")
                updated_domains.add("skills")
                if level_changed_skills:
                    plan_bump_reasons.append(f"skills_level:{','.join(sorted(level_changed_skills))}")

            # 4. Inventory (freshness domain; consumables never bump plan_version)
            raw_inventory = snap.get("inventory")
            inv_gp: Optional[int] = None
            if raw_inventory is not None:
                norm_inv = _normalize_item_list(raw_inventory)
                inv_gp = _extract_item_coins(norm_inv)
                self._upsert_fact(
                    "inventory",
                    "items",
                    norm_inv,
                    source=source,
                    observed_tick=tick,
                    observed_ts_ms=now,
                    ttl_ticks=DEFAULT_MAX_AGE_TICKS,
                )
                self._bump_domain_version("inventory", tick=tick, ts_ms=now, reason="reconcile")
                updated_domains.add("inventory")

            # 5. Equipment & Gear (gear signature change bumps plan_version)
            raw_equipment = snap.get("equipment")
            if raw_equipment is not None:
                norm_eq = _normalize_equipment(raw_equipment)
                self._upsert_fact(
                    "equipment",
                    "items",
                    norm_eq,
                    source=source,
                    observed_tick=tick,
                    observed_ts_ms=now,
                    ttl_ticks=DEFAULT_MAX_AGE_TICKS,
                )
                self._bump_domain_version("equipment", tick=tick, ts_ms=now, reason="reconcile")
                updated_domains.add("equipment")

                new_gear_sig = _gear_signature(norm_eq)
                prev_gear_sig = self.get_fact_value("gear", "equipped_signature")
                if prev_gear_sig != [list(pair) for pair in new_gear_sig]:
                    self._upsert_fact(
                        "gear",
                        "equipped_signature",
                        [list(pair) for pair in new_gear_sig],
                        source=source,
                        observed_tick=tick,
                        observed_ts_ms=now,
                    )
                    self._bump_domain_version("gear", tick=tick, ts_ms=now, reason="gear_change")
                    updated_domains.add("gear")
                    plan_bump_reasons.append("gear_change")

            # 6. Bank payload (optional; if passed and open, updates bank + bank_liquid_gp)
            bank_gp: Optional[int] = None
            bank_is_open = not (isinstance(bank, Mapping) and bank.get("open") is False)
            if bank is not None and bank_is_open:
                prev_stored_bank_gp = int(self.get_fact_value("bank", "liquid_gp", 0) or 0)
                partial_view = False
                if isinstance(bank, Mapping):
                    has_full_items = "items" in bank and bank.get("items") is not None
                    bank_items = _normalize_item_list(
                        bank.get("items") if has_full_items else (bank.get("visible_items") or [])
                    )
                    explicit_bank_gp = _safe_int(bank.get("liquid_gp"), _safe_int(bank.get("coins")))
                    extracted_gp = _extract_item_coins(bank_items)
                    if not has_full_items:
                        total_items = _safe_int(bank.get("total_items"), 0) or 0
                        active_tab = _safe_int(bank.get("active_bank_tab"), 0) or 0
                        scroll_y = _safe_int(bank.get("scroll_y"), 0) or 0
                        inp = bank.get("input_prompt") if isinstance(bank.get("input_prompt"), Mapping) else {}
                        search_open = bool(inp.get("open"))
                        if search_open or active_tab > 0 or scroll_y > 0 or total_items > len(bank_items):
                            partial_view = True
                    if explicit_bank_gp is not None:
                        bank_gp = explicit_bank_gp
                    elif partial_view and extracted_gp == 0 and prev_stored_bank_gp > 0:
                        # Scrolled/filtered/tabbed bank view hid Coins stack — preserve last observed bank GP!
                        bank_gp = prev_stored_bank_gp
                    else:
                        bank_gp = extracted_gp
                else:
                    bank_items = _normalize_item_list(bank)
                    bank_gp = _extract_item_coins(bank_items)
                if not partial_view or bank_items:
                    self._upsert_fact(
                        "bank",
                        "items",
                        bank_items,
                        source=f"{source}:bank",
                        observed_tick=tick,
                        observed_ts_ms=now,
                    )
                self._upsert_fact(
                    "bank",
                    "liquid_gp",
                    bank_gp,
                    source=f"{source}:bank",
                    observed_tick=tick,
                    observed_ts_ms=now,
                )
                self._bump_domain_version("bank", tick=tick, ts_ms=now, reason="reconcile")
                updated_domains.add("bank")

            # 7. GE offers payload (optional)
            ge_gp: Optional[int] = None
            if ge is not None:
                ge_gp = _extract_ge_claimable_gp(ge)
                self._upsert_fact(
                    "ge",
                    "offers",
                    ge,
                    source=f"{source}:ge",
                    observed_tick=tick,
                    observed_ts_ms=now,
                )
                self._upsert_fact(
                    "ge",
                    "claimable_gp",
                    ge_gp,
                    source=f"{source}:ge",
                    observed_tick=tick,
                    observed_ts_ms=now,
                )
                self._bump_domain_version("ge", tick=tick, ts_ms=now, reason="reconcile")
                updated_domains.add("ge")

            # 8. Liquidity reconciliation & shock detection (>10% or >= 50k GP)
            prev_bank_gp = self.get_fact_value("bank", "liquid_gp", 0)
            prev_inv_gp = self.get_fact_value("liquidity", "inventory_gp", 0)
            prev_ge_gp = self.get_fact_value("ge", "claimable_gp", 0)
            eff_bank_gp = bank_gp if bank_gp is not None else int(prev_bank_gp or 0)
            eff_inv_gp = inv_gp if inv_gp is not None else int(prev_inv_gp or 0)
            eff_ge_gp = ge_gp if ge_gp is not None else int(prev_ge_gp or 0)
            total_liquid_gp = eff_bank_gp + eff_inv_gp + eff_ge_gp
            reserved_gp = self.get_reserved_gp()
            available_gp = max(0, total_liquid_gp - reserved_gp)

            if bank is not None or raw_inventory is not None or ge is not None:
                baseline_gp = self.get_fact_value("liquidity", "plan_baseline_gp")
                baseline_int = int(baseline_gp) if isinstance(baseline_gp, int) else None
                # Also check bank_liquid_gp specifically if bank was supplied.
                prev_bank_baseline = self.get_fact_value("liquidity", "bank_plan_baseline_gp")
                prev_bank_baseline_int = (
                    int(prev_bank_baseline) if isinstance(prev_bank_baseline, int) else None
                )
                total_shock = _is_material_liquidity_change(baseline_int, total_liquid_gp)
                bank_shock = (
                    bank is not None
                    and _is_material_liquidity_change(prev_bank_baseline_int, eff_bank_gp)
                )
                self._upsert_fact(
                    "liquidity",
                    "bank_liquid_gp",
                    eff_bank_gp,
                    source=source,
                    observed_tick=tick,
                    observed_ts_ms=now,
                )
                self._upsert_fact(
                    "liquidity",
                    "inventory_gp",
                    eff_inv_gp,
                    source=source,
                    observed_tick=tick,
                    observed_ts_ms=now,
                )
                self._upsert_fact(
                    "liquidity",
                    "ge_claimable_gp",
                    eff_ge_gp,
                    source=source,
                    observed_tick=tick,
                    observed_ts_ms=now,
                )
                self._upsert_fact(
                    "liquidity",
                    "total_liquid_gp",
                    total_liquid_gp,
                    source=source,
                    observed_tick=tick,
                    observed_ts_ms=now,
                )
                self._upsert_fact(
                    "liquidity",
                    "available_liquid_gp",
                    available_gp,
                    source=source,
                    observed_tick=tick,
                    observed_ts_ms=now,
                )
                self._bump_domain_version("liquidity", tick=tick, ts_ms=now, reason="reconcile")
                updated_domains.add("liquidity")
                if total_shock or bank_shock:
                    self._upsert_fact(
                        "liquidity",
                        "plan_baseline_gp",
                        total_liquid_gp,
                        source=source,
                        observed_tick=tick,
                        observed_ts_ms=now,
                    )
                    if bank is not None:
                        self._upsert_fact(
                            "liquidity",
                            "bank_plan_baseline_gp",
                            eff_bank_gp,
                            source=source,
                            observed_tick=tick,
                            observed_ts_ms=now,
                        )
                    plan_bump_reasons.append(
                        f"liquidity_shock:{baseline_int}->{total_liquid_gp}"
                    )

            # 9. Varbits / Varps (from snap and/or `/v1/vars` payload)
            merged_varbits: Dict[str, int] = {}
            merged_varps: Dict[str, int] = {}
            for src_obj in (snap, vars_payload):
                if not isinstance(src_obj, Mapping):
                    continue
                vbs = src_obj.get("varbits")
                if isinstance(vbs, Mapping):
                    for k, v in vbs.items():
                        iv = _safe_int(v)
                        if iv is not None:
                            merged_varbits[str(k)] = iv
                vps = src_obj.get("varps")
                if isinstance(vps, Mapping):
                    for k, v in vps.items():
                        iv = _safe_int(v)
                        if iv is not None:
                            merged_varps[str(k)] = iv

            if merged_varbits or merged_varps:
                prev_vbs = self.get_fact_value("vars", "varbits", {})
                prev_vps = self.get_fact_value("vars", "varps", {})
                if not isinstance(prev_vbs, Mapping):
                    prev_vbs = {}
                if not isinstance(prev_vps, Mapping):
                    prev_vps = {}
                new_vbs = dict(prev_vbs)
                new_vps = dict(prev_vps)
                material_var_changes: List[str] = []

                for k, v in merged_varbits.items():
                    vid = _safe_int(k)
                    if prev_vbs.get(k) != v:
                        if vid is None or vid not in EPHEMERAL_VARBITS:
                            material_var_changes.append(f"varbit:{k}")
                    new_vbs[k] = v
                    self._upsert_fact(
                        "vars",
                        f"varbit:{k}",
                        v,
                        source=f"{source}:vars",
                        observed_tick=tick,
                        observed_ts_ms=now,
                        ttl_ticks=DEFAULT_MAX_AGE_TICKS,
                    )

                for k, v in merged_varps.items():
                    if prev_vps.get(k) != v:
                        material_var_changes.append(f"varp:{k}")
                    new_vps[k] = v
                    self._upsert_fact(
                        "vars",
                        f"varp:{k}",
                        v,
                        source=f"{source}:vars",
                        observed_tick=tick,
                        observed_ts_ms=now,
                        ttl_ticks=DEFAULT_MAX_AGE_TICKS,
                    )

                self._upsert_fact(
                    "vars",
                    "varbits",
                    new_vbs,
                    source=f"{source}:vars",
                    observed_tick=tick,
                    observed_ts_ms=now,
                    ttl_ticks=DEFAULT_MAX_AGE_TICKS,
                )
                self._upsert_fact(
                    "vars",
                    "varps",
                    new_vps,
                    source=f"{source}:vars",
                    observed_tick=tick,
                    observed_ts_ms=now,
                    ttl_ticks=DEFAULT_MAX_AGE_TICKS,
                )
                self._bump_domain_version("vars", tick=tick, ts_ms=now, reason="reconcile")
                updated_domains.add("vars")
                if material_var_changes:
                    plan_bump_reasons.append(f"vars:{','.join(sorted(material_var_changes))}")

            # 10. Quests / Quest Points (planning-material on any change)
            raw_quests = quests if quests is not None else snap.get("quests")
            qp = _safe_int(snap.get("quest_points"))
            normalized_quests: Optional[Dict[str, Any]] = None
            if isinstance(raw_quests, Mapping):
                # Unwrap RuneLite RPC `/v1/quests` envelope so ephemeral `tick`/`ts_ms` never bump plan_version.
                if isinstance(raw_quests.get("quests"), list):
                    normalized_quests = {}
                    for q in raw_quests["quests"]:
                        if isinstance(q, Mapping) and q.get("name"):
                            normalized_quests[str(q["name"])] = str(q.get("state") or "NOT_STARTED")
                    if qp is None and isinstance(raw_quests.get("summary"), Mapping):
                        qp = _safe_int(raw_quests["summary"].get("quest_points"))
                elif isinstance(raw_quests.get("quests"), Mapping):
                    normalized_quests = {str(k): v for k, v in raw_quests["quests"].items()}
                else:
                    _EPHEMERAL_ENVELOPE_KEYS = frozenset({
                        "schema", "tick", "ts_ms", "logged_in",
                        "quest_journal_open", "quest_journal_title", "quest_scroll_lines", "summary",
                    })
                    normalized_quests = {
                        str(k): v for k, v in raw_quests.items() if str(k) not in _EPHEMERAL_ENVELOPE_KEYS
                    }
            elif isinstance(raw_quests, list):
                normalized_quests = {}
                for q in raw_quests:
                    if isinstance(q, Mapping) and q.get("name"):
                        normalized_quests[str(q["name"])] = str(q.get("state") or "NOT_STARTED")

            if normalized_quests is not None or qp is not None:
                prev_quests = self.get_fact_value("quests", "states", {})
                if not isinstance(prev_quests, Mapping):
                    prev_quests = {}
                new_quests = dict(prev_quests)
                quest_changes: List[str] = []
                if normalized_quests is not None:
                    for qname, qstate in normalized_quests.items():
                        qkey = str(qname)
                        if prev_quests.get(qkey) != qstate:
                            quest_changes.append(qkey)
                        new_quests[qkey] = qstate
                    self._upsert_fact(
                        "quests",
                        "states",
                        new_quests,
                        source=f"{source}:quests",
                        observed_tick=tick,
                        observed_ts_ms=now,
                    )
                if qp is not None:
                    prev_qp = self.get_fact_value("quests", "quest_points")
                    if prev_qp != qp:
                        quest_changes.append(f"qp:{prev_qp}->{qp}")
                    self._upsert_fact(
                        "quests",
                        "quest_points",
                        qp,
                        source=source,
                        observed_tick=tick,
                        observed_ts_ms=now,
                    )
                self._bump_domain_version("quests", tick=tick, ts_ms=now, reason="reconcile")
                updated_domains.add("quests")
                if quest_changes:
                    plan_bump_reasons.append(f"quests:{','.join(sorted(quest_changes))}")

            # 11. Bump plan_version at most once per reconcile if planning-material changed
            plan_bumped = False
            if plan_bump_reasons:
                reason_str = ";".join(plan_bump_reasons)
                pv = self._bump_domain_version("plan", tick=tick, ts_ms=now, reason=reason_str)
                self._append_event(
                    "plan_version_bump",
                    "plan",
                    tick=tick,
                    ts_ms=now,
                    plan_version=pv,
                    payload={"reasons": plan_bump_reasons, "source": source},
                )
                plan_bumped = True
            else:
                pv = self.get_domain_version("plan")

        return {
            "tick": tick,
            "plan_version": pv,
            "plan_bumped": plan_bumped,
            "plan_bump_reasons": plan_bump_reasons,
            "updated_domains": sorted(updated_domains),
            "liquidity": {
                "bank_liquid_gp": eff_bank_gp,
                "inventory_gp": eff_inv_gp,
                "ge_claimable_gp": eff_ge_gp,
                "total_liquid_gp": total_liquid_gp,
                "reserved_gp": reserved_gp,
                "available_liquid_gp": available_gp,
            },
        }

    # ------------------------------------------------------------------
    # Non-Authoritative Markdown View Renderer
    # ------------------------------------------------------------------
    def render_checkpoint_view(self) -> str:
        """Render a clean, non-authoritative Markdown summary view of the ledger."""
        versions = self.get_all_domain_versions()
        plan_version = versions.get("plan", 0)
        cur_tick = self.get_fact_value("tick", "current_tick", 0)
        vitals = self.get_fact_value("vitals", "player", {}) or {}
        tile = self.get_fact_value("position", "world_point")
        levels = self.get_fact_value("skills", "levels", {}) or {}
        qp = self.get_fact_value("quests", "quest_points")
        bank_gp = self.get_fact_value("liquidity", "bank_liquid_gp", 0) or 0
        inv_gp = self.get_fact_value("liquidity", "inventory_gp", 0) or 0
        ge_gp = self.get_fact_value("liquidity", "ge_claimable_gp", 0) or 0
        total_gp = self.get_fact_value("liquidity", "total_liquid_gp", 0) or 0
        reserved_gp = self.get_reserved_gp()
        available_gp = max(0, int(total_gp) - reserved_gp)
        active_plan = self.get_active_plan()
        reservations = self.list_reservations(status="active")
        recent_events = self.list_events(limit=8)

        total_level = sum(int(v) for v in levels.values() if isinstance(v, int)) if levels else 0

        lines: List[str] = [
            "<!-- GENERATED VIEW — NON-AUTHORITATIVE. Authoritative source: SQLite WAL State Ledger -->",
            "# OSRS State Ledger View (Non-Authoritative)",
            "",
            f"- **Ledger DB**: `{self.db_path}`",
            f"- **Plan Version**: `{plan_version}`",
            f"- **Last Observed Tick**: `{cur_tick}`",
            f"- **Vitals**: HP `{vitals.get('hp')}/{vitals.get('max_hp')}` | Prayer `{vitals.get('prayer')}/{vitals.get('max_prayer')}` | Logged In `{vitals.get('logged_in')}`",
            f"- **Tile**: `{tile}`",
            f"- **Total Level**: `{total_level}` | **Quest Points**: `{qp}`",
            "",
            "## Liquidity & Budget Policy",
            f"- **Bank Liquid GP**: `{bank_gp:,}`",
            f"- **Inventory GP**: `{inv_gp:,}`",
            f"- **GE Claimable GP**: `{ge_gp:,}`",
            f"- **Total Liquid GP**: `{total_gp:,}` (Reserved: `{reserved_gp:,}`, Available: `{available_gp:,}`)",
        ]

        if active_plan:
            bp = active_plan.get("budget_policy") or {}
            lines.extend([
                f"- **Active Plan**: `{active_plan['plan_id']}` (v`{active_plan['plan_version']}`, trigger=`{active_plan['trigger_event']}`)",
                f"- **Survival Reserve GP**: `{bp.get('survival_reserve_gp', 0):,}` (overrides GP floor: `{bp.get('survival_overrides_gp_floor', True)}`)",
                f"- **Working Capital Floor GP**: `{bp.get('working_capital_floor_gp', 0):,}` | **Discretionary GP**: `{bp.get('discretionary_spend_gp', 0):,}`",
            ])
        else:
            lines.append("- **Active Plan**: _none committed_")

        lines.extend(["", "## Active Objective Queue"])
        if active_plan and active_plan.get("objective_queue"):
            for idx, obj in enumerate(active_plan["objective_queue"], 1):
                lines.append(
                    f"{idx}. `{obj.get('objective_id')}` — {obj.get('title', '')} "
                    f"(score={obj.get('effective_score', obj.get('score', 0))}, "
                    f"contract={obj.get('encounter_contract') or 'none'})"
                )
        else:
            lines.append("_No active objectives._")

        lines.extend(["", "## Active Reservations"])
        if reservations:
            for r in reservations:
                lines.append(
                    f"- `{r['reservation_id']}` ({r['objective_id']}): "
                    f"{r['resource_type']} `{r['resource_key']}` x `{r['amount']:,}`"
                )
        else:
            lines.append("_None._")

        if levels:
            skill_summary = ", ".join(f"{k} {v}" for k, v in sorted(levels.items()))
            lines.extend(["", "## Skills", skill_summary])

        lines.extend(["", "## Domain Versions"])
        lines.append(", ".join(f"`{k}=v{v}`" for k, v in sorted(versions.items())))

        lines.extend(["", "## Recent Audit Events"])
        if recent_events:
            for ev in recent_events:
                lines.append(
                    f"- `#{ev['event_id']}` tick `{ev['tick']}` pv `{ev['plan_version']}` "
                    f"`{ev['event_type']}` ({ev['domain']})"
                )
        else:
            lines.append("_No events recorded._")

        lines.append("")
        return "\n".join(lines)


def _load_json_file(path_str: Optional[str]) -> Optional[Any]:
    if not path_str:
        return None
    with open(path_str, "r", encoding="utf-8") as fh:
        return json.load(fh)


def _fetch_rpc_json(base_url: str, endpoint: str, timeout_s: float = 2.0) -> Optional[Any]:
    url = base_url.rstrip("/") + endpoint
    try:
        with urllib.request.urlopen(url, timeout=timeout_s) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except Exception:
        return None


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Authoritative SQLite WAL State Ledger CLI (Phase 2)"
    )
    parser.add_argument(
        "--db",
        default=str(DEFAULT_DB_PATH),
        help="Path to SQLite WAL ledger file (default: ledger/state_ledger.sqlite3)",
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("status", help="Print JSON ledger status and domain versions")

    rec = sub.add_parser("reconcile", help="Reconcile snapshot/bank/ge/vars/quests into ledger")
    rec.add_argument("--snapshot", help="Path to snapshot JSON file")
    rec.add_argument("--bank", help="Path to bank JSON file")
    rec.add_argument("--ge", help="Path to GE offers JSON file")
    rec.add_argument("--vars", help="Path to /v1/vars JSON file")
    rec.add_argument("--quests", help="Path to quests JSON file")
    rec.add_argument("--rpc-url", help="Optional live RuneLite RPC base URL (e.g. http://127.0.0.1:8765)")

    rnd = sub.add_parser("render", help="Render non-authoritative Markdown checkpoint view")
    rnd.add_argument("--out", help="Optional output file path (prints to stdout if omitted)")

    args = parser.parse_args(argv)

    with StateLedger(args.db) as ledger:
        if args.cmd == "status":
            out = {
                "db_path": str(ledger.db_path),
                "journal_mode": ledger.journal_mode(),
                "plan_version": ledger.get_domain_version("plan"),
                "current_tick": ledger.get_fact_value("tick", "current_tick", 0),
                "domain_versions": ledger.get_all_domain_versions(),
                "liquidity": {
                    "bank_liquid_gp": ledger.get_fact_value("liquidity", "bank_liquid_gp", 0),
                    "inventory_gp": ledger.get_fact_value("liquidity", "inventory_gp", 0),
                    "ge_claimable_gp": ledger.get_fact_value("liquidity", "ge_claimable_gp", 0),
                    "total_liquid_gp": ledger.get_fact_value("liquidity", "total_liquid_gp", 0),
                    "reserved_gp": ledger.get_reserved_gp(),
                },
                "active_plan_id": (ledger.get_active_plan() or {}).get("plan_id"),
            }
            print(json.dumps(out, indent=2, sort_keys=True))
            return 0

        if args.cmd == "reconcile":
            snap = _load_json_file(args.snapshot)
            bank = _load_json_file(args.bank)
            ge = _load_json_file(args.ge)
            vars_payload = _load_json_file(args.vars)
            quests = _load_json_file(args.quests)
            if snap is None and args.rpc_url:
                snap = _fetch_rpc_json(args.rpc_url, "/v1/snapshot")
                if vars_payload is None:
                    vars_payload = _fetch_rpc_json(args.rpc_url, "/v1/vars")
            if snap is None:
                print(json.dumps({"error": "No snapshot provided via --snapshot or --rpc-url"}))
                return 2
            res = ledger.reconcile_rpc_snapshot(
                snap,
                bank=bank,
                ge=ge,
                vars_payload=vars_payload,
                quests=quests,
            )
            print(json.dumps(res, indent=2, sort_keys=True))
            return 0

        if args.cmd == "render":
            md = ledger.render_checkpoint_view()
            if args.out:
                out_path = Path(args.out)
                out_path.parent.mkdir(parents=True, exist_ok=True)
                tmp = out_path.parent / f".{out_path.name}.tmp.{os.getpid()}"
                tmp.write_text(md, encoding="utf-8")
                os.replace(tmp, out_path)
            else:
                print(md)
            return 0

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
