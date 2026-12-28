"""Offline CPU grants and deadline tests with disposable synthetic scopes."""

import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import check_pool as pool
from job_grants import ActiveScope, ScopeBudget, available_cpus, child_environment, cpu_grant
from job_spec import parse_job


class GrantChecks(unittest.TestCase):
    def test_grant_is_a_ceiling_in_whole_cpu_time_units(self):
        spec = SimpleNamespace(cpu_min=1, cpu_preferred=8, cpu_max=16)
        self.assertEqual([cpu_grant(spec, n, False) for n in (1, 4, 8, 16)], [1, 4, 8, 8])
        self.assertEqual(cpu_grant(spec, 8, True), 1)
        self.assertEqual(cpu_grant(spec, 0, True), 0)
        self.assertEqual(cpu_grant(None, 0, False), 1)
        spec.cpu_min = 2
        self.assertEqual(cpu_grant(spec, 8, True), 0)
        self.assertEqual(cpu_grant(spec, 1, False), 0)

    def test_running_allocations_and_downshift(self):
        active = [ActiveScope("alpha", False, 4, 5 << 30), ("beta", True)]
        self.assertEqual(tuple(active[0]), ("alpha", False))
        self.assertEqual(available_cpus(850, active), 3)
        self.assertEqual(available_cpus(300, active), 0)
        self.assertEqual(available_cpus(300, active[1:]), 2)
        self.assertEqual(available_cpus(300, []), 3)

    def test_worker_processes_do_not_each_start_a_full_thread_pool(self):
        original = {"PYTEST_XDIST_AUTO_NUM_WORKERS": "2", "OPENBLAS_NUM_THREADS": "32"}
        env = child_environment(original, 4, "workers")
        self.assertEqual(env["OS_CHECK_GRANTED_CPUS"], "4")
        self.assertEqual(env["MAKEFLAGS"], "-j4")
        self.assertEqual(env["RAYON_NUM_THREADS"], "4")
        self.assertEqual(env["PYTEST_XDIST_AUTO_NUM_WORKERS"], "2")
        self.assertEqual(env["OPENBLAS_NUM_THREADS"], "1")
        self.assertEqual(env["MKL_NUM_THREADS"], "1")
        self.assertEqual(original["OPENBLAS_NUM_THREADS"], "32")
        for value in ("-j2", "-kj 2", "j2", "s --jobs 2", "--jobs=2 --jobserver-auth=3,4"):
            env = child_environment({"MAKEFLAGS": value}, 4, "workers")
            self.assertEqual(env["MAKEFLAGS"], "-j2")

    def test_thread_mode_and_legacy_serial_defaults(self):
        env = child_environment({"OMP_NUM_THREADS": "2,1"}, 8, "threads")
        self.assertEqual(env["OMP_NUM_THREADS"], "2")
        self.assertEqual(env["OPENBLAS_NUM_THREADS"], "8")
        self.assertEqual(env["RAYON_NUM_THREADS"], "1")
        self.assertEqual(env["CMAKE_BUILD_PARALLEL_LEVEL"], "1")
        self.assertEqual(env["MAKEFLAGS"], "-j1")
        for key, value in child_environment({}, 1, "serial").items():
            self.assertEqual(value, "-j1" if key == "MAKEFLAGS" else "1")

    def test_scope_ceiling_and_independent_timeouts(self):
        for n in (0, -1, 86401, 1.0, True):
            self.assertRaises(ValueError, ScopeBudget, 1, n)
        self.assertRaises(ValueError, ScopeBudget, -1, 600)
        self.assertRaises(ValueError, ScopeBudget, 65537, 600)
        budget = ScopeBudget(4, 300)
        self.assertEqual((budget.runtime_s, budget.guard_s), (330, 350))
        self.assertEqual(
            budget.timeout_command(["tool", "--flags"]),
            ["/usr/bin/timeout", "--kill-after=10s", "--", "300s", "tool", "--flags"],
        )
        with TemporaryDirectory() as tmp:
            scope = Path(tmp)
            for value in ("max 100000", "100000 100000", "400001 100000"):
                (scope / "cpu.max").write_text(value)
                self.assertRaises(RuntimeError, budget.verify_cpu, scope)
            (scope / "cpu.max").write_text("400000 100000")
            budget.verify_cpu(scope)


class SupervisorChecks(unittest.TestCase):
    def setUp(self):
        self.spec = parse_job(
            '{"version":1,"cpu_min":2,"cpu_preferred":8,"cpu_max":16,'
            '"memory_gib":6,"timeout_s":300,"team":"alpha"}'
        )
        self.unit = pool.unit_name("normal", "alpha")
        self.w = pool.Request(Path("0-R-" + self.unit), 0, False, False, 6, 6, self.spec)

    def test_recheck_after_tuning_and_release_after_completion(self):
        w = self.w
        active = [ActiveScope("beta", False, 2, 4 * pool.GIB)]
        usage = (1, 0, [(4 * pool.GIB, 0)], 50 * pool.GIB, 64)
        with patch.multiple(
            pool, requests=lambda path: [w], snapshot=lambda g: usage,
            pool_signals=lambda g: (0, 0, active), pressure=lambda *a: 0,
            cpu_quota=lambda g: 600, tune=lambda g: (300, 0), previous_turns=lambda: {},
        ):
            row = {}
            self.assertEqual(pool.admission(None, w.path, row), (0, 300, "cpu"))
            self.assertEqual(row["admission"]["blocker"], "cpu")
            self.assertEqual(row["admission"]["granted_cpus"], 0)
            active.clear()
            usage = (0, 0, [], 50 * pool.GIB, 0)
            self.assertEqual(pool.admission(None, w.path, row), (6, 300, "ready"))
            self.assertEqual(row["granted_cpus"], 3)
            self.assertEqual(w.stamp, 0)

    def test_low_quota_does_not_pin_first_wide_request(self):
        w = self.w
        with patch.multiple(
            pool, requests=lambda path: [w], snapshot=lambda g: (0, 0, [], 50 * pool.GIB, 0),
            pool_signals=lambda g: (0, 0, []), pressure=lambda *a: 0,
            cpu_quota=lambda g: 150, tune=lambda g: (600, 0), previous_turns=lambda: {},
        ):
            row = {}
            self.assertEqual(pool.admission(None, w.path, row), (6, 600, "ready"))
            self.assertEqual(row["granted_cpus"], 6)

    def test_scope_lifetime_and_argv(self):
        cmd = ["tool", "--inside", "a b", "--quiet", ""]
        with patch.dict(os.environ, {"OMP_NUM_THREADS": "8"}, clear=True), patch.object(
            pool, "birth", return_value="123"
        ), patch.object(pool.sp, "Popen") as create:
            pool.spawn(cmd, self.unit, 6, self.spec, 4)
            args = create.call_args.args[0]
            env = create.call_args.kwargs["env"]
            self.assertIn("CPUQuota=400%", args)
            self.assertIn("RuntimeMaxSec=330s", args)
            self.assertEqual(env["OMP_NUM_THREADS"], "1")
            self.assertEqual(env["OS_CHECK_GRANTED_CPUS"], "4")
            self.assertEqual(env["MAKEFLAGS"], "-j4")
            self.assertEqual(args[-len(cmd):], cmd)
            inner = args[args.index("--inside"):]
            with patch.object(pool, "in_scope", return_value=23) as inside, patch.object(
                pool.os, "umask"
            ), patch.object(pool, "fcntl"), patch.object(pool.sys, "platform", "linux"):
                self.assertEqual(pool.cli(inner), 23)
            self.assertEqual(inside.call_args.args[2], cmd)
            self.assertEqual(inside.call_args.args[-1], ScopeBudget(4, 300))
            pool.spawn(cmd, self.unit, 6)
            args = create.call_args.args[0]
            self.assertNotIn("CPUQuota=100%", args)
            self.assertIn("RuntimeMaxSec=630s", args)
            self.assertEqual(create.call_args.kwargs["env"]["MAKEFLAGS"], "-j1")

    def test_payload_exit_timeout_and_signal_propagation(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            scope = root / pool.SLICE / self.unit
            scope.mkdir(parents=True)
            (scope / "cpu.max").write_text("400000 100000")
            (scope / "memory.max").write_text(str(6 * pool.GIB))
            (scope / "memory.high").write_text(str(6 * pool.GIB * 3 // 4))
            (scope / "memory.swap.max").write_text("0")
            paths = {
                "/proc/self/cgroup": SimpleNamespace(read_text=lambda: "0::/fake"),
                "/sys/fs/cgroup/fake": scope,
            }
            budget = ScopeBudget(4, 300)
            with patch.multiple(
                pool, ROOT=root, Path=paths.__getitem__, scope_stats=lambda g: {},
            ), patch.object(pool, "arm_guard") as guard, patch.object(
                pool, "await_permit", create=True
            ), patch.object(pool.sp, "call") as call:
                for rc, expected in ((23, 23), (75, 75), (124, 124), (-15, 143)):
                    call.return_value = rc
                    self.assertEqual(
                        pool.in_scope(self.unit, 6, ["tool"], 1, "start", budget), expected
                    )
                    call.assert_called_with(budget.timeout_command(["tool"]))
                    guard.assert_called_with(scope, 1, "start", budget)
                (scope / "cpu.max").write_text("max 100000")
                self.assertRaises(
                    RuntimeError, pool.in_scope, self.unit, 6, ["tool"], 1, "start", budget
                )
                self.assertEqual(call.call_count, 4)

    def test_failed_launch_cannot_reserve_capacity(self):
        with TemporaryDirectory() as folder, patch.object(
            pool, "birth", return_value="123"
        ), patch.object(pool.sp, "Popen", side_effect=OSError("synthetic failure")):
            root = Path(folder)
            (root / "memory.pressure").write_text("full avg10=0\n")
            (root / "memory.current").write_text("0")
            self.assertRaises(OSError, pool.spawn, ["tool"], self.unit, 6, self.spec, 4)
            self.assertEqual(available_cpus(600, pool.pool_signals(root)[2]), 6)
            scope = root / self.unit
            scope.mkdir()
            (scope / "cpu.max").write_text("400000 100000")
            (scope / "memory.max").write_text(str(6 * pool.GIB))
            running = pool.pool_signals(root)[2]
            self.assertEqual(running, [ActiveScope("alpha", False, 4, 6 * pool.GIB)])
            self.assertEqual(available_cpus(600, running), 2)

    def test_interrupt_cleanup_targets_the_original_scope(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            scope = root / self.unit
            scope.mkdir()
            (scope / "cgroup.events").write_text("populated 1\n")
            calls = []

            def stop(args, timeout):
                calls.append(args)
                (scope / "cgroup.events").write_text("populated 0\n")
                return SimpleNamespace(returncode=0)

            with patch.multiple(
                pool, ROOT=root, pool_path=lambda: root, sample=lambda g: (0,),
                birth=lambda pid: None, scope_stats=lambda g: {},
            ), patch.object(pool.time, "sleep"), patch.object(
                pool.sp, "run", side_effect=stop
            ), patch.object(pool, "log") as log:
                pool.guard(self.unit, scope.stat().st_ino, 1, "start", 2, "child")
                self.assertEqual(calls, [pool.CTL + ["stop", self.unit]])
                self.assertEqual(log.call_args.kwargs["reason"], "orphan")
                self.assertTrue(log.call_args.kwargs["removed"])
