"""Regression tests for security remediation N1: bound the rate-limiter memory.

The API used an unbounded `defaultdict(deque)`: 200,000 distinct clients retained
~176 MB (883 B each), so roughly one million IPv6 sources would exhaust a 1 GiB
instance. The limiter is now shared with the MCP endpoint, capped, LRU-evicted and
keys IPv6 clients by /64.
"""

from __future__ import annotations

from repindex.common.ratelimit import BucketLimiter, client_key


def test_200k_unique_clients_stay_under_the_cap() -> None:
    limiter = BucketLimiter(limit=3_000, max_keys=50_000)

    for index in range(200_000):
        assert limiter.allow(f"198.51.100.{index}")

    assert len(limiter) <= 50_000


def test_a_capped_table_never_exceeds_max_keys() -> None:
    limiter = BucketLimiter(limit=10, max_keys=2)

    for index in range(100):
        assert limiter.allow(f"198.51.100.{index}")
        assert len(limiter) <= 2


def test_the_per_client_limit_is_still_enforced() -> None:
    limiter = BucketLimiter(limit=2)

    assert limiter.allow("203.0.113.9")
    assert limiter.allow("203.0.113.9")
    assert not limiter.allow("203.0.113.9")
    assert limiter.allow("203.0.113.10")


def test_zero_disables_the_limiter() -> None:
    limiter = BucketLimiter(limit=0)

    for _ in range(1_000):
        assert limiter.allow("203.0.113.9")


def test_ipv6_clients_are_keyed_by_64() -> None:
    limiter = BucketLimiter(limit=1)

    assert limiter.allow("2001:db8:1:2::1")
    # A different address in the same /64 shares the bucket.
    assert not limiter.allow("2001:db8:1:2::ffff")
    # A different /64 is independent.
    assert limiter.allow("2001:db8:1:3::1")


def test_client_key_leaves_non_ip_values_alone() -> None:
    assert client_key("testclient") == "testclient"
    assert client_key("192.0.2.7") == "192.0.2.7"
    assert client_key("2001:db8::1") == "2001:db8::/64"


def test_windows_expire() -> None:
    clock = [0.0]
    limiter = BucketLimiter(limit=1, window_seconds=60.0, clock=lambda: clock[0])

    assert limiter.allow("192.0.2.7")
    assert not limiter.allow("192.0.2.7")
    clock[0] = 61.0
    assert limiter.allow("192.0.2.7")
