"""Counts recent uses in memory, to cap what visitors can cost. Each service runs once."""

import time
from collections import defaultdict, deque

_HOUR = 3600


class HourlyLimits:
    def __init__(self) -> None:
        self._recent: dict[str, deque[float]] = defaultdict(deque)

    def allow(self, limits: dict[str, int]) -> bool:
        """Count one use against every key, unless one of them has reached its limit."""
        now = time.monotonic()
        for key in list(self._recent):
            while self._recent[key] and now - self._recent[key][0] > _HOUR:
                self._recent[key].popleft()
            if not self._recent[key]:
                del self._recent[key]
        if any(len(self._recent.get(key, ())) >= most for key, most in limits.items()):
            return False
        for key in limits:
            self._recent[key].append(now)
        return True
