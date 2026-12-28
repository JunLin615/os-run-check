"""Fixed arrivals and scripted worker outcomes. No commands, services or sockets."""

from collections import Counter, deque
import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from job_spec import parse_job
from lease_store import Accounting, Key, LeaseStore, Observation, Supervisor
from placement import Destination, Heartbeat, Inventory, Requirements
from worker import Capabilities, FakeWorker, Submission, WorkerResult, foreground
import workspace


def cases(stagger):
    """One pair per family, identical inputs and order for either node count."""
    for i, (family, cpus, gib, duration) in enumerate((
        ("serial", 1, 2, 1), ("exact", 1, 4, 2),
        ("benchmark", 2, 4, 4), ("interrupt", 1, 2, 1),
    )):
        for j, team in enumerate(("alpha", "beta")):
            spec = parse_job(json.dumps(dict(
                version=1, team=team, family=family, job_id=f"{team}-{family}",
                attempt_id="one", memory_gib=gib, cpu_min=cpus, estimate_s=duration,
            )))
            yield (i * 2 + j) * stagger, spec


def snapshot():
    src = dict(version=1, revision="a" * 40, cwd=".", dependency="py-v1",
               files=[dict(path="sample", mode="100644", data="NDI=")])
    src["content_id"] = hashlib.sha256(
        json.dumps(src, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    return src


class FakeCluster(unittest.TestCase):
    def verify_payload(self, job, caps):
        code = 23 if job.family == "exact" else 0
        request = Submission(job.job_id, job.attempt_id, workspace="snapshot")
        response = WorkerResult(job.job_id, job.attempt_id, "completed", code, True)
        worker = FakeWorker(caps, response)
        src = snapshot()
        ids = dict(job_id=job.job_id, attempt_id=job.attempt_id, snapshot=src)
        with workspace.stage(src, dependency="py-v1") as cwd:
            result = foreground(["sample"], self.fail, backend="worker",
                                request=request, worker=worker)
            self.assertEqual(result, code)
            (cwd / "answer").write_bytes((cwd / "sample").read_bytes())
            bundle = workspace.collect_artifacts(cwd, ["answer"], **ids)
        self.assertFalse(cwd.exists())
        self.assertEqual(bundle["manifest"]["revision"], "a" * 40)
        self.assertEqual(workspace.validate_artifacts(bundle, ["answer"], **ids),
                         {"answer": b"42"})
        self.assertEqual(worker.history.count("running"), 1)

    def schedule(self, hosts, stagger):
        now = 0
        inventory = Inventory(clock=lambda: now)
        nodes = {}
        for name in ("east", "west")[:hosts]:
            caps = Capabilities(name, workspaces=("snapshot",))
            node = Destination(Heartbeat(caps, 1, 2, 4, 1))
            inventory.heartbeat(node.current)
            nodes[name] = node

        pending = deque(cases(stagger))
        active = []
        waits = []
        verified = Counter()
        finished = {}
        while active or pending:
            self.assertLess(now, 20, "a team was stranded")
            for end, offer, job in active[:]:
                if end == now:
                    node = nodes[offer.worker_id]
                    if job.family != "interrupt":
                        self.verify_payload(job, node.current.caps)
                        verified[job.team] += 1
                    # The interrupted slot is released at its scripted cleanup tick.
                    self.assertTrue(inventory.finish(offer, node))
                    active.remove((end, offer, job))
                    finished[job.team] = now
            while pending and pending[0][0] <= now:
                arrival, job = pending[0]
                self.assertEqual(job.memory_min_gib, job.memory_gib)
                req = Requirements.from_job(
                    job, workspace="snapshot", exclusive=job.family == "benchmark",
                )
                offer = inventory.offer(req).offer
                if not offer:
                    break
                node = nodes[offer.worker_id]
                self.assertIsNone(inventory.accept(offer, node))
                self.assertIsNone(inventory.offer(req).offer)
                active.append((now + job.estimate_s, offer, job))
                waits.append(now - arrival)
                pending.popleft()
            now += 1

        for name, node in nodes.items():
            h = node.current
            self.assertEqual((h.running, h.used_cpus, h.used_memory_gib), (0, 0, 0))
            inventory.drain(name)
            inventory.remove(name)
        self.assertEqual(verified, {"alpha": 3, "beta": 3})
        self.assertLessEqual(abs(finished["alpha"] - finished["beta"]), 1)
        return max(waits), max(finished.values())

    def test_matched_node_count_and_arrivals(self):
        # (maximum wait, slowest team including cancellation cleanup) in fake seconds.
        self.assertEqual(self.schedule(1, 0), (15, 16))
        self.assertEqual(self.schedule(2, 0), (7, 8))
        self.assertEqual(self.schedule(1, 1), (8, 16))
        self.assertEqual(self.schedule(2, 1), (2, 10))

    def test_lost_cancel_ack_retains_last_slot_across_supervisor_restart(self):
        class Script:
            starts = 0
            stopped = False

            def start(self, key):
                self.starts += 1

            def stop(self, key):
                if not self.stopped:
                    self.stopped = True
                    raise ConnectionError()

            def observe(self, key):
                if self.stopped:
                    return Observation("cancelled", True, None, True, 20)
                return Observation("running")

        inventory = Inventory(clock=lambda: 0)
        node = Destination(Heartbeat(Capabilities("east"), 1, 2, 4, 1))
        inventory.heartbeat(node.current)
        offer = inventory.offer(Requirements("alpha", "one", 1, 2)).offer
        self.assertIsNone(inventory.accept(offer, node))
        key = Key("alpha", "one", "east")
        worker = Script()
        other = Requirements("beta", "one", 1, 2)
        with TemporaryDirectory() as d:
            path = Path(d) / "ledger.sqlite"
            session = Supervisor(LeaseStore(path, clock=lambda: 0), key, worker)
            session.start()
            self.assertEqual(session.cancel().state, "unknown")
            store = LeaseStore(path, clock=lambda: 1)
            self.assertEqual(store.accounting().reservations, (key,))
            self.assertIsNone(inventory.offer(other).offer)
            resumed = Supervisor(store, key, worker)
            resumed.start()
            self.assertEqual(worker.starts, 1)
            self.assertEqual(resumed.reconcile().state, "cancelled")
            self.assertEqual(store.accounting(), Accounting((), 1, 20, 0))
            self.assertTrue(inventory.finish(offer, node))
            self.assertFalse(inventory.finish(offer, node))
            self.assertTrue(inventory.release(inventory.offer(other).offer))
