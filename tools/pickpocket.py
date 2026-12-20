#!/usr/bin/env python3
"""Tier-0 deterministic pickpocketing loop (left-click spam / right-click fallback, stun-aware 0-tick eat & pouch open)."""
from __future__ import annotations

import argparse
import json
import math
import re
import sys
import time
from pathlib import Path
from typing import Any, Callable

_TOOLS = Path(__file__).resolve().parent
if str(_TOOLS) not in sys.path:
    sys.path.insert(0, str(_TOOLS))

import click_npc  # noqa: E402
import cua_backend  # noqa: E402
from tick_clock import TickClock  # noqa: E402

_TAG_RE = re.compile(r"<[^>]+>")
_STUN_GRAPHIC_ID = 245  # OSRS bird/stars stun spotanim
_DEFAULT_FOODS = (
    "monkfish",
    "cooked karambwan",
    "karambwan",
    "shark",
    "lobster",
    "swordfish",
    "tuna",
    "salmon",
    "trout",
    "cake",
    "2/3 cake",
    "slice of cake",
    "jug of wine",
    "bread",
    "shrimps",
)


def _clean(s: Any) -> str:
    return _TAG_RE.sub("", str(s or "")).strip()


def _player_tile(player: dict[str, Any]) -> tuple[int, int, int] | None:
    wp = player.get("world_point") or player.get("worldPoint") or player.get("tile")
    if isinstance(wp, dict) and "x" in wp and "y" in wp:
        return int(wp["x"]), int(wp["y"]), int(wp.get("plane", 0))
    if isinstance(wp, (list, tuple)) and len(wp) >= 2:
        return int(wp[0]), int(wp[1]), int(wp[2]) if len(wp) >= 3 else 0
    return None


def _player_hp(player: dict[str, Any]) -> tuple[int, int]:
    hp = player.get("hp")
    max_hp = player.get("max_hp") or player.get("maxHp")
    if hp is None and isinstance(player.get("skills"), dict):
        hp_s = player["skills"].get("Hitpoints") or {}
        hp = hp_s.get("boosted", hp_s.get("level"))
        max_hp = hp_s.get("level", max_hp)
    return int(hp or 0), int(max_hp or 0)


def _thieving_level(player: dict[str, Any], skills: Any = None) -> int:
    src = skills if skills is not None else player.get("skills")
    if isinstance(src, dict):
        entry = src.get("Thieving") or src.get("thieving")
        if isinstance(entry, dict):
            return int(entry.get("level") or entry.get("boosted") or 0)
        if isinstance(entry, int):
            return entry
    if isinstance(src, list):
        for s in src:
            if isinstance(s, dict) and _clean(s.get("name")).casefold() == "thieving":
                return int(s.get("level") or s.get("boosted") or 0)
    return int(player.get("thieving_level") or 0)


def _inv_items(inv: Any) -> list[dict[str, Any]]:
    if isinstance(inv, dict):
        items = inv.get("items") or inv.get("slots") or []
    elif isinstance(inv, list):
        items = inv
    else:
        items = []
    return [it for it in items if isinstance(it, dict) and _clean(it.get("name"))]


def _slot_box(item: dict[str, Any]) -> list[int] | None:
    box = item.get("slot_box") or item.get("box") or item.get("bounds")
    if isinstance(box, (list, tuple)) and len(box) >= 4 and int(box[2]) > 0 and int(box[3]) > 0:
        return [int(box[0]), int(box[1]), int(box[2]), int(box[3])]
    return None


def _find_coin_pouch(items: list[dict[str, Any]]) -> dict[str, Any] | None:
    for it in items:
        if "coin pouch" in _clean(it.get("name")).casefold():
            return it
    return None


def _find_food(items: list[dict[str, Any]], food_names: tuple[str, ...]) -> dict[str, Any] | None:
    wanted = [f.strip().casefold() for f in food_names if f.strip()]
    for w in wanted:
        for it in items:
            if w in _clean(it.get("name")).casefold() and _slot_box(it) is not None:
                return it
    return None


def _has_item(items: list[dict[str, Any]], needle: str) -> bool:
    wn = needle.strip().casefold()
    return any(wn in _clean(it.get("name")).casefold() for it in items)


def _select_pickpocket_npc(
    npcs: list[dict[str, Any]],
    *,
    name: str,
    npc_id: int | None = None,
    excluded_ids: set[int] | None = None,
    viewport: list[int] | tuple[int, int, int, int] | None = None,
) -> dict[str, Any] | None:
    wn = name.strip().casefold()
    excluded = excluded_ids or set()
    cands: list[dict[str, Any]] = []
    for n in npcs or []:
        if not isinstance(n, dict) or not n.get("in_viewport"):
            continue
        nid = n.get("id")
        if npc_id is not None and nid != npc_id:
            continue
        if nid is not None and nid in excluded:
            continue
        if wn and wn not in _clean(n.get("name")).casefold():
            continue
        actions = [_clean(a).casefold() for a in (n.get("actions") or []) if _clean(a)]
        if actions and "pickpocket" not in actions:
            continue
        anc = click_npc.npc_anchor(n)
        if anc is None:
            continue
        if viewport is not None and not click_npc._in_vp(anc[0], anc[1], viewport):
            continue
        cands.append(n)
    cands.sort(
        key=lambda n: (
            bool(n.get("is_moving")),
            float(n.get("distance") if n.get("distance") is not None else 999.0),
        )
    )
    return cands[0] if cands else None


def _is_left_click_pickpocket(npc: dict[str, Any]) -> bool:
    actions = [_clean(a).casefold() for a in (npc.get("actions") or []) if _clean(a)]
    return bool(actions) and actions[0] == "pickpocket"


def _recent_chat_texts(player: dict[str, Any], state: dict[str, Any] | None = None) -> list[str]:
    chats = []
    for src in (player, state or {}):
        if not isinstance(src, dict):
            continue
        for key in ("chat", "recent_chat", "messages"):
            vals = src.get(key)
            if isinstance(vals, list):
                for c in vals[-6:]:
                    if isinstance(c, dict):
                        chats.append(_clean(c.get("text") or c.get("message")))
                    elif isinstance(c, str):
                        chats.append(_clean(c))
    return [c for c in chats if c]


def _detect_stun(
    player: dict[str, Any],
    prev_hp: int,
    new_hp: int,
    new_chats: list[str],
) -> bool:
    gfx = int(player.get("graphic") or player.get("spotanim") or -1)
    if gfx == _STUN_GRAPHIC_ID:
        return True
    if new_hp < prev_hp:
        return True
    for line in new_chats:
        low = line.casefold()
        if "you've been stunned" in low or "been stunned" in low:
            return True
    return False


def _detect_level_error(new_chats: list[str]) -> bool:
    for line in new_chats:
        low = line.casefold()
        if "need a thieving level of" in low:
            return True
    return False


def pickpocket_loop(
    *,
    name: str,
    npc_id: int | None = None,
    max_attempts: int = 60,
    max_seconds: float = 90.0,
    until_item: str | None = None,
    until_level: int | None = None,
    min_hp: int = 12,
    food_names: tuple[str, ...] = _DEFAULT_FOODS,
    pouch_cap: int = 28,
    radius: int = 12,
    stun_pause_s: float = 3.0,
    cadence_s: float = 1.2,
    dry_run: bool = False,
    rpc: Any = None,
    run_steps: Callable[..., Any] | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
    clock_fn: Callable[[], float] = time.monotonic,
    tick_clock: TickClock | None = None,
) -> dict[str, Any]:
    rpc = rpc or cua_backend.RpcHttpClient()
    run_steps = run_steps or cua_backend.run_steps
    tc = tick_clock if tick_clock is not None else TickClock()

    t0 = clock_fn()
    attempts = 0
    successes = 0
    stuns = 0
    food_eaten = 0
    pouches_opened = 0
    excluded_ids: set[int] = set()
    seen_chat_count = 0
    last_mode = "unknown"
    last_target: dict[str, Any] | None = None

    player = rpc.player()
    start_tile = _player_tile(player)
    prev_tile = start_tile
    prev_hp, max_hp = _player_hp(player)
    prev_xp = int(player.get("thieving_xp") or 0)
    seen_chat_count = len(_recent_chat_texts(player))

    def _finish(ok: bool, reason: str, cur_player: dict[str, Any], items: list[dict[str, Any]]) -> dict[str, Any]:
        hp_now, _ = _player_hp(cur_player)
        return {
            "ok": ok,
            "reason": reason,
            "attempts": attempts,
            "successes": successes,
            "stuns": stuns,
            "food_eaten": food_eaten,
            "pouches_opened": pouches_opened,
            "mode": last_mode,
            "thieving_level": _thieving_level(cur_player),
            "hp": hp_now,
            "free_slots": max(0, 28 - len(items)),
            "elapsed_s": round(clock_fn() - t0, 2),
            "target_npc": (
                {
                    "id": last_target.get("id"),
                    "index": last_target.get("index"),
                    "name": _clean(last_target.get("name")),
                }
                if last_target
                else None
            ),
        }

    while attempts < max_attempts and (clock_fn() - t0) < max_seconds:
        player = rpc.player()
        inv = rpc.inventory() if hasattr(rpc, "inventory") else {}
        items = _inv_items(inv)
        cur_hp, _ = _player_hp(player)
        cur_lvl = _thieving_level(player)
        cur_tile = _player_tile(player)

        # 1. Stop conditions
        if until_item and _has_item(items, until_item):
            return _finish(True, "until_item_reached", player, items)
        if until_level is not None and cur_lvl >= until_level:
            return _finish(True, "until_level_reached", player, items)

        # 2. Teleport / kickout guard (e.g. H.A.M. Hideout jail/swamp kick)
        if prev_tile and cur_tile and (
            cur_tile[2] != prev_tile[2]
            or math.hypot(cur_tile[0] - prev_tile[0], cur_tile[1] - prev_tile[1]) > 15
        ):
            return _finish(False, "teleported_or_kicked_out", player, items)
        prev_tile = cur_tile

        # 3. Pre-attempt coin pouch cap guard
        pouch = _find_coin_pouch(items)
        if pouch and int(pouch.get("quantity") or 1) >= max(1, pouch_cap - 2):
            pbox = _slot_box(pouch)
            if pbox and not dry_run:
                run_steps([{"action": "click_box", "box": pbox}], foreground_fallback=True, rpc=rpc)
                pouches_opened += 1
                sleep_fn(0.35)
                continue

        # 4. Pre-attempt HP safety guard
        if cur_hp > 0 and cur_hp <= min_hp:
            food = _find_food(items, food_names)
            if food is None:
                return _finish(False, "low_hp_no_food", player, items)
            fbox = _slot_box(food)
            if fbox and not dry_run:
                run_steps([{"action": "click_box", "box": fbox}], foreground_fallback=True, rpc=rpc)
                food_eaten += 1
                sleep_fn(0.6)
                prev_hp = _player_hp(rpc.player())[0]
                continue

        # 5. Inventory full guard (after coin pouches handled)
        if len(items) >= 28 and not pouch:
            return _finish(False, "inventory_full", player, items)

        # 6. Target acquisition (strictly filtered to Pickpocket-capable NPCs)
        ent = rpc.entities(name=name, radius=radius, kind="npc")
        vp = ent.get("viewport") or [4, 4, 512, 334]
        target = _select_pickpocket_npc(
            ent.get("npcs") or [],
            name=name,
            npc_id=npc_id,
            excluded_ids=excluded_ids,
            viewport=vp,
        )
        if target is None:
            return _finish(False, "no_pickpocket_npc_in_viewport", player, items)

        last_target = target
        left_click = _is_left_click_pickpocket(target)
        last_mode = "left_click_spam" if left_click else "right_click_fallback"

        anc = click_npc.npc_anchor(target)
        if anc is None:
            return _finish(False, "no_npc_anchor", player, items)
        aim_box = [int(round(anc[0])) - 6, int(round(anc[1])) - 6, 12, 12]

        if dry_run:
            return _finish(True, "dry_run", player, items)

        # Phase-gate only if late in tick (>360ms) so clicks never straddle a tick boundary
        if hasattr(tc, "wait_for_safe_window"):
            tc.wait_for_safe_window(min_remaining_ms=240.0)
        else:
            tc.observe(player, now=clock_fn())
            tc.wait_phase_gate(
                rpc.player,
                max_safe_phase_ms=360.0,
                sleeper=sleep_fn,
                clock=clock_fn,
            )
        attempt_t0 = clock_fn()

        if left_click:
            run_steps([{"action": "click_box", "box": aim_box}], foreground_fallback=True, rpc=rpc)
        else:
            run_steps([{"action": "click_box", "button": "right", "box": aim_box}], foreground_fallback=True, rpc=rpc)
            sleep_fn(0.12)
            row = click_npc._find_menu_row(rpc.menu(), "Pickpocket", _clean(target.get("name")) or name)
            if row:
                run_steps([{"action": "click_box", "box": row}], foreground_fallback=True, rpc=rpc)
            else:
                click_npc._close_stale_menu(rpc, run_steps, sleep_fn, clock_fn)
                attempts += 1
                continue

        attempts += 1
        sleep_fn(min(0.65, cadence_s * 0.55))

        post_player = rpc.player()
        post_hp, _ = _player_hp(post_player)
        chats_now = _recent_chat_texts(post_player)
        new_chats = chats_now[seen_chat_count:] if len(chats_now) >= seen_chat_count else chats_now
        seen_chat_count = len(chats_now)

        # Level-requirement mismatch (e.g. Male H.A.M. 2541 requires Lv 20 at Lv 19!)
        if _detect_level_error(new_chats):
            tid = target.get("id")
            if npc_id is None and tid is not None:
                excluded_ids.add(int(tid))
                continue
            return _finish(False, "thieving_level_too_low", post_player, items)

        if _detect_stun(post_player, prev_hp, post_hp, new_chats):
            stuns += 1
            stun_end = clock_fn() + stun_pause_s
            # 0-tick stun utilization: open coin pouches + eat food while stunned!
            post_inv = rpc.inventory() if hasattr(rpc, "inventory") else {}
            post_items = _inv_items(post_inv)
            pouch_now = _find_coin_pouch(post_items)
            if pouch_now and _slot_box(pouch_now):
                run_steps([{"action": "click_box", "box": _slot_box(pouch_now)}], foreground_fallback=True, rpc=rpc)
                pouches_opened += 1
                sleep_fn(0.25)
            if post_hp > 0 and post_hp <= min_hp + 4:
                food_now = _find_food(post_items, food_names)
                if food_now and _slot_box(food_now):
                    run_steps([{"action": "click_box", "box": _slot_box(food_now)}], foreground_fallback=True, rpc=rpc)
                    food_eaten += 1
                    sleep_fn(0.25)
            rem = stun_end - clock_fn()
            if rem > 0:
                sleep_fn(rem)
            prev_hp = _player_hp(rpc.player())[0]
            continue

        # Success or normal 2-tick cadence
        post_xp = int(post_player.get("thieving_xp") or prev_xp)
        if post_xp > prev_xp:
            successes += 1
            prev_xp = post_xp
        else:
            # Count non-stunned attempt as success when XP field not mocked/present
            if "thieving_xp" not in post_player:
                successes += 1
        prev_hp = post_hp

        rem_cadence = cadence_s - (clock_fn() - attempt_t0)
        if rem_cadence > 0:
            sleep_fn(rem_cadence)

    final_player = rpc.player()
    final_items = _inv_items(rpc.inventory() if hasattr(rpc, "inventory") else {})
    reason = "max_attempts_reached" if attempts >= max_attempts else "max_seconds_reached"
    return _finish(True, reason, final_player, final_items)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Tier-0 deterministic pickpocketing loop.")
    ap.add_argument("--name", required=True, help="Target NPC name substring (e.g. 'Knight of Ardougne', 'H.A.M. Member')")
    ap.add_argument("--npc-id", type=int, default=None, help="Optional exact NPC ID filter (e.g. 2540 for Female H.A.M.)")
    ap.add_argument("--max-attempts", type=int, default=60)
    ap.add_argument("--max-seconds", type=float, default=90.0)
    ap.add_argument("--until-item", default=None, help="Stop immediately when inventory contains this item substring")
    ap.add_argument("--until-level", type=int, default=None, help="Stop immediately when Thieving level reaches this value")
    ap.add_argument("--min-hp", type=int, default=12)
    ap.add_argument("--food", default=",".join(_DEFAULT_FOODS))
    ap.add_argument("--pouch-cap", type=int, default=28)
    ap.add_argument("--radius", type=int, default=12)
    ap.add_argument("--stun-pause", type=float, default=3.0)
    ap.add_argument("--cadence", type=float, default=1.2)
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args(argv)
    food_tuple = tuple(f.strip() for f in a.food.split(",") if f.strip())
    res = pickpocket_loop(
        name=a.name,
        npc_id=a.npc_id,
        max_attempts=a.max_attempts,
        max_seconds=a.max_seconds,
        until_item=a.until_item,
        until_level=a.until_level,
        min_hp=a.min_hp,
        food_names=food_tuple,
        pouch_cap=a.pouch_cap,
        radius=a.radius,
        stun_pause_s=a.stun_pause,
        cadence_s=a.cadence,
        dry_run=a.dry_run,
    )
    print(json.dumps(res))
    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
