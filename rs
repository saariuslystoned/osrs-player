#!/usr/bin/env python3
"""Player tools. Run ./rs help for the supported commands."""
import json
import os
from pathlib import Path
import runpy
import sys

ROOT = Path(__file__).resolve().parent
TOOLS = ROOT / "tools"
os.environ.setdefault("OSRS_TERMINAL_BIN", str(Path.home() / "osrs-terminal/bin/osrs-term"))
TRACES = Path.home() / "Library/Application Support/FreeRunescape/RuneLite Development/.runelite/freerunescape-traces"
COLLISION = Path("/tmp/freerunescape-runs/openrs2-lane2/f2p_collision_cache.sqlite")

def latest_trace():
    files = list(TRACES.glob("npc-target-*.jsonl"))
    if not files:
        raise SystemExit("No Development probe trace available")
    return max(files, key=lambda p: (p.stat().st_mtime_ns, p.name))

def run(name, args):
    os.execv(sys.executable, [sys.executable, str(TOOLS / name), *map(str, args)])

if __name__ == "__main__":
    cmd, *args = sys.argv[1:] or ["help"]
    if cmd == "crossing" and len(args) == 4:
        crossing = runpy.run_path(str(TOOLS / "crossing.py"))
        try:
            x, y, plane = map(int, args[:3])
            if args[3] not in crossing["DIRECTIONS"]:
                raise ValueError("Expected north, south, east or west")
            trace = latest_trace()
            intent = crossing["arm"](trace, (x, y, plane), args[3])
            print(json.dumps(crossing["current"](trace, intent)))
        except (ValueError, OSError) as exc:
            sys.exit(str(exc))
    elif cmd == "state" and not args:
        trace = latest_trace()
        report = runpy.run_path(str(TOOLS / "observe"))["summarize"](trace, None, None, False)
        keys = ("state", "sample_age_ms", "tick", "player_tile", "player_vitals", "carried_supplies",
                "menu_open", "first_menu_entity", "interacting_with", "awt_focus_owner")
        state = {k: report.get(k) for k in keys}
        if report.get("sample_age_ms") is not None and 0 <= report["sample_age_ms"] <= 2000:
            module = runpy.run_path(str(TOOLS / "crossing.py"))
            crossing = module["current"](trace)
            if crossing:
                state["crossing"] = crossing
            else:
                door = module["stalled_at_door"](trace, report, Path("/tmp/freerunescape-atlas/atlas.sqlite"))
                if door:
                    key = "nearby_closed_door" if door["live_verb"] == "Open" else "nearby_open_door"
                    state[key] = door
        sys.path.insert(0, str(TOOLS))
        from event_hint import nearby_event
        event = nearby_event()
        if event:
            state["optional_event"] = event
        print(json.dumps(state))
    elif cmd == "menu-row" and len(args) == 1:
        run("rs_pointer.py", ["menu-row", *args])
    elif cmd == "click-box":
        run("rs_pointer.py", ["click-box", *args])
    elif cmd == "batch-steps":
        run("rs_pointer.py", ["batch-steps", *args])
    elif cmd == "verified-click":
        run("verified_click.py", args)
    elif cmd == "click-npc":
        run("click_npc.py", args)
    elif cmd == "pickpocket":
        run("pickpocket.py", args)
    elif cmd == "fast-step":
        run("fast_step.py", args)
    elif cmd == "combat-guard":
        run("combat_guard.py", args)
    elif cmd in ("pray", "cast", "autocast"):
        run("combat_t0.py", [cmd, *args])
    elif cmd == "ledger":
        run("state_ledger.py", args)
    elif cmd == "admit":
        run("admission_gate.py", args)
    elif cmd == "world-route":
        run("world_graph.py", args)
    elif cmd == "quest-dag":
        run("quest_dag.py", args)
    elif cmd == "puzzle":
        run("puzzle_solvers.py", args)
    elif cmd == "runner":
        run("tactical_runners.py", args)
    elif cmd == "driver":
        run("autonomous_driver.py", args)
    elif cmd == "interact":
        run("interact.py", args)
    elif cmd in ("sense", "mark", "wait", "dialogue"):
        run("wait_outcome.py", [cmd, *args])
    elif cmd == "traverse":
        run("traverse.py", args)
    elif cmd == "aim":
        run("rs_pointer.py", ["tile-aim", *args])
    elif cmd == "use-stairs":
        run("use_stairs.py", args)
    elif cmd == "find-object":
        run("nearby_objects.py", args)
    elif cmd == "use-object":
        run("use_object.py", args)
    elif cmd == "use-item-on-object":
        run("use_object.py", ["use-item-on-object", *args])
    elif cmd == "object" and len(args) == 5:
        ident, x, y, plane, verb = args
        run("observe", ["--tile", x, y, plane, "--object", ident, x, y, plane, "--verb", verb])
    elif cmd in ("route", "history-object"):
        run("route_evidence.py", [cmd, *args])
    elif cmd == "next":
        options = ["--collision", COLLISION] if COLLISION.is_file() else []
        run("smoky_rs.py", ["next", "--twin", ROOT.parent, *options, *args])
    elif cmd == "pace" and len(args) == 2:
        run("pace", [latest_trace(), *args])
    elif cmd == "type":
        run("game_type.py", args)
    elif cmd == "enter":
        if not any(arg in ("--withdraw-coins", "--enter-title", "--help", "-h") for arg in args):
            sys.exit("Use rs enter EXPECTED --withdraw-coins or rs enter EXPECTED --enter-title TITLE")
        run("game_type.py", args)
    elif cmd == "type-amount":
        run("game_type.py", ["--bank-amount", *args])
    elif cmd == "ge" and (not args or args in (["help"], ["-h"], ["--help"])):
        print("Manifest shopping: ./rs ge buy-next advances the next outstanding offer. "
              "Repeat after draft_progress, posted, or filled. "
              "Use ./rs ge status for the live slots and ./rs ge collect-bank ITEM_ID ... "
              "for authorized fills. ./rs ge prayer-status reports training progress.", flush=True)
        run("ge_live.py", ["--help"])
    elif cmd == "ge" and args[:1] == ["buy-next"] and args[1:] in (["help"], ["-h"], ["--help"]):
        print("Usage: ./rs ge buy-next\nAdvances the current manifest offer using verified GE controls. "
              "Run the same command after draft_progress, posted, or filled. "
              "An uncertain submission requires checking the matching slot before continuing.")
    elif cmd == "ge" and args == ["buy-next"]:
        run("ge_batch_buy.py", [])
    elif cmd == "ge" and args == ["prayer-status"]:
        run("prayer_leg.py", [])
    elif cmd == "ge":
        run("ge_live.py", args)
    elif cmd == "offers" and not args:
        run("offers", [latest_trace()])
    elif cmd in ("observe", "copilot"):
        run(cmd, args)
    elif cmd == "launch" and not args:
        run("launch", [])
    else:
        print('rs sense | dialogue | mark | wait CURSOR [--help] | state | pray melee|missiles|magic|quick|off|status | autocast SPELL|auto [--target NAME] [--tier TIER] [--defensive] | cast SPELL|auto [--target NAME] [--tier TIER] [--loop] [--max-seconds S] [--min-distance D] [--kite-tile X,Y,P] [--no-autocast] | interact NAME VERB [--since-tick T] | traverse X Y PLANE [--then X Y PLANE] | menu-row "EXACT TEXT" | click-box left|right X Y W H | batch-steps JSON | verified-click --box X,Y,W,H --until PRED | fast-step ge|bank|dialogue|travel|poh|modal|walk [--kite] | aim X Y PLANE [--object ID] | crossing DOOR_X DOOR_Y PLANE north|south|east|west | route X Y PLANE [--from X Y PLANE] | history-object ID | use-stairs X Y DESTINATION_PLANE | use-object ID X Y PLANE VERB [--expect-plane P] | find-object X Y NAME [--radius N] [--plane P] | object ID X Y PLANE VERB | observe [--help] | next [--help] | pace FIRST_TICK LAST_TICK | type TEXT | type --undo | type-amount AMOUNT | enter EXPECTED --withdraw-coins or --enter-title TITLE | ge help | ge buy-next | ge status [--item ID] | ge row "EXACT OPTION" | ge wait-buy CURSOR SLOT ITEM QUANTITY PRICE | ge collect-inventory SLOT ITEM | ge wait-collect BASELINE SLOT | offers | copilot [--help] | launch')
        sys.exit(0 if cmd in ("help", "--help", "-h") else 2)
