#!/usr/bin/env python3
"""Offline Global World & Transport Graph + Multi-Modal Router (Phase 3).

Provides:
- Typed `TransitionContract` edge schema (`DOOR`, `WARNING_MODAL_GATE`,
  `SHORTCUT`, `TELEPORT`, `FAIRY_RING`, `SPIRIT_TREE`, `CHARTER_BOAT`,
  `STAIRS`, `WALK_LINK`).
- Static wall/fence/water barrier checking so local walk links never clip
  through solid city walls, quest fences, or ocean channels.
- Multi-modal Dijkstra/A* router `plan_global_route(...)` fusing static
  transports with live blocked edges (Layer 1 collision) and player state
  capabilities (skills, quests, items, varbits).
- Mandatory `PRE_EDGE_STAGING_STOP` emission immediately before any edge with
  `danger_tier >= 1` so the Phase 2 Admission Gate validates fresh state
  before crossing hazardous thresholds.

Python 3.12+ standard library only.
"""
from __future__ import annotations

import argparse
import dataclasses
import heapq
import json
import math
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

Tile = tuple[int, int, int]

VALID_EDGE_KINDS: frozenset[str] = frozenset({
    "DOOR",
    "WARNING_MODAL_GATE",
    "SHORTCUT",
    "TELEPORT",
    "FAIRY_RING",
    "SPIRIT_TREE",
    "CHARTER_BOAT",
    "STAIRS",
    "WALK_LINK",
})

STEP_TRANSITION = "TRANSITION"
STEP_WALK = "WALK"
STEP_PRE_EDGE_STAGING_STOP = "PRE_EDGE_STAGING_STOP"

DEFAULT_WORLD_GRAPH_PATH = Path(__file__).resolve().parent.parent / "data" / "world_graph.json"

_VIRTUAL_TELEPORT_HUB = (-999999, -999999, -1)


def normalize_tile(value: Sequence[int] | Mapping[str, int]) -> Tile:
    """Normalize `[x, y]`, `[x, y, plane]`, or `{x, y, plane}` to a 3-tuple."""
    if isinstance(value, Mapping):
        return (int(value["x"]), int(value["y"]), int(value.get("plane", 0)))
    if isinstance(value, (list, tuple)) and len(value) >= 2:
        plane = int(value[2]) if len(value) >= 3 else 0
        return (int(value[0]), int(value[1]), plane)
    raise ValueError(f"Invalid tile specification: {value!r}")


def chebyshev_distance(a: Tile, b: Tile) -> int:
    if a[2] != b[2]:
        return 10**9
    return max(abs(a[0] - b[0]), abs(a[1] - b[1]))


def walk_cost_ticks(a: Tile, b: Tile) -> int:
    """Estimate running tick cost (2 tiles/tick) between two tiles on the same plane."""
    dist = chebyshev_distance(a, b)
    if dist == 0:
        return 0
    return max(1, math.ceil(dist / 2))


@dataclasses.dataclass(frozen=True)
class WallBarrier:
    """2D impermeable wall, fence, or ocean channel segment on a given plane."""

    barrier_id: str
    plane: int
    x1: int
    y1: int
    x2: int
    y2: int
    description: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "barrier_id": self.barrier_id,
            "plane": self.plane,
            "p1": [self.x1, self.y1],
            "p2": [self.x2, self.y2],
            "description": self.description,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "WallBarrier":
        p1 = data["p1"]
        p2 = data["p2"]
        return cls(
            barrier_id=str(data["barrier_id"]),
            plane=int(data.get("plane", 0)),
            x1=int(p1[0]),
            y1=int(p1[1]),
            x2=int(p2[0]),
            y2=int(p2[1]),
            description=str(data.get("description", "")),
        )


def _orientation(ax: int, ay: int, bx: int, by: int, cx: int, cy: int) -> int:
    val = (by - ay) * (cx - bx) - (bx - ax) * (cy - by)
    if val == 0:
        return 0
    return 1 if val > 0 else 2


def _on_segment(ax: int, ay: int, bx: int, by: int, cx: int, cy: int) -> bool:
    return (
        min(ax, cx) <= bx <= max(ax, cx)
        and min(ay, cy) <= by <= max(ay, cy)
    )


def segments_intersect(
    ax: int, ay: int, bx: int, by: int,
    cx: int, cy: int, dx: int, dy: int,
) -> bool:
    """Exact integer 2D closed segment intersection test."""
    o1 = _orientation(ax, ay, bx, by, cx, cy)
    o2 = _orientation(ax, ay, bx, by, dx, dy)
    o3 = _orientation(cx, cy, dx, dy, ax, ay)
    o4 = _orientation(cx, cy, dx, dy, bx, by)

    if o1 != o2 and o3 != o4:
        return True
    if o1 == 0 and _on_segment(ax, ay, cx, cy, bx, by):
        return True
    if o2 == 0 and _on_segment(ax, ay, dx, dy, bx, by):
        return True
    if o3 == 0 and _on_segment(cx, cy, ax, ay, dx, dy):
        return True
    if o4 == 0 and _on_segment(cx, cy, bx, by, dx, dy):
        return True
    return False


@dataclasses.dataclass(frozen=True)
class TransitionContract:
    """Typed directed world traversal edge with explicit interaction & safety contract."""

    edge_id: str
    kind: str
    src_tile: Tile | None
    dst_tile: Tile
    danger_tier: int
    pre_edge_staging_tile: Tile | None
    requirements: dict[str, Any]
    interaction: dict[str, Any]
    cost_ticks: int
    name: str = ""
    from_anywhere: bool = False
    notes: str = ""

    def __post_init__(self) -> None:
        if not self.edge_id:
            raise ValueError("edge_id must be non-empty")
        if self.kind not in VALID_EDGE_KINDS:
            raise ValueError(
                f"Invalid TransitionContract kind {self.kind!r}; expected one of {sorted(VALID_EDGE_KINDS)}"
            )
        if self.src_tile is None and not self.from_anywhere:
            raise ValueError(f"Edge {self.edge_id!r} requires src_tile unless from_anywhere=True")
        if self.danger_tier < 0:
            raise ValueError(f"Edge {self.edge_id!r} has negative danger_tier={self.danger_tier}")
        if self.danger_tier >= 1 and self.pre_edge_staging_tile is None:
            raise ValueError(
                f"Hazardous edge {self.edge_id!r} (danger_tier={self.danger_tier}) "
                "MUST declare a non-null pre_edge_staging_tile"
            )
        if self.cost_ticks < 1:
            raise ValueError(f"Edge {self.edge_id!r} must have cost_ticks >= 1")

    def to_dict(self) -> dict[str, Any]:
        return {
            "edge_id": self.edge_id,
            "kind": self.kind,
            "src_tile": list(self.src_tile) if self.src_tile is not None else None,
            "dst_tile": list(self.dst_tile),
            "danger_tier": self.danger_tier,
            "pre_edge_staging_tile": (
                list(self.pre_edge_staging_tile)
                if self.pre_edge_staging_tile is not None
                else None
            ),
            "requirements": self.requirements,
            "interaction": self.interaction,
            "cost_ticks": self.cost_ticks,
            "name": self.name,
            "from_anywhere": self.from_anywhere,
            "notes": self.notes,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "TransitionContract":
        src_raw = data.get("src_tile")
        staging_raw = data.get("pre_edge_staging_tile")
        return cls(
            edge_id=str(data["edge_id"]),
            kind=str(data["kind"]),
            src_tile=normalize_tile(src_raw) if src_raw is not None else None,
            dst_tile=normalize_tile(data["dst_tile"]),
            danger_tier=int(data.get("danger_tier", 0)),
            pre_edge_staging_tile=normalize_tile(staging_raw) if staging_raw is not None else None,
            requirements=dict(data.get("requirements") or {}),
            interaction=dict(data.get("interaction") or {}),
            cost_ticks=int(data["cost_ticks"]),
            name=str(data.get("name", "")),
            from_anywhere=bool(data.get("from_anywhere", src_raw is None)),
            notes=str(data.get("notes", "")),
        )


@dataclasses.dataclass(frozen=True)
class RouteStep:
    """Single step in a planned global route."""

    step_type: str  # WALK | TRANSITION | PRE_EDGE_STAGING_STOP
    src_tile: Tile | None
    dst_tile: Tile
    kind: str
    cost_ticks: int
    danger_tier: int = 0
    edge_id: str | None = None
    contract: TransitionContract | None = None
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "step_type": self.step_type,
            "src_tile": list(self.src_tile) if self.src_tile is not None else None,
            "dst_tile": list(self.dst_tile),
            "kind": self.kind,
            "cost_ticks": self.cost_ticks,
            "danger_tier": self.danger_tier,
            "edge_id": self.edge_id,
            "contract": self.contract.to_dict() if self.contract is not None else None,
            "reason": self.reason,
        }


@dataclasses.dataclass(frozen=True)
class RoutePlan:
    """Result of `plan_global_route`."""

    found: bool
    start_tile: Tile
    goal_tile: Tile
    total_cost_ticks: int
    steps: list[RouteStep]
    max_danger_tier_crossed: int = 0
    staging_stops: list[Tile] = dataclasses.field(default_factory=list)
    blocked_reasons: list[str] = dataclasses.field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "found": self.found,
            "start_tile": list(self.start_tile),
            "goal_tile": list(self.goal_tile),
            "total_cost_ticks": self.total_cost_ticks,
            "max_danger_tier_crossed": self.max_danger_tier_crossed,
            "staging_stops": [list(t) for t in self.staging_stops],
            "blocked_reasons": list(self.blocked_reasons),
            "steps": [s.to_dict() for s in self.steps],
        }


def check_edge_requirements(
    edge: TransitionContract,
    state_caps: Mapping[str, Any] | None,
) -> tuple[bool, list[str]]:
    """Evaluate an edge's skill/quest/item/varbit requirements against player state."""
    reqs = edge.requirements or {}
    if not reqs:
        return True, []

    caps = state_caps or {}
    if caps.get("allow_unmet_requirements") is True:
        return True, []

    unmet: list[str] = []

    # Members check
    if reqs.get("members") is True and caps.get("members") is False:
        unmet.append("members_required")

    # Skills: {skill_name: min_level}
    skills_req = reqs.get("skills") or {}
    if skills_req:
        player_skills = {str(k).casefold(): int(v) for k, v in (caps.get("skills") or {}).items()}
        for skill, req_lvl in skills_req.items():
            have = player_skills.get(str(skill).casefold(), 1)
            if have < int(req_lvl):
                unmet.append(f"skill:{skill}<{req_lvl} (have {have})")

    # Quests: all listed quests required
    quests_req = reqs.get("quests") or []
    if quests_req:
        player_quests = {str(q).casefold() for q in (caps.get("quests") or ())}
        for q in quests_req:
            if str(q).casefold() not in player_quests:
                unmet.append(f"quest:{q}")

    # Items (AND list)
    items_req = reqs.get("items") or []
    player_items = {str(i).casefold() for i in (caps.get("items") or ())}
    for item in items_req:
        if str(item).casefold() not in player_items:
            unmet.append(f"item:{item}")

    # Items any-of groups: list of lists (each inner group requires at least 1 match)
    # Also accepts a flat list of strings meaning "any one of these items".
    items_any = reqs.get("items_any_of") or []
    if items_any:
        groups: list[list[str]]
        if isinstance(items_any[0], str):
            groups = [list(items_any)]
        else:
            groups = [list(g) for g in items_any]
        for group in groups:
            if not any(str(opt).casefold() in player_items for opt in group):
                unmet.append(f"item_any_of:{'|'.join(group)}")

    # Varbits: {varbit_id: min_val | {"eq": v} | {"gte": v}}
    varbits_req = reqs.get("varbits") or {}
    if varbits_req:
        player_varbits = {str(k): int(v) for k, v in (caps.get("varbits") or {}).items()}
        for vid, expected in varbits_req.items():
            have = player_varbits.get(str(vid), 0)
            if isinstance(expected, Mapping):
                if "eq" in expected and have != int(expected["eq"]):
                    unmet.append(f"varbit:{vid}!={expected['eq']} (have {have})")
                if "gte" in expected and have < int(expected["gte"]):
                    unmet.append(f"varbit:{vid}<{expected['gte']} (have {have})")
            else:
                if have < int(expected):
                    unmet.append(f"varbit:{vid}<{expected} (have {have})")

    return (len(unmet) == 0), unmet


class WorldGraph:
    """Compiled offline world & transport graph with barrier-aware routing."""

    def __init__(
        self,
        *,
        edges: Iterable[TransitionContract],
        landmarks: Mapping[str, Sequence[int]] | None = None,
        wall_barriers: Iterable[WallBarrier] = (),
        schema_version: str = "1.0",
        metadata: Mapping[str, Any] | None = None,
    ) -> None:
        self.schema_version = schema_version
        self.metadata = dict(metadata or {})
        self.edges: tuple[TransitionContract, ...] = tuple(sorted(edges, key=lambda e: e.edge_id))
        self.edges_by_id: dict[str, TransitionContract] = {}
        for edge in self.edges:
            if edge.edge_id in self.edges_by_id:
                raise ValueError(f"Duplicate edge_id in world graph: {edge.edge_id!r}")
            self.edges_by_id[edge.edge_id] = edge

        self.landmarks: dict[str, Tile] = {
            str(name): normalize_tile(tile) for name, tile in (landmarks or {}).items()
        }
        self.wall_barriers: tuple[WallBarrier, ...] = tuple(wall_barriers)
        self._barriers_by_plane: dict[int, list[WallBarrier]] = {}
        for barrier in self.wall_barriers:
            self._barriers_by_plane.setdefault(barrier.plane, []).append(barrier)

        # Build node index and outgoing adjacency for explicit edges
        nodes: set[Tile] = set(self.landmarks.values())
        self._fixed_outgoing: dict[Tile, list[TransitionContract]] = {}
        self._anywhere_edges: list[TransitionContract] = []
        for edge in self.edges:
            nodes.add(edge.dst_tile)
            if edge.pre_edge_staging_tile is not None:
                nodes.add(edge.pre_edge_staging_tile)
            if edge.from_anywhere or edge.src_tile is None:
                self._anywhere_edges.append(edge)
            else:
                nodes.add(edge.src_tile)
                self._fixed_outgoing.setdefault(edge.src_tile, []).append(edge)
        self.nodes: tuple[Tile, ...] = tuple(sorted(nodes))
        self._nodes_by_plane: dict[int, list[Tile]] = {}
        for tile in self.nodes:
            self._nodes_by_plane.setdefault(tile[2], []).append(tile)

    def path_crosses_barrier(self, a: Tile, b: Tile) -> bool:
        """Return True if a straight local walk from `a` to `b` hits any wall/fence/sea barrier."""
        if a[2] != b[2]:
            return True
        if a == b:
            return False
        for barrier in self._barriers_by_plane.get(a[2], ()):
            if segments_intersect(a[0], a[1], b[0], b[1], barrier.x1, barrier.y1, barrier.x2, barrier.y2):
                return True
        return False

    def landmark(self, name: str) -> Tile:
        if name not in self.landmarks:
            raise KeyError(f"Unknown landmark: {name!r}")
        return self.landmarks[name]

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "metadata": self.metadata,
            "landmarks": {k: list(v) for k, v in sorted(self.landmarks.items())},
            "wall_barriers": [b.to_dict() for b in self.wall_barriers],
            "edges": [e.to_dict() for e in self.edges],
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "WorldGraph":
        edges = [TransitionContract.from_dict(raw) for raw in data.get("edges") or ()]
        barriers = [WallBarrier.from_dict(raw) for raw in data.get("wall_barriers") or ()]
        return cls(
            edges=edges,
            landmarks=data.get("landmarks") or {},
            wall_barriers=barriers,
            schema_version=str(data.get("schema_version", "1.0")),
            metadata=data.get("metadata") or {},
        )

    @classmethod
    def load(cls, path: str | Path = DEFAULT_WORLD_GRAPH_PATH) -> "WorldGraph":
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
        return cls.from_dict(raw)


_CACHED_DEFAULT_GRAPH: WorldGraph | None = None


def load_default_world_graph() -> WorldGraph:
    global _CACHED_DEFAULT_GRAPH
    if _CACHED_DEFAULT_GRAPH is None:
        _CACHED_DEFAULT_GRAPH = WorldGraph.load(DEFAULT_WORLD_GRAPH_PATH)
    return _CACHED_DEFAULT_GRAPH


def _is_edge_blocked(edge: TransitionContract, blocked: set[str]) -> bool:
    if not blocked:
        return False
    if edge.edge_id in blocked:
        return True
    if edge.src_tile is not None:
        pair_key = f"{edge.src_tile[0]},{edge.src_tile[1]},{edge.src_tile[2]}->{edge.dst_tile[0]},{edge.dst_tile[1]},{edge.dst_tile[2]}"
        if pair_key in blocked:
            return True
    return False


def _materialize_steps(
    raw_moves: list[tuple[Tile, Tile, TransitionContract | None, int]],
) -> tuple[list[RouteStep], int, list[Tile]]:
    """Expand raw graph transitions into RouteSteps with mandatory PRE_EDGE_STAGING_STOPs."""
    steps: list[RouteStep] = []
    max_danger = 0
    staging_stops: list[Tile] = []

    for src, dst, contract, cost in raw_moves:
        if contract is None:
            if src != dst:
                steps.append(
                    RouteStep(
                        step_type=STEP_WALK,
                        src_tile=src,
                        dst_tile=dst,
                        kind="WALK_LINK",
                        cost_ticks=cost,
                        danger_tier=0,
                        edge_id=None,
                        contract=None,
                        reason="local_walk",
                    )
                )
            continue

        if contract.danger_tier >= 1:
            assert contract.pre_edge_staging_tile is not None
            staging = contract.pre_edge_staging_tile
            if src != staging and src[2] == staging[2]:
                steps.append(
                    RouteStep(
                        step_type=STEP_WALK,
                        src_tile=src,
                        dst_tile=staging,
                        kind="WALK_LINK",
                        cost_ticks=walk_cost_ticks(src, staging),
                        danger_tier=0,
                        edge_id=None,
                        contract=None,
                        reason=f"approach_staging_for_{contract.edge_id}",
                    )
                )
            steps.append(
                RouteStep(
                    step_type=STEP_PRE_EDGE_STAGING_STOP,
                    src_tile=staging,
                    dst_tile=staging,
                    kind=STEP_PRE_EDGE_STAGING_STOP,
                    cost_ticks=0,
                    danger_tier=contract.danger_tier,
                    edge_id=contract.edge_id,
                    contract=contract,
                    reason=(
                        f"Admission Gate staging stop at {staging} before crossing "
                        f"danger_tier={contract.danger_tier} edge {contract.edge_id}"
                    ),
                )
            )
            staging_stops.append(staging)
            max_danger = max(max_danger, contract.danger_tier)

        steps.append(
            RouteStep(
                step_type=STEP_TRANSITION,
                src_tile=src,
                dst_tile=dst,
                kind=contract.kind,
                cost_ticks=cost,
                danger_tier=contract.danger_tier,
                edge_id=contract.edge_id,
                contract=contract,
                reason=contract.name or contract.edge_id,
            )
        )
    return steps, max_danger, staging_stops


def plan_global_route(
    start_tile: Sequence[int] | Mapping[str, int] | str,
    goal_tile: Sequence[int] | Mapping[str, int] | str,
    *,
    graph: WorldGraph | None = None,
    state_caps: Mapping[str, Any] | None = None,
    live_blocked_edges: Iterable[str] | None = None,
    max_danger_tier: int = 2,
    local_walk_radius: int = 95,
) -> RoutePlan:
    """Plan an optimal multi-modal route with safety staging and live collision fusion.

    `start_tile` and `goal_tile` may be `(x, y, plane)` tuples/lists or
    landmark names registered in the graph.
    """
    wg = graph if graph is not None else load_default_world_graph()
    start = wg.landmark(start_tile) if isinstance(start_tile, str) else normalize_tile(start_tile)
    goal = wg.landmark(goal_tile) if isinstance(goal_tile, str) else normalize_tile(goal_tile)

    if start == goal:
        return RoutePlan(
            found=True,
            start_tile=start,
            goal_tile=goal,
            total_cost_ticks=0,
            steps=[],
            max_danger_tier_crossed=0,
            staging_stops=[],
        )

    blocked = {str(e) for e in (live_blocked_edges or ())}
    live_blocked_diagnostics: list[str] = []
    danger_diagnostics: list[str] = []
    unmet_diagnostics: list[str] = []

    # Pre-filter eligible edges once for this query
    eligible_fixed: dict[Tile, list[TransitionContract]] = {}
    eligible_anywhere: list[TransitionContract] = []

    for edge in wg.edges:
        if edge.danger_tier > max_danger_tier:
            danger_diagnostics.append(f"{edge.edge_id}:danger_tier>{max_danger_tier}")
            continue
        if _is_edge_blocked(edge, blocked):
            live_blocked_diagnostics.append(f"{edge.edge_id}:live_blocked")
            continue
        ok, unmet = check_edge_requirements(edge, state_caps)
        if not ok:
            unmet_diagnostics.append(f"{edge.edge_id}:unmet({','.join(unmet)})")
            continue
        if edge.from_anywhere or edge.src_tile is None:
            eligible_anywhere.append(edge)
        else:
            eligible_fixed.setdefault(edge.src_tile, []).append(edge)

    # Dynamic nodes include graph nodes plus start and goal
    plane_nodes: dict[int, list[Tile]] = {
        plane: list(tiles) for plane, tiles in wg._nodes_by_plane.items()
    }
    for extra in (start, goal):
        bucket = plane_nodes.setdefault(extra[2], [])
        if extra not in bucket:
            bucket.append(extra)

    # Dijkstra with virtual teleport hub so anywhere-teleports stay O(V + E)
    dist: dict[Tile, int] = {start: 0}
    prev: dict[Tile, tuple[Tile, TransitionContract | None, int]] = {}
    heap: list[tuple[int, int, Tile]] = [(0, 0, start)]
    tie = 0

    while heap:
        cost_u, _, u = heapq.heappop(heap)
        if cost_u != dist.get(u):
            continue
        if u == goal:
            break

        if u == _VIRTUAL_TELEPORT_HUB:
            for edge in eligible_anywhere:
                v = edge.dst_tile
                new_cost = cost_u + edge.cost_ticks
                if new_cost < dist.get(v, 10**12):
                    dist[v] = new_cost
                    prev[v] = (u, edge, edge.cost_ticks)
                    tie += 1
                    heapq.heappush(heap, (new_cost, tie, v))
            continue

        # 1. Explicit fixed outgoing TransitionContract edges
        for edge in eligible_fixed.get(u, ()):
            v = edge.dst_tile
            new_cost = cost_u + edge.cost_ticks
            if new_cost < dist.get(v, 10**12):
                dist[v] = new_cost
                prev[v] = (u, edge, edge.cost_ticks)
                tie += 1
                heapq.heappush(heap, (new_cost, tie, v))

        # 2. Barrier-checked local walk connectors on the same plane
        for v in plane_nodes.get(u[2], ()):
            if v == u:
                continue
            d = chebyshev_distance(u, v)
            if d > local_walk_radius:
                continue
            if wg.path_crosses_barrier(u, v):
                continue
            w_cost = walk_cost_ticks(u, v)
            new_cost = cost_u + w_cost
            if new_cost < dist.get(v, 10**12):
                dist[v] = new_cost
                prev[v] = (u, None, w_cost)
                tie += 1
                heapq.heappush(heap, (new_cost, tie, v))

        # 3. Access to anywhere-teleports (0-tick edge to virtual hub)
        if eligible_anywhere and cost_u < dist.get(_VIRTUAL_TELEPORT_HUB, 10**12):
            dist[_VIRTUAL_TELEPORT_HUB] = cost_u
            prev[_VIRTUAL_TELEPORT_HUB] = (u, None, 0)
            tie += 1
            heapq.heappush(heap, (cost_u, tie, _VIRTUAL_TELEPORT_HUB))

    if goal not in dist:
        ordered_reasons = live_blocked_diagnostics + danger_diagnostics + unmet_diagnostics[:25]
        return RoutePlan(
            found=False,
            start_tile=start,
            goal_tile=goal,
            total_cost_ticks=-1,
            steps=[],
            max_danger_tier_crossed=0,
            staging_stops=[],
            blocked_reasons=ordered_reasons,
        )

    # Reconstruct raw transitions, collapsing (u -> VIRTUAL_TELEPORT_HUB -> v)
    chain: list[tuple[Tile, Tile, TransitionContract | None, int]] = []
    cur = goal
    while cur != start:
        parent, contract, step_cost = prev[cur]
        if parent == _VIRTUAL_TELEPORT_HUB:
            origin, _, _ = prev[_VIRTUAL_TELEPORT_HUB]
            chain.append((origin, cur, contract, step_cost))
            cur = origin
        else:
            chain.append((parent, cur, contract, step_cost))
            cur = parent
    chain.reverse()

    steps, max_danger, staging_stops = _materialize_steps(chain)
    return RoutePlan(
        found=True,
        start_tile=start,
        goal_tile=goal,
        total_cost_ticks=dist[goal],
        steps=steps,
        max_danger_tier_crossed=max_danger,
        staging_stops=staging_stops,
    )


def _cli(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Plan an offline multi-modal OSRS route")
    parser.add_argument("start", help="Start tile 'x,y[,plane]' or landmark name")
    parser.add_argument("goal", help="Goal tile 'x,y[,plane]' or landmark name")
    parser.add_argument("--graph", type=Path, default=DEFAULT_WORLD_GRAPH_PATH)
    parser.add_argument("--caps", default="{}", help="JSON state_caps object")
    parser.add_argument("--blocked", default="", help="Comma-separated live blocked edge IDs")
    parser.add_argument("--max-danger", type=int, default=2)
    args = parser.parse_args(argv)

    def _parse_loc(raw: str) -> str | Tile:
        if "," in raw:
            parts = [int(p.strip()) for p in raw.split(",")]
            return normalize_tile(parts)
        return raw

    wg = WorldGraph.load(args.graph)
    blocked = [b.strip() for b in args.blocked.split(",") if b.strip()]
    plan = plan_global_route(
        _parse_loc(args.start),
        _parse_loc(args.goal),
        graph=wg,
        state_caps=json.loads(args.caps),
        live_blocked_edges=blocked,
        max_danger_tier=args.max_danger,
    )
    print(json.dumps(plan.to_dict(), indent=2))
    return 0 if plan.found else 1


if __name__ == "__main__":
    raise SystemExit(_cli())
