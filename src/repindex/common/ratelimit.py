"""One bounded per-client rate limiter for the score API and the MCP endpoint.

The score API used a `defaultdict(deque)` that was never pruned: 200,000 distinct
client addresses retained ~176 MB (883 B each), so roughly one million IPv6 sources
would exhaust the 1 GiB Cloud Run instance (security remediation N1). The MCP
endpoint already had a bounded table but its eviction cleared every counter when the
cap was reached.

This module keeps the shared behaviour in one place:

* the table is capped at `max_keys` and evicts the least-recently-used client first,
  so memory is bounded no matter how many distinct clients arrive;
* buckets older than the window are swept periodically;
* IPv6 clients are keyed by their /64 network. A single upstream usually controls a
  /64, and counting each of its 2^64 addresses separately defeats the limit.

A limit of zero (or less) disables the limiter, which is the documented test switch.
"""

from __future__ import annotations

import ipaddress
import time
from collections import OrderedDict, deque
from collections.abc import Callable

DEFAULT_MAX_KEYS = 50_000
_SWEEP_EVERY = 4_096


def client_key(client: str) -> str:
    """Normalise one client address into the limiter key.

    IPv6 is keyed by /64 because one host normally owns the whole prefix. Anything
    that is not an IP literal (for example Starlette's `testclient`) is used as-is.
    """
    value = client.strip()
    try:
        address = ipaddress.ip_address(value)
    except ValueError:
        return value
    if address.version == 6:
        return str(ipaddress.ip_network(f"{address}/64", strict=False))
    return str(address)


class BucketLimiter:
    """Sliding-window hit counter with a bounded, LRU-evicted key table."""

    def __init__(
        self,
        *,
        limit: int,
        window_seconds: float = 60.0,
        max_keys: int = DEFAULT_MAX_KEYS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if max_keys <= 0:
            raise ValueError("max_keys must be positive")
        self.limit = limit
        self.window_seconds = window_seconds
        self.max_keys = max_keys
        self._clock = clock
        self._hits: OrderedDict[str, deque[float]] = OrderedDict()
        self._calls = 0

    def allow(self, client: str, *, now: float | None = None) -> bool:
        """Record a request for `client`; False means the window is full."""
        if self.limit <= 0:
            return True
        key = client_key(client)
        at = self._clock() if now is None else now

        bucket = self._hits.get(key)
        if bucket is None:
            bucket = deque()
            self._hits[key] = bucket
        else:
            self._hits.move_to_end(key)

        while bucket and at - bucket[0] > self.window_seconds:
            bucket.popleft()

        if len(bucket) >= self.limit:
            # A refused request does not consume a slot. It has already refreshed the
            # key's recency, so an active client is not evicted while quiet buckets
            # are still in the table.
            return False

        bucket.append(at)
        self._calls += 1
        self._evict(now=at)
        return True

    def _evict(self, *, now: float) -> None:
        """Keep the table under `max_keys`, preferring stale buckets."""
        if self._calls % _SWEEP_EVERY == 0:
            cutoff = now - self.window_seconds
            stale = [
                key
                for key, bucket in self._hits.items()
                if not bucket or bucket[-1] <= cutoff
            ]
            for key in stale:
                del self._hits[key]
        # OrderedDict preserves insertion/use order; popitem(last=False) is the LRU
        # key. This runs at most once per new client, so the table never exceeds the
        # cap even when every request comes from a different address.
        while len(self._hits) > self.max_keys:
            self._hits.popitem(last=False)

    def clear(self) -> None:
        self._hits.clear()
        self._calls = 0

    def __len__(self) -> int:
        return len(self._hits)
