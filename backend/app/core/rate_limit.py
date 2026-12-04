"""AnalytIQ Core - Bounded in-process sliding-window rate limiting.

Note: This rate limiter is process-local (in-memory) and designed for single-worker
or sticky-session deployments. Distributed multi-worker enforcement is deferred to
reverse-proxy or shared-store infrastructure during deployment (M8.3).
"""

import math
import threading
import time
from collections import deque

from fastapi import HTTPException, Request, status

from app.core.config import get_settings


class SlidingWindowRateLimiter:
    """Thread-safe, memory-bounded sliding-window rate limiter."""

    def __init__(self, max_keys: int = 10_000) -> None:
        self._max_keys = max(100, max_keys)
        self._buckets: dict[str, deque[float]] = {}
        self._lock = threading.Lock()

    def check_and_record(
        self,
        key: str,
        limit: int,
        window_seconds: int,
    ) -> None:
        """Record a request for `key` and raise HTTP 429 if `limit` is exceeded."""
        settings = get_settings()
        if not settings.rate_limit_enabled or limit <= 0 or window_seconds <= 0:
            return

        now = time.monotonic()
        cutoff = now - window_seconds

        with self._lock:
            if len(self._buckets) >= self._max_keys and key not in self._buckets:
                # Evict stale buckets first, then oldest entry if still full
                stale = [k for k, dq in self._buckets.items() if not dq or dq[-1] <= cutoff]
                for k in stale:
                    del self._buckets[k]
                if len(self._buckets) >= self._max_keys:
                    oldest_key = next(iter(self._buckets))
                    del self._buckets[oldest_key]

            dq = self._buckets.get(key)
            if dq is None:
                dq = deque()
                self._buckets[key] = dq

            while dq and dq[0] <= cutoff:
                dq.popleft()

            if len(dq) >= limit:
                retry_after = max(1, math.ceil(window_seconds - (now - dq[0])))
                raise HTTPException(
                    status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                    detail="Rate limit exceeded. Please retry later.",
                    headers={"Retry-After": str(retry_after)},
                )

            dq.append(now)

    def clear(self) -> None:
        """Reset all tracked buckets (used in isolated tests)."""
        with self._lock:
            self._buckets.clear()


rate_limiter = SlidingWindowRateLimiter()


def get_client_ip(request: Request) -> str:
    """Return the direct peer IP without trusting arbitrary client-supplied proxy headers."""
    if request.client and request.client.host:
        return request.client.host
    return "unknown"
