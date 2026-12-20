"""Read a passive NPC trace and distinguish a geometry hint from a named menu receipt."""
import json
from contextlib import nullcontext
import math
import os
import time
from collections import Counter

def diagnosis(frame, expected=None, tolerance=6):
    actors=frame.get("npcs",[])
    options=frame.get("named_options",[])
    if not frame["logged_in"]:
        return "logged_out"
    if frame.get("menu_open"):
        return "named_menu_row" if any(m["option"].casefold()=="talk-to" for m in options) else "menu_has_no_named_talk_to"
    pointer=frame.get("client_pointer")
    if expected and pointer and math.dist(pointer,expected)>tolerance:
        return "client_pointer_differs_from_expected_canvas_point"
    if any(m["option"].casefold()=="talk-to" for m in options):
        return "named_talk_to_in_hover_menu"
    if any(a.get("pointer_in_hull") for a in actors):
        return "pointer_in_hull_without_named_talk_to"
    if any("canvas_geometry_hint" in a for a in actors):
        return "visible_geometry_without_named_talk_to"
    return "no_projected_target"

def summarize(path, name, expected, replay):
    counts=Counter()
    frame=None
    pending_item = None
    last_pair = None
    selection=None
    selected_action_counts = Counter()
    selected_objects = Counter()
    with (path.open("rb") if hasattr(path, "open") else nullcontext(path)) as stream:
        size=os.fstat(stream.fileno()).st_size
        start=0 if replay else max(0,size-262144)
        if start:
            stream.seek(start-1)
            if stream.read(1)!=b"\n": stream.readline()
        for line in stream:
            try:
                event=json.loads(line)
            except json.JSONDecodeError:
                if not line.endswith(b"\n"): break
                raise
            if event.get("schema")!="freerunescape.npc-target.v1" or (name and event.get("target_name","").casefold()!=name.casefold()):
                continue
            if not event.get("logged_in", True):
                pending_item = None
            if event["event"]=="menu_selected":
                action = event.get("action_type", "unknown")
                if pending_item is not None:
                    last_pair = {"start_tick": pending_item["tick"], "next_tick": event["tick"],
                                 "next_action": action, "elapsed_ms": event["ts_ms"]-pending_item["ts_ms"],
                                 "client_pointer": event.get("client_pointer"),
                                 "object": event.get("selected_object")}
                pending_item = event if action == "WIDGET_TARGET" else None
                selected_action_counts[action] += 1
                obj = event.get("selected_object")
                if obj:
                    selected_objects[f"{obj['id']} {obj['action_type']}"] += 1
                counts["named_selection" if event.get("named_target") else "other_selection"]+=1
                if selection is None or event["ts_ms"]>=selection["ts_ms"]: selection=event
            elif event["event"] in ("sample","menu_opened"):
                counts[diagnosis(event)]+=1
                if frame is None or event["ts_ms"]>=frame["ts_ms"]: frame=event
    if frame is None: return {"state":"no_sample","observations":counts}
    reference_ms = max(frame["ts_ms"], selection["ts_ms"] if selection else 0) if replay else int(time.time()*1000)
    age=reference_ms-frame["ts_ms"]
    expired=not 0<=age<=600
    answer={"target":frame.get("target_name"),"sample_age_ms":age,"state":"stale_sample" if expired else diagnosis(frame,expected),
        "observations":counts,"last_target_pair":last_pair,"selected_action_counts":selected_action_counts,"selected_objects":selected_objects,"full_trace_scanned":start==0,"last_client_selection":selection,"dropped_receipts":frame.get("dropped_receipts")}
    selection_age = reference_ms - selection["ts_ms"] if selection else None
    answer.update(frame_ts_ms=frame["ts_ms"], selection_age_ms=selection_age,
                  selection_recent=None if selection_age is None else 0 <= selection_age <= 600)
    if not expired:
        answer.update({k:frame[k] for k in ("tick","cycle","client_pointer","npcs","menu_open","named_options","tracked_tile","entity_options","first_menu_action_type","first_menu_entity","player_tile","player_world_view","object_options","shipment_inventory","menu_box","interacting_with","camera_yaw_pitch",
                    "canvas_size","viewport","awt_canvas_size","awt_focus_owner","awt_canvas_origin_in_window","stretched","stretched_size")
                    if k in frame})
        if frame.get("viewport"):
            vx, vy, vw, vh = frame["viewport"]
            for actor in answer.get("npcs", []):
                bounds = actor.get("canvas_hull_bounds")
                if bounds:
                    x, y, width, height = bounds
                    visible_width = max(0, min(x + width, vx + vw) - max(x, vx))
                    visible_height = max(0, min(y + height, vy + vh) - max(y, vy))
                    actor["hull_bounds_viewport_overlap_px"] = [visible_width, visible_height]
    return answer
