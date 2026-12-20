#!/usr/bin/env python3
"""Offline builder for `data/quest_dag.json` (Phase 4 Declarative Quest & Diary DAG).

Supports:
- Emitting the full Strategy C curated multi-stage quest & diary DAG.
- Optionally importing/merging open-source RuneLite Quest Helper metadata from
  either structured JSON files or RuneLite Quest Helper Java source trees.
- Validating all DAG schema invariants before writing deterministically.

Python 3.12+ stdlib only.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import re
import sys
from typing import Any, Mapping, Sequence

TOOLS_DIR = Path(__file__).resolve().parent
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

from quest_dag import (  # noqa: E402
    DEFAULT_DAG_PATH,
    SCHEMA_VERSION,
    QuestDAG,
    QuestEntry,
)


def _contract(
    danger_tier: int,
    *,
    overhead_prayer: str | None = None,
    min_food_count: int = 0,
    min_prayer_doses: int = 0,
    escape_tab_required: bool = False,
    antipoison_required: bool = False,
    required_gear: Sequence[str] = (),
    notes: str = "",
) -> dict[str, Any]:
    return {
        "danger_tier": danger_tier,
        "requires_pre_edge_admission": danger_tier >= 1,
        "overhead_prayer": overhead_prayer,
        "min_food_count": min_food_count,
        "min_prayer_doses": min_prayer_doses,
        "escape_tab_required": escape_tab_required or danger_tier >= 2,
        "antipoison_required": antipoison_required,
        "required_gear": list(required_gear),
        "notes": notes,
    }


def _stage(
    stage_id: str,
    var_range: tuple[int, int],
    *,
    evidence_rules: Mapping[str, Any] | None = None,
    required_items: Sequence[str] = (),
    target_tile: tuple[int, int, int] | None = None,
    target_npc_or_object: str | None = None,
    dialogue_options: Sequence[str] = (),
    puzzle_solver: str | None = None,
    next_stage_id: str | None = None,
    description: str = "",
) -> dict[str, Any]:
    return {
        "stage_id": stage_id,
        "var_range": [var_range[0], var_range[1]],
        "evidence_rules": dict(evidence_rules or {}),
        "required_items": list(required_items),
        "target_tile": (
            None
            if target_tile is None
            else {"x": target_tile[0], "y": target_tile[1], "plane": target_tile[2]}
        ),
        "target_npc_or_object": target_npc_or_object,
        "dialogue_options": list(dialogue_options),
        "puzzle_solver": puzzle_solver,
        "next_stage_id": next_stage_id,
        "description": description,
    }


def build_seed_entries() -> list[dict[str, Any]]:
    """Return rich declarative Strategy C quest and achievement diary entries."""
    return [
        # ------------------------------------------------------------------
        # Foundational Strategy C prereqs (connected DAG backbone)
        # ------------------------------------------------------------------
        {
            "id": "the_grand_tree",
            "name": "The Grand Tree",
            "kind": "quest",
            "var_type": "varp",
            "var_id": 150,
            "complete_value": 160,
            "prereq_quests": [],
            "prereq_skills": {"agility": 25},
            "encounter_contract": _contract(
                2,
                overhead_prayer="Protect from Melee",
                min_food_count=8,
                min_prayer_doses=4,
                notes="Black Demon (lvl 172) safespot/Protect Melee under Grand Tree.",
            ),
            "stages": [
                _stage(
                    "start_king_narnode",
                    (0, 0),
                    evidence_rules={"quest_state_is": "NOT_STARTED"},
                    target_tile=(2465, 3496, 0),
                    target_npc_or_object="King Narnode Shareen",
                    dialogue_options=("You seem worried, what's up?", "I'd be happy to help!"),
                    next_stage_id="investigate_glough",
                    description="Start The Grand Tree with King Narnode Shareen.",
                ),
                _stage(
                    "investigate_glough",
                    (10, 140),
                    target_tile=(2476, 3463, 1),
                    target_npc_or_object="Glough",
                    next_stage_id="defeat_black_demon",
                    description="Investigate Hazelmere, Karamja Shipyard, and Glough's home.",
                ),
                _stage(
                    "defeat_black_demon",
                    (150, 155),
                    target_tile=(2480, 9865, 0),
                    target_npc_or_object="Black demon",
                    next_stage_id="COMPLETE",
                    description="Defeat the Black Demon beneath the Grand Tree and obtain the Daconia rock.",
                ),
            ],
        },
        {
            "id": "lost_city",
            "name": "Lost City",
            "kind": "quest",
            "var_type": "varp",
            "var_id": 147,
            "complete_value": 6,
            "prereq_quests": [],
            "prereq_skills": {"crafting": 31, "woodcutting": 36},
            "encounter_contract": _contract(
                2,
                overhead_prayer="Protect from Melee",
                min_food_count=6,
                min_prayer_doses=4,
                notes="Entrana weapon ban: craft Dramen staff on Entrana before Tree Spirit.",
            ),
            "stages": [
                _stage(
                    "start_warrior",
                    (0, 0),
                    evidence_rules={"quest_state_is": "NOT_STARTED"},
                    target_tile=(3150, 3217, 0),
                    target_npc_or_object="Warrior",
                    dialogue_options=("What are you camped out here for?", "Who's Zanaris?"),
                    next_stage_id="find_shamus",
                    description="Talk to the Warrior in Lumbridge Swamp.",
                ),
                _stage(
                    "find_shamus",
                    (1, 2),
                    required_items=("Bronze axe",),
                    target_tile=(3138, 3212, 0),
                    target_npc_or_object="Tree",
                    next_stage_id="entrana_tree_spirit",
                    description="Chop the leprechaun tree and talk to Shamus.",
                ),
                _stage(
                    "entrana_tree_spirit",
                    (3, 4),
                    required_items=("Knife",),
                    target_tile=(2861, 9735, 0),
                    target_npc_or_object="Dramen tree",
                    next_stage_id="enter_zanaris",
                    description="Travel to Entrana, defeat Tree Spirit, cut Dramen branch and fletch Dramen staff.",
                ),
                _stage(
                    "enter_zanaris",
                    (5, 5),
                    required_items=("Dramen staff",),
                    target_tile=(3202, 3169, 0),
                    target_npc_or_object="Door",
                    next_stage_id="COMPLETE",
                    description="Equip Dramen staff and open Lumbridge Swamp shed door to enter Zanaris.",
                ),
            ],
        },
        {
            "id": "fairytale_i_growing_pains",
            "name": "Fairytale I - Growing Pains",
            "kind": "quest",
            "var_type": "varbit",
            "var_id": 1803,
            "complete_value": 90,
            "prereq_quests": ["lost_city", "nature_spirit"],
            "prereq_skills": {},
            "encounter_contract": _contract(
                2,
                overhead_prayer="Protect from Melee",
                min_food_count=8,
                min_prayer_doses=4,
                notes="Tanglefoot fight using Magic secateurs.",
            ),
            "stages": [
                _stage(
                    "start_martin",
                    (0, 0),
                    evidence_rules={"quest_state_is": "NOT_STARTED"},
                    target_tile=(3078, 3256, 0),
                    target_npc_or_object="Martin the Master Gardener",
                    next_stage_id="zanaris_fairy_godfather",
                    description="Speak to Martin the Master Gardener in Draynor Market.",
                ),
                _stage(
                    "zanaris_fairy_godfather",
                    (10, 60),
                    required_items=("Dramen staff",),
                    target_tile=(2447, 4431, 0),
                    target_npc_or_object="Fairy Godfather",
                    next_stage_id="defeat_tanglefoot",
                    description="Investigate Zanaris, Fairy Nuff, and gather Nature Spirit's 3 random items.",
                ),
                _stage(
                    "defeat_tanglefoot",
                    (70, 85),
                    required_items=("Magic secateurs",),
                    target_tile=(2400, 4440, 0),
                    target_npc_or_object="Tanglefoot",
                    next_stage_id="COMPLETE",
                    description="Defeat Tanglefoot with Magic secateurs and report to Fairy Godfather.",
                ),
            ],
        },
        {
            "id": "priest_in_peril",
            "name": "Priest in Peril",
            "kind": "quest",
            "var_type": "varp",
            "var_id": 302,
            "complete_value": 61,
            "prereq_quests": [],
            "prereq_skills": {},
            "encounter_contract": _contract(1, min_food_count=4, notes="Temple Guardian (lvl 30)."),
            "stages": [
                _stage(
                    "start_king_roald",
                    (0, 0),
                    evidence_rules={"quest_state_is": "NOT_STARTED"},
                    target_tile=(3222, 3473, 0),
                    target_npc_or_object="King Roald",
                    next_stage_id="clear_temple",
                    description="Speak to King Roald in Varrock Palace.",
                ),
                _stage(
                    "clear_temple",
                    (1, 60),
                    required_items=("Bucket", "Rune essence"),
                    target_tile=(3408, 3488, 0),
                    target_npc_or_object="Drezel",
                    next_stage_id="COMPLETE",
                    description="Bless the River Salve and deliver 50 unnoted essence to Drezel.",
                ),
            ],
        },
        {
            "id": "the_lost_tribe",
            "name": "The Lost Tribe",
            "kind": "quest",
            "var_type": "varbit",
            "var_id": 532,
            "complete_value": 11,
            "prereq_quests": [],
            "prereq_skills": {"agility": 13, "thieving": 13, "mining": 17},
            "encounter_contract": _contract(0, notes="Non-combat quest in Lumbridge & Dorgesh-Kaan mines."),
            "stages": [
                _stage(
                    "start_sigmund",
                    (0, 0),
                    evidence_rules={"quest_state_is": "NOT_STARTED"},
                    target_tile=(3210, 3220, 1),
                    target_npc_or_object="Sigmund",
                    next_stage_id="peace_treaty",
                    description="Investigate the Lumbridge cellar hole for Sigmund and Duke Horacio.",
                ),
                _stage(
                    "peace_treaty",
                    (1, 10),
                    required_items=("Pickaxe", "Light source"),
                    target_tile=(3316, 9613, 0),
                    target_npc_or_object="Mistag",
                    next_stage_id="COMPLETE",
                    description="Locate the Dorgeshuun mines, meet Mistag, and broker peace with Duke Horacio.",
                ),
            ],
        },
        {
            "id": "the_dig_site",
            "name": "The Dig Site",
            "kind": "quest",
            "var_type": "varp",
            "var_id": 131,
            "complete_value": 9,
            "prereq_quests": [],
            "prereq_skills": {"agility": 10, "herblore": 10, "thieving": 25},
            "encounter_contract": _contract(0, notes="Exam Centre & Digsite excavations."),
            "stages": [
                _stage(
                    "start_examiner",
                    (0, 0),
                    evidence_rules={"quest_state_is": "NOT_STARTED"},
                    target_tile=(3362, 3341, 0),
                    target_npc_or_object="Examiner",
                    next_stage_id="complete_exams_and_altar",
                    description="Begin Earth Sciences exams at the Digsite Exam Centre.",
                ),
                _stage(
                    "complete_exams_and_altar",
                    (1, 8),
                    required_items=("Trowel", "Specimen brush", "Rope"),
                    target_tile=(3370, 3426, 0),
                    target_npc_or_object="Archaeological expert",
                    next_stage_id="COMPLETE",
                    description="Pass all 3 exams, create explosive compound, and uncover the Zaros altar.",
                ),
            ],
        },
        {
            "id": "the_golem",
            "name": "The Golem",
            "kind": "quest",
            "var_type": "varbit",
            "var_id": 346,
            "complete_value": 10,
            "prereq_quests": [],
            "prereq_skills": {"crafting": 20, "thieving": 25},
            "encounter_contract": _contract(0, notes="Desert heatwaterskins for Uzer ruins."),
            "stages": [
                _stage(
                    "start_damaged_golem",
                    (0, 0),
                    evidence_rules={"quest_state_is": "NOT_STARTED"},
                    required_items=("Soft clay",),
                    target_tile=(3485, 3088, 0),
                    target_npc_or_object="Clay golem",
                    next_stage_id="program_golem",
                    description="Repair the clay golem in the Ruins of Uzer.",
                ),
                _stage(
                    "program_golem",
                    (1, 9),
                    required_items=("Chisel", "Papyrus", "Phoenix feather"),
                    target_tile=(3485, 3088, 0),
                    target_npc_or_object="Clay golem",
                    next_stage_id="COMPLETE",
                    description="Retrieve statuette from Varrock Museum, open portal, and program the golem.",
                ),
            ],
        },
        {
            "id": "ernest_the_chicken",
            "name": "Ernest the Chicken",
            "kind": "quest",
            "var_type": "varp",
            "var_id": 32,
            "complete_value": 3,
            "prereq_quests": [],
            "prereq_skills": {},
            "encounter_contract": _contract(0, notes="Draynor Manor basement lever puzzle."),
            "stages": [
                _stage(
                    "start_veronica",
                    (0, 0),
                    evidence_rules={"quest_state_is": "NOT_STARTED"},
                    target_tile=(3110, 3330, 0),
                    target_npc_or_object="Veronica",
                    next_stage_id="gather_machine_parts",
                    description="Speak to Veronica outside Draynor Manor.",
                ),
                _stage(
                    "gather_machine_parts",
                    (1, 2),
                    target_tile=(3111, 3366, 2),
                    target_npc_or_object="Professor Oddenstein",
                    next_stage_id="COMPLETE",
                    description="Collect pressure gauge, rubber tube, and oil can for Professor Oddenstein.",
                ),
            ],
        },
        # ------------------------------------------------------------------
        # 1. Monkey Madness I (varp 365 — real live conflict bug protected!)
        # ------------------------------------------------------------------
        {
            "id": "monkey_madness_i",
            "name": "Monkey Madness I",
            "kind": "quest",
            "var_type": "varp",
            "var_id": 365,
            "complete_value": 9,
            "prereq_quests": ["the_grand_tree", "tree_gnome_village"],
            "prereq_skills": {"prayer": 43},
            "encounter_contract": _contract(
                3,
                overhead_prayer="Protect from Melee",
                min_food_count=10,
                min_prayer_doses=12,
                escape_tab_required=True,
                antipoison_required=True,
                required_gear=("Monk's robes", "Amulet of glory(6)"),
                notes="Ape Atoll hostile island (poison spiders, monkey archers, Jungle Demon lvl 195). Requires pre-edge admission.",
            ),
            "in_progress_evidence": {
                "inventory_any": [
                    "Monkey talisman",
                    "10th squad sigil",
                    "M'speak amulet",
                    "Monkey greegree",
                    "Gnome royal seal",
                    "Narnode's orders",
                ],
                "zone_bounds": [
                    {"name": "Ape Atoll Surface", "min_x": 2680, "max_x": 2825, "min_y": 2680, "max_y": 2825},
                    {"name": "Crash Island", "min_x": 2880, "max_x": 2950, "min_y": 2685, "max_y": 2750},
                    {"name": "Ape Atoll Dungeon", "min_x": 2680, "max_x": 2825, "min_y": 9080, "max_y": 9160},
                ],
                "dialogue_keywords": ["10th squad", "ape atoll", "awowogei", "waydar", "daero"],
            },
            "stages": [
                _stage(
                    "start_narnode",
                    (0, 0),
                    evidence_rules={"quest_state_is": "NOT_STARTED"},
                    target_tile=(2465, 3496, 0),
                    target_npc_or_object="King Narnode Shareen",
                    dialogue_options=("Yes, I'll help.",),
                    next_stage_id="meet_daero_and_glider_puzzle",
                    description="Start Monkey Madness I with King Narnode Shareen.",
                ),
                _stage(
                    "meet_daero_and_glider_puzzle",
                    (1, 2),
                    target_tile=(2482, 3488, 1),
                    target_npc_or_object="Daero",
                    puzzle_solver="sliding_puzzle",
                    next_stage_id="crash_island_to_ape_atoll",
                    description="Meet Daero in the Grand Tree, solve the hangar 5x5 slider puzzle, and fly with Waydar to Crash Island.",
                ),
                _stage(
                    "crash_island_to_ape_atoll",
                    (3, 3),
                    evidence_rules={
                        "zone_bounds": [
                            {"name": "Crash Island", "min_x": 2880, "max_x": 2950, "min_y": 2685, "max_y": 2750},
                        ]
                    },
                    required_items=("Superantipoison(4)", "Prayer potion(4)", "Teleport to house"),
                    target_tile=(2893, 2725, 0),
                    target_npc_or_object="Lumdo",
                    next_stage_id="infiltrate_ape_atoll",
                    description="Sail from Crash Island with Lumdo to Ape Atoll and locate Garkor.",
                ),
                _stage(
                    "infiltrate_ape_atoll",
                    (3, 4),
                    required_items=("Superantipoison(4)", "Prayer potion(4)", "Gold bar", "Ball of wool"),
                    target_tile=(2802, 2762, 0),
                    target_npc_or_object="Garkor",
                    next_stage_id="craft_greegree_and_sigil",
                    description="Escape prison, craft M'speak amulet in Ape Atoll dungeon, and obtain Monkey talisman.",
                ),
                _stage(
                    "craft_greegree_and_sigil",
                    (5, 6),
                    evidence_rules={
                        "inventory_any": ["Monkey talisman", "M'speak amulet", "Monkey greegree"]
                    },
                    required_items=("Monkey talisman", "M'speak amulet"),
                    target_tile=(2795, 2790, 0),
                    target_npc_or_object="Zooknock",
                    next_stage_id="defeat_jungle_demon",
                    description="Have Zooknock enchant the Monkey greegree, meet Awowogei, and collect the 10th squad sigil from Garkor.",
                ),
                _stage(
                    "defeat_jungle_demon",
                    (7, 7),
                    evidence_rules={"inventory_has": ["10th squad sigil"]},
                    required_items=("10th squad sigil", "Prayer potion(4)", "Cooked karambwan", "Teleport to house"),
                    target_tile=(2715, 9160, 1),
                    target_npc_or_object="Jungle Demon",
                    next_stage_id="report_narnode_complete",
                    description="Equip 10th squad sigil, pray Protect from Magic, and finish the Jungle Demon.",
                ),
                _stage(
                    "report_narnode_complete",
                    (8, 8),
                    target_tile=(2465, 3496, 0),
                    target_npc_or_object="King Narnode Shareen",
                    next_stage_id="COMPLETE",
                    description="Return to King Narnode Shareen to finish Monkey Madness I.",
                ),
            ],
        },
        # ------------------------------------------------------------------
        # 2. Horror from the Deep (varbit 34)
        # ------------------------------------------------------------------
        {
            "id": "horror_from_the_deep",
            "name": "Horror from the Deep",
            "kind": "quest",
            "var_type": "varbit",
            "var_id": 34,
            "complete_value": 10,
            "prereq_quests": [],
            "prereq_skills": {"agility": 35},
            "encounter_contract": _contract(
                3,
                overhead_prayer="Protect from Missiles",
                min_food_count=12,
                min_prayer_doses=8,
                escape_tab_required=True,
                required_gear=("Monk's robes", "Air staff"),
                notes="Dagannoth Mother swaps elemental/melee/ranged weaknesses by NPC ID.",
            ),
            "in_progress_evidence": {
                "inventory_any": ["Lighthouse key", "Rusty casket", "Journal"],
                "zone_bounds": [
                    {"name": "Lighthouse Basement", "min_x": 2500, "max_x": 2545, "min_y": 4620, "max_y": 4670},
                ],
            },
            "stages": [
                _stage(
                    "start_larrissa",
                    (0, 0),
                    evidence_rules={"quest_state_is": "NOT_STARTED"},
                    target_tile=(2507, 3634, 0),
                    target_npc_or_object="Larrissa",
                    next_stage_id="fetch_lighthouse_key",
                    description="Speak to Larrissa outside the Fremennik Lighthouse.",
                ),
                _stage(
                    "fetch_lighthouse_key",
                    (1, 2),
                    target_tile=(2547, 3553, 0),
                    target_npc_or_object="Gunnjorn",
                    next_stage_id="repair_bridge_and_open_lighthouse",
                    description="Collect the Lighthouse key from Gunnjorn at Barbarian Agility Outpost.",
                ),
                _stage(
                    "repair_bridge_and_open_lighthouse",
                    (3, 4),
                    required_items=("Plank", "Steel nails", "Hammer", "Lighthouse key", "Swamp tar", "Tinderbox", "Molten glass"),
                    target_tile=(2509, 3636, 0),
                    target_npc_or_object="Lighthouse door",
                    next_stage_id="unlock_strange_wall",
                    description="Repair the bridge, light the lighthouse mechanism, and descend to Jossik.",
                ),
                _stage(
                    "unlock_strange_wall",
                    (5, 6),
                    required_items=("Air rune", "Water rune", "Earth rune", "Fire rune", "Bronze arrow", "Iron sword"),
                    target_tile=(2516, 4627, 0),
                    target_npc_or_object="Strange wall",
                    next_stage_id="defeat_dagannoth_mother",
                    description="Insert the 6 symbolic items into the Strange wall to enter the cavern.",
                ),
                _stage(
                    "defeat_dagannoth_mother",
                    (7, 8),
                    required_items=("Prayer potion(4)", "Cooked karambwan", "Teleport to house"),
                    target_tile=(2518, 4645, 0),
                    target_npc_or_object="Dagannoth mother",
                    next_stage_id="return_casket_to_jossik",
                    description="Defeat Dagannoth & multi-phase Dagannoth Mother, then loot Rusty casket.",
                ),
                _stage(
                    "return_casket_to_jossik",
                    (9, 9),
                    required_items=("Rusty casket",),
                    target_tile=(2509, 3639, 1),
                    target_npc_or_object="Jossik",
                    next_stage_id="COMPLETE",
                    description="Hand Rusty casket to Jossik and claim God Book + Ranged XP.",
                ),
            ],
        },
        # ------------------------------------------------------------------
        # 3. Shadow of the Storm (varbit 1372)
        # ------------------------------------------------------------------
        {
            "id": "shadow_of_the_storm",
            "name": "Shadow of the Storm",
            "kind": "quest",
            "var_type": "varbit",
            "var_id": 1372,
            "complete_value": 125,
            "prereq_quests": ["the_golem", "demon_slayer"],
            "prereq_skills": {"crafting": 30},
            "encounter_contract": _contract(
                2,
                overhead_prayer="Protect from Melee",
                min_food_count=8,
                min_prayer_doses=4,
                escape_tab_required=True,
                required_gear=("Darklight",),
                notes="Agrith-Naar (lvl 100); final blow must use Darklight. Reward: 10k XP lamp -> Ranged.",
            ),
            "in_progress_evidence": {
                "inventory_any": ["Darklight", "Silverlight (dyed)", "Demonic sigil"],
            },
            "stages": [
                _stage(
                    "start_father_reen",
                    (0, 0),
                    evidence_rules={"quest_state_is": "NOT_STARTED"},
                    required_items=("Silverlight",),
                    target_tile=(3270, 3159, 0),
                    target_npc_or_object="Father Reen",
                    next_stage_id="dye_silverlight_and_join_cult",
                    description="Meet Father Reen outside Al Kharid bank.",
                ),
                _stage(
                    "dye_silverlight_and_join_cult",
                    (10, 80),
                    required_items=("Silverlight", "Black mushroom ink"),
                    target_tile=(3485, 3090, 0),
                    target_npc_or_object="Evil Dave",
                    next_stage_id="defeat_agrith_naar",
                    description="Wear 3 black clothing pieces, dye Silverlight black, infiltrate Denath's cult, and summon Agrith-Naar.",
                ),
                _stage(
                    "defeat_agrith_naar",
                    (90, 120),
                    required_items=("Darklight", "Prayer potion(4)", "Monkfish"),
                    target_tile=(2720, 4908, 0),
                    target_npc_or_object="Agrith-Naar",
                    next_stage_id="COMPLETE",
                    description="Defeat Agrith-Naar using Darklight for the final blow and claim 10,000 XP lamp (put on Ranged).",
                ),
            ],
        },
        # ------------------------------------------------------------------
        # 4. Eagles' Peak (varbit 2780)
        # ------------------------------------------------------------------
        {
            "id": "eagles_peak",
            "name": "Eagles' Peak",
            "kind": "quest",
            "var_type": "varbit",
            "var_id": 2780,
            "complete_value": 40,
            "prereq_quests": [],
            "prereq_skills": {"hunter": 27},
            "encounter_contract": _contract(0, notes="Non-combat Hunter quest unlocking Box Traps & Eagle transport."),
            "in_progress_evidence": {
                "inventory_any": ["Metal feather", "Bronze feather", "Silver feather", "Gold feather", "Ferret"],
            },
            "stages": [
                _stage(
                    "start_charlie",
                    (0, 0),
                    evidence_rules={"quest_state_is": "NOT_STARTED"},
                    target_tile=(2606, 3264, 0),
                    target_npc_or_object="Charlie",
                    next_stage_id="find_nickolaus",
                    description="Talk to Charlie at Ardougne Zoo.",
                ),
                _stage(
                    "find_nickolaus",
                    (5, 15),
                    required_items=("Yellow dye", "Tar", "Coins"),
                    target_tile=(2325, 3495, 0),
                    target_npc_or_object="Nickolaus",
                    next_stage_id="collect_three_feathers",
                    description="Track footprints at Eagles' Peak and meet Nickolaus inside the cave.",
                ),
                _stage(
                    "collect_three_feathers",
                    (20, 30),
                    required_items=("Box trap",),
                    target_tile=(2004, 4960, 3),
                    target_npc_or_object="Pedestal",
                    next_stage_id="deliver_ferret_to_charlie",
                    description="Solve the bronze, silver (kebbit), and gold feather puzzles inside Eagles' Peak dungeon.",
                ),
                _stage(
                    "deliver_ferret_to_charlie",
                    (35, 39),
                    required_items=("Ferret",),
                    target_tile=(2606, 3264, 0),
                    target_npc_or_object="Charlie",
                    next_stage_id="COMPLETE",
                    description="Catch a Ferret and return to Charlie to unlock Box Traps.",
                ),
            ],
        },
        # ------------------------------------------------------------------
        # 5. Dwarf Cannon (varp 0 — fences + Dwarf remains reconciliation!)
        # ------------------------------------------------------------------
        {
            "id": "dwarf_cannon",
            "name": "Dwarf Cannon",
            "kind": "quest",
            "var_type": "varp",
            "var_id": 0,
            "complete_value": 11,
            "prereq_quests": [],
            "prereq_skills": {},
            "encounter_contract": _contract(
                0,
                min_food_count=2,
                notes="Low-level goblins in Fishing Guild cave; report Dwarf remains to Captain Lawgof before crate search.",
            ),
            "in_progress_evidence": {
                "inventory_any": ["Dwarf remains", "Toolkit", "Ammo mould", "Instruction manual"],
                "dialogue_keywords": ["captain lawgof", "lollk", "broken railing", "dwarf remains"],
            },
            "stages": [
                _stage(
                    "start_captain_lawgof",
                    (0, 0),
                    evidence_rules={"quest_state_is": "NOT_STARTED"},
                    target_tile=(2567, 3459, 0),
                    target_npc_or_object="Captain Lawgof",
                    dialogue_options=("Sure, I'd be honoured to join.",),
                    next_stage_id="repair_railings",
                    description="Talk to Captain Lawgof at the Dwarf camp south of Coal Trucks.",
                ),
                _stage(
                    "repair_railings",
                    (1, 1),
                    required_items=("Hammer", "Railing"),
                    target_tile=(2565, 3456, 0),
                    target_npc_or_object="Broken railing",
                    next_stage_id="report_railings_done",
                    description="Inspect and repair all 6 broken railings around the camp perimeter.",
                ),
                _stage(
                    "report_railings_done",
                    (2, 2),
                    evidence_rules={"inventory_missing": ["Dwarf remains"]},
                    target_tile=(2567, 3459, 0),
                    target_npc_or_object="Captain Lawgof",
                    next_stage_id="check_watchtower",
                    description="Report repaired fences to Captain Lawgof to receive watchtower assignment.",
                ),
                _stage(
                    "check_watchtower",
                    (3, 3),
                    evidence_rules={"inventory_missing": ["Dwarf remains"]},
                    target_tile=(2570, 3443, 2),
                    target_npc_or_object="Dwarf remains",
                    next_stage_id="return_dwarf_remains",
                    description="Climb the southern watchtower to the top floor and pick up the Dwarf remains.",
                ),
                _stage(
                    "return_dwarf_remains",
                    (2, 4),
                    evidence_rules={"inventory_has": ["Dwarf remains"]},
                    required_items=("Dwarf remains",),
                    target_tile=(2567, 3459, 0),
                    target_npc_or_object="Captain Lawgof",
                    next_stage_id="search_goblin_cave_crate",
                    description="Report to Captain Lawgof with the Dwarf remains BEFORE searching the goblin cave crate.",
                ),
                _stage(
                    "search_goblin_cave_crate",
                    (4, 5),
                    evidence_rules={"inventory_missing": ["Dwarf remains"]},
                    target_tile=(2571, 9850, 0),
                    target_npc_or_object="Crate",
                    next_stage_id="report_lollk_rescued",
                    description="Enter the goblin cave east of the Fishing Guild and search the crate containing Lollk.",
                ),
                _stage(
                    "report_lollk_rescued",
                    (6, 6),
                    target_tile=(2567, 3459, 0),
                    target_npc_or_object="Captain Lawgof",
                    next_stage_id="repair_multicannon",
                    description="Return to Captain Lawgof and receive the Dwarf Toolkit.",
                ),
                _stage(
                    "repair_multicannon",
                    (7, 7),
                    required_items=("Toolkit",),
                    target_tile=(2563, 3462, 0),
                    target_npc_or_object="Broken multicannon",
                    next_stage_id="report_cannon_repaired",
                    description="Repair the broken multicannon using the Toolkit (pliers, spring, safety switch).",
                ),
                _stage(
                    "report_cannon_repaired",
                    (8, 8),
                    target_tile=(2567, 3459, 0),
                    target_npc_or_object="Captain Lawgof",
                    next_stage_id="visit_nulodion",
                    description="Tell Captain Lawgof the cannon is fixed; he sends you to Nulodion.",
                ),
                _stage(
                    "visit_nulodion",
                    (9, 10),
                    evidence_rules={"inventory_missing": ["Ammo mould"]},
                    target_tile=(3012, 3453, 0),
                    target_npc_or_object="Nulodion",
                    next_stage_id="deliver_mould_to_lawgof",
                    description="Visit Nulodion at Ice Mountain Dwarven camp to get Ammo mould & Instruction manual.",
                ),
                _stage(
                    "deliver_mould_to_lawgof",
                    (10, 10),
                    evidence_rules={"inventory_has": ["Ammo mould", "Instruction manual"]},
                    required_items=("Ammo mould", "Instruction manual"),
                    target_tile=(2567, 3459, 0),
                    target_npc_or_object="Captain Lawgof",
                    next_stage_id="COMPLETE",
                    description="Return Ammo mould and Instruction manual to Captain Lawgof to unlock Dwarf Multicannon.",
                ),
            ],
        },
        # ------------------------------------------------------------------
        # 6. Clock Tower (varp 10 — deterministic 4-cog planner)
        # ------------------------------------------------------------------
        {
            "id": "clock_tower",
            "name": "Clock Tower",
            "kind": "quest",
            "var_type": "varp",
            "var_id": 10,
            "complete_value": 8,
            "prereq_quests": [],
            "prereq_skills": {},
            "encounter_contract": _contract(
                1,
                overhead_prayer="Protect from Melee",
                min_food_count=4,
                notes="Ogres in SE basement room; only 1 cog carried at a time; cool Black cog with Bucket of water or Ice gloves.",
            ),
            "in_progress_evidence": {
                "inventory_any": ["Black cog", "Red cog", "White cog", "Blue cog", "Rat poison"],
            },
            "stages": [
                _stage(
                    "start_brother_kojo",
                    (0, 0),
                    evidence_rules={"quest_state_is": "NOT_STARTED"},
                    target_tile=(2570, 3245, 0),
                    target_npc_or_object="Brother Kojo",
                    dialogue_options=("OK old monk, what can I do?",),
                    next_stage_id="place_four_cogs",
                    description="Start Clock Tower by talking to Brother Kojo south of Ardougne Zoo.",
                ),
                _stage(
                    "place_four_cogs",
                    (1, 4),
                    required_items=("Bucket of water",),
                    target_tile=(2568, 3242, 0),
                    target_npc_or_object="Clock spindle",
                    puzzle_solver="clock_tower_cogs",
                    next_stage_id="complete_brother_kojo",
                    description="Retrieve and install remaining colored cogs (Black/Red/White/Blue) via deterministic planner.",
                ),
                _stage(
                    "complete_brother_kojo",
                    (5, 7),
                    target_tile=(2570, 3245, 0),
                    target_npc_or_object="Brother Kojo",
                    next_stage_id="COMPLETE",
                    description="All 4 cogs installed; speak to Brother Kojo to finish Clock Tower.",
                ),
            ],
        },
        # ------------------------------------------------------------------
        # 7. Tower of Life (varbit 3337 — deterministic pipe machine solver)
        # ------------------------------------------------------------------
        {
            "id": "tower_of_life",
            "name": "Tower of Life",
            "kind": "quest",
            "var_type": "varbit",
            "var_id": 3337,
            "complete_value": 18,
            "prereq_quests": [],
            "prereq_skills": {"construction": 10},
            "encounter_contract": _contract(0, notes="Non-combat construction/puzzle quest south of East Ardougne."),
            "in_progress_evidence": {
                "inventory_any": ["Hard hat", "Builder's shirt", "Builder's trousers", "Builder's boots"],
            },
            "stages": [
                _stage(
                    "start_effigy",
                    (0, 0),
                    evidence_rules={"quest_state_is": "NOT_STARTED"},
                    required_items=("Beer", "Hammer", "Saw"),
                    target_tile=(2637, 3218, 0),
                    target_npc_or_object="Effigy",
                    next_stage_id="acquire_builder_outfit",
                    description="Speak to Effigy outside the Tower of Life.",
                ),
                _stage(
                    "acquire_builder_outfit",
                    (2, 4),
                    required_items=("Beer", "Hammer", "Saw"),
                    target_tile=(2644, 3222, 0),
                    target_npc_or_object="Bonafido",
                    next_stage_id="repair_tower_machines",
                    description="Collect full Builder's outfit from the workers and pass Bonafido's inspection.",
                ),
                _stage(
                    "repair_tower_machines",
                    (6, 7),
                    required_items=("Hammer", "Saw"),
                    target_tile=(2649, 3220, 1),
                    target_npc_or_object="Broken pipe machine",
                    puzzle_solver="tower_of_life_pipes",
                    next_stage_id="homunculus_cutscene_and_dungeon",
                    description="Repair Pipe Machine (deterministic BFS solver), Pressure Machine, and Magical Cage.",
                ),
                _stage(
                    "homunculus_cutscene_and_dungeon",
                    (8, 16),
                    target_tile=(2649, 3218, 2),
                    target_npc_or_object="Homunculus",
                    next_stage_id="COMPLETE",
                    description="Trigger creation cutscene, speak with Homunculus in the cellar, convince alchemists, and finish.",
                ),
            ],
        },
        # ------------------------------------------------------------------
        # 8. Fairytale II - Cure a Queen (varbit 2326 — Fairy Ring unlock!)
        # ------------------------------------------------------------------
        {
            "id": "fairytale_ii_cure_a_queen",
            "name": "Fairytale II - Cure a Queen",
            "kind": "quest",
            "var_type": "varbit",
            "var_id": 2326,
            "complete_value": 90,
            "prereq_quests": ["fairytale_i_growing_pains"],
            "prereq_skills": {"thieving": 40, "farming": 49, "herblore": 57},
            "encounter_contract": _contract(
                2,
                overhead_prayer="Protect from Melee",
                min_food_count=6,
                min_prayer_doses=4,
                notes="Fairy Ring network unlocks early at varbit 40 (no skill reqs needed for unlock).",
            ),
            "in_progress_evidence": {
                "inventory_any": ["Fairy nuff's certificate", "Starflower", "Gorak claws"],
            },
            "stages": [
                _stage(
                    "start_martin_ii",
                    (0, 0),
                    evidence_rules={"quest_state_is": "NOT_STARTED"},
                    target_tile=(3078, 3256, 0),
                    target_npc_or_object="Martin the Master Gardener",
                    next_stage_id="investigate_sick_queen",
                    description="Talk to Martin the Master Gardener in Draynor Village.",
                ),
                _stage(
                    "investigate_sick_queen",
                    (10, 35),
                    required_items=("Dramen staff",),
                    target_tile=(2447, 4431, 0),
                    target_npc_or_object="Fairy Godfather",
                    next_stage_id="unlock_fairy_rings",
                    description="Check on the Fairy Queen in Zanaris and inspect Fairy Nuff's certificate.",
                ),
                _stage(
                    "unlock_fairy_rings",
                    (40, 65),
                    required_items=("Dramen staff",),
                    target_tile=(2412, 4434, 0),
                    target_npc_or_object="Fairy ring",
                    puzzle_solver="fairy_ring_router",
                    next_stage_id="cure_fairy_queen",
                    description="Fairy Rings unlocked! Travel via codes (A-I-R, D-L-R, D-J-Q, A-J-S, C-K-P, D-I-R) for Starflower & Gorak claws.",
                ),
                _stage(
                    "cure_fairy_queen",
                    (70, 89),
                    required_items=("Dramen staff", "Magic essence potion"),
                    target_tile=(2345, 4450, 0),
                    target_npc_or_object="Fairy Queen",
                    next_stage_id="COMPLETE",
                    description="Brew Magic essence potion, cure the Fairy Queen, and complete quest.",
                ),
            ],
        },
        # ------------------------------------------------------------------
        # 9. Desert Treasure I (varbit 358 — Ancient Magicks)
        # ------------------------------------------------------------------
        {
            "id": "desert_treasure_i",
            "name": "Desert Treasure I",
            "kind": "quest",
            "var_type": "varbit",
            "var_id": 358,
            "complete_value": 15,
            "prereq_quests": ["the_dig_site", "priest_in_peril", "tourist_trap", "temple_of_ikov", "troll_stronghold", "waterfall_quest"],
            "prereq_skills": {"thieving": 53, "firemaking": 50, "slayer": 10, "magic": 50},
            "encounter_contract": _contract(
                3,
                overhead_prayer="Protect from Melee",
                min_food_count=12,
                min_prayer_doses=12,
                escape_tab_required=True,
                required_gear=("Ice gloves", "Super restore(4)"),
                notes="4 boss fights (Fareed, Damis prayer-drain, Dessous, Kamil cold-drain) + Jaldraocht Pyramid.",
            ),
            "in_progress_evidence": {
                "inventory_any": ["Smoke diamond", "Shadow diamond", "Blood diamond", "Ice diamond", "Ring of visibility"],
            },
            "stages": [
                _stage(
                    "start_archaeologist",
                    (0, 0),
                    evidence_rules={"quest_state_is": "NOT_STARTED"},
                    target_tile=(3178, 3042, 0),
                    target_npc_or_object="Archaeologist",
                    next_stage_id="translate_etchings",
                    description="Speak to the Archaeologist at the Bedabin Camp.",
                ),
                _stage(
                    "translate_etchings",
                    (1, 3),
                    target_tile=(3359, 3334, 0),
                    target_npc_or_object="Terry Balando",
                    next_stage_id="collect_four_diamonds",
                    description="Deliver etchings to Exam Centre and speak with Asgarnia Smith & Eblis.",
                ),
                _stage(
                    "collect_four_diamonds",
                    (4, 11),
                    required_items=("Prayer potion(4)", "Super restore(4)", "Ice gloves", "Lockpick"),
                    target_tile=(3184, 3036, 0),
                    target_npc_or_object="Eblis",
                    next_stage_id="jaldraocht_pyramid",
                    description="Defeat Dessous (Blood), Fareed (Smoke), Kamil (Ice), and Damis (Shadow) for the 4 diamonds.",
                ),
                _stage(
                    "jaldraocht_pyramid",
                    (12, 14),
                    required_items=("Prayer potion(4)", "Cooked karambwan", "Extended stamina potion(4)"),
                    target_tile=(3233, 2897, 0),
                    target_npc_or_object="Azzanadra",
                    next_stage_id="COMPLETE",
                    description="Place 4 diamonds on obelisks, traverse Jaldraocht Pyramid, and free Azzanadra for Ancient Magicks.",
                ),
            ],
        },
        # ------------------------------------------------------------------
        # 10. Recipe for Disaster (Hub + All 8 Subquests + Culinaromancer)
        # ------------------------------------------------------------------
        {
            "id": "rfd_start",
            "name": "Recipe for Disaster - Another Cook's Quest",
            "kind": "quest",
            "var_type": "varbit",
            "var_id": 1850,
            "complete_value": 3,
            "prereq_quests": ["cook_s_assistant"],
            "prereq_skills": {"cooking": 10},
            "encounter_contract": _contract(0, notes="Lumbridge Castle kitchen intro."),
            "stages": [
                _stage(
                    "start_cook",
                    (0, 0),
                    evidence_rules={"quest_state_is": "NOT_STARTED"},
                    required_items=("Eye of newt", "Greenman's ale", "Rotten tomato", "Fruit blast", "Ashes"),
                    target_tile=(3208, 3214, 0),
                    target_npc_or_object="Cook",
                    next_stage_id="enter_banquet",
                    description="Bring Dirty blast ingredients to the Lumbridge Cook.",
                ),
                _stage(
                    "enter_banquet",
                    (1, 2),
                    target_tile=(3212, 3221, 0),
                    target_npc_or_object="Door",
                    next_stage_id="COMPLETE",
                    description="Enter the Lumbridge banquet hall to unlock all 8 RFD subquests.",
                ),
            ],
        },
        {
            "id": "rfd_mountain_dwarf",
            "name": "Recipe for Disaster - Mountain Dwarf",
            "kind": "quest",
            "var_type": "varbit",
            "var_id": 1852,
            "complete_value": 60,
            "prereq_quests": ["rfd_start", "fishing_contest"],
            "prereq_skills": {},
            "encounter_contract": _contract(0, notes="Icefiends on Ice Mountain; Dwarven rock cake."),
            "stages": [
                _stage(
                    "inspect_dwarf",
                    (0, 0),
                    evidence_rules={"quest_state_is": "NOT_STARTED"},
                    target_tile=(1862, 5323, 0),
                    target_npc_or_object="Mountain Dwarf",
                    next_stage_id="make_rock_cake",
                    description="Inspect the frozen Mountain Dwarf in Lumbridge dining room.",
                ),
                _stage(
                    "make_rock_cake",
                    (10, 50),
                    required_items=("Asgarnian ale", "Bucket of milk", "Pot of flour", "Egg", "Bowl of water", "Ice gloves"),
                    target_tile=(2865, 9876, 0),
                    target_npc_or_object="Old Dwarf",
                    next_stage_id="COMPLETE",
                    description="Buy Dwarven rock cake recipe, cool cake with Ice gloves/icefiend, and feed Mountain Dwarf.",
                ),
            ],
        },
        {
            "id": "rfd_goblin_generals",
            "name": "Recipe for Disaster - Wartface & Bentnoze",
            "kind": "quest",
            "var_type": "varbit",
            "var_id": 1854,
            "complete_value": 40,
            "prereq_quests": ["rfd_start", "goblin_diplomacy"],
            "prereq_skills": {},
            "encounter_contract": _contract(0, notes="Goblin Village cellar slop."),
            "stages": [
                _stage(
                    "inspect_goblins",
                    (0, 0),
                    evidence_rules={"quest_state_is": "NOT_STARTED"},
                    target_tile=(1862, 5325, 0),
                    target_npc_or_object="General Bentnoze",
                    next_stage_id="cook_slop",
                    description="Inspect Wartface & Bentnoze in Lumbridge banquet hall.",
                ),
                _stage(
                    "cook_slop",
                    (10, 35),
                    required_items=("Charcoal", "Orange", "Knife", "Blue dye", "Fishing bait", "Bucket of water", "Bread", "Spice"),
                    target_tile=(2960, 3507, 0),
                    target_npc_or_object="Goblin Cook",
                    next_stage_id="COMPLETE",
                    description="Prepare Slop of Compromise with Goblin Cook and feed the generals.",
                ),
            ],
        },
        {
            "id": "rfd_pirate_pete",
            "name": "Recipe for Disaster - Pirate Pete",
            "kind": "quest",
            "var_type": "varbit",
            "var_id": 1895,
            "complete_value": 110,
            "prereq_quests": ["rfd_start"],
            "prereq_skills": {"cooking": 31},
            "encounter_contract": _contract(1, min_food_count=4, notes="Underwater Mogre camp; diving apparatus + fishbowl helmet."),
            "stages": [
                _stage(
                    "inspect_pirate_pete",
                    (0, 0),
                    evidence_rules={"quest_state_is": "NOT_STARTED"},
                    target_tile=(1864, 5323, 0),
                    target_npc_or_object="Pirate Pete",
                    next_stage_id="cook_fishcake",
                    description="Inspect Pirate Pete and get Murphy's diving gear.",
                ),
                _stage(
                    "cook_fishcake",
                    (10, 100),
                    required_items=("Raw cod", "Bread", "Knife", "Pestle and mortar", "Fishbowl helmet", "Diving apparatus"),
                    target_tile=(2977, 9515, 1),
                    target_npc_or_object="Mudskipper",
                    next_stage_id="COMPLETE",
                    description="Collect kelp & crab meat underwater, cook Fishcake, and free Pirate Pete.",
                ),
            ],
        },
        {
            "id": "rfd_lumbridge_guide",
            "name": "Recipe for Disaster - Lumbridge Guide",
            "kind": "quest",
            "var_type": "varbit",
            "var_id": 1896,
            "complete_value": 5,
            "prereq_quests": ["rfd_start", "big_chompy_bird_hunting", "biohazard", "demon_slayer", "murder_mystery", "nature_spirit", "witch_s_house"],
            "prereq_skills": {"cooking": 40},
            "encounter_contract": _contract(0, notes="Wizards' Tower trivia & Cake of Guidance."),
            "stages": [
                _stage(
                    "inspect_guide",
                    (0, 0),
                    evidence_rules={"quest_state_is": "NOT_STARTED"},
                    target_tile=(1865, 5325, 0),
                    target_npc_or_object="Lumbridge Guide",
                    next_stage_id="enchant_and_bake_cake",
                    description="Inspect Lumbridge Guide and speak with Wizard Traiborn.",
                ),
                _stage(
                    "enchant_and_bake_cake",
                    (1, 4),
                    required_items=("Egg", "Pot of flour", "Bucket of milk", "Cake tin"),
                    target_tile=(3113, 3162, 1),
                    target_npc_or_object="Traiborn",
                    next_stage_id="COMPLETE",
                    description="Answer Traiborn's 3 trivia questions, bake Cake of Guidance, and feed Lumbridge Guide.",
                ),
            ],
        },
        {
            "id": "rfd_evil_dave",
            "name": "Recipe for Disaster - Evil Dave",
            "kind": "quest",
            "var_type": "varbit",
            "var_id": 1878,
            "complete_value": 5,
            "prereq_quests": ["rfd_start", "gertrude_s_cat", "shadow_of_the_storm"],
            "prereq_skills": {"cooking": 25},
            "encounter_contract": _contract(0, notes="Hell-rat spice deduction in Edgeville basement."),
            "stages": [
                _stage(
                    "inspect_evil_dave",
                    (0, 0),
                    evidence_rules={"quest_state_is": "NOT_STARTED"},
                    target_tile=(1865, 5323, 0),
                    target_npc_or_object="Evil Dave",
                    next_stage_id="spicy_stew_match",
                    description="Inspect Evil Dave and visit Doris in Edgeville.",
                ),
                _stage(
                    "spicy_stew_match",
                    (1, 4),
                    required_items=("Stew",),
                    target_tile=(3080, 9889, 0),
                    target_npc_or_object="Evil Dave",
                    next_stage_id="COMPLETE",
                    description="Collect 4 spice colors with cat, deduce Evil Dave's exact 1-3 dose recipe, and feed Evil Dave.",
                ),
            ],
        },
        {
            "id": "rfd_skrach_uglogwee",
            "name": "Recipe for Disaster - Skrach Uglogwee",
            "kind": "quest",
            "var_type": "varbit",
            "var_id": 1904,
            "complete_value": 170,
            "prereq_quests": ["rfd_start", "big_chompy_bird_hunting"],
            "prereq_skills": {"cooking": 41, "firemaking": 20},
            "encounter_contract": _contract(1, min_food_count=4, notes="Feldip Hills Jubbly bird hunting."),
            "stages": [
                _stage(
                    "inspect_skrach",
                    (0, 0),
                    evidence_rules={"quest_state_is": "NOT_STARTED"},
                    target_tile=(1864, 5329, 0),
                    target_npc_or_object="Skrach Uglogwee",
                    next_stage_id="hunt_and_roast_jubbly",
                    description="Inspect Skrach Uglogwee and talk to Rantz.",
                ),
                _stage(
                    "hunt_and_roast_jubbly",
                    (10, 160),
                    required_items=("Ogre bellows", "Ogre bow", "Ogre arrow", "Iron spit", "Logs", "Tinderbox"),
                    target_tile=(2630, 2984, 0),
                    target_npc_or_object="Rantz",
                    next_stage_id="COMPLETE",
                    description="Build ogre boat, catch Jubbly bird, roast on spit, and free Skrach Uglogwee.",
                ),
            ],
        },
        {
            "id": "rfd_sir_amik_varze",
            "name": "Recipe for Disaster - Sir Amik Varze",
            "kind": "quest",
            "var_type": "varbit",
            "var_id": 1910,
            "complete_value": 20,
            "prereq_quests": ["rfd_start", "lost_city", "legends_quest_started"],
            "prereq_skills": {},
            "encounter_contract": _contract(
                2,
                overhead_prayer="Protect from Magic",
                min_food_count=8,
                min_prayer_doses=4,
                required_gear=("Anti-dragon shield", "Ice gloves"),
                notes="Evil Chicken & Black Dragon in Zanaris.",
            ),
            "stages": [
                _stage(
                    "inspect_sir_amik",
                    (0, 0),
                    evidence_rules={"quest_state_is": "NOT_STARTED"},
                    target_tile=(1865, 5331, 0),
                    target_npc_or_object="Sir Amik Varze",
                    next_stage_id="make_creme_brulee",
                    description="Inspect Sir Amik Varze and speak to the Wise Old Man.",
                ),
                _stage(
                    "make_creme_brulee",
                    (5, 19),
                    required_items=("Anti-dragon shield", "Ice gloves", "Dramen staff", "Pot of cream", "Sweetcorn"),
                    target_tile=(2455, 4395, 0),
                    target_npc_or_object="Evil Chicken",
                    next_stage_id="COMPLETE",
                    description="Collect Evil Chicken egg & Dragon token, prepare Creme Brulee Supreme, and free Sir Amik Varze.",
                ),
            ],
        },
        {
            "id": "rfd_king_awowogei",
            "name": "Recipe for Disaster - King Awowogei",
            "kind": "quest",
            "var_type": "varbit",
            "var_id": 1914,
            "complete_value": 50,
            "prereq_quests": ["rfd_start", "monkey_madness_i"],
            "prereq_skills": {"agility": 48, "cooking": 70},
            "encounter_contract": _contract(
                2,
                overhead_prayer="Protect from Melee",
                min_food_count=6,
                min_prayer_doses=4,
                antipoison_required=True,
                required_gear=("M'speak amulet", "Monkey greegree"),
                notes="Ape Atoll stealth & Zombie/Ninja greegree snake stuffing.",
            ),
            "stages": [
                _stage(
                    "inspect_awowogei",
                    (0, 0),
                    evidence_rules={"quest_state_is": "NOT_STARTED"},
                    target_tile=(1865, 5333, 0),
                    target_npc_or_object="King Awowogei",
                    next_stage_id="cook_stuffed_snake",
                    description="Inspect King Awowogei and consult the Three Wise Monkeys on Ape Atoll.",
                ),
                _stage(
                    "cook_stuffed_snake",
                    (10, 45),
                    required_items=("M'speak amulet", "Monkey greegree", "Pestle and mortar", "Knife"),
                    target_tile=(2800, 2765, 0),
                    target_npc_or_object="Awowogei",
                    next_stage_id="COMPLETE",
                    description="Gather red banana & tchiki nuts, stuff snake, cook in Ape Atoll temple, and free Awowogei.",
                ),
            ],
        },
        {
            "id": "rfd_culinaromancer",
            "name": "Recipe for Disaster - Culinaromancer",
            "kind": "quest",
            "var_type": "varbit",
            "var_id": 1850,
            "complete_value": 10,
            "prereq_quests": [
                "rfd_mountain_dwarf",
                "rfd_goblin_generals",
                "rfd_pirate_pete",
                "rfd_lumbridge_guide",
                "rfd_evil_dave",
                "rfd_skrach_uglogwee",
                "rfd_sir_amik_varze",
                "rfd_king_awowogei",
                "desert_treasure_i",
                "horror_from_the_deep",
            ],
            "prereq_skills": {},
            "encounter_contract": _contract(
                3,
                overhead_prayer="Protect from Melee",
                min_food_count=16,
                min_prayer_doses=0,
                escape_tab_required=True,
                required_gear=("Ice gloves",),
                notes="NO PRAYER allowed in Culinaromancer portal! Bank between bosses; unlocks Barrows Gloves.",
            ),
            "stages": [
                _stage(
                    "enter_culinaromancer_portal",
                    (3, 9),
                    required_items=("Ice gloves", "Cooked karambwan", "Monkfish"),
                    target_tile=(1863, 5328, 0),
                    target_npc_or_object="Portal",
                    next_stage_id="COMPLETE",
                    description="Defeat Agrith-Na-Na, Flambeed, Karamel, Dessourt, Gelatinnoth Mother, and Culinaromancer for Barrows Gloves.",
                ),
            ],
        },
        # ------------------------------------------------------------------
        # 11. Animal Magnetism (varbit 3185 — Ava's Attractor/Accumulator)
        # ------------------------------------------------------------------
        {
            "id": "animal_magnetism",
            "name": "Animal Magnetism",
            "kind": "quest",
            "var_type": "varbit",
            "var_id": 3185,
            "complete_value": 240,
            "prereq_quests": ["ernest_the_chicken", "priest_in_peril", "the_restless_ghost"],
            "prereq_skills": {"slayer": 18, "crafting": 19, "ranged": 30, "woodcutting": 35},
            "encounter_contract": _contract(0, notes="Draynor Manor, Morytania farm, Rimmington witch; unlocks Ava's device."),
            "in_progress_evidence": {
                "inventory_any": ["Undead chicken", "Bar magnet", "Undead twigs", "Research notes", "Pattern"],
            },
            "stages": [
                _stage(
                    "start_ava",
                    (0, 0),
                    evidence_rules={"quest_state_is": "NOT_STARTED"},
                    target_tile=(3093, 3357, 0),
                    target_npc_or_object="Ava",
                    next_stage_id="undead_chickens",
                    description="Speak to Ava in Draynor Manor.",
                ),
                _stage(
                    "undead_chickens",
                    (10, 120),
                    required_items=("Ghostspeak amulet", "Ectotoken"),
                    target_tile=(3627, 3526, 0),
                    target_npc_or_object="Alice",
                    next_stage_id="magnet_and_undead_twigs",
                    description="Resolve Alice's husband's plea and buy 2 Undead chickens.",
                ),
                _stage(
                    "magnet_and_undead_twigs",
                    (130, 210),
                    required_items=("Iron bar", "Hammer", "Mithril axe", "Holy symbol"),
                    target_tile=(2926, 3220, 0),
                    target_npc_or_object="Witch",
                    next_stage_id="research_notes_complete",
                    description="Craft Bar magnet at Rimmington mine facing north and chop Undead twigs in Draynor Manor.",
                ),
                _stage(
                    "research_notes_complete",
                    (220, 239),
                    required_items=("Hard leather", "Polished buttons"),
                    target_tile=(3093, 3357, 0),
                    target_npc_or_object="Ava",
                    next_stage_id="COMPLETE",
                    description="Translate Ava's research notes, craft container, and claim Ava's attractor.",
                ),
            ],
        },
        # ------------------------------------------------------------------
        # 12. Death to the Dorgeshuun (varbit 2258)
        # ------------------------------------------------------------------
        {
            "id": "death_to_the_dorgeshuun",
            "name": "Death to the Dorgeshuun",
            "kind": "quest",
            "var_type": "varbit",
            "var_id": 2258,
            "complete_value": 13,
            "prereq_quests": ["the_lost_tribe"],
            "prereq_skills": {"agility": 23, "thieving": 23},
            "encounter_contract": _contract(
                2,
                overhead_prayer="Protect from Melee",
                min_food_count=6,
                min_prayer_doses=4,
                notes="Sigmund fight (lvl 50, uses overhead prayers; break prayer or use bone crossbow/magic).",
            ),
            "in_progress_evidence": {
                "inventory_any": ["Ham robe", "Ham shirt", "Key"],
            },
            "stages": [
                _stage(
                    "start_mistag_zanik",
                    (0, 0),
                    evidence_rules={"quest_state_is": "NOT_STARTED"},
                    required_items=("Light source",),
                    target_tile=(3316, 9613, 0),
                    target_npc_or_object="Mistag",
                    next_stage_id="tour_lumbridge_and_ham_infiltration",
                    description="Meet Mistag and Zanik in the Dorgeshuun mines.",
                ),
                _stage(
                    "tour_lumbridge_and_ham_infiltration",
                    (1, 8),
                    required_items=("Ham hood", "Ham shirt", "Ham robe", "Ham boots", "Ham gloves", "Ham cloak", "Ham logo"),
                    target_tile=(3165, 9622, 0),
                    target_npc_or_object="Johanhus Ulsbrecht",
                    next_stage_id="watermill_cellar_sigmund",
                    description="Escort Zanik through Lumbridge, wear full H.A.M. sets, and infiltrate H.A.M. Hideout.",
                ),
                _stage(
                    "watermill_cellar_sigmund",
                    (9, 12),
                    required_items=("Prayer potion(4)", "Monkfish"),
                    target_tile=(3230, 3261, 0),
                    target_npc_or_object="Sigmund",
                    next_stage_id="COMPLETE",
                    description="Infiltrate Lumbridge Watermill cellar, defeat Sigmund, and smash the drilling machine.",
                ),
            ],
        },
        # ------------------------------------------------------------------
        # 13. Big Chompy Bird Hunting (varp 293)
        # ------------------------------------------------------------------
        {
            "id": "big_chompy_bird_hunting",
            "name": "Big Chompy Bird Hunting",
            "kind": "quest",
            "var_type": "varp",
            "var_id": 293,
            "complete_value": 65,
            "prereq_quests": [],
            "prereq_skills": {"fletching": 5, "cooking": 30, "ranged": 30},
            "encounter_contract": _contract(0, notes="Feldip Hills; unlocks Chompy hunting & Ogre bow."),
            "in_progress_evidence": {
                "inventory_any": ["Ogre bellows", "Ogre bow", "Ogre arrow", "Bloated toad", "Raw chompy"],
            },
            "stages": [
                _stage(
                    "start_rantz",
                    (0, 0),
                    evidence_rules={"quest_state_is": "NOT_STARTED"},
                    required_items=("Axe", "Feather", "Knife", "Wolf bones"),
                    target_tile=(2630, 2984, 0),
                    target_npc_or_object="Rantz",
                    next_stage_id="fletch_ogre_arrows",
                    description="Speak to Rantz in Feldip Hills.",
                ),
                _stage(
                    "fletch_ogre_arrows",
                    (5, 25),
                    required_items=("Achey tree logs", "Wolf bones", "Feather", "Knife", "Chisel"),
                    target_tile=(2630, 2984, 0),
                    target_npc_or_object="Rantz",
                    next_stage_id="hunt_and_cook_chompy",
                    description="Fletch 6+ Ogre arrows and hand them to Rantz.",
                ),
                _stage(
                    "hunt_and_cook_chompy",
                    (30, 64),
                    required_items=("Ogre bellows", "Ogre bow", "Ogre arrow"),
                    target_tile=(2620, 2975, 0),
                    target_npc_or_object="Chompy bird",
                    next_stage_id="COMPLETE",
                    description="Inflate swamp toad, lure and shoot Chompy bird, season and roast on Rantz's spit.",
                ),
            ],
        },
        # ------------------------------------------------------------------
        # 14. The Feud (varbit 334)
        # ------------------------------------------------------------------
        {
            "id": "the_feud",
            "name": "The Feud",
            "kind": "quest",
            "var_type": "varbit",
            "var_id": 334,
            "complete_value": 28,
            "prereq_quests": [],
            "prereq_skills": {"thieving": 30},
            "encounter_contract": _contract(
                2,
                overhead_prayer="Protect from Melee",
                min_food_count=8,
                min_prayer_doses=4,
                notes="Tough Guy (lvl 75) & Bandit Champion (lvl 70) in Pollnivneach.",
            ),
            "in_progress_evidence": {
                "inventory_any": ["Desert disguise", "Blackjack", "Hot sauce", "Red hot sauce"],
            },
            "stages": [
                _stage(
                    "start_ali_morrisane",
                    (0, 0),
                    evidence_rules={"quest_state_is": "NOT_STARTED"},
                    required_items=("Coins",),
                    target_tile=(3304, 3211, 0),
                    target_npc_or_object="Ali Morrisane",
                    next_stage_id="pollnivneach_investigation",
                    description="Talk to Ali Morrisane in Al Kharid and take the magic carpet to Pollnivneach.",
                ),
                _stage(
                    "pollnivneach_investigation",
                    (1, 18),
                    required_items=("Coins", "Gloves"),
                    target_tile=(3359, 2972, 0),
                    target_npc_or_object="Ali the Barman",
                    next_stage_id="defeat_gang_champions",
                    description="Buy Desert disguise, rescue Ali the Operator, and frame the Menaphites/Bandits.",
                ),
                _stage(
                    "defeat_gang_champions",
                    (19, 27),
                    required_items=("Prayer potion(4)", "Monkfish"),
                    target_tile=(3358, 2997, 0),
                    target_npc_or_object="Menaphite Leader",
                    next_stage_id="COMPLETE",
                    description="Defeat Tough Guy and Bandit Champion, then report to Ali the Mayor and Ali Morrisane.",
                ),
            ],
        },
        # ------------------------------------------------------------------
        # 15. Watchtower (varp 212)
        # ------------------------------------------------------------------
        {
            "id": "watchtower",
            "name": "Watchtower",
            "kind": "quest",
            "var_type": "varp",
            "var_id": 212,
            "complete_value": 13,
            "prereq_quests": [],
            "prereq_skills": {"magic": 15, "thieving": 15, "agility": 25, "herblore": 14, "mining": 40},
            "encounter_contract": _contract(
                2,
                overhead_prayer="Protect from Melee",
                min_food_count=8,
                min_prayer_doses=4,
                notes="Ogre Enclave Blue Dragons & Ogre Shamans; unlocks Watchtower Teleport.",
            ),
            "in_progress_evidence": {
                "inventory_any": ["Skavid map", "Nightshade", "Crystal", "Ogre relic"],
            },
            "stages": [
                _stage(
                    "start_watchtower_wizard",
                    (0, 0),
                    evidence_rules={"quest_state_is": "NOT_STARTED"},
                    target_tile=(2544, 3113, 2),
                    target_npc_or_object="Watchtower Wizard",
                    next_stage_id="collect_relics_and_enter_gutanoth",
                    description="Speak to Watchtower Wizard north of Yanille.",
                ),
                _stage(
                    "collect_relics_and_enter_gutanoth",
                    (1, 5),
                    required_items=("Gold bar", "Dragon bones", "Rope", "Pickaxe", "Light source"),
                    target_tile=(2505, 3063, 0),
                    target_npc_or_object="City guard",
                    next_stage_id="skavid_caves_and_four_crystals",
                    description="Collect the 4 relics around Yanille and gain entry to Gu'Tanoth.",
                ),
                _stage(
                    "skavid_caves_and_four_crystals",
                    (6, 12),
                    required_items=("Skavid map", "Light source", "Nightshade", "Jangerberries", "Guam leaf", "Vial of water"),
                    target_tile=(2544, 3113, 2),
                    target_npc_or_object="Watchtower Wizard",
                    next_stage_id="COMPLETE",
                    description="Learn Skavid language, gather all 4 power crystals (Rock Cake, Skavid, Enclave, Shaman), and restore the Watchtower.",
                ),
            ],
        },
        # ------------------------------------------------------------------
        # 16. Bone Voyage (varbit 5795 — Fossil Island & Birdhouse Clock!)
        # ------------------------------------------------------------------
        {
            "id": "bone_voyage",
            "name": "Bone Voyage",
            "kind": "quest",
            "var_type": "varbit",
            "var_id": 5795,
            "complete_value": 50,
            "prereq_quests": ["the_dig_site"],
            "prereq_skills": {},
            "encounter_contract": _contract(0, notes="Requires 100 Varrock Museum Kudos; unlocks Fossil Island & Birdhouses."),
            "in_progress_evidence": {
                "inventory_any": ["Bone charm", "Vodka", "Marrentill potion (unf)"],
            },
            "stages": [
                _stage(
                    "start_curator_haig_halen",
                    (0, 0),
                    evidence_rules={"quest_state_is": "NOT_STARTED"},
                    target_tile=(3257, 3448, 0),
                    target_npc_or_object="Curator Haig Halen",
                    next_stage_id="barge_foreman_and_odd_old_man",
                    description="With 100 Kudos, speak to Curator Haig Halen in Varrock Museum.",
                ),
                _stage(
                    "barge_foreman_and_odd_old_man",
                    (5, 35),
                    required_items=("Vodka", "Marrentill potion (unf)"),
                    target_tile=(3364, 3445, 0),
                    target_npc_or_object="Barge foreman",
                    next_stage_id="sail_barge_to_fossil_island",
                    description="Speak to Barge Foreman & Saw Mill Operator, obtain Odd Old Man's bone charm, and brew potion with Apothecary.",
                ),
                _stage(
                    "sail_barge_to_fossil_island",
                    (40, 49),
                    target_tile=(3362, 3445, 0),
                    target_npc_or_object="Lead Navigator",
                    next_stage_id="COMPLETE",
                    description="Steer the barge to Fossil Island (unlocking Birdhouse runs & Sulliusceps).",
                ),
            ],
        },
        # ------------------------------------------------------------------
        # 17. Lumbridge & Draynor Medium Diary (varbit 4496)
        # ------------------------------------------------------------------
        {
            "id": "lumbridge_draynor_medium_diary",
            "name": "Lumbridge & Draynor Medium Diary",
            "kind": "diary",
            "var_type": "varbit",
            "var_id": 4496,
            "complete_value": 1,
            "prereq_quests": ["animal_magnetism", "fairytale_ii_cure_a_queen", "the_lost_tribe"],
            "prereq_skills": {
                "agility": 20,
                "crafting": 38,
                "fishing": 30,
                "magic": 31,
                "ranged": 50,
                "runecraft": 23,
                "strength": 19,
                "thieving": 38,
                "woodcutting": 36,
            },
            "encounter_contract": _contract(0, notes="Unlocks Explorer's ring 2 (3x daily 50% run restore + Cabbage teleport)."),
            "stages": [
                _stage(
                    "complete_lumbridge_medium_tasks",
                    (0, 0),
                    required_items=("Dramen staff", "Axe", "Pure essence", "Law rune", "Earth rune", "Air rune"),
                    target_tile=(3235, 3213, 0),
                    target_npc_or_object="Hatius Cosaintus",
                    next_stage_id="COMPLETE",
                    description="Finish all 12 Lumbridge & Draynor Medium tasks (Al Kharid rooftop, Fairy Ring to Wizard's Tower, Lava runes, Lumbridge tele, Ava's upgrade, etc.) and claim Explorer's ring 2.",
                ),
            ],
        },
        # ------------------------------------------------------------------
        # 18. Ardougne Medium Diary (varbit 4459)
        # ------------------------------------------------------------------
        {
            "id": "ardougne_medium_diary",
            "name": "Ardougne Medium Diary",
            "kind": "diary",
            "var_type": "varbit",
            "var_id": 4459,
            "complete_value": 1,
            "prereq_quests": ["fairytale_ii_cure_a_queen", "tower_of_life", "enlightened_journey"],
            "prereq_skills": {
                "agility": 39,
                "farming": 31,
                "firemaking": 50,
                "magic": 51,
                "ranged": 21,
                "strength": 38,
                "thieving": 38,
            },
            "encounter_contract": _contract(1, min_food_count=4, notes="Unlocks Ardougne cloak 2 (+10% Ardy Knight pickpocket + 3x farm tele)."),
            "stages": [
                _stage(
                    "complete_ardougne_medium_tasks",
                    (0, 0),
                    required_items=("Dramen staff", "Raw swordfish", "Raw chicken", "Law rune", "Water rune", "Strawberry seed"),
                    target_tile=(2574, 3322, 0),
                    target_npc_or_object="Two-pints",
                    next_stage_id="COMPLETE",
                    description="Finish all 12 Ardougne Medium tasks (Tower of Life Unicow, Ardougne teleport, Pickpocket Master Farmer, Strawberries, Fairy Ring BIS, etc.) and claim Ardougne cloak 2.",
                ),
            ],
        },
        # ------------------------------------------------------------------
        # 19. Varrock Hard Diary (varbit 4481)
        # ------------------------------------------------------------------
        {
            "id": "varrock_hard_diary",
            "name": "Varrock Hard Diary",
            "kind": "diary",
            "var_type": "varbit",
            "var_id": 4481,
            "complete_value": 1,
            "prereq_quests": ["desert_treasure_i", "fairytale_ii_cure_a_queen"],
            "prereq_skills": {
                "agility": 51,
                "construction": 50,
                "farming": 68,
                "firemaking": 60,
                "hunter": 66,
                "magic": 54,
                "prayer": 52,
                "ranged": 40,
                "thieving": 53,
                "woodcutting": 60,
            },
            "encounter_contract": _contract(1, min_food_count=4, notes="Unlocks Varrock armour 3 (60 daily battlestaves + Edgeville furnace bonus)."),
            "stages": [
                _stage(
                    "complete_varrock_hard_tasks",
                    (0, 0),
                    required_items=("Yew logs", "Tinderbox", "Axe", "Waka canoe", "Law rune", "Fire rune"),
                    target_tile=(3225, 3415, 0),
                    target_npc_or_object="Toby",
                    next_stage_id="COMPLETE",
                    description="Finish all 10 Varrock Hard tasks (Edgeville pipe, Yew tree chop/burn, Waka canoe, Paddewwa teleport, 153 Kudos, etc.) and claim Varrock armour 3.",
                ),
            ],
        },
    ]


_JAVA_VARBIT_RE = re.compile(r"new\s+VarbitRequirement\(\s*(\d+)\s*,\s*(\d+)")
_JAVA_VARP_RE = re.compile(r"new\s+VarplayerRequirement\(\s*(\d+)\s*,\s*(\d+)")
_JAVA_CLASS_RE = re.compile(r"public\s+class\s+(\w+)\s+extends\s+(?:Basic|Complex)QuestHelper")


def import_runelite_quest_helper_metadata(source: str | Path) -> list[dict[str, Any]]:
    """Import quest/diary metadata from RuneLite Quest Helper JSON export or Java tree.

    Returns normalized entry dicts compatible with `QuestEntry.from_dict`.
    """
    src = Path(source)
    if not src.exists():
        raise FileNotFoundError(f"RuneLite Quest Helper source not found: {src}")

    if src.is_file() and src.suffix.lower() == ".json":
        payload = json.loads(src.read_text(encoding="utf-8"))
        raw_items = payload.get("entries", payload) if isinstance(payload, dict) else payload
        if not isinstance(raw_items, list):
            raise ValueError("JSON RuneLite metadata must be a list or contain an 'entries' list")
        imported: list[dict[str, Any]] = []
        for raw in raw_items:
            qid = str(
                raw.get("id")
                or re.sub(r"[^a-z0-9]+", "_", str(raw["name"]).lower()).strip("_")
            )
            var_type = str(raw.get("var_type") or ("varp" if "varp" in raw else "varbit"))
            var_id = int(raw.get("var_id", raw.get("varp", raw.get("varbit", 0))))
            complete_value = int(raw.get("complete_value", 1))
            raw_stages = raw.get("stages") or [
                _stage(
                    "imported_stage_0",
                    (0, max(0, complete_value - 1)),
                    description=f"Imported RuneLite Quest Helper definition for {raw['name']}.",
                    next_stage_id="COMPLETE",
                )
            ]
            imported.append(
                {
                    "id": qid,
                    "name": str(raw["name"]),
                    "kind": str(raw.get("kind", "diary" if "diary" in qid else "quest")),
                    "var_type": var_type,
                    "var_id": var_id,
                    "complete_value": complete_value,
                    "prereq_quests": list(raw.get("prereq_quests", [])),
                    "prereq_skills": dict(raw.get("prereq_skills", {})),
                    "encounter_contract": dict(
                        raw.get("encounter_contract") or _contract(0, notes="Imported from RuneLite metadata.")
                    ),
                    "stages": raw_stages,
                    "metadata": {"source": "runelite_quest_helper_json"},
                }
            )
        return imported

    # Directory walk of RuneLite Quest Helper Java sources
    imported_java: list[dict[str, Any]] = []
    for java_file in sorted(src.rglob("*.java")):
        text = java_file.read_text(encoding="utf-8", errors="ignore")
        cls_match = _JAVA_CLASS_RE.search(text)
        if not cls_match:
            continue
        cls_name = cls_match.group(1)
        varbit_hits = _JAVA_VARBIT_RE.findall(text)
        varp_hits = _JAVA_VARP_RE.findall(text)
        if varbit_hits:
            var_type = "varbit"
            var_id = int(varbit_hits[0][0])
            complete_val = max(int(v) for vid, v in varbit_hits if int(vid) == var_id)
        elif varp_hits:
            var_type = "varp"
            var_id = int(varp_hits[0][0])
            complete_val = max(int(v) for vid, v in varp_hits if int(vid) == var_id)
        else:
            continue
        complete_val = max(1, complete_val)
        snake = re.sub(r"(?<!^)(?=[A-Z])", "_", cls_name).lower()
        display = re.sub(r"(?<!^)(?=[A-Z])", " ", cls_name)
        kind = "diary" if "diary" in snake else "quest"
        imported_java.append(
            {
                "id": snake,
                "name": display,
                "kind": kind,
                "var_type": var_type,
                "var_id": var_id,
                "complete_value": complete_val,
                "prereq_quests": [],
                "prereq_skills": {},
                "encounter_contract": _contract(0, notes=f"Parsed from {java_file.name}."),
                "stages": [
                    _stage(
                        "start",
                        (0, 0),
                        evidence_rules={"quest_state_is": "NOT_STARTED"},
                        next_stage_id="in_progress",
                        description=f"Initial stage extracted from {java_file.name}.",
                    ),
                    _stage(
                        "in_progress",
                        (1, max(1, complete_val - 1)),
                        next_stage_id="COMPLETE",
                        description=f"In-progress range extracted from {java_file.name}.",
                    ),
                ],
                "metadata": {"source": "runelite_quest_helper_java", "file": java_file.name},
            }
        )
    return imported_java


def build_dag(
    *,
    runelite_sources: Sequence[str | Path] = (),
) -> QuestDAG:
    """Build and validate the complete declarative Quest & Diary DAG."""
    by_id: dict[str, dict[str, Any]] = {}

    # Imported external RuneLite metadata loads first so curated multi-stage specs
    # take precedence on overlapping quests while enriching new ones.
    for src in runelite_sources:
        for raw in import_runelite_quest_helper_metadata(src):
            by_id[str(raw["id"])] = raw

    for raw in build_seed_entries():
        by_id[str(raw["id"])] = raw

    entries = [QuestEntry.from_dict(by_id[k]) for k in sorted(by_id)]
    dag = QuestDAG(
        entries,
        schema_version=SCHEMA_VERSION,
        metadata={
            "generated_by": "tools/build_quest_dag.py",
            "strategy_profile": "Strategy C (3-Cape Interleaved DP)",
            "entry_count": len(entries),
            "quest_count": sum(1 for e in entries if e.kind == "quest"),
            "diary_count": sum(1 for e in entries if e.kind == "diary"),
        },
    )
    errors = dag.validate()
    if errors:
        raise ValueError("Invalid QuestDAG:\n" + "\n".join(f" - {e}" for e in errors))
    return dag


def write_dag(
    out_path: str | Path = DEFAULT_DAG_PATH,
    *,
    runelite_sources: Sequence[str | Path] = (),
) -> Path:
    dag = build_dag(runelite_sources=runelite_sources)
    target = Path(out_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(dag.to_dict(), indent=2, sort_keys=False) + "\n", encoding="utf-8")
    return target


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build data/quest_dag.json")
    parser.add_argument("--out", type=Path, default=DEFAULT_DAG_PATH, help="Output JSON path")
    parser.add_argument(
        "--runelite-source",
        action="append",
        default=[],
        help="Optional RuneLite Quest Helper JSON file or Java source directory",
    )
    parser.add_argument(
        "--validate-only",
        action="store_true",
        help="Build and validate in memory without writing to disk",
    )
    args = parser.parse_args(argv)
    if args.validate_only:
        dag = build_dag(runelite_sources=args.runelite_source)
        print(
            f"Validated QuestDAG: {len(dag.list_entries())} entries "
            f"({len(dag.list_entries('quest'))} quests, {len(dag.list_entries('diary'))} diaries)"
        )
        return 0
    out = write_dag(args.out, runelite_sources=args.runelite_source)
    dag = QuestDAG.load(out)
    print(
        f"Wrote {out} with {len(dag.list_entries())} entries "
        f"({len(dag.list_entries('quest'))} quests, {len(dag.list_entries('diary'))} diaries)"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
