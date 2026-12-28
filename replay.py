"""Deterministic queue counterfactuals. No live state, subprocesses or system services."""

import argparse
from collections import Counter
from dataclasses import dataclass, replace
import json
from math import ceil, isfinite
from pathlib import Path
import random
from statistics import median

import check_pool as pool


NS = 10**9
POLICIES = ("fifo", "5.1", "candidate")
DEFAULTS = {"light": (2, 2), "normal": (4, 8), "heavy": (4, 20)}


def _positive(*values, zero=False):
    if any(type(v) not in (int, float) or not isfinite(v) or v < 0 or (not zero and v == 0)
           for v in values):
        raise ValueError("invalid simulation quantity")


def _counts(*values):
    if any(type(v) is not int or v < 1 for v in values):
        raise ValueError("counts must be positive integers")


@dataclass(frozen=True)
class Node:
    cpu: int = 6                  # Logical CPU-time budget, distinct from slots.
    pool_gib: int = 24
    free_gib: float = 60          # Available BEFORE this trace.
    reserve_gib: float = 16
    slots: int = 7
    tasks: int = 576
    speed: float = 1              # Relative measured service speed.
    cpu_psi: float = 0
    memory_psi: float = 0
    pressure_s: float = 0         # Duration from t=0, then both PSIs are zero.
    max_job_gib: int = 20

    def __post_init__(self):
        _counts(self.cpu, self.pool_gib, self.slots, self.tasks, self.max_job_gib)
        _positive(self.speed, self.free_gib)
        _positive(self.reserve_gib, self.cpu_psi, self.memory_psi, self.pressure_s, zero=True)
        if max(self.cpu_psi, self.memory_psi) > 100:
            raise ValueError("PSI must be a percentage")


@dataclass(frozen=True)
class Job:
    arrival_s: float
    duration_s: float             # Observed at this width. No linear speedup assumption.
    team: str = "alpha"
    kind: str = "normal"
    cpu: int = 1
    floor_gib: int | None = None
    target_gib: int | None = None
    expected_gib: float | None = None   # Known family hint, never a measured peak.
    counted_gib: float = 0.5
    joint: bool = False
    after: int | None = None            # Optional earlier job index in a submitter chain.
    timeout_s: float | None = None
    estimate_s: float | None = None
    cleanup_s: float = 0
    observed_wait_s: float | None = None
    cpu_us: int | None = None

    def __post_init__(self):
        _positive(self.arrival_s, self.counted_gib, self.cleanup_s, zero=True)
        _positive(self.duration_s, *(n for n in (self.expected_gib, self.timeout_s,
                                                 self.estimate_s) if n is not None))
        _counts(self.cpu)
        if self.kind not in DEFAULTS or not pool.TEAM.fullmatch(self.team):
            raise ValueError("invalid job class or team")
        low, high = self.memory("5.1")
        _counts(low, high)
        if low > high or (self.kind == "light" and (high > 4 or self.cpu != 1)):
            raise ValueError("inconsistent memory or light request")

    def memory(self, policy):
        if self.floor_gib is None and self.target_gib is None:
            if (policy == "candidate" and self.kind == "normal"
                    and self.expected_gib is not None and self.expected_gib <= 1):
                return 2, 2
            return DEFAULTS[self.kind]
        if self.floor_gib is None or self.target_gib is None:
            raise ValueError("supply both memory bounds")
        return self.floor_gib, self.target_gib


def synthetic(count=32, teams=2, stagger_s=0, long_fraction=0.2, width=1,
              parallel_speedup=1, seed=51, agents=None):
    """Generate the same arrivals and amount of reference work across comparisons."""
    _counts(count, teams, width)
    _positive(stagger_s, long_fraction, zero=True)
    _positive(parallel_speedup)
    if long_fraction > 1 or (width == 1 and parallel_speedup != 1):
        raise ValueError("fraction must be at most 1 and serial speedup must equal 1")
    if agents is not None:
        _counts(agents)
    rng = random.Random(seed)
    jobs = []
    for i in range(count):
        long = rng.random() < long_fraction
        sender = i if agents is None else i % agents
        jobs.append(Job(
            sender * stagger_s, (90 if long else 6) / parallel_speedup,
            f"team{sender % teams}", "heavy" if long else "normal", width,
            expected_gib=None if long else 0.75,
            after=i - agents if agents is not None and i >= agents else None,
        ))
    return jobs


def from_history(lines):
    """Only normalized, completed attempts provide service times. Count all omissions."""
    from history_report import read_events

    records, diagnostics = read_events(lines)
    exclusions = Counter()
    jobs = []
    assumed_serial = 0
    for row in records:
        if row["status"] != "finished":
            exclusions[row["status"]] += 1
            continue
        if row.get("oom_kills") or row.get("exit") == 124 or row.get("termination") == "timeout":
            exclusions["censored_or_possible_timeout"] += 1
            continue
        target = row.get("requested_gib", row.get("limit_gib"))
        if not row["wall_s"] or target is None or "wait_s" not in row or row["clock_drift"]:
            exclusions["missing_or_inconsistent"] += 1
            continue
        try:
            job = Job(
                row["started_s"] - row["wait_s"], row["wall_s"], row.get("team", "default"),
                row.get("workload", "normal"), row.get("granted_cpus", 1),
                row.get("floor_gib", target), target,
                observed_wait_s=row["wait_s"], cpu_us=row.get("cpu_us"),
            )
        except ValueError:
            exclusions["invalid_request"] += 1
            continue
        assumed_serial += "granted_cpus" not in row
        jobs.append(job)
    jobs.sort(key=lambda j: j.arrival_s)
    if jobs:
        first = jobs[0].arrival_s
        jobs = [replace(j, arrival_s=j.arrival_s - first) for j in jobs]
    return jobs, dict(
        excluded=dict(exclusions), inferred_arrivals=len(jobs), assumed_serial=assumed_serial,
        duplicates=diagnostics["duplicates"], malformed=diagnostics["malformed_or_unknown"],
    )


def _ticket(i, job, stamp, policy):
    light = job.kind == "light"
    unit = f"osrc_{job.kind[0]}_{job.team}_{i:032x}.scope"
    path = Path(f"{stamp:020d}-{'L' if light else 'R'}-{unit}")
    low, high = job.memory(policy)
    return pool.Request(path, stamp, light, job.joint, high, low)


def _pick(jobs, node, policy, now, waiting, running, turns, backfill):
    """Use production ordering and pressure tiers. Scale memory/PID accounting locally."""
    fifo = policy == "fifo"
    live = [(jobs[i].team, jobs[i].kind == "light") for i in running]
    fast = sum(light for _, light in live)
    regular = len(live) - fast
    tasks = 64 * regular + 32 * fast
    idle = node.cpu - sum(jobs[i].cpu for i in running)
    committed = sum(size for _, size in running.values())
    used = sum(jobs[i].counted_gib for i in running)
    # Free RAM falls by counted use. Outstanding growth is charged only once.
    room = node.free_gib - used - node.reserve_gib - sum(
        max(0, size - jobs[i].counted_gib) for i, (_, size) in running.items()
    )
    pool_room = node.pool_gib - committed
    psi, mem = (node.cpu_psi, node.memory_psi) if now < round(node.pressure_s * NS) else (0, 0)
    caps = pool.capacity(600, psi, mem)
    if node.slots > 7 and caps == (4, 6, 7):
        # Explicit large-node counterfactual. Leave a slot for the other lane.
        caps = (node.slots - 1, node.slots - 1, node.slots)
    if caps[2] == 0:
        return None, 0, "pressure"
    if len(live) >= min(caps[2], node.slots):
        return None, 0, "slots"
    tickets = {_ticket(i, jobs[i], stamp, policy): i for i, stamp in waiting.items()}
    if fifo:
        order = sorted(tickets, key=lambda w: (w.stamp, tickets[w]))[:1]
    else:
        order = pool.ordered(list(tickets), now, live, turns)
    normals = sum(pool.normal_ticket(w) for w in tickets)
    has_light = any(w.light for w in tickets)
    reg_cap = caps[0]
    if (caps == (4, 6, 7) and normals and psi < 8 and mem < 0.2 and room >= 6
            and used <= 16 and tasks + 160 <= node.tasks):
        reg_cap = 6 if psi < 4 and room >= 8 and used <= 12 else 5

    blocker = None
    drain = None
    for w in order:
        i = tickets[w]
        job = jobs[i]
        aged = now - w.stamp >= pool.AGING * NS
        if drain is not None and not (w.light and w.wanted <= 2 and not fast):
            if not backfill or not running or job.timeout_s is None:
                continue
            release = min(t for t, _ in running.values())
            recovery = round(node.pressure_s * NS)
            if recovery > now:
                release = min(release, recovery)
            gap = (release - now) / NS
            if job.timeout_s + job.cleanup_s > gap or not backfill(drain, job, gap):
                continue
        keep = 0
        desired = w.wanted
        if not fifo and not w.light:
            if regular or (not aged and min(node.pool_gib, node.free_gib - node.reserve_gib) >= 6):
                keep = 2 * max(0, (2 if has_light and caps[2] >= 4 and not aged else 1) - fast)
            if len(tickets) > 1 and (desired, w.floor) == (8, 4) and caps[2] > 4:
                desired = 4 if reg_cap > 4 and regular + normals >= 5 else 5
            if len(tickets) > 1 and (desired, w.floor) == (20, 4):
                desired = 10
        lane_cap = reg_cap if job.kind == "normal" else caps[0]
        if w.floor > node.max_job_gib:
            reason = "per_job_ceiling"
        elif (fast >= caps[1] if w.light else regular >= lane_cap):
            reason = "slots"
        elif tasks + (96 if w.light else 160) > node.tasks:
            reason = "tasks"
        elif job.cpu > idle:
            reason = "cpu"
        elif w.floor > room:
            reason = "host_headroom"
        elif w.floor > pool_room:
            reason = "pool_commitment"
        elif w.floor + keep > min(room, pool_room):
            reason = "light_reserve"
        else:
            return i, int(min(desired, node.max_job_gib, room - keep, pool_room - keep)), None
        blocker = blocker or reason
        if aged and drain is None:
            drain = job
    return None, 0, blocker


def percentiles(values):
    if not values:
        return dict(p50=None, p95=None, max=None)
    values = sorted(values)
    return dict(p50=median(values), p95=values[ceil(0.95 * len(values)) - 1], max=values[-1])


def simulate(jobs, node=Node(), policy="5.1", *, backfill=None):
    """Compare optional offline backfill against the same arrivals with ordinary drain."""
    if policy not in POLICIES:
        raise ValueError("unknown policy")
    jobs = tuple(jobs)
    baseline = _simulate(jobs, node, policy, None)
    if backfill is None:
        return baseline
    if baseline["arrivals"] != "fixed":
        # Backfill can itself advance dependent arrivals, invalidating the bound.
        return dict(baseline, backfill="fixed_arrivals_required")
    candidate = _simulate(jobs, node, policy, backfill)
    # Even a job that finishes before the next release can change team rotation.
    # This counterfactual safeguard requires a complete, fixed offline trace.
    for before, after in zip(baseline["waits_s"], candidate["waits_s"]):
        if before is not None and (after is None or (after >= pool.AGING and after > before)):
            return dict(baseline, backfill="protected_wait")
    changed = baseline["waits_s"] != candidate["waits_s"]
    return dict(candidate, backfill="bounded" if changed else "unchanged")


def _simulate(jobs, node, policy, backfill):
    """Advance only at arrivals, completions, aging boundaries and pressure recovery."""
    n = len(jobs)
    ready = [round(j.arrival_s * NS) for j in jobs]
    waits = [None] * n
    grants = [None] * n
    finishes = [None] * n
    running, turns = {}, {}
    blocked = Counter()
    overruns = timeouts = 0
    for i, job in enumerate(jobs):
        if job.after is not None and not 0 <= job.after < i:
            raise ValueError("dependencies must point to an earlier index")
    now = 0
    while True:
        for i, (end, _) in list(running.items()):
            if end <= now:
                finishes[i] = end / NS
                del running[i]
        waiting = {}
        events = [end for end, _ in running.values()]
        if round(node.pressure_s * NS) > now:
            events.append(round(node.pressure_s * NS))
        for i, job in enumerate(jobs):
            if waits[i] is not None:
                continue
            if job.after is not None:
                if finishes[job.after] is None:
                    continue
                ready[i] = max(ready[i], round(finishes[job.after] * NS))
            if ready[i] > now:
                events.append(ready[i])
            else:
                waiting[i] = ready[i]
                age_at = ready[i] + pool.AGING * NS
                if age_at > now:
                    events.append(age_at)
        if waiting:
            i, size, reason = _pick(jobs, node, policy, now, waiting, running, turns, backfill)
            if i is not None:
                job = jobs[i]
                duration = job.duration_s / node.speed
                overruns += job.estimate_s is not None and duration > job.estimate_s
                if job.timeout_s is not None and duration > job.timeout_s:
                    timeouts += 1
                    duration = job.timeout_s
                waits[i] = (now - ready[i]) / NS
                grants[i] = size
                running[i] = now + max(1, round((duration + job.cleanup_s) * NS)), size
                turns[job.team] = now + 1
                continue
        if not events:
            break
        nxt = min(events)
        if waiting:
            blocked[reason] += (nxt - now) / NS
        now = nxt

    by_team = {}
    for team in sorted({j.team for j in jobs}):
        indices = [i for i, j in enumerate(jobs) if j.team == team]
        completed = [i for i in indices if finishes[i] is not None]
        by_team[team] = dict(
            completed=len(completed), submitted=len(indices),
            max_wait_s=max((waits[i] for i in completed), default=None),
            last_finish_s=max((finishes[i] for i in completed), default=None),
        )
    elapsed = max((t for t in finishes if t is not None), default=0) - min(ready, default=0) / NS
    done = [w for w in waits if w is not None]
    return dict(
        policy=policy, arrivals="closed_loop" if any(j.after is not None for j in jobs) else "fixed",
        wait_s=percentiles(done), waits_s=waits, finish_s=finishes, grants_gib=grants,
        completed=len(done), unstarted=n - len(done), elapsed_s=max(0, elapsed),
        attempts_per_hour=3600 * len(done) / elapsed if elapsed > 0 else None,
        teams=by_team, blocked_s=dict(blocked), pending_constraint=reason if waiting else None,
        estimate_overruns=overruns, timeouts=timeouts,
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("log", type=Path, nargs="?")
    parser.add_argument("--jobs", type=int, default=32)
    parser.add_argument("--teams", type=int, default=2)
    parser.add_argument("--agents", type=int)
    parser.add_argument("--stagger-s", type=float, default=0)
    parser.add_argument("--long-fraction", type=float, default=0.2)
    parser.add_argument("--width", type=int, default=1)
    parser.add_argument("--parallel-speedup", type=float, default=1)
    parser.add_argument("--seed", type=int, default=51)
    parser.add_argument("--cpu", type=int, default=6)
    parser.add_argument("--pool-gib", type=int, default=24)
    parser.add_argument("--speed", type=float, default=1)
    args = parser.parse_args()
    try:
        node = Node(cpu=args.cpu, pool_gib=args.pool_gib, speed=args.speed)
        if args.log:
            with args.log.open("rb") as lines:
                jobs, source = from_history(lines)
        else:
            jobs = synthetic(args.jobs, args.teams, args.stagger_s, args.long_fraction,
                             args.width, args.parallel_speedup, args.seed, args.agents)
            source = {"synthetic_seed": args.seed}
        print(json.dumps(dict(
            source=source, unsupported=["dynamic PSI", "I/O stalls", "OOM outcomes", "startup cost"],
            comparisons=[simulate(jobs, node, p) for p in POLICIES],
        ), indent=2))
    except (OSError, ValueError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
