"""Read Linux limits and derive a single, immutable admission and enforcement policy."""

from dataclasses import asdict, dataclass
import os
from pathlib import Path

from team_shares import parse_weights


GIB = 1 << 30
CGROUP = Path("/sys/fs/cgroup")
SYS_CPU = Path("/sys/devices/system/cpu")


@dataclass(frozen=True)
class Host:
    online_cpus: int
    allowed_cpus: int
    physical_cores: int | None
    memory_bytes: int
    ancestor_cpu_percent: int | None = None
    ancestor_memory_bytes: int | None = None
    ancestor_tasks: int | None = None


def _cpus(text):
    cpus = set()
    for field in text.strip().split(","):
        start, _, end = field.partition("-")
        cpus.update(range(int(start), int(end or start) + 1))
    return cpus


def _ancestors(group, root):
    # The user manager's ancestors constrain the slice. The caller's own
    # session/scope can have a different parent, so don't use /proc/self here.
    group.relative_to(root)
    for parent in group.parents:
        yield parent
        if parent == root:
            break


def _limit(path):
    try:
        value = path.read_text().strip()
    except FileNotFoundError:  # Root or controller not enabled at this level.
        return None
    if value.split()[0] == "max":
        return None
    if path.name == "cpu.max":
        quota, period = map(int, value.split())
        return quota * 100 // period
    return int(value)


def discover_host(group, memory_bytes, root=CGROUP, sys_cpu=SYS_CPU):
    online = _cpus((sys_cpu / "online").read_text())
    allowed = online & os.sched_getaffinity(0)
    ancestors = list(_ancestors(group, root))
    for parent in ancestors:
        cpuset = parent / "cpuset.cpus.effective"
        if cpuset.exists():
            allowed &= _cpus(cpuset.read_text())
            break
    try:
        cores = {
            (int((topology / "physical_package_id").read_text()),
             int((topology / "core_id").read_text()))
            for cpu in allowed
            for topology in [sys_cpu / f"cpu{cpu}" / "topology"]
        }
        physical = len(cores) if all(min(pair) >= 0 for pair in cores) else None
    except (OSError, ValueError):
        physical = None

    def bound(name):
        limits = (_limit(parent / name) for parent in ancestors)
        return min((value for value in limits if value is not None), default=None)

    return Host(len(online), len(allowed), physical, memory_bytes,
                bound("cpu.max"), bound("memory.max"), bound("pids.max"))


def available_room(group, available, root=CGROUP):
    """Include other users of finite ancestor budgets, including sibling slices."""
    tasks = None
    for parent in _ancestors(group, root):
        for name in ("memory", "pids"):
            limit = _limit(parent / (name + ".max"))
            if limit is None:
                continue
            remaining = max(0, limit - int((parent / (name + ".current")).read_text()))
            if name == "memory":
                available = min(remaining, available)
            else:
                tasks = remaining if tasks is None else min(tasks, remaining)
    return available, tasks


def memory_profile(total):
    reserve_gib = min(16, max(1, (total + 4 * GIB - 1) // (4 * GIB)))
    reserve = reserve_gib * GIB
    return reserve, min(20, max(0, (total - reserve) // GIB))


@dataclass(frozen=True)
class Policy:
    host: Host
    profile: str
    cpu_tiers: tuple[int, int, int]
    pool_bytes: int
    reserve_bytes: int
    headroom_bytes: int
    max_job_gib: int
    tasks: int
    regular_tasks: int
    light_tasks: int
    caps: tuple[int, int, int]
    constraints: tuple[str, ...]
    cpu_psi: tuple[int, int, int] = (10, 25, 55)
    memory_psi: tuple[float, int, int] = (0.4, 1, 2)
    team_weights: tuple[tuple[str, int], ...] = ()

    @property
    def cpu_percent(self):
        return self.cpu_tiers[-1]

    def job_tasks(self, light):
        return self.light_tasks if light else self.regular_tasks

    def describe(self):
        return dict(asdict(self), cpu_percent=self.cpu_percent,
                    fixed_reserve_bytes=self.reserve_bytes - self.headroom_bytes)

    def identity(self):
        # Availability and topology are observations, not tunable controls.
        data = self.describe()
        del data["host"], data["constraints"]
        if not self.team_weights:
            del data["team_weights"]  # Preserve the identity of unweighted pools.
        return data


def derive_policy(host, env):
    profile = env.get("OS_CHECK_PROFILE", "workstation")
    if profile not in ("workstation", "dedicated"):
        raise ValueError("OS_CHECK_PROFILE must be workstation or dedicated")
    desktop = profile == "workstation"
    constraints = []

    def cap(name, limits, minimum):
        maximum = min(v for v in limits.values() if v is not None)
        setting = "OS_CHECK_" + name
        raw = env.get(setting, str(maximum))
        if not raw.isascii() or not raw.isdecimal() or not minimum <= int(raw) <= maximum:
            raise ValueError(f"{setting} requires {minimum}..{maximum} on this host")
        result = int(raw)
        if result < maximum:
            constraints.append(setting)
        constraints.extend(k for k, v in limits.items() if v == result)
        return result

    cpu = cap("CPU_PERCENT", {
        "allowed_cpus": 100 * host.allowed_cpus,
        "ancestor_cpu": host.ancestor_cpu_percent,
        "workstation_cpu": 600 if desktop else None,
    }, 1)
    if desktop:
        tiers = (min(cpu, 150), min(cpu, 300), cpu)
    else:
        tiers = (max(1, cpu // 4), max(1, cpu // 2), cpu)
    effective = host.memory_bytes
    source = "host_memory"
    if host.ancestor_memory_bytes is not None and host.ancestor_memory_bytes <= effective:
        effective, source = host.ancestor_memory_bytes, "ancestor_memory"
    fixed, _ = memory_profile(effective)
    additional = env.get("OS_CHECK_HEADROOM_GIB", "0")
    if not additional.isascii() or not additional.isdecimal():
        raise ValueError("OS_CHECK_HEADROOM_GIB must be a nonnegative integer")
    headroom = int(additional) * GIB
    reserve = fixed + headroom
    if effective - reserve < 2 * GIB:
        raise ValueError("host needs at least 2 GiB after reserve and headroom")
    pool_gib = cap("POOL_GIB", {
        source: (effective - reserve) // GIB,
        "workstation_pool": 24 if desktop else None,
    }, 2)
    maximum = min(pool_gib, 20) if desktop else pool_gib
    # One slot per whole logical CPU-time unit on dedicated nodes. A
    # separate light lane can coexist with one regular job on small hosts.
    slots = max(2, cpu // 100)
    if desktop:
        caps = (1, 2, 2) if cpu < 300 else (3, 3, 4) if cpu < 600 else (4, 6, 7)
    else:
        caps = (slots - 1, slots - 1, slots)
    tasks = cap("TASKS", {
        "ancestor_tasks": host.ancestor_tasks,
        "workstation_tasks" if desktop else "lane_tasks": 576 if desktop else slots * 160,
    }, 16)
    return Policy(host, profile, tiers, pool_gib * GIB, reserve, headroom, maximum,
                  tasks, min(160, tasks // 2), min(96, tasks // 3), caps, tuple(constraints),
                  team_weights=parse_weights(env))
