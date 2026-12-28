"""Versioned job requests. Parsing has no dependency on a live worker."""

from dataclasses import asdict, dataclass, fields, replace
import json
import re


MAX_BYTES = 4096
# Syntax bound for remote offers and plan diagnostics, never a host grant.
MAX_REQUEST_GIB = 2**31 - 1
LABEL = re.compile(r"[a-z0-9][a-z0-9_-]{0,23}")
IDENTIFIER = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")


@dataclass(frozen=True)
class JobSpec:
    kind: str
    team: str
    priority: str
    memory_min_gib: int
    memory_gib: int
    queue_s: int
    cpu_min: int = 1
    cpu_preferred: int = 1
    cpu_max: int = 1
    mode: str = "serial"
    timeout_s: int = 600
    expected_gib: int | None = None
    estimate_s: int | None = None
    family: str | None = None
    size_band: str | None = None
    job_id: str | None = None
    attempt_id: str | None = None
    run_id: str | None = None
    version: int = 1
    small_job: bool = False

    @property
    def known_small(self):
        return (self.small_job and self.kind == "normal" and self.family is not None
                and self.expected_gib == 1)

    def to_dict(self):
        """Resolved values for a ticket, independent of the reader's environment."""
        data = {k: v for k, v in asdict(self).items() if v is not None}
        if not self.small_job:
            del data["small_job"]
        data["class"] = data.pop("kind")
        return data


_FIELDS = {f.name for f in fields(JobSpec)} - {"kind"} | {"class"}


def _unique(pairs):
    data = dict(pairs)
    if len(data) != len(pairs):
        raise ValueError("duplicate job field")
    return data


def parse_job(raw, *, auto_class="normal", max_job_gib=20, env=None):
    """Resolve one v1 JSON object. Only the submitter passes legacy settings."""
    if type(max_job_gib) is not int or max_job_gib < 1:
        raise ValueError("no usable memory for this job")
    if not isinstance(raw, str) or len(raw.encode("utf-8")) > MAX_BYTES:
        raise ValueError("OS_CHECK_JOB must be a JSON object of at most 4096 bytes")
    try:
        data = json.loads(raw, object_pairs_hook=_unique)
    except (ValueError, RecursionError):
        raise ValueError("invalid or duplicate OS_CHECK_JOB JSON") from None
    if not isinstance(data, dict) or data.keys() - _FIELDS:
        raise ValueError("expected a job object with only supported fields")
    if env is None:
        env = {}

    def integer(key, default, low, high):
        value = data.get(key, default)
        if type(value) is not int or not low <= value <= high:
            raise ValueError(f"{key} must be an integer in {low}..{high}")
        return value

    def label(key, default=None, pattern=LABEL):
        value = data.get(key, default)
        if not isinstance(value, str) or not pattern.fullmatch(value):
            raise ValueError(f"invalid {key}")
        return value

    integer("version", None, 1, 1)
    kind = data.get("class", env.get("OS_CHECK_CLASS", "auto"))
    if kind == "auto":
        kind = auto_class
    if kind not in ("light", "normal", "heavy"):
        raise ValueError("invalid job class")
    team = label("team", env.get("OS_CHECK_TEAM", "default"))
    priority = data.get("priority", env.get("OS_CHECK_PRIORITY", "standard"))
    if priority not in ("standard", "joint"):
        raise ValueError("invalid job priority")

    cpu_min = integer("cpu_min", 1, 1, 65536)
    preferred = integer("cpu_preferred", cpu_min, cpu_min, 65536)
    cpu_max = integer("cpu_max", preferred, preferred, 65536)
    mode = data.get("mode", "workers" if cpu_max > 1 else "serial")
    if mode not in ("serial", "workers", "threads") or (mode == "serial" and cpu_max > 1):
        raise ValueError("invalid mode for CPU range")

    implicit_memory = False
    if "memory_gib" in data:
        target = integer("memory_gib", None, 1, max_job_gib)
        floor = integer("memory_min_gib", target, 1, target)
    elif "memory_min_gib" in data:
        raise ValueError("memory_min_gib requires memory_gib")
    else:
        hint = env.get("OS_CHECK_MEMORY_GIB", env.get("OS_W2_MEMORY_GIB"))
        if hint is not None:
            if not hint.isdecimal() or len(hint) > 16 or not 1 <= int(hint) <= max_job_gib:
                raise ValueError("invalid memory environment setting")
            target = floor = int(hint)
        else:
            implicit_memory = True
            target = min({"light": 2, "normal": 8, "heavy": 20}[kind], max_job_gib)
            floor = min(4, target)
    if kind == "light" and (target > 4 or cpu_max > 1):
        kind = "normal"

    extra = {}
    for key in ("family", "size_band", "job_id", "attempt_id", "run_id"):
        if key in data:
            extra[key] = label(key, pattern=IDENTIFIER if key.endswith("_id") else LABEL)
    if "expected_gib" in data:
        extra["expected_gib"] = integer("expected_gib", None, 1, target)
    if "estimate_s" in data:
        extra["estimate_s"] = integer("estimate_s", None, 1, 86400)
    small_job = data.get("small_job", False)
    if type(small_job) is not bool:
        raise ValueError("small_job must be a boolean")
    spec = JobSpec(
        kind=kind,
        small_job=small_job,
        team=team,
        priority=priority,
        cpu_min=cpu_min,
        cpu_preferred=preferred,
        cpu_max=cpu_max,
        mode=mode,
        memory_min_gib=floor,
        memory_gib=target,
        queue_s=integer("queue_s", 240 if kind == "light" else 480, 0, 86400),
        timeout_s=integer("timeout_s", 600, 1, 86400),
        **extra,
    )
    if implicit_memory and spec.known_small:
        return replace(spec, memory_min_gib=min(2, target))
    return spec
