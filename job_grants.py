"""CPU admission, scope deadlines and the child process's parallelism budget."""

from dataclasses import dataclass
import re


@dataclass(frozen=True)
class ActiveScope:
    team: str
    light: bool
    cpus: int
    memory_bytes: int

    def __iter__(self):
        # Keep the existing lane and team views usable by older policies.
        yield self.team
        yield self.light


def available_cpus(cpu_percent, running):
    """Whole units of CPU time remaining at the current shared quota."""
    committed = sum(getattr(job, "cpus", 1) for job in running)
    return max(0, cpu_percent // 100 - committed)


def cpu_grant(spec, available, light):
    """Zero means wait. Legacy callers retain the 5.1 slot-based policy."""
    if spec is None:
        return 1
    wanted = min(spec.cpu_preferred, spec.cpu_max, 1 if light else available)
    grant = min(wanted, available)
    return grant if grant >= spec.cpu_min else 0


@dataclass(frozen=True)
class ScopeBudget:
    # Zero represents only a legacy regular job with no per-scope quota.
    cpus: int
    timeout_s: int

    def __post_init__(self):
        if type(self.cpus) is not int or not 0 <= self.cpus <= 65536:
            raise ValueError("invalid scope CPU grant")
        if type(self.timeout_s) is not int or not 1 <= self.timeout_s <= 86400:
            raise ValueError("invalid scope timeout")

    @property
    def runtime_s(self):
        # Allow up to 20 s for scope initialization and 10 s for GNU timeout.
        return self.timeout_s + 30

    @property
    def guard_s(self):
        # Outlive the scope's stop grace and a supervisor cleanup attempt.
        return self.runtime_s + 20

    def timeout_command(self, cmd):
        return ["/usr/bin/timeout", "--kill-after=10s", "--", f"{self.timeout_s}s", *cmd]

    def verify_cpu(self, scope):
        if self.cpus:
            quota, period = (scope / "cpu.max").read_text().split()
            if quota == "max" or int(period) <= 0 or int(quota) != self.cpus * int(period):
                raise RuntimeError("unexpected scope CPU quota")


_THREADS = (
    "OMP_NUM_THREADS",
    "OPENBLAS_NUM_THREADS",
    "MKL_NUM_THREADS",
    "BLIS_NUM_THREADS",
    "NUMEXPR_NUM_THREADS",
)
_WORKERS = (
    "RAYON_NUM_THREADS",
    "UV_CONCURRENT_BUILDS",
    "CMAKE_BUILD_PARALLEL_LEVEL",
    "PYTEST_XDIST_AUTO_NUM_WORKERS",
)
_JOBS = re.compile(r"(?:^|\s)(?:-?[a-zA-Z]*j\s*|--jobs(?:=|\s+))([0-9]+)(?=\s|$)")


def _clamp(value, cap):
    if value is None:
        return cap
    # Keep the outer OpenMP count for nested lists. Ambiguous settings can
    # safely fall back to one without interpreting arbitrary shell syntax.
    outer = value.split(",", 1)[0].strip()
    if not re.fullmatch("[0-9]{1,10}", outer):
        return 1
    return min(cap, max(1, int(outer)))


def child_environment(environ, cpus, mode):
    """Replace the old shell defaults after admission, never before it."""
    if mode not in ("serial", "workers", "threads") or cpus < 1:
        raise ValueError("invalid parallelism setting")
    env = dict(environ, OS_CHECK_GRANTED_CPUS=str(cpus))
    workers = cpus if mode == "workers" else 1
    threads = cpus if mode == "threads" else 1
    for name in _THREADS:
        env[name] = str(_clamp(env.get(name), threads))
    for name in _WORKERS:
        env[name] = str(_clamp(env.get(name), workers))
    # As in 5.1, replace inherited jobserver flags. Honor smaller -j counts.
    for value in _JOBS.findall(env.get("MAKEFLAGS", "")):
        workers = _clamp(value, workers)
    env["MAKEFLAGS"] = f"-j{workers}"
    return env
