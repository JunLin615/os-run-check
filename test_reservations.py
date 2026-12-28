"""Quiet workstation regression. All times and counter values are synthetic."""

from pathlib import Path
import unittest

import check_pool as pool

G = 1 << 30
NOW = 100 * 10**9


def job(kind="normal", age=0, exact=None):
    light = kind == "light"
    unit = f"osrc_{kind[0]}_alpha_{'a' * 32}.scope"
    path = Path(f"1-{'L' if light else 'R'}-{unit}")
    return pool.Request(path, NOW - age * 10**9, light, False,
                        exact or {"normal": 8, "light": 2, "heavy": 20}[kind],
                        exact or (2 if light else 4))


def pick(*waiting, limits=(8, 4, 4, 4), free=58):
    held = [(size * G, G // 2) for size in limits]
    usage = len(limits), 0, held, free * G, 64 * len(limits)
    signals = 600, 0, 0, 0, 0, usage, len(limits) * G // 2
    caps, mode = pool.elastic(*pool.memory_mode(*signals), *signals, waiting)
    return caps, pool.select(waiting, NOW, caps, *usage, mode=mode)


class QuietWorkstation(unittest.TestCase):
    def test_protected_light_reservation_is_binding(self):
        normal, light = job(), job("light")
        self.assertEqual(pool.POOL, 24 * G)
        self.assertEqual(pool.FAST_RESERVE, 2 * G)
        self.assertEqual(pick(normal), ((6, 6, 7), (None, 0, "memory")))
        self.assertEqual(pick(normal, light)[1][:2], (light, 2))
        self.assertEqual(pick(normal, limits=(8, 4, 4))[1][:2], (normal, 6))
        self.assertEqual(pick(normal, limits=(8, 4, 4), free=34)[1][1], 0)

    def test_smaller_commitments_change_fit_with_the_same_use(self):
        self.assertEqual(pick(job(), limits=(4,) * 5)[1][1], 0)
        self.assertEqual(pick(job(), limits=(3,) * 5)[1][1], 7)
        self.assertEqual(pick(job(exact=8), limits=(3,) * 5)[1][1], 0)
        self.assertEqual(pick(job("heavy"), job())[1][1], 0)

    def test_aged_work_drains_regular_lane_but_keeps_small_lane(self):
        small = job(exact=2)
        for kind in ("heavy", "normal"):
            large = job(kind, 44, 8)
            self.assertEqual(pick(large, small)[1][0], small)
            aged = job(kind, 45, 8)
            self.assertIsNone(pick(aged, small)[1][0])
            light = job("light")
            self.assertEqual(pick(aged, light)[1][:2], (light, 2))
            self.assertEqual(pick(aged, small, limits=(8, 4))[1][:2], (aged, 8))
