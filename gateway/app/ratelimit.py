"""Per-client token bucket rate limiter.

Each client gets a bucket that holds up to `capacity` requests and refills at
`capacity / 60` requests per second, so a client can burst briefly but cannot
exceed its requests-per-minute budget over time. State is in-process: with N
gateway replicas the effective limit is N x the configured value, which is the
documented trade-off for not running a shared store such as Redis.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from dataclasses import dataclass


@dataclass
class _Bucket:
    tokens: float
    updated: float


class TokenBucketLimiter:
    def __init__(
        self,
        requests_per_minute: int,
        clock: Callable[[], float] = time.monotonic,
        max_clients: int = 10_000,
    ) -> None:
        self.capacity = float(requests_per_minute)
        self.refill_per_second = requests_per_minute / 60.0
        self._clock = clock
        self._max_clients = max_clients
        self._buckets: dict[str, _Bucket] = {}
        self._lock = threading.Lock()

    def allow(self, client_id: str) -> tuple[bool, float]:
        """Return (allowed, retry_after_seconds)."""
        now = self._clock()
        with self._lock:
            bucket = self._buckets.get(client_id)
            if bucket is None:
                if len(self._buckets) >= self._max_clients:
                    # Bound memory: forget the stalest client.
                    stalest = min(self._buckets, key=lambda k: self._buckets[k].updated)
                    del self._buckets[stalest]
                bucket = _Bucket(tokens=self.capacity, updated=now)
                self._buckets[client_id] = bucket

            elapsed = max(0.0, now - bucket.updated)
            bucket.tokens = min(self.capacity, bucket.tokens + elapsed * self.refill_per_second)
            bucket.updated = now

            if bucket.tokens >= 1.0:
                bucket.tokens -= 1.0
                return True, 0.0
            return False, (1.0 - bucket.tokens) / self.refill_per_second
