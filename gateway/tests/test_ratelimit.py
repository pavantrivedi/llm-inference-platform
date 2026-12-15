from app.ratelimit import TokenBucketLimiter


class Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


def test_allows_a_full_burst_then_blocks():
    clock = Clock()
    limiter = TokenBucketLimiter(60, clock=clock)
    assert all(limiter.allow("a")[0] for _ in range(60))
    allowed, retry_after = limiter.allow("a")
    assert not allowed
    assert 0 < retry_after <= 1.0


def test_refills_at_the_configured_rate():
    clock = Clock()
    limiter = TokenBucketLimiter(60, clock=clock)  # one per second
    for _ in range(60):
        limiter.allow("a")
    clock.now += 1.0
    assert limiter.allow("a")[0]
    assert not limiter.allow("a")[0]


def test_never_exceeds_capacity_after_idle():
    clock = Clock()
    limiter = TokenBucketLimiter(3, clock=clock)
    clock.now += 3600
    assert sum(limiter.allow("a")[0] for _ in range(10)) == 3


def test_memory_is_bounded():
    limiter = TokenBucketLimiter(10, clock=Clock(), max_clients=5)
    for i in range(50):
        limiter.allow(f"client-{i}")
    assert len(limiter._buckets) == 5
