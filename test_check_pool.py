"""Offline policy and queue regression checks. No services, CPU pressure or private data needed."""

import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
import check_pool as pool

G = pool.GIB


class PoolChecks(unittest.TestCase):
    def test_classification(self):
        with patch.dict(os.environ, {}, clear=True):
            for argv in (
                "uv run --frozen ruff check .",
                "python3 -m mypy tools",
                "pytest tests/test_one.py::test_x",
                "node --test test/unit/a.test.ts",
            ):
                self.assertEqual(pool.demand(argv.split()), ("light", 2, 2))
            self.assertEqual(pool.demand(["npx", "playwright", "test"]), ("heavy", 20, 4))
            self.assertEqual(
                pool.demand(["bash", "-c", "ruff check . && pytest"]), ("normal", 8, 4)
            )
            os.environ["OS_W2_MEMORY_GIB"] = "7"
            self.assertEqual(pool.demand(["mypy"]), ("normal", 7, 7))
            os.environ["OS_CHECK_CLASS"] = "invalid"
            self.assertRaises(ValueError, pool.demand, ["true"])

    def req(self, name, age=0, light=False, joint=False, size=None):
        n = 2 if light else 8
        return pool.Request(
            Path(name), (100 - age) * 10**9, light, joint, size or n, size or (2 if light else 4)
        )

    def pick(self, *ws, regular=0, fast=0, held=0, free=60, tasks=0, cpu=600, psi=0, mem=0):
        return pool.select(
            ws,
            100 * 10**9,
            pool.capacity(cpu, psi, mem),
            regular,
            fast,
            [(held * G, 0)],
            free * G,
            tasks,
        )

    def test_joint_then_light(self):
        r = self.req("r", 15)
        l = self.req("l", 7, light=True)
        j = self.req("j", 1, joint=True)
        jl = self.req("jl", 0, light=True, joint=True)
        self.assertEqual(self.pick(r, l)[0], l)
        self.assertEqual(self.pick(r, l, j)[0], j)
        self.assertEqual(self.pick(r, l, j, jl)[0], jl)

    def test_age_and_fairness(self):
        old = self.req("a", 46)
        self.assertEqual(self.pick(self.req("b", 44, True, True), old)[0], old)
        self.assertEqual(self.pick(self.req("b", 45, True, True), old)[0], old)
        self.assertEqual(self.pick(self.req("c", 15), self.req("d", 8))[0].path, Path("c"))

    def test_lane_and_pressure(self):
        l = self.req("l", light=True)
        r = self.req("r")
        self.assertEqual(self.pick(l, fast=5)[1], 2)
        self.assertEqual(self.pick(l, fast=6)[2], "slots")
        self.assertEqual(self.pick(r, regular=3)[1], 8)
        self.assertEqual(self.pick(r, regular=4)[2], "slots")
        self.assertEqual(self.pick(l, fast=3, regular=4)[2], "slots")
        self.assertEqual(self.pick(l, cpu=300, fast=3)[2], "slots")
        self.assertEqual(self.pick(l, cpu=150, fast=1)[1], 2)
        self.assertEqual(self.pick(l, psi=55)[2], "pressure")
        self.assertEqual(self.pick(l, mem=2)[2], "pressure")
        self.assertEqual(self.pick(l, fast=2, mem=1)[2], "slots")
        self.assertEqual(self.pick(l, fast=3, psi=10)[2], "slots")
        self.assertEqual(self.pick(r, tasks=417)[2], "tasks")
        self.assertEqual(self.pick(l, tasks=417)[1], 2)
        self.assertEqual(self.pick(l, tasks=481)[2], "tasks")

    def test_skip_blocked_then_drain(self):
        l = self.req("l", light=True)
        big = self.req("big", 40, joint=True, size=20)
        self.assertEqual(self.pick(big, l, held=8)[0], l)
        self.assertEqual(self.pick(big._replace(stamp=0), l, held=8, fast=1)[2], "memory")
        self.assertEqual(self.pick(big._replace(stamp=0), l, held=8, regular=1)[0], l)
        self.assertEqual(self.pick(big, l, regular=4)[0], l)
        self.assertEqual(self.pick(big, l, held=0)[1], 20)

    def test_memory_limits(self):
        r = self.req("r")
        self.assertEqual(self.pick(r, free=21)[1], 0)
        self.assertEqual(self.pick(r._replace(stamp=0), free=21)[1], 5)
        self.assertEqual(self.pick(r._replace(stamp=0), regular=2, held=16)[1], 6)
        self.assertEqual(self.pick(self.req("l", light=True), free=17)[1], 0)
        self.assertEqual(pool.budget(50 * G, [(20 * G, 0), (4 * G, 0)], 2, 2), 0)
        self.assertEqual(pool.budget(24 * G, [(8 * G, 1 * G)], 2, 2), 0)
        self.assertEqual(self.pick(r, self.req("s"))[1], 5)
        self.assertEqual(self.pick(self.req("r", size=8), self.req("s"))[1], 8)

    def test_priority_and_team(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(pool.labels(), ("default", "standard"))
            os.environ.update(OS_CHECK_TEAM="docs-api_2", OS_CHECK_PRIORITY="joint")
            self.assertEqual(pool.labels(), ("docs-api_2", "joint"))
            for label in ("", "/tmp/file", "a b", "*", "x" * 25):
                os.environ["OS_CHECK_TEAM"] = label
                self.assertRaises(ValueError, pool.labels)
            os.environ.update(OS_CHECK_TEAM="core", OS_CHECK_PRIORITY="other")
            self.assertRaises(ValueError, pool.labels)

    @unittest.skipUnless(pool.fcntl, "requires flock")
    def test_live_and_abandoned_ticket(self):
        import fcntl

        with TemporaryDirectory() as folder, patch.object(pool, "ROOT", Path(folder)):
            with pool.ticket(False, "one.scope") as first:
                stale = first.parent / "00000000000000000000-R-stale.scope"
                stale.touch()
                old = first.parent / "00000000000000000001-L-empty.scope"
                with old.open("x") as live, pool.ticket(True, "fast.scope", True, 2, 2) as fast:
                    fcntl.flock(live, fcntl.LOCK_EX)
                    rows = pool.requests(first)
                    self.assertEqual({r.path for r in rows}, {first, fast})
                    self.assertTrue(next(r for r in rows if r.light).joint)
                    self.assertTrue(old.exists())
                    self.assertFalse(stale.exists())
                self.assertEqual([r.path for r in pool.requests(first)], [first])
            self.assertEqual(list(first.parent.iterdir()), [])

    def test_recheck_after_tune(self):
        req = self.req("x", light=True)
        with patch.object(pool, "requests", return_value=[req]), patch.object(
            pool, "snapshot", return_value=(1, 1, [], 40 * G, 110)
        ), patch.object(pool, "pool_signals", return_value=(0, 0, [])), patch.object(
            pool, "pressure", return_value=0
        ), patch.object(
            pool, "cpu_quota", return_value=600
        ), patch.object(
            pool, "tune", return_value=(150, 0)
        ):
            self.assertEqual(pool.admission(None, req.path, {}), (0, 150, "slots"))

    def test_busy_and_normal_quotas(self):
        self.assertEqual(
            [
                pool.cpu_target(8, 0),
                pool.cpu_target(5, 4),
                pool.cpu_target(1, 3),
                pool.cpu_target(10, 30),
            ],
            [600, 300, 150, 150],
        )

    def test_quota_feedback_keeps_admission_guard(self):
        self.assertEqual(pool.cpu_target(14, 70, 58), 600)
        self.assertEqual(pool.cpu_target(5, 70, 58), 150)
        self.assertEqual(pool.cpu_target(14, 70, 5), 150)
        self.assertEqual(pool.capacity(600, 70, 0), (0, 0, 0))
        with TemporaryDirectory() as folder, patch.object(pool, "ROOT", Path(folder)), patch.object(
            pool, "tune", return_value=(600, 70)
        ) as probe:
            self.assertEqual(pool.refresh_quota(None, 150, 70), (600, 70))
            pool.refresh_quota(None, 150, 70)
            probe.assert_called_once()

    def test_flexible_heavy_sharing(self):
        heavy = self.req("h")._replace(wanted=20)
        self.assertEqual(self.pick(heavy)[1], 20)
        self.assertEqual(self.pick(heavy, self.req("r"))[1], 10)
        self.assertEqual(self.pick(self.req("h", size=20), self.req("r"))[1], 20)

    def test_team_names(self):
        for team in ["a", "docs", "runtime", "image-tests", "optics_3"]:
            for kind in ("light", "normal", "heavy"):
                name = pool.unit_name(kind, team)
                self.assertEqual(pool.unit_team(name), team)
                self.assertEqual(name.startswith(pool.FAST_PREFIX), kind == "light")
                self.assertEqual(pool.normal_ticket(self.req("23-R-" + name)), kind == "normal")

    def test_share_then_rotate(self):
        a = self.req(pool.unit_name("normal", "e"), 80)
        b = self.req(pool.unit_name("normal", "k"), 70)
        c = self.req(pool.unit_name("normal", "r"), 68)
        args = ([a, b, c], 100 * 10**9, (4, 6, 7), 1, 0, [(5 * G, 0)], 40 * G, 65)
        self.assertEqual(pool.select(*args, [("e", False)], {"k": 99})[0], c)
        self.assertEqual(pool.select(*args, [("e", False)], {"r": 99})[0], b)
        self.assertEqual(pool.select(*args, [("k", False)], {"r": 99})[0], a)
        with TemporaryDirectory() as d, patch.object(pool, "ROOT", Path(d)):
            pool.note_turn("e")
            self.assertGreater(pool.previous_turns()["e"], 0)

    def test_pool_stall_and_real_pressure(self):
        u = (2, 0, [(8 * G, 4 * G), (5 * G, G)], 38 * G, 144)
        l = self.req(pool.unit_name("light", "k"), 1, True)
        r = self.req(pool.unit_name("normal", "e"), 77)
        caps, mode = pool.memory_mode(600, 0, 55, 54, 0, u, 12 * G)
        self.assertEqual(mode, "light-only")
        self.assertEqual(pool.select([r, l], 100 * 10**9, caps, *u, mode=mode)[0], l)
        self.assertIsNone(pool.select([r], 100 * 10**9, caps, *u, mode=mode)[0])
        for host, local, io, free, current in (
            (55, 0, 0, 38, 12),
            (55, 54, 8, 38, 12),
            (55, 54, 0, 29, 12),
            (55, 54, 0, 38, 22),
        ):
            usage = (*u[:3], free * G, 144)
            self.assertEqual(
                pool.memory_mode(600, 0, host, local, io, usage, current * G)[0], (0, 0, 0)
            )
        self.assertEqual(pool.memory_mode(600, 59, 55, 54, 0, u, 12 * G)[0], (0, 0, 0))
        self.assertEqual(pool.memory_mode(600, 0, 0, 0, 0, u, 12 * G)[0], (4, 6, 7))

    def test_limited_backfill_preserves_explicit_demand(self):
        u = (1, 0, [(5 * G, G)], 38 * G, 70)
        caps, mode = pool.memory_mode(300, 0, 4, 4, 0, u, 10 * G)
        self.assertEqual(mode, "limited")
        r = self.req("reg", 55)
        big = self.req("requested", 70, size=8)
        self.assertEqual(pool.select([big, r], 100 * 10**9, caps, *u, mode=mode)[:2], (r, 4))
        self.assertIsNone(pool.select([big], 100 * 10**9, caps, *u, mode=mode)[0])

    def test_correlated_stalls_with_large_spare_capacity(self):
        u = (2, 0, [(8 * G, 1 * G), (5 * G, 0)], 39 * G, 130)
        args = (600, 0, 14, 18, 0.3, u, 9 * G)
        caps, mode = pool.memory_mode(*args)
        self.assertEqual((caps, mode), ((3, 1, 4), "backfill"))
        heavy = self.req("full", 95)._replace(wanted=20)
        exact = self.req("exact", 93, size=8)
        normal = self.req("reg", 80)
        self.assertEqual(
            pool.select([heavy, exact, normal], 100 * 10**9, caps, *u, mode=mode)[:2], (normal, 5)
        )
        self.assertIsNone(pool.select([normal], 100 * 10**9, caps, 3, *u[1:], mode=mode)[0])
        for idx, value in [
            (0, 300),
            (1, 6),
            (2, 30),
            (3, 8),
            (4, 3),
            (5, (*u[:3], 37 * G, 130)),
            (6, 16 * G),
        ]:
            sample = list(args)
            sample[idx] = value
            self.assertNotEqual(pool.memory_mode(*sample)[1], "backfill")

    def test_backfill_preserves_light_priority(self):
        normal = self.req("2-R-" + pool.unit_name("normal", "k"), 60)
        light = self.req("3-L-" + pool.unit_name("light", "r"), 1, light=True)
        waiting = [normal, light]
        self.assertEqual(
            pool.select(
                waiting,
                100 * 10**9,
                (3, 1, 4),
                2,
                0,
                [(8 * G, 0), (5 * G, 0)],
                40 * G,
                128,
                mode="backfill",
            )[:2],
            (light, 2),
        )

    @unittest.skipUnless(pool.fcntl, "requires flock")
    def test_ticket_preserves_submission_time_and_size(self):
        self.assertGreater(pool.LIGHT_WAIT, 90)
        self.assertGreater(pool.WAIT, pool.LIGHT_WAIT)
        with TemporaryDirectory() as d, patch.object(pool, "ROOT", Path(d)):
            with pool.ticket(False, pool.unit_name("normal", "k")) as w:
                self.assertEqual(w.read_text().strip(), "0 8 4")
                self.assertEqual(pool.requests(w)[0].team, "k")
                self.assertEqual(pool.requests(w)[0].stamp, int(w.name.split("-")[0]))


class ElasticAndGuardChecks(unittest.TestCase):
    req = PoolChecks.req

    def test_dynamic_normal(self):
        jobs = [self.req(f"{i}-R-" + pool.unit_name("normal", "e"), 80) for i in range(6)]
        u = (4, 0, [(4 * G, 1 * G)] * 4, 42 * G, 256)

        def capacity(psi=0, host=0, local=0, io=0, usage=u, current=6, ws=jobs):
            return pool.elastic(
                (4, 6, 7), "normal", 600, psi, host, local, io, usage, current * G, ws
            )

        self.assertEqual(capacity(), ((6, 6, 7), "elastic"))
        self.assertEqual(capacity(psi=5)[0][0], 5)
        for case in [
            dict(psi=8),
            dict(local=3),
            dict(host=0.3),
            dict(io=3),
            dict(usage=(*u[:4], 430)),
            dict(current=18),
            dict(ws=[]),
        ]:
            self.assertEqual(capacity(**case), ((4, 6, 7), "normal"))

        def pick(u, ws=jobs):
            return pool.select(ws, 100 * 10**9, (6, 6, 7), *u, mode="elastic")

        self.assertEqual(pick(u)[1], 4)
        self.assertEqual(pick((5, 0, [(3 * G, G)] * 5, 40 * G, 320))[1], 4)
        self.assertEqual(pick((5, 0, [(4 * G, G)] * 5, 40 * G, 320))[1], 0)
        self.assertEqual(pick(u, [self.req("0-R-" + pool.unit_name("heavy", "e"), 30)])[1], 0)
        self.assertEqual(pick(u, [self.req("0-R-unknown.scope", 30)])[1], 0)
        self.assertEqual(pick(u, [jobs[0]._replace(wanted=8, floor=8)])[1], 0)
        self.assertEqual(pick(u, [self.req("a", 1, True)])[1], 2)
        self.assertEqual(pick(u, [self.req("old", 99), *jobs])[1], 0)

    def test_trip_requires_repeated_correlated_stalls(self):
        prev = (0, 0, 0, 3, 310, 300)
        good = (2, 1600000, 350000, 103, 310, 300)
        self.assertEqual(pool.watch_reason(prev, good, 28), (30, "memory-thrash"))
        self.assertEqual(pool.watch_reason(prev, good, 26), (28, None))
        for pos, val in ((0, 7), (1, 500000), (2, 100000), (3, 3), (4, 240)):
            bad = list(good)
            bad[pos] = val
            self.assertEqual(pool.watch_reason(prev, bad, 28), (0, None))

    def test_scope_isolation(self):
        for name in (
            "osruncheck.slice",
            "osrc_bad_" + "0" * 32 + ".scope",
            "../other.scope",
            "osrc_n_team_*.scope",
        ):
            with self.assertRaises(ValueError):
                pool.guard(name, 1, 1, "0", 2, "0")
        self.assertIsNone(pool.birth(999999999))
        if not Path("/proc/self/stat").exists():
            self.skipTest("requires Linux process start ticks")
        self.assertTrue(pool.birth(os.getpid()))
        with self.assertRaises(RuntimeError):
            pool.arm_guard(None, os.getpid(), "0")


class PublicInterface(unittest.TestCase):
    def test_small_host_preserves_headroom(self):
        self.assertEqual(pool.memory_profile(61 * G), (16 * G, 20))
        self.assertEqual(pool.memory_profile(31 * G), (8 * G, 20))
        self.assertEqual(pool.memory_profile(15 * G), (4 * G, 11))
        self.assertEqual(pool.memory_profile(4 * G - 1), (G, 2))
        with patch.object(pool, "RESERVE", G), patch.object(pool, "MAX_JOB_GIB", 2), patch.dict(
            os.environ, {}, clear=True
        ):
            self.assertEqual(pool.demand(["pytest"]), ("normal", 8, 2))
            r = pool.Request(Path("one"), 0, False, False, 8, 2)
            # A first request need not wait for ageing on a 4 GiB host.
            self.assertEqual(pool.select([r], 1, (4, 6, 7), 0, 0, [], 3 * G, 0)[:2], (r, 2))
            self.assertEqual(pool.budget(2 * G, [], 2, 2), 0)
            os.environ["OS_CHECK_MEMORY_GIB"] = "3"
            self.assertRaises(ValueError, pool.demand, ["true"])

    def test_memory_hint(self):
        with patch.dict(
            os.environ, {"OS_CHECK_MEMORY_GIB": "3", "OS_W2_MEMORY_GIB": "7"}, clear=True
        ):
            self.assertEqual(pool.demand(["true"]), ("light", 3, 3))
            os.environ["OS_CHECK_MEMORY_GIB"] = "8"
            self.assertEqual(pool.demand(["true"]), ("normal", 8, 8))
            for v in ["-1", "0", "1.5", "21", "abc"]:
                os.environ["OS_CHECK_MEMORY_GIB"] = v
                self.assertRaises(ValueError, pool.demand, ["true"])

    @unittest.skipUnless(pool.fcntl, "requires flock")
    def test_log_excludes_argv_and_output(self):
        with TemporaryDirectory() as tmp, patch.object(pool, "ROOT", Path(tmp)), patch.dict(
            os.environ, {}, clear=True
        ):
            with patch.object(pool, "launch", return_value=None) as submit:
                self.assertEqual(pool.main(["/tmp/unknown", "sensitive marker"]), 75)
            row = submit.call_args.args[3]
            self.assertEqual(row["tool"], "other")
            self.assertEqual(row["workload"], "normal")
            pool.log(**row, event="deferred")
            text = (Path(tmp) / "peaks.jsonl").read_text()
            self.assertNotIn("unknown", text)
            self.assertNotIn("sensitive", text)

    def test_unknown_scope_cannot_start_a_guard(self):
        for name in (
            "osrc_n_core_.scope",
            "other.scope",
            "osrc_l_TEAM_" + "0" * 32 + ".scope",
            "osrc_n_team_" + "0" * 31 + ".scope",
        ):
            self.assertRaises(ValueError, pool.guard, name, 1, 1, "0", 2, "0")

    def test_status_is_read_only(self):
        with TemporaryDirectory() as d, patch.object(pool, "ROOT", Path(d) / "state"), patch.object(
            pool, "pool_path", return_value=Path(d) / "no-slice"
        ), patch.object(pool, "pressure", return_value=0), patch.object(
            pool, "host_memory", return_value=(62 * G, 59 * G)
        ), patch(
            "builtins.print"
        ) as output:
            pool.status()
            state = pool.json.loads(output.call_args.args[0])
            self.assertFalse(state["active"])
            self.assertEqual(state["available_bytes"], 59 * G)
            self.assertEqual(list(Path(d).iterdir()), [])

    @unittest.skipUnless(pool.fcntl, "requires flock")
    def test_deferral_runs_no_command(self):
        with TemporaryDirectory() as d, patch.object(pool, "ROOT", Path(d)), patch.object(
            pool, "LIGHT_WAIT", 0
        ), patch.object(pool, "spawn") as create, patch.dict(os.environ, {}, clear=True), patch(
            "builtins.print"
        ) as diagnostic:
            self.assertEqual(pool.main(["true"]), 75)
            create.assert_not_called()
            event = pool.json.loads((Path(d) / "peaks.jsonl").read_text())
            self.assertEqual((event["event"], event["exit"]), ("deferred", 75))
            self.assertIn("deferred before launch", diagnostic.call_args.args[0])
            self.assertFalse(list((Path(d) / "queue").iterdir()))


if __name__ == "__main__":
    unittest.main()
