#!/bin/zsh
# Launch one 125-turn autonomous roadmap chunk inside ONE persistent tmux session
# (`osrs-player-live`) so Terminal.app never accumulates dead `[Process completed]`
# windows across chunk rotations. Only opens a Terminal.app window via LaunchServices
# if no client is currently attached to `osrs-player-live`.
# NO --auto-rotate: session_supervisor.py owns chunk rotation and break draining.
set -euo pipefail

export PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"

# Defense-in-depth: never double-spawn if an omp session is already alive.
if pgrep -f "omp --config" >/dev/null 2>&1; then
  exit 0
fi

TMUX_BIN="${TMUX_BIN:-/opt/homebrew/bin/tmux}"
SESSION_NAME="osrs-player-live"
CHUNK_SCRIPT="/tmp/osrs-roadmap-chunk-exec.sh"
ATTACH_CMD="/tmp/osrs-roadmap-chunk-attach.command"

cat > "$CHUNK_SCRIPT" << 'EOF'
#!/bin/zsh
export PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"
export OSRS_REFLEX_ENABLED=1
export OSRS_REFLEX_SHADOW_ONLY=1
export OSRS_EXPERIMENT_ARM="${OSRS_EXPERIMENT_ARM:-B}"
export OSRS_PI_MODEL="${OSRS_PI_MODEL:-openai-codex/gpt-6.3-astra}"
export OSRS_DRIVER_MODE="${OSRS_DRIVER_MODE:-hybrid}"
export OSRS_REFLEX_URL="http://127.0.0.1:8789/after_tool"
EOF
if [ -n "${OSRS_OMP_SESSION_DIR:-}" ]; then
  printf 'export OSRS_OMP_SESSION_DIR=%q\n' "$OSRS_OMP_SESSION_DIR" >> "$CHUNK_SCRIPT"
fi
if [ -n "${OSRS_WORKER_TOKEN:-}" ]; then
  printf 'export OSRS_WORKER_TOKEN=%q\n' "$OSRS_WORKER_TOKEN" >> "$CHUNK_SCRIPT"
fi
if [ -n "${OSRS_SCHEDULE_STATE_PATH:-}" ]; then
  printf 'export OSRS_SCHEDULE_STATE_PATH=%q\n' "$OSRS_SCHEDULE_STATE_PATH" >> "$CHUNK_SCRIPT"
fi
cat >> "$CHUNK_SCRIPT" << 'EOF'
cd "$HOME/Developer/osrs-player"

# Cutover 1 resilience: ensure background SQLite WAL ledger_reconciler is alive 24/7
if ! pgrep -f "tools/ledger_reconciler.py" >/dev/null 2>&1; then
  nohup /opt/homebrew/bin/python3 -u tools/ledger_reconciler.py --poll-s 1.5 --log-file /tmp/osrs-ledger-reconciler.log >/tmp/osrs-ledger-reconciler.stdout 2>&1 </dev/null &
fi

if [ "$OSRS_DRIVER_MODE" = "exception-only" ]; then
  /opt/homebrew/bin/python3 -u tools/autonomous_driver.py run --mode exception-only --poll-s 2.0 --max-steps 250
else
  # Refresh live driver_state.json observation before launching hybrid omp chunk
  /opt/homebrew/bin/python3 tools/autonomous_driver.py step --mode observe >/dev/null 2>&1 || true
  ./pi-player quest --max-turns 125 --goal "Strategy C 3-Cape Autonomous Execution (Quest + Diary + Max Cape): Read CHECKPOINT.md, ROADMAP.md, and SHOPPING.md first. Maximize 3-Cape efficiency continuously — NEVER pause, sit idle, or ask human permission for quest/diary/skill ordering, routing, or prerequisite deferrals. Charter v5 Cutovers 1-3 are LIVE: (1) Live SQLite WAL state_ledger + mechanical pre-edge Admission Gate on fast-step walk (entering Ape Atoll/dungeons/bosses without required supplies returns status=admission_denied and diverts to restock — survival ALWAYS overrides the 500k GP floor!). (2) Charter v8 Stage 0 Blocking Runners (ZERO polling loops!): ALWAYS pass --await-s 45 on rs runner start --live --kind combat|walk|bank_ge|dialogue_modal|interact --idempotency-key <key> --await-s 45 --spec '<json>' (or rs runner await --live <job_id> --timeout-s 45) to complete in ONE turn; chain multi-step object/NPC/item/dialogue/key sequences inside --kind interact (auto-resolves object_name/npc_name via /v1/entities! e.g. {"steps":[{"op":"use_object","object_name":"Door","action":"Open"},{"op":"click_npc","npc_name":"Jossik","action":"Talk-to"},{"op":"dialogue","choices":["Yes"]}]}) instead of repeated raw use-object/click-npc/verified-click/pointer:batch-steps; read the attached [LEDGER_BUNDLE ... npcs=... objs=...] line on every action instead of redundant terminal:player/terminal:inventory/terminal:entities polls! (3) Compiled deterministic tools: rs quest-dag show <quest>, rs world-route, rs admit show <encounter>, rs puzzle list|solve, rs ledger, rs autocast, rs driver status, terminal diaries [--region <r> --tier <t>] (reads all 12 Achievement Diaries / 492 exact tasks + open scroll text in 1 RPC — NEVER screenshot diary/quest scrolls!), and terminal vars --varbits ... --varps .... Whenever any task or diary step is blocked by an unmet prerequisite or snag, immediately defer ONLY that blocked step and advance the next highest-EV feasible milestone (or knock out its prerequisite) without stopping. Priority flow: GE Bank Audit & Restock (preserving >=500k GP floor; keep Karambwans, Prayer pots, Extended staminas, and House tabs stocked) -> Stage-1 Diaries (Ardougne Easy DONE, Varrock Medium DONE, Fairy Rings UNLOCKED; finish Lumbridge Medium!) -> Farming Passive Clock (daily Tree/Fruit Tree runs) -> Bone Voyage (Birdhouses every 50m!) -> Ranged 0h Quest Skip (2->33 + Ava's, STOP bowing @ Lv 2) -> Monkey Madness I -> Desert Treasure I -> Recipe for Disaster (Barrows Gloves). Hard account invariants: STAY 43 Prayer until 65-70 Def; STAY inherited Slayer until 70/70/70+Piety+Fire Cape; preserve >=500k GP bank floor (survival kit overrides floor); carry <=100k GP on departure; use rs pickpocket for pickpocketing and rs fast-step bank --loadout --keep for verified kits; withdraw 1x Extended stamina potion(4) for travel. Quick-Prayers=Protect Melee ONLY (varbit 4102=16384), combat_guard T3++ with fail-closed aggro, sticky NPC HP & fenced P0 failover is LIVE 24/7. Only exit early if you see [SUPERVISOR: DRAINING] (get safe, update CHECKPOINT.md, exit cleanly) or if RuneLite RPC is dead/logged_out."
fi
rc=$?
touch "$HOME/Developer/osrs-player/CHECKPOINT.md" 2>/dev/null || true
echo "[osrs-player-live] chunk exited rc=$rc at $(date '+%H:%M:%S') — waiting for supervisor rotation"
exit $rc
EOF
chmod +x "$CHUNK_SCRIPT"

if [ -x "$TMUX_BIN" ]; then
  if "$TMUX_BIN" has-session -t "$SESSION_NAME" 2>/dev/null; then
    "$TMUX_BIN" set-option -t "$SESSION_NAME" remain-on-exit on >/dev/null 2>&1 || true
    "$TMUX_BIN" respawn-pane -k -t "$SESSION_NAME" "$CHUNK_SCRIPT"
  else
    "$TMUX_BIN" new-session -d -s "$SESSION_NAME" "$CHUNK_SCRIPT"
    "$TMUX_BIN" set-option -t "$SESSION_NAME" remain-on-exit on >/dev/null 2>&1 || true
  fi

  # Only open a visible Terminal.app window if no client is already attached.
  attached="$("$TMUX_BIN" list-clients -t "$SESSION_NAME" 2>/dev/null | wc -l | tr -d ' ')"
  if [ "${attached:-0}" -gt 0 ]; then
    exit 0
  fi

  cat > "$ATTACH_CMD" << EOF
#!/bin/zsh
exec "$TMUX_BIN" attach -t "$SESSION_NAME"
EOF
  chmod +x "$ATTACH_CMD"
  open -a Terminal "$ATTACH_CMD"
else
  # Fallback if tmux is unavailable
  open -a Terminal "$CHUNK_SCRIPT"
fi

# Snap the visible Terminal window cleanly BELOW RuneLite and keep RuneLite in front.
(
  sleep 2.0
  /opt/homebrew/bin/python3 - << 'PY' 2>/dev/null || true
import sys
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "tools") if "__file__" in globals() else "tools")
import cua_backend
wins = (cua_backend.call("list_windows", {}).get("windows") or [])
rl = next((w for w in wins if "runelite" in str(w.get("app_name") or "").lower() or "runelite" in str(w.get("title") or "").lower()), None)
term_wins = [w for w in wins if str(w.get("app_name") or "").lower() == "terminal" and w.get("is_on_screen")]
below_y = 600
if rl and isinstance(rl.get("bounds"), dict):
    rf = rl["bounds"]
    below_y = max(580, int(rf.get("y", 33) + rf.get("height", 531) + 14))
for tw in term_wins[:1]:
    pid, wid = tw.get("pid"), tw.get("window_id")
    if pid and wid:
        cua_backend.call("set_window_frame", {"pid": pid, "window_id": wid, "x": 14, "y": below_y, "width": 1065, "height": 380})
if rl and rl.get("pid"):
    cua_backend.call("bring_to_front", {"pid": rl["pid"]})
PY
) >/dev/null 2>&1 &
