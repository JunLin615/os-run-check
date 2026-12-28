"""Tiny offline samples only. Never submit a real check or run the synthetic payload."""

from contextlib import redirect_stdout
import io
import json
import unittest
from unittest.mock import patch

import bench_host as bench


def sample():
    rows = [
        dict(spec, scope=f"private-{i}", sent=0, start=i, end=i + 1, done=i + 2,
             verified=False, exit=bench.CASES[spec["family"]][1],
             value=bench.CASES[spec["family"]][2])
        for i, spec in enumerate(bench.plan(1, 1, "workstation"))
    ]
    events = []
    for i, row in enumerate(rows):
        events.append(dict(event="started", scope=row["scope"]))
        events.append(dict(
            scope=row["scope"], event="finished", team=row["team"], workload=row["class"],
            family=row["family"], exit=row["exit"], wait_s=i, wall_s=1, cpu_us=500_000,
            throttled_us=100, high_events=0, oom_kills=0, final_counters=True,
        ))
    return rows, events


class Benchmark(unittest.TestCase):
    def test_dry_by_default(self):
        output = io.StringIO()
        with patch.object(bench, "measure") as launch, redirect_stdout(output):
            self.assertEqual(bench.main([]), 0)
        launch.assert_not_called()
        self.assertEqual(json.loads(output.getvalue())["evidence"], "plan")
        compile(bench.PROBE, "<synthetic>", "exec")

    def test_comparable_cases(self):
        reference = bench.plan(32, 2, "workstation")
        for variant in bench.VARIANTS:
            jobs = bench.plan(32, 2, variant)
            for team in ("alpha", "beta"):
                families = [j["family"] for j in jobs if j["team"] == team]
                self.assertEqual(families, list(bench.CASES) * 4)
            self.assertEqual([j["class"] for j in jobs], [j["class"] for j in reference])
        self.assertFalse(any("small_job" in j or "mode" in j for j in reference))
        self.assertRaises(ValueError, bench.plan, 16, 2, "weighted")

    def test_expected_failure_counts_and_overlapping_clients(self):
        rows, events = sample()
        bench.verify(rows, events)
        result = bench.summarize(rows, {k: 0.5 for k in bench.CASES})
        self.assertEqual(result["expected_failures"], 1)
        self.assertEqual(result["verified_per_hour"], 4 * 3600 / 5)
        self.assertEqual(result["first_feedback_s"], 2)
        self.assertEqual(result["peak_submitters"], 4)
        self.assertEqual(result["peak_payloads"], 1)
        self.assertEqual(result["wait_s"]["normal"]["p95"], 2)
        self.assertEqual(result["slowdown"]["cpu"]["worst"], 2)
        self.assertEqual(result["throttled_us"], 400)
        self.assertNotIn("private", json.dumps(result))

    def test_fail_closed_on_wrong_result_duplicate_or_missing_evidence(self):
        rows, events = sample()
        rows[0]["value"] = -1
        events.append(events[3])
        events[5]["final_counters"] = False
        rows[-1]["exit"] = 0
        bench.verify(rows, events)
        result = bench.summarize(rows)
        self.assertEqual(result["unverified"], 4)
        self.assertIsNone(result["first_feedback_s"])
        self.assertIsNone(result["cpu_us"])

    def test_pressure_or_busy_pool_stops(self):
        for patch_values in (dict(memory_psi=0.5), dict(ticket_files=1), dict(regular_scopes=1)):
            state = dict(memory_psi=0, cpu_psi=0, io_psi=0)
            state.update(patch_values)
            with patch.object(bench.subprocess, "check_output", return_value=json.dumps(state)):
                self.assertRaises(ValueError, bench.status, {})


if __name__ == "__main__":
    unittest.main()
