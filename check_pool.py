"""Foreground jobs in a shared systemd user slice on Linux cgroup v2."""

from collections import Counter
from contextlib import contextmanager
try:
    import fcntl
except ImportError:  # Pure policy and replay are also usable off Linux.
    fcntl = None
import json
import os
from pathlib import Path
import random
import re
import subprocess as sp
import sys
import time
import uuid
from typing import NamedTuple

if __name__ == "__main__" and sys.flags.isolated:
    # -I excludes the script's directory. Only load helpers from this checkout.
    sys.path.insert(0, str(Path(__file__).resolve().parent))

import job_events
import wait_trace
from decisions import DECISION_VERSION, decision, metadata, request_fields
from job_events import scope_stats
from job_grants import ActiveScope, ScopeBudget, available_cpus, child_environment, cpu_grant
from job_spec import MAX_BYTES, MAX_REQUEST_GIB, JobSpec, parse_job
from policy import GIB, Host, available_room, derive_policy, discover_host, memory_profile
from team_shares import shares

ROOT = Path.home() / ".local" / "state" / "os-run-check"
SLICE = "osruncheck.slice"
# Offline callers start with the reference desktop. Real commands discover
# the host before evaluating a request, without probing Linux at import time.
POLICY = derive_policy(Host(16, 16, 8, 64 * GIB), {})
POOL = POLICY.pool_bytes
RESERVE = POLICY.reserve_bytes
MAX_JOB_GIB = POLICY.max_job_gib
WAIT = 480
LIGHT_WAIT = 240
FAST_PREFIX = "osrc_l_"
FAST_RESERVE = 2 * GIB
AGING = 45
CTL = ["/usr/bin/systemctl", "--user"]
TEAM = re.compile(r"[a-z0-9][a-z0-9_-]{0,23}")
UNIT = re.compile(r"osrc_(?P<lane>[lnh])_(?P<team>" + TEAM.pattern + r")_[0-9a-f]{32}\.scope")
HELP = """Usage: run-check [--] COMMAND [ARG ...]
       run-check --plan [--] COMMAND [ARG ...]
       run-check --status
       run-check --help

Run one foreground command in the per-user Linux validation pool.
--status prints a read-only JSON snapshot. No service is started.
--plan reports the current fit without submitting or reserving work.
OS_CHECK_DECISION_FILE  new file for the final JSON decision, separate from child streams
OS_CHECK_JOB         v1 JSON resource request (see docs/jobs.md)
OS_CHECK_CLASS       auto (default), light, normal or heavy
OS_CHECK_MEMORY_GIB  exact memory ceiling in GiB, 1 through max_job_gib
OS_CHECK_PROFILE     workstation (default) or dedicated
OS_CHECK_TEAM        short non-secret group name (default: default)
OS_CHECK_PRIORITY    standard (default) or joint
A scheduler deferral prints a diagnostic and returns 75 without running COMMAND.
"""


def set_policy(policy):
    global POLICY, POOL, RESERVE, MAX_JOB_GIB
    POLICY = policy
    POOL, RESERVE, MAX_JOB_GIB = policy.pool_bytes, policy.reserve_bytes, policy.max_job_gib


def host_memory():
    wanted = {"MemTotal:", "MemAvailable:"}
    values = {
        k: int(v) * 1024
        for k, v, *_ in (line.split() for line in Path("/proc/meminfo").read_text().splitlines())
        if k in wanted
    }
    return values["MemTotal:"], values["MemAvailable:"]


def labels():
    team = os.environ.get("OS_CHECK_TEAM", "default")
    priority = os.environ.get("OS_CHECK_PRIORITY", "standard")
    if not TEAM.fullmatch(team):
        raise ValueError("OS_CHECK_TEAM must match " + TEAM.pattern)
    if priority not in ("standard", "joint"):
        raise ValueError("OS_CHECK_PRIORITY must be standard or joint")
    return team, priority


def tool_label(cmd):
    name = Path(cmd[0]).name
    if name.startswith("python"):
        name = "python"
    if name not in job_events.TOOLS:
        name = "other"
    return name


def log(**row):
    # Never persist argv, env, prompt text, user paths or command output.
    with (ROOT / "peaks.jsonl").open("a+b") as out:
        fcntl.flock(out, fcntl.LOCK_EX)
        job_events.append_locked(out, row)


def locked(file):
    try:
        fcntl.flock(file, fcntl.LOCK_NB | fcntl.LOCK_EX)
        return True
    except BlockingIOError:
        return False


def readnum(path):
    return int(path.read_text().strip())


def cpu_quota(path):
    quota, period = (path / "cpu.max").read_text().split()
    return round(100 * int(quota) / int(period)) if quota != "max" else None


def pool_path():
    base = sp.check_output(
        CTL + ["show", "-p", "ControlGroup", "--value"], text=True, timeout=5
    ).strip()
    if not base.startswith("/user.slice/"):
        raise RuntimeError("user cgroup unavailable")
    return Path("/sys/fs/cgroup" + base) / SLICE


def current_host():
    return discover_host(pool_path(), host_memory()[0])


def policy_matches(group):
    marker = ROOT / "policy.json"
    try:
        return marker.read_text() == policy_marker(group)
    except FileNotFoundError:
        # Permit migration of an unmarked 5.1 pool only with its old limits.
        return (POLICY.profile == "workstation" and not POLICY.headroom_bytes
                and not POLICY.team_weights
                and POOL == 24 * GIB and POLICY.tasks == 576 and POLICY.cpu_percent == 600)


def policy_marker(group):
    return json.dumps(dict(inode=group.stat().st_ino, policy=POLICY.identity()), sort_keys=True)


def controls_match(group, cpu):
    return (
        cpu in POLICY.cpu_tiers
        and readnum(group / "memory.max") == POOL
        and readnum(group / "memory.swap.max") == 0
        and readnum(group / "cpu.weight") == 10
        and readnum(group / "pids.max") == POLICY.tasks
    )


def configure():
    group = pool_path()
    creating = not group.exists()
    if not creating and not policy_matches(group):
        raise RuntimeError("conflicting pool policy; drain and stop the idle slice before switching")
    if creating:
        sp.run(
            CTL
            + [
                "set-property",
                "--runtime",
                SLICE,
                f"CPUQuota={POLICY.cpu_tiers[0]}%",
                "CPUWeight=10",
                f"MemoryMax={POOL}",
                "MemorySwapMax=0",
                f"TasksMax={POLICY.tasks}",
            ],
            check=True,
            timeout=8,
        )
        sp.run(CTL + ["start", SLICE], check=True, timeout=8)
    if not controls_match(group, cpu_quota(group)):
        raise RuntimeError("unexpected pool controls, refusing unbounded execution")
    # configure runs under admit.lock. Publish after verifying every control.
    if creating or not (ROOT / "policy.json").exists():
        tmp = ROOT / "policy.next"
        tmp.write_text(policy_marker(group))
        tmp.replace(ROOT / "policy.json")
    return group


def pressure(resource, kind):
    lines = Path("/proc/pressure", resource).read_text().splitlines()
    return float(next(l for l in lines if l.startswith(kind + " ")).split()[1].split("=")[1])


def ticks():
    cpu = list(map(int, Path("/proc/stat").read_text().splitlines()[0].split()[1:9]))
    return sum(cpu), cpu[3]


class CpuSample(NamedTuple):
    start_ns: int
    end_ns: int
    total: int
    idle: int
    delta_total: int
    delta_idle: int

    def fresh(self):
        return (
            180_000_000 <= self.end_ns - self.start_ns <= 1_000_000_000
            and 0 <= time.monotonic_ns() - self.end_ns <= 1_000_000_000
            and 0 < self.delta_total <= self.total
            and 0 <= self.delta_idle <= min(self.idle, self.delta_total)
            and self.idle <= self.total
        )


def cached_cpu_sample():
    try:
        data = (ROOT / "cpu-sample").read_text(encoding="ascii")
        sample = CpuSample(*map(int, data.split()))
        return sample if sample.fresh() else None
    except (FileNotFoundError, ValueError, TypeError):
        return None


def prepare_cpu_sample(deadline=None):
    """Cold callers can measure concurrently, always outside admit.lock."""
    if cached_cpu_sample() or (deadline is not None and time.monotonic() + 0.22 >= deadline):
        return None
    start = time.monotonic_ns()
    total, idle = ticks()
    time.sleep(0.22)
    end_total, end_idle = ticks()
    return CpuSample(
        start, time.monotonic_ns(), end_total, end_idle, end_total - total, end_idle - idle
    )


def publish_cpu_sample(sample):
    """Serialize writers under admit.lock. Never replace a newer measurement."""
    if sample is None or not sample.fresh():
        return
    latest = cached_cpu_sample()
    if latest is None or latest.end_ns < sample.end_ns:
        temp = ROOT / "cpu-sample.next"
        temp.write_text(" ".join(map(str, sample)), encoding="ascii")
        temp.replace(ROOT / "cpu-sample")


def idle_cpus():
    sample = cached_cpu_sample()
    if sample is None:
        return 0
    total, idle = ticks()
    if total < sample.total or idle < sample.idle:
        return 0
    return POLICY.host.allowed_cpus * sample.delta_idle / sample.delta_total


def cpu_target(idle, psi, pool_psi=0):
    # Throttled runnable workers also count toward system CPU pressure.
    # Do not ratchet the quota down when most cores are demonstrably idle
    # and the check slice itself is spending similar time stalled.
    low, mid, high = POLICY.cpu_tiers
    scale = high / 600
    feedback = min(8 * scale, 0.8 * POLICY.host.allowed_cpus)
    if idle >= feedback and psi >= POLICY.cpu_psi[0] and pool_psi >= psi * 0.6:
        return high
    # A dedicated host can budget all CPUs. Requiring 100% idle to enter
    # its highest tier would keep the worker permanently throttled.
    scale = min(scale, POLICY.host.allowed_cpus / 12)
    if idle < 2.5 * scale or psi >= POLICY.cpu_psi[1]:
        return low
    if idle < 6 * scale or psi >= POLICY.cpu_psi[0]:
        return mid
    return high


def tune(group):
    idle = idle_cpus()
    psi = pressure("cpu", "some")
    pool_psi = float((group / "cpu.pressure").read_text().splitlines()[0].split()[1].split("=")[1])
    target = cpu_target(idle, psi, pool_psi)
    if cpu_quota(group) != target:
        if not policy_matches(group):
            raise RuntimeError("pool policy changed during execution")
        sp.run(
            CTL + ["set-property", "--runtime", SLICE, "CPUQuota=%d%%" % target],
            timeout=6,
            check=True,
        )
        if cpu_quota(group) != target:
            raise RuntimeError("could not enforce pool CPU limit")
    return target, psi


def refresh_quota(group, cpu, psi):
    # Called with admit.lock held. Sample even when no one can enter, so
    # a low quota left by an earlier job cannot pin the queue indefinitely.
    if cpu < POLICY.cpu_percent and psi >= POLICY.cpu_psi[0]:
        stamp = ROOT / "quota-sample"
        if not stamp.exists() or time.time() - stamp.stat().st_mtime >= 8:
            stamp.touch()
            return tune(group)
    return cpu, psi


def budget(available, reservations, request, floor):
    # Allow for existing jobs growing to their hard limits. MemAvailable
    # includes reclaimable cache, so give credit only for anon + shmem.
    committed = sum(limit for limit, _ in reservations)
    growth = sum(max(0, limit - used) for limit, used in reservations)
    target = min(request, MAX_JOB_GIB) * GIB
    size = min(POOL - committed, available - RESERVE - growth, target) // GIB
    return int(size) if size >= floor else 0


def classify(cmd, choice=None):
    """Inspect simple argv only. Do not parse shell programs or log arguments."""
    if choice is None:
        choice = os.getenv("OS_CHECK_CLASS", "auto")
    if choice not in ("auto", "light", "normal", "heavy"):
        raise ValueError("OS_CHECK_CLASS must be auto, light, normal or heavy")
    if choice != "auto":
        return choice
    args = list(cmd)
    if Path(args[0]).name == "uv" and args[1:2] == ["run"]:
        args = args[2:]
        while args and args[0] in ("--no-sync", "--frozen", "--locked", "--offline", "--"):
            args.pop(0)
    if args and Path(args[0]).name.startswith("python") and args[1:2] == ["-m"]:
        args = args[2:]
    if not args:
        return "normal"
    tool = Path(args[0]).name
    if tool in {"ruff", "mypy", "py_compile", "true", "false"}:
        return "light"
    if tool in {"pytest", "unittest", "node"}:
        files = [v for v in args[1:] if not v.startswith("-")]
        if len(files) == 1:
            target = files[0].lower()
            if any(
                k in target for k in ("browser", "integration", "e2e", "benchmark", "playwright")
            ):
                return "heavy"
            if (
                "/unit/" in "/" + target
                or target.startswith("tests.unit.")
                or (tool == "pytest" and "::" in target)
                or (tool == "unittest" and ".test_" in target and ".Test" in files[0])
            ):
                return "light"
    if tool in {"playwright", "chromium"} or (
        tool in {"npx", "npm"}
        and any(a in ("playwright", "test:e2e", "test:browser") for a in args[1:])
    ):
        return "heavy"
    return "normal"


def demand(cmd):
    kind = classify(cmd)
    hint = os.getenv("OS_CHECK_MEMORY_GIB", os.getenv("OS_W2_MEMORY_GIB"))
    if hint is not None:
        if not hint.isdecimal() or not 1 <= int(hint) <= MAX_JOB_GIB:
            raise ValueError(f"OS_CHECK_MEMORY_GIB must be 1..{MAX_JOB_GIB} on this host")
        size = int(hint)
        if kind == "light" and size > 4:
            kind = "normal"
        return kind, size, size
    if kind == "light":
        return kind, 2, 2
    return kind, 20 if kind == "heavy" else 8, min(4, MAX_JOB_GIB)


def job_for(cmd):
    raw = os.getenv("OS_CHECK_JOB")
    if raw is None:
        return None
    return parse_job(raw, auto_class=classify(cmd, "auto"), max_job_gib=MAX_JOB_GIB, env=os.environ)


def job_cpu_limit(light):
    # Leave room for the scope supervisor, GNU timeout and the payload's parent.
    return min(POLICY.cpu_percent // 100, POLICY.job_tasks(light) - 3, 1 if light else 65536)


def validate_grant(spec):
    limit = job_cpu_limit(spec.kind == "light")
    if spec.cpu_min > limit:
        raise ValueError(f"cpu_min exceeds this worker's per-job limit of {limit}")


def unit_name(kind, team):
    return f"osrc_{kind[0]}_{team}_{uuid.uuid4().hex}.scope"


def unit_team(name):
    match = UNIT.fullmatch(name)
    return match["team"] if match else "default"


class Request(NamedTuple):
    path: Path
    stamp: int
    light: bool
    joint: bool
    wanted: int
    floor: int
    spec: JobSpec | None = None

    @property
    def team(self):
        return unit_team(self.path.name.split("-", 2)[-1])


def ticket_text(joint, wanted, floor, spec):
    if spec is None:
        return f"{int(joint)} {wanted} {floor}\n"
    return json.dumps(spec.to_dict(), separators=(",", ":")) + "\n"


@contextmanager
def ticket(light, unit, joint=False, wanted=8, floor=4, spec=None):
    # Publish the ticket only after it is locked and its payload is complete.
    q = ROOT / "queue"
    q.mkdir(mode=0o700, exist_ok=True)
    path = q / ("%020d-%s-%s" % (time.monotonic_ns(), "L" if light else "R", unit))
    tmp = q / ("." + unit)
    with tmp.open("x") as entry:
        fcntl.flock(entry, fcntl.LOCK_EX)
        entry.write(ticket_text(joint, wanted, floor, spec))
        entry.flush()
        tmp.rename(path)
        try:
            yield path
        finally:
            path.unlink(missing_ok=True)


def requests(path, *, prune=True):
    waiting = []
    for p in path.parent.glob("[0-9]*-?-*.scope"):
        try:
            stamp, lane, unit = p.name.split("-", 2)
            if lane not in ("L", "R") or not stamp.isdecimal():
                continue
            with p.open("r", encoding="ascii") as f:
                if p != path and locked(f):
                    if prune:
                        p.unlink(missing_ok=True)
                    continue
                raw = f.read(MAX_BYTES + 1)
            if len(raw) > MAX_BYTES:
                continue
            raw = raw.strip()
            if not raw:
                # Ignore a live but incomplete ticket.
                continue
            if raw.startswith("{"):
                spec = parse_job(raw, max_job_gib=MAX_JOB_GIB)
                match = UNIT.fullmatch(unit)
                if (
                    not match
                    or match["team"] != spec.team
                    or match["lane"] != spec.kind[0]
                    or (lane == "L") != (spec.kind == "light")
                ):
                    continue
                waiting.append(
                    Request(
                        p, int(stamp), lane == "L", spec.priority == "joint",
                        spec.memory_gib, spec.memory_min_gib, spec,
                    )
                )
                continue
            joint, wanted, floor = map(int, raw.split())
            if 1 <= floor <= wanted <= max(20, MAX_JOB_GIB) and joint in (0, 1):
                waiting.append(Request(p, int(stamp), lane == "L", bool(joint), wanted, floor))
        except (FileNotFoundError, ValueError):
            continue
    return waiting


def rank(item, now):
    # All work reaches the same FIFO tier after 45s. Otherwise a joint
    # request gets 28 seconds' head start and a small check gets 10.
    aged = now - item.stamp >= AGING * 10**9
    credit = 0 if aged else 28 * item.joint + 10 * item.light
    return (not aged, item.stamp - credit * 10**9, item.stamp, item.path)


def ordered(waiting, now, running, turns):
    if len({w.team for w in waiting}) <= 1:
        return sorted(waiting, key=lambda w: rank(w, now))
    lanes = Counter((team, light) for team, light in running)
    light_busy = any(light for _, light in lanes)
    load = shares(running, POLICY) if POLICY.team_weights else {}

    def key(w):
        aged = now - w.stamp >= AGING * 10**9
        if aged and POLICY.team_weights:
            return (0, rank(w, now))
        light_first = w.light and not light_busy
        tier = 0 if aged else 1 if w.joint else 2
        return (tier, load.get(w.team, 0), not light_first, lanes[w.team, w.light],
                turns.get(w.team, 0), rank(w, now))

    return sorted(waiting, key=key)


def previous_turns():
    try:
        return json.loads((ROOT / "turns.json").read_text())
    except (FileNotFoundError, ValueError):
        return {}


def note_turn(team):
    turns = previous_turns()
    turns[team] = time.monotonic_ns()
    tmp = ROOT / "turns.next"
    tmp.write_text(json.dumps(turns))
    tmp.replace(ROOT / "turns.json")


def capacity(cpu, psi, mem_psi):
    # Regular ceiling, light ceiling, total. Shrinking affects admissions only.
    mild, busy, stop = POLICY.cpu_psi
    mem_mild, mem_busy, mem_stop = POLICY.memory_psi
    if psi >= stop or mem_psi >= mem_stop:
        return 0, 0, 0
    if cpu < POLICY.cpu_tiers[1] or psi >= busy or mem_psi >= mem_busy:
        if POLICY.profile == "workstation":
            return 1, 2, 2
        return tuple(max(1, n // 4) for n in POLICY.caps)
    if cpu < POLICY.cpu_percent or psi >= mild or mem_psi >= mem_mild:
        if POLICY.profile == "workstation":
            return tuple(min(a, b) for a, b in zip((3, 3, 4), POLICY.caps))
        return tuple(max(1, n // 2) for n in POLICY.caps)
    return POLICY.caps


def memory_mode(cpu, psi, host, pool, io, usage, current):
    """Use correlated pressure only as a hint, never subtract PSI percentages."""
    regular, fast, held, available, tasks = usage
    growth = sum(max(0, limit - used) for limit, used in held)
    room = available - RESERVE - growth
    if psi >= POLICY.cpu_psi[2] or room < 2 * GIB or current * 12 >= POOL * 11:
        return (0, 0, 0), "guard"
    if host < POLICY.memory_psi[1]:
        return capacity(cpu, psi, host), "normal"
    # Correlated-stall exceptions are calibrated for the workstation only.
    if POLICY.profile == "dedicated" or POLICY.cpu_percent < 600:
        return capacity(cpu, psi, host), "host"
    # High host PSI unrelated to this slice, concurrent IO stalls or little
    # physical slack: fall back to the regular pressure limits.
    if (
        pool < 0.7 * host
        or room < 6 * GIB
        or current * 6 > POOL * 5
        or io >= 5
        or cpu < POLICY.cpu_tiers[1]
        or psi >= POLICY.cpu_psi[1]
    ):
        return capacity(cpu, psi, host), "host"
    # Two long CPU jobs can stall in allocation even with a nearly idle
    # disk, ample physical memory and a fully available CPU budget. Admit
    # one small regular check alongside them, still reserving a light slot.
    if (
        2 <= host < 25
        and cpu == POLICY.cpu_percent
        and psi < 5
        and io < 2
        and current * 12 <= POOL * 7
        and room >= 10 * GIB
        and available >= 32 * GIB
    ):
        return (3, 1, max(regular, 3) + 1), "backfill"
    # Under very high correlated stalls only backfill a small CPU-capped check.
    if host >= 10:
        return (0, 1, regular + 1), "light-only"
    if host >= 2:
        return (2, 1, max(regular, 2) + 1), "limited"
    return (2, 2, 3), "limited"


def elastic(caps, mode, cpu, psi, host, pool, io, usage, current, waiting):
    regular, fast, held, available, tasks = usage
    room = available - RESERVE - sum(max(0, limit - used) for limit, used in held)
    if (
        mode != "normal"
        or POLICY.profile != "workstation" or POLICY.cpu_percent < 600
        or caps != POLICY.caps
        or cpu != POLICY.cpu_percent
        or host >= 0.2
        or pool >= 0.5
        or io >= 2
        or current * 3 > POOL * 2
        or room < 6 * GIB
        or tasks + POLICY.regular_tasks > POLICY.tasks
        or psi >= 8
    ):
        return caps, mode
    # Increase only the regular ceiling. Leave one combined slot for light work.
    # The selection pass still checks exact reservations and task/host limits.
    if not any(normal_ticket(w) for w in waiting):
        return caps, mode
    n = 6 if psi < 4 and current * 2 <= POOL and room >= 8 * GIB else 5
    return (n, caps[1], caps[2]), "elastic"


def normal_ticket(w):
    return not w.light and w.path.name.split("-", 2)[-1].startswith("osrc_n_")


def protected_bytes(w, now, regular, fast, queued_fast, total):
    """Protect the light lane, relaxing protection for an aged or very small first job."""
    if w.light:
        return 0
    keep = max(0, (2 if queued_fast and total >= 4 else 1) - fast)
    aged = now - w.stamp >= AGING * 10**9
    if keep and (regular or (not aged and MAX_JOB_GIB >= 6)):
        return (1 if aged else keep) * FAST_RESERVE
    return 0


def select(
    waiting,
    now,
    caps,
    regular,
    fast,
    reservations,
    free,
    tasks,
    running=(),
    turns=None,
    mode="normal",
    path=None,
    decision=None,
    cpu_percent=None,
):
    """Pick one feasible request. The caller holds admit.lock."""
    reg_cap, fast_cap, total = caps
    available = available_cpus(POLICY.cpu_percent if cpu_percent is None else cpu_percent, running)
    queued_fast = any(w.light for w in waiting)
    request = None
    if decision is not None:
        decision.update(cpu_available=available, granted_cpus=0)
        request = next((w for w in waiting if w.path == path), None)
        protection = (
            protected_bytes(request, now, regular, fast, queued_fast, total) if request else 0
        )
        decision.update(wait_trace.snapshot(
            request, caps, reservations, free, RESERVE, POOL, protection, tasks, POLICY.tasks
        ))
        if request:
            decision.update(reservation_gib=0, ceiling_gib=0)
            if request.spec and request.spec.expected_gib is not None:
                decision["expected_gib"] = request.spec.expected_gib
        if request and not total:
            low = mode == "guard" and decision["host_room_bytes"] < 2 * GIB
            decision["blocker"] = "host_headroom" if low else "pressure"
        elif request and regular + fast >= total:
            decision["blocker"] = "slots"

    def observe(w, reason):
        if w is request:
            decision["blocker"] = reason

    if not total:
        return None, 0, "pressure"
    if regular + fast >= total:
        return None, 0, "slots"
    reason = "slots"
    drain = False
    candidates = ordered(waiting, now, running, turns or {})
    if POLICY.team_weights and candidates and now - candidates[0].stamp >= AGING * 10**9:
        # No live completion bound is known. Let the oldest request drain
        # capacity even if younger tickets claim to finish in one second.
        candidates = candidates[:1]
    elif mode in ("limited", "backfill") and not fast:
        # The first small check uses dedicated space. A regular ticket
        # must not hold this slot while its supervisor is busy elsewhere.
        candidates.sort(key=lambda w: not (w.light and w.wanted <= 2))
    for w in candidates:
        if mode == "elastic" and regular >= POLICY.caps[0] and not w.light and not normal_ticket(w):
            # Reserve the extra slots for normal jobs. Do not starve an aged heavy job.
            observe(w, "slots")
            if now - w.stamp >= AGING * 10**9:
                drain = True
            continue
        if mode == "light-only" and (not w.light or w.wanted > 2):
            reason = "pressure"
            observe(w, reason)
            continue
        if mode == "backfill" and (w.floor > 5 or w.wanted > 8):
            reason = "pressure"
            observe(w, reason)
            continue
        if mode == "limited" and w.floor > 4:
            reason = "pressure"
            observe(w, reason)
            continue
        if drain and (not w.light or w.wanted > 2):
            continue
        if fast >= fast_cap if w.light else regular >= reg_cap:
            observe(w, "slots")
            continue
        aged = now - w.stamp >= AGING * 10**9
        grant = cpu_grant(w.spec, min(available, job_cpu_limit(w.light)), w.light)
        if not grant:
            reason = "cpu"
            observe(w, reason)
            if aged:
                break
            continue
        # Allow for more workers in existing scopes and for an entire new job.
        if tasks + POLICY.job_tasks(w.light) > POLICY.tasks:
            reason = "tasks"
            observe(w, reason)
            if aged:
                break
            continue
        held = reservations
        desired = w.wanted
        if not w.light:
            protected = protected_bytes(w, now, regular, fast, queued_fast, total)
            if protected:
                held = [*reservations, (protected, 0)]
            if w.wanted == 8 and w.floor == 4 and total > 4 and len(waiting) > 1:
                desired = 5
                if (
                    mode == "elastic"
                    and normal_ticket(w)
                    and regular + sum(normal_ticket(v) for v in waiting) >= 5
                ):
                    desired = 4
            if w.wanted == 20 and w.floor == 4 and len(waiting) > 1:
                desired = 10
        memory_reason = "exact" if w.wanted == w.floor else "full"
        if desired < w.wanted:
            memory_reason = "contention"
        if w.spec and w.spec.known_small and w.floor <= 2 < desired:
            desired, memory_reason = 2, "small_job"
        pressure_cap = {"backfill": 5, "limited": 4}.get(mode)
        if pressure_cap is not None and pressure_cap < desired:
            desired, memory_reason = pressure_cap, "pressure"
        size = budget(free, held, desired, w.floor)
        if size:
            if request is not None:
                decision["other_winner"] = w is not request
                if w is request:
                    if size < desired:
                        memory_reason = wait_trace.memory_blocker(decision, desired * GIB)
                    decision.update(blocker="ready", grant_gib=size, reservation_gib=size,
                                    ceiling_gib=size, memory_reason=memory_reason, granted_cpus=grant)
            return w, size, "ready"
        if w is request:
            observe(w, wait_trace.memory_blocker(decision, w.floor * GIB))
        reason = "memory"
        if aged:
            if w.light or fast or not regular:
                break
            # An aged regular request drains regular capacity. A small
            # check may still occupy the explicitly reserved 2 GiB.
            drain = True
    return None, 0, reason


def snapshot(group):
    reservations = []
    tasks = fast = 0
    for g in group.glob("*.scope"):
        light = g.name.startswith(FAST_PREFIX)
        fast += light
        mem = dict(line.split() for line in (g / "memory.stat").read_text().splitlines())
        used = int(mem["anon"]) + int(mem["shmem"])
        reservations.append((readnum(g / "memory.max"), used))
        current = readnum(g / "pids.current")
        peak = readnum(g / "pids.peak") if (g / "pids.peak").exists() else current
        allowance = min(32 if light else 64, POLICY.job_tasks(light))
        tasks += max(current, peak, allowance)
    _, free = host_memory()
    free, remaining_tasks = available_room(group, free)
    if remaining_tasks is not None:
        tasks = max(tasks, POLICY.tasks - remaining_tasks)
    return (
        len(reservations) - fast,
        fast,
        reservations,
        free,
        max(tasks, readnum(group / "pids.current")),
    )


def pool_signals(group):
    lines = (group / "memory.pressure").read_text().splitlines()
    psi = float(next(l for l in lines if l.startswith("full ")).split()[1].split("=")[1])
    active = [
        ActiveScope(unit_team(p.name), p.name.startswith(FAST_PREFIX),
                    ((cpu_quota(p) or 100) + 99) // 100, readnum(p / "memory.max"))
        for p in group.glob("*.scope")
    ]
    return psi, readnum(group / "memory.current"), active


def evaluate_fit(waiting, path, cpu, psi, host, local, io, usage, current, active):
    """Shared snapshot evaluation. Only launch may commit the result under admit.lock."""
    caps, mode = memory_mode(cpu, psi, host, local, io, usage, current)
    caps, mode = elastic(caps, mode, cpu, psi, host, local, io, usage, current, waiting)
    now = time.monotonic_ns()
    detail = {}
    pick = select(
        waiting, now, caps, *usage, active, previous_turns(), mode,
        path=path, decision=detail, cpu_percent=cpu,
    )
    return pick, detail, caps, mode, now


def admission(group, path, row):
    waiting = requests(path)
    cpu = cpu_quota(group)
    if cpu is None:
        raise RuntimeError("missing shared CPU quota")
    psi = pressure("cpu", "some")
    cpu, psi = refresh_quota(group, cpu, psi)
    for attempt in range(2):
        host = pressure("memory", "full")
        io = pressure("io", "full")
        try:
            usage = snapshot(group)
            local, current, active = pool_signals(group)
        except (FileNotFoundError, ProcessLookupError, KeyError):
            row["admission"] = {"blocker": "unknown"}
            return 0, cpu, "settling"
        (winner, size, reason), decision, caps, mode, now = evaluate_fit(
            waiting, path, cpu, psi, host, local, io, usage, current, active
        )
        # A provisional winner has to pass the post-tuning recheck.
        if decision["blocker"] != "ready" or attempt:
            row["admission"] = decision
            if decision["blocker"] != "ready":
                row["last_blocked"] = decision
        row.update(
            memory_mode=mode,
            host_mem_psi=host,
            pool_mem_psi=local,
            io_psi=io,
            host_cpu_psi=psi,
            pool_bytes=current,
            available_bytes=usage[3],
            waiting_light=sum(w.light for w in waiting),
            waiting_teams=len({w.team for w in waiting}),
            oldest_s=round(max(((now - w.stamp) / 1e9 for w in waiting), default=0), 1),
        )
        row.update(
            regular_cap=caps[0],
            light_cap=caps[1],
            total_cap=caps[2],
            active_regular=usage[0],
            active_light=usage[1],
            queue_size=len(waiting),
        )
        # A cold, reduced quota must not pin the first multi-CPU request.
        # Retry once, preserving both queue age and the final admission pass.
        if (not attempt and winner is None and cpu < POLICY.cpu_percent
                and decision["blocker"] == "cpu"):
            cpu, psi = tune(group)
            waiting = requests(path)
            continue
        if winner is None:
            return 0, cpu, reason
        if winner.path != path:
            return 0, cpu, "queue"
        if attempt:
            row["granted_cpus"] = decision["granted_cpus"]
            return size, cpu, reason
        # Read fresh PSI and recheck limits, live scopes and the original tickets.
        cpu, psi = tune(group)
        waiting = requests(path)


def birth(pid):
    # Match start ticks as well as PID. A zombie cannot supervise a command.
    try:
        parts = (Path("/proc") / str(pid) / "stat").read_text().rsplit(")", 1)[1].split()
        return parts[19] if parts[0] not in ("Z", "X") else None
    except (FileNotFoundError, ProcessLookupError):
        return None


def arm_guard(g, owner, born, budget=ScopeBudget(0, 600)):
    # The short-lived guard starts before the command. It must
    # survive a killed caller, process group or memory-throttled test scope.
    if birth(owner) != born:
        raise RuntimeError("check cancelled before launch")
    args = [
        "/usr/bin/systemd-run",
        "--user",
        "--quiet",
        "--collect",
        "--unit=osrc-guard-" + g.stem + ".service",
        "-p",
        "Type=exec",
        "-p",
        f"RuntimeMaxSec={budget.guard_s}s",
        "-p",
        "MemoryMax=64M",
        "-p",
        "TasksMax=8",
        "-p",
        "CPUQuota=10%",
        "--",
        "/usr/bin/python3",
        "-I",
        str(Path(__file__).resolve()),
        "--guard",
        g.name,
        str(g.stat().st_ino),
        str(owner),
        born,
        str(os.getpid()),
        birth(os.getpid()),
    ]
    sp.run(args, check=True, timeout=8, stdin=sp.DEVNULL)


def full_us(g):
    line = next(
        s for s in (g / "memory.pressure").read_text().splitlines() if s.startswith("full ")
    )
    return int(line.split("total=")[1])


def sample(g):
    events = dict(s.split() for s in (g / "memory.events.local").read_text().splitlines())
    return (
        time.monotonic(),
        full_us(g),
        full_us(g.parent),
        int(events["high"]),
        readnum(g / "memory.current"),
        readnum(g / "memory.high"),
    )


def stalled(prev, cur):
    elapsed = cur[0] - prev[0]
    if not 1 <= elapsed <= 5:
        return False
    # Require contemporaneous per-scope reclaim, severe local stalls AND pool
    # impact. Large working sets, host PSI and old cumulative highs alone do not count.
    return (
        cur[1] - prev[1] >= 600000 * elapsed
        and cur[2] - prev[2] >= 100000 * elapsed
        and cur[3] > prev[3]
        and cur[4] * 100 >= cur[5] * 97
    )


def watch_reason(prev, cur, seconds):
    seconds = seconds + cur[0] - prev[0] if stalled(prev, cur) else 0
    return seconds, "memory-thrash" if seconds >= 30 else None


def guard(unit, inode, owner, born, inner, inner_born):
    if not UNIT.fullmatch(unit):
        raise ValueError("unexpected scope name")
    # Resolve only this user manager's pool and the exact cgroup created at launch.
    g = pool_path() / unit

    def present():
        return (
            g.stat().st_ino == int(inode)
            and "populated 1" in (g / "cgroup.events").read_text().splitlines()
        )

    try:
        if not present():
            return
        prev = sample(g)
        seconds = 0
        while present():
            if birth(owner) != born or birth(inner) != inner_born:
                # Allow an ordinary exit and descendants finishing their cleanup.
                reason = "orphan" if birth(owner) != born else "leftover"
                time.sleep(2)
                break
            time.sleep(2)
            if not present():
                return
            cur = sample(g)
            seconds, reason = watch_reason(prev, cur, seconds)
            prev = cur
            if reason:
                break
        if not present():
            return
        data = dict(
            scope=unit,
            version=5,
            revision=3,
            release="5.1",
            team=unit_team(unit),
            reason=reason,
            termination=reason,
            final_counters=False,
            stalled_s=round(seconds, 1),
            **scope_stats(g),
        )
        if not present():
            return
        if reason == "memory-thrash":
            (ROOT / (unit + ".trip")).touch()
        # Scope has KillMode=control-group and TimeoutStopSec=5. No PID signals.
        try:
            log(event="guard-stop", **data)
        finally:
            rc = sp.run(CTL + ["stop", unit], timeout=12).returncode
        try:
            gone = not present()
        except (FileNotFoundError, ProcessLookupError):
            gone = True
        log(event="guard-result", removed=gone, stop_exit=rc, **data)
        if gone and birth(owner) != born:
            for suffix in (".stats", ".trip", ".permit"):
                (ROOT / (unit + suffix)).unlink(missing_ok=True)
    except (FileNotFoundError, ProcessLookupError):
        return  # The foreground command and its last descendant have exited.


def await_permit(unit, owner, born):
    """A dead submitter cannot leave an unaccounted launch behind."""
    permit = ROOT / (unit + ".permit")
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline and birth(owner) == born:
        try:
            permit.unlink()
            return
        except FileNotFoundError:
            time.sleep(0.02)
    raise RuntimeError("launch cancelled before scope confirmation")


def confirm_scope(proc, group, unit, size, row):
    # Hold admit.lock until the limit is visible or the launcher exits.
    # The child cannot execute a payload if the caller dies in this interval.
    while proc.poll() is None:
        try:
            if readnum(group / unit / "memory.max") == size * GIB:
                (ROOT / (unit + ".permit")).touch(exist_ok=False)
                return
        except (FileNotFoundError, ValueError, ProcessLookupError):
            pass
        time.sleep(0.02)
    row.update(child_started=False, reason="launch-failed")


def in_scope(unit, size, cmd, owner, born, budget):
    # Read kernel high-water marks before the last process leaves the scope.
    g = Path("/sys/fs/cgroup" + Path("/proc/self/cgroup").read_text().strip().split("::", 1)[1])
    if (
        not UNIT.fullmatch(unit)
        or g.name != unit
        or g.parent.name != SLICE
        or readnum(g / "memory.max") != size * GIB
        or readnum(g / "memory.high") != size * GIB * 3 // 4
        or readnum(g / "memory.swap.max") != 0
    ):
        raise RuntimeError("invalid test scope")
    budget.verify_cpu(g)
    arm_guard(g, owner, born, budget)
    await_permit(unit, owner, born)
    started = None
    try:
        rc = sp.call(budget.timeout_command(cmd))
        # GNU timeout can return its own failure codes before executing the child.
        if rc >= 0 and rc not in (125, 126, 127):
            started = True
    except OSError:
        started = False
        raise
    finally:
        data = dict(child_started=started, **scope_stats(g))
        (ROOT / (unit + ".stats")).write_text(json.dumps(data), encoding="ascii")
    return rc if rc >= 0 else 128 - rc


def spawn(cmd, unit, size, spec=None, granted_cpus=1):
    light = unit.startswith(FAST_PREFIX)
    if spec and not spec.cpu_min <= granted_cpus <= min(spec.cpu_max, job_cpu_limit(light)):
        raise RuntimeError("invalid CPU grant at launch")
    budget = ScopeBudget(granted_cpus if spec else int(light), spec.timeout_s if spec else 600)
    env = child_environment(os.environ, granted_cpus, spec.mode if spec else "serial")
    args = [
        "/usr/bin/systemd-run",
        "--user",
        "--scope",
        "--quiet",
        "--collect",
        "-p",
        f"RuntimeMaxSec={budget.runtime_s}s",
        "-p",
        "TimeoutStopSec=5s",
        "--slice=" + SLICE,
        "--unit=" + unit,
    ]
    if budget.cpus:
        args.extend(["-p", f"CPUQuota={budget.cpus * 100}%"])
    for value in (
        "CPUWeight=20" if light else "CPUWeight=10",
        "MemorySwapMax=0",
        f"TasksMax={POLICY.job_tasks(light)}",
        "MemoryHigh=" + str(size * GIB * 3 // 4),
        "MemoryMax=" + str(size * GIB),
    ):
        args.extend(["-p", value])
    return sp.Popen(
        [
            *args,
            "--",
            "/usr/bin/nice",
            "-n",
            "12",
            "/usr/bin/python3",
            "-I",
            str(Path(__file__).resolve()),
            "--inside",
            unit,
            str(size),
            str(os.getpid()),
            birth(os.getpid()),
            str(budget.cpus),
            str(budget.timeout_s),
            *cmd,
        ],
        env=env,
    )


def watch(proc, group, unit, row, start):
    g = group / unit
    stats = ROOT / (unit + ".stats")
    last = start
    last_cpu = 0
    next_tune = start + 10
    peak_cores = None
    limits = {row["initial_cpu_percent"]}
    current = {}
    while proc.poll() is None:
        try:
            proc.wait(timeout=0.5)
        except sp.TimeoutExpired:
            pass
        try:
            current.update(scope_stats(g))
            now = time.monotonic()
            if now - last >= 0.2:
                rate = (current["cpu_us"] - last_cpu) / 1e6 / (now - last)
                peak_cores = max(peak_cores or 0, round(rate, 3))
                last_cpu, last = current["cpu_us"], now
        except (OSError, ValueError, KeyError):
            pass
        if time.monotonic() >= next_tune and proc.poll() is None:
            try:
                sample = prepare_cpu_sample()
                with (ROOT / "admit.lock").open("a") as mutex:
                    if proc.poll() is None and locked(mutex):
                        publish_cpu_sample(sample)
                        limits.add(tune(group)[0])
            except (OSError, RuntimeError, sp.SubprocessError, ValueError):
                row["tuning_error"] = True
            next_tune = time.monotonic() + 10
    rc = proc.returncode
    rc = rc if rc >= 0 else 128 - rc
    permit = ROOT / (unit + ".permit")
    if permit.exists():
        permit.unlink(missing_ok=True)
        row.update(child_started=False, reason="launch-failed")
    complete = False
    if stats.exists():
        try:
            saved = json.loads(stats.read_text(encoding="ascii"))
            if isinstance(saved, dict):
                final = job_events.numeric(saved, job_events.COUNTERS)
                current.update({k: v for k, v in final.items() if type(v) is int and v >= 0})
                complete = all(type(final.get(k)) is int and final[k] >= 0 for k in job_events.REQUIRED)
                if isinstance(saved.get("child_started"), bool):
                    row.setdefault("child_started", saved["child_started"])
        except (OSError, ValueError):
            pass
        stats.unlink(missing_ok=True)
    trip = ROOT / (unit + ".trip")
    if trip.exists():
        trip.unlink(missing_ok=True)
        row["reason"] = "memory-thrash"
        rc = rc or 70
        print(
            "run-check: sustained memory stalls, check stopped. Split the workload or request more memory.",
            file=sys.stderr,
        )
    row.setdefault("child_started", None)
    row.update(
        **current,
        final_counters=complete,
        exit=rc,
        wall_s=round(time.monotonic() - start, 3),
        sampled_peak_cores=peak_cores,
        cpu_limits_percent=sorted(limits),
    )
    row["termination"] = job_events.termination(row, rc)
    log(**row, event="finished")
    return rc


def status():
    """Report current limits and admissions without modifying the queue or slice."""
    group = pool_path()
    total, available = host_memory()
    effective, task_room = available, None
    if POLICY.host.ancestor_memory_bytes is not None or POLICY.host.ancestor_tasks is not None:
        effective, task_room = available_room(group, available)
    data = dict(
        policy=POLICY.describe(),
        effective_available_bytes=effective,
        ancestor_task_room=task_room,
        slice=SLICE,
        active=group.is_dir(),
        memory_total_bytes=total,
        available_bytes=available,
        reserve_bytes=RESERVE,
        max_job_gib=MAX_JOB_GIB,
        pool_limit_bytes=POOL,
        cpu_psi=pressure("cpu", "some"),
        memory_psi=pressure("memory", "full"),
        io_psi=pressure("io", "full"),
        ticket_files=sum(1 for _ in (ROOT / "queue").glob("[0-9]*-?-*.scope")),
    )
    if group.is_dir():
        _, used, active = pool_signals(group)
        data.update(
            policy_matches=policy_matches(group),
            cpu_quota_percent=cpu_quota(group),
            pool_bytes=used,
            regular_scopes=sum(not light for _, light in active),
            light_scopes=sum(light for _, light in active),
        )
    print(json.dumps(data, indent=2))


def plan(cmd):
    """Model one new ticket at the observed quota. Never start or retune a slice."""
    if os.getenv("OS_CHECK_BACKEND", "local") != "local":
        raise ValueError("--plan supports only the local backend")
    try:
        spec = job_for(cmd)
        if spec is None:
            team, priority = labels()
            kind, target, floor = demand(cmd)
        else:
            team, priority = spec.team, spec.priority
            kind, target, floor = spec.kind, spec.memory_gib, spec.memory_min_gib
    except ValueError:
        # Distinguish a syntactically valid oversized request from malformed JSON.
        wide = parse_job(os.getenv("OS_CHECK_JOB", '{"version":1}'),
                         auto_class=classify(cmd, "auto"), max_job_gib=MAX_REQUEST_GIB, env=os.environ)
        if wide.memory_gib <= MAX_JOB_GIB:
            raise
        fields = request_fields(wide, wide.kind, wide.memory_gib, wide.memory_min_gib)
        return decision(fields, "impossible", "memory_limit")
    fields = request_fields(spec, kind, target, floor)
    light = kind == "light"
    if spec and spec.cpu_min > job_cpu_limit(light):
        return decision(fields, "impossible", "cpu_limit")
    group = pool_path()
    stamp = time.monotonic_ns()
    path = ROOT / "queue" / f"{stamp:020d}-{'L' if light else 'R'}-{unit_name(kind, team)}"
    probe = Request(path, stamp, light, priority == "joint", target, floor, spec)
    try:
        if group.is_dir():
            if not policy_matches(group):
                return decision(fields, "impossible", "policy_conflict")
            cpu = cpu_quota(group)
            if not controls_match(group, cpu):
                return decision(fields, "impossible", "pool_controls")
            usage = snapshot(group)
            local, current, active = pool_signals(group)
        else:
            cpu = POLICY.cpu_tiers[0]
            free, remaining = available_room(group, host_memory()[1])
            tasks = max(0, POLICY.tasks - remaining) if remaining is not None else 0
            usage = 0, 0, [], free, tasks
            local, current, active = 0, 0, []
        waiting = requests(path, prune=False)
        if spec and spec.job_id and spec.attempt_id:
            for item in waiting:
                if (item.spec and item.spec.job_id == spec.job_id
                        and item.spec.attempt_id == spec.attempt_id):
                    age = max(0, time.monotonic_ns() - item.stamp) / 1e9
                    return decision(fields, "pending", "already_queued", age=round(age, 3))
        waiting.append(probe)
        (winner, size, _), detail, *_ = evaluate_fit(
            waiting, path, cpu, pressure("cpu", "some"), pressure("memory", "full"),
            local, pressure("io", "full"), usage, current, active,
        )
    except (FileNotFoundError, ProcessLookupError, KeyError):
        return decision(fields, "pending", "settling")
    if winner is not probe:
        return decision(fields, "pending", detail["blocker"])
    cpus = detail["granted_cpus"]
    blocker = "cpu" if cpus < fields["cpu_preferred"] else None
    if not blocker and size < target:
        blocker = detail.get("memory_reason", "memory")
    result = decision(fields, "ready", blocker, cpus=cpus, memory=size)
    if spec and os.getenv("OS_CHECK_DURATION_ADVICE") == "1":
        from duration_advice import advise

        # Smaller widths fit this same snapshot. Never infer a future release.
        offers = [dict(cpus=n, memory_gib=size, wait_s=0, profile=POLICY.profile)
                  for n in sorted({spec.cpu_min, cpus})]
        result["duration_advice"] = advise(spec, offers)
    return result


def main(cmd):
    if MAX_JOB_GIB < 2:
        raise RuntimeError("host cannot accommodate 2 GiB after the system reserve")
    spec = job_for(cmd)
    if spec is None:
        team, priority = labels()
        kind, request, floor = demand(cmd)
    else:
        validate_grant(spec)
        team, priority = spec.team, spec.priority
        kind, request, floor = spec.kind, spec.memory_gib, spec.memory_min_gib
    light = kind == "light"
    unit = unit_name(kind, team)
    ROOT.mkdir(mode=0o700, parents=True, exist_ok=True)
    begin = time.monotonic()
    row = dict(
        scope=unit,
        tool=tool_label(cmd),
        pid=os.getpid(),
        workload=kind,
        version=5,
        revision=3,
        release="5.1",
        team=team,
        priority=priority,
    )
    row.update(job_events.request_fields(
        unit, request, floor, LIGHT_WAIT if light else WAIT, POLICY.profile, spec
    ))
    with metadata(request_fields(spec, kind, request, floor), row) as result:
        return submit(cmd, unit, begin, row, light, spec, result)


def submit(cmd, unit, begin, row, light, spec, completion):
    start = None
    try:
        with ticket(light, unit, row["priority"] == "joint",
                    row["requested_gib"], row["floor_gib"], spec) as path:
            result = launch(path, unit, begin, row, light, cmd, spec)
        if result is None:
            completion.update(state="deferred", exit=75)
            return 75
        proc, group, start = result
        rc = watch(proc, group, unit, row, start)
        completion.update(state="failed" if row.get("child_started") is False else "finished", exit=rc)
        return rc
    except (KeyboardInterrupt, OSError, RuntimeError, KeyError, StopIteration, sp.SubprocessError) as exc:
        cancelled = isinstance(exc, KeyboardInterrupt)
        now = time.monotonic()
        row.setdefault("wait_s", round((start if start is not None else now) - begin, 3))
        row.setdefault("child_started", None if start is not None or "limit_gib" in row else False)
        if start is not None:
            row["wall_s"] = round(now - start, 3)
        row.update(termination="cancelled" if cancelled else "infrastructure", final_counters=False)
        try:
            log(**row, event="cancelled" if cancelled else "failed")
        except OSError:
            pass  # Preserve the original error, even on a full filesystem.
        raise


def launch(path, unit, begin, row, light, cmd, spec=None):
    with wait_trace.WaitTrace(begin, row) as trace, (ROOT / "admit.lock").open("a") as gate:
        reason = "queue"
        group = None
        limit = spec.queue_s if spec else (LIGHT_WAIT if light else WAIT)
        try_now = spec is not None and limit == 0
        while try_now or time.monotonic() - begin < limit:
            trace.start_attempt()
            sample = None if try_now else prepare_cpu_sample(begin + limit)
            if locked(gate):
                try:
                    publish_cpu_sample(sample)
                    if group is None or not group.is_dir():
                        group = configure()
                    size, cpu, reason = admission(group, path, row)
                    trace.observe(row.get("admission", {}).get("blocker", reason))
                    if size and spec and not try_now and time.monotonic() - begin >= limit:
                        reason = "deadline"
                        break
                    if size:
                        start = time.monotonic()
                        trace.finish(start)
                        row.update(initial_cpu_percent=cpu, limit_gib=size)
                        if spec:
                            proc = spawn(cmd, unit, size, spec, row["granted_cpus"])
                        else:
                            proc = spawn(cmd, unit, size)
                        confirm_scope(proc, group, unit, size, row)
                        trace.launched()
                        try:
                            note_turn(unit_team(unit))
                        except OSError:
                            row["turn_update_error"] = True
                        log(**row, event="started")
                        return proc, group, start
                finally:
                    fcntl.flock(gate, fcntl.LOCK_UN)
            else:
                trace.observe("lock")
            # Busy waiters keep the original ticket while the pool drains.
            # A non-winning caller yields promptly to the selected owner.
            if try_now:
                break
            if reason in ("slots", "memory", "pressure", "tasks", "cpu") and not light:
                delay = random.uniform(1.1, 2.1)
            else:
                delay = random.uniform(0.25, 0.55) if light else random.uniform(0.45, 0.9)
            if spec:
                delay = min(delay, max(0, begin + limit - time.monotonic()))
            time.sleep(delay)
        trace.finish()
        if trace.reason == "lock":
            reason = "lock"
        row.update(reason=reason, child_started=False)
        log(**row, event="deferred", exit=75)
        print("run-check: deferred before launch:", reason, file=sys.stderr)
        return None


def cli(args):
    if fcntl is None or not sys.platform.startswith("linux"):
        raise RuntimeError("foreground scheduling requires Linux and fcntl")
    os.umask(0o077)
    if args[:1] == ["--command"]:
        args = args[1:]
        if not args:
            print(HELP, file=sys.stderr)
            return 64
        if args[0] in ("-h", "--help"):
            print(HELP, end="")
            return 0
    elif len(args) == 7 and args[0] == "--guard":
        return guard(*args[1:])
    elif len(args) >= 8 and args[0] == "--inside":
        budget = ScopeBudget(int(args[5]), int(args[6]))
        return in_scope(args[1], int(args[2]), args[7:], int(args[3]), args[4], budget)
    else:
        return 64
    set_policy(derive_policy(current_host(), os.environ))
    if args == ["--status"]:
        return status()
    planning = args[:1] == ["--plan"]
    if planning:
        args = args[1:]
    if args[:1] == ["--"]:
        args = args[1:]
    if not args or args[0].startswith("-"):
        print(HELP, file=sys.stderr)
        return 64
    if planning:
        print(json.dumps(plan(args), separators=(",", ":")))
        return 0
    from worker import foreground

    return foreground(args, main, backend=os.environ.get("OS_CHECK_BACKEND", "local"))


if __name__ == "__main__":
    try:
        sys.exit(cli(sys.argv[1:]))
    except ValueError as exc:
        print("run-check:", exc, file=sys.stderr)
        sys.exit(64)
    except (OSError, RuntimeError, KeyError, StopIteration, sp.SubprocessError) as exc:
        print("run-check: scheduler error:", exc, file=sys.stderr)
        sys.exit(70)
