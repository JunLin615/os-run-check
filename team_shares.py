"""Weighted dominant shares of live reservations for the shared account."""

from dataclasses import dataclass
import json

from job_spec import LABEL


def parse_weights(env):
    """Canonical policy identity. No weights retains the original lane rotation."""
    raw = env.get("OS_CHECK_TEAM_WEIGHTS")
    if raw is None:
        return ()

    def unique(pairs):
        if len(pairs) != len(dict(pairs)):
            raise ValueError("duplicate team")
        return dict(pairs)

    try:
        weights = json.loads(raw, object_pairs_hook=unique) if len(raw) <= 4096 else None
    except (ValueError, RecursionError):
        raise ValueError("invalid OS_CHECK_TEAM_WEIGHTS JSON") from None
    if not isinstance(weights, dict) or not 1 <= len(weights) <= 64:
        raise ValueError("OS_CHECK_TEAM_WEIGHTS requires 1..64 teams")
    for team, weight in weights.items():
        if not LABEL.fullmatch(team) or type(weight) is not int or not 1 <= weight <= 100:
            raise ValueError("invalid team or weight outside 1..100")
    return tuple(sorted(weights.items()))


@dataclass
class Usage:
    jobs: int = 0
    cpus: int = 0
    memory_bytes: int = 0

    def dominant(self, policy):
        return max(
            self.jobs / policy.caps[2],
            100 * self.cpus / policy.cpu_percent,
            self.memory_bytes / policy.pool_bytes,
        )


def shares(running, policy):
    """Borrow unused capacity. A completed job vanishes on the next snapshot."""
    usage = {}
    for job in running:
        team, _ = job
        total = usage.setdefault(team, Usage())
        total.jobs += 1
        total.cpus += getattr(job, "cpus", 1)
        total.memory_bytes += getattr(job, "memory_bytes", 0)
    weights = dict(policy.team_weights)
    return {team: total.dominant(policy) / weights.get(team, 1)
            for team, total in usage.items()}
