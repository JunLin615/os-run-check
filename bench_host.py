"""Plan one fixed synthetic batch. Execution requires an explicit idle-account revision."""

import argparse
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
import json
import math
import os
from pathlib import Path
import statistics
import subprocess
import sys
import time

HERE = Path(__file__).resolve().parent
WRAPPER = HERE / "run-check"
LOG = Path.home() / ".local/state/os-run-check/peaks.jsonl"
VARIANTS = ("workstation", "small", "parallel", "weighted", "dedicated", "combined")
# Values are the expected class, return code and result, checked outside the worker.
CASES = {
    "short": ("light", 0, 4950),
    "cpu": ("normal", 0, 160 * 999999 * 1000000 // 2),
    "burst": ("normal", 0, 3 * 16384),
    "negative": ("light", 23, 4950),
}
PROBE = """
from concurrent.futures import ProcessPoolExecutor
import os, sys, time, json
from pathlib import Path

start = time.monotonic()
scope = Path('/proc/self/cgroup').read_text().strip().split('/')[-1]
case = sys.argv[1]
value = sum(range(100))
if case == 'cpu':
    with ProcessPoolExecutor(int(os.getenv('OS_CHECK_GRANTED_CPUS', '1'))) as pool:
        value = sum(pool.map(sum, [range(1000000)] * 160))
elif case == 'burst':
    value = 0
    for _ in range(3):
        b = bytearray(64 * 1024**2)
        b[::4096] = bytes([1]) * 16384
        value += sum(b[::4096])
        del b
print(json.dumps([scope, value, start, time.monotonic()]))
sys.exit(23 if case == 'negative' else 0)
"""


def plan(submitters, teams, variant):
    if teams == 2 and submitters != 32:
        raise ValueError("the two-team comparison requires 32 submitters")
    cases = tuple(CASES)
    jobs = []
    for i in range(max(4, submitters)):
        case = cases[i // teams % len(cases)]
        spec = {
            "version": 1, "team": ("alpha", "beta")[i % teams], "family": case,
            "class": CASES[case][0], "queue_s": 45, "timeout_s": 45,
        }
        if variant in ("small", "combined") and case in ("cpu", "burst"):
            spec.update(small_job=True, expected_gib=1)
        if variant in ("parallel", "combined") and case == "cpu":
            spec.update(mode="workers", cpu_min=1, cpu_preferred=2, cpu_max=2)
        jobs.append(spec)
    return jobs


def peak(intervals):
    live = high = 0
    for _, delta in sorted((t, d) for a, b in intervals if b > a for t, d in ((a, 1), (b, -1))):
        live += delta
        high = max(high, live)
    return high


def distribution(values):
    v = sorted(values)
    return dict(p50=statistics.median(v), p95=v[math.ceil(0.95 * len(v)) - 1], worst=v[-1])


def summarize(rows, calibration=None):
    """Use client monotonic time for feedback and verified payload intervals for concurrency."""
    t0 = min(r["sent"] for r in rows)
    elapsed = max(r["done"] for r in rows) - t0
    if elapsed <= 0:
        raise ValueError("nonpositive observation interval")
    valid = [r for r in rows if r["verified"]]
    waits = defaultdict(list)
    services = defaultdict(list)
    teams = Counter()
    for r in valid:
        waits[r["class"]].append(r["wait_s"])
        services[r["family"]].append(r["wall_s"])
        teams[r["team"]] += 1

    def counter(name):
        return sum(r[name] for r in rows) if all(r.get(name) is not None for r in rows) else None

    feedback = min((r["done"] - t0 for r in valid), default=None)
    return dict(
        trials=len(rows), verified=len(valid), unverified=len(rows) - len(valid),
        expected_failures=sum(r["family"] == "negative" for r in valid), retries=0,
        elapsed_s=elapsed, first_feedback_s=feedback, verified_per_hour=len(valid) * 3600 / elapsed,
        peak_submitters=peak((r["sent"], r["done"]) for r in rows),
        peak_payloads=peak((r["start"], r["end"]) for r in valid),
        wait_s={k: distribution(v) for k, v in waits.items()},
        service_s={k: distribution(v) for k, v in services.items()},
        slowdown={k: distribution([s / calibration[k] for s in v])
                  for k, v in services.items()} if calibration else None,
        verified_by_team=dict(teams),
        team_last_feedback_s={team: max(r["done"] - t0 for r in valid if r["team"] == team)
                              for team in teams},
        high_events=counter("high_events"), oom_kills=counter("oom_kills"),
        throttled_us=counter("throttled_us"), cpu_us=counter("cpu_us"),
    )


def verify(attempts, events):
    """Require a unique lifecycle and the expected payload. Never export raw worker data."""
    by_scope = defaultdict(list)
    for event in events:
        by_scope[event.get("scope")].append(event)
    counts = Counter(r.get("scope") for r in attempts)
    for r in attempts:
        scope = r.get("scope")
        if not scope or counts[scope] != 1:
            continue
        rows = by_scope[scope]
        if [e.get("event") for e in rows] != ["started", "finished"]:
            continue
        e = rows[-1]
        for key in ("high_events", "oom_kills", "throttled_us", "cpu_us", "wall_s", "wait_s"):
            r[key] = e.get(key) if e.get("final_counters") else None
        kind, code, value = CASES[r["family"]]
        r["verified"] = bool(
            r["exit"] == e.get("exit") == code and r["value"] == value
            and e.get("team") == r["team"] and e.get("workload") == kind
            and e.get("family") == r["family"]
            and r["sent"] <= r["start"] <= r["end"] <= r["done"]
            and e.get("child_started") is not False and r["oom_kills"] == 0
            and r["wall_s"] and r["wall_s"] > 0 and r["wait_s"] is not None
        )


def submit(spec, env):
    row = dict(spec, sent=time.monotonic(), verified=False)
    try:
        p = subprocess.run(
            [WRAPPER, "--", "/usr/bin/python3", "-I", "-B", "-c", PROBE, spec["family"]],
            env=dict(env, OS_CHECK_JOB=json.dumps(spec)), timeout=120,
            stdin=subprocess.DEVNULL, capture_output=True, text=True,
        )
        row.update(done=time.monotonic(), exit=p.returncode)
        row["scope"], row["value"], row["start"], row["end"] = json.loads(p.stdout)
    except (OSError, ValueError, subprocess.SubprocessError):
        row["done"] = time.monotonic()
    return row


def status(env):
    state = json.loads(subprocess.check_output(
        [WRAPPER, "--status"], env=env, timeout=10, stderr=subprocess.DEVNULL,
    ))
    if any(state.get(k) for k in ("ticket_files", "regular_scopes", "light_scopes")):
        raise ValueError("busy pool")
    if state["memory_psi"] >= 0.4 or state["cpu_psi"] >= 10 or state["io_psi"] >= 2:
        raise ValueError("pressure")
    return state


def measure(args, jobs):
    if not sys.platform.startswith("linux") or os.geteuid() == 0:
        raise ValueError("requires an idle unprivileged Linux account")
    if any(k.startswith(("OS_CHECK_", "OS_W2_", "OS_RUN_CHECK_")) for k in os.environ):
        raise ValueError("clear scheduler overrides")
    rev = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=HERE, text=True).strip()
    if rev != args.idle_revision or subprocess.check_output(["git", "status", "--porcelain"], cwd=HERE):
        raise ValueError("requires the specified clean revision")
    profile = "dedicated" if args.variant in ("dedicated", "combined") else "workstation"
    env = dict(os.environ, OS_CHECK_PROFILE=profile)
    if args.variant in ("weighted", "combined"):
        env["OS_CHECK_TEAM_WEIGHTS"] = '{"alpha":1,"beta":1}'
    # Reject unsupported variants before starting work, including on old checkouts.
    from job_spec import parse_job
    for spec in jobs:
        parse_job(json.dumps(spec))
    status(env)
    offset = LOG.stat().st_size if LOG.exists() else 0
    with ThreadPoolExecutor(args.submitters) as pool:
        attempts = list(pool.map(lambda j: submit(j, env), jobs))
    with LOG.open("rb") as stream:
        stream.seek(offset)
        verify(attempts, [json.loads(line) for line in stream if line.endswith(b"\n")])
    report = summarize(attempts, args.calibration)
    report.update(revision=rev, profile=profile, idle_after=False)
    try:
        status(env)
        report["idle_after"] = True
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    return report


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--submitters", type=int, choices=(1, 8, 16, 32), default=8)
    p.add_argument("--teams", type=int, choices=(1, 2), default=1)
    p.add_argument("--variant", choices=VARIANTS, default="workstation")
    p.add_argument("--idle-revision", help="run on an idle Linux test account at this clean SHA")
    p.add_argument("--baseline", type=Path, help="isolated workstation JSON on the same revision")
    args = p.parse_args(argv)
    try:
        jobs = plan(args.submitters, args.teams, args.variant)
    except ValueError as exc:
        p.error(str(exc))
    out = dict(variant=args.variant, submitters=args.submitters, teams=args.teams)
    if not args.idle_revision:
        print(json.dumps(dict(out, evidence="plan", jobs=jobs), indent=2))
        return 0
    args.calibration = None
    if args.baseline:
        try:
            ref = json.loads(args.baseline.read_text())
            if (ref["evidence"], ref["variant"], ref["submitters"], ref["revision"]) != (
                "measured", "workstation", 1, args.idle_revision
            ):
                raise ValueError()
            args.calibration = {k: ref["service_s"][k]["p50"] for k in CASES}
            if not all(math.isfinite(t) and t > 0 for t in args.calibration.values()):
                raise ValueError()
        except (OSError, ValueError, KeyError, TypeError):
            p.error("baseline must be an isolated workstation run on the same revision")
    try:
        result = measure(args, jobs)
    except (OSError, ImportError, KeyError, ValueError, subprocess.SubprocessError):
        print(json.dumps(dict(out, evidence="incomplete", reason="preflight or collection failed")))
        return 1
    passed = result["idle_after"] and not result["unverified"] and result["high_events"] == 0
    print(json.dumps(dict(out, evidence="measured" if passed else "stop", **result), indent=2))
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(main())
