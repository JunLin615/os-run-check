"""Decision contract and separation of child and scheduler exits."""

from contextlib import ExitStack, nullcontext, redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

import check_pool as pool
from decisions import decision, metadata, request_fields


class Plans(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.folder = Path(stack.enter_context(TemporaryDirectory()))
        self.root = self.folder / "state"
        stack.enter_context(patch.dict(os.environ, {}, clear=True))
        stack.enter_context(patch.object(pool, "ROOT", self.root))
        stack.enter_context(patch.object(pool, "pool_path", return_value=self.folder))
        stack.enter_context(patch.object(pool, "pressure", return_value=0))
        stack.enter_context(patch.object(pool, "cpu_quota", return_value=600))
        self.controls = stack.enter_context(patch.object(pool, "controls_match", return_value=True))
        self.snapshot = stack.enter_context(patch.object(
            pool, "snapshot", return_value=(0, 0, [], 58 * pool.GIB, 0)
        ))
        self.signals = stack.enter_context(patch.object(pool, "pool_signals", return_value=(0, 0, [])))
        for operation in ("configure", "tune", "refresh_quota", "ticket", "spawn", "log"):
            stack.enter_context(patch.object(pool, operation, side_effect=AssertionError(operation)))

    def query(self, **values):
        os.environ["OS_CHECK_JOB"] = json.dumps(dict(version=1, **values))
        return pool.plan(["python3", "--private-path"])

    def test_ready_reduced_pending_impossible(self):
        ready = self.query(memory_gib=6)
        self.assertEqual(ready["state"], "ready")
        self.assertEqual(ready["feasible"], {"memory_gib": 6, "cpus": 1})
        self.assertEqual(ready["queue_age_s"], 0)
        self.assertFalse(ready["child_started"])
        self.assertNotIn("private", json.dumps(ready))
        self.signals.return_value = (0, 0, [pool.ActiveScope("alpha", False, 2, 8 * pool.GIB)])
        self.snapshot.return_value = (1, 0, [(8 * pool.GIB, 0)], 58 * pool.GIB, 64)
        result = self.query(cpu_min=2, cpu_preferred=8, cpu_max=16, memory_gib=6)
        self.assertEqual((result["state"], result["blocker"]), ("reduced", "cpu"))
        self.assertEqual(result["feasible"], {"memory_gib": 6, "cpus": 4})
        self.snapshot.return_value = (1, 0, [(18 * pool.GIB, 0)], 58 * pool.GIB, 64)
        exact = self.query(memory_gib=6)
        self.assertEqual((exact["state"], exact["blocker"]), ("pending", "light_reserve"))
        self.assertIsNone(exact["eta_s"])
        self.assertIsNone(exact["feasible"])
        flexible = self.query(memory_gib=6, memory_min_gib=4)
        self.assertEqual(flexible["feasible"]["memory_gib"], 4)
        self.assertEqual(flexible["state"], "reduced")
        for kw in (dict(cpu_min=7), dict(memory_gib=21)):
            result = self.query(**kw)
            self.assertEqual(result["state"], "impossible")
            self.assertIsNone(result["feasible"])
        self.assertRaises(ValueError, self.query, memory_gib=21, extra=True)
        self.controls.return_value = False
        self.assertEqual(self.query()["blocker"], "pool_controls")
        self.assertFalse(self.root.exists())

    def test_no_pruning_or_reset_of_a_live_tickets_age(self):
        queue = self.root / "queue"
        queue.mkdir(parents=True)
        first = queue / ("00000000000000000001-R-" + pool.unit_name("normal", "alpha"))
        stale = queue / ("00000000000000000002-R-" + pool.unit_name("normal", "beta"))
        for path in (first, stale):
            path.write_text("0 8 4\n", encoding="ascii")
        with patch.object(pool, "locked", side_effect=lambda f: Path(f.name) == stale):
            for _ in range(2):
                result = self.query(memory_gib=2)
                self.assertEqual((result["state"], result["blocker"]), ("pending", "queue"))
        self.assertEqual(set(queue.iterdir()), {first, stale})
        self.assertEqual(first.read_text(), "0 8 4\n")

    def test_already_queued_attempt_is_not_modelled_twice(self):
        queue = self.root / "queue"
        queue.mkdir(parents=True)
        fields = dict(team="alpha", job_id="j", attempt_id="a")
        path = queue / ("00000000001000000000-R-" + pool.unit_name("normal", "alpha"))
        path.write_text(json.dumps(dict(version=1, **fields)), encoding="ascii")
        with (patch.object(pool, "locked", return_value=False),
              patch.object(pool.time, "monotonic_ns", return_value=49 * 10**9)):
            repeated = self.query(**fields)
        self.assertEqual(repeated["blocker"], "already_queued")
        self.assertEqual(repeated["queue_age_s"], 48)
        self.assertEqual([path], list(queue.iterdir()))

    def test_cold_slice_and_duration_hint(self):
        with (patch.object(pool, "pool_path", return_value=self.folder / "absent"),
              patch.object(pool, "host_memory", return_value=(64 * pool.GIB, 58 * pool.GIB)),
              patch.object(pool, "available_room", return_value=(58 * pool.GIB, 200))):
            result = self.query(cpu_min=2)
            self.assertEqual((result["state"], result["blocker"]), ("pending", "cpu"))
            os.environ["OS_CHECK_DURATION_ADVICE"] = "1"
            result = self.query(estimate_s=10)
            self.assertEqual(result["duration_advice"]["options"][0]["duration_s"], 10)
            self.assertIsNone(result["eta_s"])
            self.assertFalse(self.root.exists())

    def test_plan_cli_only_intercepts_flags_before_the_command(self):
        with (patch.object(pool, "fcntl", Mock()), patch.object(pool.sys, "platform", "linux"),
              patch.object(pool.os, "umask"), patch.object(pool, "host_memory", return_value=(1, 1)),
              patch.object(pool, "discover_host", return_value=pool.POLICY.host),
              patch.object(pool, "set_policy"), patch.object(pool, "main", return_value=75) as run,
              redirect_stdout(io.StringIO()) as out):
            self.assertEqual(pool.cli(["--command", "--plan", "--", "python"]), 0)
            self.assertEqual(json.loads(out.getvalue())["state"], "ready")
            run.assert_not_called()
            self.assertEqual(pool.cli(["--command", "--", "python", "--plan"]), 75)
            run.assert_called_once_with(["python", "--plan"])

    def test_plan_never_commits_a_grant_for_later_submission(self):
        self.assertEqual(self.query(memory_gib=6, queue_s=0)["state"], "ready")
        self.snapshot.return_value = (1, 0, [(20 * pool.GIB, 0)], 58 * pool.GIB, 64)
        output = self.folder / "decision.json"
        os.environ["OS_CHECK_DECISION_FILE"] = str(output)
        path = self.folder / "original"
        spec = pool.job_for(["python"])
        req = pool.Request(path, pool.time.monotonic_ns(), False, False, 6, 6, spec)
        with (patch.object(pool, "fcntl", Mock()), patch.object(pool, "locked", return_value=True),
              patch.object(pool, "configure", return_value=self.folder),
              patch.object(pool, "ticket", return_value=nullcontext(path)),
              patch.object(pool, "requests", return_value=[req]),
              patch.object(pool, "log"), redirect_stderr(io.StringIO()),
              patch.object(pool, "refresh_quota", return_value=(600, 0))):
            self.assertEqual(pool.main(["python"]), 75)
        result = json.loads(output.read_text())
        self.assertEqual(result["state"], "deferred")
        self.assertEqual(result["blocker"], "pool_commitment")
        self.assertFalse(result["child_started"])
        self.assertIsNone(result["feasible"])


class DecisionFiles(unittest.TestCase):
    def setUp(self):
        self.requested = request_fields(None, "normal", 8, 4)

    def test_exact_request_cannot_be_reduced(self):
        exact = request_fields(None, "normal", 6, 6)
        with self.assertRaises(RuntimeError):
            decision(exact, "ready", None, cpus=1, memory=5)

    def test_separate_child_and_scheduler_75(self):
        for state, started in (("finished", True), ("deferred", False)):
            with self.subTest(state=state), TemporaryDirectory() as d:
                target = Path(d) / "result.json"
                row = dict(wait_s=3, child_started=started, reason="memory",
                           admission={"blocker": "light_reserve"}, argv=["private"])
                if started:
                    row["limit_gib"] = 6
                out, err = io.StringIO(), io.StringIO()
                with patch.dict(os.environ, OS_CHECK_DECISION_FILE=str(target)):
                    with redirect_stdout(out), redirect_stderr(err), metadata(self.requested, row) as result:
                        self.assertNotIn("OS_CHECK_DECISION_FILE", os.environ)
                        result.update(state=state, exit=75)
                self.assertEqual((out.getvalue(), err.getvalue()), ("", ""))
                data = json.loads(target.read_text())
                self.assertEqual((data["state"], data["child_started"], data["exit"]), (state, started, 75))
                self.assertEqual(data["blocker"], None if started else "light_reserve")
                self.assertNotIn("private", target.read_text())
                with patch.dict(os.environ, OS_CHECK_DECISION_FILE=str(target)):
                    with self.assertRaises(FileExistsError), metadata(self.requested, {}):
                        self.fail("duplicate output path entered the queue")
                self.assertEqual(json.loads(target.read_text()), data)

    def test_interruption_does_not_assume_child_stopped(self):
        with TemporaryDirectory() as d:
            target = Path(d) / "decision.json"
            with patch.dict(os.environ, OS_CHECK_DECISION_FILE=str(target)):
                with self.assertRaises(KeyboardInterrupt), metadata(self.requested, {}):
                    raise KeyboardInterrupt
            data = json.loads(target.read_text())
            self.assertEqual(data["state"], "cancelled")
            self.assertIsNone(data["child_started"])
