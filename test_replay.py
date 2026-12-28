"""Synthetic schedules, countable without access to Linux or the live queue."""

from dataclasses import replace
import json
import unittest

from replay import Job, Node, from_history, simulate, synthetic
from test_reservations import job as request, pick


class QueueReplay(unittest.TestCase):
    def test_reservations_match_production(self):
        # 60 GiB before the trace, then four scopes using 0.5 GiB each.
        active = [Job(0, duration, floor_gib=gib, target_gib=gib)
                  for duration, gib in [(20, 8), (20, 4), (20, 4), (10, 4)]]
        small = Job(1, 2, expected_gib=0.9)
        light = Job(1, 1, kind="light")
        self.assertIsNone(pick(request())[1][0])
        expected = pick(request(), limits=(8, 4, 4))[1][1]
        result = simulate(active + [small])
        self.assertEqual(result["blocked_s"], {"light_reserve": 9})
        self.assertEqual(result["grants_gib"][-1], expected)
        self.assertEqual(result["waits_s"][-1], 9)
        self.assertEqual(simulate(active + [small, light])["waits_s"][-2:], [9, 0])
        # Strict FIFO consumes the last 4 GiB. Light work waits for it to leave.
        self.assertEqual(simulate(active + [small, light], policy="fifo")["waits_s"][-2:], [0, 2])
        candidate = simulate(active + [small], policy="candidate")
        self.assertEqual(candidate["grants_gib"], [8, 4, 4, 4, 2])
        self.assertEqual(candidate["waits_s"][-1], 0)
        exact = replace(small, floor_gib=4, target_gib=4)
        self.assertEqual(simulate(active + [exact], policy="candidate")["waits_s"][-1], 9)

    def test_fixed_and_feedback(self):
        jobs = [Job(0, 3), Job(0, 1), Job(1, 2)]
        fixed = simulate(jobs, Node(slots=1))
        self.assertEqual(fixed["finish_s"], [3, 4, 6])
        self.assertEqual(fixed["wait_s"], dict(p50=3, p95=3, max=3))
        self.assertEqual(fixed["attempts_per_hour"], 1800)
        self.assertEqual(fixed["blocked_s"], {"slots": 4})
        loop = simulate([jobs[0], replace(jobs[1], after=0), jobs[2]], Node(slots=1))
        self.assertEqual(loop["arrivals"], "closed_loop")
        self.assertEqual(loop["finish_s"], [3, 6, 5])
        self.assertEqual(loop["waits_s"], [0, 2, 2])
        with self.assertRaises(ValueError):
            simulate([Job(0, 1, after=0)])

    def test_checked_width_and_speed(self):
        pair = synthetic(count=2, long_fraction=0, width=2, parallel_speedup=1.5)
        self.assertEqual(simulate(pair, Node(cpu=2))["blocked_s"], {"cpu": 4})
        self.assertEqual(simulate(pair, Node(cpu=4, speed=2))["elapsed_s"], 2)
        self.assertEqual(simulate(pair, Node(cpu=1))["unstarted"], 2)
        self.assertEqual(simulate(pair, Node(tasks=180))["blocked_s"], {"tasks": 4})
        self.assertEqual(simulate(pair, Node(free_gib=23))["blocked_s"], {"host_headroom": 4})
        pressure = Node(memory_psi=3, pressure_s=4)
        self.assertEqual(simulate(pair, pressure)["blocked_s"], {"pressure": 4})

    def test_age_and_bounded_backfill(self):
        active = Job(0, 60, cpu=2)
        wide = Job(1, 10, cpu=3)
        short = Job(50, 9, timeout_s=8, cleanup_s=2, estimate_s=3)
        jobs = [active, wide, short]
        self.assertEqual(simulate(jobs, Node(cpu=3))["waits_s"], [0, 59, 20])
        result = simulate(jobs, Node(cpu=3), backfill=lambda *_: True)
        self.assertEqual(result["waits_s"], [0, 59, 0])
        self.assertEqual(result["timeouts"], 1)
        self.assertEqual(result["estimate_overruns"], 1)
        jobs[2] = replace(short, timeout_s=9)
        self.assertEqual(simulate(jobs, Node(cpu=3), backfill=lambda *_: True)["waits_s"][-1], 20)

    def test_shared_teams_and_sensitivity(self):
        alpha = Job(0, 10)
        beta = replace(alpha, team="beta")
        result = simulate([alpha, alpha, beta], Node(cpu=2))
        self.assertEqual(result["teams"]["beta"]["max_wait_s"], 0)
        self.assertEqual(result["teams"]["alpha"]["max_wait_s"], 10)
        self.assertEqual(synthetic(), synthetic(seed=51))
        self.assertEqual(simulate(synthetic(count=4, long_fraction=0, agents=2))["elapsed_s"], 12)
        staggered = synthetic(count=3, stagger_s=6, long_fraction=0)
        self.assertEqual(simulate(staggered, Node(cpu=1))["wait_s"]["max"], 0)
        self.assertEqual(simulate([])["wait_s"]["p95"], None)

    def test_legacy_jsonl_inferred_arrival_and_exclusions(self):
        rows = [
            dict(scope="a", event="started", utc="2026-01-01T00:00:08Z",
                 team="alpha", wait_s=3, limit_gib=5),
            dict(scope="a", event="finished", utc="2026-01-01T00:00:13Z", exit=0),
            dict(scope="b", event="finished", utc="2026-01-01T00:00:15Z",
                 wall_s=2, wait_s=1, limit_gib=2, workload="light", exit=2),
            dict(scope="c", event="deferred", utc="2026-01-01T00:00:14Z"),
        ]
        jobs, summary = from_history([json.dumps(r) for r in rows] + ["{"])
        self.assertEqual([j.arrival_s for j in jobs], [0, 7])
        self.assertEqual([j.duration_s for j in jobs], [5, 2])
        self.assertEqual(summary["inferred_arrivals"], 2)
        self.assertEqual(summary["excluded"], {"deferred": 1})
        self.assertEqual(summary["malformed"], 1)
        self.assertEqual(simulate(jobs, policy="candidate")["grants_gib"], [5, 2])


if __name__ == "__main__":
    unittest.main()
