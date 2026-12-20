#!/usr/bin/env python3
"""Unit tests for tools/reflex_fastpath.py (zero-combat Gate-0, TOC hash, circuit breaker, shadow/active modes)."""
from __future__ import annotations

import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path

_TOOLS = Path(__file__).resolve().parent.parent
if str(_TOOLS) not in sys.path:
    sys.path.insert(0, str(_TOOLS))

import reflex_fastpath as rf  # noqa: E402


def _safe_snap(**overrides) -> dict:
    base = {
        "logged_in": True,
        "player": {"x": 3165, "y": 3488, "plane": 0, "hp": 29, "max_hp": 29, "in_combat": False},
        "combat": {"in_combat": False, "attackers": []},
        "bank": {"open": False},
        "dialogue": {"open": False},
        "ge": {"open": False},
        "inventory": [{"id": 590, "name": "Tinderbox", "qty": 1}, {"id": 1519, "name": "Willow logs", "qty": 27}],
    }
    base.update(overrides)
    return base


class TestReflexFastPath(unittest.TestCase):
    def test_gate0_blocks_combat_dungeon_wilderness_low_hp_and_hazards(self) -> None:
        # Combat blocked
        ok, reason = rf.check_safe_non_combat_env(_safe_snap(combat={"in_combat": True, "attackers": [{"id": 1}]}))
        self.assertFalse(ok)
        self.assertIn("combat", reason)

        # Dungeon blocked
        s_dung = _safe_snap()
        s_dung["player"]["y"] = 9620
        ok, _ = rf.check_safe_non_combat_env(s_dung)
        self.assertFalse(ok)

        # Wilderness blocked
        s_wild = _safe_snap()
        s_wild["player"]["x"], s_wild["player"]["y"] = 3100, 3600
        ok, reason = rf.check_safe_non_combat_env(s_wild)
        self.assertFalse(ok)
        self.assertEqual(reason, "wilderness_zone")

        # Low HP (<50%) blocked
        s_hp = _safe_snap()
        s_hp["player"]["hp"] = 12
        ok, reason = rf.check_safe_non_combat_env(s_hp)
        self.assertFalse(ok)
        self.assertIn("hp_below_50pct", reason)

        # Forbidden verbs (Drop / Attack / GE Confirm) blocked even in safe zone
        for bad in ('drop("Rune scimitar")', 'interact(NPC:"Guard", op:"Attack")', 'ge("Confirm offer")'):
            ok, _ = rf.evaluate_osrs_candidate_gate0("train firemaking", bad, _safe_snap())
            self.assertFalse(ok, f"Expected Gate-0 block on {bad}")

    def test_shadow_mode_never_executes_and_writes_0600_dpo_log(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            dpo_path = Path(td) / "reflex_dpo.jsonl"
            fp = rf.ReflexFastPath(
                scorer=lambda goal, cands: (0, 0.94),
                mode="shadow",
                tau=0.88,
                dpo_log_path=dpo_path,
            )
            ents = {"objects": [{"id": 26185, "name": "Forester's Campfire", "actions": ["Tend-to"], "in_viewport": True, "tile": [3166, 3488, 0]}]}
            res = fp.evaluate_turn(goal="Add willow logs to campfire for player_name", snap=_safe_snap(), entities=ents)
            self.assertFalse(res["execute_local"])
            self.assertTrue(res["would_execute_local"])
            self.assertEqual(res["reason"], "shadow_mode_no_click")
            # Verify 0600 permissions & RSN scrubbed
            mode_bits = stat.S_IMODE(os.stat(dpo_path).st_mode)
            self.assertEqual(mode_bits, 0o600)
            text = dpo_path.read_text()
            self.assertNotIn("player_name", text)
            self.assertIn("[USER]", text)

    def test_active_mode_enforces_toc_hash_and_circuit_breaker(self) -> None:
        fp = rf.ReflexFastPath(scorer=lambda goal, cands: (0, 0.93), mode="active", tau=0.88)
        ents = {"objects": [{"id": 26185, "name": "Forester's Campfire", "actions": ["Tend-to"], "in_viewport": True, "tile": [3166, 3488, 0]}]}
        snap0 = _safe_snap()
        snap_drifted = _safe_snap()
        snap_drifted["player"]["x"] = 3170

        # TOC mismatch -> ABSTAIN fail-closed
        res_drift = fp.evaluate_turn(goal="tend campfire", snap=snap0, entities=ents, fresh_snap_fn=lambda: snap_drifted)
        self.assertFalse(res_drift["execute_local"])
        self.assertEqual(res_drift["reason"], "toc_state_hash_mismatch")

        # Matching TOC -> allowed
        res_ok = fp.evaluate_turn(goal="tend campfire", snap=snap0, entities=ents, fresh_snap_fn=lambda: snap0)
        self.assertTrue(res_ok["execute_local"])

        # Circuit breaker trips on 2 consecutive missed clicks
        fp.breaker.record_active_result(False)
        self.assertFalse(fp.breaker.tripped)
        fp.breaker.record_active_result(False)
        self.assertTrue(fp.breaker.tripped)

        res_tripped = fp.evaluate_turn(goal="tend campfire", snap=snap0, entities=ents, fresh_snap_fn=lambda: snap0)
        self.assertFalse(res_tripped["execute_local"])
        self.assertIn("circuit_breaker_tripped", res_tripped["reason"])

    def test_gate0_blocks_multichoice_dialogue_options_and_daemon_state(self) -> None:
        import reflex_daemon as rd

        # Multi-choice dialogue MUST abstain fail-closed
        snap_opts = _safe_snap(dialogue={"open": True, "options": [{"text": "Yes"}, {"text": "No"}]})
        ok, reason = rf.evaluate_osrs_candidate_gate0("continue exam", 'fast_step(mode:"dialogue")', snap_opts)
        self.assertFalse(ok)
        self.assertEqual(reason, "multichoice_dialogue_options_escalate")

        # Plain Continue dialogue (empty options) is allowed
        snap_cont = _safe_snap(dialogue={"open": True, "options": []})
        ok2, _ = rf.evaluate_osrs_candidate_gate0("continue dialogue", 'fast_step(mode:"dialogue")', snap_cont)
        self.assertTrue(ok2)

        # Daemon never chains on multi-choice options and harvests 0600 DPO
        with tempfile.TemporaryDirectory() as td:
            dpo_path = Path(td) / "daemon_dpo.jsonl"
            st = rd.ReflexDaemonState(
                scorer=lambda g, cands: (0, 0.99),
                mode="active",
                tau=0.95,
                safe_only=True,
                dpo_path=dpo_path,
            )
            out = st.handle_after_tool({
                "source": "rs",
                "args": ["verified-click", "--button", "left", "--until", "dialogue_open"],
                "intent": "Talk to examiner",
                "ok": True,
                "snap": snap_opts,
                "fresh_snap": snap_opts,
            })
            self.assertTrue(out["ok"])
            self.assertEqual(out["chain_note"], "")
            self.assertEqual(st.local_chains, 0)


# ---------------------------------------------------------------------------
# Track 2: per-class conformal gates, expanded safe chains, native RFLXQ8V2 backend
# ---------------------------------------------------------------------------
import json  # noqa: E402
import textwrap  # noqa: E402
from unittest import mock  # noqa: E402

import reflex_daemon as rd  # noqa: E402


class _FakeDaemon(rd.ReflexDaemonState):
    """Daemon with scripted snapshots and recorded (non-live) follow-up execution."""

    def __init__(self, snaps: list[dict], exec_results: dict[str, bool] | None = None, **kw) -> None:
        super().__init__(**kw)
        self._snaps = list(snaps)
        self._last_snap = snaps[0] if snaps else _safe_snap()
        self.exec_results = exec_results or {}
        self.executed: list[str] = []
        self.hint = ""

    def _build_candidates(self, target_hint: str, seed_key: str) -> list[dict]:
        self.hint = target_hint
        return super()._build_candidates(target_hint, seed_key)

    def _fetch_snap(self) -> dict:
        if self._snaps:
            self._last_snap = self._snaps.pop(0)
        return self._last_snap

    def _execute_followup(self, label: str) -> tuple[bool, bool, str]:
        self.executed.append(label)
        cls = rf.classify_reflex_action(label)
        ok = self.exec_results.get(label, True)
        return cls != rf.CLASS_READ_ONLY, ok, json.dumps({"step": label, "ok": ok})


def _daemon(td: str, snaps: list[dict], probs: dict[str, float] | None = None, **kw) -> _FakeDaemon:
    kw.setdefault("mode", "active")
    kw.setdefault("safe_only", True)
    probs = probs or {}
    st = _FakeDaemon(snaps, scorer=lambda g, c: (0, 0.0), dpo_path=Path(td) / "daemon_dpo.jsonl", **kw)

    def _score(goal: str, cands: list[dict]) -> tuple[int, float]:
        # Agrees with the expected label (target hint) at a scripted probability (default 0.99).
        for i, c in enumerate(cands):
            if c["label"] == st.hint:
                return i, probs.get(st.hint, 0.99)
        return 0, 0.99

    st.scorer = _score
    return st


def _dpo_rows(td: str) -> list[dict]:
    p = Path(td) / "daemon_dpo.jsonl"
    return [json.loads(l) for l in p.read_text().splitlines()] if p.exists() else []


_WITHDRAW_CALL = {"source": "rs", "args": ["fast-step", "bank", "--withdraw", "Lobster"], "intent": "Withdraw food", "ok": True}
_DEPOSIT_ALL_CALL = {"source": "rs", "args": ["fast-step", "bank", "--deposit-gear"], "intent": "Deposit all", "ok": True}
_GE_OPEN_CALL = {"source": "terminal", "args": ["ge"], "intent": "Check GE offers", "ok": True}
_CLICK_CALL = {"source": "rs", "args": ["verified-click", "--button", "left", "--until", "dialogue_open"], "intent": "Talk", "ok": True}


class TestPerClassConformalGates(unittest.TestCase):
    def test_classify_reflex_action_classes(self) -> None:
        for lbl in ("observe(bank)", "observe(ge)", "observe(modals)", 'wait("idle")', 'wait("dest_remaining<=2")'):
            self.assertEqual(rf.classify_reflex_action(lbl), rf.CLASS_READ_ONLY, lbl)
        for lbl in (rf.LABEL_DIALOGUE_STEP, rf.LABEL_GE_STEP, rf.LABEL_MODAL_STEP, rf.LABEL_BANK_CLOSE,
                    'fast_step(bank, action:"withdraw", item:"Lobster")', 'fast_step(mode:"equip")'):
            self.assertEqual(rf.classify_reflex_action(lbl), rf.CLASS_DETERMINISTIC_UI, lbl)
        for lbl in ('use_object("Bank booth", op:"Bank")', 'interact(NPC:"Man", op:"Pickpocket")',
                    'traverse(target:"Lumbridge")', 'verified_click(btn:"left", until:"any")',
                    'fast_step(mode:"walk")', 'fast_step(mode:"travel")', "pointer:batch_click_sequence"):
            self.assertEqual(rf.classify_reflex_action(lbl), rf.CLASS_WORLD_MUTATING, lbl)
        self.assertEqual(rf.classify_reflex_action(rf.ESCALATE_CMD), rf.CLASS_ESCALATE)

    def test_cli_defaults_and_legacy_tau_alias(self) -> None:
        a = rd.build_arg_parser().parse_args([])
        self.assertEqual((a.tau_readonly, a.tau_ui, a.tau_mutating), (0.90, 1.01, 1.01))
        self.assertEqual(a.backend, "mps")
        self.assertEqual(rd.build_arg_parser().parse_args(["--tau", "0.97"]).tau_mutating, 0.97)
        self.assertEqual(rd.build_arg_parser().parse_args(["--tau-mutating", "0.93"]).tau_mutating, 0.93)
        self.assertEqual(rd.build_arg_parser().parse_args(["--backend", "native_rflxq8"]).backend, "native_rflxq8")
        st = rd.ReflexDaemonState(scorer=lambda g, c: (0, 1.0))
        self.assertEqual((st.tau_readonly, st.tau_ui, st.tau_mutating), (0.90, 1.01, 1.01))
        legacy = rd.ReflexDaemonState(scorer=lambda g, c: (0, 1.0), tau=0.95)
        self.assertEqual(legacy.tau_mutating, 0.95)
        self.assertEqual(legacy.tau, 0.95)
        self.assertEqual(legacy.tau_for_class(rf.CLASS_DETERMINISTIC_UI), 1.01)
        self.assertEqual(legacy.tau_for_class(rf.CLASS_READ_ONLY), 0.90)

    def test_dialogue_continue_is_ui_class_and_fail_closed_by_default(self) -> None:
        snap = _safe_snap(dialogue={"open": True, "options": []})
        with tempfile.TemporaryDirectory() as td:
            st = _daemon(td, [snap])
            fu = st._infer_safe_followup('verified_click(btn:"left", until:"dialogue_open")', snap, set())
            self.assertEqual(fu, ("Continue open dialogue", rf.LABEL_DIALOGUE_STEP, rf.CLASS_DETERMINISTIC_UI))
            out = st.handle_after_tool(dict(_CLICK_CALL, snap=snap))
            self.assertEqual(out["chain_note"], "")
            self.assertEqual(st.executed, [])
            self.assertEqual(st.class_abstains[rf.CLASS_DETERMINISTIC_UI], 1)
            chain_rows = [r for r in _dpo_rows(td) if r["mode"] == "daemon_chain_abstain"]
            self.assertEqual(len(chain_rows), 1)
            self.assertEqual(chain_rows[0]["action_class"], "deterministic_ui")
            self.assertEqual(chain_rows[0]["gate0_reason"], "policy_fail_closed")
            self.assertEqual(chain_rows[0]["required_tau"], 1.01)
            self.assertEqual(stat.S_IMODE(os.stat(Path(td) / "daemon_dpo.jsonl").st_mode), 0o600)

    def test_dialogue_runs_when_ui_tau_cleared_and_ui_independent_of_mutating(self) -> None:
        snap = _safe_snap(dialogue={"open": True, "options": []})
        with tempfile.TemporaryDirectory() as td:
            # UI cleared, world_mutating still fail-closed -> dialogue executes.
            st = _daemon(td, [snap], probs={rf.LABEL_DIALOGUE_STEP: 0.97}, tau_ui=0.95, tau_mutating=1.01)
            out = st.handle_after_tool(dict(_CLICK_CALL, snap=snap, fresh_snap=snap))
            self.assertEqual(st.executed, [rf.LABEL_DIALOGUE_STEP])
            self.assertIn("deterministic_ui", out["chain_note"])
            h = st.health()
            self.assertEqual((h["ro_steps"], h["ui_steps"], h["mut_steps"]), (0, 1, 0))
        with tempfile.TemporaryDirectory() as td:
            # Mutating cleared but UI fail-closed -> dialogue must NOT execute.
            st = _daemon(td, [snap], probs={rf.LABEL_DIALOGUE_STEP: 0.99}, tau_ui=1.01, tau_mutating=0.5)
            st.handle_after_tool(dict(_CLICK_CALL, snap=snap, fresh_snap=snap))
            self.assertEqual(st.executed, [])
        with tempfile.TemporaryDirectory() as td:
            # Below UI tau -> conformal abstain (not policy).
            st = _daemon(td, [snap], probs={rf.LABEL_DIALOGUE_STEP: 0.80}, tau_ui=0.95)
            st.handle_after_tool(dict(_CLICK_CALL, snap=snap, fresh_snap=snap))
            self.assertEqual(st.executed, [])
            self.assertEqual([r["gate0_reason"] for r in _dpo_rows(td) if r["mode"] == "daemon_chain_abstain"], ["conformal_abstain"])

    def test_bank_followups_observe_then_ui_close_gated_by_tau_ui(self) -> None:
        bank = _safe_snap(bank={"open": True})
        gold_withdraw = 'fast_step(bank, action:"withdraw", item:"Lobster")'
        gold_deposit_all = 'fast_step(bank, action:"deposit_all")'
        with tempfile.TemporaryDirectory() as td:
            st = _daemon(td, [bank, bank, bank, bank])
            self.assertEqual(st._infer_safe_followup(gold_withdraw, bank, set(), gold_withdraw),
                             ("Inspect opened bank contents", "observe(bank)", rf.CLASS_READ_ONLY))
            # Single-item withdraw must NOT prematurely auto-close the bank mid-loadout!
            self.assertIsNone(st._infer_safe_followup("observe(bank)", bank, {"observe(bank)"}, gold_withdraw))
            # Terminal deposit_all DOES infer LABEL_BANK_CLOSE (gated by tau_ui).
            self.assertEqual(st._infer_safe_followup("observe(bank)", bank, {"observe(bank)"}, gold_deposit_all)[1:],
                             (rf.LABEL_BANK_CLOSE, rf.CLASS_DETERMINISTIC_UI))
            # Planner merely read the bank -> no close inference.
            self.assertIsNone(st._infer_safe_followup("observe(bank)", bank, {"observe(bank)"}, "observe(bank)"))
            st.handle_after_tool(dict(_DEPOSIT_ALL_CALL, snap=bank))
            self.assertEqual(st.executed, ["observe(bank)"])  # close abstained (tau_ui=1.01)
            self.assertEqual(st.class_steps[rf.CLASS_READ_ONLY], 1)
            self.assertEqual(st.class_abstains[rf.CLASS_DETERMINISTIC_UI], 1)
        with tempfile.TemporaryDirectory() as td:
            st = _daemon(td, [bank] * 6, probs={rf.LABEL_BANK_CLOSE: 0.99}, tau_ui=0.95)
            st.handle_after_tool(dict(_DEPOSIT_ALL_CALL, snap=bank))
            self.assertEqual(st.executed[:2], ["observe(bank)", rf.LABEL_BANK_CLOSE])
            # observe(bank) -> close (UI) -> observe(player) verification (read-only)
            self.assertEqual((st.class_steps[rf.CLASS_READ_ONLY], st.class_steps[rf.CLASS_DETERMINISTIC_UI]), (2, 1))
        with tempfile.TemporaryDirectory() as td:
            st = _daemon(td, [bank] * 6, probs={rf.LABEL_BANK_CLOSE: 0.99}, tau_ui=0.95)
            st.handle_after_tool(dict(_WITHDRAW_CALL, snap=bank))
            self.assertEqual(st.executed, ["observe(bank)"])  # never closes mid-withdraw!

    def test_ge_collect_ui_with_readonly_fallback(self) -> None:
        ge_ready = _safe_snap(ge={"open": True, "ready_slots": [2]})
        ge_idle = _safe_snap(ge={"open": True, "slots": [{"slot": 0, "state": "BUYING"}]})
        self.assertEqual(rf.ge_ready_slots(_safe_snap(ge={"open": True, "slots": [{"slot": 3, "state": "BOUGHT"}]})), [3])
        self.assertEqual(rf.ge_ready_slots(_safe_snap(ge={"open": True, "ready_slots": 2})), [0, 1])
        self.assertEqual(rf.ge_ready_slots(ge_idle), [])
        with tempfile.TemporaryDirectory() as td:
            st = _daemon(td, [ge_ready] * 4)
            opts = st._followup_options("observe(ge)", ge_ready, set(), "observe(ge)")
            self.assertEqual([o[1:] for o in opts], [(rf.LABEL_GE_STEP, rf.CLASS_DETERMINISTIC_UI)])
            opts2 = st._followup_options("observe(player)", ge_ready, set(), "observe(player)")
            self.assertEqual([o[1] for o in opts2], [rf.LABEL_GE_STEP, "observe(ge)"])
            self.assertEqual([o[1] for o in st._followup_options("observe(player)", ge_idle, set())], ["observe(ge)"])
            # tau_ui fail-closed: GE collect abstains + logged, read-only observe(ge) still runs.
            st.handle_after_tool(dict(_GE_OPEN_CALL, args=["player"], snap=ge_ready))
            self.assertEqual(st.executed[0], "observe(ge)")
            self.assertEqual(st.class_abstains[rf.CLASS_DETERMINISTIC_UI], 1)
            rows = [r for r in _dpo_rows(td) if r["mode"] == "daemon_chain_abstain"]
            self.assertEqual(rows[0]["planner_choice"], rf.LABEL_GE_STEP)
        with tempfile.TemporaryDirectory() as td:
            st = _daemon(td, [ge_ready] * 4, probs={rf.LABEL_GE_STEP: 0.99}, tau_ui=0.95)
            st.handle_after_tool(dict(_GE_OPEN_CALL, snap=ge_ready))
            self.assertEqual(st.executed[0], rf.LABEL_GE_STEP)

    def test_benign_modal_followups_and_cutscene_never_benign(self) -> None:
        qs = _safe_snap(ui_modals={"in_cutscene": False, "quest_scroll": {"open": True, "title": "Quest complete"}})
        cut = _safe_snap(ui_modals={"in_cutscene": True, "quest_scroll": {"open": True}})
        ws = _safe_snap(ui_modals={"world_switcher": {"open": True}, "welcome_screen": {"open": True}})
        self.assertEqual(rf.benign_modal_open(qs), "quest_scroll")
        self.assertEqual(rf.benign_modal_open(cut), "")
        self.assertEqual(rf.benign_modal_open(ws), "")
        with tempfile.TemporaryDirectory() as td:
            st = _daemon(td, [qs] * 4)
            self.assertEqual([o[1:] for o in st._followup_options("observe(player)", qs, set())],
                             [(rf.LABEL_MODAL_STEP, rf.CLASS_DETERMINISTIC_UI), ("observe(modals)", rf.CLASS_READ_ONLY)])
            st.handle_after_tool(dict(_CLICK_CALL, args=["player"], source="terminal", snap=qs))
            self.assertEqual(st.executed[0], "observe(modals)")
            self.assertNotIn(rf.LABEL_MODAL_STEP, st.executed)
            self.assertNotIn(rf.LABEL_MODAL_STEP, [o[1] for o in st._followup_options("observe(player)", cut, set())])

    def test_gate0_blocks_combat_dungeon_and_multichoice_chains(self) -> None:
        dlg_cont = {"open": True, "options": []}
        combat = _safe_snap(dialogue=dlg_cont, combat={"in_combat": True, "attackers": [{"id": 1}]})
        dungeon = _safe_snap(dialogue=dlg_cont)
        dungeon["player"]["y"] = 4300
        multi = _safe_snap(dialogue={"open": True, "options": [{"text": "Yes"}, {"text": "No"}]}, ge={"open": True, "ready_slots": [1]})
        for snap, expect_block in ((combat, True), (dungeon, True), (multi, False)):
            with tempfile.TemporaryDirectory() as td:
                st = _daemon(td, [snap], probs={rf.LABEL_DIALOGUE_STEP: 0.999}, tau_ui=0.5, tau_readonly=0.5)
                out = st.handle_after_tool(dict(_CLICK_CALL, snap=snap, fresh_snap=snap))
                self.assertEqual(st.executed, [])
                self.assertEqual(out["chain_note"], "")
                self.assertEqual(st.breaker.gate0_blocks > 0, expect_block)
        self.assertEqual(rd.ReflexDaemonState(scorer=lambda g, c: (0, 1.0))._followup_options("x", multi, set()), [])
        # Gate-0 accepts every new follow-up label in a safe overworld snapshot.
        for lbl in ("observe(ge)", "observe(modals)", rf.LABEL_GE_STEP, rf.LABEL_MODAL_STEP, rf.LABEL_BANK_CLOSE):
            ok, why = rf.evaluate_osrs_candidate_gate0("safe follow-up", lbl, _safe_snap())
            self.assertTrue(ok, f"{lbl}: {why}")

    def test_toc_hash_recheck_blocks_ui_dispatch(self) -> None:
        bank = _safe_snap(bank={"open": True})
        drifted = _safe_snap(bank={"open": True})
        drifted["player"]["x"] += 3
        with tempfile.TemporaryDirectory() as td:
            # step0 observe(bank) (RO, no TOC check) -> step1 refetch=bank -> close needs fresh TOC (drifted) -> abort.
            st = _daemon(td, [bank, drifted, drifted], probs={rf.LABEL_BANK_CLOSE: 0.99}, tau_ui=0.9)
            st.handle_after_tool(dict(_DEPOSIT_ALL_CALL, snap=bank))
            self.assertEqual(st.executed, ["observe(bank)"])

    def test_ui_breaker_isolated_from_readonly_and_mutating(self) -> None:
        ge_ready = _safe_snap(ge={"open": True, "ready_slots": [0]})
        with tempfile.TemporaryDirectory() as td:
            st = _daemon(td, [ge_ready] * 6, probs={rf.LABEL_GE_STEP: 0.99}, tau_ui=0.9)
            st.ui_breaker.record_active_result(False)
            st.ui_breaker.record_active_result(False)
            self.assertTrue(st.ui_breaker.tripped)
            self.assertFalse(st.mut_breaker.tripped)
            self.assertFalse(st.breaker.tripped)
            st.handle_after_tool(dict(_GE_OPEN_CALL, args=["player"], snap=ge_ready))
            self.assertNotIn(rf.LABEL_GE_STEP, st.executed)
            self.assertEqual(st.executed[0], "observe(ge)")  # read-only keeps running
            h = st.health()
            self.assertTrue(h["ui_breaker_tripped"])
            self.assertFalse(h["mut_breaker_tripped"])
            self.assertGreaterEqual(h["ui_breaker_skips"], 1)
            self.assertGreaterEqual(h["ro_steps"], 1)
        with tempfile.TemporaryDirectory() as td:
            # UI click misses only trip the UI breaker.
            dlg = _safe_snap(dialogue={"open": True, "options": []})
            st = _daemon(td, [dlg] * 6, probs={rf.LABEL_DIALOGUE_STEP: 0.99}, tau_ui=0.9,
                         exec_results={rf.LABEL_DIALOGUE_STEP: False})
            st.handle_after_tool(dict(_CLICK_CALL, snap=dlg))
            st.handle_after_tool(dict(_CLICK_CALL, snap=dlg))
            self.assertTrue(st.ui_breaker.tripped)
            self.assertFalse(st.mut_breaker.tripped)
            self.assertEqual(st.breaker.deaths, 0)
        with tempfile.TemporaryDirectory() as td:
            # A death stops every class, including read-only.
            bank = _safe_snap(bank={"open": True})
            st = _daemon(td, [bank] * 3, tau_readonly=0.5)
            st.breaker.record_death()
            st.handle_after_tool(dict(_WITHDRAW_CALL, snap=bank))
            self.assertEqual(st.executed, [])

    def test_health_exposes_per_class_counters_and_backend(self) -> None:
        st = rd.ReflexDaemonState(
            scorer=lambda g, c: (0, 1.0), tau_ui=0.97,
            backend_info={"backend": "mps", "backend_requested": "native_rflxq8", "fallback_reason": "FileNotFoundError: x"},
        )
        h = st.health()
        for k in ("ro_steps", "ui_steps", "mut_steps", "tau_readonly", "tau_ui", "tau_mutating", "backend",
                  "backend_requested", "backend_fallback_reason", "ui_breaker_tripped", "mut_breaker_tripped"):
            self.assertIn(k, h)
        self.assertEqual((h["tau_readonly"], h["tau_ui"], h["tau_mutating"]), (0.90, 0.97, 1.01))
        self.assertEqual(h["backend"], "mps")
        self.assertEqual(h["backend_requested"], "native_rflxq8")

    def test_shadow_dpo_tags_action_class(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            st = _daemon(td, [_safe_snap()], mode="shadow")
            st.handle_after_tool(dict(_WITHDRAW_CALL, snap=_safe_snap()))
            rows = _dpo_rows(td)
            self.assertEqual(rows[0]["mode"], "daemon_shadow")
            self.assertEqual(rows[0]["action_class"], "deterministic_ui")
            self.assertEqual(rows[0]["required_tau"], 1.01)
            self.assertEqual(st.executed, [])

    def test_execute_followup_command_mapping_and_parallel_snapshot(self) -> None:
        calls: list[list[str]] = []

        def fake_run_json(cmd, timeout=8.0, cwd=None):
            calls.append(list(cmd))
            sub = cmd[1]
            if sub == "fast-step":
                return {"status": "verified", "steps": 1}
            if sub == "ge":
                return {"open": True, "slots": [{"slot": 1, "state": "SOLD"}]}
            if sub == "modals":
                return {"in_cutscene": False, "quest_scroll": {"open": True}}
            if sub == "player":
                return {"logged_in": True, "tick": 5, "player": {"x": 3200, "y": 3200, "plane": 0, "hp": 10, "max_hp": 10}}
            if sub == "bank":
                return {"open": False}
            return {}

        st = rd.ReflexDaemonState(scorer=lambda g, c: (0, 1.0), osrs_term="osrs-term", rs_bin="rs")
        with mock.patch.object(rd, "_run_json", side_effect=fake_run_json):
            self.assertEqual(st._execute_followup(rf.LABEL_GE_STEP)[:2], (True, True))
            self.assertEqual(calls[-1], ["rs", "fast-step", "ge", "--action", "collect", "--max-steps", "2", "--judge", "off"])
            st._execute_followup(rf.LABEL_BANK_CLOSE)
            self.assertEqual(calls[-1], ["rs", "fast-step", "bank", "--action", "close", "--max-steps", "1", "--judge", "off"])
            st._execute_followup(rf.LABEL_MODAL_STEP)
            self.assertEqual(calls[-1], ["rs", "fast-step", "modal", "--max-steps", "1", "--judge", "off"])
            st._execute_followup(rf.LABEL_DIALOGUE_STEP)
            self.assertEqual(calls[-1], ["rs", "fast-step", "dialogue", "--max-steps", "1", "--judge", "off"])
            is_click, ok, digest = st._execute_followup("observe(ge)")
            self.assertEqual((is_click, ok), (False, True))
            self.assertEqual(json.loads(digest)["ready_slots"], [1])
            self.assertEqual(json.loads(st._execute_followup("observe(modals)")[2])["benign"], "quest_scroll")
            snap = st._fetch_snap()
        # Clean handoff & already-closed UI statuses must NOT trip ui_breaker; _error is surfaced cleanly.
        with mock.patch.object(rd, "_run_json", return_value={"status": "no_dialogue", "steps": 0}):
            is_click, ok, digest = st._execute_followup(rf.LABEL_DIALOGUE_STEP)
            self.assertEqual((is_click, ok), (False, True))
            self.assertEqual(json.loads(digest)["status"], "no_dialogue")
        with mock.patch.object(rd, "_run_json", return_value={"_error": "timeout"}):
            is_click, ok, digest = st._execute_followup(rf.LABEL_DIALOGUE_STEP)
            self.assertEqual((is_click, ok), (True, False))
            self.assertEqual(json.loads(digest)["status"], "error:timeout")
        self.assertTrue(snap["ge"]["open"])
        self.assertEqual(rf.ge_ready_slots(snap), [1])
        self.assertEqual(rf.benign_modal_open(snap), "quest_scroll")


_FAKE_SERVE = textwrap.dedent(r"""
    #!/usr/bin/env python3
    import json, os, sys
    state = os.environ.get("FAKE_SERVE_STATE")
    first = False
    if state:
        n = int(open(state).read() or 0) if os.path.exists(state) else 0
        open(state, "w").write(str(n + 1))
        first = n == 0
    if not os.path.isfile(sys.argv[1]):
        print(json.dumps({"ready": False}), flush=True); sys.exit(1)
    print(json.dumps({"ready": True, "proto": "reflex_osrs_serve.v1"}), flush=True)
    for line in sys.stdin:
        parts = [int(x) for x in line.split()]
        if not parts:
            continue
        if first:
            sys.exit(3)  # simulate a crash on the very first request
        n = parts[0]; anchors = parts[1:1 + n]; toks = parts[1 + n:]
        if len(anchors) != n or not toks or any(a >= len(toks) for a in anchors):
            print(json.dumps({"ok": False, "error": "bad_request"}), flush=True); continue
        w = [float(i + 1) for i in range(n)]
        tot = sum(w) + 1e-30
        print(json.dumps({"ok": True, "candidate_probs": [x / tot for x in w], "abstain_prob": 1e-30,
                          "elapsed_ms": 12.5, "sme2_hits": 4242}), flush=True)
""").lstrip()


class _FakeTok:
    cls_token_id = None
    sep_token_id = None
    bos_token_id = None
    eos_token_id = 151645
    pad_token_id = 151643

    def encode(self, text: str, add_special_tokens: bool = False) -> list[int]:
        return [100 + (ord(ch) % 50) for ch in text]


class TestNativeRflxq8Scorer(unittest.TestCase):
    def _files(self, td: str) -> tuple[Path, Path]:
        binp = Path(td) / "reflex_osrs_serve"
        binp.write_text(_FAKE_SERVE)
        binp.chmod(0o700)
        model = Path(td) / "m.rflxq8v2"
        model.write_bytes(b"RFLXQ8V2" + b"\0" * 88)
        model.chmod(0o600)
        return binp, model

    def test_subprocess_contract_scores_and_renormalizes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            binp, model = self._files(td)
            sc = rf.NativeRflxq8ReflexScorer(model, binary=binp, tokenizer=_FakeTok())
            try:
                cands = [{"label": "observe(player)"}, {"label": rf.ESCALATE_CMD}, {"label": "observe(bank)"}]
                probs = sc.score_all("Inspect bank | prev=x (ok) | seen=[none]", cands)
                self.assertEqual(len(probs), 3)
                self.assertAlmostEqual(sum(probs), 1.0, places=6)
                idx, p = sc("Inspect bank | prev=x (ok) | seen=[none]", cands)
                self.assertEqual(idx, 2)
                self.assertAlmostEqual(p, 0.5, places=5)
                self.assertEqual(sc.last_native_ms, 12.5)
                self.assertEqual(sc.sme2_hits, 4242)
                self.assertEqual(sc.device, "native_rflxq8_sme2")
                self.assertGreaterEqual(sc.calls, 3)  # warmup + 2
                with self.assertRaises(ValueError):
                    sc.score_all("g", [{"label": f"c{i}"} for i in range(49)])
            finally:
                sc.close()

    def test_request_line_uses_shared_encoder_anchors(self) -> None:
        tok = _FakeTok()
        bos, eos = rf.resolve_special_ids(tok)
        self.assertEqual((bos, eos), (0, 151645))
        cands = [{"label": "observe(player)"}, {"label": rf.ESCALATE_CMD}]
        ids, anchors = rf.encode_reflex_turn(tok, "goal", cands, bos_id=bos, eos_id=eos, max_len=192)
        self.assertEqual(ids[0], 0)
        self.assertEqual(ids[-1], 151645)
        self.assertEqual(len(anchors), 2)
        self.assertTrue(all(0 < a < len(ids) for a in anchors))
        self.assertLess(anchors[0], anchors[1])

    def test_respawns_once_after_process_crash(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            binp, model = self._files(td)
            with mock.patch.dict(os.environ, {"FAKE_SERVE_STATE": str(Path(td) / "state")}):
                sc = rf.NativeRflxq8ReflexScorer(model, binary=binp, tokenizer=_FakeTok(), warmup=False, timeout_s=5.0)
                try:
                    idx, _ = sc("g", [{"label": "a"}, {"label": "b"}])
                    self.assertEqual(idx, 1)
                    self.assertEqual(sc.restarts, 1)
                finally:
                    sc.close()

    def test_missing_binary_or_model_and_load_failure(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            binp, model = self._files(td)
            with self.assertRaises(FileNotFoundError):
                rf.NativeRflxq8ReflexScorer(model, binary=Path(td) / "nope", tokenizer=_FakeTok())
            with self.assertRaises(FileNotFoundError):
                rf.NativeRflxq8ReflexScorer(Path(td) / "nope.rflxq8v2", binary=binp, tokenizer=_FakeTok())

            class _DeadProc:
                pid = None
                stdin = None
                stdout = iter(['{"ready":false,"error":"load_failed"}\n'])

                def terminate(self): pass
                def wait(self, timeout=None): return 1

            with self.assertRaises(RuntimeError):
                rf.NativeRflxq8ReflexScorer(model, binary=binp, tokenizer=_FakeTok(), popen=lambda *a, **k: _DeadProc())

    def test_build_reflex_scorer_backend_selection_and_fallback(self) -> None:
        mps_obj, nat_obj = object(), object()
        sc, info = rf.build_reflex_scorer("mps", checkpoint="x", mps_factory=lambda: mps_obj, native_factory=lambda: nat_obj)
        self.assertIs(sc, mps_obj)
        self.assertEqual(info["backend"], "mps")
        sc, info = rf.build_reflex_scorer("native_rflxq8", checkpoint="x", mps_factory=lambda: mps_obj, native_factory=lambda: nat_obj)
        self.assertIs(sc, nat_obj)
        self.assertEqual(info["backend"], "native_rflxq8")

        def _missing():
            raise FileNotFoundError("native scorer binary missing")

        sc, info = rf.build_reflex_scorer("native_rflxq8", checkpoint="x", mps_factory=lambda: mps_obj, native_factory=_missing)
        self.assertIs(sc, mps_obj)
        self.assertEqual(info["backend"], "mps")
        self.assertEqual(info["backend_requested"], "native_rflxq8")
        self.assertIn("FileNotFoundError", info["fallback_reason"])
        with self.assertRaises(ValueError):
            rf.build_reflex_scorer("cuda", checkpoint="x")

    def test_native_threads_argv_cli_and_health(self) -> None:
        self.assertEqual(rd.build_arg_parser().parse_args([]).native_threads, rf.DEFAULT_NATIVE_RFLXQ8_THREADS)
        self.assertEqual(rd.build_arg_parser().parse_args(["--native-threads", "6"]).native_threads, 6)
        with tempfile.TemporaryDirectory() as td:
            binp, model = self._files(td)
            with self.assertRaises(ValueError):
                rf.NativeRflxq8ReflexScorer(model, binary=binp, threads=0, tokenizer=_FakeTok(), warmup=False)

            seen_cmds: list[list[str]] = []

            class _OkProc:
                pid = 12345
                stdin = None
                stdout = iter(['{"ready":true,"proto":"reflex_osrs_serve.v1","threads":4}\n'])

                def terminate(self): pass
                def wait(self, timeout=None): return 0

            def _fake_popen(cmd, **kw):
                seen_cmds.append(list(cmd))
                return _OkProc()

            sc = rf.NativeRflxq8ReflexScorer(model, binary=binp, threads=4, tokenizer=_FakeTok(), popen=_fake_popen, warmup=False)
            try:
                self.assertEqual(seen_cmds[0][-2:], ["--threads", "4"])
                self.assertEqual(sc.threads, 4)
                st = rd.ReflexDaemonState(scorer=sc, backend="native_rflxq8")
                self.assertEqual(st.health().get("native_threads"), 4)
            finally:
                sc.close()


class TestExportOsrsRflxq8v2(unittest.TestCase):
    def test_cand_head_maps_to_listwise_layout(self) -> None:
        try:
            import torch
        except Exception:  # pragma: no cover - torch optional on CI hosts
            self.skipTest("torch not installed")
        import export_osrs_rflxq8v2 as ex

        sd = {"encoder.norm.weight": torch.ones(8), "cand_head.weight": torch.arange(8.0).reshape(1, 8), "cand_head.bias": torch.tensor([0.25])}
        out = ex.build_listwise_state_dict(sd)
        self.assertNotIn("cand_head.weight", out)
        lw, lb = out["listwise_head.weight"], out["listwise_head.bias"]
        self.assertEqual(tuple(lw.shape), (49, 8))
        self.assertTrue(torch.equal(lw[0], sd["cand_head.weight"][0]))
        self.assertTrue(torch.equal(lw[47], sd["cand_head.weight"][0]))
        self.assertEqual(float(lw[48].abs().sum()), 0.0)
        self.assertEqual(float(lb[0]), 0.25)
        self.assertEqual(float(lb[48]), -1.0e4)
        self.assertEqual(tuple(out["copy_span_head.weight"].shape), (2, 8))
        self.assertEqual(tuple(out["hazard_head.weight"].shape), (4, 8))
        with self.assertRaises(KeyError):
            ex.build_listwise_state_dict({"encoder.norm.weight": torch.ones(8)})


if __name__ == "__main__":
    unittest.main()
