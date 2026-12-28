"""Offline decision records and elapsed-time attribution with a synthetic clock."""

from contextlib import ExitStack
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

import check_pool as pool
from wait_trace import WaitTrace


G = pool.GIB
NOW = 100 * 10**9
MINE = pool.Request(Path("private-path"), NOW - 1, False, False, 8, 4)
OLDER = MINE._replace(path=Path("other"), stamp=NOW - 10**9)


class DecisionChecks(unittest.TestCase):
    def explain(self, waiting=(MINE,), caps=(4, 6, 7), tasks=0, held=0, free=58):
        result = {}
        args = waiting, NOW, caps, 1, 0, [(held * G, 0)], free * G, tasks
        selection = pool.select(*args, path=MINE.path, decision=result)
        self.assertEqual(selection, pool.select(*args))
        self.assertNotIn("private-path", json.dumps(result))
        return result

    def test_other_winner_before_and_after_own_failed_fit(self):
        earlier = self.explain([MINE, OLDER])
        self.assertTrue(earlier["other_winner"])
        self.assertEqual(earlier["blocker"], "queue")
        smaller = OLDER._replace(stamp=NOW, wanted=2, floor=2)
        failed = self.explain([MINE, smaller], held=20)
        self.assertTrue(failed["other_winner"])
        self.assertEqual(failed["blocker"], "light_reserve")
        self.assertEqual(failed["grant_gib"], 0)
        self.assertEqual(failed["protected_bytes"], 2 * G)
        self.assertEqual(failed["committed_bytes"], 20 * G)
        self.assertEqual((failed["floor_gib"], failed["target_gib"]), (4, 8))

    def test_blockers_and_caps(self):
        for blocker, args in (
            ("pool_commitment", dict(held=21)),
            ("host_headroom", dict(free=19)),
            ("light_reserve", dict(free=21)),
            ("slots", dict(caps=(1, 2, 2))),
            ("pressure", dict(caps=(0, 0, 0))),
            ("tasks", dict(tasks=417)),
            ("unknown", dict(waiting=[])),
            ("ready", dict(held=16)),
        ):
            with self.subTest(blocker):
                self.assertEqual(self.explain(**args)["blocker"], blocker)
        ready = self.explain(held=16)
        self.assertEqual(ready["host_room_bytes"], 26 * G)
        self.assertEqual(ready["grant_gib"], 6)
        self.assertEqual(ready["task_cap"], 576)
        self.assertEqual(ready["total_cap"], 7)


class ElapsedChecks(unittest.TestCase):
    def setUp(self):
        mocks = ExitStack()
        self.addCleanup(mocks.close)
        self.now = 100.0
        self.row = {}
        self.root = Path(mocks.enter_context(TemporaryDirectory()))
        mocks.enter_context(patch.object(pool, "ROOT", self.root))
        mocks.enter_context(patch.object(pool.time, "monotonic", lambda: self.now))
        mocks.enter_context(patch.object(pool.time, "monotonic_ns", lambda: int(self.now * 1e9)))
        mocks.enter_context(patch.object(pool.time, "sleep", self.advance))
        mocks.enter_context(patch.object(pool.random, "uniform", return_value=1))
        mocks.enter_context(patch.object(pool, "fcntl", Mock()))
        self.lock = mocks.enter_context(patch.object(pool, "locked", return_value=False))
        self.log = mocks.enter_context(patch.object(pool, "log"))
        self.spawn = mocks.enter_context(patch.object(pool, "spawn"))
        self.prepare = mocks.enter_context(patch.object(pool, "prepare_cpu_sample", return_value=None))
        mocks.enter_context(patch.object(pool, "confirm_scope"))
        mocks.enter_context(patch.object(pool, "configure", return_value=self.root))

    def advance(self, seconds):
        self.now += seconds

    def launch(self):
        return pool.launch(MINE.path, "fake.scope", 99.9, self.row, False, ["hidden"])

    def check_totals(self):
        elapsed = sum(self.row["wait_by_reason_s"].values())
        self.assertAlmostEqual(elapsed, self.row["wait_s"], delta=0.001)
        self.assertEqual(self.row["wait_attempts"], sum(self.row["attempts_by_reason"].values()))
        self.assertNotIn("hidden", json.dumps(self.row))

    def test_lock_queue_protection_then_ready(self):
        self.lock.side_effect = [False, True, True, True]

        def cold_sample(deadline):
            if self.prepare.call_count == 1:
                self.advance(0.22)

        self.prepare.side_effect = cold_sample

        def spawn(*args, **kwargs):
            self.advance(0.04)
            return Mock(returncode=0)

        self.spawn.side_effect = spawn
        waiting = [[OLDER, MINE], [MINE], [MINE], [MINE]]
        usage = [(1, 0, [(held * G, 0)], 58 * G, 64) for held in (0, 20, 16, 16)]
        with (
            patch.object(pool, "requests", side_effect=waiting),
            patch.object(pool, "snapshot", side_effect=usage),
            patch.object(pool, "cpu_quota", return_value=600),
            patch.object(pool, "pool_signals", return_value=(0, 0, [])),
            patch.object(pool, "pressure", return_value=0),
            patch.object(pool, "tune", return_value=(600, 0)),
            patch.object(pool, "note_turn"),
        ):
            self.launch()
        self.log.assert_called_once()
        self.assertEqual(self.log.call_args.kwargs["event"], "started")
        self.assertEqual(self.row["last_blocked"]["blocker"], "light_reserve")
        self.assertEqual(self.row["admission"]["grant_gib"], 6)
        self.assertEqual(self.row["attempts_by_reason"],
                         dict(lock=1, queue=1, light_reserve=1, ready=1))
        self.assertEqual(self.row["wait_by_reason_s"],
                         dict(unknown=0.1, lock=1, queue=1, light_reserve=1, sampling=0.22, ready=0))
        self.assertEqual(self.row["wait_s"], 3.32)
        self.assertEqual(self.row["launch_s"], 0.04)
        self.check_totals()

    def test_timeout_after_missed_locks(self):
        with patch.object(pool, "WAIT", 2), patch("builtins.print"):
            self.assertIsNone(self.launch())
        self.spawn.assert_not_called()
        self.log.assert_called_once()
        self.assertEqual(self.log.call_args.kwargs["event"], "deferred")
        self.assertEqual(self.log.call_args.kwargs["reason"], "lock")
        self.assertEqual(self.row["attempts_by_reason"], {"lock": 2})
        self.assertNotIn("launch_s", self.row)
        self.check_totals()

    def test_interrupted_sampling_preserves_partial_trace(self):
        def interrupted(*args):
            self.advance(0.08)
            raise KeyboardInterrupt

        self.prepare.side_effect = interrupted
        self.assertRaises(KeyboardInterrupt, self.launch)
        self.assertEqual(self.row["attempts_by_reason"], {"sampling": 1})
        self.assertEqual(self.row["wait_by_reason_s"]["sampling"], 0.08)
        self.check_totals()

    def test_unobserved_gap_is_unknown(self):
        with WaitTrace(self.now, self.row) as trace:
            trace.start_attempt()
            trace.observe("tasks")
            self.advance(30.00049)
        self.assertEqual(self.row["wait_by_reason_s"]["tasks"], 2.1)
        self.assertEqual(self.row["wait_by_reason_s"]["unknown"], 27.90049)
        self.check_totals()
