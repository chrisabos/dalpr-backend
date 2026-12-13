"""Payment provider interface.

Production: implement with Stripe (PaymentIntents to charge buyers; Connect
Express accounts + Transfers to pay contributors). FakeProvider is used locally
and in tests; it is deterministic and idempotent.
"""
from __future__ import annotations

import hashlib
from typing import Protocol


class PaymentError(Exception):
    pass


class PaymentProvider(Protocol):
    def charge(self, *, customer_ref: str, amount_cents: int, idempotency_key: str, description: str) -> str: ...
    def refund(self, *, charge_ref: str, amount_cents: int) -> str: ...
    def transfer(self, *, destination_account: str, amount_cents: int, idempotency_key: str) -> str: ...


class FakeProvider:
    def __init__(self):
        self.charges: dict[str, int] = {}
        self.transfers: dict[str, int] = {}
        self.fail_next_charge = False

    def _ref(self, prefix: str, key: str) -> str:
        return f"{prefix}_{hashlib.sha256(key.encode()).hexdigest()[:20]}"

    def charge(self, *, customer_ref, amount_cents, idempotency_key, description):
        if self.fail_next_charge:
            self.fail_next_charge = False
            raise PaymentError("card_declined")
        ref = self._ref("ch", f"{customer_ref}:{idempotency_key}")
        self.charges[ref] = amount_cents
        return ref

    def refund(self, *, charge_ref, amount_cents):
        return self._ref("re", charge_ref)

    def transfer(self, *, destination_account, amount_cents, idempotency_key):
        ref = self._ref("tr", idempotency_key)
        self.transfers[ref] = amount_cents
        return ref


provider: PaymentProvider = FakeProvider()
