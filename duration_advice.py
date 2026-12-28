"""Advisory result times and a conservative backfill gate for fixed-duration replay."""

import time


def _seconds(value):
    return type(value) in (int, float) and 0 <= value < 2**64


def advise(spec, offers, observations=(), *, now=None):
    """Compare fit-checked offers for one resolved request without changing its grants.

    Use the same clock for all history queries. The caller supplies already joined
    history and queue forecasts, so an online plan never needs to read a log.
    """
    if not isinstance(spec, dict):
        spec = spec.to_dict()
    jobs = tuple(observations)
    if now is None:
        now = time.time()

    options = []
    for offer in offers:
        cpus, memory = offer["cpus"], offer["memory_gib"]
        if not (
            type(cpus) is int and spec["cpu_min"] <= cpus <= spec["cpu_max"]
            and type(memory) is int and spec["memory_min_gib"] <= memory <= spec["memory_gib"]
        ):
            continue
        wait = offer.get("wait_s")
        if not _seconds(wait):
            wait = None
        hint = spec.get("estimate_s") if cpus == spec["cpu_preferred"] else None
        cohort = {}
        if jobs and spec.get("family") and offer.get("profile"):
            from recommend import recommend

            cohort = recommend(
                jobs, family=spec["family"], cpus=cpus, profile=offer["profile"],
                kind=spec["class"], size_band=spec.get("size_band"), now=now, max_gib=memory,
            )
        observed = cohort.get("confidence") == "observed"
        duration = cohort["runtime_p50_s"] if observed else hint
        if cohort.get("reason") == "censored" or not _seconds(duration):
            duration = None
        confidence = "observed" if observed else "hint"
        if duration is None:
            confidence = "unknown"
        tail = cohort.get("runtime_p95_s")
        finish = wait + duration if wait is not None and duration is not None else None
        if wait is None:
            reason = "unknown_wait"
        elif wait and wait >= spec["queue_s"]:
            reason = "queue_deadline"
        elif duration is None:
            reason = "unknown_duration"
        elif observed and cohort["constrained"]:
            reason = "memory_risk"
        elif max(duration, tail or 0) >= spec["timeout_s"]:
            reason = "timeout_risk"
        else:
            reason = "comparable"
        options.append(dict(
            cpus=cpus, memory_gib=memory, wait_s=wait, duration_s=duration, finish_s=finish,
            confidence=confidence, sample_count=cohort.get("sample_count", 0),
            runtime_p95_s=tail, history=cohort.get("reason"), age_s=cohort.get("age_s"),
            hint_overrun_s=max(0, duration - hint) if hint and confidence == "observed" else None,
            reason=reason,
        ))

    best = min(
        (o for o in options if o["reason"] == "comparable"),
        key=lambda o: (o["finish_s"], o["cpus"]),
        default=None,
    )
    return dict(
        recommended_cpus=best["cpus"] if best else None,
        recommended_memory_gib=best["memory_gib"] if best else None,
        reason="earliest_estimated_finish" if best else "no_comparable_offer",
        timeout_s=spec["timeout_s"], queue_s=spec["queue_s"], options=options,
    )


def compare_replay(spec, jobs, node, widths, observations, *, profile, arrival_s=0, now=None):
    """Replay one probe at a time on the same node, preserving the request's age."""
    from replay import Job, simulate

    existing = tuple(jobs)
    offers = []
    for cpus in dict.fromkeys(widths):
        if type(cpus) is not int or not spec.cpu_min <= cpus <= min(spec.cpu_max, node.cpu):
            continue
        # The probe's own service duration cannot affect its start time.
        probe = Job(
            arrival_s, 1, team=spec.team, kind=spec.kind, cpu=cpus,
            floor_gib=spec.memory_min_gib, target_gib=spec.memory_gib,
            joint=spec.priority == "joint",
        )
        result = simulate((*existing, probe), node)
        memory = result["grants_gib"][-1]
        if memory is not None:
            offers.append(dict(cpus=cpus, profile=profile, memory_gib=memory,
                               wait_s=result["waits_s"][-1]))
    return advise(spec, offers, observations, now=now)


def backfill_reason(candidate, until_first_completion_s):
    """Check an otherwise fitting candidate against a proven no-release interval."""
    gap = until_first_completion_s
    if not _seconds(gap):
        return "unknown_release"
    if not _seconds(candidate.timeout_s) or not _seconds(candidate.cleanup_s):
        return "unbounded_completion"
    if not _seconds(candidate.estimate_s) or candidate.estimate_s <= 0:
        return "unknown_duration"
    if candidate.estimate_s >= candidate.timeout_s:
        return "timeout_risk"
    if candidate.timeout_s + candidate.cleanup_s > gap:
        return "would_risk_delay"
    return "bounded"


def backfill(old, candidate, until_first_completion_s):
    """Opt-in replay callback. Never infer a live release window from estimates."""
    return backfill_reason(candidate, until_first_completion_s) == "bounded"
