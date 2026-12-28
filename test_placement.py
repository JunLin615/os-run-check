"""Synthetic heartbeats and in-process contention. No workers are contacted."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Barrier
import unittest

from job_spec import parse_job
from placement import Destination, Heartbeat, Inventory, Requirements, fit
from worker import Capabilities


class PlacementTests(unittest.TestCase):
    def setUp(self):
        self.now = 100
        self.inventory = Inventory(clock=lambda: self.now, stale_s=10, offer_s=2)
        self.small = Heartbeat(Capabilities("small"), 1, 4, 16, 2, speed=2, queue_s=5)
        self.large = Heartbeat(
            Capabilities("large"), 1, 16, 64, 8, speed=1, queue_s=0, node_class="highmem"
        )
        self.job = Requirements("alpha", "first", 1, 4, estimate_s=20)
        self.other = replace(self.job, job_id="beta")

    def test_latency_wide_job_and_indivisible_grant(self):
        self.inventory.heartbeat(self.large)
        self.inventory.heartbeat(self.small)
        serial = self.inventory.offer(self.job)
        self.assertEqual(serial.estimates_s, {"small": 15, "large": 20})
        self.assertEqual(serial.offer.worker_id, "small")
        wide = self.inventory.offer(replace(self.other, cpus=8))
        self.assertEqual(wide.offer.worker_id, "large")
        self.assertEqual(wide.rejected, {"small": "cpu"})
        self.inventory.release(serial.offer)
        self.inventory.release(wide.offer)
        # Aggregate 20 CPUs and 80 GiB never suffice for a single 17-CPU or 65-GiB job.
        for job, reason in ((replace(self.job, cpus=17), "cpu"),
                            (replace(self.job, memory_gib=65), "memory")):
            decision = self.inventory.offer(job)
            self.assertIsNone(decision.offer)
            self.assertEqual(decision.rejected, {"small": reason, "large": reason})

    def test_candidate_preserves_job_identity_and_exact_memory(self):
        spec = parse_job(
            '{"version":1,"job_id":"alpha","attempt_id":"first","cpu_min":2,'
            '"cpu_preferred":8,"memory_gib":6,"estimate_s":100}'
        )
        preferred = Requirements.from_job(spec)
        self.assertEqual(preferred, Requirements("alpha", "first", 8, 6, estimate_s=100))
        self.assertIsNone(Requirements.from_job(spec, cpus=2).estimate_s)
        self.assertRaises(ValueError, Requirements.from_job, spec, cpus=1)
        self.assertRaises(ValueError, Requirements.from_job, spec, memory_gib=5)

    def test_compatibility_and_unknown_estimates(self):
        self.assertEqual(fit(self.small, replace(self.job, node_class="highmem")), "node class")
        self.assertEqual(fit(self.small, replace(self.job, workspace="snapshot")),
                         "incompatible workspace")
        self.assertEqual(fit(self.small, replace(self.job, runtime="other")), "incompatible runtime")
        self.assertEqual(fit(replace(self.small, draining=True), self.job), "draining")
        self.inventory.heartbeat(replace(self.small, cached=("input1",), speed=None))
        self.inventory.heartbeat(replace(self.large, queue_s=None))
        decision = self.inventory.offer(replace(self.job, locality="input1"))
        self.assertEqual(decision.offer.worker_id, "small")
        self.assertEqual(decision.estimates_s, {"large": None, "small": None})
        self.assertIn("unknown", decision.reason)
        self.assertIn("cached", decision.reason)

    def test_simultaneous_last_slot_and_expired_offer(self):
        node = Destination(replace(self.small, slots=1))
        self.inventory.heartbeat(node.current)
        gate = Barrier(2)

        def compete(job):
            gate.wait(timeout=3)
            return self.inventory.offer(job)

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(compete, [self.job, self.other]))
        winner, = [d.offer for d in results if d.offer]
        self.assertEqual([d.rejected for d in results if not d.offer], [{"small": "slots"}])
        self.now += 2
        again = self.inventory.offer(winner.job).offer
        self.assertNotEqual(again.serial, winner.serial)
        self.assertFalse(self.inventory.release(winner))
        self.assertEqual(self.inventory.accept(winner, node), "not pending")
        self.now += 2
        self.assertEqual(self.inventory.accept(again, node), "expired")
        self.assertEqual(node.current.running, 0)

    def test_destination_rechecks_after_offer_and_updates_inventory(self):
        node = Destination(self.small)
        self.inventory.heartbeat(node.current)
        offer = self.inventory.offer(self.job).offer
        node.current = replace(node.current, generation=2, used_memory_gib=15, running=1)
        self.assertEqual(self.inventory.accept(offer, node), "memory")
        self.assertEqual(node.current.running, 1)
        self.assertEqual(self.inventory.offer(self.other).rejected, {"small": "memory"})
        self.assertFalse(self.inventory.release(offer))

    def test_acceptance_transfers_commitment_exactly_once(self):
        node = Destination(replace(self.small, cpus=2, memory_gib=8))
        self.inventory.heartbeat(node.current)
        first = self.inventory.offer(self.job).offer
        self.assertIsNone(self.inventory.accept(first, node))
        self.assertEqual(self.inventory.accept(first, node), "not pending")
        self.assertFalse(self.inventory.heartbeat(replace(self.small, generation=3)))
        self.assertFalse(self.inventory.release(first))
        self.now += 3  # Only unstarted offers expire.
        self.assertIsNone(self.inventory.offer(replace(self.job, attempt_id="next")).offer)
        second = self.inventory.offer(self.other).offer
        self.assertIsNone(self.inventory.accept(second, node))
        self.assertEqual(node.current.available_slots, 0)
        self.assertEqual((node.current.used_cpus, node.current.used_memory_gib), (2, 8))
        self.assertTrue(self.inventory.finish(second, node))
        self.assertFalse(self.inventory.finish(second, node))
        self.assertTrue(self.inventory.finish(first, node))
        self.assertEqual(node.current.available_slots, 2)
        self.assertEqual((node.current.used_cpus, node.current.used_memory_gib), (0, 0))

    def test_exclusive_benchmark_and_drain(self):
        node = Destination(self.small)
        self.inventory.heartbeat(node.current)
        ordinary = self.inventory.offer(self.job).offer
        bench = replace(self.other, exclusive=True)
        self.assertEqual(self.inventory.offer(bench).rejected, {"small": "exclusive"})
        self.inventory.release(ordinary)
        offer = self.inventory.offer(bench).offer
        self.assertEqual(self.inventory.offer(self.job).rejected, {"small": "exclusive"})
        self.assertIsNone(self.inventory.accept(offer, node))
        self.assertEqual(node.current.available_slots, 0)
        self.assertEqual(self.inventory.offer(self.job).rejected, {"small": "exclusive"})
        self.inventory.drain("small")
        self.assertRaises(ValueError, self.inventory.remove, "small")
        self.assertTrue(self.inventory.finish(offer, node))
        self.assertEqual(self.inventory.offer(self.job).rejected, {"small": "draining"})
        self.inventory.remove("small")
        self.assertFalse(self.inventory.heartbeat(node.current))

    def test_old_heartbeat_cannot_refresh_or_revive_pending_offer(self):
        self.inventory.heartbeat(self.small)
        self.now += 9
        offer = self.inventory.offer(self.job).offer
        self.assertFalse(self.inventory.heartbeat(self.small))
        self.now += 1
        self.assertEqual(self.inventory.accept(offer, Destination(self.small)), "stale")
        self.assertEqual(self.inventory.offer(self.job).rejected, {"small": "stale"})
        self.assertTrue(self.inventory.heartbeat(replace(self.small, generation=2)))
        offer = self.inventory.offer(self.job).offer
        self.inventory.drain("small")
        self.assertEqual(self.inventory.accept(offer, Destination(self.small)), "not pending")

    def test_bad_inputs(self):
        for invalid in (dict(speed=0), dict(queue_s=float("nan")), dict(used_cpus=-1),
                        dict(generation=True), dict(slots=2.5), dict(cached=("../input",))):
            self.assertRaises(ValueError, replace, self.small, **invalid)
        self.assertRaises(ValueError, replace, self.job, cpus=0)
        self.assertRaises(ValueError, replace, self.job, memory_gib=1.5)
        self.assertRaises(ValueError, Inventory, stale_s=float("inf"))


if __name__ == "__main__":
    unittest.main()
