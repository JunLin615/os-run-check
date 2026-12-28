"""Single-controller placement model with monotonic leases and fake destinations."""

from dataclasses import KW_ONLY, dataclass, replace
import math
from threading import Lock
import time

from job_spec import JobSpec
from worker import Capabilities, negotiate, validate_id


def _quantity(n, minimum=0):
    if type(n) is not int or not minimum <= n < 2**63:
        raise ValueError("invalid count or capacity")


def _duration(n, *, positive=False):
    if type(n) not in (int, float) or not 0 <= n < 2**63 or (positive and n == 0):
        raise ValueError("invalid time or speed")


@dataclass(frozen=True)
class Heartbeat:
    caps: Capabilities
    generation: int
    cpus: int
    memory_gib: int
    slots: int
    _: KW_ONLY
    used_cpus: int = 0
    used_memory_gib: int = 0
    running: int = 0
    draining: bool = False
    exclusive: bool = False
    node_class: str = "default"
    speed: float | None = None
    queue_s: float | None = None
    cached: tuple[str, ...] = ()

    def __post_init__(self):
        if not isinstance(self.caps, Capabilities) or not isinstance(self.cached, tuple):
            raise ValueError("invalid heartbeat")
        for count in (self.generation, self.cpus, self.memory_gib, self.slots,
                      self.used_cpus, self.used_memory_gib, self.running):
            _quantity(count)
        if type(self.draining) is not bool or type(self.exclusive) is not bool:
            raise ValueError("invalid worker status")
        for label in (self.node_class, *self.cached):
            validate_id(label)
        if self.speed is not None:
            _duration(self.speed, positive=True)
        if self.queue_s is not None:
            _duration(self.queue_s)

    @property
    def worker_id(self):
        return self.caps.worker_id

    @property
    def available_slots(self):
        return 0 if self.exclusive else max(0, self.slots - self.running)


@dataclass(frozen=True)
class Requirements:
    job_id: str
    attempt_id: str
    cpus: int
    memory_gib: int
    runtime: str = "linux"
    workspace: str = "checkout"
    exclusive: bool = False
    node_class: str | None = None
    estimate_s: float | None = None
    locality: str | None = None

    @classmethod
    def from_job(cls, spec: JobSpec, *, cpus=None, memory_gib=None, **compatibility):
        """Bind an explicit candidate to the parsed request and its stable IDs."""
        cpus = spec.cpu_preferred if cpus is None else cpus
        memory_gib = spec.memory_gib if memory_gib is None else memory_gib
        _quantity(cpus, 1)
        _quantity(memory_gib, 1)
        if not spec.cpu_min <= cpus <= spec.cpu_max:
            raise ValueError("candidate outside CPU range")
        if not spec.memory_min_gib <= memory_gib <= spec.memory_gib:
            raise ValueError("candidate outside memory range")
        estimate = spec.estimate_s if (cpus, memory_gib) == (spec.cpu_preferred, spec.memory_gib) else None
        return cls(spec.job_id, spec.attempt_id, cpus, memory_gib, estimate_s=estimate, **compatibility)

    def __post_init__(self):
        for label in (self.job_id, self.attempt_id, self.runtime, self.workspace):
            validate_id(label)
        for label in (self.node_class, self.locality):
            if label is not None:
                validate_id(label)
        _quantity(self.cpus, 1)
        _quantity(self.memory_gib, 1)
        if type(self.exclusive) is not bool:
            raise ValueError("invalid exclusivity")
        if self.estimate_s is not None:
            _duration(self.estimate_s, positive=True)


def fit(node, job):
    """Hard requirements for one concrete grant on one node. None means feasible."""
    if node.draining:
        return "draining"
    try:
        negotiate(node.caps, runtime=job.runtime, workspace=job.workspace)
    except ValueError as exc:
        return str(exc)
    if job.node_class is not None and job.node_class != node.node_class:
        return "node class"
    if node.exclusive or job.exclusive and (node.running or node.used_cpus or node.used_memory_gib):
        return "exclusive"
    if not node.available_slots:
        return "slots"
    if node.used_cpus + job.cpus > node.cpus:
        return "cpu"
    if node.used_memory_gib + job.memory_gib > node.memory_gib:
        return "memory"
    return None


def _account(node, job, delta):
    return replace(
        node,
        used_cpus=node.used_cpus + delta * job.cpus,
        used_memory_gib=node.used_memory_gib + delta * job.memory_gib,
        running=node.running + delta,
        exclusive=delta > 0 and (node.exclusive or job.exclusive),
    )


@dataclass(frozen=True)
class Offer:
    serial: int
    worker_id: str
    generation: int
    job: Requirements
    expires: float


@dataclass(frozen=True)
class Decision:
    offer: Offer | None
    reason: str
    rejected: dict[str, str]
    estimates_s: dict[str, float | None]


class Destination:
    """In-memory destination. All mutations run under its inventory's lock."""

    def __init__(self, current):
        self.current = current

    def _commit(self, offer):
        reason = fit(self.current, offer.job)
        if reason is None:
            self._apply(offer, 1)
        return reason

    def _apply(self, offer, delta):
        updated = _account(self.current, offer.job, delta)
        self.current = replace(updated, generation=updated.generation + 1)


class Inventory:
    """Offers count until expiry or handoff. Accepted work counts in heartbeats."""

    def __init__(self, *, clock=time.monotonic, stale_s=30, offer_s=5):
        _duration(stale_s, positive=True)
        _duration(offer_s, positive=True)
        self._clock, self._stale, self._ttl = clock, stale_s, offer_s
        self._lock = Lock()
        self._nodes = {}
        self._generations = {}
        self._drain = set()
        self._pending = {}
        self._active = {}
        self._serial = 0

    def heartbeat(self, node):
        with self._lock:
            if node.generation <= self._generations.get(node.worker_id, -1) or not self._covers(node):
                return False
            self._record(node, self._clock())
            return True

    def _covers(self, node):
        # A restart or lost heartbeat cannot silently release an accepted job.
        jobs = [o.job for o, _ in self._active.values() if o.worker_id == node.worker_id]
        return (
            node.running >= len(jobs)
            and node.used_cpus >= sum(job.cpus for job in jobs)
            and node.used_memory_gib >= sum(job.memory_gib for job in jobs)
            and (node.exclusive or not any(job.exclusive for job in jobs))
        )

    def _record(self, node, now):
        self._nodes[node.worker_id] = (node, now)
        self._generations[node.worker_id] = node.generation

    def drain(self, worker_id):
        with self._lock:
            if worker_id not in self._nodes:
                raise ValueError("unknown worker")
            self._drain.add(worker_id)
            for job_id, offer in list(self._pending.items()):
                if offer.worker_id == worker_id:
                    del self._pending[job_id]

    def remove(self, worker_id):
        with self._lock:
            if worker_id not in self._drain or self._nodes[worker_id][0].running or any(
                offer.worker_id == worker_id for offer, _ in self._active.values()
            ):
                raise ValueError("drain worker and confirm cleanup first")
            del self._nodes[worker_id]
            self._drain.remove(worker_id)

    def _unavailable(self, worker_id, now):
        if worker_id in self._drain:
            return "draining"
        if now - self._nodes[worker_id][1] >= self._stale:
            return "stale"
        return None

    def _matches(self, name, node):
        old = self._nodes[name][0]
        return node.worker_id == name and (
            node == old or (node.generation > old.generation and self._covers(node))
        )

    def offer(self, job):
        with self._lock:
            now = self._clock()
            self._pending = {k: v for k, v in self._pending.items() if v.expires > now}
            if job.job_id in self._pending or job.job_id in self._active:
                return Decision(None, "job already placed", {}, {})
            nodes = {name: node for name, (node, _) in self._nodes.items()}
            for held in self._pending.values():
                name = held.worker_id
                nodes[name] = _account(nodes[name], held.job, 1)
            rejected, estimates, choices = {}, {}, []
            for name, node in nodes.items():
                reason = self._unavailable(name, now) or fit(node, job)
                if reason:
                    rejected[name] = reason
                    continue
                delay = None
                if node.queue_s is not None and node.speed and job.estimate_s:
                    seconds = node.queue_s + job.estimate_s / node.speed
                    if math.isfinite(seconds):
                        delay = seconds
                estimates[name] = delay
                choices.append((delay is None, delay, job.locality not in node.cached, name))
            if not choices:
                return Decision(None, "no eligible worker", rejected, estimates)
            unknown, _, miss, name = min(choices)
            self._serial += 1
            offer = Offer(self._serial, name, nodes[name].generation, job, now + self._ttl)
            self._pending[job.job_id] = offer
            reason = "unknown duration" if unknown else "lowest estimated total"
            if not miss:
                reason += ", cached input"
            return Decision(offer, reason, rejected, estimates)

    def release(self, offer):
        """Withdraw an unaccepted offer. A delayed withdrawal cannot cancel a newer one."""
        with self._lock:
            if self._pending.get(offer.job.job_id) != offer:
                return False
            del self._pending[offer.job.job_id]
            return True

    def accept(self, offer, destination):
        """Simulate a local atomic recheck. Return a rejection reason or None."""
        with self._lock:
            job_id, name, now = offer.job.job_id, offer.worker_id, self._clock()
            if self._pending.get(job_id) != offer:
                return "not pending"
            del self._pending[job_id]
            if now >= offer.expires:
                return "expired"
            reason = self._unavailable(name, now)
            if reason:
                return reason
            node = destination.current
            if not self._matches(name, node):
                return "destination mismatch"
            reason = destination._commit(offer)
            if reason is None:
                self._active[job_id] = (offer, destination)
            if destination.current.generation > self._generations[name]:
                self._record(destination.current, now)
            return reason

    def finish(self, offer, destination):
        """Only after the worker has confirmed cleanup."""
        with self._lock:
            job_id = offer.job.job_id
            if self._active.get(job_id) != (offer, destination):
                return False
            if not self._matches(offer.worker_id, destination.current):
                return False
            destination._apply(offer, -1)
            self._record(destination.current, self._clock())
            del self._active[job_id]
            return True
