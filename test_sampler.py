"""Synthetic monotonic clock and scope creation. No Linux services required."""

from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import check_pool as pool


class Clock:
    def __init__(self):
        self.ms = self.held_ms = 0
        self.since = None
        self.locked_sleeps = []

    def monotonic(self):
        return self.ms / 1000

    def monotonic_ns(self):
        return self.ms * 1_000_000

    def sleep(self, seconds):
        if self.since is not None:
            self.locked_sleeps.append(seconds)
        self.ms += round(seconds * 1000)

    def ticks(self):
        return self.ms * 16, self.ms * 14

    def lock(self, file):
        if self.since is not None:
            return False
        self.since = self.ms
        return True

    def unlock(self, file, how):
        self.held_ms += self.ms - self.since
        self.since = None


def burst(n):
    """All arrivals at zero. Admission and tuning run against an empty synthetic pool."""
    clock = Clock()
    starts = []

    def spawn(*args, **kwargs):
        starts.append(clock.ms)
        clock.ms += 1  # Fixed cost until the limit is visible.
        return SimpleNamespace(poll=lambda: None)

    def waiting(path):
        return [pool.Request(path, 0, True, False, 2, 2)]

    with TemporaryDirectory() as d:
        root = Path(d)
        (root / "cpu.pressure").write_text("some avg10=0")
        with patch.multiple(
            pool.time, monotonic=clock.monotonic, monotonic_ns=clock.monotonic_ns, sleep=clock.sleep
        ), patch.multiple(
            pool, ROOT=root, locked=clock.lock, ticks=clock.ticks,
            fcntl=SimpleNamespace(flock=clock.unlock, LOCK_UN=0),
            requests=waiting, configure=lambda: root, cpu_quota=lambda group: 600,
            pressure=lambda *a: 0, snapshot=lambda g: (0, 0, [], 64 * pool.GIB, 0),
            pool_signals=lambda g: (0, 0, []), spawn=spawn,
            readnum=lambda p: 2 * pool.GIB, note_turn=lambda team: None, log=lambda **kw: None,
        ), patch.object(pool.os, "cpu_count", return_value=16), patch.object(
            pool.sp, "run", side_effect=AssertionError("unexpected quota change")
        ):
            for i in range(n):
                unit = f"osrc_l_alpha_{i:032x}.scope"
                pool.launch(root / ("0-L-" + unit), unit, 0, {}, True, ["true"])
    return clock, starts


class CpuSampling(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.clock = Clock()
        times = patch.multiple(
            pool.time, monotonic=self.clock.monotonic, monotonic_ns=self.clock.monotonic_ns,
            sleep=self.clock.sleep
        )
        times.start()
        self.addCleanup(times.stop)
        mock = patch.multiple(pool, ROOT=Path(folder.name), ticks=self.clock.ticks)
        mock.start()
        self.addCleanup(mock.stop)

    def test_conservative_until_valid_and_recent(self):
        self.assertIsNone(pool.prepare_cpu_sample(deadline=0))
        self.assertEqual(self.clock.ms, 0)
        self.assertEqual(pool.idle_cpus(), 0)
        sample = pool.prepare_cpu_sample()
        pool.publish_cpu_sample(sample)
        self.assertIsNone(pool.prepare_cpu_sample())
        self.assertGreater(pool.idle_cpus(), 0)
        with patch.object(pool, "ticks", return_value=(1, 0)):
            self.assertEqual(pool.idle_cpus(), 0)
        self.clock.ms += 1001
        self.assertEqual(pool.idle_cpus(), 0)
        with patch.object(pool, "ticks", side_effect=[(100, 80), (10, 1)]):
            pool.publish_cpu_sample(pool.prepare_cpu_sample())
        self.assertIsNone(pool.cached_cpu_sample())
        (pool.ROOT / "cpu-sample").write_text("partial")
        self.assertEqual(pool.idle_cpus(), 0)

    def test_concurrent_refresh_preserves_newest_delta(self):
        first = pool.prepare_cpu_sample()
        second = pool.prepare_cpu_sample()
        pool.publish_cpu_sample(second)
        pool.publish_cpu_sample(first)
        self.assertEqual(pool.cached_cpu_sample(), second)

    def test_synthetic_bursts(self):
        for n in (1, 16, 128):
            with self.subTest(n=n):
                clock, starts = burst(n)
                self.assertEqual(starts, list(range(220, 220 + n)))
                self.assertEqual(clock.held_ms, n)
                self.assertEqual(clock.locked_sleeps, [])

    def test_second_pass_observes_new_winner_and_original_age(self):
        path = Path("old")
        a = pool.Request(path, 0, False, False, 8, 4)
        b = pool.Request(Path("joint"), 10**9, False, True, 8, 4)
        self.clock.ms = 44_000
        with patch.multiple(
            pool, requests=Mock(side_effect=[[a], [a, b]]), tune=lambda g: (600, 0),
            cpu_quota=lambda g: 600, pressure=lambda *a: 0,
            snapshot=lambda g: (0, 0, [], 60 * pool.GIB, 0), pool_signals=lambda g: (0, 0, []),
        ):
            self.assertEqual(pool.admission(None, path, {}), (0, 600, "queue"))
            self.assertEqual(a.stamp, 0)

    def test_no_permit_on_death_or_failed_launch(self):
        row = {}
        pool.confirm_scope(SimpleNamespace(poll=lambda: 1), pool.ROOT, "job", 2, row)
        self.assertFalse(row["child_started"])
        with patch.object(pool, "birth", side_effect=["123", None]):
            with self.assertRaises(RuntimeError):
                pool.await_permit("job", 100, "123")
        self.assertFalse((pool.ROOT / "job.permit").exists())

    def test_last_slot_remains_locked_until_visible(self):
        # Interleave B at precisely the instant A is starting its last-slot scope.
        a, b = Path("first"), Path("second")
        unit = "osrc_l_alpha_" + "a" * 32 + ".scope"
        visible = False

        def read_limit(path):
            nonlocal visible
            self.assertFalse(self.clock.lock(b))
            self.assertFalse((pool.ROOT / (unit + ".permit")).exists())
            if not visible:
                visible = True
                raise FileNotFoundError
            return 2 * pool.GIB

        def snapshot(group):
            return (3, 3 + int(visible), [], 60 * pool.GIB, 0)

        with patch.multiple(
            pool, locked=self.clock.lock, fcntl=SimpleNamespace(flock=self.clock.unlock, LOCK_UN=0),
            configure=lambda: pool.ROOT, requests=lambda path: [pool.Request(path, 0, True, False, 2, 2)],
            pressure=lambda *args: 0, cpu_quota=lambda g: 600, tune=lambda g: (600, 0),
            pool_signals=lambda g: (0, 0, []), snapshot=snapshot, readnum=read_limit,
            spawn=lambda *a, **kw: SimpleNamespace(poll=lambda: None),
            note_turn=lambda team: None, log=lambda **kw: None, birth=lambda pid: "123",
        ):
            pool.launch(a, unit, 0, {}, True, ["true"])
            self.assertTrue(self.clock.lock(b))
            self.assertEqual(pool.admission(None, b, {}), (0, 600, "slots"))
            pool.await_permit(unit, 100, "123")
            self.assertFalse((pool.ROOT / (unit + ".permit")).exists())


if __name__ == "__main__":
    for count in (1, 16, 128):
        clock, starts = burst(count)
        print(count, "jobs, total locked ms", clock.held_ms, "first/last start ms",
              starts[0], starts[-1])
