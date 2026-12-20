---
name: osrs-play
description: Unified live OSRS gameplay skill using game_call JSON arrays, 3-Tier CUA+RPC execution, and concise loop playbooks.
---

All operations run through `game_call(source, args)` using JSON string arrays (never bash `$()` or shell syntax). Every `terminal` call automatically appends `--mode rpc --json`.

## Core `game_call` Primitives

| Need | `source` | Exact `args` Pattern | Key Rule / Output |
| --- | --- | --- | --- |
| Multi-step UI loop | `rs` | `["fast-step", "walk\|ge\|bank\|dialogue\|travel\|poh\|modal\|equip", ...]` | Escalates cleanly on obstacle/ambiguity (`not_open` if UI closed) |
| Click moving NPC/monster | `rs` | `["click-npc", "--name", "Cow", "--verb", "Attack"]` | Tier-0 live-tracked 80ms pixel-velocity lead + 3x retry — use instead of `verified-click` for moving NPCs/mobs! |
| Pickpocket loop (Tier-0) | `rs` | `["pickpocket", "--name", "Knight of Ardougne", "--max-attempts", "60"]` | 2-tick left-click spam (or right-click fallback), stun-aware 0-tick eat/pouch open, `--until-item` / `--until-level` / `--npc-id` |
| Atomic verified click | `rs` | `["verified-click", "--box", "x,y,w,h", "--until", "PRED"]` | Add `"--button", "right"` for `--until menu_open`! |
| Batched CUA sequence | `pointer` | `["batch-steps", "[{\"action\":\"click_box\",\"box\":[x,y,w,h]}]"]` | Up to 64 CUA clicks/keys/drags/scrolls in 1 call (zero screenshots) |
| Live RPC planners | `terminal` | `["entities\|menu\|project\|next-hop\|ge-next\|bank-next\|poh-next\|dialogue-next\|travel-ui-next\|teleport-next\|quests\|quest-guide\|skills\|varbits\|wait", ...]` | Use `terminal entities --name X` in PoH instances; use `skills`/`varbits`/`quests` instead of screenshotting Diary/Skill tabs! |
| Write live checkpoint | `handoff` | `["checkpoint", "<concise markdown summary + next step>"]` | Updates `CHECKPOINT.md` cleanly on milestones & `[SUPERVISOR: DRAINING]` (no raw file tools needed!) |
| Text / prompt submit | `rs` | `["type", "text"]` then `["enter", "VAL", "--enter-title", "TITLE"]` | Use `type-amount` + `--withdraw-coins` strictly for Bank-X GP |
| Use item on object | `rs` | `["use-item-on-object", "--item", "ITEM", "--object", "OBJ_OR_ID"]` | Selects `Use <item>` then exact `Use <item> -> <obj>` menu row via RPC+CUA |
| Manifest GE shopping | `rs` | `["ge", "buy-next"]` / `["ge", "status"]` / `["ge", "collect-bank", "ID"]` | `ge prayer-status` checks live Prayer XP & bone remaining |

Valid `verified-click --until` predicates: `prompt_open`, `prompt_closed`, `ge_open`, `ge_closed`, `ge_draft_changed`, `ge_slot_changed`, `ge_filled`, `bank_open`, `bank_closed`, `menu_open`, `menu_closed`, `dialogue_open`, `dialogue_advance`, `selection`, `tile_moved` (alias `player_tile_changed`), `plane_changed`, `inv_delta`, `tick_advance`, `any_ui_delta`, `moving`, `idle`, `chat=<substr>`.

## Loop Playbooks

### 1. Travel & W330 PoH
- Check `terminal teleport-next "DEST"` first; compare `time_saved_s` vs tab/charge cost. Stay on **World 330**.
- For open walks: use `rs fast-step walk --dest X,Y,P --hop 14 --lead 5 --max-steps 20` (continuous multi-hop lookahead in 1 call; halts cleanly on doors/stairs/combat/safety instead of 1-hop-per-turn manual walking!).
- For doors/obstacles: check `next-hop` obstacle flag; open closed blocking door via `entities` + `verified-click` (or `rs use-object ID X Y P Open`).
- For camera control: middle-mouse `drag` rotates yaw (`{"action":"drag","button":"middle","from":[300,200],"to":[180,200]}`) and `scroll` zooms (`{"action":"scroll","direction":"down","amount":8}`).
- For W330 PoH: click House Board -> `terminal poh-next --altar --no-visit-last` -> click `enter_box` with `verified-click --until plane_changed`; inside instance use `terminal entities --name ...`, never `rs find-object`.

### 2. GE & Banking
- Manifest shopping: repeat `rs ge buy-next` (`draft_progress`/`posted`/`filled`) and reconcile with `rs ge status` + `rs ge collect-bank ID ...`. Preserves `>=12M GP` working capital and `<=100k GP` carried.
- Ad-hoc GE/Bank UI: prefer `rs fast-step ge ...` or `rs fast-step bank ...`, or inspect `terminal ge-next` / `terminal bank-next` `click_box` + `verified-click`.
- **Bank `Quantity: All` dedup**: When Bank `withdraw_mode="all"` (Quantity: All) is active, **1 left-click on ONE inventory slot deposits ALL copies of that item** (click 1 slot per unique item name — NEVER queue clicks on every slot of the same item!).
- Before GE Confirm: verify `ge.setup` (`active`, `offer_type`, `selected_item_id`, `offer_qty`, `offer_price`) and total cost vs liquid cash.

### 3. Questing & Dialogue
- **NEVER screenshot the Quest tab/journal first**: call `terminal quest-guide --name "QUEST"` (live varbit step-pointer + `missing_items` preflight + `safespot_tile`) or `terminal quests --name "QUEST"` (`NOT_STARTED`/`IN_PROGRESS`/`FINISHED` + `quest_scroll_lines`) via RPC.
- Prefer `rs fast-step dialogue --max-steps 8` (add `"--choose", "OPT_TEXT_OR_NUM"` when selecting an option; use `"--preset", "quest_name"` for F2P quests).
- Read dialogue state with `terminal dialogue-next` ONLY if the previous `click-npc` / `use-object` / `fast-step` result did not already include a live `"dialogue"` object (those tools now auto-attach compact `dialogue` whenever `open == true` on return — do not re-poll `dialogue-next` redundantly!). Advance `continue` panels with `Space` or `verified-click --until dialogue_advance`.
- **Pre-Arm Prayer before boss dialogues**: When a dialogue triggers immediate combat (e.g. Tourist Trap Mercenary Captain, quest bosses), turn Quick-Prayer ON *before* initiating dialogue and rush through with `Space` / `fast-step dialogue` (~2.8 prayer pts, 0% tick-1 hit vs 50–91% hit reactively). `combat_guard` holds prayer/potion clicks while dialogue is open.
- Verify quest steps via `terminal wait --until varbit_change=ID --timeout 8` or `inventory` / chat predicates (`--until chat=...`).

### 4. Skilling, Bankstand & Gathering
- Use `terminal bank-batch` + `pointer batch-steps` for clean bank withdraw/deposit bursts; verify inventory with `terminal inventory`.
- Use `terminal inv-next use|drop|equip --item NAME` to resolve exact loose/noted slot boxes (`slot_box`) and `verified-click --until inv_delta` / `selection`.
- Once an uninterrupted action loop (altar bones, cooking, mining, alching) is verified producing XP/yields, use `terminal wait --until tick=+20 --timeout 20` or `idle` instead of polling every tick.

### 5. Combat & Survival
- Check `terminal combat-next` and `player` HP/prayer/run before engaging; restock 2–3 substantial foods at banks (`<=0.0 kg` when questing).
- Use `pointer batch-steps` for 1-tick prayer + food + spec bursts (`click_box` entries up to 64 steps).
- Retreat early if food/prayer drops below safe buffer; after death, recover from grave marker immediately and verify items before resuming.
- **NPC & Player Attack Options (Policy B)**: Keep **`Player Attack Options = Hidden`** permanently. Keep **`NPC Attack Options = Always right-click`** for pickpocketing, quests, travel, and skilling (`0` accidental attacks + left-click `Pickpocket` without combat lockouts on surprise fights); switch to **`Left-click where available`** only for dedicated combat blocks (`>=15` kills: Slayer, NMZ, Burst/Chins) or rapid-switch bosses (Jad/Vorkath/SOTE/DT2). Never use `Hidden` for NPCs.

### Run Energy & Stamina Playbook
- Default quest/travel loadout: withdraw 1x `Extended stamina potion(4)` (already banked — check bank before buying!) or `Stamina potion(4)`; carry 2x for multi-leg routes longer than 350 tiles. Only restock at the GE when bank stock drops below 5. Do not grind Agility or Graceful early solely for run energy; train Agility only for quest prerequisites.
- When routing through W330 PoH for Portal Nexus (`osrs-term portal-nexus-next`), use the Ornate Rejuvenation Pool first whenever run is below 80% or HP/prayer is not full. It restores 100% run, HP, and prayer and cures poison for free.
- `combat_guard` auto-sips Stamina, Super Energy, or Energy at <=45% while moving. Do not spend LLM turns manually sipping unless run is critically low and auto-guard cannot act.
- **Navigation & Targeting Upgrades (Active)**: `click-npc` and `use-object` proactively check `next-hop` and auto-open up to 2 normal blocking doors/gates in 1 turn (do NOT manually pre-open normal doors unless `door_locked_or_dialogue` is returned). If `use-object` returns `unreachable_object` (`"I can't reach that!"`) on a door, **it is an interior door behind a closed exterior wall** — open the `reachable: true` exterior door from `next-hop` / `blocking_doors` FIRST instead of retrying the interior door! `fast-step dialogue` **always halts safely on multi-option choice menus** (default `25` steps, max `45`) — **NEVER pass `--max-steps 1..4`** on linear NPC dialogue; pass `--choose "option"` when known. `fast-step walk --arrive 0` auto-switches from Minimap to 3D Canvas (with anti-occlusion `"Walk here"`) on exact safespot/trigger tiles. `next-hop` automatically routes through unlocked Agility shortcuts (`osrs-term shortcuts`).
- **Random Events & XP Lamps**: When `Genie`, `Dunce` (Surprise Exam), or `Count Check` spawns near you out of combat, `Talk-to` immediately before it despawns (~2m) and **use the Genie Lamp / Book of Knowledge INSTANTLY** (unbankable; never stockpile!) on **Agility** (now) or **Slayer** (once Slayer >= 50). For `Sandwich lady` or `Quiz Master` out of combat, `Talk-to` promptly (read exact requested snack for Sandwich Lady). `Dismiss` zero-ROI events in 1 click.

## Never-Do List
1. **NEVER** pass bash/shell syntax (`$(...)`, `;`, `&&`, env vars) inside `game_call` `args`.
2. **NEVER** call `pointer left` / `pointer right` without a fresh receipt JSON path; prefer `rs verified-click --box ...` or `pointer click-box ...`.
3. **NEVER** use `rs find-object` inside instanced areas (e.g. PoH `x >= 6400`); always use `terminal entities --name ...`.
4. **NEVER** open OSRS Settings mid-task (optimal settings profile is already active).
5. **NEVER** call `game_image` blindly before checking `terminal` / `rs` RPC state (`entities`, `menu`, `dialogue`, `ge`, `bank`, `poh`).
