"""Charter v12 Acceptance & Ape Atoll Death Replay Test Suite.

Covers all converged invariants from the Round 1-13 decision-oracle roundtable:
- Ape Atoll t=4280..4606 full trace replay
- Melee Ogre combat -> safespot release (no indefinite prayer drain)
- Two-phase per-style prayer ownership, valid-read gate, pending disable dedupe
- Session reset & strict consecutive stale-tick guards
- Strictly advancing tick-idempotent symmetric 2-tick hysteresis (+ tick=None fallback)
- Post-lock revalidation, escalation, survival de-escalation, and cooldown gating
- Imminent-lethality emergency teleport (Branches A, B1, B2) & tele_latch
- click_npc strict distance sort, fail-closed index, max_dist, and live_runners parity
"""

from __future__ import annotations

import contextlib
import sys
import time
import types
import unittest
from pathlib import Path
from typing import Any, Dict, List, Optional

_TOOLS_DIR = Path(__file__).resolve().parent.parent
if str(_TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(_TOOLS_DIR))

import click_npc  # noqa: E402
import combat_guard  # noqa: E402
import live_runners  # noqa: E402
import tactical_runners  # noqa: E402


def _make_snap(
    *,
    tick: Optional[int] = 4280,
    hp: Optional[int] = 37,
    max_hp: int = 37,
    prayer: int = 28,
    max_prayer: int = 43,
    tile: List[int] = None,
    in_combat: bool = True,
    attackers: Optional[List[Any]] = None,
    logged_in: Any = True,
    session_id: Optional[str] = None,
    with_food: bool = True,
    with_tele: bool = True,
    active_tab: int = 3,
    recent_hitsplats: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    inv: List[Dict[str, Any]] = []
    if with_food:
        inv.append({
            "slot": 0, "id": 3144, "name": "Cooked karambwan", "qty": 1,
            "noted": False, "actions": ["Eat"], "slot_box": [563, 213, 36, 32],
        })
    if with_tele:
        inv.append({
            "slot": 3, "id": 8013, "name": "Teleport to house", "qty": 2,
            "noted": False, "actions": ["Break"], "slot_box": [689, 213, 36, 32],
        })
    out: Dict[str, Any] = {
        "logged_in": logged_in,
        "tick": tick,
        "ts_ms": int(time.time() * 1000),
        "active_tab": active_tab,
        "tabs": {
            "inventory": [626, 168, 33, 36],
            "prayer": [692, 168, 33, 36],
        },
        "player": {
            "hp": hp,
            "max_hp": max_hp,
            "prayer": prayer,
            "max_prayer": max_prayer,
            "in_combat": in_combat,
            "tile": list(tile or [2768, 2764, 0]),
            "run_energy": 10000,
            "combat_level": 50,
        },
        "combat": {
            "in_combat": in_combat,
            "attackers": list(attackers) if attackers is not None else [],
            "recent_hitsplats": list(recent_hitsplats or []),
        },
        "inventory": inv,
        "window": {"canvas_size": [765, 503], "viewport": [4, 4, 512, 334], "stretched": False},
    }
    if session_id is not None:
        out["session_id"] = session_id
    return out


def _make_prayer(
    *,
    active: Optional[List[str]] = None,
    quick_active: bool = False,
    prayer: int = 28,
    prayer_tab_open: bool = True,
) -> Dict[str, Any]:
    act_list = list(active or [])
    return {
        "logged_in": True,
        "prayer_points": prayer,
        "prayer_max": 43,
        "quick_prayer_active": quick_active,
        "quick_prayer_orb_box": [519, 80, 49, 26],
        "prayer_tab_open": prayer_tab_open,
        "active_prayers": act_list,
        "prayers": [
            {"name": "Protect from Melee", "active": "PROTECT_FROM_MELEE" in act_list, "box": [620, 290, 32, 32]},
            {"name": "Protect from Missiles", "active": "PROTECT_FROM_MISSILES" in act_list, "box": [585, 290, 32, 32]},
            {"name": "Protect from Magic", "active": "PROTECT_FROM_MAGIC" in act_list, "box": [550, 290, 32, 32]},
        ],
    }


def _archers(n: int = 4, tile: List[int] = None) -> List[Dict[str, Any]]:
    t = list(tile or [2773, 2764, 0])
    return [{"id": 5271, "name": "Monkey Archer", "combat_level": 86, "tile": list(t)} for _ in range(n)]


class _NoopCua:
    def __init__(self, *, clock_ref: Optional[List[float]] = None, lock_delay_s: float = 0.0, dispatch_delay_s: float = 0.0, fail_dispatch: bool = False):
        self.dispatched: List[List[Dict[str, Any]]] = []
        self.clock_ref = clock_ref
        self.lock_delay_s = lock_delay_s
        self.dispatch_delay_s = dispatch_delay_s
        self.fail_dispatch = fail_dispatch

    @contextlib.contextmanager
    def acquire_input_lock(self, priority: str = "normal"):
        if self.clock_ref is not None and self.lock_delay_s > 0:
            self.clock_ref[0] += self.lock_delay_s
        yield

    def run_steps(self, steps, **kw):
        self.dispatched.append(list(steps))
        if self.clock_ref is not None and self.dispatch_delay_s > 0:
            self.clock_ref[0] += self.dispatch_delay_s
        if self.fail_dispatch:
            raise RuntimeError("simulated_dispatch_timeout")
        return {"ok": True, "step_count": len(steps)}


class TestCharterV12ApeAtollReplay(unittest.TestCase):
    def test_ape_atoll_full_trace_replay_t4280_to_t4606(self) -> None:
        arch4 = _archers(4)
        npcs_near = [*arch4, {"name": "Scorpion", "combat_level": 14, "distance": 6, "tile": [2768, 2770, 0], "actions": ["Attack"]}]

        # t=4280 & t=4377: Manual Protect from Missiles active vs 4x Monkey Archers -> NEVER safespot_hold, NEVER disable_quick_prayer!
        for tk in (4280, 4377):
            snap = _make_snap(tick=tk, hp=37, max_hp=37, prayer=28, attackers=arch4)
            pray = _make_prayer(active=["PROTECT_FROM_MISSILES"], quick_active=True, prayer=28)
            dec = combat_guard.evaluate_guard_action(
                snap, pray,
                nearby_npcs=npcs_near,
                quick_prayer_varbit=16384,
                require_varbit_4102=True,
                safespot_ticks=combat_guard.QP_SAFESPOT_HOLD_TICKS + 5,
                safe_ticks=combat_guard.QP_DISARM_SAFE_TICKS + 5,
            )
            self.assertFalse(dec["safespot_hold"], f"t={tk} falsely entered safespot_hold!")
            self.assertNotEqual(dec["action"], "disable_quick_prayer", f"t={tk} wiped Protect from Missiles!")
            self.assertEqual(dec["action"], "none")

        # t=4391: If Missiles drops vs 4x Monkey Archers -> switches to Protect from Missiles, NEVER arms Protect from Melee!
        snap_4391 = _make_snap(tick=4391, hp=37, max_hp=37, prayer=28, attackers=arch4)
        pray_4391 = _make_prayer(active=[], quick_active=False, prayer=28)
        dec_4391 = combat_guard.evaluate_guard_action(
            snap_4391, pray_4391,
            nearby_npcs=npcs_near,
            quick_prayer_varbit=16384,
            require_varbit_4102=True,
        )
        self.assertEqual(dec_4391["action"], "switch_attacker_prayer")
        self.assertEqual(dec_4391["desired_prayer"], "missiles")

        # t=4589 (hp=10) & t=4596 (hp=5): Under wrong prayer (Protect Melee) vs 4x Monkey Archers WITH food -> Priority 0 emergency_teleport!
        for tk, hp_val in ((4589, 10), (4596, 5)):
            snap_burst = _make_snap(tick=tk, hp=hp_val, max_hp=37, prayer=19, attackers=arch4, with_food=True, with_tele=True)
            pray_melee = _make_prayer(active=["PROTECT_FROM_MELEE"], quick_active=True, prayer=19)
            dec_burst = combat_guard.evaluate_guard_action(
                snap_burst, pray_melee,
                nearby_npcs=arch4,
                quick_prayer_varbit=16384,
                require_varbit_4102=True,
            )
            self.assertEqual(dec_burst["action"], "emergency_teleport", f"t={tk} hp={hp_val} failed to panic tele!")
            self.assertEqual(dec_burst["priority"], 0)

        # t=4601 (hp=0): Confirmed dead -> early player_dead no-op, ZERO actuator clicks!
        snap_dead = _make_snap(tick=4601, hp=0, max_hp=37, prayer=18, attackers=arch4)
        pray_dead = _make_prayer(active=["PROTECT_FROM_MELEE"], quick_active=True, prayer=18)
        dec_dead = combat_guard.evaluate_guard_action(
            snap_dead, pray_dead,
            nearby_npcs=arch4,
            quick_prayer_varbit=16384,
            require_varbit_4102=True,
        )
        self.assertEqual(dec_dead["action"], "none")
        self.assertEqual(dec_dead["reason"], "player_dead")

    def test_melee_ogre_combat_transitions_to_safespot_and_disables_protect_melee(self) -> None:
        ogre = [{"id": 2095, "name": "Ogre", "combat_level": 53, "distance": 3, "tile": [2500, 3103, 0], "actions": ["Attack"]}]
        snap = _make_snap(tick=2010, hp=37, max_hp=37, prayer=30, tile=[2500, 3100, 0], in_combat=True, attackers=ogre)
        pray = _make_prayer(active=["PROTECT_FROM_MELEE"], quick_active=True, prayer=30)
        dec = combat_guard.evaluate_guard_action(
            snap, pray,
            nearby_npcs=ogre,
            quick_prayer_varbit=16384,
            require_varbit_4102=True,
            safespot_ticks=combat_guard.QP_SAFESPOT_HOLD_TICKS,
            safe_ticks=combat_guard.QP_DISARM_SAFE_TICKS,
        )
        self.assertTrue(dec["safespot_hold"])
        self.assertEqual(dec["action"], "disable_quick_prayer")


class TestCharterV12OwnershipHysteresisAndRevalidation(unittest.TestCase):
    def test_two_phase_ownership_outage_promotion_expiry_and_safe_release(self) -> None:
        now = [100.0]
        state: Dict[str, Any] = {
            "snap": _make_snap(tick=500, hp=37, max_hp=37, prayer=30, attackers=_archers(1)),
            "prayer": _make_prayer(active=[], quick_active=False, prayer=30),
            "npcs": _archers(1),
        }

        class Rpc:
            def snapshot(self): return state["snap"]
            def prayer(self): return state["prayer"]
            def varbits(self, ids): return {"varbits": {"4102": 16384, "4103": 0}}
            def entities(self, radius=16): return {"npcs": state["npcs"]}

        cua = _NoopCua(clock_ref=now)
        g = combat_guard.CombatGuard(live=True, rpc=Rpc(), cua=cua, clock=lambda: now[0])

        # 1. Guard dispatches switch_attacker_prayer(missiles) -> pending, NOT yet confirmed owned
        r1 = g.poll_once()
        self.assertEqual(r1["status"], "executed")
        self.assertEqual(r1["action"], "switch_attacker_prayer")
        self.assertIn("missiles", g._pending_guard_overheads)
        self.assertIsNone(g._guard_owned_overhead)

        # 2. Next tick (still pending, not yet active in prayer_state): suppressed from double-toggling!
        now[0] += 0.6
        state["snap"] = _make_snap(tick=501, hp=37, max_hp=37, prayer=30, attackers=_archers(1))
        r2 = g.poll_once()
        self.assertEqual(r2["action"], "none")
        self.assertEqual(len(cua.dispatched), 1)

        # 3. Prayer activates -> promoted to guard_owned_overhead = "missiles"
        now[0] += 0.6
        state["snap"] = _make_snap(tick=502, hp=37, max_hp=37, prayer=30, attackers=_archers(1))
        state["prayer"] = _make_prayer(active=["PROTECT_FROM_MISSILES"], quick_active=False, prayer=30)
        g.poll_once()
        self.assertEqual(g._guard_owned_overhead, "missiles")
        self.assertNotIn("missiles", g._pending_guard_overheads)

        # 4. Flaky logged_in=False read does NOT orphan ownership!
        now[0] += 0.6
        state["snap"] = _make_snap(tick=503, hp=37, max_hp=37, prayer=30, logged_in=False, attackers=[])
        g.poll_once()
        self.assertEqual(g._guard_owned_overhead, "missiles")

        # 5. Clean disengagement for disarm_safe_ticks -> disable_guard_overhead fires & keeps ownership until observed OFF
        state["npcs"] = []
        for i in range(combat_guard.QP_DISARM_SAFE_TICKS + 1):
            now[0] += 0.6
            state["snap"] = _make_snap(tick=510 + i, hp=37, max_hp=37, prayer=28, in_combat=False, attackers=[])
            res = g.poll_once()
            if res.get("action") == "disable_guard_overhead":
                break
        self.assertEqual(res["action"], "disable_guard_overhead")
        self.assertEqual(res["status"], "executed")
        self.assertEqual(g._guard_owned_overhead, "missiles")  # still owned until observed OFF!
        self.assertIsNotNone(g._pending_guard_disable)

        # 6. Immediate next tick while still reading active -> suppressed by _pending_guard_disable (no oscillation!)
        now[0] += 0.6
        state["snap"] = _make_snap(tick=530, hp=37, max_hp=37, prayer=28, in_combat=False, attackers=[])
        res_supp = g.poll_once()
        self.assertEqual(res_supp["action"], "none")

        # 7. Valid read observes prayer OFF -> revokes ownership cleanly
        now[0] += 0.6
        state["snap"] = _make_snap(tick=531, hp=37, max_hp=37, prayer=28, in_combat=False, attackers=[])
        state["prayer"] = _make_prayer(active=[], quick_active=False, prayer=28)
        g.poll_once()
        self.assertIsNone(g._guard_owned_overhead)
        self.assertIsNone(g._pending_guard_disable)

    def test_expired_pending_does_not_promote_manual_prayer_and_first_valid_after_outage_promotes(self) -> None:
        now = [100.0]
        g = combat_guard.CombatGuard(live=False, clock=lambda: now[0])
        # Case A: Already saw a valid read while inactive, then expired -> later manual activation stays manual!
        g._pending_guard_overheads["missiles"] = {
            "expires_ms": 101800.0, "hard_ceiling_ms": 105000.0, "seen_valid_read": True,
        }
        g._reconcile_prayer_ownership(_make_prayer(active=["PROTECT_FROM_MISSILES"]), 102000.0)
        self.assertIsNone(g._guard_owned_overhead)
        self.assertNotIn("missiles", g._pending_guard_overheads)

        # Case B: Outage (no valid read yet) until t=103000 (< 5000ms ceiling) -> first valid read promotes!
        g._pending_guard_overheads["magic"] = {
            "expires_ms": 101800.0, "hard_ceiling_ms": 105000.0, "seen_valid_read": False,
        }
        g._reconcile_prayer_ownership(_make_prayer(active=["PROTECT_FROM_MAGIC"]), 103000.0)
        self.assertEqual(g._guard_owned_overhead, "magic")

    def test_session_reset_and_stale_tick_sequences(self) -> None:
        now = [100.0]
        g = combat_guard.CombatGuard(live=False, clock=lambda: now[0])
        p_ok = _make_prayer(active=[])

        # None:100 -> A:99 (stale) -> B:101 binds B, NOT A!
        self.assertFalse(g._reconcile_session_and_hysteresis(_make_snap(tick=100, session_id=None), p_ok, 100000.0))
        self.assertTrue(g._reconcile_session_and_hysteresis(_make_snap(tick=99, session_id="A"), p_ok, 100300.0))
        self.assertIsNone(g._last_session_id)
        self.assertFalse(g._reconcile_session_and_hysteresis(_make_snap(tick=101, session_id="B"), p_ok, 100600.0))
        self.assertEqual(g._last_session_id, "B")

        # 101 -> 80 -> None -> 81 does NOT confirm reset
        self.assertTrue(g._reconcile_session_and_hysteresis(_make_snap(tick=80, session_id="B"), p_ok, 101000.0))
        self.assertFalse(g._reconcile_session_and_hysteresis(_make_snap(tick=None, session_id="B"), p_ok, 101300.0))
        self.assertIsNone(g._pending_reset_tick)
        self.assertTrue(g._reconcile_session_and_hysteresis(_make_snap(tick=81, session_id="B"), p_ok, 101600.0))
        self.assertEqual(g._last_seen_tick, 101)

        # 101 -> 80 -> 99 -> 81 does NOT confirm reset
        self.assertTrue(g._reconcile_session_and_hysteresis(_make_snap(tick=80, session_id="B"), p_ok, 102000.0))
        self.assertTrue(g._reconcile_session_and_hysteresis(_make_snap(tick=99, session_id="B"), p_ok, 102300.0))
        self.assertIsNone(g._pending_reset_tick)
        self.assertTrue(g._reconcile_session_and_hysteresis(_make_snap(tick=81, session_id="B"), p_ok, 102600.0))
        self.assertEqual(g._last_seen_tick, 101)

        # Replayed cache 101 -> 80 -> 80 does NOT confirm reset
        self.assertTrue(g._reconcile_session_and_hysteresis(_make_snap(tick=80, session_id="B"), p_ok, 103000.0))
        self.assertTrue(g._reconcile_session_and_hysteresis(_make_snap(tick=80, session_id="B"), p_ok, 103300.0))
        self.assertEqual(g._last_seen_tick, 101)

        # Strictly advancing 101 -> 1 -> 2 confirms reset AND preserves monotonic gates (_next_allowed_ms & _tele_latch)!
        g._next_allowed_ms["emergency_teleport"] = 105000.0
        g._tele_latch = {"tile": (2768, 2764, 0), "tick": 101, "expires_ms": 105000.0}
        self.assertTrue(g._reconcile_session_and_hysteresis(_make_snap(tick=1, session_id="B"), p_ok, 103600.0))
        self.assertFalse(g._reconcile_session_and_hysteresis(_make_snap(tick=2, session_id="B"), p_ok, 103900.0))
        self.assertEqual(g._last_seen_tick, 2)
        self.assertEqual(g._next_allowed_ms.get("emergency_teleport"), 105000.0)
        self.assertIsNotNone(g._tele_latch)
        self.assertIsNone(g._tele_latch["tick"])

    def test_tick_idempotent_symmetric_hysteresis_and_none_tick_fallback(self) -> None:
        g = combat_guard.CombatGuard(live=False)
        arch = _archers(1)
        p_melee = _make_prayer(active=["PROTECT_FROM_MELEE"])

        # Tick 100: pending missiles = 1 -> holds melee
        g._reconcile_session_and_hysteresis(_make_snap(tick=100, attackers=arch), p_melee, 100000.0)
        self.assertEqual(g._settled_attacker_pray, "melee")
        # Same tick 100 repeated -> does NOT advance counter!
        g._reconcile_session_and_hysteresis(_make_snap(tick=100, attackers=arch), p_melee, 100200.0)
        self.assertEqual(g._settled_attacker_pray, "melee")
        # Stale tick 99 -> rejected, does NOT advance counter!
        self.assertTrue(g._reconcile_session_and_hysteresis(_make_snap(tick=99, attackers=arch), p_melee, 100300.0))
        self.assertEqual(g._settled_attacker_pray, "melee")
        # Tick 101: 2nd consecutive advancing tick -> commits missiles!
        g._reconcile_session_and_hysteresis(_make_snap(tick=101, attackers=arch), p_melee, 100600.0)
        self.assertEqual(g._settled_attacker_pray, "missiles")

        # tick=None monotonic fallback commits after >= 1200ms
        g2 = combat_guard.CombatGuard(live=False)
        g2._reconcile_session_and_hysteresis(_make_snap(tick=None, attackers=arch), p_melee, 200000.0)
        self.assertEqual(g2._settled_attacker_pray, "melee")
        g2._reconcile_session_and_hysteresis(_make_snap(tick=None, attackers=arch), p_melee, 201300.0)
        self.assertEqual(g2._settled_attacker_pray, "missiles")

    def test_post_lock_escalation_and_dead_abort_and_invalid_prayer_gate(self) -> None:
        now = [100.0]
        # Pre-lock: eat_food (hp=15 vs 1 melee attacker); Inside lock after 2.8s wait: 4 archers + hp=8 -> escalates to emergency_teleport!
        snaps = [
            _make_snap(tick=600, hp=15, max_hp=37, prayer=25, attackers=[{"name": "Ogre", "combat_level": 53, "tile": [2768, 2765, 0]}]),
            _make_snap(tick=605, hp=8, max_hp=37, prayer=25, attackers=_archers(4)),
        ]
        idx = [0]

        class EscalateRpc:
            def snapshot(self):
                s = snaps[min(idx[0], len(snaps) - 1)]
                idx[0] += 1
                return s
            def prayer(self): return _make_prayer(active=["PROTECT_FROM_MELEE"], quick_active=True, prayer=25)
            def varbits(self, ids): return {"varbits": {"4102": 16384, "4103": 1}}
            def entities(self, radius=16): return {"npcs": _archers(4)}

        cua = _NoopCua(clock_ref=now, lock_delay_s=2.8)
        g = combat_guard.CombatGuard(live=True, hp_floor=16, rpc=EscalateRpc(), cua=cua, clock=lambda: now[0])
        res = g.poll_once()
        self.assertEqual(res["status"], "executed")
        self.assertEqual(res["action"], "emergency_teleport")
        self.assertGreaterEqual(res["lock_wait_ms"], 2700.0)
        # Bookkeeping follows effective_decision (emergency_teleport sets _tele_latch, NOT _last_eat_tick!)
        self.assertIsNotNone(g._tele_latch)
        self.assertIsNone(g._last_eat_tick)

        # Confirmed death inside lock aborts open_inventory_tab with ZERO clicks
        snaps_dead = [
            _make_snap(tick=700, hp=8, max_hp=37, prayer=25, active_tab=5, attackers=_archers(1)),
            _make_snap(tick=701, hp=0, max_hp=37, prayer=25, active_tab=5, attackers=_archers(1)),
        ]
        idx2 = [0]

        class DeadInLockRpc:
            def snapshot(self):
                s = snaps_dead[min(idx2[0], len(snaps_dead) - 1)]
                idx2[0] += 1
                return s
            def prayer(self): return _make_prayer(active=["PROTECT_FROM_MELEE"], quick_active=True, prayer=25)
            def varbits(self, ids): return {"varbits": {"4102": 16384, "4103": 1}}
            def entities(self, radius=16): return {"npcs": _archers(1)}

        cua2 = _NoopCua(clock_ref=now)
        g2 = combat_guard.CombatGuard(live=True, rpc=DeadInLockRpc(), cua=cua2, clock=lambda: now[0])
        r_dead = g2.poll_once()
        self.assertEqual(r_dead["status"], "aborted_stale_after_lock")
        self.assertEqual(len(cua2.dispatched), 0)

    def test_in_lock_resamples_wall_ms_so_fresh_snap_ts_never_triggers_negative_skew(self) -> None:
        now = [100.0]
        wall = [1700000000000]
        snap0 = _make_snap(tick=900, hp=8, max_hp=37, prayer=25, attackers=[{"name": "Ogre", "combat_level": 53, "tile": [2768, 2765, 0]}])
        snap0["ts_ms"] = wall[0]
        snap1 = _make_snap(tick=900, hp=8, max_hp=37, prayer=25, attackers=[{"name": "Ogre", "combat_level": 53, "tile": [2768, 2765, 0]}])
        snap1["ts_ms"] = wall[0] + 20  # 20ms newer than pre-lock wall_ms!
        calls = [0]

        class AdvancingWallRpc:
            def snapshot(self):
                calls[0] += 1
                if calls[0] == 1:
                    return snap0
                wall[0] += 20
                return snap1
            def prayer(self): return _make_prayer(active=["PROTECT_FROM_MELEE"], quick_active=True, prayer=25)
            def varbits(self, ids): return {"varbits": {"4102": 16384, "4103": 1}}
            def entities(self, radius=16): return {"npcs": [{"name": "Ogre", "combat_level": 53, "tile": [2768, 2765, 0], "distance": 1, "actions": ["Attack"]}]}

        cua = _NoopCua(clock_ref=now)
        g = combat_guard.CombatGuard(live=True, hp_floor=10, rpc=AdvancingWallRpc(), cua=cua, clock=lambda: now[0], wall_ms=lambda: wall[0])
        res = g.poll_once()
        self.assertEqual(res["status"], "executed")
        self.assertEqual(res["action"], "eat_food")

    def test_solo_melee_at_hp8_eats_normally_while_lone_unprotected_archer_triggers_b2(self) -> None:
        # Solo melee at hp=8 with food -> eats normally (NO spurious teleport)
        snap_melee = _make_snap(tick=800, hp=8, max_hp=37, prayer=25, attackers=[{"name": "Ogre", "combat_level": 53, "tile": [2768, 2765, 0]}])
        dec_melee = combat_guard.evaluate_guard_action(
            snap_melee, _make_prayer(active=["PROTECT_FROM_MELEE"]), hp_floor=10,
        )
        self.assertEqual(dec_melee["action"], "eat_food")

        # Lone unprotected archer at hp=8 -> Branch B2 emergency_teleport
        snap_arch = _make_snap(tick=800, hp=8, max_hp=37, prayer=25, attackers=_archers(1))
        dec_arch = combat_guard.evaluate_guard_action(
            snap_arch, _make_prayer(active=["PROTECT_FROM_MELEE"]), hp_floor=10,
        )
        self.assertEqual(dec_arch["action"], "emergency_teleport")

        # If switch to missiles is actively pending and hp=8 (>5), Branch B2 waits instead of panicking!
        dec_arch_pending = combat_guard.evaluate_guard_action(
            snap_arch, _make_prayer(active=["PROTECT_FROM_MELEE"]), hp_floor=10,
            pending_guard_overheads={"missiles": {"expires_ms": 101800.0}},
            now_mono_ms=100500.0,
        )
        self.assertEqual(dec_arch_pending["action"], "eat_food")

    def test_click_npc_strict_distance_fail_closed_index_and_live_runner_max_dist(self) -> None:
        # Adjacent moving Spider (19050, dist=1) MUST beat distant stationary Spider (19045, dist=12)!
        npcs = [
            {"index": 19045, "name": "Spider", "in_viewport": True, "is_moving": False, "distance": 12,
             "actions": ["Attack"], "clickbox": [300, 100, 20, 20]},
            {"index": 19050, "name": "Spider", "in_viewport": True, "is_moving": True, "distance": 1,
             "actions": ["Attack"], "clickbox": [240, 160, 20, 20]},
        ]
        picked = click_npc.select_npc(npcs, name="Spider", verb="Attack")
        self.assertEqual(picked["index"], 19050)

        # Explicit missing index 19050 fails closed with npc_index_unavailable (never clicks 19045!)
        only_far = [npcs[0]]
        snap = {"window": {"viewport": [4, 4, 512, 334]}, "last_selection": {"ts_ms": 1}}

        class _Rpc:
            def snapshot(self): return snap
            def entities(self, radius=16): return {"npcs": only_far}

        res = click_npc.click_npc(name="Spider", verb="Attack", index=19050, rpc=_Rpc())
        self.assertFalse(res["ok"])
        self.assertEqual(res["attempts"], 1)
        self.assertEqual(res["error"], "npc_index_unavailable")

        # live_runners.py passes max_dist=8.0 default for Attack verb and preserves radius=0!
        captured: Dict[str, Any] = {}

        def _fake_click(**kw):
            captured.update(kw)
            return {"ok": True, "status": "completed"}

        class _SnapRpc:
            def snapshot(self): return {"tick": 100, "player": {"tile": [2768, 2764, 0], "hp": 37, "max_hp": 37}}

        execs = live_runners.build_live_executors(rpc=_SnapRpc(), click_npc_fn=_fake_click)
        ctx = types.SimpleNamespace(
            job_id="j1",
            kind="interact",
            spec={"steps": [{"op": "click_npc", "npc_name": "Spider", "action": "Attack", "radius": 0}]},
            dispatch_step=lambda _name, fn: fn(),
        )
        execs["interact"](ctx)
        self.assertEqual(captured["radius"], 0)
        self.assertEqual(captured["max_dist"], 8.0)
        self.assertFalse(captured["allow_index_fallback"])


if __name__ == "__main__":
    unittest.main()
