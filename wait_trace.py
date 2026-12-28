"""Bounded, ticket-local wait accounting. No queue identifiers leave this module."""

from collections import Counter
import time


REASONS = frozenset((
    "queue", "lock", "sampling", "pressure", "slots", "tasks", "cpu",
    "pool_commitment", "host_headroom", "light_reserve", "ready", "unknown",
))
# A suspended waiter cannot know which constraint held beyond the longest poll.
MAX_POLL_S = 2.1


def snapshot(request, caps, reservations, free, reserve, pool, protected, tasks, task_cap):
    if request is None:
        return {"blocker": "unknown"}
    growth = sum(max(0, limit - used) for limit, used in reservations)
    return dict(
        blocker="queue",  # Unless selection reaches this ticket.
        other_winner=False,
        floor_gib=request.floor,
        target_gib=request.wanted,
        grant_gib=0,
        committed_bytes=sum(limit for limit, _ in reservations),
        protected_bytes=protected,
        pool_limit_bytes=pool,
        host_room_bytes=free - reserve - growth,
        tasks=tasks,
        task_cap=task_cap,
        regular_cap=caps[0],
        light_cap=caps[1],
        total_cap=caps[2],
    )


def memory_blocker(decision, floor_bytes):
    """Test the floor without protection first, with pool first in a tie."""
    pool_room = decision["pool_limit_bytes"] - decision["committed_bytes"]
    if pool_room < floor_bytes:
        return "pool_commitment"
    if decision["host_room_bytes"] < floor_bytes:
        return "host_headroom"
    if min(pool_room, decision["host_room_bytes"]) - decision["protected_bytes"] < floor_bytes:
        return "light_reserve"
    return "unknown"


class WaitTrace:
    """Charge intervals to the previous observation and emit only at the boundary."""

    def __init__(self, begin, row):
        self.begin = self.last = begin
        self.row = row
        self.reason = "unknown"
        self.seconds = Counter()
        self.attempts = Counter()
        self.end = None
        self.launching = False

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        # Preserve a partial trace if interrupted during polling or scope creation.
        if self.end is None:
            self.finish()
        elif self.launching and "launch_s" not in self.row:
            self.launched()

    def _advance(self, now):
        elapsed = now - self.last
        if self.reason != "sampling" and elapsed > MAX_POLL_S:
            self.seconds["unknown"] += elapsed - MAX_POLL_S
            elapsed = MAX_POLL_S
        self.seconds[self.reason] += elapsed
        self.last = now

    def start_attempt(self):
        self._advance(time.monotonic())
        self.reason = "sampling"

    def observe(self, reason):
        self._advance(time.monotonic())
        self.reason = reason if reason in REASONS else "unknown"
        self.attempts[self.reason] += 1

    def finish(self, start=None):
        self.launching = start is not None
        self.end = time.monotonic() if start is None else start
        self._advance(self.end)
        if self.reason == "sampling":  # interrupted in an unfinished poll
            self.attempts["sampling"] += 1
        self.row.update(
            wait_s=round(self.end - self.begin, 3),
            wait_by_reason_s={k: round(v, 6) for k, v in self.seconds.items()},
            wait_attempts=sum(self.attempts.values()),
            attempts_by_reason=dict(self.attempts),
        )

    def launched(self):
        self.row["launch_s"] = round(time.monotonic() - self.end, 6)
