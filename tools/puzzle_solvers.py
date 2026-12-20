#!/usr/bin/env python3
"""Phase 4 Deterministic Local Puzzle Solvers.

Eliminates LLM visual guessing for repeatable OSRS spatial/combinatorial puzzles:
1. Tower of Life Pipe Machine — deterministic BFS state-space solver mapping
   the 5 pipe piece types & rotations/slots to exact click steps.
2. Clock Tower 4-Cog Placement Planner — deterministic color-to-spindle &
   underground-location planner tracking installed vs remaining cogs,
   1-cog carry limit, bucket-of-water cooling / Ice gloves for Black cog,
   and Rat poison path for White cog.
3. Generic Puzzle Solver Interface & Registry — pluggable solvers including
   Fairy Ring dial router, Light-Box GF(2)/BFS solver, and N×N Sliding Puzzle
   A* solver.

Python 3.12+ stdlib only.
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from collections import deque
from dataclasses import dataclass, field
import heapq
from typing import Any, Mapping, Sequence


# =============================================================================
# Generic Puzzle Solver Interface & Registry
# =============================================================================


@dataclass(frozen=True)
class PuzzleStep:
    step_index: int
    action: str
    target: str
    parameters: dict[str, Any] = field(default_factory=dict)
    expected_postcondition: str = ""
    notes: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "step_index": self.step_index,
            "action": self.action,
            "target": self.target,
            "parameters": dict(self.parameters),
            "expected_postcondition": self.expected_postcondition,
            "notes": self.notes,
        }


@dataclass(frozen=True)
class PuzzleSolution:
    solver_name: str
    solved: bool
    steps: tuple[PuzzleStep, ...] = ()
    summary: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "solver_name": self.solver_name,
            "solved": self.solved,
            "steps": [s.to_dict() for s in self.steps],
            "summary": self.summary,
            "metadata": dict(self.metadata),
        }


class PuzzleSolver(ABC):
    """Base contract for deterministic local puzzle solvers."""

    name: str

    @abstractmethod
    def solve(self, state: Mapping[str, Any]) -> PuzzleSolution:
        """Compute a deterministic step plan from structured puzzle state."""


SOLVER_REGISTRY: dict[str, PuzzleSolver] = {}


def register_solver(solver: PuzzleSolver) -> PuzzleSolver:
    SOLVER_REGISTRY[solver.name] = solver
    return solver


def get_solver(name: str) -> PuzzleSolver:
    if name not in SOLVER_REGISTRY:
        raise KeyError(f"Unknown puzzle solver: {name!r} (available: {sorted(SOLVER_REGISTRY)})")
    return SOLVER_REGISTRY[name]


def list_solvers() -> list[str]:
    return sorted(SOLVER_REGISTRY)


def solve_puzzle(solver_name: str, state: Mapping[str, Any]) -> PuzzleSolution:
    return get_solver(solver_name).solve(state)


# =============================================================================
# 1. Tower of Life Pipe Machine Solver (Deterministic BFS)
# =============================================================================

NORTH = 1
EAST = 2
SOUTH = 4
WEST = 8

_DIR_DELTAS: dict[int, tuple[int, int, int]] = {
    NORTH: (-1, 0, SOUTH),
    EAST: (0, 1, WEST),
    SOUTH: (1, 0, NORTH),
    WEST: (0, -1, EAST),
}

# 5 canonical Tower of Life pipe piece types (base port mask at rotation=0 deg)
PIPE_BASE_MASKS: dict[str, int] = {
    "straight": EAST | WEST,           # 0°: W-E, 90°: N-S
    "elbow": NORTH | EAST,             # 0°: N-E, 90°: E-S, 180°: S-W, 270°: W-N
    "t_junction": WEST | NORTH | EAST, # 0°: W-N-E, 90°: N-E-S, 180°: E-S-W, 270°: S-W-N
    "cross": NORTH | EAST | SOUTH | WEST,
    "valve_cap": NORTH,                # 0°: N, 90°: E, 180°: S, 270°: W (sealed pressure cap)
}

_PIPE_ALIASES: dict[str, str] = {
    "straight": "straight",
    "straight_pipe": "straight",
    "riveted_straight": "straight",
    "horizontal_straight": "straight",
    "vertical_straight": "straight",
    "elbow": "elbow",
    "elbow_pipe": "elbow",
    "bend_90": "elbow",
    "riveted_elbow": "elbow",
    "t_junction": "t_junction",
    "t_piece": "t_junction",
    "tee": "t_junction",
    "cross": "cross",
    "four_way": "cross",
    "cross_pipe": "cross",
    "valve_cap": "valve_cap",
    "end_cap": "valve_cap",
    "cap": "valve_cap",
}


def canonical_pipe_type(piece_type: str) -> str:
    norm = piece_type.strip().lower().replace("-", "_").replace(" ", "_")
    if norm not in _PIPE_ALIASES:
        raise ValueError(
            f"Unsupported pipe piece type: {piece_type!r}. "
            f"Valid canonical types: {sorted(PIPE_BASE_MASKS)}"
        )
    return _PIPE_ALIASES[norm]


def rotate_port_mask(mask: int, degrees_cw: int) -> int:
    steps = (degrees_cw // 90) % 4
    cur = mask
    for _ in range(steps):
        nxt = 0
        if cur & NORTH:
            nxt |= EAST
        if cur & EAST:
            nxt |= SOUTH
        if cur & SOUTH:
            nxt |= WEST
        if cur & WEST:
            nxt |= NORTH
        cur = nxt
    return cur


def pipe_port_mask(piece_type: str, rotation: int) -> int:
    if rotation % 90 != 0:
        raise ValueError(f"Pipe rotation must be a multiple of 90 degrees, got {rotation}")
    base = PIPE_BASE_MASKS[canonical_pipe_type(piece_type)]
    return rotate_port_mask(base, rotation)


def unique_rotations_for_pipe(piece_type: str) -> tuple[int, ...]:
    canon = canonical_pipe_type(piece_type)
    seen: set[int] = set()
    out: list[int] = []
    for deg in (0, 90, 180, 270):
        m = pipe_port_mask(canon, deg)
        if m not in seen:
            seen.add(m)
            out.append(deg)
    return tuple(out)


@dataclass(frozen=True)
class PipeSlot:
    slot_id: str
    row: int
    col: int
    external_ports: int = 0
    allowed_piece_types: tuple[str, ...] | None = None


@dataclass(frozen=True)
class PipePieceState:
    piece_id: str
    piece_type: str
    current_slot: str | None = None
    current_rotation: int = 0


@dataclass(frozen=True)
class PipeBoardSpec:
    slots: tuple[PipeSlot, ...]
    inlet_slot: str
    outlet_slots: tuple[str, ...]

    def slot_map(self) -> dict[str, PipeSlot]:
        return {s.slot_id: s for s in self.slots}

    def coord_map(self) -> dict[tuple[int, int], PipeSlot]:
        return {(s.row, s.col): s for s in self.slots}


# Canonical 5-slot Tower of Life Pipe Machine board utilizing all 5 pipe types
DEFAULT_TOWER_OF_LIFE_BOARD = PipeBoardSpec(
    slots=(
        PipeSlot("S0", row=0, col=0, external_ports=WEST),
        PipeSlot("S1", row=0, col=1, external_ports=NORTH),
        PipeSlot("S2", row=0, col=2, external_ports=SOUTH),
        PipeSlot("S3", row=1, col=1, external_ports=SOUTH),
        PipeSlot("S4", row=1, col=0, external_ports=0),
    ),
    inlet_slot="S0",
    outlet_slots=("S2", "S3"),
)


def verify_tower_of_life_solution(
    board: PipeBoardSpec,
    assignments: Mapping[str, tuple[str, int]],
) -> tuple[bool, str]:
    """Verify every slot has a pipe, 0 port leaks exist, and inlet reaches all outlets.

    `assignments` maps `slot_id -> (piece_type, rotation_degrees)`.
    """
    slot_by_id = board.slot_map()
    slot_by_coord = board.coord_map()
    if set(assignments.keys()) != set(slot_by_id.keys()):
        return False, "slot assignment set does not match board slots"

    masks: dict[str, int] = {}
    for sid, slot in slot_by_id.items():
        ptype, rot = assignments[sid]
        canon = canonical_pipe_type(ptype)
        if slot.allowed_piece_types is not None and canon not in slot.allowed_piece_types:
            return False, f"piece type {canon!r} not allowed in slot {sid!r}"
        mask = pipe_port_mask(canon, rot)
        if (mask & slot.external_ports) != slot.external_ports:
            return False, f"slot {sid!r} misses required external port(s)"
        masks[sid] = mask

    # Check zero leaks (every port connects either to external_ports or a reciprocal neighbor port)
    adj: dict[str, list[str]] = {sid: [] for sid in slot_by_id}
    for sid, slot in slot_by_id.items():
        mask = masks[sid]
        for direction, (dr, dc, opposite) in _DIR_DELTAS.items():
            if not (mask & direction):
                continue
            if slot.external_ports & direction:
                continue
            neighbor = slot_by_coord.get((slot.row + dr, slot.col + dc))
            if neighbor is None:
                return False, f"slot {sid!r} leaks out of board in direction {direction}"
            if not (masks[neighbor.slot_id] & opposite):
                return False, f"slot {sid!r} leaks into unconnected neighbor {neighbor.slot_id!r}"
            adj[sid].append(neighbor.slot_id)

    # BFS flow connectivity from inlet
    if board.inlet_slot not in adj:
        return False, f"inlet slot {board.inlet_slot!r} missing"
    visited: set[str] = {board.inlet_slot}
    q = deque([board.inlet_slot])
    while q:
        cur = q.popleft()
        for nxt in adj[cur]:
            if nxt not in visited:
                visited.add(nxt)
                q.append(nxt)

    for outlet in board.outlet_slots:
        if outlet not in visited:
            return False, f"outlet slot {outlet!r} not reachable from inlet {board.inlet_slot!r}"
    if len(visited) != len(slot_by_id):
        return False, f"disconnected pipe component: visited {sorted(visited)}"
    return True, "valid_zero_leak_flow"


def _min_rotation_clicks(current_deg: int, target_deg: int, *, allow_ccw: bool = True) -> list[str]:
    diff = (target_deg - current_deg) % 360
    if diff == 0:
        return []
    if diff == 90:
        return ["rotate_cw"]
    if diff == 180:
        return ["rotate_cw", "rotate_cw"]
    if diff == 270:
        return ["rotate_ccw"] if allow_ccw else ["rotate_cw", "rotate_cw", "rotate_cw"]
    raise ValueError(f"Non-orthogonal rotation delta: {diff}")


def _action_cost_for_assignment(
    pieces_by_id: Mapping[str, PipePieceState],
    slot_to_piece: Mapping[str, tuple[str, int]],
    *,
    allow_ccw: bool = True,
) -> int:
    cost = 0
    for sid, (pid, target_rot) in slot_to_piece.items():
        p = pieces_by_id[pid]
        if p.current_slot != sid:
            cost += 2  # select + place/move
        rot_clicks = _min_rotation_clicks(p.current_rotation, target_rot, allow_ccw=allow_ccw)
        if rot_clicks:
            if p.current_slot == sid:
                cost += 1  # select piece in slot
            cost += len(rot_clicks)
    return cost


def solve_tower_of_life_pipes(
    pieces: Sequence[PipePieceState | Mapping[str, Any]],
    *,
    board: PipeBoardSpec = DEFAULT_TOWER_OF_LIFE_BOARD,
    allow_ccw: bool = True,
) -> PuzzleSolution:
    """Solve the Tower of Life Pipe Machine via deterministic BFS over slot/rotation space.

    Finds the minimum-click valid leak-free pipe configuration and emits exact
    deterministic UI click steps (`select_piece`, `move_piece_to_slot`,
    `rotate_cw`/`rotate_ccw`, `confirm_pipe_machine`).
    """
    norm_pieces: list[PipePieceState] = []
    for idx, p in enumerate(pieces):
        if isinstance(p, PipePieceState):
            norm_pieces.append(
                PipePieceState(
                    piece_id=p.piece_id,
                    piece_type=canonical_pipe_type(p.piece_type),
                    current_slot=p.current_slot,
                    current_rotation=p.current_rotation % 360,
                )
            )
        else:
            norm_pieces.append(
                PipePieceState(
                    piece_id=str(p.get("piece_id", f"piece_{idx}")),
                    piece_type=canonical_pipe_type(str(p["piece_type"])),
                    current_slot=(
                        None if p.get("current_slot") is None else str(p["current_slot"])
                    ),
                    current_rotation=int(p.get("current_rotation", 0)) % 360,
                )
            )

    ordered_slots = tuple(sorted(board.slots, key=lambda s: (s.row, s.col, s.slot_id)))
    if len(norm_pieces) != len(ordered_slots):
        return PuzzleSolution(
            solver_name="tower_of_life_pipes",
            solved=False,
            summary=(
                f"Expected {len(ordered_slots)} pipe pieces for board, got {len(norm_pieces)}"
            ),
            metadata={"slot_count": len(ordered_slots), "piece_count": len(norm_pieces)},
        )

    pieces_by_id = {p.piece_id: p for p in norm_pieces}
    slot_by_coord = board.coord_map()
    slot_index = {s.slot_id: i for i, s in enumerate(ordered_slots)}

    # Pre-check each slot's neighbor boundary constraints for BFS pruning
    def _locally_consistent(
        idx: int,
        mask: int,
        placed_masks: tuple[int, ...],
    ) -> bool:
        slot = ordered_slots[idx]
        if (mask & slot.external_ports) != slot.external_ports:
            return False
        for direction, (dr, dc, opposite) in _DIR_DELTAS.items():
            has_port = bool(mask & direction)
            if slot.external_ports & direction:
                continue
            neighbor = slot_by_coord.get((slot.row + dr, slot.col + dc))
            if neighbor is None:
                if has_port:
                    return False  # leaks off board edge
                continue
            n_idx = slot_index[neighbor.slot_id]
            if n_idx < idx:
                n_has_opp = bool(placed_masks[n_idx] & opposite)
                if has_port != n_has_opp:
                    return False
        return True

    # Deterministic BFS over partial slot assignments:
    # state = (slot_idx, assigned_tuple_of_(piece_id, rot), placed_masks, used_piece_indices_mask)
    queue: deque[tuple[int, tuple[tuple[str, int], ...], tuple[int, ...], int]] = deque()
    queue.append((0, (), (), 0))

    best_cost: int | None = None
    best_slot_to_piece: dict[str, tuple[str, int]] | None = None
    states_explored = 0

    while queue:
        idx, assigned, placed_masks, used_mask = queue.popleft()
        states_explored += 1
        if idx == len(ordered_slots):
            slot_to_piece = {
                ordered_slots[i].slot_id: assigned[i] for i in range(len(ordered_slots))
            }
            type_assignments = {
                sid: (pieces_by_id[pid].piece_type, rot)
                for sid, (pid, rot) in slot_to_piece.items()
            }
            ok, _ = verify_tower_of_life_solution(board, type_assignments)
            if ok:
                cost = _action_cost_for_assignment(
                    pieces_by_id, slot_to_piece, allow_ccw=allow_ccw
                )
                if best_cost is None or cost < best_cost:
                    best_cost = cost
                    best_slot_to_piece = slot_to_piece
            continue

        slot = ordered_slots[idx]
        for p_idx, piece in enumerate(norm_pieces):
            if used_mask & (1 << p_idx):
                continue
            if slot.allowed_piece_types is not None and piece.piece_type not in slot.allowed_piece_types:
                continue
            for rot in unique_rotations_for_pipe(piece.piece_type):
                mask = pipe_port_mask(piece.piece_type, rot)
                if not _locally_consistent(idx, mask, placed_masks):
                    continue
                queue.append(
                    (
                        idx + 1,
                        (*assigned, (piece.piece_id, rot)),
                        (*placed_masks, mask),
                        used_mask | (1 << p_idx),
                    )
                )

    if best_slot_to_piece is None:
        return PuzzleSolution(
            solver_name="tower_of_life_pipes",
            solved=False,
            summary="No valid leak-free pipe configuration exists for given pieces and board.",
            metadata={"states_explored": states_explored},
        )

    # Compile minimal deterministic click steps
    steps: list[PuzzleStep] = []

    def _add(action: str, target: str, parameters: dict[str, Any], post: str, notes: str) -> None:
        steps.append(
            PuzzleStep(
                step_index=len(steps),
                action=action,
                target=target,
                parameters=parameters,
                expected_postcondition=post,
                notes=notes,
            )
        )

    for slot in ordered_slots:
        pid, target_rot = best_slot_to_piece[slot.slot_id]
        piece = pieces_by_id[pid]
        needs_move = piece.current_slot != slot.slot_id
        # Choose an equivalent target rotation matching port mask with minimum clicks
        target_mask = pipe_port_mask(piece.piece_type, target_rot)
        equiv_rots = [
            deg
            for deg in (0, 90, 180, 270)
            if pipe_port_mask(piece.piece_type, deg) == target_mask
        ]
        chosen_rot = min(
            equiv_rots,
            key=lambda d: len(_min_rotation_clicks(piece.current_rotation, d, allow_ccw=allow_ccw)),
        )
        rot_actions = _min_rotation_clicks(piece.current_rotation, chosen_rot, allow_ccw=allow_ccw)

        if not needs_move and not rot_actions:
            continue

        _add(
            "select_piece",
            f"pipe_piece:{pid}",
            {"piece_id": pid, "piece_type": piece.piece_type, "from_slot": piece.current_slot},
            f"selected_piece=={pid}",
            f"Select {piece.piece_type} ({pid}).",
        )
        if needs_move:
            _add(
                "move_piece_to_slot",
                f"pipe_slot:{slot.slot_id}",
                {"piece_id": pid, "target_slot": slot.slot_id, "row": slot.row, "col": slot.col},
                f"slot[{slot.slot_id}]=={pid}",
                f"Place {pid} into slot {slot.slot_id}.",
            )
        cur_deg = piece.current_rotation
        for r_act in rot_actions:
            cur_deg = (cur_deg + (90 if r_act == "rotate_cw" else 270)) % 360
            _add(
                r_act,
                f"pipe_control:{r_act}",
                {"piece_id": pid, "slot_id": slot.slot_id, "new_rotation": cur_deg},
                f"rotation[{pid}]=={cur_deg}",
                f"Rotate {pid} to {cur_deg} deg.",
            )

    _add(
        "confirm_pipe_machine",
        "pipe_machine:check",
        {"inlet": board.inlet_slot, "outlets": list(board.outlet_slots)},
        "pipe_machine_repaired==true",
        "Verify water flow and finish Pipe Machine repair.",
    )

    final_assignments = {
        sid: {
            "piece_id": pid,
            "piece_type": pieces_by_id[pid].piece_type,
            "rotation": rot,
        }
        for sid, (pid, rot) in best_slot_to_piece.items()
    }
    return PuzzleSolution(
        solver_name="tower_of_life_pipes",
        solved=True,
        steps=tuple(steps),
        summary=(
            f"Solved 5-slot Tower of Life Pipe Machine in {len(steps)} click step(s) "
            f"(BFS explored {states_explored} states)."
        ),
        metadata={
            "assignments": final_assignments,
            "states_explored": states_explored,
            "click_count": len(steps),
        },
    )


class TowerOfLifePipeSolver(PuzzleSolver):
    name = "tower_of_life_pipes"

    def solve(self, state: Mapping[str, Any]) -> PuzzleSolution:
        pieces = state.get("pieces", ())
        board = state.get("board", DEFAULT_TOWER_OF_LIFE_BOARD)
        allow_ccw = bool(state.get("allow_ccw", True))
        return solve_tower_of_life_pipes(pieces, board=board, allow_ccw=allow_ccw)


# =============================================================================
# 2. Clock Tower 4-Cog Placement Planner
# =============================================================================

@dataclass(frozen=True)
class ClockCogSpec:
    color: str
    item_name: str
    pickup_tile: dict[str, int]
    spindle_tile: dict[str, int]
    spindle_floor_name: str
    spindle_object: str
    access_route: str
    hazard: str | None = None


CLOCK_TOWER_COGS: dict[str, ClockCogSpec] = {
    "black": ClockCogSpec(
        color="black",
        item_name="Black cog",
        pickup_tile={"x": 2613, "y": 9661, "plane": 0},
        spindle_tile={"x": 2570, "y": 9642, "plane": 0},
        spindle_floor_name="basement",
        spindle_object="Black clock spindle",
        access_route="Clock Tower basement -> NW fire/skeleton room -> return to basement Black spindle",
        hazard="Superheated cog: requires Ice gloves equipped OR Bucket of water cooling step",
    ),
    "red": ClockCogSpec(
        color="red",
        item_name="Red cog",
        pickup_tile={"x": 2585, "y": 9613, "plane": 0},
        spindle_tile={"x": 2568, "y": 3242, "plane": 0},
        spindle_floor_name="ground_floor",
        spindle_object="Red clock spindle",
        access_route="Clock Tower basement -> SE Ogre room -> climb to ground floor Red spindle",
        hazard="Ogres (lvl 53): pre-arm Protect from Melee",
    ),
    "white": ClockCogSpec(
        color="white",
        item_name="White cog",
        pickup_tile={"x": 2573, "y": 9655, "plane": 0},
        spindle_tile={"x": 2568, "y": 3242, "plane": 2},
        spindle_floor_name="second_floor",
        spindle_object="White clock spindle",
        access_route="Clock Tower basement -> NW rat cage (poison food trough) -> climb to 2nd floor White spindle",
        hazard="Locked rat gate: apply Rat poison to Food trough to unlock gate",
    ),
    "blue": ClockCogSpec(
        color="blue",
        item_name="Blue cog",
        pickup_tile={"x": 2574, "y": 9633, "plane": 0},
        spindle_tile={"x": 2568, "y": 3242, "plane": 1},
        spindle_floor_name="first_floor",
        spindle_object="Blue clock spindle",
        access_route="Exit Clock Tower -> climb down NE outside ladder (2621,3261,0) -> push loose brick -> 1st floor Blue spindle",
        hazard="Locked underground cell: must enter via outside NE ladder",
    ),
}

_CANONICAL_COG_ORDER = ("black", "red", "white", "blue")


def _norm_names(items: Sequence[str]) -> list[str]:
    return [" ".join(str(x).strip().lower().split()) for x in items if x]


def _has_item(items_norm: Sequence[str], needle: str) -> bool:
    n = " ".join(needle.strip().lower().split())
    return any(x == n or n in x for x in items_norm)


def plan_clock_tower_cogs(
    *,
    installed_cogs: Sequence[str] = (),
    carried_cog: str | None = None,
    inventory_names: Sequence[str] = (),
    equipped_names: Sequence[str] = (),
    rat_poison_applied: bool = False,
) -> PuzzleSolution:
    """Deterministic Clock Tower 4-cog planner.

    Respects the 1-cog inventory cap, skips already installed cogs, installs
    any currently carried cog first, handles Black cog cooling (`Ice gloves`
    or `Bucket of water`), and plans the White cog `Rat poison` gate unlock.
    """
    installed_set: set[str] = set()
    for c in installed_cogs:
        col = str(c).strip().lower().replace(" cog", "")
        if col not in CLOCK_TOWER_COGS:
            raise ValueError(f"Unknown Clock Tower cog color: {c!r}")
        installed_set.add(col)

    inv_norm = _norm_names(inventory_names)
    eq_norm = _norm_names(equipped_names)

    # Detect carried cog from explicit argument or inventory
    active_carried: str | None = None
    if carried_cog is not None:
        col = str(carried_cog).strip().lower().replace(" cog", "")
        if col not in CLOCK_TOWER_COGS:
            raise ValueError(f"Unknown carried cog color: {carried_cog!r}")
        if col not in installed_set:
            active_carried = col
    else:
        for col in _CANONICAL_COG_ORDER:
            if col not in installed_set and _has_item(inv_norm, f"{col} cog"):
                active_carried = col
                break

    has_ice_gloves_equipped = _has_item(eq_norm, "Ice gloves")
    has_ice_gloves_inv = _has_item(inv_norm, "Ice gloves")
    has_bucket_of_water = _has_item(inv_norm, "Bucket of water")
    has_rat_poison = _has_item(inv_norm, "Rat poison")

    remaining = [c for c in _CANONICAL_COG_ORDER if c not in installed_set]
    # Enforce 1-cog carry limit: install carried cog FIRST
    ordered_plan: list[str] = []
    if active_carried is not None:
        ordered_plan.append(active_carried)
    for c in remaining:
        if c not in ordered_plan:
            ordered_plan.append(c)

    steps: list[PuzzleStep] = []
    hazards: list[str] = []
    cooling_method = "not_needed"
    poison_path_needed = False

    def _add(action: str, target: str, parameters: dict[str, Any], post: str, notes: str) -> None:
        steps.append(
            PuzzleStep(
                step_index=len(steps),
                action=action,
                target=target,
                parameters=parameters,
                expected_postcondition=post,
                notes=notes,
            )
        )

    for col in ordered_plan:
        spec = CLOCK_TOWER_COGS[col]
        if spec.hazard:
            hazards.append(f"{col}: {spec.hazard}")

        already_holding = active_carried == col
        if not already_holding:
            # Special preparation paths before pickup
            if col == "black":
                if has_ice_gloves_equipped:
                    cooling_method = "ice_gloves_equipped"
                elif has_ice_gloves_inv:
                    cooling_method = "equip_ice_gloves"
                    _add(
                        "equip_item",
                        "Ice gloves",
                        {"cog": "black"},
                        "equipped:Ice gloves",
                        "Equip Ice gloves to pick up the superheated Black cog safely.",
                    )
                else:
                    if not has_bucket_of_water:
                        cooling_method = "acquire_bucket_of_water"
                        _add(
                            "acquire_item",
                            "Bucket of water",
                            {"fallback_source": "basement_well_or_bank"},
                            "inventory_has:Bucket of water",
                            "Obtain a Bucket of water to cool the Black cog (no Ice gloves available).",
                        )
                    else:
                        cooling_method = "bucket_of_water"
                    _add(
                        "travel_to_tile",
                        "Black cog fire room",
                        {"tile": spec.pickup_tile, "route": spec.access_route},
                        "near_tile:black_cog",
                        "Walk to the underground fire room containing the Black cog.",
                    )
                    _add(
                        "use_item_on_object",
                        "Black cog",
                        {"item": "Bucket of water", "target_object": "Black cog", "tile": spec.pickup_tile},
                        "black_cog_cooled==true",
                        "Pour Bucket of water onto the Black cog so it can be picked up without burn damage.",
                    )
            elif col == "white":
                if not rat_poison_applied:
                    poison_path_needed = True
                    if not has_rat_poison:
                        _add(
                            "pickup_ground_item",
                            "Rat poison",
                            {"tile": {"x": 2564, "y": 9662, "plane": 0}},
                            "inventory_has:Rat poison",
                            "Pick up Rat poison from the Clock Tower basement table.",
                        )
                    _add(
                        "use_item_on_object",
                        "Food trough",
                        {
                            "item": "Rat poison",
                            "target_object": "Food trough",
                            "tile": {"x": 2587, "y": 9655, "plane": 0},
                        },
                        "rats_poisoned==true",
                        "Poison the rat food trough to open the White cog gate.",
                    )
                    _add(
                        "interact_object",
                        "Lever",
                        {"action": "Pull", "tile": {"x": 2591, "y": 9661, "plane": 0}},
                        "white_cog_gate_open==true",
                        "Pull lever to enter the rat room for the White cog.",
                    )
            elif col == "blue":
                _add(
                    "travel_to_tile",
                    "Outside NE Clock Tower ladder",
                    {"tile": {"x": 2621, "y": 3261, "plane": 0}, "route": spec.access_route},
                    "at_tile:blue_cog_ladder",
                    "Climb down the outside NE ladder into the locked Blue cog cell.",
                )
            elif col == "red":
                _add(
                    "arm_prayer",
                    "Protect from Melee",
                    {"reason": "ogre_room_red_cog"},
                    "prayer_active:Protect from Melee",
                    "Arm Protect from Melee before entering the SE Ogre room for the Red cog.",
                )

            if col != "black" or cooling_method in ("ice_gloves_equipped", "equip_ice_gloves"):
                _add(
                    "travel_to_tile",
                    f"{spec.item_name} pickup",
                    {"tile": spec.pickup_tile, "route": spec.access_route},
                    f"near_tile:{col}_cog",
                    f"Navigate to {spec.item_name} location.",
                )

            _add(
                "pickup_ground_item",
                spec.item_name,
                {"cog": col, "tile": spec.pickup_tile},
                f"inventory_has:{spec.item_name}",
                f"Pick up {spec.item_name} (1-cog carry limit).",
            )
            if col == "blue":
                _add(
                    "interact_object",
                    "Loose brick",
                    {"action": "Push", "tile": {"x": 2575, "y": 9632, "plane": 0}},
                    "exited_blue_cog_cell==true",
                    "Push loose brick to exit the Blue cog cell.",
                )

        # Install cog onto matching spindle
        _add(
            "travel_to_tile",
            spec.spindle_object,
            {
                "tile": spec.spindle_tile,
                "floor": spec.spindle_floor_name,
                "cog": col,
            },
            f"near_spindle:{col}",
            f"Go to {spec.spindle_object} ({spec.spindle_floor_name}).",
        )
        _add(
            "use_item_on_object",
            spec.spindle_object,
            {
                "item": spec.item_name,
                "target_object": spec.spindle_object,
                "tile": spec.spindle_tile,
                "floor": spec.spindle_floor_name,
            },
            f"cog_installed:{col}==true",
            f"Install {spec.item_name} onto {spec.spindle_object}.",
        )

    _add(
        "talk_to_npc",
        "Brother Kojo",
        {"tile": {"x": 2570, "y": 3245, "plane": 0}},
        "quest_complete:clock_tower==true",
        "Report to Brother Kojo after all 4 cogs are installed.",
    )

    return PuzzleSolution(
        solver_name="clock_tower_cogs",
        solved=True,
        steps=tuple(steps),
        summary=(
            f"Planned {len(ordered_plan)} remaining Clock Tower cog(s): "
            f"{ordered_plan} ({len(steps)} deterministic steps)."
        ),
        metadata={
            "installed_cogs": sorted(installed_set),
            "remaining_cogs": ordered_plan,
            "carried_cog": active_carried,
            "cooling_method": cooling_method,
            "poison_path_needed": poison_path_needed,
            "hazards": hazards,
        },
    )


class ClockTowerCogSolver(PuzzleSolver):
    name = "clock_tower_cogs"

    def solve(self, state: Mapping[str, Any]) -> PuzzleSolution:
        return plan_clock_tower_cogs(
            installed_cogs=state.get("installed_cogs", ()),
            carried_cog=state.get("carried_cog"),
            inventory_names=state.get("inventory_names", ()),
            equipped_names=state.get("equipped_names", ()),
            rat_poison_applied=bool(state.get("rat_poison_applied", False)),
        )


# =============================================================================
# 3. Fairy Ring Dial Router, Light-Box Solver & Sliding Puzzle Solver
# =============================================================================

FAIRY_RING_DIALS: tuple[tuple[str, ...], ...] = (
    ("A", "B", "C", "D"),
    ("I", "J", "K", "L"),
    ("P", "Q", "R", "S"),
)


def solve_fairy_ring_code(
    target_code: str,
    *,
    current_dials: Sequence[str] = ("A", "I", "P"),
) -> PuzzleSolution:
    """Compute minimum dial clicks to set an OSRS Fairy Ring to `target_code`."""
    code = target_code.strip().upper().replace("-", "").replace(" ", "")
    if len(code) != 3 or len(current_dials) != 3:
        return PuzzleSolution(
            solver_name="fairy_ring_router",
            solved=False,
            summary=f"Invalid Fairy Ring code/dials: target={target_code!r}, current={current_dials!r}",
        )

    steps: list[PuzzleStep] = []
    for dial_idx, (alphabet, cur_raw, tgt_ch) in enumerate(
        zip(FAIRY_RING_DIALS, current_dials, code)
    ):
        cur_ch = str(cur_raw).strip().upper()
        if cur_ch not in alphabet or tgt_ch not in alphabet:
            return PuzzleSolution(
                solver_name="fairy_ring_router",
                solved=False,
                summary=(
                    f"Dial {dial_idx} letter out of range: cur={cur_ch!r}, "
                    f"target={tgt_ch!r}, valid={alphabet}"
                ),
            )
        cur_i = alphabet.index(cur_ch)
        tgt_i = alphabet.index(tgt_ch)
        cw = (tgt_i - cur_i) % 4
        ccw = (cur_i - tgt_i) % 4
        if cw <= ccw:
            direction, clicks = "rotate_cw", cw
            step_delta = 1
        else:
            direction, clicks = "rotate_ccw", ccw
            step_delta = -1
        pos = cur_i
        for _ in range(clicks):
            pos = (pos + step_delta) % 4
            steps.append(
                PuzzleStep(
                    step_index=len(steps),
                    action=direction,
                    target=f"fairy_ring_dial:{dial_idx}",
                    parameters={"dial": dial_idx, "new_letter": alphabet[pos]},
                    expected_postcondition=f"dial[{dial_idx}]=={alphabet[pos]}",
                    notes=f"Turn dial {dial_idx} {direction} to {alphabet[pos]}.",
                )
            )

    steps.append(
        PuzzleStep(
            step_index=len(steps),
            action="confirm_teleport",
            target="fairy_ring:teleport",
            parameters={"code": code},
            expected_postcondition=f"teleported_via_fairy_ring:{code}",
            notes=f"Teleport to Fairy Ring {code}.",
        )
    )
    return PuzzleSolution(
        solver_name="fairy_ring_router",
        solved=True,
        steps=tuple(steps),
        summary=f"Set Fairy Ring from {''.join(current_dials)} to {code} in {len(steps)} clicks.",
        metadata={"target_code": code, "start_code": "".join(current_dials)},
    )


class FairyRingSolver(PuzzleSolver):
    name = "fairy_ring_router"

    def solve(self, state: Mapping[str, Any]) -> PuzzleSolution:
        return solve_fairy_ring_code(
            str(state["target_code"]),
            current_dials=state.get("current_dials", ("A", "I", "P")),
        )


def solve_light_box(
    initial_lights: Sequence[bool | int],
    button_masks: Mapping[str, Sequence[int]],
) -> PuzzleSolution:
    """Deterministic GF(2)/BFS minimal-press solver for OSRS Light-Box puzzles.

    Goal: toggle a subset of buttons so every light bit becomes `1` (ON).
    """
    n_lights = len(initial_lights)
    if n_lights == 0:
        return PuzzleSolution(
            solver_name="light_box",
            solved=False,
            summary="Empty light-box state.",
        )

    start_mask = 0
    for i, val in enumerate(initial_lights):
        if bool(val):
            start_mask |= 1 << i
    goal_mask = (1 << n_lights) - 1

    buttons = sorted(button_masks.keys())
    btn_bits: dict[str, int] = {}
    for b in buttons:
        m = 0
        for idx in button_masks[b]:
            if 0 <= int(idx) < n_lights:
                m |= 1 << int(idx)
        btn_bits[b] = m

    # Since button toggles commute & are self-inverse (GF(2)), each button is pressed 0 or 1 times.
    # For <= 16 buttons, BFS/subset search by Hamming weight finds the guaranteed minimum presses.
    if len(buttons) <= 16:
        queue: deque[tuple[int, int, tuple[str, ...]]] = deque([(start_mask, 0, ())])
        seen: set[int] = {start_mask}
        while queue:
            cur_mask, next_idx, pressed = queue.popleft()
            if cur_mask == goal_mask:
                steps = tuple(
                    PuzzleStep(
                        step_index=i,
                        action="press_button",
                        target=f"light_box_button:{b}",
                        parameters={"button": b},
                        expected_postcondition=f"toggled:{b}",
                        notes=f"Press Light-Box button {b}.",
                    )
                    for i, b in enumerate(pressed)
                )
                return PuzzleSolution(
                    solver_name="light_box",
                    solved=True,
                    steps=steps,
                    summary=f"Solved Light-Box in {len(pressed)} button press(es): {list(pressed)}.",
                    metadata={"buttons": list(pressed)},
                )
            for j in range(next_idx, len(buttons)):
                b = buttons[j]
                nxt_mask = cur_mask ^ btn_bits[b]
                if nxt_mask not in seen:
                    seen.add(nxt_mask)
                    queue.append((nxt_mask, j + 1, (*pressed, b)))
        return PuzzleSolution(
            solver_name="light_box",
            solved=False,
            summary="Light-Box configuration has no valid solution for provided button masks.",
        )

    # General Gaussian elimination over GF(2) for >16 buttons
    n_btns = len(buttons)
    needed = start_mask ^ goal_mask
    rows: list[tuple[int, int]] = []
    for light_i in range(n_lights):
        row_coeff = 0
        for b_i, b in enumerate(buttons):
            if btn_bits[b] & (1 << light_i):
                row_coeff |= 1 << b_i
        rhs = (needed >> light_i) & 1
        rows.append((row_coeff, rhs))

    pivot_row_for_col: dict[int, int] = {}
    r = 0
    for col in range(n_btns):
        pivot = None
        for i in range(r, len(rows)):
            if (rows[i][0] >> col) & 1:
                pivot = i
                break
        if pivot is None:
            continue
        rows[r], rows[pivot] = rows[pivot], rows[r]
        pivot_row_for_col[col] = r
        p_coeff, p_rhs = rows[r]
        for i in range(len(rows)):
            if i != r and ((rows[i][0] >> col) & 1):
                rows[i] = (rows[i][0] ^ p_coeff, rows[i][1] ^ p_rhs)
        r += 1

    for coeff, rhs in rows[r:]:
        if coeff == 0 and rhs == 1:
            return PuzzleSolution(
                solver_name="light_box",
                solved=False,
                summary="Light-Box GF(2) system is inconsistent.",
            )

    pressed_list = [buttons[col] for col, pr in sorted(pivot_row_for_col.items()) if rows[pr][1] == 1]
    steps = tuple(
        PuzzleStep(
            step_index=i,
            action="press_button",
            target=f"light_box_button:{b}",
            parameters={"button": b},
            expected_postcondition=f"toggled:{b}",
            notes=f"Press Light-Box button {b}.",
        )
        for i, b in enumerate(pressed_list)
    )
    return PuzzleSolution(
        solver_name="light_box",
        solved=True,
        steps=steps,
        summary=f"Solved Light-Box via GF(2) elimination in {len(pressed_list)} press(es).",
        metadata={"buttons": pressed_list},
    )


class LightBoxSolver(PuzzleSolver):
    name = "light_box"

    def solve(self, state: Mapping[str, Any]) -> PuzzleSolution:
        return solve_light_box(state["initial_lights"], state["button_masks"])


def _is_sliding_solvable(flat: tuple[int, ...], goal_flat: tuple[int, ...], width: int) -> bool:
    goal_pos = {val: idx for idx, val in enumerate(goal_flat) if val != 0}
    mapped = [goal_pos[v] for v in flat if v != 0]
    inversions = 0
    for i in range(len(mapped)):
        for j in range(i + 1, len(mapped)):
            if mapped[i] > mapped[j]:
                inversions += 1
    if width % 2 == 1:
        return inversions % 2 == 0
    blank_row_from_bottom = width - (flat.index(0) // width)
    goal_blank_row_from_bottom = width - (goal_flat.index(0) // width)
    return (inversions + blank_row_from_bottom) % 2 == goal_blank_row_from_bottom % 2


def solve_sliding_puzzle(
    board: Sequence[Sequence[int]],
    *,
    goal: Sequence[Sequence[int]] | None = None,
    max_nodes: int = 50_000,
) -> PuzzleSolution:
    """Deterministic A* solver with Manhattan heuristic for N×N sliding puzzles."""
    height = len(board)
    if height == 0 or any(len(row) != len(board[0]) for row in board):
        return PuzzleSolution(
            solver_name="sliding_puzzle",
            solved=False,
            summary="Invalid non-rectangular sliding puzzle board.",
        )
    width = len(board[0])
    start = tuple(int(cell) for row in board for cell in row)
    if goal is None:
        goal_flat = tuple([*range(1, width * height), 0])
    else:
        goal_flat = tuple(int(cell) for row in goal for cell in row)

    if sorted(start) != sorted(goal_flat) or 0 not in start:
        return PuzzleSolution(
            solver_name="sliding_puzzle",
            solved=False,
            summary="Sliding puzzle tile set does not match goal tiles.",
        )

    if width == height and not _is_sliding_solvable(start, goal_flat, width):
        return PuzzleSolution(
            solver_name="sliding_puzzle",
            solved=False,
            summary="Sliding puzzle state has unsolvable inversion parity.",
            metadata={"reason": "unsolvable_parity"},
        )

    goal_coords = {val: (idx // width, idx % width) for idx, val in enumerate(goal_flat)}

    def _manhattan(state: tuple[int, ...]) -> int:
        dist = 0
        for idx, val in enumerate(state):
            if val == 0:
                continue
            gr, gc = goal_coords[val]
            dist += abs(idx // width - gr) + abs(idx % width - gc)
        return dist

    if start == goal_flat:
        return PuzzleSolution(
            solver_name="sliding_puzzle",
            solved=True,
            steps=(),
            summary="Sliding puzzle is already solved.",
            metadata={"moves": 0, "nodes_expanded": 0},
        )

    # A* search with deterministic tie-breaking
    open_heap: list[tuple[int, int, int, tuple[int, ...]]] = []
    counter = 0
    heapq.heappush(open_heap, (_manhattan(start), 0, counter, start))
    g_score: dict[tuple[int, ...], int] = {start: 0}
    came_from: dict[tuple[int, ...], tuple[tuple[int, ...], int, tuple[int, int]]] = {}
    expanded = 0

    while open_heap and expanded < max_nodes:
        _, g, _, cur = heapq.heappop(open_heap)
        if g > g_score.get(cur, 10**9):
            continue
        expanded += 1
        if cur == goal_flat:
            raw_moves: list[tuple[int, tuple[int, int]]] = []
            node = cur
            while node in came_from:
                prev, tile_val, tile_coord = came_from[node]
                raw_moves.append((tile_val, tile_coord))
                node = prev
            raw_moves.reverse()
            steps = tuple(
                PuzzleStep(
                    step_index=i,
                    action="click_tile",
                    target=f"slider_tile:{tile_val}",
                    parameters={"tile_value": tile_val, "row": r, "col": c},
                    expected_postcondition=f"moved_tile:{tile_val}",
                    notes=f"Slide tile {tile_val} from ({r},{c}) into blank.",
                )
                for i, (tile_val, (r, c)) in enumerate(raw_moves)
            )
            return PuzzleSolution(
                solver_name="sliding_puzzle",
                solved=True,
                steps=steps,
                summary=f"Solved {height}x{width} sliding puzzle in {len(steps)} move(s).",
                metadata={"moves": len(steps), "nodes_expanded": expanded},
            )

        z = cur.index(0)
        zr, zc = z // width, z % width
        for dr, dc in ((-1, 0), (1, 0), (0, -1), (0, 1)):
            nr, nc = zr + dr, zc + dc
            if not (0 <= nr < height and 0 <= nc < width):
                continue
            nz = nr * width + nc
            nxt_list = list(cur)
            moved_val = nxt_list[nz]
            nxt_list[z], nxt_list[nz] = moved_val, 0
            nxt = tuple(nxt_list)
            ng = g + 1
            if ng < g_score.get(nxt, 10**9):
                g_score[nxt] = ng
                came_from[nxt] = (cur, moved_val, (nr, nc))
                counter += 1
                heapq.heappush(open_heap, (ng + _manhattan(nxt), ng, counter, nxt))

    return PuzzleSolution(
        solver_name="sliding_puzzle",
        solved=False,
        summary=f"Sliding puzzle node budget ({max_nodes}) exceeded.",
        metadata={"nodes_expanded": expanded, "reason": "node_budget_exceeded"},
    )


class SlidingPuzzleSolver(PuzzleSolver):
    name = "sliding_puzzle"

    def solve(self, state: Mapping[str, Any]) -> PuzzleSolution:
        return solve_sliding_puzzle(
            state["board"],
            goal=state.get("goal"),
            max_nodes=int(state.get("max_nodes", 50_000)),
        )


# Register all built-in solvers cleanly at import time
register_solver(TowerOfLifePipeSolver())
register_solver(ClockTowerCogSolver())
register_solver(FairyRingSolver())
register_solver(LightBoxSolver())
register_solver(SlidingPuzzleSolver())


def main(argv: Sequence[str] | None = None) -> int:
    import argparse
    import dataclasses
    import json

    parser = argparse.ArgumentParser(description="Deterministic local OSRS puzzle solvers.")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("list", help="List registered deterministic puzzle solvers.")
    p_solve = sub.add_parser("solve", help="Run a named solver against a JSON state payload.")
    p_solve.add_argument("solver_name")
    p_solve.add_argument("--state-json", required=True, help="JSON-encoded puzzle state dict")
    args = parser.parse_args(argv)
    if args.cmd == "list":
        print(json.dumps({"solvers": sorted(SOLVER_REGISTRY.keys())}, indent=2))
        return 0
    solver = get_solver(args.solver_name)
    sol = solver.solve(json.loads(args.state_json))
    print(json.dumps(dataclasses.asdict(sol), indent=2))
    return 0 if sol.solved else 1


if __name__ == "__main__":
    raise SystemExit(main())
