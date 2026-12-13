import random

from app.config import Settings
from app.pricing import quote, split


def s(**kw):
    base = Settings()
    for k, v in kw.items():
        setattr(base, k, v)
    return base


def test_flat_price_default_split():
    q = quote(s(price_cents=800, platform_min_fee_cents=100, platform_take_rate_bps=2500))
    assert (q.price_cents, q.platform_fee_cents, q.contributor_pool_cents) == (800, 200, 600)


def test_min_fee_applies_on_low_price():
    q = quote(s(price_cents=300, platform_min_fee_cents=100, platform_take_rate_bps=2500))
    assert (q.platform_fee_cents, q.contributor_pool_cents) == (100, 200)


def test_fee_never_exceeds_price():
    q = quote(s(price_cents=50, platform_min_fee_cents=100))
    assert q.platform_fee_cents == 50 and q.contributor_pool_cents == 0


def test_lookback_never_exceeds_retention():
    assert s(purchase_lookback_days=30, default_retention_days=21).effective_lookback_days == 21
    assert s(purchase_lookback_days=7, default_retention_days=21).effective_lookback_days == 7


def test_single_reporter_gets_whole_pool():
    assert split(600, {"a": 1}) == {"a": 600}


def test_split_is_exact_and_proportional():
    assert split(100, {"a": 1, "b": 1, "c": 1}) == {"a": 34, "b": 33, "c": 33}
    assert split(1000, {"a": 3, "b": 1}) == {"a": 750, "b": 250}
    rng = random.Random(1)
    for _ in range(500):
        weights = {f"c{i}": rng.randint(1, 20) for i in range(rng.randint(1, 12))}
        pool = rng.randint(0, 100_000)
        out = split(pool, weights)
        assert sum(out.values()) == pool
        assert all(v >= 0 for v in out.values())
