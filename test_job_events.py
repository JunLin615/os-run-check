"""Synthetic lifecycle, privacy and append checks. No service or external data."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Lock
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import check_pool as pool
from history_report import read_events
import job_events as events


class EventChecks(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.unit = pool.unit_name("normal", "alpha")
        root = patch.object(pool, "ROOT", self.root)
        root.start()
        self.addCleanup(root.stop)

    def test_projection_excludes_raw_values_and_bounds_automatic_labels(self):
        tools = {pool.tool_label([f"/private/build-{i}"]) for i in range(1000)}
        self.assertEqual(tools, {"other"})
        row = events.project(dict(
            event="started", scope=self.unit, tool="/private/script", team="alpha",
            workload="normal", environment={"TOKEN": "private"}, argv=["private"],
            path="/private", output="private", reason="private", job_id="a" * 65,
            family="a" * 25, run_id="private.txt", size_band="small",
            wait_by_reason_s={"lock": 1, "private": 7, "cpu": "private"},
            admission={"blocker": "light_reserve", "floor_gib": 4, "other_winner": False,
                       "private": 1, "tasks": {"private": 5}},
            cpu_limits_percent=[150, "private", 600], peak_bytes=float("nan"),
        ))
        self.assertNotIn("private", json.dumps(row))
        self.assertEqual(row["size_band"], "small")
        self.assertEqual(row["admission"]["floor_gib"], 4)
        self.assertEqual(row["wait_by_reason_s"], {"lock": 1})
        self.assertNotIn("family", row)
        self.assertNotIn("job_id", row)
        self.assertNotIn("peak_bytes", row)

    def test_identity_and_request_grant_separation(self):
        spec = SimpleNamespace(job_id="j-3", attempt_id="a-3", family="focus", size_band="s",
                               run_id="t1", cpu_preferred=4, cpu_max=6, estimate_s=30,
                               expected_gib=3, timeout_s=90)
        fields = events.request_fields(self.unit, 8, 4, 480, "dedicated", spec)
        start = events.project(dict(event="started", scope=self.unit, **fields, limit_gib=5,
                                    granted_cpus=2))
        self.assertEqual(
            (start["job_id"], start["attempt_id"], start["family"]), ("j-3", "a-3", "focus")
        )
        self.assertEqual((start["cpu_preferred"], start["granted_cpus"]), (4, 2))
        self.assertEqual(
            (start["expected_gib"], start["requested_gib"], start["limit_gib"]), (3, 8, 5)
        )
        legacy = events.request_fields(self.unit, 8, 4, 480, "workstation")
        self.assertIn(legacy["attempt_id"], self.unit)
        self.assertNotIn("family", legacy)

    def test_append_quarantines_torn_tail_and_preserves_legacy_rows(self):
        path = self.root / "peaks.jsonl"
        legacy = dict(event="started", scope=self.unit, release="5.1", wait_s=0.12,
                      utc="2026-01-01T00:00:00.000+00:00")
        path.write_bytes(json.dumps(legacy).encode("ascii") + b'\n{"event":"fin')
        mutex = Lock()

        def write(i):
            fields = dict(event="finished", scope=self.unit, exit=i, attempt_id=f"a{i}")
            if pool.fcntl:
                pool.log(**fields)  # Real flock on Linux.
            else:
                with mutex, path.open("a+b") as stream:
                    events.append_locked(stream, fields)

        with ThreadPoolExecutor(max_workers=4) as writers:
            list(writers.map(write, range(32)))
        lines = path.read_bytes().splitlines()
        self.assertEqual(json.loads(lines[0]), legacy)
        with self.assertRaises(ValueError):
            json.loads(lines[1])
        rows = [json.loads(line) for line in lines[2:]]
        self.assertEqual(len(rows), 32)
        self.assertEqual({r["exit"] for r in rows}, set(range(32)))
        self.assertTrue(all(r["event_version"] == 1 for r in rows))

    def test_cancellation_and_scheduler_error_during_queue(self):
        with patch.object(pool, "ticket", return_value=nullcontext(self.root / "ticket")), patch.dict(
            os.environ, {}, clear=True
        ), patch.object(pool, "log") as log:
            for exc, name in ((KeyboardInterrupt, "cancelled"), (RuntimeError, "failed")):
                with patch.object(pool, "launch", side_effect=exc("private")):
                    self.assertRaises(exc, pool.main, ["uv", "private"])
                record = events.project(log.call_args.kwargs)
                self.assertEqual(record["event"], name)
                self.assertFalse(record["child_started"])
                self.assertNotIn("private", json.dumps(record))
                self.assertGreaterEqual(record["wait_s"], 0)

    def test_missing_end_and_mixed_schema_attempts(self):
        raw = '{"version":1,"job_id":"j","attempt_id":"a","family":"focus","memory_gib":3}'
        with patch.dict(os.environ, {"OS_CHECK_JOB": raw}, clear=True), patch.object(
            pool, "ticket", return_value=nullcontext(self.root / "ticket")
        ), patch.object(pool, "launch", return_value=None) as launch:
            self.assertEqual(pool.main(["uv", "private"]), 75)
        row = launch.call_args.args[3]
        self.assertEqual((row["job_id"], row["attempt_id"], row["family"]), ("j", "a", "focus"))
        self.assertEqual(row["floor_gib"], 3)
        records = [
            dict(scope=self.unit, utc="2026-01-01T00:00:00+00:00", event="started", wait_s=1.25),
            events.project(dict(scope=self.unit, event="finished", cpu_us=20, wall_s=2)),
            events.project(dict(row, event="started")),
            events.project(dict(event="guard-result", scope=row["scope"], removed=True)),
        ]
        jobs, info = read_events([*map(json.dumps, records), '{"event":'])
        self.assertEqual(info["malformed_or_unknown"], 1)
        self.assertEqual(len(jobs), 2)
        by_state = {job["status"]: job for job in jobs}
        self.assertEqual(by_state["finished"]["wait_s"], 1.25)
        self.assertEqual(by_state["finished"]["cpu_us"], 20)
        self.assertEqual(by_state["incomplete"]["family"], "focus")

    def finish(self, code, saved=None):
        if saved is not None:
            (self.root / (self.unit + ".stats")).write_text(json.dumps(saved), encoding="ascii")
        proc = SimpleNamespace(returncode=code, poll=lambda: code)
        row = dict(scope=self.unit, initial_cpu_percent=600)
        with patch.object(pool, "log") as log:
            self.assertEqual(pool.watch(proc, self.root, self.unit, row, pool.time.monotonic()), code)
        self.assertEqual(log.call_args.kwargs["event"], "finished")
        self.assertEqual(row["exit"], code)
        return events.project(log.call_args.kwargs)

    def test_unconsumed_permit_proves_launch_failure(self):
        permit = self.root / (self.unit + ".permit")
        permit.touch()
        row = self.finish(70)
        self.assertFalse(permit.exists())
        self.assertFalse(row["child_started"])
        self.assertEqual(row["reason"], "launch-failed")
        self.assertEqual(row["termination"], "infrastructure")

    def test_surviving_counters_and_uncertain_termination(self):
        (self.root / "cpu.stat").write_text(
            "usage_usec 820\nuser_usec 510\nsystem_usec 310\nnr_throttled 2\nthrottled_usec 51\n"
        )
        (self.root / "memory.peak").write_text("2097152")
        partial = pool.scope_stats(self.root)
        self.assertEqual(partial["throttled_us"], 51)
        self.assertEqual(partial["nr_throttled"], 2)
        self.assertNotIn("oom_kills", partial)
        row = self.finish(1, dict(**partial, child_started=True))
        self.assertFalse(row["final_counters"])
        self.assertEqual(row["cpu_us"], 820)
        self.assertEqual(row["termination"], "unknown")
        self.assertIsNone(self.finish(70)["child_started"])
        (self.root / "memory.events").write_text("high 2\noom_kill 0\n")
        full = dict(**pool.scope_stats(self.root), child_started=True)
        self.assertTrue(self.finish(0, full)["final_counters"])
        self.assertEqual(self.finish(124, full)["termination"], "timeout-or-status")
        self.assertEqual(self.finish(137, dict(full, oom_kills=1))["termination"], "oom")
        child = self.finish(75, full)
        deferred = events.project(dict(event="deferred", exit=75, reason="lock"))
        self.assertTrue(child["child_started"])
        self.assertFalse(deferred["child_started"])
        self.assertEqual(deferred["termination"], "deferred")
        self.assertEqual(child["termination"], "unknown")


if __name__ == "__main__":
    unittest.main()
