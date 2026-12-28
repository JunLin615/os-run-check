"""Strict small grants on a quiet synthetic workstation."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

import check_pool as pool
from job_spec import parse_job


G = pool.GIB
SECOND = 10**9


def request(tag="work", *, stamp=0, env=None, **fields):
    data = dict(version=1, **{"class": "normal"}, family="unit", expected_gib=1)
    data.update(fields)
    spec = parse_job(json.dumps(data), env=env)
    path = Path(f"{stamp:020d}-R-osrc_n_{tag}_{'0' * 32}.scope")
    return pool.Request(path, stamp, False, False, spec.memory_gib, spec.memory_min_gib, spec)


def probe(job, limits=(8, 4, 4, 4), *, seconds=0, others=(), used=None, free=58):
    held = [(limit * G, G // 2 if used is None else used[i] * G)
            for i, limit in enumerate(limits)]
    usage = (len(limits), 0, held, free * G, len(limits) * 64)
    waiting = [job, *others]
    current = sum(n for _, n in held)
    caps, mode = pool.memory_mode(600, 0, 0, 0, 0, usage, current)
    caps, mode = pool.elastic(caps, mode, 600, 0, 0, 0, 0, usage, current, waiting)
    decision = {}
    winner, size, _ = pool.select(waiting, seconds * SECOND, caps, *usage, mode=mode,
                                  path=job.path, decision=decision)
    return winner, size, decision


def compare(small_job, expected, peak):
    """Sample at submission and at a 4 GiB completion, with one synthetic peak."""
    job = request(small_job=small_job, expected_gib=expected)
    for seconds, limits in ((0, (8, 4, 4, 4)), (50, (8, 4, 4))):
        winner, size, _ = probe(job, limits, seconds=seconds)
        if winner:
            # Each synthetic peak contributes at most one threshold crossing.
            return dict(starts_at_zero=int(seconds == 0), wait_s=seconds, grant_gib=size,
                        high_crossings=int(peak > size * 0.75), oom_risk=int(peak > size),
                        unserved=0)
    return dict(starts_at_zero=0, wait_s=None, grant_gib=0, high_crossings=0,
                oom_risk=0, unserved=1)


class SmallJobs(unittest.TestCase):
    def test_quiet_workstation_comparison(self):
        self.assertEqual(compare(False, 1, 0.5), dict(
            starts_at_zero=0, wait_s=50, grant_gib=6, high_crossings=0, oom_risk=0, unserved=0))
        self.assertEqual(compare(True, 1, 0.5), dict(
            starts_at_zero=1, wait_s=0, grant_gib=2, high_crossings=0, oom_risk=0, unserved=0))
        rare = compare(True, 4, 5)
        self.assertEqual(rare, compare(False, 4, 5))
        self.assertEqual(rare, dict(
            starts_at_zero=0, wait_s=50, grant_gib=6, high_crossings=1, oom_risk=0, unserved=0))
        self.assertEqual(compare(False, 1, 3)["oom_risk"], 0)
        self.assertEqual(compare(True, 1, 3)["oom_risk"], 1)

    def test_only_opted_in_known_flexible_normal(self):
        job = request(small_job=True)
        self.assertEqual(job.floor, 2)
        self.assertEqual(parse_job(json.dumps(job.spec.to_dict())), job.spec)
        for spec in (
            parse_job('{"version":1,"small_job":true,"expected_gib":1}'),
            parse_job('{"version":1,"small_job":true,"family":"unit"}'),
            request(small_job=True, expected_gib=2).spec,
            request(small_job=True, **{"class": "heavy"}).spec,
            request().spec,
        ):
            self.assertEqual(spec.memory_min_gib, 4)
        for value in (1, "true", None, {}, []):
            with self.assertRaises(ValueError):
                request(small_job=value)

    def test_queue_keeps_both_requested_target_and_reduced_floor(self):
        job = request("default", stamp=125, small_job=True)
        with TemporaryDirectory() as folder:
            path = Path(folder) / job.path.name
            path.write_text(pool.ticket_text(False, job.wanted, job.floor, job.spec), encoding="ascii")
            row, = pool.requests(path)
            self.assertEqual((row.stamp, row.floor, row.wanted), (125, 2, 8))
            self.assertEqual(row.spec, job.spec)

    def test_strict_reservation_and_explanation(self):
        job = request(small_job=True)
        winner, size, info = probe(job)
        self.assertEqual((winner, size), (job, 2))
        self.assertEqual(info["memory_reason"], "small_job")
        self.assertEqual(info["expected_gib"], 1)
        self.assertEqual((info["reservation_gib"], info["ceiling_gib"]), (2, 2))
        self.assertEqual(info["protected_bytes"], 2 * G)
        self.assertEqual(info["committed_bytes"] + info["protected_bytes"] + size * G, 24 * G)
        self.assertEqual(probe(job, ())[1], 2)
        self.assertEqual(probe(request(), ())[1], 8)
        self.assertEqual(probe(request(), (8, 4, 4))[2]["memory_reason"], "light_reserve")

    def test_explicit_floor_exact_and_legacy_hints(self):
        for job in (
            request(small_job=True, memory_gib=6),
            request(small_job=True, env={"OS_CHECK_MEMORY_GIB": "6"}),
            request(small_job=True, env={"OS_W2_MEMORY_GIB": "6"}),
            request(small_job=True, memory_gib=8, memory_min_gib=6),
        ):
            self.assertEqual(job.floor, 6)
            winner, size, info = probe(job)
            self.assertEqual((winner, size), (None, 0))
            self.assertEqual(info["blocker"], "pool_commitment")
            self.assertEqual((info["reservation_gib"], info["ceiling_gib"]), (0, 0))
            self.assertEqual(probe(job, ())[1], job.wanted)

    def test_simultaneous_growth_and_aging(self):
        job = request(small_job=True)
        # Even if all five regular jobs grow to their ceilings, no second
        # small job can spend the 2 GiB protected for the light lane.
        limits = (8, 4, 4, 4, 2)
        self.assertIsNone(probe(job, limits)[0])
        self.assertIsNone(probe(job, limits, used=limits, free=38)[0])
        self.assertIsNone(probe(job, free=36)[0])
        old = request("old", memory_gib=6)
        for seconds in range(45, 50):
            young = request("young", stamp=seconds * SECOND, small_job=True)
            self.assertIsNone(probe(old, seconds=seconds, others=(young,))[0])
        self.assertEqual(probe(old, (8, 4, 4), seconds=50, others=(young,))[:2], (old, 6))


if __name__ == "__main__":
    unittest.main()
