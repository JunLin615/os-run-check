"""Offline capacity comparisons using the same fixed arrivals across candidate fleets."""

import argparse
from collections import Counter, defaultdict
from dataclasses import dataclass, replace
import json
from math import floor, isfinite
from pathlib import Path
from statistics import mean, median

from replay import DEFAULTS, Job, Node, from_history, percentiles, simulate


@dataclass(frozen=True)
class Targets:
    light_s: float = 2
    normal_s: float = 10
    heavy_s: float = 45
    long_s: float = 60
    max_long_wait_s: float = 60
    headroom: float = 0.1
    speed_error: float = 0.15

    def __post_init__(self):
        if any(v < 0 or not isfinite(v) for v in vars(self).values()):
            raise ValueError("targets must be finite and non-negative")
        if self.headroom >= 1 or self.speed_error >= 1:
            raise ValueError("headroom and speed error must be fractions below one")


@dataclass(frozen=True)
class Profile:
    name: str
    nodes: tuple[Node, ...]
    policy: str = "5.1"
    cost_per_hour: float | None = None   # Whole fleet, common currency.
    watts: float | None = None

    def __post_init__(self):
        if (not self.nodes or not isinstance(self.name, str) or not self.name
                or self.policy not in ("5.1", "candidate")):
            raise ValueError("invalid fleet")
        for value in (self.cost_per_hour, self.watts):
            if value is not None and (not isfinite(value) or value < 0):
                raise ValueError("cost and power must be finite and non-negative")


def profiles(node):
    """The first profile is always the current configuration."""
    return [
        Profile("retain", (node,)),
        Profile("small_reservations", (node,), "candidate"),
        Profile("more_slots", (replace(node, slots=node.slots * 2),)),
        Profile("more_cpu", (replace(node, cpu=node.cpu * 2),)),
        Profile("more_ram", (replace(node, pool_gib=node.pool_gib * 2,
                                     free_gib=node.free_gib * 2),)),
        Profile("add_worker", (node, replace(node, pressure_s=0))),
    ]


def _budget(node, headroom, factor):
    share = 1 - headroom
    cpu = floor(node.cpu * share)
    memory = floor(min(node.pool_gib, node.free_gib - node.reserve_gib) * share)
    if min(cpu, memory) < 1:
        return None
    return replace(node, cpu=cpu, pool_gib=memory, speed=node.speed * factor)


def _place(jobs, nodes, policy):
    """Greedy, deterministic partitions by outstanding logical CPU-seconds."""
    parts = [[] for _ in nodes]
    busy_until = [n.pressure_s if n.memory_psi >= 2 or n.cpu_psi >= 55 else 0 for n in nodes]
    for i, job in enumerate(jobs):
        minimum, _ = job.memory(policy)
        tasks = 96 if job.kind == "light" else 160
        fit = [k for k, n in enumerate(nodes)
               if job.cpu <= n.cpu and minimum <= min(n.pool_gib, n.max_job_gib)
               and tasks <= n.tasks]
        if not fit:
            aggregate = (job.cpu <= sum(n.cpu for n in nodes)
                         and minimum <= sum(n.pool_gib for n in nodes)
                         and tasks <= sum(n.tasks for n in nodes))
            if nodes and minimum > max(n.max_job_gib for n in nodes):
                return None, "per_job_ceiling"
            return None, "fragmentation" if aggregate else "single_node_fit"

        def score(k):
            return max(job.arrival_s, busy_until[k]) + job.duration_s / nodes[k].speed

        k = min(fit, key=score)
        parts[k].append(i)
        busy_until[k] = max(job.arrival_s, busy_until[k]) + (
            job.duration_s * job.cpu / (nodes[k].cpu * nodes[k].speed)
        )
    return parts, None


def evaluate(jobs, profile, targets, factor=1):
    if any(j.after is not None for j in jobs):
        raise ValueError("capacity comparison requires fixed arrivals")
    if any(a.arrival_s > b.arrival_s for a, b in zip(jobs, jobs[1:])):
        raise ValueError("sort jobs by arrival first")
    nodes = [usable for n in profile.nodes
             if (usable := _budget(n, targets.headroom, factor)) is not None]
    parts, failure = _place(jobs, nodes, profile.policy)
    out = dict(name=profile.name, first_failure=failure, p95_s=None,
               logical_cpus=[n.cpu for n in nodes], pool_gib=[n.pool_gib for n in nodes])
    if failure or not jobs:
        out["first_failure"] = failure or "empty_trace"
        return out
    waits = [None] * len(jobs)
    end = 0
    blocked = Counter()
    for node, indices in zip(nodes, parts):
        if not indices:
            continue
        trace = simulate([jobs[i] for i in indices], node, profile.policy)
        if trace["unstarted"] or trace["timeouts"]:
            out["first_failure"] = trace["pending_constraint"] or "timeout"
            return out
        for i, w in zip(indices, trace["waits_s"]):
            waits[i] = w
        end = max(end, max(trace["finish_s"]))
        blocked.update(trace["blocked_s"])
    elapsed = end - jobs[0].arrival_s
    failures = []
    classes = {}
    for kind in (*DEFAULTS, "long"):
        pairs = [(job.arrival_s, wait) for job, wait in zip(jobs, waits)
                 if (job.duration_s >= targets.long_s if kind == "long" else job.kind == kind)]
        stats = percentiles([w for _, w in pairs])
        classes[kind] = stats
        bound = targets.max_long_wait_s if kind == "long" else getattr(targets, kind + "_s")
        value = stats["max"] if kind == "long" else stats["p95"]
        if value is not None and value > bound:
            failures.append((min(t + bound for t, w in pairs if w > bound), kind))
    out.update(
        first_failure=min(failures)[1] if failures else None,
        first_missed_deadline_s=min(failures)[0] if failures else None,
        wait_s_by_class=classes, p95_s=percentiles(waits)["p95"], waits_s=waits,
        elapsed_s=elapsed, blocked_node_s=dict(blocked),
        cost=None if profile.cost_per_hour is None else profile.cost_per_hour * elapsed / 3600,
        energy_kwh=None if profile.watts is None else profile.watts * elapsed / 3_600_000,
    )
    return out


def holdout(jobs, current, targets):
    """Predict a chronological tail with only already-completed service samples."""
    cut = 3 * len(jobs) // 4
    if not cut:
        return dict(status="sparse")
    split = jobs[cut].arrival_s
    train = defaultdict(list)

    def key(j):
        return j.kind, j.cpu, j.memory("5.1")

    for j in jobs[:cut]:
        if (j.observed_wait_s is not None
                and j.arrival_s + j.observed_wait_s + j.duration_s <= split):
            train[key(j)].append(j.duration_s)
    tail = jobs[cut:]
    if any(len(train[key(j)]) < 3 or j.observed_wait_s is None for j in tail):
        return dict(status="insufficient_comparable_history", held_out=len(tail))
    predicted = [replace(j, arrival_s=j.arrival_s - split, duration_s=median(train[key(j)]))
                 for j in tail]
    model = evaluate(predicted, current, replace(targets, headroom=0))
    if "waits_s" not in model:
        return dict(status="infeasible", held_out=len(tail))
    actual = [j.observed_wait_s for j in tail]
    return dict(status="compared", held_out=len(tail), predicted_p95_s=model["p95_s"],
                observed_p95_s=percentiles(actual)["p95"],
                mean_absolute_error_s=mean(abs(a - p) for a, p in zip(actual, model["waits_s"])))


def compare(jobs, fleets, targets=Targets(), *, synthetic=False):
    """Return the viable set and withhold rankings without enough measured history."""
    if not fleets or len({p.name for p in fleets}) != len(fleets):
        raise ValueError("provide distinct profiles with the current fleet first")
    observed = [j.cpu_us for j in jobs if j.cpu_us is not None]
    rows = []
    for profile in fleets:
        cases = [evaluate(jobs, profile, targets, factor)
                 for factor in (1, 1 - targets.speed_error, 1 + targets.speed_error)]
        row = cases[0]
        row.pop("waits_s", None)
        p95 = [case["p95_s"] for case in cases if case["p95_s"] is not None]
        row["p95_range_s"] = [min(p95), max(p95)] if len(p95) == 3 else None
        row["passes_all_speeds"] = all(case["first_failure"] is None for case in cases)
        rows.append(row)
    viable = [r["name"] for r in rows if r["passes_all_speeds"]]
    check = dict(status="synthetic") if synthetic else holdout(jobs, fleets[0], targets)
    suggestion = None
    if synthetic:
        reason = "synthetic_sensitivity_only"
    elif len(jobs) < 20 or check["status"] != "compared":
        reason = "insufficient_history"
    elif check["mean_absolute_error_s"] > max(1, targets.normal_s):
        reason = "poor_holdout_fit"
    elif not viable:
        reason = "no_robust_profile"
    else:
        prices = {r["name"]: r["cost"] for r in rows if r["name"] in viable}
        if fleets[0].name in viable:
            suggestion, reason = fleets[0].name, "retain_current"
        elif all(v is not None for v in prices.values()):
            suggestion, reason = min(prices, key=prices.get), "lowest_trace_cost"
        else:
            reason = "compare_viable_profiles"
    return dict(jobs=len(jobs), observed_cpu_hours=sum(observed) / 3.6e9 if observed else None,
                cpu_samples=len(observed), holdout=check, recommendation=suggestion, reason=reason,
                viable=viable, profiles=rows)


def scenario(name, agents, teams):
    if name not in ("low", "cpu", "reservations", "pressure"):
        raise ValueError("unknown synthetic scenario")
    if agents < 1 or teams < 1 or teams > agents:
        raise ValueError("require 1 <= teams <= agents")
    node = Node()
    if name == "pressure":
        node = replace(node, memory_psi=3, pressure_s=20)
    jobs = [Job(i * 12 if name == "low" else 0, 10, f"team{i % teams}",
                cpu=2 if name == "cpu" else 1,
                expected_gib=0.75 if name == "reservations" else None)
            for i in range(agents)]
    return jobs, profiles(node)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("log", type=Path, nargs="?")
    parser.add_argument("--profiles", type=Path)
    parser.add_argument("--scenario", choices=["cpu", "reservations", "pressure", "low"],
                        default="cpu")
    parser.add_argument("--agents", type=int, nargs="+", default=[8])
    parser.add_argument("--teams", type=int, nargs="+", default=[2])
    for key, default in vars(Targets()).items():
        parser.add_argument("--" + key.replace("_", "-"), type=float, default=default)
    args = parser.parse_args()
    try:
        targets = Targets(**{k: getattr(args, k) for k in vars(Targets())})
        custom = None
        if args.profiles:
            custom = []
            for spec in json.loads(args.profiles.read_text(encoding="utf-8")):
                nodes = tuple(Node(**n) for n in spec.pop("nodes"))
                custom.append(Profile(nodes=nodes, **spec))
            if not custom:
                raise ValueError("empty profiles")
        if args.log:
            with args.log.open("rb") as lines:
                jobs, source = from_history(lines)
            results = compare(jobs, custom or profiles(Node()), targets)
            if source["malformed"] or source["excluded"]:
                results.update(recommendation=None, reason="incomplete_trace")
            results["source"] = source
        else:
            results = []
            for count in args.agents:
                for teams in args.teams:
                    jobs, fleets = scenario(args.scenario, count, teams)
                    results.append(dict(scenario=args.scenario, agents=count, teams=teams,
                                        **compare(jobs, custom or fleets, targets, synthetic=True)))
        print(json.dumps(dict(targets=vars(targets), results=results), indent=2))
    except (OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
