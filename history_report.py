"""Read-only summaries of local run-check JSONL. No scheduler or Linux dependencies."""

import argparse
from collections import Counter, defaultdict
import csv
from datetime import datetime
import json
import math
from pathlib import Path
import re
import statistics
import sys


GROUPS = {"team": "team", "family": "family", "class": "workload", "profile": "profile"}
TERMINAL = ("finished", "deferred", "cancelled", "failed")
REASONS = {
    "ready", "queue", "pool_commitment", "host_headroom", "light_reserve", "tasks",
    "slots", "pressure", "unknown", "sampling", "lock", "cpu",
}
LABEL = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}")
GIB = 1 << 30


def timestamp(value):
    """Accept ISO dates with an explicit offset, including Z on Python 3.10."""
    if not isinstance(value, str):
        raise ValueError("expected ISO timestamp")
    dt = datetime.fromisoformat(value.removesuffix("Z") + ("+00:00" if value.endswith("Z") else ""))
    if dt.tzinfo is None:
        raise ValueError("timestamp needs an explicit UTC offset")
    return dt.timestamp()


def number(value):
    if type(value) in (int, float) and 0 <= value < 2**64:
        return value
    return None


def _attempt(parts):
    """Use terminal counters once. Guard snapshots are partial, never additive."""
    start = parts.get("started", {})
    stop = next((parts[key] for key in TERMINAL if key in parts), {})
    guard = parts.get("guard-result", parts.get("guard-stop", {}))
    row = {**guard, **start, **stop}
    status = stop.get("event", "incomplete")
    first, last = start.get("_time"), stop.get("_time")
    wall = number(row.get("wall_s"))
    drift = first is not None and last is not None and last < first
    # A monotonic wall_s survives clock changes. Recover a missing start only
    # for a finished command. A guard event does not prove completion.
    inferred = first is None and status == "finished" and wall is not None
    if inferred:
        first = last - wall
    elif first is not None and wall is None and status == "finished" and not drift:
        wall = last - first
    job = dict(
        status=status,
        timestamp_s=first if first is not None else row["_time"],
        started_s=first,
        ended_s=last,
        start_inferred=inferred,
        missing_start=not start and status in ("finished", "incomplete"),
        clock_drift=drift,
        wall_s=wall,
        final_counters=stop.get("final_counters") is True,
        wait_by_reason_s={},
    )
    for key in ("team", "family", "workload", "profile", "size_band", "job_id", "attempt_id",
                "run_id", "termination", "reason"):
        value = row.get(key)
        if isinstance(value, str) and LABEL.fullmatch(value):
            job[key] = value
    for key in ("wait_s", "limit_gib", "requested_gib", "floor_gib", "granted_cpus",
                "cpu_min", "cpu_preferred", "cpu_max", "timeout_s", "estimate_s",
                "cpu_us", "peak_bytes", "high_events", "oom_kills", "throttled_us", "exit"):
        value = number(row.get(key))
        if value is not None:
            job[key] = value
    reasons = row.get("wait_by_reason_s")
    if isinstance(reasons, dict):
        job["wait_by_reason_s"] = {
            k: v for k, v in reasons.items() if k in REASONS and number(v) is not None
        }
    return job


def read_events(lines):
    """Return normalized attempts and input diagnostics for an iterable of JSON lines."""
    records = defaultdict(dict)
    samples = {}
    bad = duplicates = 0
    for line in lines:
        try:
            row = json.loads(line)
            if not isinstance(row, dict):
                raise ValueError
            when = timestamp(row.get("utc"))
            event = row.get("event")
            if event == "host-sample" or event == "started":
                if any(number(row.get(k)) is not None for k in
                       ("available_bytes", "pool_bytes", "host_cpu_psi", "host_mem_psi")):
                    samples[when] = number(row.get("pool_bytes"))
                    if event == "host-sample":
                        continue
            key = row.get("scope") or row.get("attempt_id")
            if (event not in (*TERMINAL, "started", "guard-stop", "guard-result")
                    or not isinstance(key, str) or not key):
                raise ValueError
            if event in records[key]:
                duplicates += 1
                continue
            row["_time"] = when
            records[key][event] = row
        except (ValueError, OverflowError, OSError, RecursionError):
            bad += 1
    jobs = sorted((_attempt(parts) for parts in records.values()), key=lambda j: j["timestamp_s"])
    seen = set()
    for job in jobs:
        key = job.get("job_id")
        job["retry"] = key in seen if key else None
        if key:
            seen.add(key)
    return jobs, {"malformed_or_unknown": bad, "duplicates": duplicates, "samples": samples}


def distribution(values):
    values = sorted(values)
    return dict(
        n=len(values),
        median=statistics.median(values) if values else None,
        p95=values[math.ceil(len(values) * 0.95) - 1] if values else None,
        max=values[-1] if values else None,
    )


def _timeline(jobs):
    # Sweep half-open service and inferred queue intervals. Simultaneous
    # finishes and starts share one timestamp and cannot inflate concurrency.
    points = defaultdict(lambda: [0, 0])
    for job in jobs:
        t = job["timestamp_s"]
        points[t]
        if "wait_s" in job:
            points[t - job["wait_s"]][0] += 1
            points[t][0] -= 1
        if job["started_s"] is not None and job["wall_s"] is not None:
            points[t][1] += 1
            points[t + job["wall_s"]][1] -= 1
    waiting = running = peak = 0
    union = busy = overlap = 0.0
    previous = min(points, default=0)
    for t, (queue_change, service_change) in sorted(points.items()):
        duration = t - previous
        if waiting:
            union += duration
        if running:
            busy += duration
            overlap += duration * waiting
        waiting += queue_change
        running += service_change
        peak = max(peak, running)
        previous = t
    return dict(
        span_s=max(points) - min(points) if points else 0,
        wait_union_s=union,
        busy_union_s=busy,
        max_concurrent=peak,
        inferred_wait_while_busy_s=overlap,
    )


def summarize(jobs, target_s):
    waits = [j["wait_s"] for j in jobs if "wait_s" in j]
    services = [j for j in jobs if j["started_s"] is not None and j["wall_s"] is not None]
    # Compare grant and consumption on the same set of attempts.
    matched = [j for j in services if "granted_cpus" in j and "cpu_us" in j and j["final_counters"]]
    reserved = [j for j in services if "limit_gib" in j]
    reasons = Counter()
    for j in jobs:
        reasons.update(j["wait_by_reason_s"])
    return dict(
        attempts=len(jobs),
        states=dict(Counter(j["status"] for j in jobs)),
        termination=dict(Counter(j.get("termination", "(unknown)") for j in jobs)),
        exits=dict(Counter(str(j["exit"]) for j in jobs if "exit" in j)),
        retries=sum(j["retry"] is True for j in jobs),
        retry_unknown=sum(j["retry"] is None for j in jobs),
        oom_attempts=sum(bool(j.get("oom_kills")) or j.get("termination") == "oom" for j in jobs),
        oom_unknown=sum("oom_kills" not in j and j.get("termination") != "oom" for j in jobs),
        high_events=sum(j.get("high_events", 0) for j in jobs),
        missing_start=sum(j["missing_start"] for j in jobs),
        inferred_start=sum(j["start_inferred"] for j in jobs),
        clock_drift=sum(j["clock_drift"] for j in jobs),
        wait_s=distribution(waits),
        cumulative_wait_s=sum(waits),
        target_s=target_s,
        fraction_over_target=sum(w > target_s for w in waits) / len(waits) if waits else None,
        observed_wait_by_reason_s=dict(reasons),
        wait_without_breakdown_s=sum(j.get("wait_s", 0) for j in jobs if not j["wait_by_reason_s"]),
        service_s=distribution(j["wall_s"] for j in services),
        observed_cpu_hours=sum(j.get("cpu_us", 0) for j in jobs) / 3.6e9,
        cpu_unknown=sum("cpu_us" not in j for j in jobs),
        partial_counters=sum(not j["final_counters"] and ("cpu_us" in j or "peak_bytes" in j)
                             for j in jobs),
        matched_jobs=len(matched),
        matched_granted_cpu_hours=sum(j["granted_cpus"] * j["wall_s"] for j in matched) / 3600,
        matched_used_cpu_hours=sum(j["cpu_us"] for j in matched) / 3.6e9,
        reservation_jobs=len(reserved),
        reservation_gib_hours=sum(j["limit_gib"] * j["wall_s"] for j in reserved) / 3600,
        job_peak_gib=distribution(j["peak_bytes"] / GIB for j in jobs if "peak_bytes" in j),
        **_timeline(jobs),
    )


def _coverage(samples, start, end, gap_s):
    # Point samples are evidence only near the observation. Report gaps
    # explicitly. Even a densely sampled host can have an unseen spike.
    times = sorted(t for t in samples if start <= t < end)
    covered = 0
    gaps = []
    previous = start
    for t in times:
        if t > previous:
            gaps.append((previous, t))
        new_end = min(end, t + gap_s)
        covered += new_end - max(t, previous)
        previous = new_end
    if previous < end:
        gaps.append((previous, end))
    peaks = [samples[t] for t in times if samples[t] is not None]
    return dict(
        samples=len(times),
        sample_horizon_s=gap_s,
        estimated_coverage=covered / (end - start) if end > start else None,
        missing_s=sum(b - a for a, b in gaps),
        gap_count=len(gaps),
        longest_gap_s=max((b - a for a, b in gaps), default=0),
        sampled_pool_max_gib=max(peaks) / GIB if peaks else None,
    )


def report(lines, *, since=None, until=None, group=(), target_s=10, gap_s=10, limit=128):
    """Select a cohort by admission or terminal instant and keep full job counters."""
    if (number(target_s) is None or not number(gap_s) or limit < 1
            or any(k not in GROUPS for k in group) or len(group) != len(set(group))
            or (since is not None and until is not None and since >= until)):
        raise ValueError("invalid interval, grouping or threshold")
    jobs, diagnostics = read_events(lines)
    samples = diagnostics.pop("samples")
    cohort = [j for j in jobs if (since is None or j["timestamp_s"] >= since)
              and (until is None or j["timestamp_s"] < until)]
    # Default coverage window spans the trace, including queue intervals.
    lower = [j["timestamp_s"] - j.get("wait_s", 0) for j in cohort]
    upper = [j["timestamp_s"] + (j["wall_s"] or 0) for j in cohort]
    if since is None:
        times = [t for t in samples if until is None or t < until]
        since = min([*lower, *times], default=until or 0)
    if until is None:
        until = max([*upper, *(t + gap_s for t in samples if t >= since)], default=since)
    until = max(until, since)
    groups = defaultdict(list)
    if group:
        for job in cohort:
            key = tuple(job.get(GROUPS[name], "(unknown)") for name in group)
            if len(groups) >= limit and key not in groups:
                key = ("(other)",) * len(group)
            groups[key].append(job)
    return dict(
        input=diagnostics,
        window=dict(since_s=since, until_s=until),
        host=_coverage(samples, since, until, gap_s),
        total=summarize(cohort, target_s),
        groups=[dict(group=dict(zip(group, key)), **summarize(rows, target_s))
                for key, rows in sorted(groups.items())],
    )


def render(result, fmt, out):
    if fmt == "json":
        json.dump(result, out, indent=2, allow_nan=False)
        print(file=out)
        return
    common = {k: result[k] for k in ("input", "window", "host")}
    rows = [dict(group={}, **result["total"]), *result["groups"]]
    if fmt == "csv":
        writer = csv.DictWriter(out, fieldnames=[*common, *rows[0]])
        writer.writeheader()
        for row in rows:
            writer.writerow({k: json.dumps(v, sort_keys=True) if isinstance(v, dict) else v
                             for k, v in {**common, **row}.items()})
        return
    for row in [common, *rows]:
        if "group" in row:
            print("\n" + (" ".join(f"{k}={v}" for k, v in row["group"].items()) or "All attempts"),
                  file=out)
        for k, v in row.items():
            if k != "group":
                print(f"  {k:30} {json.dumps(v, sort_keys=True)}", file=out)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("log", type=Path)
    parser.add_argument("--since", type=timestamp)
    parser.add_argument("--until", type=timestamp)
    parser.add_argument("--target-s", type=float, default=10)
    parser.add_argument("--gap-s", type=float, default=10)
    parser.add_argument("--group", help="comma-separated team,family,class,profile")
    parser.add_argument("--format", choices=("json", "csv", "text"), default="text")
    args = parser.parse_args(argv)
    try:
        with args.log.open("rb") as lines:
            result = report(lines, since=args.since, until=args.until,
                            group=args.group.split(",") if args.group else (),
                            target_s=args.target_s, gap_s=args.gap_s)
    except (ValueError, OSError) as exc:
        parser.error(str(exc))
    render(result, args.format, sys.stdout)


if __name__ == "__main__":
    main()
