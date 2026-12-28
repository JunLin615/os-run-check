"""Version 1 of the caller-facing decision protocol. No command data or stream IO."""

from contextlib import contextmanager
import json
import os
from pathlib import Path
import sys

DECISION_VERSION = 1


def request_fields(spec, kind, target, floor):
    return {
        "class": kind,
        "cpu_min": spec.cpu_min if spec else 1,
        "cpu_preferred": spec.cpu_preferred if spec else 1,
        "cpu_max": spec.cpu_max if spec else 1,
        "memory_gib": target,
        "memory_min_gib": floor,
    }


def decision(requested, state, blocker, *, cpus=None, memory=None, age=0, started=False):
    feasible = None
    if cpus is not None and memory is not None:
        if not (requested["cpu_min"] <= cpus <= requested["cpu_max"]
                and requested["memory_min_gib"] <= memory <= requested["memory_gib"]):
            raise RuntimeError("admission returned a grant outside the request")
        feasible = {"cpus": cpus, "memory_gib": memory}
        if state == "ready" and (
            cpus < requested["cpu_preferred"] or memory < requested["memory_gib"]
        ):
            state = "reduced"
    return dict(decision_version=DECISION_VERSION, requested=requested, state=state, blocker=blocker,
                feasible=feasible, queue_age_s=age, child_started=started, eta_s=None)


def outcome(requested, row, state, code):
    admission = row.get("admission", {})
    blocked = state == "deferred"
    blocker = (row.get("reason") or "queue") if blocked else None
    if blocked and blocker not in ("lock", "deadline"):
        blocker = admission.get("blocker", blocker)
    result = decision(
        requested, state, blocker,
        cpus=row.get("granted_cpus", 1), memory=row.get("limit_gib"),
        age=row.get("wait_s"), started=False if blocked else row.get("child_started"),
    )
    result["exit"] = code
    for key in ("job_id", "attempt_id", "scope", "cpu_us", "final_counters"):
        if key in row:
            result[key] = row[key]
    return result


@contextmanager
def metadata(requested, row):
    """Claim the output once before queuing. Never replace a previous result."""
    target = os.environ.pop("OS_CHECK_DECISION_FILE", None)
    completion = {"state": "failed", "exit": 70}
    if target is None:
        yield completion
        return
    stream = Path(target).open("x", encoding="utf-8")
    try:
        yield completion
    except KeyboardInterrupt:
        completion.update(state="cancelled", exit=130)
        raise
    finally:
        try:
            with stream:
                data = outcome(requested, row, completion["state"], completion["exit"])
                stream.write(json.dumps(data, separators=(",", ":")) + "\n")
        except OSError:
            # A missing result is ambiguous. Preserve the child's exit status.
            print("run-check: could not write decision metadata", file=sys.stderr)
