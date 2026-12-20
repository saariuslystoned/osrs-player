# OSRS Master Account Roadmap (Simulation-Backed)

> **Player Reference**: Consolidated from verified `freerunescape` digital twin simulations (`account-mpc`, `travel-sim`, `movement-bench`, `max-cape-sim`, `combat-order-sim`, `gear-prog-sim`, `osrs-survival-sim-20261127`, `sim_prayer_level_roi.py`, `sim_ranged_roi.py`, `sim_ranged_3cape_timing.py`, `sim_all_skills_3cape.py`).
> **Account Profile**: P2P Funded Main (`~1.0M GP` liquid post-Bond renewal + `~1.55M GP/day` passive income target).
> **Objective**: `funded_ehp_net_positive` — **0h active money-making**, 100% EHP toward **Quest Cape + Achievement Diary Cape + Max Cape**, preserving **`>=500k GP` post-Bond cash floor** (keep Karambwans, Prayer potions, Extended staminas, and House/Varrock 1-click escape tabs stocked; scale GE reserve back up as passive income grows).

## 1. Standing Operating Rules

- **Economy (Profit-First Liquidity — `osrs-twin` Loop 2 Pareto: `85.88d`, `0.00h` Cash Detours)**: 0h active money-making. Keep **`>=500k GP` post-Bond cash floor** now (buy essential food/Karambwans, Prayer potions, Extended staminas, and 1-click House/Varrock escape tabs freely above `500k` — NEVER enter Ape Atoll or boss fights without Prayer pots + Karambwans + a 1-click escape tab!) and **let the reserve scale back up (`500k -> 12M -> 30M+`) as bank grows** alongside Birdhouse/Tree/Herb runs (`~1.55M+ GP/day` passive). Sequence **high-cash skills (Thieving/Plunder, Mining, early Hallowed Sepulchre `72->95`, Hunter/Herbiboar, Slayer)** *before* late buyables (own PoH `84` right after DS2, Construction `84->99` Mahogany tables, Herblore `70->99`, Chinning, Prayer `74->99` Ensouled heads) so bank hits `0.00h` cash detours. Keep `<=100k GP` carried on departure.
- **Travel (`W330` Max PoH)**: W330 POH is active. Use `Teleport to house` tabs (max PoH: Ornate Pool + Fairy Ring + Spirit Tree + Portal Nexus + Jewellery Box) + `Glory(6)`, `Dueling(8)`, `Games(8)`, `Wealth(5)`, `Necklace of passage(5)`, `Skills necklace(6)` (`11.6s/leg`, `-68.2%` travel time vs no-POH).
- **Prayer & Survival (`combat_guard.py T3++`)**:
  - **Quick-Prayers (`varbit 4102 == 16384`)**: Keep set to **`Protect from Melee` ONLY** (`drain=12`) through `43 Pray` questing/dungeons/bosses; at `70 Pray`, choose `Protect Melee` ONLY (AFK/budget) or `Protect Melee + Piety` (max XP/DPS). Keep `Protect Item` **OFF** in all PvM.
  - **Prayer Level Gate**: **STAY `43 Pray` now** (preserves cash floor; Piety unusable before `70 Def`). Burst `43->70` (`1.9h`, `8.16M GP` Dragon Bones) **RIGHT AT `65–70 Def`** (`-16.9h` E2E, saves `~7.1M GP` in Slayer prayer pots), then **`74` (Rigour right at `70 Rng` + MM2 *before* `70->92` chinning**, `+12%` chin XP/hr & `-11%` chin GP) -> `85` (Desert Elite) -> `99`.
  - **`combat_guard.py` T3++**: Dungeon (`y >= 6400`) & Boss-Room sticky ON; Overworld proximity pre-arm (`R=7`, hysteresis `+2`, auto-OFF after `N=10` safe ticks) + `drink_when_armed` (`pray_floor=18` default, adaptive `8` on Damis drain) + boss-table auto-overhead (`Protect from Missiles`/`Magic`/`Melee` without overwriting non-melee overheads) + dynamic burst-safe `hp_floor` + same-tick Karambwan combo-eat + 1-click low-HP/no-food emergency teleport + urgent CUA lock preemption. **HARD BAN on CUA prayer flicking** (`48–100%` lethal).
  - **Deferred Phase 2 Boss Telemetry (before Scurrius / TzTok-Jad / GM multi-style bosses)**: Expose read-only `npc.animation` and `projectiles[]` in `osrs-terminal` (`SnapshotBuilder.java` `/v1/entities`) and wire telegraph-reactive style switching into `combat_guard.py` (twin-proven `100.0%` kill / `0.0%` death on 3t Scurrius & 4t Jad telegraphs).
  - **Ring of Life vs Berserker Ring**: Wear `Ring of life` on `11–40 HP` non-combat/ambush-prone quests when ring slot isn't needed for DPS (remove for Glarial's Tomb); switch to **owned `Berserker ring` -> `Berserker ring (i)`** for melee DPS & `60+ HP` combat.
- **Weight**: Clamp worn weight to `<= 0.0 kg` for quests/travel (`Boots of lightness` + `Monk's robes` + `Ardy cloak 1` -> `Graceful` during Agil `40->70`).
- **Movement**: Continuous pre-arrival lookahead (`hop=14`, `run lead=3..5`, `walk lead=2..3`) -> `2.13x` faster than stop-and-go.
- **Magic & Fletching (0-Time)**: Rush `55 Magic` (High Alch + Teleports = `-12h` travel), then **0-Time High Alch `55->80`** + **0-Time Dart/Bolt Fletching** during Agility/quest running (`0.0h` E2E added!).
- **Defence (0-Time after 70)**: **NEVER train pure melee Defence after Lv 70.** Use **Defensive Ice Burst/Barrage (`80->99`)** (carries Def `70->93`), then **Longrange MM2 Chinning** to cap Def `99` (`0.0h` dedicated Def!).
- **Slayer (Hard Delay Gate)**: **NEVER train Slayer at low combat (stay Lv 1 in Phase 1/2).** Wait until `70/70/70` + `Piety` + `Fire Cape` + `Cannon` + `Burst/Barrage` (`-95h` saved: `~55k XP/hr` vs `~8k XP/hr`).
- **Ranged (Pre-Slayer `70->92` MM2 Longrange Peak — Saves `-6.9h` vs `75`-split & `-25.2h` vs early `99`)**: **STOP using bows/arrows at Lv 2** (`+50.7h` trap) and **SKIP Scurrius** (`+2.5h`, `+$19` API, high wipe risk). Ride **0h Quest XP (`2->33`)** -> `33->50` Mithril Darts @ Crabs (`1.7h`, AFK) -> `50->70` MSB(i) @ Crabs (`3.8h`, zero deaths) -> unlock **MM2 + `74` Prayer (Rigour)** -> **MM2 Longrange Red Chins `70->92` (STOP at `92` = `6.52M` XP!)** (pays `5.78M` FREE 1:1 Def XP, leaves `~0.3h` to `99` Def, `~0` post-99 waste!) -> crush **Fire Cape, Zulrah, DS2/DT2/SOTE at `92` + Rigour** (`~2.5x` fewer wipes) -> **`1->99` Slayer (Cannon + Venator Bow + Blowpipe)** passively finishes **`92->99` Ranged** (`~6.6M` XP)!

## 2. Strategy C — Optimal Interleaved 3-Cape DP (Quest + Diary + Max Cape, Saves `-86h` vs QC-First)

> **Current Live Anchor (2026-11-29)**: `24` Quests Finished (`Biohazard`, `Nature Spirit`, `Waterfall`, `Tree Gnome Village`, `Fight Arena`, `Imp Catcher`, `Witch's House`, `Doric's`, `Vampire Slayer`, `Knight's Sword`, `Tourist Trap`, `Grand Tree`, `Druidic Ritual`, `Client of Kourend`, `Priest in Peril`, `Plague City`, etc.). Live stats: `Atk 45, Str 30, Def 14, HP 28, Pray 43, Mag 21, Rng 2, Agil 32, Smith 29, Mine 20, Thiev 19, Craft 17, Cook 10, Fletch 10, RC 5, Herb 3, WC 2, Fish/FM/Slay/Farm/Hunt/Con 1`. **W330 POH active**, `259` House tabs, `17x4` Extended stamina, `14x4` Prayer pots, `253` Monkfish, `200` Karambwan, `Rune scimitar`, `Berserker ring`, `Obsidian cape`, `12M GP` liquid.
> **Macro Rule**: Do **NOT** run all 165 quests end-to-end first (`+86h` slower). Execute **Unlock-Core quests (~60 total) + Time-Gated/HP-Window Unlocks** -> **High-ROI Diaries & Multipliers** -> **High-Speed Combat/Slayer** -> **Crush GM Bosses & Filler Quests at 95+ Combat** -> **Finish Remaining Elites & 99s**.

### Phase 1 (NOW -> ~45h): Unlock-Core Quests + Stage-1 Diaries + Low-HP / Passive Clocks
1. **Stage-1 Diaries (Finish Ardy Easy NOW)**: **Ardougne Easy** (`Ardougne cloak 1`, `+6.1h` ROI: unlimited Monastery altar + Fairy Ring tele) + **Varrock Medium** (`+3.2h` direct GE tele) + **Lumbridge Medium** (`+1.8h`).
2. **Forester's Campfire `33->50 FM` (DT1 prereq, `~0.8h`, `15k gp`)**: Light 1 log then add logs to the **Forester's Campfire** (`100%` full XP/log, 1 click + Space = 27 logs AFK `97s`, `-91%` clicks & `-44%` API vs line-burning). **DO NOT do Wintertodt in Phase 1** — post-Oct 2024 Warmth rework removed HP scaling; defer Wintertodt to **Phase 3 (`65-80+` skills)** for `2.4x` crate GP (`+9.4M` extra)!
3. **START PASSIVE FARMING CLOCK (`-101h` E2E)**: Quests `1->34` (`0h`: `Fairytale I`, `Forgettable Tale`, `Garden of Tranquillity`) -> begin **5-min daily Tree / Fruit Tree / Hardwood runs** immediately (`~1.5M` effective XP/hr).
4. **START PASSIVE BIRDHOUSE CLOCK (`-52h` + `+18M GP`)**: Rush **`Bone Voyage`** (`100 Kudos`) -> start **90-sec Birdhouse runs every 50m** (`Hunter 9->80` passively) + unlock Sulliuscep Fossils (`120k` free RC lamps).
5. **Ranged 0h Quest Skip + Magic 55**: Run `Shadow of the Storm` (`10k` lamp -> Ranged), `Death to the Dorgeshuun`, `Big Chompy`, `Horror from the Deep`, `Animal Magnetism` (**Ava's** + **Lv 33 Ranged for `0h` grind**); push **`55 Magic`** for High Alch + Teleports.
6. **Monkey Madness I** (`W330 PoH`, `Superantipoison(4)`, `Protect Melee` -> `~49 Atk / 39 Str / 39 Def / 37+ HP`, Dragon Scimitar unlock at 60 Atk) — **NO HP freeze needed** (post-2024 Wintertodt uses Warmth meter)!
7. **Lost City (`31 Craft / 36 WC`) -> Fairytale I -> start Fairytale II** (**Fairy Rings** unlocked!).
8. **Desert Treasure I** (**Ancient Magicks** — Ice Burst/Barrage unlocked) + **Recipe for Disaster** (**Barrows Gloves**, `+10.56h` ROI).

### Phase 2 (~45h -> ~160h): Training Multiplier Quests + Stage-2 Diaries
- **Kandarin Hard** (`+3.4h` Seers bank tele before `60->70` Agil) -> **70 Agility** (finishes Graceful passively + unlocks Taverley Pipe).
- **Skill Multiplier Unlocks**: `Family Crest` (**Goldsmith Gauntlets** `2.5x` Smithing XP = `350k/hr` Blast Furnace), MLM **Coal Bag** (doubles Blast Furnace speed), `Sea Slug` + `Fishing Contest` (`1->29` Fish `0h`) -> **Barbarian Fishing** (`~1.1M` free Agil + `~1.1M` free Str XP), **GOTR** (Raiments `+60%` runes), **Ardougne Medium** (`+10%` Pickpocket for Knights).
- **Song of the Elves** (Prifddinas) + **Monkey Madness II** (Chinning/Bursting tunnels!) + **Sins of the Father** (Hallowed Sepulchre `72k/hr` Agil!).
- **Morytania Hard** (`+4.8h` Bonecrusher/+50% Slayer Tower) + **Karamja Hard** (`+3.5h` Duradel tele) + **Fremennik Hard** (`+2.9h` Trollheim shortcut).

### Phase 3 (~160h -> ~450h): High-Speed Combat & Slayer Engine
- `NMZ/Obsidian` -> **`65–70 Def` triggers `43->70 Prayer` (`Piety`)** + `Dragon Defender` -> **`74 Prayer` (`Rigour`) right at `70 Ranged` + MM2** -> **MM2 Longrange Red Chins `70->92` Ranged (STOP at `92`! Banks `5.78M` FREE Def XP, avoids `6.6M` post-99 Slayer waste!)** -> **Crush `Fire Cape` + `Western Hard` (Zulrah) at `92` Ranged + Rigour** -> **Duradel Slayer** (`1->99`, with Stage-2/3 Diary perks + **Defensive Ice Burst/Barrage `99 Magic`**, finishing **`92->99` Ranged** via Cannon/Venator/Blowpipe + **`99` Def** passively!).

### Phase 4 (~450h -> ~510h): Crush Grandmaster Bosses + Quest Cape + Lumbridge Elite
- At `95+` Combat + Max Gear, steamroll **DS2 / DT2 / WGS / Night at the Theatre** (`0` deaths, `-14h` vs min-stat attempts) + sweep remaining ~95 filler quests at high Agility / W330 PoH -> **QUEST CAPE** + **Lumbridge Elite** (`+4.5h`, zero Dramen staff ever!).
- Push **Construction** (`70` SOTE -> `83` -> `99`) and **Herblore** (`70` SOTE -> `99`) only once bank `>40M GP` (W330 PoH stays free until late Phase 4).

### Phase 5 (~510h -> 1,399h): Remaining Elite Diaries + Slow 99s -> Diary Cape + Max Cape
- **Cashflow Order (`osrs-twin` Loop 2 `85.88d` Pareto)**: Run profit-positive skills (**Thieving, Mining, early Sepulchre `72->95`, Hunter/Herbiboar**) *ahead* of final buyable 99s (**PoH `84` post-DS2 -> Mahogany tables `99`, Herblore `90->99`, Prayer `99` Ensouled heads, Crafting `85->99`**) so passive + skilling GP funds Max Cape with `0.00h` cash detours, enabling fast **Lava RC** and **1t Karambwans (35->99)**!
- Complete `Kourend`, `Ardougne`, `Desert` (`85 Pray`), `Fremennik`, `Varrock` Elites right before their matching 99s; funnel **ALL 48 Antique Lamps (`900k XP` = `16.4h`) + Fossil Lamps (`120k XP`)** into **Agility #1 -> Runecraft #2** -> finish remaining 99s!

## 3. Combat Skill-Order Staircase (Exact DP)

Quest Cape combat (`75/75/70/P70/R75/M75`): **`49.28h`** (saves `48.45h` vs naive).
Max Combat (`99s + P74`): **`329.13h`** (saves `431.19h` vs naive).

1. `Pray 9->43` (**DONE**, `52,485 XP`). Stay `43` until `65–70 Def`.
2. **Quest Rockets**: `Waterfall`, `Tree Gnome Village`, `Fight Arena`, `Witch's House`, `Vampire Slayer`, `Tourist Trap`, `Grand Tree` (**DONE**); run `Monkey Madness I` + `Holy Grail` anytime -> **`~50 Atk / 45 Str / 45 Def / 39+ HP`**.
3. `Str 45->55` (Rune scimitar; SKIP 6.48M Granite hammer!) -> `Atk 50->60` (`+16.2%` DPS, DScim/Obby) -> `Def 45->60` -> `Str 55->60` (Full Obsidian online).
4. `Str 60->75` (crosses `Atk+Str >= 130` -> **Dragon Defender**) -> `Def 60->70` -> **`Pray 43->70` RIGHT HERE** (`1.9h`, Gilded Altar + `King's Ransom`, **Piety** activates immediately, `-16.9h` E2E!).
5. Keep **Str 15-25 levels ahead of Atk** on low-Def training (`60/75 -> 65/80 -> 70/95`). Exception: take `Atk 70->75` early for high-Def Quest Cape bosses/Slayer/Vyres w/ **Osmumten's Fang** (`+26.5%` DPS vs Whip).
6. `Ranged 2->33` (Quests `0h`) -> `33->50` Mithril Darts @ Crabs (`1.7h`) -> `50->70` MSB(i) @ Crabs (`3.8h`) -> **MM2 + `74 Pray` Rigour** -> **MM2 Longrange Red Chins `70->92` (STOP at `92`! Pays `5.78M` FREE Def XP)** -> **Fire Cape + Zulrah + GM Bosses** -> **`92->99` passively via `1->99` Slayer** (Cannon + Venator Bow + Blowpipe).
7. `0-Time High Alch (55->80)` -> **Defensive Burst/Barrage (`80->99`)** (`70->93` Def) + **`70->92` MM2 Longrange Red Chins** (`5.78M` Def XP -> finishes `99` Def with `~0.3h` left!).
8. `Def 75->80` (Faceguard + Ferocious) -> `Atk 70->80` (**Ghrazi Rapier** beats Obsidian) -> `Str 95->99` -> `Atk 80->99`.

## 4. Gear Upgrade Stage Stops (Saves `+64.19h` Net)

- **Stage 0 (Current, `45 Atk / 30 Str / 14 Def / 43 Pray / 2 Rng`)**:
  - *Already Owned in Bank / Equipped (DO NOT RE-BUY)*: **`Rune scimitar`**, **`Berserker ring`**, **`Obsidian cape`**, `Monk's robes`, `Holy blessing`, `Amulet of strength`, `Amulet of glory(6)`, `Combat bracelet(6)`, `Boots of lightness`.
  - *Quest/Travel (`<= 0.0 kg`, `+15` Pray)*: `Boots of lightness`, `Monk's robes`, `Ardougne cloak 1` (`Obsidian cape` for melee/def), `Glory(6)`, `Combat bracelet(6)`, `Holy blessing`, `Ring of life` (early quests) / `Berserker ring` (melee DPS).
- **Stage 1 (`50/45/45/P43`)**: Owned `Rune scimitar` (SKIP `6.48M` Granite hammer!), **`Berserker ring (i)`** (imbue owned ring at PvP Arena, 45m), `Amulet of fury`, `Ardougne cloak 1`, `Barrows gloves` (via RFD).
- **Stage 2 (`60/60/60`)**: **Full Obsidian + Berserker necklace + `Toktz-xil-ak`** (`79.7k XP/h` — beats DScim in NMZ `60->80`).
- **Stage 3 (`Atk+Str >= 130`, `60/75/70/P70`)**: **`Dragon defender` + `Piety` + `Fire cape`** (`105.3k XP/h`).
- **Stage 4 (`75/80/75/P70` QC / High-Def)**: **`Osmumten's fang`** (`14M`, `+26.5%` high-Def DPS) + `Torture` + `Primordials`.
- **Stage 5 (`80/95/80/P70`)**: **`Ghrazi rapier` + `Faceguard` + `Ferocious gloves` + `Bandos`** (`137.3k XP/h`, buy when liquid).
- **Stage 6 (Ranged `33->99`)**: `Ava's + Mithril Darts` @ Crabs (33) -> `MSB(i)` @ Crabs (50->70, skip Scurrius) -> **`74` Rigour + MM2 Longrange Red Chins (`70->92` STOP)** -> `Blowpipe + Anguish + Assembler` (`Fire Cape` & Bosses @ 92) -> **`Venator Bow + Cannon + Blowpipe`** (`92->99` passively during Slayer).
- **Stage 7 (Magic `35->99`)**: `Chaos gauntlets` (35) -> `Occult + MA2 Cape + Tormented + Ancient staff` (70) -> `Trident` (75) -> `Virtus + Kodai + Elidinis' ward` Defensive Barrage (94).
- **Stage 8 (Post-99 Luxury)**: `Torva + Ultor + Avernic + Infernal` (`BUY_WHEN_LIQUID` only).

## 5. Untradeable & Outfit ROI (Stop vs Skip)

- **MUST STOP NOW**: `Boots of lightness` (**DONE**), `Ardougne cloak 1` (`+6.10h`), imbue owned `Berserker ring -> (i)` (`+10.73h`).
- **STOP AT STAGE**: `Barrows gloves` (`+10.56h`), `Dragon defender` (`+7.50h`), `Graceful` (`+7.00h` passive Agil `40->70`), `Rogue's` (`+5.00h`), `Fire cape` (`+3.70h`), `Ava's Acc->Ass` (`+2.84h`), `Lumberjack` (`+2.58h`), `Occult` (`+1.90h`), `MA2 Cape` (`+1.21h`), `Pyromancer` (`+0.95h`, passive during Wintertodt).
- **BUY WHEN LIQUID**: `Osmumten's fang` (`+12.58h`), `S5 Rapier Bundle` (`+6.85h`).
- **SKIP (Negative ROI on funded P2P — saves `15.86h`! Only do for Diary/Clue)**:
  - `Fighter torso` (`-2.16h` — Kandarin Elite only)
  - `Prospector kit` (`-6.59h` — Falador Hard only)
  - `Elite Void Range` (`-6.90h` — Western Hard / ToB only)
  - `Angler's outfit` (`-0.21h` — Master clue only)

## 6. Achievement Diary Cape (All 48 Tiers — Staged DP Saves `-69.3h` vs Last)

- **Rule**: NEVER defer Diaries until after Max Cape (`+32.1h` wasted vs `-37.2h` net faster when staged!). Funnel **ALL 48 Antique Lamps (`900,000 FREE XP` = `16.4h` saved)** into **Agility #1 -> Runecraft #2** before hitting 99.
- **Stage 1 (Early Quest Cape — NOW)**: `Ardougne Easy` (`+6.1h` Monastery altar + Fairy Ring), `Varrock Medium` (`+3.2h` direct GE tele), `Lumbridge Medium` (`+1.8h`).
- **Stage 2 (Pre-60 Agil & Pre-Slayer)**: `Kandarin Hard` (`+3.4h` Seers bank tele before 60->70 Agil), `Morytania Hard` (`+4.8h` Bonecrusher / +50% Slayer Tower), `Karamja Hard` (`+3.5h` Duradel tele), `Fremennik Hard` (`+2.9h` Trollheim shortcut).
- **Stage 3 (Post-QC / Pre-99 Combat & Hunter)**: `Western Hard` (`+5.2h` private Red Chins), `Lumbridge Elite` (`+4.5h` zero Dramen/Lunar staff), `Kourend Hard` (`+2.4h` Ash Sanctifier), `Falador Hard` (`+1.9h`), `Wilderness Hard` (`+1.4h`).
- **Stage 4 (Pre-99 Slow Skills + Remaining Elites)**: `Kourend Elite` (`+3.6h` +10% Blood RC), `Ardougne Elite` (`+3.1h` +10% Pickpocket), `Desert Elite` (`+2.8h` Nardah Statue), `Fremennik Elite` (`+2.2h`), `Varrock Elite` (`+1.5h`) -> sweep remaining tiers for Diary Cape.

## 7. Staged Agility & Shortcut Plan (`+7.39h` Shortcut ROI, Zero Wasted Early Grind)

- **Run Energy**: Withdraw `1x Extended stamina potion(4)` from bank (`17x4` banked; `combat_guard` auto-sips at `<=45%` while moving). NEVER grind Agility/Graceful early solely for run energy.
- **Stage 0 (NOW, `0.0h` grind)**: `osrs-terminal` automatically routes unlocked Agility shortcuts (`5` Falador Wall, `11` Draynor Wall, `21` Varrock GE Underwall Tunnel, `26` Falador North Tunnel, `32` Ardougne Log Balance).
- **Stage 1 (`32->40`, `0.1h` grind)**: Ride `18.8k` FREE Quest XP (Recruitment Drive, Fremennik Trials, Underground Pass, Icthlarin's, Troll Romance).
- **Stage 2 (`40->51`, `3.2h` Canifis)**: Train ONLY right before Regicide; eat `+5` Summer Pie for `56` Regicide + `51` Edgeville Pipe (~55% Graceful).
- **Stage 3 (`56->70`, `11.5h` Seers Rooftop w/ Kandarin Hard)**: After Regicide/Sins/MM2 (`+53.7k` FREE XP), jump straight to Seers (`55k/hr`) -> hits `70` SOTE + Taverley Pipe + finishes Graceful passively.
- **Stage 4 (`70->81`, `24.7h` Sepulchre F3 / Pollnivneach)**: Pre-Slayer -> unlocks Slayer Tower `71`, Trollheim `73`, Taverley Strange Floor `80`, Fremennik Crevice `81`.
- **Stage 5 (`81->99`)**: Rellekka -> Ardougne / Sepulchre F5 after Kandarin/Ardy/Desert diaries.

## 8. All-23-Skills Timing, Quest-Skips & Hidden Efficiencies (`-1,188.9h` Saved)

| Skill | Q-Skip (`0h`) | Best Phase | Hard Rule / Hidden Efficiency |
|---|---|---|---|
| **Farming** | `1->34` | **P1 NOW** | Start 5-min daily Tree/Fruit Tree/Hardwood runs immediately (`-101h` vs Tithe) |
| **Firemaking** | `1->20` | **P1 (50)->Late** | **Forester's Campfire** (`100%` XP/log, `97s` AFK) to `50` -> **defer Wintertodt (`65->99`) to late game** (`2.4x` scaled crate GP; post-2024 Warmth ignores HP!) |
| **Hunter** | `1->27` | **P1 NOW** | Rush `Bone Voyage` -> 90s Birdhouse runs every 50m (`-52h`, `+18M GP`, Fossil lamps) |
| **Magic** | `21->38` | **P1 (55)->P3** | Rush `55` (Alch+Teles), then 0-time Alch + Defensive Burst/Barrage Slayer to 99 |
| **Ranged** | `2->33` | **P2 (70)->P3 (92)** | Stop bowing @ Lv 2, skip Scurrius; Quests `0h` -> Crabs `33->70` -> MM2+Rigour -> **Longrange Red Chins `70->92` (STOP)** -> Fire Cape/Bosses -> Slayer finishes `92->99` (`-6.9h`) |
| **Prayer** | `43->48` | **P3 @ 65 Def** | Stay `43` now (protects cash floor); burst `70` Piety @ `65 Def` (`-16.9h`), `74` Rigour @ **`70 Rng` + MM2** (before `70->92` chins) |
| **Slayer** | `1->25` | **P3 ONLY** | **NEVER train early!** Wait for `70/70/70` + Piety + Fire Cape + Cannon + Burst (`-95h`) |
| **Defence** | `14->45` | **P3/P4 (0h)** | `0.0h` dedicated post-70: Def-Burst Slayer (`70->93`) + Longrange MM2 Chins (`93->99`) |
| **Fletching** | `10->25` | **P2-P5 (0h)** | `0.0h` E2E: fletch Darts/Bolts during Agility & quest travel |
| **Runecraft** | `5->33` | **P4/P5 (Lavas)** | Lamps go **Agility #1 -> Runecraft #2**; once funded, run **Lava runes** to 99 for wall-clock speed (`osrs-twin` Loop 2) |
| **Fishing** | `1->29` | **P2 (Barb)** | `Sea Slug` + `Fishing Contest` (`0h`) -> Barbarian Fishing gives `~1.1M` free Agil + `~1.1M` free Str |
| **Mining / Smith** | `37 / 35` | **P2 (BF)** | MLM **Coal Bag** + `Family Crest` **Goldsmith Gauntlets** (`2.5x` XP = `350k/hr` Blast Furnace) |
| **Woodcutting** | `2->36` | **P2 (Fossil)** | Quests `0h` -> Sulliusceps (`100k/hr` + Fossil lamps) -> Teaks / Redwoods |
| **Thieving** | `19->30` | **P2 (Ardy)** | `Ardougne Medium` (`+10%`) + Dodgy Necklaces + Shadow Veil -> Ardy Knights / Pyramid Plunder |
| **Cook / Craft** | `32 / 35` | **P2 / P3** | **1-tick Karambwans straight from 35 Cooking (`35->99`)**; Battlestaves -> Black d'hide Crafting |
| **Herb / Con** | `31 / 22` | **Post-DS2 / P5** | Keep W330 PoH free until **own PoH `84` right after DS2** -> **Mahogany tables `84->99`** & Herblore funded by late profits |

## 9. Threshold-Gated Granular Buildouts (B4 — Saves `-216.3h` & `-$126` Bank API, `0` GE Tax)

- **ALWAYS pull before departure** (`rs fast-step bank --loadout --keep`, see `SHOPPING.md` for Phase-1 kits):
  - Exact `terminal quest-guide --name "QUEST"` `preflight_items` (`18s` setup saves `2.8m` mid-quest detour).
  - Region-exact teleport pack (`12s` setup, break-even `55s`).
  - Major skilling boosters (`Goldsmith`/`Ice gloves`, `Coal bag`, `Dodgy necklace`, `Magic secateurs`, `Raiments`, `8s` setup, break-even `20s`).
- **Threshold-gated swaps**:
  - Banked combat-style BiS (`Fang`/`Burst`/`Chins`/`Obsidian`): swap **ONLY if fight/block `> 2m`** (skip for 15s quest mobs!).
  - Skilling outfits (`+2.5%` XP: `Pyromancer`, `Lumberjack`): equip **ONLY if session `> 5m`**.
- **NEVER buy & resell niche gear at GE per task** (`2%` GE tax loses `25.8M GP` across 3-Cape; keep owned staples banked).
