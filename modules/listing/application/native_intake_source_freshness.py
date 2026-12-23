"""Classify one saved snapshot's observation age under its source's current policy.

``intake.source_registry`` owns each source's versioned freshness policy
(``freshness_policy_version``, ``freshness_max_age_seconds``). There is no
default maximum age: a source without a declared policy reads ``UNKNOWN``,
as do invalid policies and invalid or future observation times.

The verdict is read evidence only. It grants or revokes no source access and
never changes a recorded access decision; that stays with
``native_intake_source_policy_rules``, whose file digest is bound into queued
policy work and therefore is deliberately not edited for this display rule.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

SOURCE_FRESHNESS_RULE_VERSION = "native-source-freshness-v1"
SOURCE_FRESHNESS_POLICY_FIELDS = ("freshness_policy_version", "freshness_max_age_seconds")
# The registry INTEGER column bounds every declared maximum age.
_MAX_AGE_LIMIT_SECONDS = 2_147_483_647


@dataclass(frozen=True)
class NativeSourceFreshness:
    verdict: str
    reason_code: str
    rule_version: str
    basis: str
    basis_at: datetime | None
    stale_after: datetime | None
    policy_version: str | None
    max_age_seconds: int | None
    source_policy_version: int | None


def _aware(value) -> datetime | None:
    try:
        result = value if isinstance(value, datetime) else datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    return result if result.utcoffset() is not None else None


def evaluate_snapshot_freshness(source: dict | None, *, source_id: str, observed_at, stored_at,
                                evaluated_at: datetime) -> NativeSourceFreshness:
    """Return FRESH, STALE or UNKNOWN for one snapshot at the reader's database time.

    ``observed_at`` is the time basis. ``source`` is the current registry row of
    the snapshot's own source, or None when it cannot be read.
    """
    now = _aware(evaluated_at)
    if now is None:
        raise ValueError("An aware database evaluation time is required")
    basis_at = _aware(observed_at)
    stored = _aware(stored_at)

    def result(verdict, reason, *, basis=None, policy=None, max_age=None, row_version=None):
        return NativeSourceFreshness(
            verdict, reason, SOURCE_FRESHNESS_RULE_VERSION, "observed_at", basis,
            basis + timedelta(seconds=max_age) if basis is not None and max_age is not None else None,
            policy, max_age, row_version)

    if basis_at is None or stored is None or basis_at > stored:
        return result("UNKNOWN", "SNAPSHOT_OBSERVATION_TIME_INVALID")
    if basis_at > now:
        return result("UNKNOWN", "SNAPSHOT_OBSERVATION_TIME_IN_FUTURE", basis=basis_at)
    if (not isinstance(source, dict) or source.get("source_id") != source_id
            or any(key not in source for key in SOURCE_FRESHNESS_POLICY_FIELDS)):
        return result("UNKNOWN", "SOURCE_FRESHNESS_POLICY_UNAVAILABLE", basis=basis_at)
    row_version = source.get("version")
    row_version = row_version if type(row_version) is int and row_version >= 1 else None
    policy, max_age = source["freshness_policy_version"], source["freshness_max_age_seconds"]
    if policy is None and max_age is None:
        return result("UNKNOWN", "SOURCE_FRESHNESS_POLICY_UNDEFINED", basis=basis_at, row_version=row_version)
    if (row_version is None or not isinstance(policy, str) or not policy.strip() or len(policy) > 128
            or type(max_age) is not int or not 1 <= max_age <= _MAX_AGE_LIMIT_SECONDS):
        return result("UNKNOWN", "SOURCE_FRESHNESS_POLICY_INVALID", basis=basis_at, row_version=row_version)
    stale_after = basis_at + timedelta(seconds=max_age)
    verdict, reason = ("FRESH", "WITHIN_MAX_AGE") if now < stale_after else ("STALE", "MAX_AGE_EXCEEDED")
    return result(verdict, reason, basis=basis_at, policy=policy, max_age=max_age, row_version=row_version)
