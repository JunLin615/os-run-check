"""Offline, advisory-only job sizing from comparable run-check observations."""

import argparse
import json
import math
from pathlib import Path
import time

from history_report import GIB, distribution, number, read_events, timestamp
from job_spec import LABEL


WINDOW_S = 30 * 86400
MIN_RUNS = 5
DEFAULT_GIB = {"light": 2, "normal": 8, "heavy": 20}


def _comparable(j, family, size_band, kind, cpus, profile):
    return (j.get("family") == family and j.get("size_band") == size_band
            and j.get("workload") == kind and j.get("granted_cpus") == cpus
            and j.get("profile") == profile and not j.get("clock_drift"))


def _censored(j):
    return bool(j.get("oom_kills") or j.get("exit") in (124, 137)
                or j.get("termination") in ("oom", "timeout", "timeout-or-status", "memory-thrash"))


def _usable(j):
    return bool(j.get("status") == "finished" and j.get("exit") == 0
                and j.get("final_counters") is True and not _censored(j)
                and number(j.get("wall_s")) and number(j.get("peak_bytes")))


def recommend(jobs, *, family, cpus, profile, kind="normal", size_band=None, now=None,
              max_gib=20, exact_gib=None):
    """Use only comparable attempts already finished at the decision instant."""
    if now is None:
        now = time.time()
    labels = (family, profile) if size_band is None else (family, profile, size_band)
    if (any(not isinstance(x, str) or not LABEL.fullmatch(x) for x in labels)
            or kind not in DEFAULT_GIB or type(cpus) is not int or not 1 <= cpus <= 65536
            or type(max_gib) is not int or max_gib < 1 or number(now) is None
            or (exact_gib is not None and (type(exact_gib) is not int
                                            or not 1 <= exact_gib <= max_gib))):
        raise ValueError("invalid cohort, decision time or memory constraint")
    samples, censored = [], []
    ages = []
    for j in jobs:
        if not _comparable(j, family, size_band, kind, cpus, profile):
            continue
        end = number(j.get("ended_s"))
        if end is None or end > now:
            continue
        if not _censored(j) and not _usable(j):
            continue
        ages.append(now - end)
        if ages[-1] <= WINDOW_S:
            (censored if _censored(j) else samples).append(j)

    if censored:
        reason = "censored"
    elif not ages:
        reason = "missing"
    elif not samples:
        reason = "stale"
    elif len(samples) < MIN_RUNS:
        reason = "sparse"
    else:
        reason = "observed"

    usable = reason == "observed"
    runtime = distribution(j["wall_s"] for j in samples) if usable else {}
    peak = distribution(j["peak_bytes"] / GIB for j in samples)["p95"] if usable else None
    # The largest recent peak is a floor even when rare spikes miss P95.
    target = DEFAULT_GIB[kind]
    if usable:
        target = max(2, math.ceil(peak * 1.25), math.ceil(max(j["peak_bytes"] for j in samples) / GIB))
    elif samples or censored:
        target = max(target, math.ceil(max(j.get("peak_bytes", 0) for j in samples + censored) / GIB))
        # A stopped job may have needed its entire limit or more.
        for j in censored:
            target = max(target, math.ceil(j.get("limit_gib", 0)))

    return dict(
        confidence="observed" if usable else "fallback",
        reason=reason, sample_count=len(samples), censored_count=len(censored),
        age_s=min(ages, default=None), runtime_p50_s=runtime.get("median"),
        runtime_p95_s=runtime.get("p95"), runtime_max_s=runtime.get("max"),
        peak_p95_gib=peak, headroom_fraction=0.25 if usable else None,
        target_gib=target, recommended_gib=exact_gib or min(target, max_gib),
        exact=exact_gib is not None, constrained=target > (exact_gib or max_gib),
    )


def holdout(jobs, *, cutoff, node=None, **cohort):
    """Freeze advice at cutoff. Compare only later arrivals with known outcomes."""
    from replay import Job, Node, simulate

    jobs = list(jobs)
    advice = recommend(jobs, now=cutoff, **cohort)
    kind = cohort.get("kind", "normal")
    cpus = cohort["cpus"]
    cap = cohort.get("max_gib", 20)
    default = min(DEFAULT_GIB[kind], cap)
    node = node or Node()
    static, advised, peaks = [], [], []
    omitted = 0
    for j in jobs:
        if not _comparable(j, cohort["family"], cohort.get("size_band"), kind, cpus, cohort["profile"]):
            continue
        if (j.get("started_s") is None or j["started_s"] < cutoff
                or number(j.get("wait_s")) is None or j["started_s"] - j["wait_s"] < cutoff):
            continue
        if not _usable(j):
            omitted += 1
            continue
        # Preserve fixed requests on both sides. The comparison on the
        # remaining observations asks what an explicit new budget would do.
        exact = cohort.get("exact_gib")
        if j.get("floor_gib") == j.get("requested_gib") and j.get("requested_gib"):
            exact = j["requested_gib"]
        if exact and (type(exact) is not int or exact > cap):
            omitted += 1
            continue
        high = exact or default
        low = exact or min(4, high)
        proposal = exact or advice["recommended_gib"]
        args = dict(arrival_s=j["started_s"] - j["wait_s"] - cutoff, duration_s=j["wall_s"],
                    kind=kind, cpu=cpus, team=j.get("team", "default"))
        baseline = Job(**args, floor_gib=low, target_gib=high)
        static.append(baseline)
        advised.append(Job(**args, floor_gib=proposal, target_gib=proposal)
                       if advice["confidence"] == "observed" or proposal > high else baseline)
        peaks.append(j["peak_bytes"] / GIB)

    def compare(case):
        result = simulate(case, node, policy="5.1")
        pairs = [(g, p) for g, p in zip(result["grants_gib"], peaks) if g is not None]
        return dict(
            started=len(pairs), unstarted=result["unstarted"], wait_s=result["wait_s"],
            underestimation_rate=sum(g < p for g, p in pairs) / len(pairs) if pairs else None,
            excess_gib=sum(max(0, g - p) for g, p in pairs) if pairs else None,
        )

    return dict(advice=advice, eligible=len(peaks), omitted=omitted,
                static=compare(static), advisory=compare(advised))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("log", type=Path)
    parser.add_argument("--family", required=True)
    parser.add_argument("--size-band")
    parser.add_argument("--class", choices=DEFAULT_GIB, dest="kind", default="normal")
    parser.add_argument("--profile", required=True)
    parser.add_argument("--cpus", type=int, required=True)
    parser.add_argument("--max-gib", type=int, default=20)
    parser.add_argument("--exact-gib", type=int)
    parser.add_argument("--holdout-from", type=timestamp)
    args = vars(parser.parse_args(argv))
    log, cutoff = args.pop("log"), args.pop("holdout_from")
    try:
        try:
            with log.open("rb") as stream:
                jobs, diagnostics = read_events(stream)
        except FileNotFoundError:
            jobs, diagnostics = [], {"missing_file": True}
        if cutoff is None:
            result = recommend(jobs, **args)
        else:
            result = holdout(jobs, cutoff=cutoff, **args)
        diagnostics.pop("samples", None)
        print(json.dumps(dict(input=diagnostics, **result), indent=2))
    except (OSError, ValueError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
