import {execFile} from 'node:child_process';
import {appendFileSync, mkdirSync, readFileSync, writeFileSync} from 'node:fs';
import {dirname, join} from 'node:path';
import {homedir} from 'node:os';
import {promisify} from 'node:util';

const execFileAsync = promisify(execFile);

export const RS_COMMANDS = [
  'sense','mark','wait','dialogue','state','pray','cast','autocast','interact','aim','use-stairs','use-object','use-item-on-object',
  'menu-row','click-box','batch-steps','verified-click','click-npc','pickpocket','fast-step','find-object','object',
  'traverse','history-object','route','type','type-amount','enter','ge','offers',
  'ledger','admit','world-route','quest-dag','puzzle','runner','driver'
];
const TERMINAL_COMMANDS = [
  'player','dialogue','dialogue-next','menu','entities','project','wait','next-hop',
  'inventory','equipment','inv-next','object-next','ge','ge-next','ge-batch','ge-reprice',
  'bank','bank-next','bank-batch','poh','poh-next','travel-ui','travel-ui-next',
  'farming','farm-next','shop','shop-next','clue','clue-next','modals','modal-next',
  'makex','makex-next','spells','spell-next','prayer','prayer-next','loot-next',
  'combat-next','teleport-next','portal-nexus-next','shortcuts','quests','quest-guide','diaries','status',
  'varbits','vars','skills'
];
const POINTER_COMMANDS = ['observe','npc-menu','npc-talk','npc-aim','tile-aim','menu-row','left','right','right-drag','click-box','batch-steps'];
const RS_SET = new Set(RS_COMMANDS);
const TERMINAL_SET = new Set(TERMINAL_COMMANDS);
const POINTER_SET = new Set(POINTER_COMMANDS);
export const GAME_CALL_SOURCES = ['rs', 'terminal', 'pointer', 'handoff', 'roadmap'];
export const HANDOFF_ARGS = [
  [],
  ['osrs-play'],
  ['playbooks/gilded-altar'],
  ['.agents/skills/osrs-play/SKILL.md'],
  ['osrs-interaction'],
  ['.agents/skills/osrs-interaction/SKILL.md'],
  ['osrs-movement'],
  ['.agents/skills/osrs-movement/SKILL.md'],
  ['osrs-ge-shopping'],
  ['.agents/skills/osrs-ge-shopping/SKILL.md'],
  ['osrs-ge-shopping'],
  ['osrs-prayer'],
  ['.agents/skills/osrs-prayer/SKILL.md'],
  ['gilded-altar'],
  ['playbooks/gilded-altar.md'],
];
const GAME_CALL_USAGE = 'Usage: game_call source=rs|terminal|pointer|handoff|roadmap args=[...]';

export function validateGameCall(source, args) {
  if (!GAME_CALL_SOURCES.includes(source) || !Array.isArray(args)) return GAME_CALL_USAGE;
  if (source === 'handoff') {
    if (args.length === 2 && args[0] === 'checkpoint' && typeof args[1] === 'string' && args[1].trim().length > 0) {
      return '';
    }
    if (!HANDOFF_ARGS.some(allowed => allowed.length === args.length && allowed.every((arg, i) => arg === args[i]))) {
      return 'Usage: game_call source=handoff args=[]|["osrs-play"]|["playbooks/gilded-altar"]|["checkpoint","<summary>"]';
    }
  }
  return '';
}

const DEFAULT_COMPACT_WARN_TURN = 100;
const DEFAULT_AUTO_COMPACT_TURN = 115;
const DEFAULT_COMPACT_URGENT_TURN = 120;
const DEFAULT_HARD_ROTATE_TURN = 0;
const DEFAULT_COMPACT_COOLDOWN_TURNS = 15;
export const ROTATE_EXIT_CODE = 75;
export const GOAL_PAUSED_EXIT_CODE = 76;
export const DRAIN_EXIT_CODE = 0;
const MAX_COMPACT_LIST_ITEMS = 25;
const DEFAULT_COMPACT_INSTRUCTIONS =
  'Preserve current OSRS quest/task goal, exact CHECKPOINT.md progress, player tile, HP/prayer/dose state, active blockers, and immediate next action.';
export const SUPERVISOR_DRAINING_DIRECTIVE =
  '[SUPERVISOR: DRAINING FOR SCHEDULED BREAK — finish current safe action, teleport/walk to safe overworld area (in_combat=False, y < 6400), close bank/dialogue, update CHECKPOINT.md with exact next step, and EXIT cleanly immediately!]';

export function readSupervisorFenceState(
  schedulePath = process.env.OSRS_SCHEDULE_STATE_PATH ??
    join(homedir(), 'Developer/_machine-runs/osrs-pi-player/schedule_state.json'),
  workerToken = process.env.OSRS_WORKER_TOKEN ?? '',
) {
  try {
    const raw = readFileSync(schedulePath, 'utf8');
    const parsed = JSON.parse(raw);
    if (parsed && typeof parsed === 'object') {
      const draining = parsed.state === 'DRAINING';
      const dispatchFenced = parsed.dispatch_fenced === true;
      const expectedToken = typeof parsed.worker_token === 'string' ? parsed.worker_token.trim() : '';
      const myToken = typeof workerToken === 'string' ? workerToken.trim() : '';
      const tokenMismatch = Boolean(myToken && expectedToken && myToken !== expectedToken);
      const fenced = draining || dispatchFenced || tokenMismatch;
      return {
        fenced,
        draining,
        dispatchFenced,
        tokenMismatch,
        directive: fenced ? SUPERVISOR_DRAINING_DIRECTIVE : '',
        reason: tokenMismatch
          ? 'worker_token_mismatch'
          : (dispatchFenced ? 'dispatch_fenced' : (draining ? 'draining' : '')),
      };
    }
  } catch {
    // Missing, unreadable, or corrupt schedule_state.json -> fail silent/read-only.
  }
  return {fenced: false, draining: false, dispatchFenced: false, tokenMismatch: false, directive: '', reason: ''};
}

export function readSupervisorDrainDirective(
  schedulePath = process.env.OSRS_SCHEDULE_STATE_PATH ??
    join(homedir(), 'Developer/_machine-runs/osrs-pi-player/schedule_state.json'),
  workerToken = process.env.OSRS_WORKER_TOKEN ?? '',
) {
  return readSupervisorFenceState(schedulePath, workerToken).directive;
}

export function createLoopWatcher(options = {}) {
  const windowMs = Number(options.windowMs ?? 60_000);
  const nowFn = options.nowFn ?? (() => Date.now());
  let walkStuckTs = [];
  let doorLockedTs = [];
  const prune = (arr, now) => arr.filter(t => now - t <= windowMs);
  return {
    reset() {
      walkStuckTs = [];
      doorLockedTs = [];
    },
    observe(source, args, rawOut) {
      const now = nowFn();
      walkStuckTs = prune(walkStuckTs, now);
      doorLockedTs = prune(doorLockedTs, now);
      const out = typeof rawOut === 'string' ? rawOut : '';
      const low = out.toLowerCase();
      const cmd = Array.isArray(args) ? args.join(' ').toLowerCase() : '';
      const isWalkStuck =
        low.includes('no_distance_progress') ||
        (low.includes('"status":"stuck"') && low.includes('"mode":"walk"'));
      const isDoorLocked =
        low.includes('"status":"door_locked"') ||
        low.includes('"locked_door_chat":true') ||
        low.includes('securely closed') ||
        low.includes('door is locked') ||
        low.includes("it's locked") ||
        low.includes("won't budge");
      if (isDoorLocked) {
        doorLockedTs.push(now);
        if (doorLockedTs.length >= 2) {
          return `[LOOP_WATCHER: ${doorLockedTs.length} locked-door rejections in 60s — that door is LOCKED. Do NOT retry it; route around the building or take 1 game_image.]`;
        }
        return '';
      }
      if (isWalkStuck) {
        walkStuckTs.push(now);
        if (walkStuckTs.length >= 3) {
          return `[LOOP_WATCHER: ${walkStuckTs.length} walk_stuck loops in 60s — STOP retrying the same path! Take 1 game_image or pick a wide detour waypoint around the obstacle/building.]`;
        }
        return '';
      }
      if (
        (source === 'rs' && cmd.startsWith('fast-step walk') && (low.includes('"status":"completed"') || low.includes('"status":"arrived"'))) ||
        (source === 'terminal' && cmd.startsWith('next-hop') && low.includes('"status":"arrived"'))
      ) {
        walkStuckTs = [];
      }
      return '';
    },
  };
}

export function extractSeenFromOutput(raw) {
  if (typeof raw !== 'string' || !raw.trim().startsWith('{')) return [];
  try {
    const d = JSON.parse(raw);
    const names = [];
    for (const key of ['npcs', 'objects', 'inventory', 'items', 'entries']) {
      const arr = d?.[key];
      if (!Array.isArray(arr)) continue;
      for (const it of arr.slice(0, 4)) {
        const nm = typeof it === 'object' ? (it?.name ?? it?.target ?? it?.option) : null;
        if (typeof nm === 'string' && nm.trim() && !names.includes(nm.trim())) {
          names.push(nm.trim().slice(0, 28));
        }
      }
    }
    return names.slice(0, 4);
  } catch {
    return [];
  }
}

export function classifyStage0Intent(source, args) {
  const src = String(source ?? '').trim().toLowerCase();
  const a0 = Array.isArray(args) && args.length > 0 ? String(args[0] ?? '').trim().toLowerCase() : '';
  const a1 = Array.isArray(args) && args.length > 1 ? String(args[1] ?? '').trim().toLowerCase() : '';
  if (src === 'game_image') return 'vision';
  if (src === 'handoff' || src === 'roadmap') return a0 === 'checkpoint' ? 'checkpoint' : 'handoff_read';
  if (src === 'terminal') {
    if (a0 === 'dialogue-next' || a0 === 'dialogue') return 'dialogue';
    if (a0 === 'wait') return 'wait';
    return 'read_only';
  }
  if (src === 'rs') {
    if (a0 === 'runner') {
      if (a1 === 'start') return 'runner_start';
      if (a1 === 'await') return 'runner_await';
      if (a1 === 'poll') return 'runner_poll';
      return 'runner_control';
    }
    if (['fast-step','interact','use-object','use-item-on-object','click-npc','pickpocket','pray','cast','autocast'].includes(a0)) {
      return 'compiled_macro';
    }
    if (['verified-click','click-box','batch-steps','menu-row'].includes(a0)) return 'raw_click';
    if (['ledger','admit','world-route','quest-dag','puzzle','driver','state','sense'].includes(a0)) return 'read_only';
    return 'rs_other';
  }
  if (src === 'pointer') return 'raw_click';
  return 'other';
}

export async function fetchAtomicLedgerBundle(rootDir = process.cwd()) {
  if (process.env.OSRS_DISABLE_LEDGER_BUNDLE === '1') return {line: '', tick: null, ledgerVersion: null};
  try {
    const scriptPath = join(rootDir, 'tools', 'ledger_bundle.py');
    const {stdout} = await execFileAsync('python3', [scriptPath, '--format', 'line', '--with-nearby'], {
      timeout: 1500,
      maxBuffer: 64 * 1024,
    });
    const line = String(stdout ?? '').trim();
    if (!line.startsWith('[LEDGER_BUNDLE')) return {line: '', tick: null, ledgerVersion: null};
    const vm = /\bv=(\d+)/.exec(line);
    const tm = /\bt=(\d+)/.exec(line);
    return {
      line,
      ledgerVersion: vm ? Number(vm[1]) : null,
      tick: tm ? Number(tm[1]) : null,
    };
  } catch {
    return {line: '', tick: null, ledgerVersion: null};
  }
}

export function recordStage0TurnTelemetry({source, args, elapsedMs, ok = true, tick = null, ledgerVersion = null, out = ''}) {
  if (process.env.OSRS_DISABLE_STAGE0_TELEMETRY === '1') return;
  try {
    const logPath =
      process.env.OSRS_STAGE0_TELEMETRY_LOG ??
      join(homedir(), 'Developer/_machine-runs/osrs-pi-player/stage0_turn_telemetry.jsonl');
    mkdirSync(dirname(logPath), {recursive: true});
    const a0 = Array.isArray(args) && args.length > 0 ? String(args[0]) : '';
    const a1 = Array.isArray(args) && args.length > 1 ? String(args[1]) : null;
    const rawOut = String(out ?? '');
    const verifiedProgress =
      /"status"\s*:\s*"(completed|arrived)"/i.test(rawOut) ||
      /"terminal"\s*:\s*true/i.test(rawOut) ||
      /"ok"\s*:\s*true[^}]{0,120}"(verified_by|steps_executed|casts)"/i.test(rawOut);
    const rec = {
      schema: 'osrs.stage0_turn.v1',
      ts_ms: Date.now(),
      arm: process.env.OSRS_EXPERIMENT_ARM ?? 'B',
      source: String(source),
      cmd: a0 ? `${source}:${a0}` : String(source),
      subcmd: a1,
      intent_class: classifyStage0Intent(source, args),
      elapsed_ms: Math.round(Number(elapsedMs || 0) * 10) / 10,
      ok: Boolean(ok),
      tick,
      ledger_version: ledgerVersion,
      verified_progress: verifiedProgress,
    };
    appendFileSync(logPath, JSON.stringify(rec) + '\n', 'utf8');
  } catch {
    // Strictly fail-open: telemetry logging never blocks gameplay.
  }
}

export async function callReflexAfterTool(
  source,
  args,
  {intent = '', ok = true, seen = []} = {},
) {
  if (process.env.OSRS_REFLEX_ENABLED !== '1') return '';
  const url = process.env.OSRS_REFLEX_URL ?? 'http://127.0.0.1:8789/after_tool';
  const timeoutMs = Number(process.env.OSRS_REFLEX_TIMEOUT_MS ?? 14000);
  const ctrl = new AbortController();
  const timer = setTimeout(() => ctrl.abort(), Number.isFinite(timeoutMs) ? timeoutMs : 14000);
  try {
    const res = await fetch(url, {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({source, args, intent, ok, seen}),
      signal: ctrl.signal,
    });
    if (!res.ok) return '';
    const data = await res.json();
    return typeof data?.chain_note === 'string' ? data.chain_note.trim() : '';
  } catch {
    // Strictly fail-open: daemon unavailability never blocks omp gameplay.
    return '';
  } finally {
    clearTimeout(timer);
  }
}

const DROP_KEYS = new Set([
  'raw_controls',
  'debug_trace',
  'trace_lines',
  'full_snapshot',
  'raw_window',
  'all_widgets',
  'raw_menu_entries',
  'schema',
  'version',
  'ts_ms',
  'window_bounds',
  'canvas_origin_in_window',
  'canvas_size',
  'dpi_scale',
  'frame_cache',
]);

const KEEP_EMPTY_KEYS = new Set([
  'status',
  'batch_status',
  'error',
  'reason',
  'gate',
  'vitals',
  'alert',
  'alerts',
  'hp',
  'max_hp',
  'prayer',
  'max_prayer',
  'prayer_doses_remaining',
  'prayer_seconds_left',
  'in_combat',
  'attackers',
  'combat',
  'click_box',
  'slot_box',
  'spell_box',
  'confirm_box',
  'back_box',
  'row_box',
  'next_action',
  'step',
  'tick',
  'player',
  'dialogue',
  'menu',
  'ge',
  'bank',
  'inventory',
  'inventory_meta',
  'camera_yaw_pitch',
  'entities',
  'objects',
  'npcs',
  'items',
  'projections',
  'offer',
  'offers',
  'setup',
  'aligned',
  'target_yaw',
  'player_destination',
  'dest_remaining',
  'tile_moved',
  'destination_changed',
  'movement_verified',
]);

const UNTRUNCATED_LIST_KEYS = new Set([
  'inventory',
  'items',
  'slots',
  'offers',
  'steps',
  'alerts',
  'actions',
  'options',
  'remaining_tasks',
  'done_tasks',
  'lines',
  'quest_scroll_lines',
  'completed_tiers',
  'claim_reward_tiers',
  'in_progress_tiers',
  'click_box',
  'slot_box',
  'spell_box',
  'confirm_box',
  'back_box',
  'row_box',
  'tile',
  'world_tile',
  'player_tile',
  'camera_yaw_pitch',
  'from',
  'to',
  'viewport',
]);

function compactValue(value, key = '', depth = 0) {
  if (depth > 8 || value === null || value === undefined) return value;
  if (Array.isArray(value)) {
    const cap = UNTRUNCATED_LIST_KEYS.has(key) ? value.length : MAX_COMPACT_LIST_ITEMS;
    const sliced = value.slice(0, cap).map(item => compactValue(item, '', depth + 1));
    if (value.length > cap) {
      sliced.push({_truncated: value.length - cap});
    }
    return sliced;
  }
  if (typeof value !== 'object') return value;

  const out = {};
  for (const [k, v] of Object.entries(value)) {
    if (DROP_KEYS.has(k)) continue;
    if (k === 'stretched' && v === false) continue;
    if (k === 'cua_result' && v && typeof v === 'object') {
      if (v.failed_step !== undefined || v.error !== undefined || v.isError) {
        out[k] = compactValue({
          executed: v.executed,
          failed_step: v.failed_step,
          error: v.error,
          reason: v.reason,
        }, k, depth + 1);
      }
      continue;
    }
    if ((k === 'animation' || k === 'pose_animation' || k === 'health_ratio' || k === 'world_view') && v === -1) {
      continue;
    }
    if (v === null || v === undefined) {
      if (KEEP_EMPTY_KEYS.has(k)) out[k] = v;
      continue;
    }
    const compacted = compactValue(v, k, depth + 1);
    if (!KEEP_EMPTY_KEYS.has(k)) {
      if (Array.isArray(compacted) && compacted.length === 0) continue;
      if (compacted && typeof compacted === 'object' && !Array.isArray(compacted) && Object.keys(compacted).length === 0) {
        continue;
      }
    }
    out[k] = compacted;
  }
  return out;
}

export function compactToolOutput(raw, source = '') {
  if (typeof raw !== 'string' || !raw.trim()) return raw;
  if (!['rs', 'terminal', 'pointer'].includes(source)) return raw;
  const trimmed = raw.trim();
  if (!(trimmed.startsWith('{') || trimmed.startsWith('['))) return raw;
  try {
    const parsed = JSON.parse(trimmed);
    if (!parsed || typeof parsed !== 'object') return raw;
    return JSON.stringify(compactValue(parsed));
  } catch {
    return raw;
  }
}

function firstValue(value, keys) {
  if (!value || typeof value !== 'object') return undefined;
  for (const key of keys) {
    if (value[key] !== undefined && value[key] !== null) return value[key];
  }
  for (const child of Object.values(value)) {
    const found = firstValue(child, keys);
    if (found !== undefined) return found;
  }
  return undefined;
}

function digestValue(value, fallback = '?') {
  if (value === undefined || value === null || value === '') return fallback;
  if (typeof value === 'object') return JSON.stringify(value).slice(0, 80);
  return String(value).slice(0, 80);
}

export async function buildCompactionWarmStartDigest(options = {}) {
  const timeoutMs = Math.min(1500, Math.max(1, Number(options.timeoutMs ?? 1500)));
  const terminal = options.terminal ?? process.env.OSRS_TERMINAL_BIN ??
    join(homedir(), 'osrs-terminal/bin/osrs-term');
  const runRpc = options.runRpc ?? (async (args) => {
    const {stdout} = await execFileAsync(terminal, [...args, '--mode', 'rpc', '--json'], {
      encoding: 'utf8', timeout: timeoutMs, maxBuffer: 256 * 1024,
    });
    return stdout;
  });
  const read = async (args) => {
    let timer;
    try {
      const pending = Promise.race([
        Promise.resolve(runRpc(args)),
        new Promise((_, reject) => {
          timer = setTimeout(() => reject(new Error('warm-start timeout')), timeoutMs);
          timer.unref?.();
        }),
      ]);
      const raw = await pending;
      return JSON.parse(String(raw));
    } catch {
      return {};
    } finally {
      if (timer) clearTimeout(timer);
    }
  };
  const player = await read(['player']);
  const quests = await read(['quests', '--state', 'IN_PROGRESS']);
  const active = Array.isArray(quests) ? quests[0] : (quests?.quests?.[0] ?? quests?.in_progress?.[0] ?? quests?.active?.[0]);
  const questName = typeof active === 'string' ? active : firstValue(active, ['name', 'quest', 'title']);
  const guide = questName ? await read(['quest-guide', '--name', String(questName)]) : {};
  const tile = firstValue(player, ['tile', 'world_tile', 'player_tile']);
  const state = [
    `tile=${digestValue(tile)}`,
    `plane=${digestValue(firstValue(player, ['plane']))}`,
    `hp=${digestValue(firstValue(player, ['hp', 'hitpoints']))}`,
    `pray=${digestValue(firstValue(player, ['pray', 'prayer']))}`,
    `run=${digestValue(firstValue(player, ['run', 'run_energy']))}`,
    `world=${digestValue(firstValue(player, ['world']))}`,
  ];
  if (questName) {
    state.push(`quest=${digestValue(questName)}`);
    for (const [label, keys] of [['step', ['current_step']], ['next', ['next_step']], ['missing', ['missing_items']], ['safe', ['safespot_tile']]]) {
      const value = firstValue(guide, keys);
      if (value !== undefined) state.push(`${label}=${digestValue(value)}`);
    }
  }
  return `[WARM_START_DIGEST] ${state.join(' | ')}`.slice(0, 900);
}

export function createTurnTracker(options = {}) {
  const parseNonNegInt = (val, fallback) => {
    const n = Number(val);
    return Number.isFinite(n) && n >= 0 ? Math.floor(n) : fallback;
  };
  const warnTurn = Math.max(1, parseNonNegInt(options.warnTurn ?? process.env.OSRS_PI_COMPACT_WARN_TURN, DEFAULT_COMPACT_WARN_TURN));
  const autoCompactTurn = parseNonNegInt(options.autoCompactTurn ?? process.env.OSRS_PI_AUTO_COMPACT_TURN, DEFAULT_AUTO_COMPACT_TURN);
  const urgentTurn = Math.max(warnTurn, parseNonNegInt(options.urgentTurn ?? process.env.OSRS_PI_COMPACT_URGENT_TURN, DEFAULT_COMPACT_URGENT_TURN));
  const hardRotateTurn = parseNonNegInt(options.hardRotateTurn ?? process.env.OSRS_PI_HARD_ROTATE_TURN, DEFAULT_HARD_ROTATE_TURN);
  const compactCooldownTurns = Math.max(1, parseNonNegInt(options.compactCooldownTurns ?? process.env.OSRS_PI_COMPACT_COOLDOWN_TURNS, DEFAULT_COMPACT_COOLDOWN_TURNS));
  const autoCompactTokens = parseNonNegInt(options.autoCompactTokens ?? process.env.OSRS_PI_AUTO_COMPACT_TOKENS, 0);

  let turns = 0;
  let sawTurnStart = false;
  let compacting = false;
  let lastCompactAttemptTurn = -1;
  let compactionsCompleted = 0;
  let rotationTriggered = false;
  let rotationReason = '';

  const formatNotice = (count) => {
    if (rotationTriggered) {
      return `[HARD_ROTATE_DUE turn=${count}: session turn cap reached; rotating to fresh compacted session]`;
    }
    if (count >= urgentTurn) {
      return `[COMPACT_URGENT turn=${count} >= ${urgentTurn}: update CHECKPOINT.md and compact context now]`;
    }
    if (count >= warnTurn) {
      return `[COMPACT_DUE turn=${count} >= ${warnTurn}: prepare CHECKPOINT.md and compact before turn ${urgentTurn}]`;
    }
    return '';
  };

  return {
    warnTurn,
    autoCompactTurn,
    urgentTurn,
    hardRotateTurn,
    compactCooldownTurns,
    autoCompactTokens,
    onTurnStart() {
      sawTurnStart = true;
      turns += 1;
      return turns;
    },
    onToolCall() {
      if (!sawTurnStart) {
        turns += 1;
      }
      return turns;
    },
    shouldAutoCompact(contextTokens = 0) {
      if (compacting || rotationTriggered) return false;
      const byTurn = autoCompactTurn > 0 && turns >= autoCompactTurn;
      const byTokens = autoCompactTokens > 0 && Number(contextTokens) >= autoCompactTokens;
      if (!byTurn && !byTokens) return false;
      if (lastCompactAttemptTurn >= 0 && (turns - lastCompactAttemptTurn) < compactCooldownTurns) {
        return false;
      }
      return true;
    },
    markCompactStarted() {
      compacting = true;
      lastCompactAttemptTurn = turns;
    },
    onCompacted() {
      compacting = false;
      turns = 0;
      lastCompactAttemptTurn = -1;
      compactionsCompleted += 1;
    },
    onCompactFailed() {
      compacting = false;
    },
    shouldHardRotate() {
      return hardRotateTurn > 0 && !rotationTriggered && turns >= hardRotateTurn;
    },
    markRotated(reason = 'hard_rotate_turn') {
      rotationTriggered = true;
      rotationReason = reason;
    },
    reset() {
      turns = 0;
      sawTurnStart = false;
      compacting = false;
      lastCompactAttemptTurn = -1;
      rotationTriggered = false;
      rotationReason = '';
    },
    get count() {
      return turns;
    },
    get compacting() {
      return compacting;
    },
    get compactionsCompleted() {
      return compactionsCompleted;
    },
    get rotationTriggered() {
      return rotationTriggered;
    },
    get rotationReason() {
      return rotationReason;
    },
    notice() {
      return formatNotice(turns);
    },
    appendNotice(output) {
      const msg = formatNotice(turns);
      if (!msg) return output;
      const base = typeof output === 'string' ? output : String(output ?? '');
      return base ? `${base}\n${msg}` : msg;
    },
  };
}

export async function handleTurnEnd(tracker, ctx, options = {}) {
  const markerPath = options.markerPath ?? process.env.OSRS_PI_ROTATE_MARKER ?? '';
  const instructions = options.instructions ?? DEFAULT_COMPACT_INSTRUCTIONS;
  const writeMarker = options.writeMarker ?? ((path, payload) => {
    try { writeFileSync(path, JSON.stringify(payload), 'utf8'); } catch { /* Best-effort handoff marker. */ }
  });
  const exitFn = options.exitFn ?? ((code) => process.exit(code));
  const shutdownTimeoutMs = Number(options.shutdownTimeoutMs ?? 1500);

  if (options.goalPaused || options.drainExit || options.fencedExit) {
    const code = (options.drainExit || options.fencedExit) ? DRAIN_EXIT_CODE : GOAL_PAUSED_EXIT_CODE;
    const action = (options.drainExit || options.fencedExit) ? 'drain_exit' : 'goal_paused_exit';
    if (typeof ctx?.shutdown === 'function') {
      let timer;
      if (shutdownTimeoutMs > 0) {
        timer = setTimeout(() => exitFn(code), shutdownTimeoutMs);
        timer?.unref?.();
      }
      try {
        await Promise.resolve(ctx.shutdown());
      } catch {
        if (timer) clearTimeout(timer);
        exitFn(code);
      }
    } else {
      exitFn(code);
    }
    return {action, turns: tracker.count};
  }

  if (tracker.shouldHardRotate()) {
    const turnsAtRotate = tracker.count;
    tracker.markRotated('hard_rotate_turn');
    if (markerPath) {
      writeMarker(markerPath, {
        reason: 'hard_rotate_turn',
        turns: turnsAtRotate,
        hard_rotate_turn: tracker.hardRotateTurn,
        compactions_completed: tracker.compactionsCompleted,
        ts: new Date().toISOString(),
      });
    }
    if (typeof ctx?.shutdown === 'function') {
      let timer;
      if (shutdownTimeoutMs > 0) {
        timer = setTimeout(() => exitFn(ROTATE_EXIT_CODE), shutdownTimeoutMs);
        timer?.unref?.();
      }
      try {
        await Promise.resolve(ctx.shutdown());
      } catch {
        if (timer) clearTimeout(timer);
        exitFn(ROTATE_EXIT_CODE);
      }
    } else {
      exitFn(ROTATE_EXIT_CODE);
    }
    return {action: 'hard_rotate', turns: turnsAtRotate};
  }

  let contextTokens = 0;
  try {
    contextTokens = Number(ctx?.getContextUsage?.()?.tokens ?? 0) || 0;
  } catch {
    contextTokens = 0;
  }

  if (tracker.shouldAutoCompact(contextTokens) && typeof ctx?.compact === 'function') {
    const turnsAtCompact = tracker.count;
    tracker.markCompactStarted();
    let settledViaCallback = false;
    try {
      await Promise.resolve(ctx.compact({
        customInstructions: instructions,
        onComplete: () => {
          settledViaCallback = true;
          tracker.onCompacted();
        },
        onError: () => {
          settledViaCallback = true;
          tracker.onCompactFailed();
        },
      }));
      if (!settledViaCallback && tracker.compacting) {
        tracker.onCompacted();
      }
      if (!tracker.compacting && typeof options.buildWarmStartDigest === 'function') {
        try {
          await options.onWarmStart?.(await options.buildWarmStartDigest());
        } catch {
          // Warm-start state is advisory; compaction must remain fail-safe.
        }
      }
      return {action: 'auto_compact', turns: turnsAtCompact, compacted: !tracker.compacting && tracker.count === 0};
    } catch {
      if (!settledViaCallback) {
        tracker.onCompactFailed();
      }
      return {action: 'auto_compact_failed', turns: turnsAtCompact, compacted: false};
    }
  }

  return {action: 'none', turns: tracker.count};
}

export default function (pi) {
  const root = process.env.OSRS_PLAYER_ROOT;
  const check = process.env.OSRS_PI_CHECK === '1';
  const omp = process.env.OSRS_OMP_PLAYER === '1' || process.argv.includes('--goal');
  const compactReceipts = process.env.OSRS_PI_COMPACT_RECEIPTS !== '0';
  const tracker = createTurnTracker();
  let pendingWarmStartDigest = '';
  const pointer = join(root, 'tools', 'rs_pointer.py');
  const defaultTerminal = join(homedir(), 'osrs-terminal/bin/osrs-term');
  const text = (value, {source = '', includeNotice = false} = {}) => {
    let out = compactReceipts && source ? compactToolOutput(value, source) : value;
    if (includeNotice) {
      out = tracker.appendNotice(out);
      const drainNotice = readSupervisorDrainDirective();
      if (drainNotice) {
        out = out ? `${out}\n${drainNotice}` : drainNotice;
      }
    }
    return {content:[{type:'text',text:out}],details:{}};
  };
  const run = async (file, args, timeoutMs = 30000) => {
    try {
      const {stdout} = await execFileAsync(file, args, {cwd:root, encoding:'utf8', timeout:timeoutMs, maxBuffer:2**20});
      return stdout;
    } catch (error) {
      // CLI refusals carry an actionable JSON outcome on stdout.
      if (typeof error.stdout === 'string') {
        let outcome;
        try { outcome = JSON.parse(error.stdout); } catch { /* Preserve the original subprocess error. */ }
        if (outcome && typeof outcome.status === 'string') return JSON.stringify(outcome);
      }
      throw error;
    }
  };
  let goalPaused = false;
  let lastGameCallIntent = '';
  const loopWatcher = createLoopWatcher();
  pi.on('session_start', () => {
    goalPaused = false;
    lastGameCallIntent = '';
    pendingWarmStartDigest = '';
    loopWatcher.reset();
    tracker.reset();
  });
  pi.on('turn_start', () => tracker.onTurnStart());
  pi.on('turn_end', async (_event, ctx) => {
    const fence = readSupervisorFenceState();
    await handleTurnEnd(tracker, ctx, {
      goalPaused,
      fencedExit: fence.dispatchFenced || fence.tokenMismatch,
      buildWarmStartDigest: buildCompactionWarmStartDigest,
      onWarmStart: digest => { pendingWarmStartDigest = digest; },
    });
  });
  pi.on('agent_end', async (_event, ctx) => {
    if (goalPaused) {
      await handleTurnEnd(tracker, ctx, {goalPaused: true});
      return;
    }
    if (readSupervisorFenceState().fenced) {
      await handleTurnEnd(tracker, ctx, {drainExit: true});
    }
  });
  pi.on('mode_change', event => {
    const mode = typeof event === 'string' ? event : (event?.mode ?? event?.state ?? event?.nextMode);
    if (mode === 'goal_paused') {
      goalPaused = true;
    }
  });
  pi.on('session_compact', () => tracker.onCompacted());
  pi.on('compaction', () => tracker.onCompacted());
  pi.on('tool_call', event => {
    if (tracker.rotationTriggered) {
      return {block: true, reason: 'Session hard-rotate turn limit reached; rotating to fresh compacted session.'};
    }
    const fence = readSupervisorFenceState();
    if (fence.tokenMismatch || fence.dispatchFenced) {
      return {block: true, reason: `Supervisor fenced worker (${fence.reason || 'dispatch_fenced'}); exiting cleanly.`};
    }
    const name = event?.toolName ?? event?.name;
    const input = event?.input ?? event?.args ?? event?.arguments;
    if (name === 'game_call' && input && typeof input.i === 'string') {
      lastGameCallIntent = input.i.trim().slice(0, 96);
    }
    if (name === 'goal' && input && String(input.op ?? '').toLowerCase() === 'pause') {
      goalPaused = true;
    }
  });
  if (omp) {
    const allowed = new Set(['game_call','game_image','goal']);
    const enforceTools = () => {
      if (typeof pi.getActiveTools === 'function' && typeof pi.setActiveTools === 'function') {
        const active = pi.getActiveTools();
        pi.setActiveTools(active.filter(name => allowed.has(name)));
      }
    };
    pi.on('session_start', enforceTools);
    pi.on('before_agent_start', enforceTools);
    pi.on('turn_start', enforceTools);
    pi.on('tool_call', event => {
      const name = event?.toolName ?? event?.name;
      if (name && !allowed.has(name)) {
        return {block: true, reason: `Tool ${name} is disabled in OSRS player mode; use game_call or game_image.`};
      }
    });
  }
  pi.on('before_agent_start', () => {
    if (!pendingWarmStartDigest) return;
    const digest = pendingWarmStartDigest;
    pendingWarmStartDigest = '';
    return {message: digest};
  });
  const rawTier = (process.env.OSRS_PI_SERVICE_TIER ?? '').trim().toLowerCase();
  const tierMap = {fast: 'priority', priority: 'priority', ultrafast: 'ultrafast'};
  const resolvedServiceTier =
    tierMap[rawTier] ?? (rawTier && !['standard', 'default', 'none'].includes(rawTier) ? rawTier : '');
  pi.on('before_provider_request', event => {
    const payload = {...event.payload};
    if (resolvedServiceTier) {
      payload.service_tier = resolvedServiceTier;
    } else {
      delete payload.service_tier;
    }
    if (omp && Array.isArray(payload.tools)) {
      payload.tools = payload.tools.filter(tool => ['game_call','game_image','goal'].includes(tool.name ?? tool.function?.name));
    }
    return payload;
  });
  pi.registerTool({name:'game_call',label:'Game CLI',description:'Read current handoff/playbooks or run one RuneLite player CLI (fast-step, verified-click, ge), osrs-term RPC query, or pointer operation. Pass command and arguments as separate array items.',
    parameters:{type:'object',properties:{source:{type:'string',enum:['handoff','roadmap','rs','terminal','pointer']},args:{type:'array',items:{type:'string'}}},required:['source','args']},
    async execute(_id,{source,args,i:paramIntent=''}){
      const intent = (typeof paramIntent === 'string' && paramIntent.trim()) ? paramIntent.trim() : lastGameCallIntent;
      lastGameCallIntent = '';
      tracker.onToolCall();
      const usage = validateGameCall(source, args);
      if (usage) return text(usage);
      if(check && !(source==='rs' && args.join(' ')==='ge status')) throw new Error('Read-only launch check');
      if (source==='pointer' && (args.length===0 || ['help','--help','-h'].includes(args[0]))) return text(await run('python3',[pointer,'--help']));
      if (source==='handoff' && args.length) {
        if (args.length === 2 && args[0] === 'checkpoint') {
          const body = String(args[1] ?? '').trim().slice(0, 3000);
          if (!body) throw new Error('Checkpoint summary cannot be empty.');
          if (/(JX_[A-Z0-9_]+|Bearer\s+[A-Za-z0-9._-]{16,}|ghp_[A-Za-z0-9]{20,}|sk-[A-Za-z0-9]{20,}|-----BEGIN\s+[A-Z ]*PRIVATE KEY)/i.test(body)) {
            throw new Error('Refused to write secret-like content to CHECKPOINT.md.');
          }
          const ckptPath = join(root, 'CHECKPOINT.md');
          const stamp = new Date().toISOString().replace(/\.\d+Z$/, 'Z');
          const heading = body.startsWith('#') ? body : `# LIVE HANDOFF (${stamp})\n${body}`;
          let prev = '';
          try {
            prev = readFileSync(ckptPath, 'utf8');
          } catch { /* First checkpoint write. */ }
          const sections = prev.split(/\n---\n/).filter(s => s.trim().length > 0).slice(0, 2);
          const nextContent = [heading, ...sections].join('\n\n---\n\n') + '\n';
          writeFileSync(ckptPath, nextContent, 'utf8');
          return text(JSON.stringify({ok: true, written: 'CHECKPOINT.md', stamp, chars: body.length}), {includeNotice: true});
        }
        const playPath = join(root,'.agents','skills','osrs-play','SKILL.md');
        const altarPath = join(root,'playbooks','gilded-altar.md');
        const map = {
          'osrs-play': playPath,
          '.agents/skills/osrs-play/SKILL.md': playPath,
          'osrs-interaction': playPath,
          '.agents/skills/osrs-interaction/SKILL.md': playPath,
          'osrs-movement': playPath,
          '.agents/skills/osrs-movement/SKILL.md': playPath,
          'osrs-ge-shopping': playPath,
          '.agents/skills/osrs-ge-shopping/SKILL.md': playPath,
          'osrs-prayer': altarPath,
          '.agents/skills/osrs-prayer/SKILL.md': altarPath,
          'gilded-altar': altarPath,
          'playbooks/gilded-altar': altarPath,
          'playbooks/gilded-altar.md': altarPath,
        };
        if (args.length === 1 && map[args[0]]) return text(readFileSync(map[args[0]], 'utf8'), {includeNotice: true});
        throw new Error('Use an empty array for the handoff or request osrs-play or playbooks/gilded-altar (legacy aliases: osrs-interaction, osrs-movement, osrs-ge-shopping, osrs-prayer).');
      }
      if ((source==='rs' || source==='terminal') && (args.length===0 || ['help','--help','-h'].includes(args[0]))) {
        return text(source==='rs'
          ? `Player commands: ${RS_COMMANDS.join(', ')}. For manifest shopping use ge buy-next. For GE command usage read ge help.`
          : `Live queries: ${TERMINAL_COMMANDS.join(', ')}. RPC and JSON are supplied automatically.`);
      }
      if(source==='roadmap' || source==='handoff') {
        const roadmap = readFileSync(join(root,'ROADMAP.md'),'utf8');
        const sections = roadmap.split(/(?=^## )/m).filter(part=>part.startsWith('## '));
        const heading = section => section.split('\n',1)[0].slice(3);
        const index = sections.map(heading).join('\n');
        if(source==='handoff') {
          let liveLedgerBlock = '';
          try {
            const summaryPath =
              process.env.OSRS_LEDGER_SUMMARY_PATH ??
              join(homedir(), 'Developer/_machine-runs/osrs-pi-player/ledger_live_summary.json');
            const sum = JSON.parse(readFileSync(summaryPath, 'utf8'));
            if (sum && typeof sum === 'object' && sum.budget_policy) {
              const bp = sum.budget_policy;
              const tops = Array.isArray(sum.top_objectives)
                ? sum.top_objectives.slice(0, 3).map(o => o?.objective_id ?? o?.title ?? JSON.stringify(o)).join(', ')
                : '';
              liveLedgerBlock =
                `- LIVE SQLITE LEDGER (plan_version=${sum.plan_version}, tick=${sum.tick}): ` +
                `liquid_gp=${bp.total_liquid_gp ?? bp.liquid_gp ?? '?'}, ` +
                `working_capital_floor_gp=${bp.working_capital_floor_gp ?? 500000}, ` +
                `survival_reserve_gp=${bp.survival_reserve_gp ?? '?'}, ` +
                `spendable_above_floor_gp=${bp.spendable_gp ?? bp.available_for_non_survival_gp ?? '?'}` +
                (tops ? `\n- Top osrs-twin objectives: ${tops}` : '') + '\n';
            }
          } catch { /* Fall back to standing 500k policy banner if reconciler hasn't written yet. */ }
          const authoritativeBudgetBanner =
            '[AUTHORITATIVE LIVE BUDGET POLICY — PHASE 2 LEDGER]\n' +
            liveLedgerBlock +
            '- Post-Bond working_capital_floor_gp: 500,000 GP (any older "12M floor" prose in CHECKPOINT.md is OBSOLETE — IGNORE IT!).\n' +
            '- survival_overrides_gp_floor: true — restock Cooked karambwan, Prayer potion(4), Extended stamina potion(4), and Teleport to house / Varrock teleport tabs at GE whenever bank > 500k GP (or via survival override).\n' +
            '- Mechanical Admission Gate is LIVE on fast-step walk: entering Ape Atoll / dungeons / bosses without required supplies will return status="admission_denied" and divert to restock.\n' +
            '- Charter v8 Stage 0 (A->B) is LIVE: ALWAYS pass `--await-s 45` on `rs runner start --live --kind combat|walk|bank_ge|dialogue_modal|interact --idempotency-key <key> --await-s 45 --spec \'<json>\'` (or `rs runner await --live <job_id> --timeout-s 45`) to finish in 1 turn with ZERO polling loops! Chain object/NPC/item/dialogue/key steps inside `--kind interact` (e.g. `{"steps":[{"op":"use_object","object_name":"Teak birdhouse","action":"Reset"},{"op":"click_npc","npc_name":"Banker","action":"Bank"},{"op":"dialogue","choices":["Yes"]}]}` — resolves names via `/v1/entities` automatically!) instead of repeated raw `use-object`/`click-npc`/`verified-click`/`pointer:batch-steps`. Every action returns an atomic `[LEDGER_BUNDLE ... npcs=... objs=...]` line — do NOT call `terminal:player`/`terminal:inventory`/`terminal:entities` redundantly after actions.\n' +
            '- Diary & Quest Scroll Reads (ZERO screenshots!): NEVER open the Achievement Diary or Quest Journal UI and take `game_image` screenshots to read tasks! Call `game_call(source="terminal", args=["diaries"])` or `args=["diaries", "--region", "lumbridge", "--tier", "medium"]` for all 12 regions / 492 exact tasks + open scroll text in 1 RPC call, and `terminal:quests` (`quest_scroll_lines`) for quest journals.\n\n';
          return text(authoritativeBudgetBanner+readFileSync(join(root,'CHECKPOINT.md'),'utf8').split('\n## ')[0]+'\n'+readFileSync(join(root,'SHOPPING.md'),'utf8')+'\nPlaybook on-demand: game_call(source="handoff",args=["playbooks/gilded-altar"])\nRoadmap sections (source=roadmap, args=["section number"]):\n'+index, {includeNotice: true});
        }
        if(args.length===0) return text(roadmap, {includeNotice: true});
        const section = sections.find(part=>heading(part).split('.')[0]===args[0]);
        if(args.length!==1 || !section) throw new Error('Choose a roadmap section:\n'+index);
        return text(section.trimEnd(), {includeNotice: true});
      }
      if(source==='rs' && RS_SET.has(args[0])) {
        const tStart = Date.now();
        const rsTimeoutMs = args[0] === 'runner' ? 120000 : (args[0] === 'fast-step' ? 90000 : 30000);
        const out = await run('./rs', args, rsTimeoutMs);
        const loopNote = loopWatcher.observe(source, args, out);
        const note = await callReflexAfterTool(source, args, {intent, seen: extractSeenFromOutput(out)});
        const bundle = out.includes('[LEDGER_BUNDLE') ? {line: '', tick: null, ledgerVersion: null} : await fetchAtomicLedgerBundle(root);
        recordStage0TurnTelemetry({source, args, elapsedMs: Date.now() - tStart, ok: true, tick: bundle.tick, ledgerVersion: bundle.ledgerVersion, out});
        const combined = [out, bundle.line, loopNote, note].filter(Boolean).join('\n');
        return text(combined, {source, includeNotice: true});
      }
      if(source==='terminal' && TERMINAL_SET.has(args[0])) {
        const tStart = Date.now();
        args = args.filter((a,i,all) => !(a==='--json' || (a==='--mode' && all[i+1]==='rpc') || (a==='rpc' && all[i-1]==='--mode')));
        if(args.some(a=>/^(--out|--replay|--cache|--file|--mode)/.test(a))) throw new Error('Use live RPC queries');
        const waitTimeoutMs = args[0] === 'wait' ? 75000 : 30000;
        const out = await run(process.env.OSRS_TERMINAL_BIN ?? defaultTerminal,[...args,'--mode','rpc','--json'], waitTimeoutMs);
        const loopNote = loopWatcher.observe(source, args, out);
        const note = await callReflexAfterTool(source, args, {intent, seen: extractSeenFromOutput(out)});
        recordStage0TurnTelemetry({source, args, elapsedMs: Date.now() - tStart, ok: true, out});
        const combined = [out, loopNote, note].filter(Boolean).join('\n');
        return text(combined, {source, includeNotice: true});
      }
      if(source==='pointer' && POINTER_SET.has(args[0])) {
        const tStart = Date.now();
        const out = await run('python3',[pointer,...args]);
        const note = await callReflexAfterTool(source, args, {intent, seen: extractSeenFromOutput(out)});
        const bundle = await fetchAtomicLedgerBundle(root);
        recordStage0TurnTelemetry({source, args, elapsedMs: Date.now() - tStart, ok: true, tick: bundle.tick, ledgerVersion: bundle.ledgerVersion, out});
        const combined = [out, bundle.line, note].filter(Boolean).join('\n');
        return text(combined, {source, includeNotice: true});
      }
      throw new Error('Unknown game operation. Request help from the same source. The terminal source runs osrs-term.');
    }
  });
  if(!check) pi.registerTool({name:'game_image',label:'RuneLite window image',description:'Inspect the RuneLite window for an unresolved control. Returns pixels and current pointer receipt together.',parameters:{type:'object',properties:{},required:[]},
    async execute(){const tStart=Date.now();loopWatcher.reset();const o=JSON.parse(await run('python3',[pointer,'observe']));const drain=readSupervisorDrainDirective();recordStage0TurnTelemetry({source:'game_image',args:[],elapsedMs:Date.now()-tStart,ok:true});const receipt=drain?(o.receipt?`${o.receipt}\n${drain}`:drain):o.receipt;return {content:[{type:'text',text:receipt},{type:'image',mimeType:'image/png',data:readFileSync(o.image).toString('base64')}],details:{}};}
  });
}
