"""Synthetic scheduling with two teams borrowing an idle worker."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import check_pool as pool
from job_grants import ActiveScope
from job_spec import parse_job
from policy import derive_policy
from team_shares import parse_weights, shares


G = pool.GIB
S = 10**9


def weighted(weights='{"alpha":1,"beta":1}'):
    return derive_policy(pool.POLICY.host, {"OS_CHECK_TEAM_WEIGHTS": weights})


def job(team, serial, second=0, cpus=1, size=2, joint=False, light=False):
    kind = "light" if light else "normal"
    spec = parse_job(json.dumps({
        "version": 1, "class": kind, "team": team, "cpu_min": cpus, "memory_gib": size,
        "priority": "joint" if joint else "standard", "estimate_s": 1,
    }))
    name = f"osrc_{kind[0]}_{team}_{serial:032x}.scope"
    return pool.Request(Path(f"{second*S:020d}-{'L' if light else 'R'}-{name}"),
                        second * S, light, joint, size, size, spec)


def simulate():
    """Each synthetic worker consumes its whole CPU grant for its duration."""
    jobs = {job("alpha", i, cpus=n): 47 + i for i, n in enumerate((1, 1, 2, 2))}
    large = job("beta", 0, second=1, cpus=4, size=12)
    jobs[large] = 6
    jobs.update({job("alpha", 4+i, second=2 + 3*i): 2 for i in range(16)})
    running, turns, started = {}, {}, {}
    delivered = {"alpha": 0, "beta": 0}
    for now in range(100):
        running = {w: end for w, end in running.items() if end > now}
        waiting = [w for w in jobs if w not in started and w.stamp <= now * S]
        while waiting:
            active = [ActiveScope(w.team, w.light, w.spec.cpu_min, w.floor * G) for w in running]
            held = [(s.memory_bytes, 0) for s in active]
            winner, size, _ = pool.select(
                waiting, now * S, pool.capacity(600, 0, 0), len(active), 0, held,
                58 * G, len(active) * 64, active, turns, cpu_percent=600,
            )
            if not winner:
                break
            assert size == winner.floor
            assert sum(s.cpus for s in active) + winner.spec.cpu_min <= 6
            started[winner] = now
            turns[winner.team] = now * S
            running[winner] = now + jobs[winner]
            waiting.remove(winner)
        for w in running:
            delivered[w.team] += w.spec.cpu_min
    max_wait = {team: max(t - w.stamp // S for w, t in started.items() if w.team == team)
                for team in delivered}
    return len(jobs) - len(started), started[large], max_wait, delivered


class WeightedTeams(unittest.TestCase):
    def test_configuration_and_identity(self):
        self.assertEqual(parse_weights({}), ())
        self.assertEqual(weighted().identity(), weighted('{"beta":1,"alpha":1}').identity())
        self.assertNotEqual(weighted().identity(), pool.POLICY.identity())
        for invalid in (
            "[]", "null", "{}", '{"alpha":1,"alpha":2}', '{"alpha":0}', '{"alpha":true}',
            '{"alpha":101}', '{"alpha":1.2}', '{"../raw":1}', '{"alpha":{}}',
            json.dumps({str(i): 1 for i in range(65)}), "[" * 1500 + "]" * 1500,
        ):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                weighted(invalid)

    def test_cannot_mix_active_pool_weights(self):
        with TemporaryDirectory() as folder, patch.object(pool, "ROOT", Path(folder)):
            group = Path(folder) / pool.SLICE
            group.mkdir()
            self.assertNotIn("team_weights", pool.POLICY.identity())
            self.assertTrue(pool.policy_matches(group))
            with patch.object(pool, "POLICY", weighted()):
                self.assertFalse(pool.policy_matches(group))
                (Path(folder) / "policy.json").write_text(pool.policy_marker(group))
                self.assertTrue(pool.policy_matches(group))
            self.assertFalse(pool.policy_matches(group))
            with patch.object(pool, "POLICY", weighted('{"alpha":2,"beta":1}')):
                self.assertFalse(pool.policy_matches(group))

    def test_dominant_usage_and_weighted_joint_rotation(self):
        a, b = job("alpha", 0, joint=True), job("beta", 0, joint=True)
        beta = ActiveScope("beta", False, 1, 4 * G)
        wide = ActiveScope("alpha", False, 3, 2 * G)
        large = ActiveScope("alpha", False, 1, 16 * G)
        # Lane counts tie under 5.1. With equal weights beta is less loaded.
        self.assertEqual(pool.ordered([a, b], S, [wide, beta], {})[0], a)
        with patch.object(pool, "POLICY", weighted()):
            self.assertEqual(shares([wide, beta], pool.POLICY), {"alpha": 0.5, "beta": 1/6})
            for running in ([wide, beta], [large, beta]):
                self.assertEqual(pool.ordered([a, b], S, running, {})[0], b)
            self.assertEqual(pool.ordered([a, b], S, [beta], {})[0], a)
            self.assertEqual(pool.ordered([a, b], S, [], {"alpha": 1})[0], b)
        with patch.object(pool, "POLICY", weighted('{"alpha":4}')):
            self.assertEqual(pool.ordered([a, b], S, [wide, beta], {})[0], a)

    def test_light_feedback_and_single_team(self):
        regular, quick = job("alpha", 0), job("beta", 0, light=True)
        same = [regular, job("alpha", 1, second=1, light=True)]
        baseline = pool.ordered(same, 3*S, [], {})
        with patch.object(pool, "POLICY", weighted()):
            self.assertEqual(pool.ordered([regular, quick], S, [], {})[0], quick)
            self.assertEqual(pool.ordered(same, 3*S, [], {}), baseline)

    def test_untrusted_estimate_cannot_delay_old_exact_request(self):
        old = job("beta", 0, size=8)
        young = job("alpha", 0, second=44, joint=True, light=True)
        args = ((4, 6, 7), 2, 0, [(8 * G, 0)] * 2, 58 * G, 128)
        self.assertEqual(pool.select([young, old], 45*S, *args)[0], young)
        with patch.object(pool, "POLICY", weighted()):
            self.assertEqual(pool.select([young, old], 44*S, *args)[0], young)
            self.assertIsNone(pool.select([young, old], 45*S, *args)[0])
            self.assertEqual(pool.select([young, old], 46*S, (4, 6, 7), 1, 0,
                                         [(8 * G, 0)], 58 * G, 64)[0], old)

    def test_idle_then_return_under_continuous_short_arrivals(self):
        with patch.object(pool, "POLICY", weighted()):
            self.assertEqual(simulate(), (0, 49, {"alpha": 48, "beta": 48},
                                          {"alpha": 325, "beta": 24}))


if __name__ == "__main__":
    unittest.main()
