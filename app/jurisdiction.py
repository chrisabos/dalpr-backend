"""Per-jurisdiction policy hooks.

Rules are keyed by jurisdiction code (e.g. US state "CA"); unspecified keys fall
back to "default". Supported keys:
  allow_collection  bool   accept sightings captured here
  allow_sale        bool   sell sightings captured here
  retention_days    int    purge sightings captured here after N days
  allowed_purposes  list   purposes for which sightings captured here may be sold
  buyer_allowed     bool   buyers based here may purchase
  training_images   bool   keep photos captured here for training past retention (default: only where
                           retention_days isn't shorter than the default)
  tasking_allowed   bool   police taskings may be created by agencies here / matched on sightings captured here
  tasking_reasons   list   reason categories allowed (None = all platform reasons)
  tasking_sources   list   hotlist sources allowed (None = all platform sources)
  tasking_max_days  int    shorter maximum tasking duration for this state

Custom code checks can be registered with @register_check for rules that do not
fit the declarative shape (e.g. "requires warrant number for law_enforcement").
"""
from __future__ import annotations

from typing import Callable

from .config import settings

_DEFAULTS = {
    "allow_collection": True,
    "allow_sale": True,
    "retention_days": None,
    "allowed_purposes": None,  # None = any purpose approved for the buyer
    "buyer_allowed": True,
    "training_images": None,
    "tasking_allowed": True,
    "tasking_reasons": None,
    "tasking_sources": None,
    "tasking_max_days": None,
}

PurchaseCheck = Callable[[dict], str | None]  # returns a denial reason or None
_checks: dict[str, list[PurchaseCheck]] = {}


def register_check(jurisdiction: str):
    def deco(fn: PurchaseCheck):
        _checks.setdefault(jurisdiction.upper(), []).append(fn)
        return fn
    return deco


def rules_for(code: str | None, rules: dict | None = None) -> dict:
    rules = settings.jurisdiction_rules if rules is None else rules
    merged = dict(_DEFAULTS)
    merged.update({k: v for k, v in rules.get("default", {}).items() if not k.startswith("_")})
    if code:
        merged.update({k: v for k, v in rules.get(code.upper(), {}).items() if not k.startswith("_")})
    if merged["retention_days"] is None:
        merged["retention_days"] = settings.default_retention_days
    return merged


def can_collect(code: str) -> bool:
    return bool(rules_for(code)["allow_collection"])


def collection_blocked_codes(rules: dict | None = None) -> list[str]:
    rules = settings.jurisdiction_rules if rules is None else rules
    return sorted(k for k, v in rules.items()
                  if k != "default" and isinstance(v, dict) and v.get("allow_collection") is False)


def sale_denial(sighting_jurisdiction: str, buyer_jurisdiction: str, purpose: str, context: dict) -> str | None:
    """None if the sale of a sighting from `sighting_jurisdiction` is permitted."""
    r = rules_for(sighting_jurisdiction)
    if not r["allow_sale"]:
        return f"sale prohibited for data captured in {sighting_jurisdiction}"
    if r["allowed_purposes"] is not None and purpose not in r["allowed_purposes"]:
        return f"purpose '{purpose}' not permitted for data captured in {sighting_jurisdiction}"
    if not rules_for(buyer_jurisdiction)["buyer_allowed"]:
        return f"buyers in {buyer_jurisdiction} may not purchase"
    for code in {sighting_jurisdiction.upper(), buyer_jurisdiction.upper()}:
        for check in _checks.get(code, []):
            reason = check({**context, "purpose": purpose, "sighting_jurisdiction": sighting_jurisdiction,
                            "buyer_jurisdiction": buyer_jurisdiction})
            if reason:
                return reason
    return None


def all_purposes() -> set[str]:
    rules = settings.jurisdiction_rules
    out: set[str] = set()
    for v in rules.values():
        if isinstance(v, dict):
            out.update(v.get("allowed_purposes") or [])
    return out


# ---------------------------------------------------------------- police taskings

TaskingCheck = Callable[[dict], str | None]
_tasking_checks: dict[str, list[TaskingCheck]] = {}


def register_tasking_check(jurisdiction: str):
    """Custom per-state rule for taskings. ctx has stage ("create" or "match"), reason, source,
    days, agency_jurisdiction and, at match time, sighting_jurisdiction. Return a denial reason or None."""
    def deco(fn: TaskingCheck):
        _tasking_checks.setdefault(jurisdiction.upper(), []).append(fn)
        return fn
    return deco


def _run_tasking_checks(codes, ctx) -> str | None:
    for code in codes:
        for check in _tasking_checks.get(code.upper(), []):
            reason = check(ctx)
            if reason:
                return reason
    return None


def _tasking_rule_denial(code: str, reason: str, source: str) -> str | None:
    r = rules_for(code)
    if not r["tasking_allowed"]:
        return f"police taskings not permitted in {code}"
    if r["tasking_reasons"] is not None and reason not in r["tasking_reasons"]:
        return f"tasking reason '{reason}' not permitted in {code}"
    if r["tasking_sources"] is not None and source not in r["tasking_sources"]:
        return f"hotlist source '{source}' not permitted in {code}"
    return None


def tasking_create_denial(agency_jurisdiction: str, reason: str, source: str, days: int) -> str | None:
    denial = _tasking_rule_denial(agency_jurisdiction, reason, source)
    if denial:
        return denial
    max_days = rules_for(agency_jurisdiction)["tasking_max_days"]
    if max_days is not None and days > max_days:
        return f"taskings in {agency_jurisdiction} may last at most {max_days} days"
    return _run_tasking_checks([agency_jurisdiction], {
        "stage": "create", "reason": reason, "source": source, "days": days,
        "agency_jurisdiction": agency_jurisdiction})


def tasking_match_denial(sighting_jurisdiction: str, agency_jurisdiction: str, reason: str, source: str) -> str | None:
    """Can a sighting captured in `sighting_jurisdiction` be reported to this agency?"""
    r = rules_for(sighting_jurisdiction)
    if not r["allow_sale"]:
        return f"sharing prohibited for data captured in {sighting_jurisdiction}"
    if r["allowed_purposes"] is not None and "law_enforcement" not in r["allowed_purposes"]:
        return f"law_enforcement use not permitted for data captured in {sighting_jurisdiction}"
    denial = _tasking_rule_denial(sighting_jurisdiction, reason, source)
    if denial:
        return denial
    return _run_tasking_checks({sighting_jurisdiction.upper(), agency_jurisdiction.upper()}, {
        "stage": "match", "reason": reason, "source": source,
        "sighting_jurisdiction": sighting_jurisdiction, "agency_jurisdiction": agency_jurisdiction})
