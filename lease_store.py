"""Durable launch permissions and reconciliation for trusted workers, protocol v1."""

from contextlib import closing, contextmanager
from dataclasses import dataclass
import math
import sqlite3
import time
from typing import Protocol

from worker import WorkerResult, validate_id


TERMINAL = {"completed", "cancelled", "deferred", "failed"}


@dataclass(frozen=True)
class Key:
    job_id: str
    attempt_id: str
    worker_id: str

    def __post_init__(self):
        for value in (self.job_id, self.attempt_id, self.worker_id):
            validate_id(value)


@dataclass(frozen=True)
class Record:
    key: Key
    state: str
    expires_at: float | None
    cancel_requested: bool
    exit_code: int | None
    child_started: bool | None
    cpu_us: int | None

    def as_result(self):
        # A launch permit can outlive its caller before the payload even starts.
        state = "unknown" if self.state == "running" and not self.child_started else self.state
        return WorkerResult(
            self.key.job_id, self.key.attempt_id, state, self.exit_code, self.child_started
        )


@dataclass(frozen=True)
class Accounting:
    reservations: tuple[Key, ...]
    terminal_count: int
    cpu_us: int
    missing_counters: int


class StaleAttempt(ValueError):
    """A previous attempt or a different worker tried to update the job."""


class LeaseStore:
    """One local SQLite file per authority. Transactions never span worker I/O."""

    def __init__(self, path, *, clock=time.time, lease_s=30):
        if not math.isfinite(lease_s) or lease_s <= 0:
            raise ValueError("invalid lease")
        self.path = path
        self.clock = clock
        self.lease_s = lease_s
        with closing(sqlite3.connect(path)) as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS attempts (
                    seq INTEGER PRIMARY KEY,
                    job_id TEXT NOT NULL, attempt_id TEXT NOT NULL, worker_id TEXT NOT NULL,
                    state TEXT NOT NULL, expires_at REAL,
                    cancel_requested INTEGER NOT NULL DEFAULT 0,
                    exit_code INTEGER, child_started INTEGER, cpu_us INTEGER,
                    UNIQUE(job_id, attempt_id)
                );
                CREATE INDEX IF NOT EXISTS latest ON attempts(job_id, seq);
                CREATE INDEX IF NOT EXISTS deadline ON attempts(expires_at)
                    WHERE expires_at IS NOT NULL;
            """)

    @contextmanager
    def _transaction(self):
        with closing(sqlite3.connect(self.path, isolation_level=None)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA synchronous=FULL")
            db.execute("BEGIN IMMEDIATE")
            now = self.clock()
            if not math.isfinite(now + self.lease_s):
                raise ValueError("invalid lease clock")
            # Only claim_start issues permission to launch. An accepted offer
            # without that permission can still be revoked without a worker RPC.
            db.execute("""
                UPDATE attempts SET state='deferred', expires_at=NULL,
                    child_started=0, exit_code=75, cpu_us=0
                WHERE expires_at <= ? AND state IN ('submitted', 'accepted')
            """, (now,))
            db.execute("""
                UPDATE attempts SET state='unknown', expires_at=NULL
                WHERE expires_at <= ? AND state='running'
            """, (now,))
            yield db, now + self.lease_s

    @staticmethod
    def _latest(db, job_id, key=None):
        row = db.execute(
            "SELECT * FROM attempts WHERE job_id=? ORDER BY seq DESC LIMIT 1", (job_id,)
        ).fetchone()
        if row is None:
            raise KeyError("no such job")
        current = Key(row["job_id"], row["attempt_id"], row["worker_id"])
        if key is not None and key != current:
            raise StaleAttempt("attempt no longer owns this job")
        started = row["child_started"]
        return Record(
            current, row["state"], row["expires_at"], bool(row["cancel_requested"]),
            row["exit_code"], None if started is None else bool(started), row["cpu_us"],
        )

    def get(self, job_id):
        with self._transaction() as (db, _):
            return self._latest(db, job_id)

    def _insert(self, db, key, deadline):
        try:
            db.execute("""
                INSERT INTO attempts(job_id, attempt_id, worker_id, state, expires_at)
                VALUES (?, ?, ?, 'submitted', ?)
            """, (key.job_id, key.attempt_id, key.worker_id, deadline))
        except sqlite3.IntegrityError as exc:
            raise ValueError("attempt ID already used for this job") from exc
        return self._latest(db, key.job_id)

    def submit(self, key):
        """Return the current owner for a duplicate job, even under a new attempt ID."""
        with self._transaction() as (db, deadline):
            try:
                return self._latest(db, key.job_id)
            except KeyError:
                return self._insert(db, key, deadline)

    def retry(self, key, new_key, *, safe_retry=False):
        if safe_retry is not True or new_key.job_id != key.job_id:
            raise ValueError("retry requires explicit authorization for the same job")
        with self._transaction() as (db, deadline):
            old = self._latest(db, key.job_id, key)
            if old.state not in ("deferred", "cancelled"):
                raise ValueError("retry requires a confirmed deferral or cancellation")
            return self._insert(db, new_key, deadline)

    def _move(self, key, allowed, state, *, observed=False):
        with self._transaction() as (db, deadline):
            old = self._latest(db, key.job_id, key)
            if old.state not in allowed:
                return old
            expires = None if state == "unknown" else deadline
            db.execute("""
                UPDATE attempts SET state=?, expires_at=?, child_started=coalesce(?, child_started)
                WHERE job_id=? AND attempt_id=?
            """, (state, expires, True if observed else None, key.job_id, key.attempt_id))
            return self._latest(db, key.job_id)

    def accept(self, key):
        return self._move(key, ("submitted",), "accepted")

    def claim_start(self, key):
        """Only the caller that gets True may start the child, exactly once."""
        with self._transaction() as (db, deadline):
            if self._latest(db, key.job_id, key).state != "accepted":
                return False
            db.execute("""
                UPDATE attempts SET state='running', expires_at=?
                WHERE job_id=? AND attempt_id=?
            """, (deadline, key.job_id, key.attempt_id))
            return True

    def renew(self, key):
        return self._move(key, ("running",), "running")

    def unreachable(self, key):
        return self._move(key, ("running",), "unknown")

    def reconcile_running(self, key):
        """Only after the destination confirms the matching attempt is still live."""
        return self._move(key, ("unknown", "running"), "running", observed=True)

    def cancel(self, key):
        with self._transaction() as (db, _):
            old = self._latest(db, key.job_id, key)
            if old.state in TERMINAL:
                return old
            if old.state in ("submitted", "accepted"):
                db.execute("""
                    UPDATE attempts SET cancel_requested=1, state='cancelled', expires_at=NULL,
                        child_started=0, cpu_us=0 WHERE job_id=? AND attempt_id=?
                """, (key.job_id, key.attempt_id))
            else:
                db.execute("""
                    UPDATE attempts SET cancel_requested=1 WHERE job_id=? AND attempt_id=?
                """, (key.job_id, key.attempt_id))
            return self._latest(db, key.job_id)

    def finish(self, key, state, *, exit_code, child_started, cleaned, cpu_us=None):
        """Commit an authenticated worker result only after verified scope cleanup."""
        if cleaned is not True:
            return self.unreachable(key)
        WorkerResult(key.job_id, key.attempt_id, state, exit_code, child_started)
        if state not in TERMINAL or (
            cpu_us is not None and (type(cpu_us) is not int or not 0 <= cpu_us < 2**63)
        ):
            raise ValueError("inconsistent terminal result")
        with self._transaction() as (db, _):
            old = self._latest(db, key.job_id, key)
            if old.state in TERMINAL:
                if (state, exit_code, child_started, cpu_us) != (
                    old.state, old.exit_code, old.child_started, old.cpu_us
                ):
                    raise ValueError("conflicting terminal result")
                return old
            if old.state not in ("running", "unknown"):
                raise ValueError("attempt never held launch permission")
            if old.child_started and not child_started:
                raise ValueError("worker already confirmed a running child")
            db.execute("""
                UPDATE attempts SET state=?, expires_at=NULL, exit_code=?, child_started=?, cpu_us=?
                WHERE job_id=? AND attempt_id=?
            """, (state, exit_code, child_started, cpu_us, key.job_id, key.attempt_id))
            return self._latest(db, key.job_id)

    def accounting(self, worker_id=None):
        """Count each durable attempt once. Missing final CPU counters remain missing."""
        with self._transaction() as (db, _):
            rows = db.execute("""
                SELECT * FROM attempts WHERE ? IS NULL OR worker_id=? ORDER BY seq
            """, (worker_id, worker_id))
            reserved = []
            count = cpu = missing = 0
            for row in rows:
                if row["state"] in TERMINAL:
                    count += 1
                    cpu += row["cpu_us"] or 0
                    missing += row["cpu_us"] is None
                else:
                    reserved.append(Key(row["job_id"], row["attempt_id"], row["worker_id"]))
            return Accounting(tuple(reserved), count, cpu, missing)


@dataclass(frozen=True)
class Observation:
    state: str
    cleaned: bool = False
    exit_code: int | None = None
    child_started: bool | None = None
    cpu_us: int | None = None


class Destination(Protocol):
    """All calls target a specific attempt on an authenticated worker."""

    def start(self, key: Key) -> None: ...
    def stop(self, key: Key) -> None: ...
    def observe(self, key: Key) -> Observation: ...


class Supervisor:
    """Drive one foreground attempt. Recovery probes never resubmit a launch."""

    def __init__(self, store: LeaseStore, key: Key, worker: Destination):
        self.store, self.key, self.worker = store, key, worker

    def start(self):
        current = self.store.submit(self.key)
        if current.key != self.key:
            return current
        self.store.accept(self.key)
        if self.store.claim_start(self.key):
            try:
                self.worker.start(self.key)
            except OSError:
                return self.store.unreachable(self.key)
        return self.store.get(self.key.job_id)

    def cancel(self):
        self.store.cancel(self.key)
        return self.reconcile()

    def reconcile(self):
        current = self.store.get(self.key.job_id)
        if current.key != self.key or current.state not in ("running", "unknown"):
            return current
        try:
            if current.cancel_requested:
                self.worker.stop(self.key)
            report = self.worker.observe(self.key)
        except OSError:
            return self.store.unreachable(self.key)
        if report.state == "running":
            return self.store.reconcile_running(self.key)
        if report.state == "unknown":
            return self.store.unreachable(self.key)
        return self.store.finish(
            self.key, report.state, cleaned=report.cleaned, exit_code=report.exit_code,
            child_started=report.child_started, cpu_us=report.cpu_us,
        )
