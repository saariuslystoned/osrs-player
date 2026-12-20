#!/usr/bin/env python3
"""Deterministic Offline OSRS Global World & Transport Graph Builder (Phase 3).

Compiles curated, live-incident-verified OSRS transports, gates, shortcuts,
hubs (W330 PoH, Fairy Rings, Spirit Trees), and wall/fence barriers into
`data/world_graph.json`. Optionally imports and merges an open-source
RuneLite Shortest Path `transports.tsv` dataset if supplied or present.

Python 3.12+ standard library only.
"""
from __future__ import annotations

import argparse
import csv
import json
import re
from pathlib import Path
from typing import Any, Iterable

try:
    from .world_graph import (
        DEFAULT_WORLD_GRAPH_PATH,
        Tile,
        TransitionContract,
        WallBarrier,
        WorldGraph,
        walk_cost_ticks,
    )
except ImportError:  # pragma: no cover - direct script execution
    from world_graph import (  # type: ignore[no-redef]
        DEFAULT_WORLD_GRAPH_PATH,
        Tile,
        TransitionContract,
        WallBarrier,
        WorldGraph,
        walk_cost_ticks,
    )

# Canonical verified OSRS Fairy Ring tiles (12 required + Zanaris, DJP, DLQ)
FAIRY_RINGS: dict[str, dict[str, Any]] = {
    "AJR": {"name": "Rellekka Slayer Cave", "tile": (2780, 3613, 0), "danger_tier": 0},
    "AKQ": {"name": "Piscatoris Hunter Area", "tile": (2319, 3619, 0), "danger_tier": 0},
    "ALP": {"name": "Lighthouse", "tile": (2503, 3636, 0), "danger_tier": 0},
    "BIP": {"name": "Polypore / Mort Myre Swamp", "tile": (3410, 3324, 0), "danger_tier": 0},
    "BIQ": {"name": "Kalphite / Kharidian Desert", "tile": (3251, 3095, 0), "danger_tier": 1},
    "BLR": {"name": "Legends' Guild", "tile": (2740, 3351, 0), "danger_tier": 0},
    "CIP": {"name": "Miscellania", "tile": (2513, 3884, 0), "danger_tier": 0},
    "CIQ": {"name": "Yanille Northwest", "tile": (2528, 3127, 0), "danger_tier": 0},
    "CKS": {"name": "Canifis", "tile": (3447, 3470, 0), "danger_tier": 0},
    "DIS": {"name": "Wizards' Tower", "tile": (3108, 3149, 0), "danger_tier": 0},
    "DJP": {"name": "Ardougne Tower of Life", "tile": (2658, 3230, 0), "danger_tier": 0},
    "DJR": {"name": "Chasm of Fire / Shayzien", "tile": (1455, 3658, 0), "danger_tier": 0},
    "DKR": {"name": "Edgeville / Grand Exchange", "tile": (3129, 3496, 0), "danger_tier": 0},
    "DLQ": {"name": "Kharidian Desert North of Nardah", "tile": (3423, 3016, 0), "danger_tier": 1},
    "ZANARIS": {"name": "Zanaris Hub", "tile": (2412, 4434, 0), "danger_tier": 0},
}

SPIRIT_TREES: dict[str, dict[str, Any]] = {
    "grand_exchange": {"name": "Grand Exchange", "tile": (3185, 3508, 0)},
    "tree_gnome_village": {"name": "Tree Gnome Village", "tile": (2542, 3170, 0)},
    "gnome_stronghold": {"name": "Tree Gnome Stronghold", "tile": (2461, 3444, 0)},
    "battlefield_of_khazard": {"name": "Battlefield of Khazard", "tile": (2555, 3259, 0)},
}

W330_POH_HUB: Tile = (1860, 5700, 0)
W330_POH_POOL: Tile = (1860, 5702, 0)

LANDMARKS: dict[str, Tile] = {
    # Hubs & major cities
    "ardougne_monastery": (2606, 3222, 0),
    "ardougne_market": (2662, 3305, 0),
    "w330_poh_hub": W330_POH_HUB,
    "w330_poh_ornate_pool": W330_POH_POOL,
    "rimmington_house_portal": (2954, 3224, 0),
    "grand_exchange": (3164, 3485, 0),
    "varrock_west_bank": (3185, 3436, 0),
    "varrock_square": (3213, 3424, 0),
    "varrock_east_bank": (3253, 3420, 0),
    "varrock_se_street": (3268, 3412, 0),
    "varrock_east_gate_inside": (3272, 3428, 0),
    "varrock_east_gate_outside": (3288, 3428, 0),
    "varrock_east_wall_deadend": (3290, 3398, 0),
    "asyff_fancy_dress_door_outside": (3276, 3398, 0),
    "asyff_fancy_dress_door_inside": (3279, 3398, 0),
    "asyff_fancy_dress_shop": (3281, 3398, 0),
    "lumbridge_courtyard": (3222, 3218, 0),
    "al_kharid_toll_west": (3267, 3227, 0),
    "al_kharid_toll_east": (3269, 3227, 0),
    "al_kharid_palace": (3293, 3163, 0),
    "emirs_arena": (3315, 3235, 0),
    "shantay_pass_north": (3303, 3122, 0),
    "shantay_pass_south": (3304, 3115, 0),
    "uzer_ruins_staging": (3488, 3090, 0),
    "uzer_agrith_naar_chamber": (3488, 9490, 0),
    "digsite_south_gate_outside": (3304, 3369, 0),
    "digsite_south_gate_inside": (3304, 3371, 0),
    "digsite_center": (3362, 3416, 0),
    "digsite_barge": (3362, 3445, 0),
    "fossil_island_camp": (3724, 3808, 0),
    "falador_square": (2965, 3379, 0),
    "camelot_courtyard": (2757, 3478, 0),
    "edgeville_bank": (3094, 3491, 0),
    "edgeville_glory": (3087, 3496, 0),
    "draynor_village": (3105, 3251, 0),
    "ferox_enclave": (3150, 3635, 0),
    "castle_wars": (2440, 3090, 0),
    "burthorpe": (2898, 3553, 0),
    "barbarian_outpost": (2520, 3571, 0),
    "wintertodt_camp": (1624, 3938, 0),
    "wizards_tower_entrance": (3114, 3179, 0),
    "the_outpost": (2430, 3348, 0),
    "eagles_eyrie": (3405, 3157, 0),
    "fishing_guild": (2611, 3392, 0),
    "mining_guild": (3046, 9762, 0),
    "crafting_guild": (2933, 3295, 0),
    "cooking_guild": (3143, 3440, 0),
    "woodcutting_guild": (1662, 3505, 0),
    "farming_guild": (1249, 3718, 0),
    "dwarf_cannon_south_gate_outside": (2567, 3455, 0),
    "dwarf_cannon_south_gate_inside": (2567, 3457, 0),
    "dwarf_cannon_camp": (2567, 3462, 0),
    "gnome_stronghold_hangar": (2482, 3486, 0),
    "crash_island_staging": (2894, 2727, 0),
    "ape_atoll_landing": (2802, 2707, 0),
    "lighthouse_mainland_rocks": (2514, 3614, 0),
    "lighthouse_island_rocks": (2514, 3622, 0),
    "lighthouse_door_outside": (2509, 3635, 0),
    "lighthouse_ground_staging": (2509, 3639, 0),
    "dagannoth_mother_cavern": (2515, 4629, 0),
    "port_sarim_docks": (3041, 3193, 0),
    "catherby_docks": (2792, 3414, 0),
    "brimhaven_docks": (2760, 3238, 0),
    "musa_point_docks": (2954, 3158, 0),
    "port_khazard_docks": (2674, 3144, 0),
    "kourend_castle": (1639, 3673, 0),
    "canifis_square": (3493, 3488, 0),
    # Fairy rings & spirit trees
    **{f"fairy_ring_{code.lower()}": info["tile"] for code, info in FAIRY_RINGS.items()},
    **{f"spirit_tree_{slug}": info["tile"] for slug, info in SPIRIT_TREES.items()},
}


def _curated_wall_barriers() -> list[WallBarrier]:
    """Static wall/fence/sea barriers preventing invalid straight-line local walks."""
    return [
        # Varrock Fancy Dress Shop (Asyff) walls + Varrock east city wall / fenced yard
        WallBarrier(
            barrier_id="varrock_east_city_wall_and_fenced_yard",
            plane=0, x1=3286, y1=3380, x2=3286, y2=3425,
            description="Varrock east city wall and fenced yard blocking east approach to Asyff",
        ),
        WallBarrier(
            barrier_id="varrock_fancy_dress_north_wall",
            plane=0, x1=3277, y1=3403, x2=3286, y2=3403,
            description="Fancy Dress Shop north exterior wall",
        ),
        WallBarrier(
            barrier_id="varrock_fancy_dress_south_wall",
            plane=0, x1=3277, y1=3393, x2=3286, y2=3393,
            description="Fancy Dress Shop south exterior wall",
        ),
        WallBarrier(
            barrier_id="varrock_fancy_dress_west_wall",
            plane=0, x1=3277, y1=3393, x2=3277, y2=3403,
            description="Fancy Dress Shop west wall (crossed only via DOOR contract)",
        ),
        # Shantay Pass Kharidian Desert border wall (seals full northern desert border)
        WallBarrier(
            barrier_id="shantay_pass_desert_wall",
            plane=0, x1=3190, y1=3118, x2=3560, y2=3118,
            description="Shantay Pass desert border wall requiring WARNING_MODAL_GATE",
        ),
        # Digsite perimeter fence (south + west fencing; crossed via southern gate at 3304,3369)
        WallBarrier(
            barrier_id="digsite_south_fence",
            plane=0, x1=3295, y1=3370, x2=3400, y2=3370,
            description="Southern Digsite perimeter fence (crossed via gate at 3304,3369)",
        ),
        WallBarrier(
            barrier_id="digsite_west_fence",
            plane=0, x1=3295, y1=3370, x2=3295, y2=3475,
            description="Western Digsite fence separating Varrock East road from Digsite",
        ),
        # Dwarf Cannon camp south fence
        WallBarrier(
            barrier_id="dwarf_cannon_south_fence",
            plane=0, x1=2550, y1=3456, x2=2590, y2=3456,
            description="Dwarf Cannon camp south perimeter fence",
        ),
        # Crash Island <-> Ape Atoll ocean channel
        WallBarrier(
            barrier_id="crash_island_ape_atoll_ocean",
            plane=0, x1=2845, y1=2650, x2=2845, y2=2820,
            description="Ocean channel separating Crash Island from Ape Atoll",
        ),
        # Lighthouse basalt sea channel + walls
        WallBarrier(
            barrier_id="lighthouse_basalt_channel",
            plane=0, x1=2490, y1=3618, x2=2535, y2=3618,
            description="Sea channel between mainland and Lighthouse island",
        ),
        WallBarrier(
            barrier_id="lighthouse_front_wall",
            plane=0, x1=2505, y1=3637, x2=2514, y2=3637,
            description="Lighthouse exterior wall (crossed via front door)",
        ),
        # Al Kharid / Lumbridge toll border fence
        WallBarrier(
            barrier_id="al_kharid_lumbridge_border_fence",
            plane=0, x1=3268, y1=3195, x2=3268, y2=3260,
            description="Lumbridge / Al Kharid border fence",
        ),
    ]


def _add_walk_link(
    edges: list[TransitionContract],
    edge_id: str,
    src: Tile,
    dst: Tile,
    *,
    name: str,
    bidirectional: bool = True,
    cost_override: int | None = None,
) -> None:
    cost = cost_override if cost_override is not None else max(1, walk_cost_ticks(src, dst))
    edges.append(
        TransitionContract(
            edge_id=edge_id if not bidirectional else f"{edge_id}_fwd",
            kind="WALK_LINK",
            src_tile=src,
            dst_tile=dst,
            danger_tier=0,
            pre_edge_staging_tile=None,
            requirements={},
            interaction={
                "target_name": name,
                "target_type": "walk",
                "action": "Walk",
                "expected_modal": None,
                "postcondition": {"dst_tile": list(dst), "radius": 3},
            },
            cost_ticks=cost,
            name=name,
        )
    )
    if bidirectional:
        edges.append(
            TransitionContract(
                edge_id=f"{edge_id}_rev",
                kind="WALK_LINK",
                src_tile=dst,
                dst_tile=src,
                danger_tier=0,
                pre_edge_staging_tile=None,
                requirements={},
                interaction={
                    "target_name": f"{name} (return)",
                    "target_type": "walk",
                    "action": "Walk",
                    "expected_modal": None,
                    "postcondition": {"dst_tile": list(src), "radius": 3},
                },
                cost_ticks=cost,
                name=f"{name} (return)",
            )
        )


def _curated_edges() -> list[TransitionContract]:
    edges: list[TransitionContract] = []

    # 1. Exact live-incident WARNING_MODAL_GATE, DOOR, SHORTCUT, STAIRS & BOSS edges
    edges.extend([
        # Shantay Pass (north -> south desert): WARNING_MODAL_GATE expecting "Proceed regardless"
        TransitionContract(
            edge_id="shantay_pass_enter_desert",
            kind="WARNING_MODAL_GATE",
            src_tile=(3303, 3122, 0),
            dst_tile=(3304, 3115, 0),
            danger_tier=1,
            pre_edge_staging_tile=(3303, 3122, 0),
            requirements={"items_any_of": [["shantay_pass", "desert_amulet_4"]]},
            interaction={
                "target_name": "Shantay pass",
                "target_type": "object",
                "action": "Go-through",
                "expected_modal": {
                    "kind": "WARNING_MODAL",
                    "title": "Desert Warning",
                    "confirm_option": "Proceed regardless",
                },
                "postcondition": {"dst_tile": [3304, 3115, 0], "radius": 2},
            },
            cost_ticks=4,
            name="Shantay Pass -> Kharidian Desert",
            notes="Live-incident gate: always stages at 3303,3122 and expects 'Proceed regardless' modal.",
        ),
        TransitionContract(
            edge_id="shantay_pass_exit_desert",
            kind="DOOR",
            src_tile=(3304, 3115, 0),
            dst_tile=(3303, 3122, 0),
            danger_tier=0,
            pre_edge_staging_tile=None,
            requirements={},
            interaction={
                "target_name": "Shantay pass",
                "target_type": "object",
                "action": "Go-through",
                "expected_modal": None,
                "postcondition": {"dst_tile": [3303, 3122, 0], "radius": 2},
            },
            cost_ticks=4,
            name="Shantay Pass -> Safe North",
        ),
        # Southern Digsite gate (3304,3369 <-> 3304,3371)
        TransitionContract(
            edge_id="digsite_south_gate_enter",
            kind="DOOR",
            src_tile=(3304, 3369, 0),
            dst_tile=(3304, 3371, 0),
            danger_tier=0,
            pre_edge_staging_tile=None,
            requirements={},
            interaction={
                "target_name": "Gate",
                "target_type": "object",
                "action": "Open",
                "expected_modal": None,
                "postcondition": {"dst_tile": [3304, 3371, 0], "radius": 2},
            },
            cost_ticks=3,
            name="Southern Digsite Gate (enter)",
        ),
        TransitionContract(
            edge_id="digsite_south_gate_exit",
            kind="DOOR",
            src_tile=(3304, 3371, 0),
            dst_tile=(3304, 3369, 0),
            danger_tier=0,
            pre_edge_staging_tile=None,
            requirements={},
            interaction={
                "target_name": "Gate",
                "target_type": "object",
                "action": "Open",
                "expected_modal": None,
                "postcondition": {"dst_tile": [3304, 3369, 0], "radius": 2},
            },
            cost_ticks=3,
            name="Southern Digsite Gate (exit)",
        ),
        # Varrock Fancy Dress Shop (Asyff) explicit street entry door (avoids east wall dead-end)
        TransitionContract(
            edge_id="varrock_fancy_dress_shop_door_enter",
            kind="DOOR",
            src_tile=(3276, 3398, 0),
            dst_tile=(3279, 3398, 0),
            danger_tier=0,
            pre_edge_staging_tile=None,
            requirements={},
            interaction={
                "target_name": "Door",
                "target_type": "object",
                "action": "Open",
                "expected_modal": None,
                "postcondition": {"dst_tile": [3279, 3398, 0], "radius": 2},
            },
            cost_ticks=3,
            name="Varrock Fancy Dress Shop (Asyff) West Street Door (enter)",
            notes="Explicit west street doorway avoiding the Varrock east city wall / fenced yard dead-end.",
        ),
        TransitionContract(
            edge_id="varrock_fancy_dress_shop_door_exit",
            kind="DOOR",
            src_tile=(3279, 3398, 0),
            dst_tile=(3276, 3398, 0),
            danger_tier=0,
            pre_edge_staging_tile=None,
            requirements={},
            interaction={
                "target_name": "Door",
                "target_type": "object",
                "action": "Open",
                "expected_modal": None,
                "postcondition": {"dst_tile": [3276, 3398, 0], "radius": 2},
            },
            cost_ticks=3,
            name="Varrock Fancy Dress Shop (Asyff) West Street Door (exit)",
        ),
        # Dwarf Cannon camp south gate
        TransitionContract(
            edge_id="dwarf_cannon_south_gate_enter",
            kind="DOOR",
            src_tile=(2567, 3455, 0),
            dst_tile=(2567, 3457, 0),
            danger_tier=0,
            pre_edge_staging_tile=None,
            requirements={},
            interaction={
                "target_name": "Gate",
                "target_type": "object",
                "action": "Open",
                "expected_modal": None,
                "postcondition": {"dst_tile": [2567, 3457, 0], "radius": 2},
            },
            cost_ticks=3,
            name="Dwarf Cannon Camp South Gate (enter)",
        ),
        TransitionContract(
            edge_id="dwarf_cannon_south_gate_exit",
            kind="DOOR",
            src_tile=(2567, 3457, 0),
            dst_tile=(2567, 3455, 0),
            danger_tier=0,
            pre_edge_staging_tile=None,
            requirements={},
            interaction={
                "target_name": "Gate",
                "target_type": "object",
                "action": "Open",
                "expected_modal": None,
                "postcondition": {"dst_tile": [2567, 3455, 0], "radius": 2},
            },
            cost_ticks=3,
            name="Dwarf Cannon Camp South Gate (exit)",
        ),
        # Al Kharid / Lumbridge Toll Gate
        TransitionContract(
            edge_id="al_kharid_toll_gate_east",
            kind="DOOR",
            src_tile=(3267, 3227, 0),
            dst_tile=(3269, 3227, 0),
            danger_tier=0,
            pre_edge_staging_tile=None,
            requirements={},
            interaction={
                "target_name": "Gate",
                "target_type": "object",
                "action": "Pay-toll(10gp)",
                "expected_modal": None,
                "postcondition": {"dst_tile": [3269, 3227, 0], "radius": 2},
            },
            cost_ticks=3,
            name="Al Kharid Toll Gate (east)",
        ),
        TransitionContract(
            edge_id="al_kharid_toll_gate_west",
            kind="DOOR",
            src_tile=(3269, 3227, 0),
            dst_tile=(3267, 3227, 0),
            danger_tier=0,
            pre_edge_staging_tile=None,
            requirements={},
            interaction={
                "target_name": "Gate",
                "target_type": "object",
                "action": "Pay-toll(10gp)",
                "expected_modal": None,
                "postcondition": {"dst_tile": [3267, 3227, 0], "radius": 2},
            },
            cost_ticks=3,
            name="Al Kharid Toll Gate (west)",
        ),
        # Ape Atoll: Daero/Waydar glider -> Crash Island (safe staging) -> Lumdo boat -> Ape Atoll (danger_tier=2)
        TransitionContract(
            edge_id="daero_waydar_to_crash_island",
            kind="CHARTER_BOAT",
            src_tile=(2482, 3486, 0),
            dst_tile=(2894, 2727, 0),
            danger_tier=0,
            pre_edge_staging_tile=None,
            requirements={"quests": ["monkey_madness_i_started"]},
            interaction={
                "target_name": "Daero",
                "target_type": "npc",
                "action": "Travel",
                "expected_modal": None,
                "expected_dialogue": ["Yes, take me to the hangar", "Fly to Crash Island"],
                "postcondition": {"dst_tile": [2894, 2727, 0], "radius": 5},
            },
            cost_ticks=14,
            name="Gnome Stronghold Hangar -> Crash Island (Daero/Waydar)",
        ),
        TransitionContract(
            edge_id="crash_island_to_ape_atoll",
            kind="CHARTER_BOAT",
            src_tile=(2894, 2727, 0),
            dst_tile=(2802, 2707, 0),
            danger_tier=2,
            pre_edge_staging_tile=(2894, 2727, 0),
            requirements={"quests": ["monkey_madness_i_started"]},
            interaction={
                "target_name": "Lumdo",
                "target_type": "npc",
                "action": "Travel",
                "expected_modal": None,
                "expected_dialogue": ["Take me to Ape Atoll"],
                "postcondition": {"dst_tile": [2802, 2707, 0], "radius": 5},
            },
            cost_ticks=10,
            name="Crash Island -> Ape Atoll (Lumdo boat)",
            notes="Mandatory pre-edge staging on Crash Island before crossing into hostile Ape Atoll.",
        ),
        TransitionContract(
            edge_id="ape_atoll_to_crash_island",
            kind="CHARTER_BOAT",
            src_tile=(2802, 2707, 0),
            dst_tile=(2894, 2727, 0),
            danger_tier=0,
            pre_edge_staging_tile=None,
            requirements={"quests": ["monkey_madness_i_started"]},
            interaction={
                "target_name": "Lumdo",
                "target_type": "npc",
                "action": "Travel",
                "expected_modal": None,
                "postcondition": {"dst_tile": [2894, 2727, 0], "radius": 5},
            },
            cost_ticks=10,
            name="Ape Atoll -> Crash Island (Lumdo boat)",
        ),
        # Lighthouse stepping stones + front door + Dagannoth Mother ladder (danger_tier=2)
        TransitionContract(
            edge_id="lighthouse_basalt_stones_north",
            kind="SHORTCUT",
            src_tile=(2514, 3614, 0),
            dst_tile=(2514, 3622, 0),
            danger_tier=0,
            pre_edge_staging_tile=None,
            requirements={},
            interaction={
                "target_name": "Basalt rock",
                "target_type": "object",
                "action": "Jump-across",
                "expected_modal": None,
                "postcondition": {"dst_tile": [2514, 3622, 0], "radius": 2},
            },
            cost_ticks=8,
            name="Lighthouse Basalt Stepping Stones (north)",
        ),
        TransitionContract(
            edge_id="lighthouse_basalt_stones_south",
            kind="SHORTCUT",
            src_tile=(2514, 3622, 0),
            dst_tile=(2514, 3614, 0),
            danger_tier=0,
            pre_edge_staging_tile=None,
            requirements={},
            interaction={
                "target_name": "Basalt rock",
                "target_type": "object",
                "action": "Jump-across",
                "expected_modal": None,
                "postcondition": {"dst_tile": [2514, 3614, 0], "radius": 2},
            },
            cost_ticks=8,
            name="Lighthouse Basalt Stepping Stones (south)",
        ),
        TransitionContract(
            edge_id="lighthouse_front_door_enter",
            kind="DOOR",
            src_tile=(2509, 3635, 0),
            dst_tile=(2509, 3639, 0),
            danger_tier=0,
            pre_edge_staging_tile=None,
            requirements={},
            interaction={
                "target_name": "Doorway",
                "target_type": "object",
                "action": "Walk-through",
                "expected_modal": None,
                "postcondition": {"dst_tile": [2509, 3639, 0], "radius": 2},
            },
            cost_ticks=3,
            name="Lighthouse Front Door (enter)",
        ),
        TransitionContract(
            edge_id="lighthouse_front_door_exit",
            kind="DOOR",
            src_tile=(2509, 3639, 0),
            dst_tile=(2509, 3635, 0),
            danger_tier=0,
            pre_edge_staging_tile=None,
            requirements={},
            interaction={
                "target_name": "Doorway",
                "target_type": "object",
                "action": "Walk-through",
                "expected_modal": None,
                "postcondition": {"dst_tile": [2509, 3635, 0], "radius": 2},
            },
            cost_ticks=3,
            name="Lighthouse Front Door (exit)",
        ),
        TransitionContract(
            edge_id="lighthouse_dagannoth_ladder_down",
            kind="STAIRS",
            src_tile=(2509, 3639, 0),
            dst_tile=(2515, 4629, 0),
            danger_tier=2,
            pre_edge_staging_tile=(2509, 3639, 0),
            requirements={"quests": ["horror_from_the_deep_started"]},
            interaction={
                "target_name": "Iron ladder",
                "target_type": "object",
                "action": "Climb-down",
                "expected_modal": None,
                "postcondition": {"dst_tile": [2515, 4629, 0], "radius": 3},
            },
            cost_ticks=4,
            name="Lighthouse Iron Ladder -> Dagannoth Mother Cavern",
        ),
        TransitionContract(
            edge_id="lighthouse_dagannoth_ladder_up",
            kind="STAIRS",
            src_tile=(2515, 4629, 0),
            dst_tile=(2509, 3639, 0),
            danger_tier=0,
            pre_edge_staging_tile=None,
            requirements={},
            interaction={
                "target_name": "Iron ladder",
                "target_type": "object",
                "action": "Climb-up",
                "expected_modal": None,
                "postcondition": {"dst_tile": [2509, 3639, 0], "radius": 3},
            },
            cost_ticks=4,
            name="Dagannoth Mother Cavern -> Lighthouse Ground Floor",
        ),
        # Uzer / Agrith-Naar boss entry (danger_tier=2)
        TransitionContract(
            edge_id="uzer_agrith_naar_portal_enter",
            kind="WARNING_MODAL_GATE",
            src_tile=(3488, 3090, 0),
            dst_tile=(3488, 9490, 0),
            danger_tier=2,
            pre_edge_staging_tile=(3488, 3090, 0),
            requirements={"quests": ["shadow_of_the_storm_started"], "items": ["darklight"]},
            interaction={
                "target_name": "Dark portal",
                "target_type": "object",
                "action": "Enter",
                "expected_modal": {
                    "kind": "WARNING_MODAL",
                    "title": "Shadow of the Storm Warning",
                    "confirm_option": "Yes, enter",
                },
                "postcondition": {"dst_tile": [3488, 9490, 0], "y_gte": 6400},
            },
            cost_ticks=5,
            name="Ruins of Uzer -> Agrith-Naar Boss Chamber",
        ),
        # Digsite Barge -> Fossil Island
        TransitionContract(
            edge_id="digsite_barge_to_fossil_island",
            kind="CHARTER_BOAT",
            src_tile=(3362, 3445, 0),
            dst_tile=(3724, 3808, 0),
            danger_tier=0,
            pre_edge_staging_tile=None,
            requirements={"quests": ["bone_voyage"]},
            interaction={
                "target_name": "Barge guard",
                "target_type": "npc",
                "action": "Quick-Travel",
                "expected_modal": None,
                "postcondition": {"dst_tile": [3724, 3808, 0], "radius": 6},
            },
            cost_ticks=12,
            name="Digsite Barge -> Fossil Island",
        ),
        TransitionContract(
            edge_id="fossil_island_to_digsite_barge",
            kind="CHARTER_BOAT",
            src_tile=(3724, 3808, 0),
            dst_tile=(3362, 3445, 0),
            danger_tier=0,
            pre_edge_staging_tile=None,
            requirements={"quests": ["bone_voyage"]},
            interaction={
                "target_name": "Rowboat",
                "target_type": "object",
                "action": "Travel",
                "expected_modal": None,
                "postcondition": {"dst_tile": [3362, 3445, 0], "radius": 6},
            },
            cost_ticks=12,
            name="Fossil Island -> Digsite Barge",
        ),
    ])

    # 2. All Fairy Ring pairwise links + W330 PoH Fairy Ring links
    fairy_reqs = {
        "quests": ["fairytale_ii_started"],
        "items_any_of": [["dramen_staff", "lunar_staff", "lumbridge_elite_diary"]],
    }
    for src_code, src_info in sorted(FAIRY_RINGS.items()):
        for dst_code, dst_info in sorted(FAIRY_RINGS.items()):
            if src_code == dst_code:
                continue
            dt = int(dst_info["danger_tier"])
            edges.append(
                TransitionContract(
                    edge_id=f"fairy_ring_{src_code.lower()}_to_{dst_code.lower()}",
                    kind="FAIRY_RING",
                    src_tile=src_info["tile"],
                    dst_tile=dst_info["tile"],
                    danger_tier=dt,
                    pre_edge_staging_tile=src_info["tile"] if dt >= 1 else None,
                    requirements=fairy_reqs,
                    interaction={
                        "target_name": "Fairy ring",
                        "target_type": "object",
                        "action": "Configure",
                        "code": dst_code,
                        "expected_modal": None,
                        "postcondition": {"dst_tile": list(dst_info["tile"]), "radius": 2},
                    },
                    cost_ticks=10,
                    name=f"Fairy Ring {src_code} -> {dst_code} ({dst_info['name']})",
                )
            )
        # W330 PoH Fairy Ring -> each destination ring
        dt = int(src_info["danger_tier"])
        edges.append(
            TransitionContract(
                edge_id=f"poh_fairy_ring_to_{src_code.lower()}",
                kind="FAIRY_RING",
                src_tile=W330_POH_HUB,
                dst_tile=src_info["tile"],
                danger_tier=dt,
                pre_edge_staging_tile=W330_POH_HUB if dt >= 1 else None,
                requirements=fairy_reqs,
                interaction={
                    "target_name": "Fairy ring",
                    "target_type": "object",
                    "action": "Configure",
                    "code": src_code,
                    "expected_modal": None,
                    "postcondition": {"dst_tile": list(src_info["tile"]), "radius": 2},
                },
                cost_ticks=8,
                name=f"W330 PoH Fairy Ring -> {src_code} ({src_info['name']})",
            )
        )

    # 3. Spirit Trees pairwise links + W330 PoH Spirit Tree links
    spirit_reqs = {"quests": ["tree_gnome_village"]}
    for src_slug, src_info in sorted(SPIRIT_TREES.items()):
        for dst_slug, dst_info in sorted(SPIRIT_TREES.items()):
            if src_slug == dst_slug:
                continue
            edges.append(
                TransitionContract(
                    edge_id=f"spirit_tree_{src_slug}_to_{dst_slug}",
                    kind="SPIRIT_TREE",
                    src_tile=src_info["tile"],
                    dst_tile=dst_info["tile"],
                    danger_tier=0,
                    pre_edge_staging_tile=None,
                    requirements=spirit_reqs,
                    interaction={
                        "target_name": "Spirit tree",
                        "target_type": "object",
                        "action": "Travel",
                        "destination": dst_info["name"],
                        "expected_modal": None,
                        "postcondition": {"dst_tile": list(dst_info["tile"]), "radius": 3},
                    },
                    cost_ticks=8,
                    name=f"Spirit Tree {src_info['name']} -> {dst_info['name']}",
                )
            )
        edges.append(
            TransitionContract(
                edge_id=f"poh_spirit_tree_to_{src_slug}",
                kind="SPIRIT_TREE",
                src_tile=W330_POH_HUB,
                dst_tile=src_info["tile"],
                danger_tier=0,
                pre_edge_staging_tile=None,
                requirements=spirit_reqs,
                interaction={
                    "target_name": "Spirit tree",
                    "target_type": "object",
                    "action": "Travel",
                    "destination": src_info["name"],
                    "expected_modal": None,
                    "postcondition": {"dst_tile": list(src_info["tile"]), "radius": 3},
                },
                cost_ticks=7,
                name=f"W330 PoH Spirit Tree -> {src_info['name']}",
            )
        )

    # 4. W330 PoH Hub (Rimmington portal, Ornate Pool, Jewellery Box, Portal Nexus)
    edges.extend([
        TransitionContract(
            edge_id="rimmington_portal_to_w330_poh",
            kind="DOOR",
            src_tile=(2954, 3224, 0),
            dst_tile=W330_POH_HUB,
            danger_tier=0,
            pre_edge_staging_tile=None,
            requirements={},
            interaction={
                "target_name": "Portal",
                "target_type": "object",
                "action": "Friend's house",
                "expected_modal": None,
                "postcondition": {"in_poh": True},
            },
            cost_ticks=6,
            name="Rimmington House Portal -> W330 PoH Hub",
        ),
        TransitionContract(
            edge_id="w330_poh_ornate_pool_drink",
            kind="SHORTCUT",
            src_tile=W330_POH_HUB,
            dst_tile=W330_POH_POOL,
            danger_tier=0,
            pre_edge_staging_tile=None,
            requirements={},
            interaction={
                "target_name": "Ornate rejuvenation pool",
                "target_type": "object",
                "action": "Drink",
                "expected_modal": None,
                "postcondition": {"restored_vitals": True},
            },
            cost_ticks=3,
            name="W330 PoH Ornate Rejuvenation Pool",
        ),
        TransitionContract(
            edge_id="w330_poh_ornate_pool_return",
            kind="WALK_LINK",
            src_tile=W330_POH_POOL,
            dst_tile=W330_POH_HUB,
            danger_tier=0,
            pre_edge_staging_tile=None,
            requirements={},
            interaction={
                "target_name": "PoH hub",
                "target_type": "walk",
                "action": "Walk",
                "expected_modal": None,
                "postcondition": {"dst_tile": list(W330_POH_HUB), "radius": 2},
            },
            cost_ticks=1,
            name="W330 PoH Pool -> Hub",
        ),
    ])

    poh_jewellery_destinations: list[tuple[str, str, Tile]] = [
        ("emirs_arena", "Emir's Arena", (3315, 3235, 0)),
        ("castle_wars", "Castle Wars", (2440, 3090, 0)),
        ("ferox_enclave", "Ferox Enclave", (3150, 3635, 0)),
        ("burthorpe", "Burthorpe", (2898, 3553, 0)),
        ("barbarian_outpost", "Barbarian Outpost", (2520, 3571, 0)),
        ("wintertodt", "Wintertodt Camp", (1624, 3938, 0)),
        ("edgeville", "Edgeville", (3087, 3496, 0)),
        ("karamja", "Karamja", (2918, 3176, 0)),
        ("draynor_village", "Draynor Village", (3105, 3251, 0)),
        ("al_kharid", "Al Kharid", (3293, 3163, 0)),
        ("fishing_guild", "Fishing Guild", (2611, 3392, 0)),
        ("mining_guild", "Mining Guild", (3046, 9762, 0)),
        ("crafting_guild", "Crafting Guild", (2933, 3295, 0)),
        ("cooking_guild", "Cooking Guild", (3143, 3440, 0)),
        ("woodcutting_guild", "Woodcutting Guild", (1662, 3505, 0)),
        ("farming_guild", "Farming Guild", (1249, 3718, 0)),
        ("grand_exchange", "Grand Exchange", (3164, 3485, 0)),
    ]
    for slug, label, dst in poh_jewellery_destinations:
        edges.append(
            TransitionContract(
                edge_id=f"poh_jewellery_box_{slug}",
                kind="TELEPORT",
                src_tile=W330_POH_HUB,
                dst_tile=dst,
                danger_tier=0,
                pre_edge_staging_tile=None,
                requirements={},
                interaction={
                    "target_name": "Ornate jewellery box",
                    "target_type": "object",
                    "action": "Teleport Menu",
                    "destination": label,
                    "expected_modal": None,
                    "postcondition": {"dst_tile": list(dst), "radius": 4},
                },
                cost_ticks=6,
                name=f"W330 PoH Jewellery Box -> {label}",
            )
        )

    poh_portal_nexus_destinations: list[tuple[str, str, Tile]] = [
        ("varrock", "Varrock", (3213, 3424, 0)),
        ("lumbridge", "Lumbridge", (3222, 3218, 0)),
        ("falador", "Falador", (2965, 3379, 0)),
        ("camelot", "Camelot", (2757, 3478, 0)),
        ("ardougne", "Ardougne", (2662, 3305, 0)),
        ("kourend", "Kourend Castle", (1639, 3673, 0)),
        ("canifis", "Kharyrll (Canifis)", (3493, 3488, 0)),
        ("digsite", "Senntisten (Digsite)", (3322, 3336, 0)),
    ]
    for slug, label, dst in poh_portal_nexus_destinations:
        edges.append(
            TransitionContract(
                edge_id=f"poh_portal_nexus_{slug}",
                kind="TELEPORT",
                src_tile=W330_POH_HUB,
                dst_tile=dst,
                danger_tier=0,
                pre_edge_staging_tile=None,
                requirements={},
                interaction={
                    "target_name": "Portal Nexus",
                    "target_type": "object",
                    "action": "Teleport Menu",
                    "destination": label,
                    "expected_modal": None,
                    "postcondition": {"dst_tile": list(dst), "radius": 4},
                },
                cost_ticks=6,
                name=f"W330 PoH Portal Nexus -> {label}",
            )
        )

    # 5. Anywhere-usable Jewelry, Cloak, Spell & Tablet Teleports
    anywhere_teleports: list[tuple[str, str, Tile, dict[str, Any], dict[str, Any], int]] = [
        (
            "tp_ardougne_cloak_monastery",
            "Ardougne Cloak -> Monastery",
            (2606, 3222, 0),
            {"items_any_of": [["ardougne_cloak", "ardougne_cloak_1", "ardougne_cloak_2", "ardougne_cloak_3", "ardougne_cloak_4"]]},
            {"target_name": "Ardougne cloak", "target_type": "item", "action": "Monastery Teleport"},
            4,
        ),
        (
            "tp_varrock_tab",
            "Varrock Teleport Tab",
            (3213, 3424, 0),
            {"items": ["varrock_teleport_tab"]},
            {"target_name": "Varrock teleport", "target_type": "item", "action": "Break"},
            4,
        ),
        (
            "tp_varrock_spell",
            "Varrock Teleport Spell",
            (3213, 3424, 0),
            {"skills": {"magic": 25}, "items": ["law_rune", "air_rune", "fire_rune"]},
            {"target_name": "Varrock Teleport", "target_type": "spell", "action": "Cast"},
            4,
        ),
        (
            "tp_lumbridge_tab",
            "Lumbridge Teleport Tab",
            (3222, 3218, 0),
            {"items": ["lumbridge_teleport_tab"]},
            {"target_name": "Lumbridge teleport", "target_type": "item", "action": "Break"},
            4,
        ),
        (
            "tp_falador_tab",
            "Falador Teleport Tab",
            (2965, 3379, 0),
            {"items": ["falador_teleport_tab"]},
            {"target_name": "Falador teleport", "target_type": "item", "action": "Break"},
            4,
        ),
        (
            "tp_camelot_tab",
            "Camelot Teleport Tab",
            (2757, 3478, 0),
            {"items": ["camelot_teleport_tab"]},
            {"target_name": "Camelot teleport", "target_type": "item", "action": "Break"},
            4,
        ),
        (
            "tp_house_tab_w330_poh",
            "Teleport to House Tab -> W330 PoH Hub",
            W330_POH_HUB,
            {"items": ["house_teleport_tab"]},
            {"target_name": "Teleport to house", "target_type": "item", "action": "Break"},
            4,
        ),
        # Ring of Dueling
        (
            "tp_ring_of_dueling_emirs_arena",
            "Ring of Dueling -> Emir's Arena",
            (3315, 3235, 0),
            {"items": ["ring_of_dueling"]},
            {"target_name": "Ring of dueling", "target_type": "item", "action": "Emir's Arena"},
            4,
        ),
        (
            "tp_ring_of_dueling_castle_wars",
            "Ring of Dueling -> Castle Wars",
            (2440, 3090, 0),
            {"items": ["ring_of_dueling"]},
            {"target_name": "Ring of dueling", "target_type": "item", "action": "Castle Wars"},
            4,
        ),
        (
            "tp_ring_of_dueling_ferox_enclave",
            "Ring of Dueling -> Ferox Enclave",
            (3150, 3635, 0),
            {"items": ["ring_of_dueling"]},
            {"target_name": "Ring of dueling", "target_type": "item", "action": "Ferox Enclave"},
            4,
        ),
        # Games Necklace
        (
            "tp_games_necklace_burthorpe",
            "Games Necklace -> Burthorpe",
            (2898, 3553, 0),
            {"items": ["games_necklace"]},
            {"target_name": "Games necklace", "target_type": "item", "action": "Burthorpe"},
            4,
        ),
        (
            "tp_games_necklace_barbarian_outpost",
            "Games Necklace -> Barbarian Outpost",
            (2520, 3571, 0),
            {"items": ["games_necklace"]},
            {"target_name": "Games necklace", "target_type": "item", "action": "Barbarian Outpost"},
            4,
        ),
        (
            "tp_games_necklace_wintertodt",
            "Games Necklace -> Wintertodt Camp",
            (1624, 3938, 0),
            {"items": ["games_necklace"]},
            {"target_name": "Games necklace", "target_type": "item", "action": "Wintertodt Camp"},
            4,
        ),
        # Necklace of Passage
        (
            "tp_necklace_of_passage_wizards_tower",
            "Necklace of Passage -> Wizards' Tower",
            (3114, 3179, 0),
            {"items": ["necklace_of_passage"]},
            {"target_name": "Necklace of passage", "target_type": "item", "action": "Wizards' Tower"},
            4,
        ),
        (
            "tp_necklace_of_passage_the_outpost",
            "Necklace of Passage -> The Outpost",
            (2430, 3348, 0),
            {"items": ["necklace_of_passage"]},
            {"target_name": "Necklace of passage", "target_type": "item", "action": "The Outpost"},
            4,
        ),
        (
            "tp_necklace_of_passage_eagles_eyrie",
            "Necklace of Passage -> Eagle's Eyrie",
            (3405, 3157, 0),
            {"items": ["necklace_of_passage"]},
            {"target_name": "Necklace of passage", "target_type": "item", "action": "Eagle's Eyrie"},
            4,
        ),
        # Amulet of Glory
        (
            "tp_glory_edgeville",
            "Amulet of Glory -> Edgeville",
            (3087, 3496, 0),
            {"items": ["amulet_of_glory"]},
            {"target_name": "Amulet of glory", "target_type": "item", "action": "Edgeville"},
            4,
        ),
        (
            "tp_glory_karamja",
            "Amulet of Glory -> Karamja",
            (2918, 3176, 0),
            {"items": ["amulet_of_glory"]},
            {"target_name": "Amulet of glory", "target_type": "item", "action": "Karamja"},
            4,
        ),
        (
            "tp_glory_draynor",
            "Amulet of Glory -> Draynor Village",
            (3105, 3251, 0),
            {"items": ["amulet_of_glory"]},
            {"target_name": "Amulet of glory", "target_type": "item", "action": "Draynor Village"},
            4,
        ),
        (
            "tp_glory_al_kharid",
            "Amulet of Glory -> Al Kharid",
            (3293, 3163, 0),
            {"items": ["amulet_of_glory"]},
            {"target_name": "Amulet of glory", "target_type": "item", "action": "Al Kharid"},
            4,
        ),
        # Skills Necklace
        (
            "tp_skills_necklace_fishing_guild",
            "Skills Necklace -> Fishing Guild",
            (2611, 3392, 0),
            {"items": ["skills_necklace"]},
            {"target_name": "Skills necklace", "target_type": "item", "action": "Fishing Guild"},
            4,
        ),
        (
            "tp_skills_necklace_mining_guild",
            "Skills Necklace -> Mining Guild",
            (3046, 9762, 0),
            {"items": ["skills_necklace"]},
            {"target_name": "Skills necklace", "target_type": "item", "action": "Mining Guild"},
            4,
        ),
        (
            "tp_skills_necklace_crafting_guild",
            "Skills Necklace -> Crafting Guild",
            (2933, 3295, 0),
            {"items": ["skills_necklace"]},
            {"target_name": "Skills necklace", "target_type": "item", "action": "Crafting Guild"},
            4,
        ),
        (
            "tp_skills_necklace_cooking_guild",
            "Skills Necklace -> Cooking Guild",
            (3143, 3440, 0),
            {"items": ["skills_necklace"]},
            {"target_name": "Skills necklace", "target_type": "item", "action": "Cooking Guild"},
            4,
        ),
        (
            "tp_skills_necklace_woodcutting_guild",
            "Skills Necklace -> Woodcutting Guild",
            (1662, 3505, 0),
            {"items": ["skills_necklace"]},
            {"target_name": "Skills necklace", "target_type": "item", "action": "Woodcutting Guild"},
            4,
        ),
        (
            "tp_skills_necklace_farming_guild",
            "Skills Necklace -> Farming Guild",
            (1249, 3718, 0),
            {"items": ["skills_necklace"]},
            {"target_name": "Skills necklace", "target_type": "item", "action": "Farming Guild"},
            4,
        ),
        # Digsite Pendant
        (
            "tp_digsite_pendant_digsite",
            "Digsite Pendant -> Digsite",
            (3341, 3445, 0),
            {"items": ["digsite_pendant"]},
            {"target_name": "Digsite pendant", "target_type": "item", "action": "Digsite"},
            4,
        ),
    ]
    for eid, name, dst, reqs, interaction, cost in anywhere_teleports:
        edges.append(
            TransitionContract(
                edge_id=eid,
                kind="TELEPORT",
                src_tile=None,
                dst_tile=dst,
                danger_tier=0,
                pre_edge_staging_tile=None,
                requirements=reqs,
                interaction={
                    **interaction,
                    "expected_modal": None,
                    "postcondition": {"dst_tile": list(dst), "radius": 4},
                },
                cost_ticks=cost,
                name=name,
                from_anywhere=True,
            )
        )

    # 6. Charter Ships (major ports)
    charter_ports = [
        ("port_sarim", "Port Sarim", (3041, 3193, 0)),
        ("catherby", "Catherby", (2792, 3414, 0)),
        ("brimhaven", "Brimhaven", (2760, 3238, 0)),
        ("musa_point", "Musa Point", (2954, 3158, 0)),
        ("port_khazard", "Port Khazard", (2674, 3144, 0)),
    ]
    for i, (s_slug, s_name, s_tile) in enumerate(charter_ports):
        for j, (d_slug, d_name, d_tile) in enumerate(charter_ports):
            if i == j:
                continue
            edges.append(
                TransitionContract(
                    edge_id=f"charter_{s_slug}_to_{d_slug}",
                    kind="CHARTER_BOAT",
                    src_tile=s_tile,
                    dst_tile=d_tile,
                    danger_tier=0,
                    pre_edge_staging_tile=None,
                    requirements={},
                    interaction={
                        "target_name": "Trader Crewmember",
                        "target_type": "npc",
                        "action": "Charter",
                        "destination": d_name,
                        "expected_modal": None,
                        "postcondition": {"dst_tile": list(d_tile), "radius": 5},
                    },
                    cost_ticks=18,
                    name=f"Charter Ship {s_name} -> {d_name}",
                )
            )

    # 7. Regional overland WALK_LINK backbone (guarantees connected overland fallback)
    road_links: list[tuple[str, Tile, Tile, str]] = [
        # Varrock city street network (including East Gate bypass around solid east wall)
        ("walk_varrock_wbank_square", (3185, 3436, 0), (3213, 3424, 0), "Varrock West Bank <-> Varrock Square"),
        ("walk_varrock_square_ebank", (3213, 3424, 0), (3253, 3420, 0), "Varrock Square <-> Varrock East Bank"),
        ("walk_varrock_ebank_sestreet", (3253, 3420, 0), (3268, 3412, 0), "Varrock East Bank <-> SE Street"),
        ("walk_varrock_sestreet_asyff_door", (3268, 3412, 0), (3276, 3398, 0), "SE Street <-> Fancy Dress Shop Door"),
        ("walk_varrock_ebank_egate_in", (3253, 3420, 0), (3272, 3428, 0), "Varrock East Bank <-> East Gate (inside)"),
        ("walk_varrock_egate_passage", (3272, 3428, 0), (3288, 3428, 0), "Varrock East Gate Road"),
        ("walk_varrock_egate_out_deadend", (3288, 3428, 0), (3290, 3398, 0), "Outside Varrock East Wall Road"),
        ("walk_varrock_egate_out_digsite_south", (3288, 3428, 0), (3304, 3369, 0), "Varrock East -> Southern Digsite Gate"),
        ("walk_digsite_gate_center", (3304, 3371, 0), (3362, 3416, 0), "Southern Digsite Gate -> Digsite Center"),
        ("walk_digsite_center_barge", (3362, 3416, 0), (3362, 3445, 0), "Digsite Center -> Digsite Barge"),
        # Varrock <-> Lumbridge <-> Al Kharid <-> Shantay Pass <-> Uzer
        ("walk_varrock_lumbridge_road", (3213, 3424, 0), (3222, 3218, 0), "Varrock <-> Lumbridge Road"),
        ("walk_lumbridge_alkharid_toll", (3222, 3218, 0), (3267, 3227, 0), "Lumbridge <-> Al Kharid Toll Gate"),
        ("walk_alkharid_toll_palace", (3269, 3227, 0), (3293, 3163, 0), "Al Kharid Toll Gate <-> Al Kharid Palace"),
        ("walk_emirs_arena_palace", (3315, 3235, 0), (3293, 3163, 0), "Emir's Arena <-> Al Kharid Palace"),
        ("walk_alkharid_palace_shantay", (3293, 3163, 0), (3303, 3122, 0), "Al Kharid Palace <-> Shantay Pass North"),
        ("walk_shantay_south_uzer", (3304, 3115, 0), (3488, 3090, 0), "Shantay Pass South <-> Ruins of Uzer"),
        ("walk_dlq_uzer", (3423, 3016, 0), (3488, 3090, 0), "Fairy Ring DLQ <-> Ruins of Uzer"),
        # Varrock <-> Edgeville <-> Falador <-> Camelot <-> Ardougne <-> Gnome Stronghold
        ("walk_varrock_ge", (3185, 3436, 0), (3164, 3485, 0), "Varrock West Bank <-> Grand Exchange"),
        ("walk_ge_edgeville", (3164, 3485, 0), (3094, 3491, 0), "Grand Exchange <-> Edgeville"),
        ("walk_edgeville_falador", (3094, 3491, 0), (2965, 3379, 0), "Edgeville <-> Falador"),
        ("walk_falador_draynor", (2965, 3379, 0), (3105, 3251, 0), "Falador <-> Draynor"),
        ("walk_draynor_lumbridge", (3105, 3251, 0), (3222, 3218, 0), "Draynor <-> Lumbridge"),
        ("walk_draynor_port_sarim", (3105, 3251, 0), (3041, 3193, 0), "Draynor <-> Port Sarim"),
        ("walk_port_sarim_rimmington", (3041, 3193, 0), (2954, 3224, 0), "Port Sarim <-> Rimmington Portal"),
        ("walk_falador_catherby", (2965, 3379, 0), (2792, 3414, 0), "Falador <-> White Wolf Mountain <-> Catherby"),
        ("walk_catherby_camelot", (2792, 3414, 0), (2757, 3478, 0), "Catherby <-> Camelot"),
        ("walk_camelot_fishing_guild", (2757, 3478, 0), (2611, 3392, 0), "Camelot <-> Fishing Guild"),
        ("walk_fishing_guild_dwarf_gate", (2611, 3392, 0), (2567, 3455, 0), "Fishing Guild <-> Dwarf Cannon South Gate"),
        ("walk_fishing_guild_ardougne", (2611, 3392, 0), (2662, 3305, 0), "Fishing Guild <-> Ardougne"),
        ("walk_ardougne_monastery", (2662, 3305, 0), (2606, 3222, 0), "Ardougne <-> Ardougne Monastery"),
        ("walk_monastery_khazard_tree", (2606, 3222, 0), (2555, 3259, 0), "Ardougne Monastery <-> Battlefield Spirit Tree"),
        ("walk_monastery_djp", (2606, 3222, 0), (2658, 3230, 0), "Ardougne Monastery <-> Fairy Ring DJP"),
        ("walk_monastery_port_khazard", (2606, 3222, 0), (2674, 3144, 0), "Ardougne Monastery <-> Port Khazard"),
        ("walk_barbarian_outpost_lighthouse", (2520, 3571, 0), (2514, 3614, 0), "Barbarian Outpost <-> Lighthouse Stepping Stones"),
        ("walk_stronghold_tree_hangar", (2461, 3444, 0), (2482, 3486, 0), "Gnome Stronghold Spirit Tree <-> Daero Hangar"),
    ]
    for eid, src, dst, label in road_links:
        _add_walk_link(edges, eid, src, dst, name=label, bidirectional=True)

    return edges


def _parse_tile_field(raw: str) -> Tile | None:
    parts = [p.strip() for p in re.split(r"[\s,]+", raw.strip()) if p.strip()]
    if len(parts) < 2:
        return None
    try:
        x = int(parts[0])
        y = int(parts[1])
        plane = int(parts[2]) if len(parts) >= 3 else 0
        return (x, y, plane)
    except ValueError:
        return None


def _classify_tsv_kind(action: str, obj_name: str, display_info: str, src: Tile | None) -> str:
    text = f"{action} {obj_name} {display_info}".casefold()
    if src is None or "teleport" in text:
        return "TELEPORT"
    if "fairy ring" in text:
        return "FAIRY_RING"
    if "spirit tree" in text:
        return "SPIRIT_TREE"
    if any(k in text for k in ("charter", "boat", "ship", "barge", "glider", "canoe", "ferry")):
        return "CHARTER_BOAT"
    if any(k in text for k in ("shortcut", "agility", "squeeze", "jump", "crawl", "stepping", "grapple", "log balance", "tunnel", "crevice")):
        return "SHORTCUT"
    if any(k in text for k in ("climb", "stairs", "ladder", "trapdoor", "staircase")):
        return "STAIRS"
    if "warning" in text or "shantay" in text:
        return "WARNING_MODAL_GATE"
    if any(k in text for k in ("door", "gate", "stile", "portal")):
        return "DOOR"
    return "SHORTCUT"


def _parse_skills_field(raw: str) -> dict[str, int]:
    skills: dict[str, int] = {}
    for chunk in re.split(r"[;,]", raw or ""):
        chunk = chunk.strip()
        if not chunk:
            continue
        m = re.match(r"^(\d+)\s+([A-Za-z]+)$", chunk)
        if m:
            skills[m.group(2).casefold()] = int(m.group(1))
            continue
        m2 = re.match(r"^([A-Za-z]+)\s*[:=]?\s*(\d+)$", chunk)
        if m2:
            skills[m2.group(1).casefold()] = int(m2.group(2))
    return skills


def _parse_list_field(raw: str) -> list[str]:
    out: list[str] = []
    for chunk in re.split(r"[;,]", raw or ""):
        cleaned = re.sub(r"[^a-z0-9]+", "_", chunk.strip().casefold()).strip("_")
        if cleaned:
            out.append(cleaned)
    return out


def import_runelite_transports_tsv(tsv_path: str | Path) -> list[TransitionContract]:
    """Parse a RuneLite Shortest Path `transports.tsv` file into TransitionContracts."""
    path = Path(tsv_path)
    if not path.is_file():
        return []

    imported: list[TransitionContract] = []
    seen_ids: set[str] = set()
    with path.open("r", encoding="utf-8") as fh:
        lines = [line for line in fh if line.strip() and not line.lstrip().startswith("#")]
    if not lines:
        return []

    reader = csv.DictReader(lines, delimiter="\t")
    for idx, row in enumerate(reader, start=1):
        origin_raw = (row.get("Origin") or "").strip()
        dest_raw = (row.get("Destination") or "").strip()
        dst = _parse_tile_field(dest_raw)
        if dst is None:
            continue
        src = _parse_tile_field(origin_raw) if origin_raw else None

        action_str = (row.get("Action") or row.get("action") or "").strip()
        obj_name = (row.get("Object name") or row.get("Name") or "").strip()
        display_info = (row.get("Display info") or "").strip()
        if not obj_name and action_str:
            parts = action_str.split(" ", 1)
            action = parts[0]
            obj_name = parts[1] if len(parts) > 1 else display_info or "Transport"
        else:
            action = action_str or "Use"

        kind = _classify_tsv_kind(action, obj_name, display_info, src)
        from_anywhere = src is None
        try:
            duration = max(1, int(row.get("Duration") or 4))
        except ValueError:
            duration = 4

        reqs: dict[str, Any] = {}
        skills = _parse_skills_field(row.get("Skill levels") or "")
        if skills:
            reqs["skills"] = skills
        quests = _parse_list_field(row.get("Quests") or "")
        if quests:
            reqs["quests"] = quests
        items = _parse_list_field(row.get("Items") or "")
        if items:
            reqs["items"] = items

        # Dungeon destinations (y >= 6400) automatically require pre-edge staging (danger_tier >= 1)
        danger_tier = 1 if (dst[1] >= 6400 and src is not None and src[1] < 6400) else 0
        staging = src if danger_tier >= 1 else None

        slug = re.sub(r"[^a-z0-9]+", "_", f"{kind}_{obj_name}_{dst[0]}_{dst[1]}_{idx}".casefold()).strip("_")
        edge_id = f"tsv_{slug}"
        if edge_id in seen_ids:
            continue
        seen_ids.add(edge_id)

        imported.append(
            TransitionContract(
                edge_id=edge_id,
                kind=kind,
                src_tile=src,
                dst_tile=dst,
                danger_tier=danger_tier,
                pre_edge_staging_tile=staging,
                requirements=reqs,
                interaction={
                    "target_name": obj_name or "Transport",
                    "target_type": "object" if src is not None else "item",
                    "action": action,
                    "expected_modal": None,
                    "postcondition": {"dst_tile": list(dst), "radius": 3},
                },
                cost_ticks=duration,
                name=display_info or f"{action} {obj_name}".strip(),
                from_anywhere=from_anywhere,
                notes=f"Imported from {path.name}",
            )
        )
    return imported


def build_world_graph(
    *,
    transports_tsv: str | Path | None = None,
    extra_edges: Iterable[TransitionContract] = (),
) -> WorldGraph:
    """Deterministically build the complete offline WorldGraph."""
    curated = _curated_edges()
    by_id: dict[str, TransitionContract] = {e.edge_id: e for e in curated}

    tsv_count = 0
    if transports_tsv is not None:
        for edge in import_runelite_transports_tsv(transports_tsv):
            if edge.edge_id not in by_id:
                by_id[edge.edge_id] = edge
                tsv_count += 1

    for edge in extra_edges:
        by_id[edge.edge_id] = edge

    return WorldGraph(
        edges=sorted(by_id.values(), key=lambda e: e.edge_id),
        landmarks=LANDMARKS,
        wall_barriers=_curated_wall_barriers(),
        schema_version="1.0",
        metadata={
            "builder": "tools/build_world_graph.py",
            "curated_edge_count": len(curated),
            "imported_tsv_edge_count": tsv_count,
            "total_edge_count": len(by_id),
            "fairy_ring_count": len(FAIRY_RINGS),
            "spirit_tree_count": len(SPIRIT_TREES),
        },
    )


def write_world_graph(
    output_path: str | Path = DEFAULT_WORLD_GRAPH_PATH,
    *,
    transports_tsv: str | Path | None = None,
) -> WorldGraph:
    wg = build_world_graph(transports_tsv=transports_tsv)
    out = Path(output_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    rendered = json.dumps(wg.to_dict(), indent=2, sort_keys=True, ensure_ascii=True) + "\n"
    out.write_text(rendered, encoding="utf-8")
    return wg


def _cli(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build offline data/world_graph.json")
    parser.add_argument("--output", type=Path, default=DEFAULT_WORLD_GRAPH_PATH)
    parser.add_argument(
        "--transports-tsv",
        type=Path,
        default=None,
        help="Optional path to RuneLite Shortest Path transports.tsv",
    )
    args = parser.parse_args(argv)
    wg = write_world_graph(args.output, transports_tsv=args.transports_tsv)
    print(
        json.dumps(
            {
                "output": str(args.output),
                "edges": len(wg.edges),
                "landmarks": len(wg.landmarks),
                "wall_barriers": len(wg.wall_barriers),
            },
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(_cli())
