"""Short, hand-verifiable sensitivity and chronological validation cases."""

from dataclasses import replace
import unittest

from capacity import Profile, Targets, compare, evaluate, scenario
from replay import Job, Node


class Capacity(unittest.TestCase):
    targets = Targets(normal_s=5, headroom=0)

    def synthetic(self, case, agents):
        jobs, fleets = scenario(case, agents, 2)
        rows = compare(jobs, fleets, self.targets, synthetic=True)
        self.assertIsNone(rows["recommendation"])
        return {r["name"]: r for r in rows["profiles"]}

    def test_constraints_and_uncertainty(self):
        cpu = self.synthetic("cpu", 8)
        self.assertEqual(cpu["retain"]["p95_s"], 20)
        self.assertEqual(cpu["retain"]["blocked_node_s"], {"cpu": 20})
        self.assertEqual(cpu["more_ram"]["p95_s"], 20)
        self.assertEqual(cpu["more_cpu"]["p95_s"], 10)
        low, high = cpu["retain"]["p95_range_s"]
        self.assertLess(low, 20)
        self.assertGreater(high, 20)

        reservations = self.synthetic("reservations", 6)
        self.assertEqual(reservations["retain"]["blocked_node_s"], {"light_reserve": 10})
        self.assertEqual(reservations["small_reservations"]["p95_s"], 0)
        self.assertEqual(reservations["more_slots"]["p95_s"], 10)

        pressure = self.synthetic("pressure", 6)
        self.assertEqual(pressure["retain"]["blocked_node_s"]["pressure"], 20)
        self.assertEqual(pressure["more_ram"]["p95_s"], 20)
        self.assertEqual(self.synthetic("low", 8)["retain"]["p95_s"], 0)

    def test_single_node_fragmentation_and_limits(self):
        small = Profile("pair", (Node(cpu=3), Node(cpu=3)))
        for width, expected in [(4, "fragmentation"), (7, "single_node_fit")]:
            row = evaluate([Job(0, 3, cpu=width)], small, self.targets)
            self.assertEqual(row["first_failure"], expected)
        jobs = [Job(0, 10, cpu=3)] * 2
        self.assertEqual(evaluate(jobs, small, self.targets)["p95_s"], 0)
        cut = evaluate(jobs, small, replace(self.targets, headroom=0.2))
        self.assertEqual(cut["logical_cpus"], [2, 2])
        self.assertEqual(cut["pool_gib"], [19, 19])
        self.assertEqual(cut["first_failure"], "fragmentation")
        large = Job(0, 8, floor_gib=21, target_gib=21)
        self.assertEqual(evaluate([large], small, self.targets)["first_failure"], "per_job_ceiling")

    def test_deadline_and_cost(self):
        jobs = [Job(0, 10), Job(1, 65)]
        fleet = Profile("fast", (Node(cpu=1, speed=2),), cost_per_hour=2, watts=200)
        row = evaluate(jobs, fleet, replace(self.targets, max_long_wait_s=3))
        self.assertEqual(row["first_failure"], "long")
        self.assertEqual(row["first_missed_deadline_s"], 4)
        self.assertEqual(row["p95_s"], 4)
        self.assertEqual(row["elapsed_s"], 37.5)
        self.assertAlmostEqual(row["cost"], 75 / 3600)
        self.assertAlmostEqual(row["energy_kwh"], 7.5 / 3600)
        self.assertEqual(row["wait_s_by_class"]["light"]["p95"], None)

    def test_slots_on_a_large_worker(self):
        batch = [Job(0, 2, floor_gib=2, target_gib=2)] * 10
        node = Node(cpu=16, pool_gib=48, tasks=2048)
        before = evaluate(batch, Profile("desktop", (node,)), self.targets)
        after = evaluate(batch, Profile("worker", (replace(node, slots=12),)), self.targets)
        self.assertEqual(before["p95_s"], 2)
        self.assertEqual(after["p95_s"], 0)

    def test_chronological_prediction_and_abstention(self):
        base = Profile("existing", (Node(cpu=1),))
        trace = [Job(10 * i, 3, observed_wait_s=0, cpu_us=2_000_000) for i in range(15)]
        # The five held-out jobs arrive together and wait 0, 3, 6, 9, 12 seconds.
        trace += [Job(160, 3, observed_wait_s=i * 3) for i in range(5)]
        self.assertIsNone(compare(trace[:12], [base])["recommendation"])
        result = compare(trace, [base], Targets(headroom=0, normal_s=15))
        self.assertEqual(result["holdout"]["mean_absolute_error_s"], 0)
        self.assertEqual(result["holdout"]["predicted_p95_s"], 12)
        self.assertEqual(result["recommendation"], "existing")
        self.assertAlmostEqual(result["observed_cpu_hours"], 30 / 3600)
        # Change only held-out observations. Predictions must stay fixed.
        trace[-1] = replace(trace[-1], duration_s=120, observed_wait_s=200)
        result = compare(trace, [base], self.targets)
        self.assertEqual(result["holdout"]["predicted_p95_s"], 12)
        self.assertEqual(result["reason"], "poor_holdout_fit")
        self.assertIsNone(result["recommendation"])

    def test_invalid_input(self):
        with self.assertRaises(ValueError):
            Targets(headroom=1)
        with self.assertRaises(ValueError):
            evaluate([Job(0, 1), Job(0, 1, after=0)], Profile("local", (Node(),)), self.targets)
        with self.assertRaises(ValueError):
            scenario("low", 1, 2)


if __name__ == "__main__":
    unittest.main()
