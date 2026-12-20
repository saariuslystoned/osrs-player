# Playbook: W330 Gilded Altar (Prayer 43 -> 70 / 70 -> 99)

Load only when actively training Prayer on a hosted W330 gilded altar (`COACH_SYNC` + `ROADMAP.md` §2). Never open OSRS Settings mid-run.

1. **Check Goal & Supplies**: Run `game_call(source="rs", args=["ge", "prayer-status"])` at the bank and after each altar load (252 XP per Dragon bone with both burners lit).
2. **Bank Prep**: Carry `<=100k GP` (unnoting costs 5 GP/bone at Phials), noted Dragon bones, Rimmington `Teleport to house` tab (or overland Rimmington), and `<=0.0 kg` prayer/travel gear.
3. **Unnote at Phials**:
   - Inspect noted Dragon bones via `terminal inventory` (check `noted: true`) -> select Use on noted slot -> `verified-click --box PHIALS_BOX --until dialogue_open` (or right-click `--button right --until menu_open` if occluded).
   - In Phials dialogue, run `rs fast-step dialogue --choose 3 --max-steps 1` (Exchange All).
4. **Enter Lit W330 PoH**:
   - Click House Advertisement Board -> `terminal poh-next --altar --no-visit-last` -> `rs verified-click --box ENTER_BOX --until plane_changed`.
   - Inside PoH (`x >= 6400`), **only** use `terminal entities --name Altar` (never `rs find-object`). Confirm both incense burners are lit.
5. **Offer Load**:
   - Identify **unnoted** Dragon bones (`id: 536, noted: false`) via `terminal inventory`.
   - Click Use on loose bone -> click Altar with `rs verified-click --box ALTAR_BOX --until inv_delta` (NEVER `--until menu_open` on a left-click!).
   - Once offering starts (`Use Dragon bones -> Altar` / XP drop observed), let the native loop run (`terminal wait --until idle --timeout 60` or `tick=+30 --timeout 25`).
6. **Repeat & Closeout**: Exit portal -> unnote at Phials -> return until target XP (`50,339` for 43, `737,627` for 70). Bank remaining bones & cash before leaving W330.
