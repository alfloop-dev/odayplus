"""The one Intake snapshot freshness rule: registry policy, observed time, DB clock."""

import re
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from apps.api.app.routes.canonical_intakes import CanonicalIntakeSnapshotFreshness
from modules.listing.application.native_intake_source_freshness import (
    SOURCE_FRESHNESS_RULE_VERSION,
    evaluate_snapshot_freshness,
)

ROOT = Path(__file__).resolve().parents[2]
NOW = datetime(2026, 12, 21, 12, 0, tzinfo=UTC)
HOUR, DAY = 3600, 86_400


def source(max_age=None, policy=None, *, source_id="synthetic-feed", version=4):
    return {"source_id": source_id, "version": version,
            "freshness_policy_version": policy, "freshness_max_age_seconds": max_age}


def evaluate(registry, observed, stored=None, now=NOW, source_id="synthetic-feed"):
    result = evaluate_snapshot_freshness(registry, source_id=source_id, observed_at=observed,
        stored_at=observed if stored is None else stored, evaluated_at=now)
    # Every result is also a valid API record; the route adds nothing.
    CanonicalIntakeSnapshotFreshness.model_validate(vars(result))
    return result


@pytest.mark.parametrize("max_age,age,verdict", [
    (HOUR, timedelta(minutes=59), "FRESH"),
    (HOUR, timedelta(hours=2), "STALE"),
    (7 * DAY, timedelta(hours=2), "FRESH"),
    (7 * DAY, timedelta(days=8), "STALE"),
    (30 * DAY, timedelta(days=8), "FRESH"),
])
def test_sources_with_different_update_cycles_get_their_own_verdict(max_age, age, verdict):
    result = evaluate(source(max_age, "cadence-v1"), NOW - age)
    assert (result.verdict, result.reason_code) == (verdict, "WITHIN_MAX_AGE" if verdict == "FRESH" else "MAX_AGE_EXCEEDED")
    assert result.basis == "observed_at" and result.basis_at == NOW - age
    assert result.stale_after == NOW - age + timedelta(seconds=max_age)
    assert (result.policy_version, result.max_age_seconds, result.source_policy_version) == ("cadence-v1", max_age, 4)
    assert result.rule_version == SOURCE_FRESHNESS_RULE_VERSION


def test_the_same_age_is_fresh_or_stale_only_by_the_declared_policy():
    observed = NOW - timedelta(hours=30)
    assert evaluate(source(HOUR, "hourly-v1"), observed).verdict == "STALE"
    assert evaluate(source(7 * DAY, "weekly-v1"), observed).verdict == "FRESH"


def test_just_updated_is_fresh_and_the_bound_itself_is_stale():
    assert evaluate(source(HOUR, "v1"), NOW).verdict == "FRESH"
    assert evaluate(source(HOUR, "v1"), NOW - timedelta(seconds=HOUR) + timedelta(microseconds=1)).verdict == "FRESH"
    exact = evaluate(source(HOUR, "v1"), NOW - timedelta(seconds=HOUR))
    assert (exact.verdict, exact.stale_after) == ("STALE", NOW)


@pytest.mark.parametrize("registry,reason", [
    (source(), "SOURCE_FRESHNESS_POLICY_UNDEFINED"),
    (None, "SOURCE_FRESHNESS_POLICY_UNAVAILABLE"),
    ({"source_id": "synthetic-feed", "version": 4}, "SOURCE_FRESHNESS_POLICY_UNAVAILABLE"),
    (source(HOUR, "v1", source_id="other-feed"), "SOURCE_FRESHNESS_POLICY_UNAVAILABLE"),
    (source(HOUR, None), "SOURCE_FRESHNESS_POLICY_INVALID"),
    (source(None, "v1"), "SOURCE_FRESHNESS_POLICY_INVALID"),
    (source(0, "v1"), "SOURCE_FRESHNESS_POLICY_INVALID"),
    (source(-HOUR, "v1"), "SOURCE_FRESHNESS_POLICY_INVALID"),
    (source(True, "v1"), "SOURCE_FRESHNESS_POLICY_INVALID"),
    (source(float(HOUR), "v1"), "SOURCE_FRESHNESS_POLICY_INVALID"),
    (source(HOUR, " "), "SOURCE_FRESHNESS_POLICY_INVALID"),
    (source(HOUR, "v1", version=0), "SOURCE_FRESHNESS_POLICY_INVALID"),
])
def test_missing_or_invalid_policy_is_unknown_never_a_default_age(registry, reason):
    # Two years old and just observed: no policy may still read as fresh or stale.
    for observed in (NOW, NOW - timedelta(days=730)):
        result = evaluate(registry, observed)
        assert (result.verdict, result.reason_code) == ("UNKNOWN", reason)
        assert result.basis_at == observed and result.stale_after is None
        assert result.policy_version is None and result.max_age_seconds is None


@pytest.mark.parametrize("observed,stored,reason", [
    (NOW - timedelta(minutes=5), NOW - timedelta(minutes=10), "SNAPSHOT_OBSERVATION_TIME_INVALID"),
    (datetime(2026, 12, 21, 11, 0), NOW, "SNAPSHOT_OBSERVATION_TIME_INVALID"),
    ("not-a-time", NOW, "SNAPSHOT_OBSERVATION_TIME_INVALID"),
    (None, NOW, "SNAPSHOT_OBSERVATION_TIME_INVALID"),
    (NOW + timedelta(minutes=1), NOW + timedelta(minutes=1), "SNAPSHOT_OBSERVATION_TIME_IN_FUTURE"),
])
def test_wrong_times_are_unknown_even_with_a_policy(observed, stored, reason):
    result = evaluate(source(30 * DAY, "v1"), observed, stored)
    assert (result.verdict, result.reason_code, result.stale_after) == ("UNKNOWN", reason, None)


def test_the_database_evaluation_time_is_required():
    with pytest.raises(ValueError):
        evaluate_snapshot_freshness(source(HOUR, "v1"), source_id="synthetic-feed", observed_at=NOW,
                                    stored_at=NOW, evaluated_at=datetime(2026, 12, 21, 12, 0))


def test_api_record_refuses_a_verdict_that_disagrees_with_its_policy():
    fresh = vars(evaluate(source(HOUR, "v1"), NOW))
    for damage in ({"verdict": "UNKNOWN"}, {"stale_after": NOW}, {"policy_version": None},
                   {"verdict": "FRESH", "reason_code": "SOURCE_FRESHNESS_POLICY_UNDEFINED", "policy_version": None,
                    "max_age_seconds": None, "stale_after": None}):
        with pytest.raises(ValueError):
            CanonicalIntakeSnapshotFreshness.model_validate({**fresh, **damage})


@pytest.mark.parametrize("source_id,days", [("SRC-591", 7), ("SRC-RAKUYA", 7), ("SRC-HOUSEFUN", 7), ("SRC-BROKER", 14)])
def test_declared_periods_are_fresh_until_the_bound_and_stale_at_it(source_id, days):
    from product_ops.migrations.assisted_listing_intake.migrate import (
        SOURCE_FRESHNESS_MAX_AGE_SECONDS,
        SOURCE_FRESHNESS_POLICY_VERSION,
    )

    max_age = SOURCE_FRESHNESS_MAX_AGE_SECONDS[source_id]
    assert max_age == days * DAY
    registry = source(max_age, SOURCE_FRESHNESS_POLICY_VERSION, source_id=source_id)
    bound = NOW - timedelta(days=days)
    assert evaluate(registry, bound + timedelta(microseconds=1), source_id=source_id).verdict == "FRESH"
    assert evaluate(registry, bound, source_id=source_id).verdict == "STALE"


def test_migration_and_registration_declare_the_same_periods():
    from product_ops.migrations.assisted_listing_intake.migrate import (
        SOURCE_FRESHNESS_MAX_AGE_SECONDS,
        SOURCE_FRESHNESS_POLICY_VERSION,
    )

    sql = (ROOT / "infra/db/migrations/000042_intake_source_freshness_policy.sql").read_text()
    declared = {name: int(seconds) for name, seconds in re.findall(r"\('(SRC-[A-Z0-9-]+)',\s*(\d+)\)", sql)}
    assert declared == SOURCE_FRESHNESS_MAX_AGE_SECONDS
    assert set(re.findall(r"'(intake-source-freshness-[^']+)'", sql)) == {SOURCE_FRESHNESS_POLICY_VERSION}


def test_no_fixed_24_hour_rule_or_client_helper_returns():
    rule = (ROOT / "modules/listing/application/native_intake_source_freshness.py").read_text()
    assert "86400" not in rule and "86_400" not in rule and "hours=24" not in rule
    intake_ui = ROOT / "apps/web/features/operator/network/intake"
    assert not (intake_ui / "intakeFreshness.ts").exists()
    for path in intake_ui.rglob("*.ts*"):
        text = path.read_text()
        assert "isSnapshotStale" not in text and "24 * 60 * 60" not in text, path
    patch = (ROOT / "docs/data/ODAY_PLUS_ASSISTED_LISTING_INTAKE_SOURCE_FRESHNESS_PATCH.sql").read_bytes()
    assert patch == (ROOT / "infra/db/migrations/000041_native_intake_source_freshness.sql").read_bytes()
    ddl = b"\n".join(line for line in patch.splitlines() if not line.lstrip().startswith(b"--"))
    assert b"DEFAULT" not in ddl.upper()
