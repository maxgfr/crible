"""FR-002 / NFR-007 — the global rate budget as a rolling-window token bucket.

Default budget is 330 requests per rolling hour: ~10% headroom under the
~360 req/h Yahoo is known to tolerate. Staying under budget is a hard
constraint of the keyless design, not an optimisation.
"""

from __future__ import annotations

import time
from collections import deque
from typing import Callable

DEFAULT_CAPACITY = 330
DEFAULT_WINDOW_SECONDS = 3600


class TokenBucket:
    def __init__(
        self,
        capacity: int = DEFAULT_CAPACITY,
        window_seconds: float = DEFAULT_WINDOW_SECONDS,
        now: Callable[[], float] = time.monotonic,
    ) -> None:
        self.capacity = capacity
        self.window = window_seconds
        self._now = now
        self._stamps: deque[float] = deque()

    def _evict(self) -> None:
        horizon = self._now() - self.window
        while self._stamps and self._stamps[0] <= horizon:
            self._stamps.popleft()

    def try_acquire(self, n: int = 1) -> bool:
        """Atomically reserve ``n`` upstream requests (all or nothing)."""
        self._evict()
        if len(self._stamps) + n > self.capacity:
            return False
        stamp = self._now()
        for _ in range(n):
            self._stamps.append(stamp)
        return True

    def seconds_until_available(self, n: int = 1) -> float:
        """Seconds until ``n`` tokens can be acquired at once: the ``excess``
        oldest stamps must leave the window first. ``n`` above the capacity
        can never be served — a ValueError, not an endless wait."""
        if n > self.capacity:
            raise ValueError(f"{n} tokens can never fit a {self.capacity}-token budget")
        self._evict()
        excess = len(self._stamps) + n - self.capacity
        if excess <= 0:
            return 0.0
        return max(0.0, self._stamps[excess - 1] + self.window - self._now())

    def used_in_window(self) -> int:
        self._evict()
        return len(self._stamps)


def save_bucket(bucket: TokenBucket, path, wall_now: float | None = None) -> None:
    """Persist the rolling window as WALL-CLOCK stamps (monotonic origins do
    not survive a process boundary). Published with the dataset so chained
    CI runs resume the window instead of double-spending it (NFR-007)."""
    import json
    from pathlib import Path

    bucket._evict()
    wall = time.time() if wall_now is None else wall_now
    offset = wall - bucket._now()
    final = Path(path)
    # temp-then-rename: a crash mid-write must not truncate the saved window
    # (load_bucket reads a corrupt file as an empty bucket → double spend)
    tmp = final.with_name(f".tmp-{final.name}")
    tmp.write_text(
        json.dumps(
            {
                "window_seconds": bucket.window,
                "stamps": [round(s + offset, 3) for s in bucket._stamps],
            }
        )
    )
    tmp.rename(final)


def load_bucket(
    path,
    capacity: int = DEFAULT_CAPACITY,
    window_seconds: float = DEFAULT_WINDOW_SECONDS,
    now: Callable[[], float] = time.monotonic,
    wall_now: float | None = None,
) -> TokenBucket:
    """Rebuild a bucket from a saved state; stamps outside the window are
    dropped. A missing or corrupt file starts a fresh bucket — the state is
    an optimisation, never a gate."""
    import json
    from pathlib import Path

    bucket = TokenBucket(capacity=capacity, window_seconds=window_seconds, now=now)
    try:
        state = json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return bucket
    wall = time.time() if wall_now is None else wall_now
    offset = wall - bucket._now()
    horizon = wall - bucket.window
    stamps = state.get("stamps") if isinstance(state, dict) else None
    if not isinstance(stamps, list):
        return bucket
    # a stamp ahead of this clock counts as spent now: kept as it is, it would
    # hold the budget until its own date
    for stamp in sorted(min(s, wall) for s in stamps if isinstance(s, (int, float)) and s > horizon):
        bucket._stamps.append(stamp - offset)
    return bucket
