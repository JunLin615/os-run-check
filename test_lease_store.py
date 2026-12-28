"""Offline recovery tests using a fake worker, clock and private temporary SQLite file."""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
import unittest

from lease_store import Accounting, Key, LeaseStore, Observation, StaleAttempt, Supervisor


class FakeWorker:
    def __init__(self):
        self.scopes = set()
        self.results = {}
        self.starts = 0
        self.online = True
        self.drop_cancel_ack = False
        self.drop_start_ack = False

    def start(self, key):
        self.starts += 1
        self.scopes.add(key)
        if self.drop_start_ack:
            raise ConnectionError

    def stop(self, key):
        if not self.online:
            raise ConnectionError
        if key in self.scopes:
            self.scopes.remove(key)
            self.results[key] = Observation("cancelled", True, None, True, 25)
        if self.drop_cancel_ack:
            self.drop_cancel_ack = False
            raise ConnectionError

    def observe(self, key):
        if not self.online:
            raise ConnectionError
        if key in self.scopes:
            return Observation("running")
        return self.results.get(key, Observation("unknown"))

    def finish(self, key):
        self.scopes.remove(key)
        self.results[key] = Observation("completed", True, 75, True, 50)


class RecoveryTests(unittest.TestCase):
    key = Key("job", "one", "alpha")
    other = Key("job", "two", "beta")

    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.file = Path(tmp.name) / "attempts.db"
        self.now = 100
        self.worker = FakeWorker()
        self.restart()

    def restart(self):
        self.store = LeaseStore(self.file, clock=lambda: self.now, lease_s=10)
        self.supervisor = Supervisor(self.store, self.key, self.worker)

    def test_restart_before_and_after_acceptance(self):
        self.store.submit(self.key)
        self.now += 2
        self.restart()
        self.assertEqual(self.store.submit(self.other).key, self.key)
        self.assertEqual(self.store.get("job").expires_at, 110)
        self.store.accept(self.key)
        self.restart()
        self.assertEqual(self.store.get("job").expires_at, 112)
        self.assertEqual(self.supervisor.start().state, "running")
        self.restart()
        self.assertEqual(self.supervisor.start().state, "running")
        self.assertEqual(self.worker.starts, 1)
        self.worker.finish(self.key)
        self.assertEqual(self.supervisor.reconcile().exit_code, 75)
        self.assertEqual(self.store.accounting(), Accounting((), 1, 50, 0))

    def test_only_one_simultaneous_caller_gets_permission(self):
        barrier = Barrier(2)

        def claim(_):
            db = LeaseStore(self.file, clock=lambda: self.now)
            barrier.wait(timeout=5)
            db.submit(self.key)
            db.accept(self.key)
            return db.claim_start(self.key)

        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertCountEqual(pool.map(claim, (1, 2)), [True, False])
        self.assertEqual(self.store.accounting().reservations, (self.key,))

    def test_expired_offers_never_launch_and_require_explicit_retry(self):
        other_job = Key("job2", "one", "beta")
        self.store.submit(other_job)
        self.store.submit(self.key)
        self.store.accept(self.key)
        self.now += 10
        self.assertFalse(self.store.claim_start(self.key))
        self.assertEqual(self.store.get("job2").state, "deferred")
        self.assertEqual(self.store.get("job").child_started, False)
        self.assertEqual(self.store.accounting(), Accounting((), 2, 0, 0))
        self.assertRaises(ValueError, self.store.retry, self.key, self.other)
        self.assertRaises(ValueError, self.store.retry, self.key, self.key, safe_retry=True)
        self.store.retry(self.key, self.other, safe_retry=True)
        self.assertRaises(StaleAttempt, self.store.claim_start, self.key)
        self.assertEqual(self.store.accounting("beta").reservations, (self.other,))

    def test_renew_loss_and_delayed_reconnect(self):
        self.supervisor.start()
        self.assertEqual(self.store.get("job").as_result().state, "unknown")
        self.assertEqual(self.supervisor.reconcile().as_result().state, "running")
        with self.assertRaises(ValueError):
            self.store.finish(self.key, "failed", exit_code=70, child_started=False, cleaned=True)
        self.now += 8
        self.assertEqual(self.store.renew(self.key).expires_at, 118)
        self.now += 8
        self.assertEqual(self.store.get("job").state, "running")
        self.worker.online = False
        self.now += 2
        self.restart()
        self.assertEqual(self.store.renew(self.key).state, "unknown")
        self.assertEqual(self.supervisor.reconcile().state, "unknown")
        self.assertRaises(ValueError, self.store.retry, self.key, self.other, safe_retry=True)
        self.assertEqual(self.store.accounting(), Accounting((self.key,), 0, 0, 0))
        self.worker.online = True
        self.assertEqual(self.supervisor.reconcile().state, "running")
        self.worker.finish(self.key)
        record = self.supervisor.reconcile()
        self.assertEqual(record.state, "completed")
        self.assertTrue(record.child_started)
        self.assertEqual(record.exit_code, 75)
        self.assertEqual(self.worker.starts, 1)
        self.assertFalse(self.worker.scopes)
        self.assertEqual(self.store.accounting(), Accounting((), 1, 50, 0))

    def test_lost_start_and_cancel_acknowledgements(self):
        self.worker.drop_start_ack = True
        self.assertEqual(self.supervisor.start().state, "unknown")
        self.restart()
        self.assertEqual(self.supervisor.start().state, "unknown")
        self.worker.online = False
        self.assertTrue(self.supervisor.cancel().cancel_requested)
        self.assertEqual(self.worker.scopes, {self.key})
        self.worker.online = True
        self.worker.drop_cancel_ack = True
        self.restart()
        self.assertEqual(self.supervisor.reconcile().state, "unknown")
        self.assertFalse(self.worker.scopes)
        self.assertEqual(self.store.accounting().reservations, (self.key,))
        self.restart()
        self.assertEqual(self.supervisor.reconcile().state, "cancelled")
        self.assertEqual(self.worker.starts, 1)
        self.assertEqual(self.store.accounting(), Accounting((), 1, 25, 0))

    def test_delayed_completion_cannot_replace_a_newer_attempt(self):
        self.supervisor.start()
        self.supervisor.cancel()
        self.store.retry(self.key, self.other, safe_retry=True)
        replacement = Supervisor(self.store, self.other, self.worker)
        replacement.start()
        self.worker.finish(self.other)
        result = replacement.reconcile()
        with self.assertRaises(StaleAttempt):
            self.store.finish(
                self.key, "completed", exit_code=0, child_started=True, cpu_us=11, cleaned=True
            )
        self.assertEqual(self.store.submit(self.key), result)
        self.assertEqual(self.store.accounting(), Accounting((), 2, 75, 0))
        self.assertEqual(self.store.accounting("alpha"), Accounting((), 1, 25, 0))
        self.assertEqual(self.store.accounting("beta"), Accounting((), 1, 50, 0))
        self.assertFalse(self.worker.scopes)

    def test_no_terminal_record_without_cleanup_and_no_double_billing(self):
        self.supervisor.start()
        result = dict(exit_code=0, child_started=True, cpu_us=31)
        held = self.store.finish(self.key, "completed", cleaned=False, **result)
        self.assertEqual(held.state, "unknown")
        self.assertEqual(self.store.accounting().reservations, (self.key,))
        self.worker.scopes.remove(self.key)
        final = self.store.finish(self.key, "completed", cleaned=True, **result)
        self.restart()
        self.assertEqual(self.store.finish(self.key, "completed", cleaned=True, **result), final)
        result["cpu_us"] = 32
        with self.assertRaises(ValueError):
            self.store.finish(self.key, "completed", cleaned=True, **result)
        self.assertRaises(ValueError, self.store.retry, self.key, self.other, safe_retry=True)
        self.assertEqual(self.store.accounting(), Accounting((), 1, 31, 0))

    def test_cancel_before_start_revokes_permission(self):
        self.store.submit(self.key)
        self.store.accept(self.key)
        self.assertFalse(self.supervisor.cancel().child_started)
        self.assertEqual(self.supervisor.start().state, "cancelled")
        self.assertFalse(self.worker.scopes)
        self.assertEqual(self.store.accounting(), Accounting((), 1, 0, 0))

    def test_wrong_worker_invalid_results_and_missing_counters(self):
        self.assertRaises(ValueError, Key, "../bad", "one", "alpha")
        self.supervisor.start()
        self.assertRaises(StaleAttempt, self.store.cancel, Key("job", "one", "beta"))
        with self.assertRaises(ValueError):
            self.store.finish(self.key, "deferred", exit_code=75, child_started=True, cleaned=True)
        self.worker.finish(self.key)
        self.store.finish(self.key, "completed", exit_code=75, child_started=True, cleaned=True)
        self.assertEqual(self.store.accounting(), Accounting((), 1, 0, 1))

    def test_rejected_worker_admission_does_not_hold_a_reservation(self):
        self.store.submit(self.key)
        self.store.accept(self.key)
        self.assertTrue(self.store.claim_start(self.key))
        failure = self.store.finish(
            self.key, "failed", exit_code=70, child_started=False, cleaned=True, cpu_us=0
        )
        self.assertEqual(failure.as_result().state, "failed")
        self.assertEqual(self.store.accounting(), Accounting((), 1, 0, 0))
