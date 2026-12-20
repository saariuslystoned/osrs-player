"""Unit tests for tools.tick_clock and its 5 wired surfaces (strictly offline)."""

from __future__ import annotations

import unittest

from tick_clock import TickClock, extract_tick


class FakeClock:
    def __init__(self, start: float = 100.0) -> None:
        self.t = float(start)
        self.sleeps: list[float] = []

    def now(self) -> float:
        return self.t

    def sleep(self, dt: float) -> None:
        self.sleeps.append(float(dt))
        self.t += float(dt)


class TickClockTests(unittest.TestCase):
    def test_extract_tick_variants(self) -> None:
        self.assertEqual(extract_tick({"tick": 42}), 42)
        self.assertEqual(extract_tick({"player": {"tick": 7}}), 7)
        self.assertEqual(extract_tick(9), 9)
        self.assertIsNone(extract_tick({}))
        self.assertIsNone(extract_tick({"tick": None}))

    def test_observe_and_phase_clamp(self) -> None:
        clk = FakeClock(10.0)
        tc = TickClock()
        tc.observe({"tick": 10}, now=clk.now())
        self.assertEqual(tc.phase_ms(clk.now()), 0.0)
        clk.t += 0.2
        self.assertAlmostEqual(tc.phase_ms(clk.now()), 200.0)
        clk.t += 2.0
        self.assertAlmostEqual(tc.phase_ms(clk.now()), 600.0)  # clamped to tick_len
        tc.observe({"tick": 11}, now=clk.now())
        self.assertEqual(tc.phase_ms(clk.now()), 0.0)
        self.assertEqual(tc.last_tick, 11)

    def test_ewma_tick_length_adapts(self) -> None:
        tc = TickClock()
        tc.observe(100, now=0.0)
        tc.observe(101, now=0.6)
        self.assertAlmostEqual(tc.tick_len_ms, 600.0, places=1)
        tc.observe(102, now=1.38)  # 780ms spike interval
        self.assertGreater(tc.tick_len_ms, 600.0)
        self.assertLessEqual(tc.tick_len_ms, 700.0)

    def test_phase_gate_immediate_when_early(self) -> None:
        clk = FakeClock(50.0)
        tc = TickClock()
        tc.observe({"tick": 10}, now=clk.now())
        clk.t += 0.300  # phase 300ms <= 360
        reads = [0]

        def reader():
            reads[0] += 1
            return {"tick": 10}

        out = tc.wait_phase_gate(reader, max_safe_phase_ms=360.0, offset_ms=35.0, sleeper=clk.sleep, clock=clk.now)
        self.assertEqual(out, 10)
        self.assertEqual(clk.sleeps, [])  # 0ms wait
        self.assertEqual(reads[0], 0)

    def test_phase_gate_waits_for_next_tick_plus_offset(self) -> None:
        clk = FakeClock(50.0)
        tc = TickClock()
        tc.observe({"tick": 10}, now=clk.now())
        clk.t += 0.500  # phase 500ms > 360
        seq = iter([{"tick": 10}, {"tick": 11}])

        def reader():
            return next(seq)

        out = tc.wait_phase_gate(reader, max_safe_phase_ms=360.0, offset_ms=35.0, sleeper=clk.sleep, clock=clk.now)
        self.assertEqual(out, 11)
        self.assertIn(0.035, clk.sleeps)

    def test_wait_ticks_exact_target(self) -> None:
        clk = FakeClock(0.0)
        tc = TickClock()
        tc.observe({"tick": 100}, now=clk.now())
        seq = iter([{"tick": 101}, {"tick": 102}])

        def reader():
            return next(seq)

        out = tc.wait_ticks(reader, 2, offset_ms=35.0, sleeper=clk.sleep, clock=clk.now)
        self.assertEqual(out, 102)
        self.assertIn(0.035, clk.sleeps)

    def test_wait_ticks_early_exit_predicate(self) -> None:
        clk = FakeClock(0.0)
        tc = TickClock()
        tc.observe({"tick": 100}, now=clk.now())

        def reader():
            return {"tick": 101, "dialogue": {"open": True}}

        out = tc.wait_ticks(reader, 5, offset_ms=35.0, sleeper=clk.sleep, clock=clk.now, predicate=lambda s: bool(s.get("dialogue", {}).get("open")))
        self.assertEqual(out, 101)
        self.assertIn(0.035, clk.sleeps)

    def test_wait_ticks_early_exit_alias(self) -> None:
        clk = FakeClock(0.0)
        tc = TickClock()
        tc.observe({"tick": 1}, now=clk.now())

        def reader():
            return {"tick": 2, "ready": True}

        out = tc.wait_ticks(reader, 9, sleeper=clk.sleep, clock=clk.now, early_exit=lambda s: bool(s.get("ready")))
        self.assertEqual(out, 2)

    def test_w330_lag_spike_bounded_never_hangs(self) -> None:
        clk = FakeClock(0.0)
        tc = TickClock()
        tc.observe({"tick": 10}, now=clk.now())
        clk.t += 0.5

        def reader():
            return {"tick": 10}  # tick takes 780ms, never arrives within max_wait

        out = tc.wait_phase_gate(reader, max_safe_phase_ms=360.0, offset_ms=35.0, max_wait_s=0.9, sleeper=clk.sleep, clock=clk.now)
        self.assertEqual(out, 10)
        self.assertLessEqual(clk.t - 0.5, 0.95)  # bounded by max_wait_s (+poll granularity)
        self.assertLessEqual(clk.t, 0.5 + 0.9 + 0.05)

    def test_wait_next_tick_offset_25(self) -> None:
        clk = FakeClock(0.0)
        tc = TickClock()
        tc.observe({"tick": 5}, now=clk.now())
        seq = iter([{"tick": 5}, {"tick": 6}])

        def reader():
            return next(seq)

        out = tc.wait_next_tick(reader, offset_ms=25.0, sleeper=clk.sleep, clock=clk.now)
        self.assertEqual(out, 6)
        self.assertIn(0.025, clk.sleeps)

    def test_unknown_tick_phase_gate_finds_baseline(self) -> None:
        clk = FakeClock(0.0)
        tc = TickClock()
        seq = iter([{"tick": 20}, {"tick": 20}])

        def reader():
            return next(seq)

        out = tc.wait_phase_gate(reader, sleeper=clk.sleep, clock=clk.now)
        self.assertEqual(out, 20)

    def test_wait_ticks_unknown_start(self) -> None:
        clk = FakeClock(0.0)
        tc = TickClock()
        seq = iter([{"tick": 30}, {"tick": 31}, {"tick": 32}])

        def reader():
            return next(seq)

        out = tc.wait_ticks(reader, 2, sleeper=clk.sleep, clock=clk.now)
        self.assertEqual(out, 32)


class WiredSurfaceTests(unittest.TestCase):
    def test_door_guard_mock_sleeper_stays_fast(self) -> None:
        from door_guard import clear_blocking_doors_to_tile

        d = {"id": 1, "name": "Door", "tile": [3199, 3200, 0], "actions": ["Open"], "clickbox": [10, 10, 20, 30], "in_viewport": True}
        plans = [
            {"status": "obstacle", "obstacle": d, "blocking_doors": [d]},
            {"status": "queue_next_hop"},
        ]
        idx = [0]
        calls = []

        def planner(_dest):
            r = plans[min(idx[0], len(plans) - 1)]
            idx[0] += 1
            return r

        slept = []
        result = clear_blocking_doors_to_tile(
            [3200, 3200, 0], next_hop=planner,
            reader=lambda: {"tick": 1, "recent_chat": [], "dialogue": {}},
            click=lambda box, snap: calls.append(box),
            sleeper=lambda dt: slept.append(dt),
        )
        self.assertEqual(result["status"], "clear_or_counter")
        self.assertEqual(result["doors_opened"], 1)
        self.assertEqual(slept, [0.08])  # mock path unchanged, no tick wait

    def test_click_npc_early_phase_no_extra_sleep(self) -> None:
        import click_npc

        clk = FakeClock(100.0)
        npc = {"index": 4, "name": "Cow", "in_viewport": True, "is_moving": False, "distance": 2, "actions": ["Talk-to"], "clickbox": [250, 140, 20, 30]}
        snap0 = {"tick": 10, "window": {"viewport": [4, 4, 512, 334]}, "last_selection": {"ts_ms": 1}}
        snap1 = {"tick": 10, "window": {"viewport": [4, 4, 512, 334]}, "last_selection": {"ts_ms": 2, "option": "Talk-to", "target": "Cow"}}

        class Rpc:
            def __init__(self):
                self.snaps = [snap0, snap1]
                self.i = 0

            def snapshot(self):
                out = self.snaps[min(self.i, len(self.snaps) - 1)]
                self.i += 1
                return out

            def entities(self, radius=16):
                return {"npcs": [npc]}

            def menu(self):
                return {"open": False}

        slept: list[float] = []

        def sleep_fn(dt: float) -> None:
            slept.append(dt)
            clk.t += dt

        calls = []
        result = click_npc.click_npc(
            name="Cow", verb="Talk-to", rpc=Rpc(),
            runner=lambda steps, **kw: calls.append(steps),
            sleep_fn=sleep_fn, clock_fn=clk.now, hover_fn=lambda x, y: None,
        )
        self.assertTrue(result["ok"])
        self.assertNotIn(0.035, slept)  # phase-gated immediate, no 35ms wait

    def test_fast_step_walk_still_completes(self) -> None:
        from fast_step import _run_walk_steps

        now = [10.0]
        snap = {"logged_in": True, "tick": 1, "player": {"tile": [3200, 3200, 0], "destination": None, "dest_remaining": None}, "window": {"canvas_size": [765, 503]}}
        plans = [{
            "status": "queue_next_hop", "dest": [3210, 3200, 0], "waypoint": [3205, 3200, 0],
            "projection": {"on_minimap": True, "minimap_point": [600, 100]},
            "blocking_doors": [],
        }]
        clicks = []
        out = _run_walk_steps(
            max_steps=3, dry_run=False, reader=lambda: dict(snap),
            dispatcher=lambda target, before: clicks.append(target.canvas_box),
            batch_dispatcher=None, t0=0.0,
            opts={"dest": "3210,3200,0", "hop_planner": lambda *_a, **_k: plans[0],
                  "clock": lambda: now[0], "sleeper": lambda dt: now.__setitem__(0, now[0] + dt), "time_budget_s": 22},
        )
        self.assertEqual(out["status"], "minimap_click_unwalkable")
        self.assertEqual(clicks, [(598, 98, 4, 4)])

    def test_verified_click_tick_aware_happy_path(self) -> None:
        from verified_click import ClickTarget, verified_click

        snaps = iter([
            {"tick": 2771, "logged_in": True, "stale_ms": 5, "window": {"stretched": False}, "player": {"tile": [1, 1, 0]}, "input_prompt": None, "ge": {"open": False}, "bank": {"open": False}, "menu": {"open": False}, "dialogue": {"open": False}, "inventory": [], "recent_chat": [], "last_selection": None},
            {"tick": 2772, "logged_in": True, "stale_ms": 5, "window": {"stretched": False}, "player": {"tile": [1, 1, 0]}, "input_prompt": None, "ge": {"open": False}, "bank": {"open": False}, "menu": {"open": False}, "dialogue": {"open": False}, "inventory": [], "recent_chat": [], "last_selection": None},
            {"tick": 2773, "logged_in": True, "stale_ms": 5, "window": {"stretched": False}, "player": {"tile": [1, 1, 0]}, "input_prompt": {"open": True, "title": "x"}, "ge": {"open": False}, "bank": {"open": False}, "menu": {"open": False}, "dialogue": {"open": False}, "inventory": [], "recent_chat": [], "last_selection": None},
        ])
        now = [0.0]
        slept: list[float] = []

        def fake_sleep(dt: float) -> None:
            slept.append(dt)
            now[0] += dt

        out = verified_click(
            ClickTarget(canvas_box=(10, 10, 10, 10)),
            ["prompt_open"],
            reader=lambda: next(snaps),
            dispatcher=lambda t, b: {"dispatched": True},
            clock=lambda: now[0],
            sleeper=fake_sleep,
            timeout_s=2.0,
        )
        self.assertEqual(out["status"], "verified")
        self.assertIn(0.035, slept)  # tick-advanced -> 35ms instead of 120ms

    def test_combat_guard_tick_aware_sleep_and_tick_lock_flag(self) -> None:
        from combat_guard import CombatGuard

        clk = FakeClock(0.0)
        seq = iter([{"tick": 10}, {"tick": 11}])

        class Rpc:
            def snapshot(self):
                return next(seq)

        slept: list[float] = []

        def fake_sleep(dt: float) -> None:
            slept.append(dt)
            clk.t += dt

        guard = CombatGuard(rpc=Rpc(), clock=clk.now, sleeper=fake_sleep, tick_lock=True)
        guard._tick_clock.observe({"tick": 10}, now=clk.now())
        guard.tick_aware_sleep(0.3)
        self.assertIn(0.025, slept)
        self.assertEqual(guard._tick_clock.last_tick, 11)

        # tick_lock=False falls back to plain poll sleep
        slept.clear()
        guard2 = CombatGuard(rpc=Rpc(), clock=clk.now, sleeper=fake_sleep, tick_lock=False)
        guard2.tick_aware_sleep(0.3)
        self.assertEqual(slept, [0.3])


if __name__ == "__main__":
    unittest.main()
