"""Fixed queue arrivals and synthetic per-grant cohorts. No live workers."""

import json
from types import SimpleNamespace
import unittest

from duration_advice import advise, backfill, backfill_reason, compare_replay
from job_spec import parse_job


REQUEST = {
    "version": 1, "class": "normal", "team": "alpha", "family": "compile", "size_band": "medium",
    "cpu_min": 8, "cpu_preferred": 16, "cpu_max": 32, "mode": "workers",
    "memory_min_gib": 6, "memory_gib": 6, "estimate_s": 45,
    "timeout_s": 300, "queue_s": 240,
}


def offer(cpus, wait_s, memory_gib=6):
    return dict(cpus=cpus, memory_gib=memory_gib, profile="dedicated", wait_s=wait_s)


def history(cpus, seconds):
    for i in range(5):
        start = 1000 * (i + 1)
        yield dict(
            family="compile", size_band="medium", workload="normal", profile="dedicated",
            granted_cpus=cpus, limit_gib=6, wall_s=seconds, peak_bytes=2 << 30,
            timestamp_s=start, started_s=start, ended_s=start + seconds, wait_s=0,
            final_counters=True, status="finished", exit=0, oom_kills=0,
        )


class AdviceTests(unittest.TestCase):
    def test_measured_size_curve_beats_earliest_start_and_largest_grant(self):
        from replay import Job, Node

        jobs = [*history(8, 100), *history(16, 60), *history(32, 48)]
        existing = [Job(0, 180, cpu=16), Job(0, 15, cpu=8)]
        spec = parse_job(json.dumps(REQUEST))
        result = compare_replay(
            spec, existing, Node(cpu=32), [1, 8, 16, 16, 32, 64], iter(jobs),
            profile="dedicated", now=6000,
        )
        self.assertEqual([o["wait_s"] for o in result["options"]], [0, 15, 180])
        self.assertEqual(result["recommended_cpus"], 16)
        self.assertEqual([o["finish_s"] for o in result["options"]], [100, 75, 228])
        winner = result["options"][1]
        self.assertEqual(winner["confidence"], "observed")
        self.assertEqual(winner["hint_overrun_s"], 15)
        self.assertEqual(result["timeout_s"], 300)
        self.assertEqual(spec.timeout_s, 300)
        json.dumps(result, allow_nan=False)

    def test_exact_and_elastic_ranges(self):
        offers = [offer(4, 0), offer(8, 1), offer(16, 1, 5), offer(16, 2), offer(48, 0)]
        exact = dict(REQUEST, cpu_min=16, cpu_max=16)
        result = advise(exact, offers)
        self.assertEqual([o["cpus"] for o in result["options"]], [16])
        self.assertEqual(result["options"][0]["memory_gib"], 6)
        elastic = dict(REQUEST, memory_min_gib=5)
        self.assertEqual(len(advise(elastic, offers)["options"]), 3)
        self.assertEqual(offers[2], offer(16, 1, 5))

    def test_censoring_and_slow_tail_override_optimistic_hints(self):
        jobs = list(history(16, 40))
        jobs[-1].update(wall_s=310, ended_s=5310)
        tail = advise(REQUEST, [offer(16, 0)], jobs, now=6000)
        self.assertIsNone(tail["recommended_cpus"])
        self.assertEqual(tail["options"][0]["reason"], "timeout_risk")
        jobs[-1].update(exit=124, termination="timeout", final_counters=False)
        timed_out = advise(REQUEST, [offer(16, 0)], jobs, now=6000)
        self.assertIsNone(timed_out["recommended_cpus"])
        self.assertEqual(timed_out["options"][0]["history"], "censored")

    def test_warning_cannot_rewrite_the_requested_ceiling(self):
        jobs = list(history(16, 40))
        jobs[-1].update(peak_bytes=6 << 30)
        result = advise(REQUEST, [offer(16, 0)], jobs, now=6000)
        self.assertIsNone(result["recommended_cpus"])
        self.assertEqual(result["options"][0]["reason"], "memory_risk")
        self.assertEqual(result["options"][0]["memory_gib"], 6)

    def test_serial_hint_cannot_predict_parallel_speedup(self):
        spec = dict(REQUEST, cpu_min=1, cpu_preferred=1, estimate_s=190)
        result = advise(spec, [offer(1, 0), offer(16, 0)])
        self.assertEqual(result["recommended_cpus"], 1)
        one, many = result["options"]
        self.assertEqual((one["confidence"], one["finish_s"]), ("hint", 190))
        self.assertIsNone(one["hint_overrun_s"])
        self.assertIsNone(many["finish_s"])
        self.assertEqual(many["confidence"], "unknown")

    def test_uncertain_or_late_offers_never_win(self):
        for wait, timeout, why in (
            (None, 300, "unknown_wait"), (-1, 300, "unknown_wait"),
            (float("nan"), 300, "unknown_wait"), (240, 300, "queue_deadline"),
            (0, 45, "timeout_risk"),
        ):
            with self.subTest(wait=wait, timeout=timeout):
                result = advise(dict(REQUEST, timeout_s=timeout), [offer(16, wait)])
                self.assertIsNone(result["recommended_cpus"])
                self.assertEqual(result["options"][0]["reason"], why)
                json.dumps(result, allow_nan=False)
        immediate = advise(dict(REQUEST, queue_s=0), [offer(16, 0)])
        self.assertEqual(immediate["recommended_cpus"], 16)


class BackfillTests(unittest.TestCase):
    def test_stream_behind_an_aged_exact_request(self):
        from replay import Job, Node, simulate

        node = Node(cpu=2)
        jobs = [Job(0, 90), Job(1, 20, cpu=2, floor_gib=20, target_gib=20)]
        jobs.extend(
            Job(t, 4, estimate_s=2, timeout_s=4.5, cleanup_s=0.5)
            for t in range(50, 90, 5)
        )
        baseline = simulate(jobs, node)
        advised = simulate(jobs, node, backfill=backfill)
        for result in (baseline, advised):
            self.assertEqual(result["waits_s"][1], 89)
            self.assertEqual(result["grants_gib"][1], 20)
            self.assertEqual(result["unstarted"], 0)
            self.assertEqual(result["estimate_overruns"], 8)
            self.assertEqual(result["timeouts"], 0)
        self.assertEqual(jobs[1].arrival_s, 1)
        self.assertEqual(advised["waits_s"][2:], [0] * 8)
        self.assertEqual(advised["backfill"], "bounded")
        self.assertEqual((baseline["elapsed_s"], advised["elapsed_s"]), (128, 110))
        self.assertGreater(advised["attempts_per_hour"], baseline["attempts_per_hour"])

    def test_actual_timeout_and_cleanup_preserve_the_release(self):
        from replay import Job, Node, simulate

        jobs = [
            Job(0, 90), Job(1, 20, cpu=2),
            Job(85, 30, estimate_s=1, timeout_s=4, cleanup_s=1),
        ]
        result = simulate(jobs, Node(cpu=2), backfill=backfill)
        self.assertEqual(result["waits_s"], [0, 89, 0])
        self.assertEqual(result["finish_s"][2], 90)
        self.assertEqual((result["estimate_overruns"], result["timeouts"]), (1, 1))

    def test_new_arrivals_cannot_extend_the_window(self):
        from replay import Job, Node, simulate

        jobs = [Job(0, 90), Job(1, 20, cpu=2)]
        jobs.extend(Job(t, 1, estimate_s=1, timeout_s=4) for t in range(86, 96))
        result = simulate(jobs, Node(cpu=2), backfill=backfill)
        self.assertEqual(result["waits_s"][1:3], [89, 0])
        for job, wait in zip(jobs[3:], result["waits_s"][3:]):
            self.assertGreaterEqual(job.arrival_s + wait, 110)

    def test_pressure_recovery_can_precede_any_completion(self):
        from replay import Job, Node, simulate

        jobs = [
            Job(0, 100), Job(1, 30),
            Job(55, 15, kind="light", floor_gib=3, target_gib=3, estimate_s=1, timeout_s=20),
        ]
        node = Node(cpu=2, cpu_psi=30, pressure_s=60)
        result = simulate(jobs, node, backfill=backfill)
        self.assertEqual(result["backfill"], "unchanged")
        self.assertEqual(result["waits_s"][1], 59)
        self.assertEqual(result["waits_s"], simulate(jobs, node)["waits_s"])

    def test_turn_updates_cannot_delay_another_aged_job(self):
        from replay import Job, Node, simulate

        jobs = [
            Job(0, 100), Job(1, 15, team="beta", cpu=2), Job(2, 15, team="gamma", cpu=2),
            Job(50, 5, team="beta", estimate_s=1, timeout_s=6),
        ]
        # An extra beta turn would swap the two wide jobs at 100 s, delaying
        # the first by 15 s even though the backfill itself finished at 55 s.
        result = simulate(jobs, Node(cpu=2), backfill=backfill)
        self.assertEqual(result["backfill"], "protected_wait")
        self.assertEqual(result["waits_s"], [0, 99, 113, 80])

    def test_dependent_arrivals_cannot_prove_the_same_window(self):
        from replay import Job, Node, simulate

        jobs = [Job(0, 90), Job(1, 20, cpu=2), Job(50, 1, after=0)]
        result = simulate(jobs, Node(cpu=2), backfill=backfill)
        self.assertEqual(result["backfill"], "fixed_arrivals_required")

    def test_release_is_bounded_by_enforcement_including_cleanup(self):
        candidate = SimpleNamespace(estimate_s=1, timeout_s=4, cleanup_s=1)
        old = SimpleNamespace(arrival_s=0)
        self.assertTrue(backfill(old, candidate, 5))
        self.assertEqual(backfill_reason(candidate, 4.99), "would_risk_delay")
        self.assertEqual(backfill_reason(candidate, None), "unknown_release")
        self.assertEqual(backfill_reason(candidate, float("inf")), "unknown_release")
        candidate.estimate_s = None
        self.assertEqual(backfill_reason(candidate, 10), "unknown_duration")
        candidate.estimate_s = 7
        self.assertEqual(backfill_reason(candidate, 10), "timeout_risk")
        candidate.timeout_s = None
        self.assertEqual(backfill_reason(candidate, 10), "unbounded_completion")
        self.assertEqual(old.arrival_s, 0)


if __name__ == "__main__":
    unittest.main()
