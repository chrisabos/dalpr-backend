"""Price and revenue split. Pure functions, integer cents, exact to the cent."""
from __future__ import annotations

from dataclasses import dataclass

from .config import Settings, settings as default_settings


@dataclass(frozen=True)
class Quote:
    price_cents: int
    platform_fee_cents: int
    contributor_pool_cents: int


def quote(s: Settings = default_settings) -> Quote:
    """Flat price per lookup (one sighting delivered)."""
    if s.lookups_free:
        return Quote(0, 0, 0)
    price = s.price_cents
    fee = max(s.platform_min_fee_cents, price * s.platform_take_rate_bps // 10_000)
    fee = min(fee, price)  # platform can never take more than the price
    return Quote(price, fee, price - fee)


def split(pool_cents: int, weights: dict[str, int]) -> dict[str, int]:
    """Split pool across contributors proportional to weight (sightings delivered).

    With one sighting per sale this pays the whole pool to its reporter; kept general
    in case a shared pool (e.g. corroborating reporters) is adopted later.
    Largest-remainder rounding so shares always sum exactly to the pool;
    ties broken by contributor id for determinism.
    """
    total = sum(weights.values())
    if pool_cents <= 0 or total <= 0:
        return {k: 0 for k in weights}
    base = {k: pool_cents * w // total for k, w in weights.items()}
    rem = pool_cents - sum(base.values())
    order = sorted(weights, key=lambda k: (-(pool_cents * weights[k] % total), k))
    for k in order[:rem]:
        base[k] += 1
    return base
