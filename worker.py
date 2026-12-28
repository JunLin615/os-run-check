"""Versioned worker metadata and in-process foreground dispatch. No transport."""

from dataclasses import dataclass, field
import re
from typing import Protocol


PROTOCOL_VERSION = 1
REQUIRED_CONTROLLERS = ("cpu", "memory", "pids")
_ID = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")


def validate_id(value):
    if not isinstance(value, str) or not _ID.fullmatch(value):
        raise ValueError("invalid worker protocol identifier")


def _versions(values):
    if not isinstance(values, tuple) or any(type(n) is not int or n < 1 for n in values):
        raise ValueError("invalid worker versions")
    return set(values)


@dataclass(frozen=True)
class Capabilities:
    worker_id: str
    versions: tuple[int, ...] = field(default=(PROTOCOL_VERSION,), kw_only=True)
    controllers: tuple[str, ...] = field(default=REQUIRED_CONTROLLERS, kw_only=True)
    runtimes: tuple[str, ...] = field(default=("linux",), kw_only=True)
    workspaces: tuple[str, ...] = field(default=("checkout",), kw_only=True)

    def __post_init__(self):
        validate_id(self.worker_id)
        _versions(self.versions)
        for group in (self.controllers, self.runtimes, self.workspaces):
            if not isinstance(group, tuple):
                raise ValueError("expected a tuple of worker capabilities")
            for name in group:
                validate_id(name)


def negotiate(caps, *, versions=(PROTOCOL_VERSION,), runtime="linux", workspace="checkout"):
    """Only select a mutually supported version this implementation understands."""
    common = _versions(versions) & _versions(caps.versions) & {PROTOCOL_VERSION}
    if not common:
        raise ValueError("unsupported worker version")
    if set(REQUIRED_CONTROLLERS).difference(caps.controllers):
        raise ValueError("missing worker controllers")
    if runtime not in caps.runtimes:
        raise ValueError("incompatible runtime")
    if workspace not in caps.workspaces:
        raise ValueError("incompatible workspace")
    return max(common)


@dataclass(frozen=True)
class Submission:
    job_id: str
    attempt_id: str
    version: int = PROTOCOL_VERSION
    runtime: str = "linux"
    workspace: str = "checkout"

    def __post_init__(self):
        validate_id(self.job_id)
        validate_id(self.attempt_id)
        validate_id(self.runtime)
        validate_id(self.workspace)
        _versions((self.version,))

    def check(self, caps):
        negotiate(caps, versions=(self.version,), runtime=self.runtime, workspace=self.workspace)


@dataclass(frozen=True)
class WorkerResult:
    job_id: str
    attempt_id: str
    state: str
    exit_code: int | None = None
    child_started: bool | None = None
    version: int = field(default=PROTOCOL_VERSION, kw_only=True)

    def __post_init__(self):
        validate_id(self.job_id)
        validate_id(self.attempt_id)
        if PROTOCOL_VERSION not in _versions((self.version,)):
            raise ValueError("unsupported result version")
        code, started = self.exit_code, self.child_started
        if code is not None and (type(code) is not int or not 0 <= code <= 255):
            raise ValueError("invalid worker exit code")
        if started is not None and type(started) is not bool:
            raise ValueError("invalid launch flag")
        valid = {
            "submitted": code is None and not started,
            "accepted": code is None and not started,
            "running": code is None and started is True,
            "completed": code is not None and started is True,
            "cancelled": started is not None,
            "deferred": code == 75 and started is False,
            "failed": bool(code) and started is False,
            "unknown": code is None,
        }
        if not isinstance(self.state, str) or not valid.get(self.state):
            raise ValueError("inconsistent worker state and result")

    def check(self, request):
        if (self.version, self.job_id, self.attempt_id) != (
            request.version, request.job_id, request.attempt_id
        ):
            raise ValueError("worker result does not match submission")


class Worker(Protocol):
    capabilities: Capabilities

    def submit(self, request: Submission, cmd: list[str]) -> WorkerResult: ...


class FakeWorker:
    """One scripted response. Observe transitions without retaining or executing argv."""

    def __init__(self, capabilities, response):
        self.capabilities = capabilities
        self.response = response
        self.history = []

    def submit(self, request, cmd):
        request.check(self.capabilities)
        result = self.response
        self.history.append("submitted")
        if result.state not in ("submitted", "deferred"):
            self.history.append("accepted")
        if result.child_started:
            self.history.append("running")
        if result.state != self.history[-1]:
            self.history.append(result.state)
        return result


def foreground(cmd, local, *, backend="local", worker: Worker | None = None, request=None):
    """Local calls never require a controller. No fallback after explicit dispatch."""
    if backend == "local":
        return local(cmd)
    if backend != "worker" or worker is None or request is None:
        raise ValueError("unsupported or unconfigured execution backend")
    request.check(worker.capabilities)
    result = worker.submit(request, cmd)
    result.check(request)
    if result.exit_code is None:
        raise RuntimeError("no confirmed foreground result")
    return result.exit_code
