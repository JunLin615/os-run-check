"""Synthetic v1 requests, legacy compatibility and queue deadlines."""

from contextlib import nullcontext
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import check_pool as pool
from job_spec import parse_job


EXAMPLE = dict(
    version=1, cpu_min=2, cpu_preferred=8, cpu_max=16, memory_gib=6,
    estimate_s=90, timeout_s=300, queue_s=120, team="alpha", priority="joint",
    family="lint", size_band="s", job_id="a1", attempt_id="a2", run_id="a3",
)


class JobTests(unittest.TestCase):
    def test_serial_and_legacy_precedence(self):
        settings = dict(OS_CHECK_TEAM="beta", OS_CHECK_CLASS="heavy", OS_W2_MEMORY_GIB="9",
                        OS_CHECK_MEMORY_GIB="5", OS_CHECK_PRIORITY="joint")
        with patch.dict(os.environ, settings, clear=True):
            self.assertIsNone(pool.job_for(["true"]))
            self.assertEqual(pool.demand(["true"]), ("heavy", 5, 5))
            os.environ["OS_CHECK_JOB"] = '{"version":1}'
            job = pool.job_for(["true"])
            self.assertEqual((job.kind, job.team, job.priority), ("heavy", "beta", "joint"))
            self.assertEqual((job.cpu_min, job.cpu_preferred, job.cpu_max, job.mode),
                             (1, 1, 1, "serial"))
            self.assertEqual((job.memory_min_gib, job.memory_gib), (5, 5))
            self.assertEqual((job.queue_s, job.timeout_s), (480, 600))
            os.environ["OS_CHECK_JOB"] = json.dumps({
                "version": 1, "class": "auto", "priority": "standard", "team": "alpha",
                "memory_gib": 3, "memory_min_gib": 2, "expected_gib": 1,
            })
            os.environ.update(OS_CHECK_CLASS="invalid", OS_CHECK_MEMORY_GIB="invalid")
            job = pool.job_for(["true"])
            self.assertEqual((job.kind, job.team, job.priority), ("light", "alpha", "standard"))
            self.assertEqual((job.memory_min_gib, job.memory_gib, job.queue_s), (2, 3, 240))

    def test_exact_flexible_and_light_promotion(self):
        spec = parse_job(json.dumps(EXAMPLE), auto_class="light")
        self.assertEqual((spec.kind, spec.mode), ("normal", "workers"))
        self.assertEqual((spec.memory_min_gib, spec.memory_gib), (6, 6))
        self.assertEqual((spec.estimate_s, spec.timeout_s), (90, 300))
        self.assertEqual(spec.to_dict(), {**EXAMPLE, "class": "normal",
                                         "mode": "workers", "memory_min_gib": 6})
        self.assertRaises(ValueError, parse_job, json.dumps(EXAMPLE), max_job_gib=5)
        small = parse_job('{"version":1}', max_job_gib=3)
        self.assertEqual((small.memory_min_gib, small.memory_gib), (3, 3))

    def test_reject_invalid_object_range_type_or_overflow(self):
        invalid = [
            "{}", "[]", "{", '{"version":1,"version":1}', " " * 4097,
            "[" * 1500 + "]" * 1500,
        ]
        for fields in (
            {"version": 2}, {"version": True}, {"argv": []}, {"class": []},
            {"cpu_min": 0}, {"cpu_min": 2, "cpu_preferred": 1},
            {"cpu_max": 2, "cpu_preferred": 4}, {"cpu_max": 65537},
            {"cpu_min": 4, "mode": "serial"}, {"mode": "custom"},
            {"memory_gib": 0}, {"memory_min_gib": 2}, {"memory_gib": 2, "memory_min_gib": 3},
            {"memory_gib": 2, "expected_gib": 3}, {"memory_gib": 1.0}, {"estimate_s": None},
            {"timeout_s": 0}, {"queue_s": -1}, {"timeout_s": 2**90},
            {"queue_s": "4"}, {"estimate_s": False}, {"priority": "root"},
            {"team": "a/b"}, {"job_id": "a" * 65}, {"family": "x" * 25},
        ):
            invalid.append(json.dumps({"version": 1, **fields}))
        for raw in invalid:
            with self.subTest(raw=raw):
                self.assertRaises(ValueError, parse_job, raw)

    def test_ticket_round_trip_and_age(self):
        spec = parse_job(json.dumps(EXAMPLE))
        with TemporaryDirectory() as folder, patch.dict(os.environ, {"OS_CHECK_TEAM": "beta"}):
            path = Path(folder) / ("00000000000000000123-R-" + pool.unit_name("normal", "alpha"))
            path.write_text(pool.ticket_text(True, 6, 6, spec), encoding="ascii")
            first, = pool.requests(path)
            self.assertEqual(first.spec, spec)
            self.assertEqual((first.stamp, first.team, first.joint, first.wanted, first.floor),
                             (123, "alpha", True, 6, 6))
            self.assertEqual(pool.requests(path), [first])
            path.write_text(pool.ticket_text(False, 8, 4, None), encoding="ascii")
            self.assertEqual(pool.requests(path), [pool.Request(path, 123, False, False, 8, 4)])
            for bad in (json.dumps({**EXAMPLE, "team": "beta"}), '{"version":2}', "1 6 6" + " " * 4097):
                path.write_text(bad, encoding="ascii")
                self.assertEqual(pool.requests(path), [])

    @unittest.skipUnless(pool.fcntl, "requires flock")
    def test_live_ticket(self):
        spec = parse_job(json.dumps(EXAMPLE))
        with TemporaryDirectory() as folder, patch.object(pool, "ROOT", Path(folder)):
            with pool.ticket(False, pool.unit_name("normal", "alpha"), True, 6, 6, spec) as path:
                row, = pool.requests(path)
                self.assertEqual(row.spec, spec)
                self.assertEqual(row.stamp, int(path.name.split("-")[0]))
            self.assertFalse(path.exists())

    def test_child_flags_and_unsupported_grants(self):
        cmd = ["my-check", "--status", "--help", "--", "-j4", "a b", ""]
        with TemporaryDirectory() as folder, patch.object(pool, "ROOT", Path(folder)), patch.dict(
            os.environ, {"OS_CHECK_JOB": '{"version":1,"queue_s":3}'}, clear=True
        ), patch.object(pool, "ticket", return_value=nullcontext(Path("ticket"))) as publish, patch.object(
            pool, "launch", return_value=None
        ) as launch:
            self.assertEqual(pool.main(cmd), 75)
            self.assertEqual(launch.call_args.args[5], cmd)
            self.assertEqual(launch.call_args.args[6].queue_s, 3)
            os.environ["OS_CHECK_JOB"] = json.dumps({
                **EXAMPLE, "cpu_min": 65536, "cpu_preferred": 65536, "cpu_max": 65536,
            })
            self.assertRaises(ValueError, pool.main, cmd)
            publish.assert_called_once()

    def test_try_once_and_expired_during_admission(self):
        with TemporaryDirectory() as folder, patch.object(pool, "ROOT", Path(folder)), patch.object(
            pool, "fcntl"
        ), patch.object(pool, "locked", return_value=False) as acquire, patch.object(
            pool, "log"
        ) as log, patch.object(pool.time, "sleep") as sleep, patch("builtins.print"), patch.object(
            pool, "configure"
        ), patch.object(pool, "admission") as admission, patch.object(
            pool, "spawn"
        ) as spawn, patch.object(pool, "prepare_cpu_sample", return_value=None) as prepare:
            args = (Path("ticket"), "unit", 10, {}, False, ["cmd"])
            self.assertIsNone(pool.launch(*args, parse_job('{"version":1,"queue_s":0}')))
            acquire.assert_called_once()
            sleep.assert_not_called()
            prepare.assert_not_called()
            acquire.return_value = True
            with patch.object(pool.time, "monotonic", return_value=10) as clock:
                def slow_decision(*args):
                    clock.return_value = 12
                    return 4, 600, "ready"

                admission.side_effect = slow_decision
                self.assertIsNone(pool.launch(*args, parse_job('{"version":1,"queue_s":1}')))
            spawn.assert_not_called()
            self.assertEqual(log.call_args.kwargs["exit"], 75)


if __name__ == "__main__":
    unittest.main()
