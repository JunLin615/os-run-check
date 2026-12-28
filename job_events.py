"""A bounded JSONL projection for the local scheduler. Never serialize raw requests."""

from datetime import datetime, timezone
import json
import re


LABEL = re.compile(r"[a-z0-9][a-z0-9_-]{0,23}")
IDENTIFIER = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")
SCOPE = re.compile(r"osrc_[lnh]_" + LABEL.pattern + r"_([0-9a-f]{32})\.scope")
TOOLS = set("python npm node uv pytest mypy ruff tsc git tar cp bash sh cargo npx sleep true false other".split())
BLOCKERS = set("""
    ready queue pool_commitment host_headroom light_reserve tasks slots pressure unknown
    sampling lock cpu
""".split())
ENUMS = {
    "event": {"started", "finished", "cancelled", "failed", "deferred", "guard-stop", "guard-result"},
    "release": {"5.1"},
    "tool": TOOLS,
    "workload": {"heavy", "normal", "light"},
    "profile": {"workstation", "dedicated"},
    "priority": {"joint", "standard"},
    "memory_mode": {"guard", "normal", "host", "backfill", "limited", "light-only", "elastic"},
    "reason": BLOCKERS | {"memory", "settling", "memory-thrash", "orphan", "leftover", "launch-failed"},
    "termination": {"completed", "unknown", "infrastructure", "cancelled", "deferred",
                    "memory-thrash", "orphan", "leftover", "oom", "timeout-or-status"},
}
NUMBERS = set("""
    version revision pid wait_s wait_attempts launch_s wall_s stalled_s stop_exit exit
    initial_cpu_percent limit_gib oldest_s available_bytes pool_bytes host_mem_psi
    host_cpu_psi pool_mem_psi io_psi active_regular active_light regular_cap light_cap
    total_cap queue_size waiting_light waiting_teams sampled_peak_cores peak_bytes cpu_us
    user_us system_us peak_tasks high_events oom_kills throttled_us nr_throttled
    requested_gib floor_gib expected_gib cpu_min cpu_preferred cpu_max granted_cpus
    estimate_s timeout_s queue_s
""".split())
SNAPSHOT = set("""
    floor_gib target_gib grant_gib committed_bytes protected_bytes pool_limit_bytes
    host_room_bytes tasks task_cap regular_cap light_cap total_cap granted_cpus cpu_available
    expected_gib reservation_gib ceiling_gib
""".split())
FLAGS = {"child_started", "removed", "final_counters", "tuning_error", "turn_update_error"}
REQUIRED = {"peak_bytes", "cpu_us", "user_us", "system_us", "high_events", "oom_kills"}
COUNTERS = REQUIRED | {"peak_tasks", "throttled_us", "nr_throttled"}


def request_fields(unit, request, floor, default_queue, profile, spec=None):
    """The random unit suffix joins events even when users supply no IDs."""
    suffix = SCOPE.fullmatch(unit)[1]
    fields = dict(
        job_id=getattr(spec, "job_id", None) or suffix,
        attempt_id=getattr(spec, "attempt_id", None) or suffix,
        profile=profile,
        requested_gib=request,
        floor_gib=floor,
        cpu_min=getattr(spec, "cpu_min", 1),
        cpu_preferred=getattr(spec, "cpu_preferred", 1),
        cpu_max=getattr(spec, "cpu_max", 1),
        queue_s=getattr(spec, "queue_s", default_queue),
        timeout_s=getattr(spec, "timeout_s", 600),
    )
    for key in ("family", "size_band", "run_id", "expected_gib", "estimate_s"):
        value = getattr(spec, key, None)
        if value is not None:
            fields[key] = value
    return fields


def numeric(values, keys):
    return {
        k: v for k, v in values.items()
        if k in keys and (v is None or (type(v) in (int, float) and -2**64 < v < 2**64))
    }


def project(row):
    """Allowlist names and types recursively, including partial admission snapshots."""
    out = numeric(row, NUMBERS)
    for key in FLAGS & row.keys():
        if type(row[key]) is bool or row[key] is None:
            out[key] = row[key]
    for key, options in ENUMS.items():
        if isinstance(row.get(key), str) and row[key] in options:
            out[key] = row[key]
    for key in ("team", "family", "size_band", "job_id", "attempt_id", "run_id", "scope"):
        rule = SCOPE if key == "scope" else IDENTIFIER if key.endswith("_id") else LABEL
        if isinstance(row.get(key), str) and rule.fullmatch(row[key]):
            out[key] = row[key]
    limits = row.get("cpu_limits_percent")
    if isinstance(limits, list):
        out["cpu_limits_percent"] = [v for v in limits[:16] if type(v) is int and 0 < v < 2**64]
    for key in ("wait_by_reason_s", "attempts_by_reason"):
        if isinstance(row.get(key), dict):
            out[key] = numeric(row[key], BLOCKERS)
    for key in ("admission", "last_blocked"):
        value = row.get(key)
        if not isinstance(value, dict):
            continue
        snapshot = numeric(value, SNAPSHOT)
        if isinstance(value.get("other_winner"), bool):
            snapshot["other_winner"] = value["other_winner"]
        if isinstance(value.get("blocker"), str) and value["blocker"] in BLOCKERS:
            snapshot["blocker"] = value["blocker"]
        if value.get("memory_reason") in ("small_job", "pressure", "pool_commitment",
                                         "light_reserve", "host_headroom", "contention", "exact", "full"):
            snapshot["memory_reason"] = value["memory_reason"]
        out[key] = snapshot
    if out.get("event") == "deferred":
        out.update(child_started=False, termination="deferred")
    out["event_version"] = 1
    out["utc"] = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
    return out


def append_locked(stream, row):
    """One writer owns this a+b stream. Quarantine a torn tail before the next event."""
    data = json.dumps(project(row), separators=(",", ":"), allow_nan=False).encode("ascii")
    if stream.seek(0, 2):
        stream.seek(-1, 2)
        if stream.read(1) != b"\n":
            data = b"\n" + data
    stream.write(data + b"\n")
    stream.flush()


def scope_stats(scope):
    """Keep surviving counters if a cgroup disappears between reads."""
    stats = {}
    for file, names in (
        ("cpu.stat", {"usage_usec": "cpu_us", "user_usec": "user_us", "system_usec": "system_us",
                      "nr_throttled": "nr_throttled", "throttled_usec": "throttled_us"}),
        ("memory.events", {"high": "high_events", "oom_kill": "oom_kills"}),
        ("memory.peak", {"": "peak_bytes"}),
        ("pids.peak", {"": "peak_tasks"}),
    ):
        try:
            lines = (scope / file).read_text(encoding="ascii").splitlines()
        except (OSError, UnicodeError):
            continue
        for line in lines:
            key, _, value = line.rpartition(" ")
            if key in names and value.isdecimal() and len(value) <= 20:
                stats[names[key]] = int(value)
    return stats


def termination(row, rc):
    if row.get("reason") == "memory-thrash":
        return "memory-thrash"
    if row.get("child_started") is False:
        return "infrastructure"
    if row.get("oom_kills", 0) and rc != 0:
        return "oom"
    if row.get("child_started") is True:
        if rc == 0:
            return "completed"
        if rc == 124:
            return "timeout-or-status"
    return "unknown"
