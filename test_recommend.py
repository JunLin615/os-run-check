"""Synthetic training histories and fixed-arrival holdouts."""

import json
import unittest

from history_report import GIB, read_events, timestamp
from recommend import WINDOW_S, holdout, recommend


CUT = timestamp("2025-01-01T00:00:20Z")
COHORT = dict(family="compile", size_band="small", cpus=1, profile="workstation")


def completed(i, start, seconds=10, peak=0.5, **changed):
    fields = dict(
        event="finished", scope=f"trace{i}", family="compile", size_band="small", team="alpha",
        utc=f"2025-01-01T00:00:{start + seconds:02d}Z", profile="workstation", workload="normal",
        granted_cpus=1, wall_s=seconds, wait_s=0, final_counters=True, exit=0,
        limit_gib=8, requested_gib=8, floor_gib=4, peak_bytes=int(peak * GIB), oom_kills=0,
    )
    fields.update(changed)
    return json.dumps(fields)


def rows(*extra):
    history = [completed(i, i, seconds=5 + i) for i in range(5)]
    return read_events([*history, *extra])[0]


class RecommendationTests(unittest.TestCase):
    def test_runtime_headroom_and_constraints(self):
        data = rows(completed(6, 2, peak=3.5))
        sizing = recommend(data, now=CUT, **COHORT)
        self.assertEqual((sizing["sample_count"], sizing["age_s"]), (6, 7))
        self.assertEqual((sizing["runtime_p50_s"], sizing["runtime_p95_s"]), (7.5, 10))
        self.assertEqual((sizing["recommended_gib"], sizing["confidence"]), (5, "observed"))
        exact = recommend(data, now=CUT, exact_gib=3, **COHORT)
        self.assertEqual((exact["recommended_gib"], exact["constrained"]), (3, True))
        capped = recommend(data, now=CUT, max_gib=2, **COHORT)
        self.assertEqual((capped["recommended_gib"], capped["constrained"]), (2, True))
        with self.assertRaises(ValueError):
            recommend(data, now=CUT, max_gib=2, exact_gib=3, **COHORT)
        with self.assertRaises(ValueError):
            recommend(data, now=CUT, **dict(COHORT, family="../private"))

    def test_cold_sparse_stale_changed_and_future(self):
        for entries, now, reason in (
            ([], CUT, "missing"), (rows()[:4], CUT, "sparse"),
            (rows(), CUT + WINDOW_S, "stale"), (rows(), CUT - 100, "missing"),
        ):
            result = recommend(entries, now=now, **COHORT)
            self.assertEqual((result["reason"], result["recommended_gib"]), (reason, 8))
            self.assertIsNone(result["runtime_p50_s"])
        for change in (dict(cpus=2), dict(profile="dedicated"), dict(size_band=None),
                       dict(family="lint"), dict(kind="heavy")):
            result = recommend(rows(), now=CUT, **{**COHORT, **change})
            self.assertEqual(result["sample_count"], 0)

    def test_censored_and_incomplete_runs(self):
        for event in (dict(oom_kills=1), dict(exit=124), dict(termination="memory-thrash")):
            data = rows(completed(7, 2, peak=0.1, limit_gib=12, final_counters=False, **event))
            result = recommend(data, now=CUT, **COHORT)
            self.assertEqual((result["reason"], result["sample_count"]), ("censored", 5))
            self.assertEqual(result["recommended_gib"], 12)
            self.assertIsNone(result["runtime_p95_s"])
        data = rows(completed(6, 1, final_counters=False), completed(7, 3, exit=1))
        self.assertEqual(recommend(data, now=CUT, **COHORT)["sample_count"], 5)

    def test_chronological_holdout_spike_and_fixed_requests(self):
        test = [completed(10 + i, 21, peak=3 if i == 5 else 0.5) for i in range(6)]
        # A job still in progress at the cutoff belongs to neither set.
        data = rows(*test, completed(33, 17, peak=8))
        comparison = holdout(data, cutoff=CUT, **COHORT)
        self.assertEqual(comparison["advice"]["sample_count"], 5)
        self.assertEqual(comparison["eligible"], 6)
        static, proposed = comparison["static"], comparison["advisory"]
        self.assertEqual((static["underestimation_rate"], proposed["underestimation_rate"]), (0, 1 / 6))
        self.assertLess(proposed["excess_gib"], static["excess_gib"])
        self.assertEqual((static["wait_s"]["p95"], proposed["wait_s"]["p95"]), (10, 0))
        fixed = rows(completed(33, 22, peak=5, floor_gib=6, requested_gib=6))
        result = holdout(fixed, cutoff=CUT, **COHORT)
        self.assertEqual(result["static"], result["advisory"])
        self.assertEqual(result["advisory"]["excess_gib"], 1)
        self.assertIsNone(holdout([], cutoff=CUT, **COHORT)["static"]["underestimation_rate"])


if __name__ == "__main__":
    unittest.main()
