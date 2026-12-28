"""A synthetic, hand-computable trace. No local logs or scheduler needed."""

import csv
from io import StringIO
import json
import unittest

import history_report as history


def event(second, scope, kind, **fields):
    return json.dumps(dict(
        utc=f"2025-01-01T00:00:{second:02d}Z", scope=scope, event=kind, **fields
    ))


T = history.timestamp("2025-01-01T00:00:00Z")
G = history.GIB
A = dict(job_id="alpha", team="red", family="unit", profile="desktop", workload="normal")
TRACE = [
    # Queue [0,4), run [4,10). The second start event is a duplicate.
    event(4, "a", "started", **A, wait_s=4, wait_by_reason_s={"queue": 1, "light_reserve": 3},
          limit_gib=4, granted_cpus=2, pool_bytes=G),
    event(4, "a", "started", wait_s=99),
    # 5.1 legacy lacks a CPU grant, a stable job ID and a wait breakdown.
    event(6, "b", "started", team="blue", wait_s=4, limit_gib=2, pool_bytes=3 * G),
    event(8, "b", "finished", exit=1, wall_s=2, cpu_us=1_000_000, peak_bytes=2 * G,
          oom_kills=1, final_counters=False),
    # Host clock stepped backwards. Monotonic service time still says 6 s.
    event(3, "a", "finished", exit=0, wall_s=6, cpu_us=9_000_000, peak_bytes=G,
          oom_kills=0, final_counters=True),
    event(11, "c", "deferred", **A, exit=75, wait_s=5, wait_by_reason_s={"lock": 5}),
    event(12, "d", "started", family="unit", wait_s=0),
    '{"truncated":',
]


class ReportTest(unittest.TestCase):
    def test_totals(self):
        data = history.report(TRACE, since=T, until=T + 15, gap_s=2, target_s=4)
        self.assertEqual(data["input"], {"duplicates": 1, "malformed_or_unknown": 1})
        self.assertEqual(data["host"], dict(
            samples=2, sample_horizon_s=2, estimated_coverage=4 / 15, missing_s=11,
            gap_count=2, longest_gap_s=7, sampled_pool_max_gib=3,
        ))
        t = data["total"]
        self.assertEqual(t["attempts"], 4)
        self.assertEqual(t["states"], {"finished": 2, "deferred": 1, "incomplete": 1})
        self.assertEqual(t["exits"], {"0": 1, "1": 1, "75": 1})
        self.assertEqual((t["retries"], t["retry_unknown"]), (1, 2))
        self.assertEqual((t["clock_drift"], t["partial_counters"], t["oom_attempts"]), (1, 1, 1))
        self.assertEqual(t["wait_s"], dict(n=4, median=4, p95=5, max=5))
        self.assertEqual(t["fraction_over_target"], 0.25)
        self.assertEqual(t["service_s"], dict(n=2, median=4, p95=6, max=6))
        self.assertEqual(t["job_peak_gib"], dict(n=2, median=1.5, p95=2, max=2))
        self.assertEqual((t["span_s"], t["max_concurrent"], t["busy_union_s"]), (12, 2, 6))
        self.assertEqual((t["cumulative_wait_s"], t["wait_union_s"]), (13, 11))
        self.assertEqual(t["observed_wait_by_reason_s"], {"queue": 1, "light_reserve": 3, "lock": 5})
        self.assertEqual(t["wait_without_breakdown_s"], 4)
        # Two seconds of b and four of c coincided with running work.
        self.assertEqual(t["inferred_wait_while_busy_s"], 6)
        self.assertAlmostEqual(t["observed_cpu_hours"] * 3600, 10)
        self.assertAlmostEqual(t["matched_used_cpu_hours"] * 3600, 9)
        self.assertAlmostEqual(t["matched_granted_cpu_hours"] * 3600, 12)
        self.assertAlmostEqual(t["reservation_gib_hours"] * 3600, 28)

    def test_filter_groups_and_formats(self):
        data = history.report(TRACE, since=T + 6, until=T + 12, group=tuple(history.GROUPS))
        self.assertEqual(data["total"]["attempts"], 2)
        self.assertEqual(data["total"]["retries"], 1)
        self.assertEqual(data["groups"][-1]["group"], dict(
            team="red", family="unit", profile="desktop", **{"class": "normal"}
        ))
        for fmt in ("csv", "json", "text"):
            stream = StringIO()
            history.render(data, fmt, stream)
            value = stream.getvalue()
            self.assertIn("red", value)
            self.assertIn("observed_cpu_hours", value)
            if fmt == "csv":
                self.assertEqual(len(list(csv.DictReader(StringIO(value)))), 3)
            if fmt == "json":
                self.assertEqual(json.loads(value), data)

    def test_bounded_groups_unknowns_and_bad_data(self):
        lines = [event(i, str(i), "deferred", family=f"b{i}") for i in range(10)]
        lines += [event(0, "x", "started", family="/private", wait_s=-1), "[]", b"\xff"]
        data = history.report(lines, group=["family"], limit=2)
        self.assertEqual(len(data["groups"]), 3)
        self.assertEqual(sum(g["attempts"] for g in data["groups"]), 11)
        self.assertIsNone(data["total"]["fraction_over_target"])
        self.assertNotIn("private", json.dumps(data))
        self.assertEqual(data["input"]["malformed_or_unknown"], 2)
        self.assertRaises(ValueError, history.report, [], group=["tool"])
        self.assertRaises(ValueError, history.report, [], gap_s=0)
        self.assertRaises(ValueError, history.report, [], since=T, until=T)

    def test_missing_start_guard_and_cancellation(self):
        data = history.report([
            event(9, "b", "guard-stop", cpu_us=10),
            event(10, "b", "guard-result", cpu_us=12),
            event(8, "a", "finished", wall_s=4, cpu_us=3),
            event(9, "c", "cancelled", wait_s=3),
        ])
        t = data["total"]
        self.assertEqual(t["missing_start"], 2)
        self.assertEqual(t["inferred_start"], 1)
        self.assertEqual(t["states"], {"incomplete": 1, "finished": 1, "cancelled": 1})
        self.assertAlmostEqual(t["observed_cpu_hours"] * 3.6e9, 15)
        self.assertEqual(data["host"]["estimated_coverage"], 0)
        self.assertIsNone(data["host"]["sampled_pool_max_gib"])


if __name__ == "__main__":
    unittest.main()
