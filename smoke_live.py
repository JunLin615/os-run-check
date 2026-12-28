"""Opt-in integration tests using real systemd user scopes on the current Linux host."""

from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import time
import unittest

from check_pool import GIB, ROOT, SLICE, UNIT

WRAPPER = Path(__file__).resolve().with_name("run-check")


def environment():
    return dict(
        os.environ,
        OS_CHECK_TEAM="smoke",
        OS_CHECK_CLASS="light",
        OS_CHECK_MEMORY_GIB="1",
        OS_CHECK_PRIORITY="standard",
    )


def events(unit):
    path = ROOT / "peaks.jsonl"
    if not path.exists():
        return []
    with path.open(encoding="utf8") as stream:
        return [json.loads(line) for line in stream if unit in line and line.endswith("\n")]


class LiveChecks(unittest.TestCase):
    def test_v1_worker_quota_and_exit(self):
        probe = """
import json, os, sys
from pathlib import Path
g = Path('/sys/fs/cgroup' + Path('/proc/self/cgroup').read_text().strip().split('::',1)[1])
print(json.dumps([g.name, (g / 'cpu.max').read_text().split(),
                  os.environ['OS_CHECK_GRANTED_CPUS'], os.environ['OPENBLAS_NUM_THREADS'],
                  os.environ['PYTEST_XDIST_AUTO_NUM_WORKERS']]))
sys.exit(75)
"""
        env = environment()
        env["OS_CHECK_JOB"] = json.dumps({
            "version": 1, "class": "normal", "mode": "workers",
            "cpu_min": 1, "cpu_preferred": 4, "timeout_s": 15, "queue_s": 15,
        })
        env["PYTEST_XDIST_AUTO_NUM_WORKERS"] = "2"
        result = subprocess.run(
            [WRAPPER, "python3", "-c", probe], env=env,
            text=True, capture_output=True, timeout=45,
        )
        self.assertEqual(result.returncode, 75, result.stderr)
        self.assertTrue(result.stdout, result.stderr)
        name, cpu, grant, threads, workers = json.loads(result.stdout)
        self.assertTrue(UNIT.fullmatch(name))
        self.assertIn(int(grant), range(1, 5))
        self.assertEqual(int(cpu[0]), int(grant) * int(cpu[1]))
        self.assertEqual((threads, int(workers)), ("1", min(2, int(grant))))
        row = events(name)[-1]
        self.assertEqual((row["event"], row["exit"]), ("finished", 75))
        self.assertEqual(row["granted_cpus"], int(grant))

    def test_actual_limits_io_and_exit(self):
        probe = """
import json, os, sys
from pathlib import Path
g = Path('/sys/fs/cgroup' + Path('/proc/self/cgroup').read_text().strip().split('::',1)[1])
def read(file):
    return (g / file).read_text().strip()
print(json.dumps([g.name, g.parent.name, int(read('memory.max')), int(read('memory.high')),
                  int(read('memory.swap.max')), int(read('pids.max')), read('cpu.max'),
                  sys.argv[1], sys.stdin.read(), os.getcwd()]))
sys.exit(23)
"""
        marker = "literal arg with spaces & $HOME"
        with TemporaryDirectory() as cwd:
            result = subprocess.run(
                [WRAPPER, "--", "python3", "-c", probe, marker],
                cwd=cwd,
                env=environment(),
                input="stdin reached the child",
                text=True,
                capture_output=True,
                timeout=30,
            )
            self.assertEqual(result.returncode, 23, result.stderr)
            name, parent, hard, high, swap, tasks, cpu, arg, stdin, child_cwd = json.loads(
                result.stdout
            )
            self.assertTrue(UNIT.fullmatch(name))
            self.assertEqual((parent, hard, high, swap, tasks), (SLICE, GIB, GIB * 3 // 4, 0, 96))
            quota, period = map(int, cpu.split())
            self.assertEqual(quota, period)
            self.assertEqual((arg, stdin, child_cwd), (marker, "stdin reached the child", cwd))
        logged = events(name)
        self.assertEqual([x["event"] for x in logged], ["started", "finished"])
        self.assertNotIn(marker, json.dumps(logged))
        self.assertTrue(logged[-1]["final_counters"])
        self.assertEqual(logged[-1]["exit"], 23)
        self.assertGreater(logged[-1]["peak_bytes"], 0)

    def test_competing_callers(self):
        # All six clients submit concurrently. How many can run at once is a
        # property of this host, so do not assert a particular start order.
        def submit(index):
            env = environment()
            env["OS_CHECK_TEAM"] = f"smoke{index%3}"
            env["OS_CHECK_CLASS"] = ("light", "normal", "heavy")[index % 3]
            probe = (
                "from pathlib import Path; import time; "
                "print(Path('/proc/self/cgroup').read_text().strip().split('/')[-1]); "
                "time.sleep(.15)"
            )
            result = subprocess.run(
                [WRAPPER, "python3", "-c", probe],
                env=env,
                text=True,
                capture_output=True,
                timeout=40,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            unit = result.stdout.strip()
            rows = events(unit)
            self.assertEqual([r["event"] for r in rows], ["started", "finished"])
            self.assertEqual(rows[0]["team"], env["OS_CHECK_TEAM"])
            self.assertEqual(rows[0]["workload"], env["OS_CHECK_CLASS"])
            self.assertEqual(rows[0]["limit_gib"], 1)
            self.assertTrue(rows[1]["final_counters"])
            self.assertEqual(rows[1]["exit"], 0)
            return unit

        with ThreadPoolExecutor(max_workers=6) as workers:
            self.assertEqual(len(set(workers.map(submit, range(6)))), 6)

    def test_orphan_cleanup(self):
        # Only terminate the wrapper created below. The child also exits on its own
        # after 30 s if this machine cannot run the transient guard service.
        with TemporaryDirectory() as directory:
            ready = Path(directory) / "ready"
            probe = """
from pathlib import Path
import time
scope=Path('/proc/self/cgroup').read_text().strip().split('/')[-1]
Path('ready').write_text(scope)
time.sleep(30)
"""
            proc = subprocess.Popen(
                [WRAPPER, "python3", "-c", probe],
                cwd=directory,
                env=environment(),
                stdin=subprocess.DEVNULL,
            )
            try:
                end = time.monotonic() + 20
                while not (ready.exists() and ready.stat().st_size):
                    self.assertIsNone(proc.poll(), "Probe failed before the child started")
                    self.assertLess(time.monotonic(), end, "Probe is still waiting for the pool")
                    time.sleep(0.1)
                name = ready.read_text()
                self.assertTrue(UNIT.fullmatch(name))
            finally:
                if proc.poll() is None:
                    proc.kill()
                proc.wait(timeout=5)
            deadline = time.monotonic() + 18
            while time.monotonic() < deadline:
                for row in events(name):
                    if row["event"] == "guard-result":
                        self.assertEqual(row["reason"], "orphan")
                        self.assertTrue(row["removed"])
                        return
                time.sleep(0.25)
            self.fail("Guard did not confirm removal of its test scope")


if __name__ == "__main__":
    unittest.main()
