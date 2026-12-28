"""Synthetic Linux sysfs, cgroup and systemd inputs. No system services."""

import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import check_pool as pool
from policy import Host, GIB as G, available_room, derive_policy, discover_host


DESKTOP = Host(16, 16, 8, 64 * G)
WORKER = Host(256, 256, 128, 512 * G)
DEDICATED = {"OS_CHECK_PROFILE": "dedicated"}


class Policies(unittest.TestCase):
    def setUp(self):
        self.addCleanup(pool.set_policy, pool.POLICY)
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.group = self.root / "user" / "manager" / pool.SLICE
        self.group.parent.mkdir(parents=True)

    def test_workstation_and_worker(self):
        desktop = derive_policy(DESKTOP, {})
        self.assertEqual(desktop.cpu_tiers, (150, 300, 600))
        self.assertEqual((desktop.pool_bytes, desktop.max_job_gib), (24 * G, 20))
        self.assertEqual((desktop.caps, desktop.tasks), ((4, 6, 7), 576))
        self.assertEqual(derive_policy(WORKER, {}).caps, desktop.caps)

        worker = derive_policy(WORKER, DEDICATED)
        pool.set_policy(worker)
        self.assertEqual(worker.cpu_tiers, (6400, 12800, 25600))
        self.assertEqual(pool.cpu_target(220, 0), 25600)
        self.assertEqual(pool.capacity(25600, 0, 0), (255, 255, 256))
        self.assertEqual(pool.capacity(12800, 0, 0)[2], 128)
        self.assertEqual(pool.capacity(25600, 55, 0), (0, 0, 0))
        self.assertEqual(pool.POOL, 496 * G)
        self.assertEqual(pool.budget(512 * G, [], 32, 32), 32)

    def test_discovery_and_live_room(self):
        parent = self.group.parent
        (self.root / "online").write_text("0-7,10-11")
        for cpu in (2, 3):
            topology = self.root / f"cpu{cpu}" / "topology"
            topology.mkdir(parents=True)
            (topology / "physical_package_id").write_text("0")
            (topology / "core_id").write_text("1")
        (parent / "cpuset.cpus.effective").write_text("1-3,9")
        (parent / "cpu.max").write_text("max 100000")
        (parent.parent / "cpu.max").write_text("150000 100000")
        (parent / "memory.max").write_text(str(8 * G))
        (parent / "memory.current").write_text(str(2 * G))
        (parent / "pids.max").write_text("80")
        (parent / "pids.current").write_text("30")
        with patch.object(os, "sched_getaffinity", create=True, return_value={2, 3, 4, 9}):
            host = discover_host(self.group, 64 * G, self.root, self.root)
        self.assertEqual(host, Host(10, 2, 1, 64 * G, 150, 8 * G, 80))
        constrained = derive_policy(host, {"OS_CHECK_HEADROOM_GIB": "1"})
        pool.set_policy(constrained)
        self.assertEqual(constrained.cpu_tiers, (150, 150, 150))
        self.assertEqual(constrained.caps, (1, 2, 2))
        state = (0, 0, [], 6 * G, 0)
        self.assertEqual(pool.elastic(constrained.caps, "normal", 150, 0, 0, 0, 0,
                                      state, 0, []), (constrained.caps, "normal"))
        self.assertEqual((pool.RESERVE, pool.MAX_JOB_GIB), (3 * G, 5))
        self.assertIn("ancestor_memory", constrained.constraints)
        self.assertEqual(constrained.regular_tasks, 40)
        room = available_room(self.group, 60 * G, self.root)
        self.assertEqual(room, (6 * G, 50))
        # Two GiB used outside the pool, then a single 2 + 1 GiB reserve.
        self.assertEqual(pool.budget(room[0], [], 5, 2), 3)
        self.assertEqual(pool.budget(room[0], [], 4, 4), 0)

        self.group.mkdir()
        (self.group / "pids.current").write_text("0")
        with patch.object(pool, "host_memory", return_value=(64 * G, 60 * G)), patch.object(
            pool, "available_room", return_value=room
        ):
            self.assertEqual(pool.snapshot(self.group)[3:], (6 * G, 30))

    def test_minimum_host_does_not_trigger_empty_pool_guard(self):
        pool.set_policy(derive_policy(Host(2, 2, None, 3 * G), {}))
        self.assertEqual(pool.POOL, 2 * G)
        caps, mode = pool.memory_mode(200, 0, 0, 0, 0, (0, 0, [], 3 * G, 0), 0)
        self.assertEqual((caps, mode), ((1, 2, 2), "normal"))
        self.assertEqual(pool.budget(3 * G, [], 8, 2), 2)

    def test_reject_contradictions(self):
        for env in [
            {"OS_CHECK_PROFILE": "big"},
            {"OS_CHECK_HEADROOM_GIB": "-1"},
            {"OS_CHECK_HEADROOM_GIB": "47"},
            {"OS_CHECK_HEADROOM_GIB": "30", "OS_CHECK_POOL_GIB": "19"},
            {"OS_CHECK_CPU_PERCENT": "601"},
            {"OS_CHECK_TASKS": "577"},
            {"OS_CHECK_POOL_GIB": "1"},
            {**DEDICATED, "OS_CHECK_CPU_PERCENT": "1601"},
        ]:
            with self.subTest(env=env), self.assertRaises(ValueError):
                derive_policy(DESKTOP, env)

    def test_smallest_pid_cap_allows_serial_work(self):
        policy = derive_policy(DESKTOP, {"OS_CHECK_TASKS": "16"})
        pool.set_policy(policy)
        self.assertEqual((policy.regular_tasks, policy.light_tasks), (8, 5))
        request = pool.Request(Path("regular"), 0, False, False, 8, 4)
        args = ([request], 1, policy.caps, 0, 0, [], 58 * G)
        self.assertEqual(pool.select(*args, 8)[1], 8)
        self.assertEqual(pool.select(*args, 9)[1], 0)
        with patch.object(pool.sp, "Popen") as launcher, patch.object(pool, "birth", return_value="1"):
            pool.spawn(["true"], pool.unit_name("normal", "test"), 8)
        self.assertIn("TasksMax=8", launcher.call_args.args[0])

    def test_matching_controls_do_not_authorize_a_different_profile(self):
        profile = derive_policy(DESKTOP, {})
        pool.set_policy(profile)
        with patch.object(pool, "ROOT", self.root), patch.object(
            pool, "pool_path", return_value=self.group
        ), patch.object(pool.sp, "run") as systemctl:
            def fake_start(args, **_):
                if "start" in args:
                    self.group.mkdir()
                    for name, value in {
                        "cpu.max": "150000 100000", "cpu.weight": 10, "memory.max": 24 * G,
                        "memory.swap.max": 0, "pids.max": 576,
                    }.items():
                        (self.group / name).write_text(str(value))

            systemctl.side_effect = fake_start
            pool.configure()
            self.assertIn("CPUQuota=150%", systemctl.call_args_list[0].args[0])
            self.assertIn(f"MemoryMax={24 * G}", systemctl.call_args_list[0].args[0])
            systemctl.reset_mock()
            pool.configure()
            pool.set_policy(derive_policy(DESKTOP, dict(
                DEDICATED, OS_CHECK_CPU_PERCENT="600", OS_CHECK_POOL_GIB="24", OS_CHECK_TASKS="576"
            )))
            with self.assertRaisesRegex(RuntimeError, "conflicting"):
                pool.configure()
            systemctl.assert_not_called()

    def test_status_is_read_only(self):
        pool.set_policy(derive_policy(WORKER, DEDICATED))
        with patch.object(pool, "ROOT", self.root), patch.object(
            pool, "pool_path", return_value=self.group
        ), patch.object(pool, "host_memory", return_value=(512 * G, 500 * G)), patch.object(
            pool, "pressure", return_value=0
        ), patch("builtins.print") as report:
            pool.status()
        data = json.loads(report.call_args.args[0])
        self.assertEqual(data["policy"]["host"]["physical_cores"], 128)
        self.assertEqual(data["policy"]["cpu_percent"], 25600)
        self.assertEqual(data["policy"]["tasks"], 40960)
        self.assertFalse((self.root / "policy.json").exists())
        self.assertFalse(self.group.exists())
