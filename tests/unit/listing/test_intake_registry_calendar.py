from __future__ import annotations

from copy import deepcopy
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from uuid import UUID

import pytest

from modules.listing.application.assignment_sla import (
    AssignmentSlaService,
    InMemoryAssignmentRepository,
    InMemorySlaRepository,
)
from modules.listing.application.intake_registry_calendar import (
    RegistryBusinessCalendar,
)
from modules.listing.application.intake_workflow_bootstrap import IntakeWorkflowUnavailable
from modules.listing.domain.intake_states import (
    Actor,
    DenialCode,
    DomainValidationError,
    PrincipalRole,
    SlaInstanceAggregate,
    SlaPauseInterval,
    SlaState,
    TransitionContext,
)
from shared.auth import Role, Scope
from tests.intake_registry_fixture import (
    APPROVER,
    AT,
    CALENDAR_HORIZON,
    CALENDAR_ID,
    MANAGER,
    OWNER,
    POLICY_ID,
    TENANT,
    _calendar_row,
    _provider,
    _workflow_row,
)


def test_weekend_holiday_lunch_and_timezone_produce_registry_checkpoints():
    provider, _, _ = _provider()
    plan = provider.resolve_initial({"tenant_id": TENANT}, AT)
    assert plan.queue_key == "synthetic-queue"
    assert (
        plan.schedule.policy_version == POLICY_ID and plan.schedule.calendar_version == CALENDAR_ID
    )
    assert plan.schedule.started_at == AT
    assert plan.schedule.due_soon_at == datetime(2026, 10, 13, 1, 30, tzinfo=UTC)
    assert plan.schedule.due_at == datetime(2026, 10, 13, 2, 30, tzinfo=UTC)
    assert plan.schedule.breach_at == datetime(2026, 10, 13, 3, 30, tzinfo=UTC)
    calendar = RegistryBusinessCalendar.from_policy(_calendar_row(at=AT))
    assert calendar.working_duration_between(AT, plan.schedule.due_at) == timedelta(minutes=120)


@pytest.mark.parametrize("binding", [
    {" another-role ": "expansion_user"}, {"another-role": "unknown_role"},
    {"": "expansion_user"}, {"another-role": None},
    {" expansion-staff ": "expansion_user"},
])
def test_transfer_directory_rejects_malformed_additional_policy_binding(binding):
    policy = _workflow_row()
    params = deepcopy(policy.parameters)
    params["assignee_role_bindings"].update(binding)
    provider, _, _ = _provider(policy=replace(policy, parameters=params))
    scope = {"tenant_id": TENANT}
    schedule = provider.resolve_initial(scope, AT).schedule
    with pytest.raises(IntakeWorkflowUnavailable):
        provider.list_assignment_transfer_targets(
            scope, schedule, actor_id=MANAGER,
            current_owner_subject_id=OWNER, current_owner_role="expansion-staff",
        )


def test_transfer_directory_preserves_distinct_authorized_roles_for_same_account():
    policy = _workflow_row()
    params = deepcopy(policy.parameters)
    params["assignee_role_bindings"].update({
        "manager-recipient": "site_reviewer", "alternate-manager": "site_reviewer",
    })
    provider, _, _ = _provider(policy=replace(policy, parameters=params))
    scope = {"tenant_id": TENANT}
    schedule = provider.resolve_initial(scope, AT).schedule
    items = provider.list_assignment_transfer_targets(
        scope, schedule, actor_id=MANAGER,
        current_owner_subject_id=OWNER, current_owner_role="expansion-staff",
    )
    assert {(row["subject_id"], row["owner_role"]) for row in items} == {
        (MANAGER, "manager-recipient"), (MANAGER, "alternate-manager"),
    }


@pytest.mark.parametrize("account_id", [APPROVER, MANAGER, OWNER])
def test_assignment_registry_requires_explicit_scope_for_each_authority(account_id):
    provider, identities, _ = _provider()
    scope = {"tenant_id": TENANT}
    schedule = provider.resolve_initial(scope, AT).schedule
    identities._scopes.pop(UUID(account_id))
    error = IntakeWorkflowUnavailable if account_id == APPROVER else PermissionError
    with pytest.raises(error):
        provider.resolve_assignment(
            scope, schedule, actor_id=MANAGER, owner_subject_id=OWNER,
            owner_role="expansion-staff", requested_due_at=schedule.due_at,
            reason="Synthetic assignment must retain an explicit scope grant",
        )


def test_lunch_break_and_microseconds_are_not_counted_as_work():
    calendar = RegistryBusinessCalendar.from_policy(_calendar_row(at=AT))
    start = datetime(2026, 10, 9, 3, 59, 30, 123456, tzinfo=UTC)
    result = calendar.add_working_duration(start, timedelta(minutes=1))
    assert result == datetime(2026, 10, 9, 5, 0, 30, 123456, tzinfo=UTC)
    assert calendar.working_duration_between(start, result) == timedelta(minutes=1)


@pytest.mark.parametrize(
    "change",
    [
        {"timezone": "Not/AZone"},
        {"schema_version": True},
        {"duration_basis": "WALL_GUESS"},
        {"coverage_from": "2027-01-01"},
        {"coverage_through": "2040-01-01"},
        {"ambiguous_time": "GUESS"},
        {"nonexistent_time": "SHIFT"},
        {"weekly_windows": {"1": [["09:00", "17:00"]]}},
        {"date_overrides": {"2027-01-01": []}},
    ],
)
def test_invalid_calendar_records_fail_closed(change):
    row = _calendar_row(at=AT)
    with pytest.raises(IntakeWorkflowUnavailable):
        RegistryBusinessCalendar.from_policy(replace(row, parameters={**row.parameters, **change}))


@pytest.mark.parametrize(
    "windows",
    [
        [["09:00", "09:00"]],
        [["17:00", "09:00"]],
        [["09:00", "13:00"], ["12:00", "17:00"]],
        [["9:00", "12:00"]],
        [["00:00", "24:01"]],
    ],
)
def test_invalid_day_windows_are_rejected(windows):
    row = _calendar_row(at=AT)
    p = deepcopy(row.parameters)
    p["weekly_windows"]["1"] = windows
    with pytest.raises(IntakeWorkflowUnavailable):
        RegistryBusinessCalendar.from_policy(replace(row, parameters=p))


def test_calendar_exhaustion_does_not_guess_a_deadline():
    calendar = RegistryBusinessCalendar.from_policy(_calendar_row(at=AT))
    with pytest.raises(IntakeWorkflowUnavailable):
        calendar.add_working_duration(datetime(2027, 1, 1, tzinfo=UTC), timedelta(minutes=1))
    with pytest.raises(IntakeWorkflowUnavailable):
        calendar.add_working_duration(AT, timedelta(days=10000))


def test_fixed_date_row_keeps_its_original_coverage_and_holiday():
    assert AT == datetime(2026, 10, 9, 8, 30, tzinfo=UTC)
    parameters = _calendar_row(at=AT).parameters
    assert parameters["coverage_from"] == "2026-01-01"
    assert parameters["coverage_through"] == "2026-12-31"
    assert parameters["date_overrides"] == {"2026-10-12": []}


# Taipei: 2026-12-30 Wed, 12-31 Thu, 2027-01-01 Fri, 01-04 Mon.
@pytest.mark.parametrize(
    "submitted,closed,due_at,fits_2026",
    [
        ("2026-12-30T16:30+08:00", (), "2026-12-31T10:30+08:00", True),
        ("2026-12-31T09:00+08:00", (), "2026-12-31T11:00+08:00", True),
        ("2026-12-31T16:30+08:00", (), "2027-01-01T10:30+08:00", False),
        ("2026-12-31T16:30+08:00", ("2027-01-01",), "2027-01-04T10:30+08:00", False),
        ("2027-01-01T00:30+08:00", (), "2027-01-01T11:00+08:00", False),
        ("2027-01-01T16:30+08:00", (), "2027-01-04T10:30+08:00", False),
    ],
)
def test_sla_crosses_the_year_only_with_coverage_for_the_tested_time(
    submitted, closed, due_at, fits_2026
):
    at, scope = datetime.fromisoformat(submitted), {"tenant_id": TENANT}
    row = _calendar_row(at=at)
    row.parameters["date_overrides"].update({day: [] for day in closed})
    provider, _, _ = _provider(calendar=row)
    schedule = provider.resolve_initial(scope, at).schedule
    assert schedule.due_at == datetime.fromisoformat(due_at)
    assert provider.calendar_for(scope).permits_pause(
        schedule, "Synthetic approved hold", at + timedelta(days=1)
    )
    # The unextended 2026 row still refuses work it does not cover.
    provider, _, _ = _provider()
    if fits_2026:
        assert provider.resolve_initial(scope, at).schedule == schedule
    else:
        with pytest.raises(IntakeWorkflowUnavailable):
            provider.resolve_initial(scope, at)


@pytest.mark.parametrize(
    "instant,first,last",
    [
        ("2026-12-31T15:59:59+00:00", date(2026, 1, 1), date(2027, 1, 14)),
        ("2026-12-31T16:00:00+00:00", date(2026, 12, 18), date(2027, 12, 31)),
    ],
)
def test_coverage_follows_the_taipei_day_and_is_bounded_at_both_ends(instant, first, last):
    at, scope = datetime.fromisoformat(instant), {"tenant_id": TENANT}
    row = _calendar_row(at=at)
    assert row.parameters["coverage_from"] == first.isoformat()
    assert row.parameters["coverage_through"] == last.isoformat()
    # The 2026 holiday is kept only while the row still covers its date.
    assert row.parameters["date_overrides"] == ({"2026-10-12": []} if first.month == 1 else {})
    parsed = RegistryBusinessCalendar.from_policy(row)
    opening = datetime.fromisoformat(f"{first}T00:00+08:00")
    parsed.add_working_duration(opening, timedelta(minutes=1))
    with pytest.raises(IntakeWorkflowUnavailable):
        parsed.add_working_duration(opening - timedelta(microseconds=1), timedelta(minutes=1))
    provider, _, _ = _provider(calendar=row)
    schedule = provider.resolve_initial(scope, at).schedule
    calendar = provider.calendar_for(scope)
    first_uncovered = datetime.fromisoformat(f"{last + timedelta(days=1)}T00:00+08:00")
    assert calendar.permits_pause(
        schedule, "Synthetic approved hold", first_uncovered - timedelta(microseconds=1)
    )
    with pytest.raises(IntakeWorkflowUnavailable):
        calendar.permits_pause(schedule, "Synthetic approved hold", first_uncovered)
    with pytest.raises(IntakeWorkflowUnavailable):
        provider.resolve_initial(scope, first_uncovered)


# A row that always starts on 2026-01-01 passes the parser's 3660-day limit when
# 14 more days are needed after Taipei 2035-12-26 (Wed).
@pytest.mark.parametrize(
    "submitted,due_at,first,last,fits_fixed_start",
    [
        ("2035-12-26T09:00+08:00", "2035-12-26T11:00+08:00", "2035-01-01", "2036-01-09", True),
        ("2035-12-26T23:59:59+08:00", "2035-12-27T11:00+08:00", "2035-01-01", "2036-01-09", True),
        ("2035-12-27T00:00+08:00", "2035-12-27T11:00+08:00", "2035-01-01", "2036-01-10", False),
        ("2035-12-28T16:00+08:00", "2035-12-31T10:00+08:00", "2035-01-01", "2036-01-11", False),
        ("2036-01-01T09:00+08:00", "2036-01-01T11:00+08:00", "2035-12-18", "2036-12-31", False),
        ("2060-06-15T16:00+08:00", "2060-06-16T10:00+08:00", "2060-01-01", "2060-12-31", False),
    ],
)
def test_far_dates_stay_within_the_parser_span(submitted, due_at, first, last, fits_fixed_start):
    at, scope = datetime.fromisoformat(submitted), {"tenant_id": TENANT}
    row = _calendar_row(at=at)
    assert row.parameters["coverage_from"] == first
    assert row.parameters["coverage_through"] == last
    provider, _, _ = _provider(calendar=row)
    schedule = provider.resolve_initial(scope, at).schedule
    assert schedule.due_at == datetime.fromisoformat(due_at)
    assert provider.calendar_for(scope).permits_pause(
        schedule, "Synthetic approved hold", at + timedelta(days=1)
    )
    fixed_start = replace(row, parameters={
        **row.parameters, "coverage_from": "2026-01-01",
        "coverage_through": (date.fromisoformat(submitted[:10]) + CALENDAR_HORIZON).isoformat(),
    })
    provider, _, _ = _provider(calendar=fixed_start)
    if fits_fixed_start:
        assert provider.resolve_initial(scope, at).schedule.due_at == schedule.due_at
    else:
        with pytest.raises(IntakeWorkflowUnavailable):
            provider.resolve_initial(scope, at)


@pytest.mark.parametrize("offset", [timedelta(hours=-1), timedelta()])
def test_covered_resume_time_that_is_not_in_the_future_is_denied(offset):
    at, scope = datetime.fromisoformat("2027-01-01T16:00+08:00"), {"tenant_id": TENANT}
    provider, _, _ = _provider(calendar=_calendar_row(at=at))
    schedule, calendar = provider.resolve_initial(scope, at).schedule, provider.calendar_for(scope)
    # Coverage and the pause reason are fine; only the resume time is invalid.
    assert calendar.permits_pause(schedule, "Synthetic approved hold", at + offset)
    repository = InMemorySlaRepository()
    repository.save_sla(SlaInstanceAggregate(
        id="synthetic-sla", tenant_id=TENANT, status=SlaState.ON_TRACK, version=1,
        due_at=schedule.due_at, schedule=schedule,
    ))
    service = AssignmentSlaService(InMemoryAssignmentRepository(), repository, calendar=calendar)
    context = TransitionContext(
        actor=Actor(MANAGER, PrincipalRole.EXPANSION_MANAGER, TENANT), version_before=1,
        correlation_id="synthetic", reason="Synthetic approved hold", current_time=at,
    )
    with pytest.raises(DomainValidationError) as refusal:
        service.pause_sla("synthetic-sla", "Synthetic approved hold", at + offset, context)
    assert refusal.value.code is DenialCode.WORKFLOW_STATE_DENIED
    assert repository.get_sla("synthetic-sla").status is SlaState.ON_TRACK


def test_calendar_row_refuses_an_instant_without_a_timezone():
    with pytest.raises(ValueError):
        _calendar_row(at=datetime(2026, 12, 31, 9))


def test_explicit_open_weekend_override_is_honored():
    row = _calendar_row(at=AT)
    p = deepcopy(row.parameters)
    p["date_overrides"]["2026-10-10"] = [["10:00", "11:00"]]
    c = RegistryBusinessCalendar.from_policy(replace(row, parameters=p))
    assert c.add_working_duration(AT, timedelta(minutes=90)) == datetime(
        2026, 10, 10, 3, tzinfo=UTC
    )


@pytest.mark.parametrize("mode,hours", [("EARLIER", 2), ("LATER", 1)])
def test_explicit_dst_fold_selects_the_approved_interval(mode, hours):
    row = _calendar_row(at=AT)
    p = deepcopy(row.parameters)
    p.update(timezone="America/New_York", ambiguous_time=mode)
    p["date_overrides"]["2026-11-01"] = [["01:00", "02:00"]]
    c = RegistryBusinessCalendar.from_policy(replace(row, parameters=p))
    assert c.working_duration_between(
        datetime(2026, 11, 1, 4, tzinfo=UTC), datetime(2026, 11, 1, 8, tzinfo=UTC)
    ) == timedelta(hours=hours)


@pytest.mark.parametrize(
    "day,windows", [("2026-03-08", [["02:00", "03:00"]]), ("2026-11-01", [["01:00", "02:00"]])]
)
def test_dst_gap_or_unapproved_fold_fails_closed(day, windows):
    row = _calendar_row(at=AT)
    p = deepcopy(row.parameters)
    p["timezone"] = "America/New_York"
    p["date_overrides"][day] = windows
    c = RegistryBusinessCalendar.from_policy(replace(row, parameters=p))
    start = datetime.fromisoformat(day + "T04:00:00+00:00")
    with pytest.raises(IntakeWorkflowUnavailable):
        c.working_duration_between(start, start + timedelta(hours=6))


@pytest.mark.parametrize(
    "change",
    [
        {"approved_by": ""},
        {"approved_by": "architecture_owner"},
        {"approved_at": None},
        {"approved_at": AT + timedelta(seconds=1)},
        {"owner_role": "executive"},
        {"policy_kind": "forecast_alert"},
        {"effective_to": AT},
    ],
)
def test_missing_expired_or_unqualified_policy_approval_is_not_accepted(change):
    provider, _, _ = _provider(policy=replace(_workflow_row(), **change))
    with pytest.raises(IntakeWorkflowUnavailable):
        provider.resolve_initial({"tenant_id": TENANT}, AT)


@pytest.mark.parametrize("account_id", [APPROVER, MANAGER, OWNER])
def test_disabled_identity_is_rechecked_for_policy_or_assignment(account_id):
    provider, identities, _ = _provider()
    plan = provider.resolve_initial({"tenant_id": TENANT}, AT)
    account = identities.find_account_by_id(account_id)
    identities.save_account(replace(account, status="disabled"))
    expected = IntakeWorkflowUnavailable if account_id == APPROVER else PermissionError
    with pytest.raises(expected):
        provider.resolve_assignment(
            {"tenant_id": TENANT},
            plan.schedule,
            actor_id=MANAGER,
            owner_subject_id=OWNER,
            owner_role="expansion-staff",
            requested_due_at=plan.schedule.due_at,
            reason="Synthetic assignment",
        )


def test_target_scope_role_and_tenant_are_enforced():
    provider, identities, _ = _provider()
    scope = {"tenant_id": TENANT}
    plan = provider.resolve_initial(scope, AT)
    identities.set_account_scope(OWNER, Scope(tenant_id=TENANT, brand_ids=frozenset({"brand-one"})))
    with pytest.raises(PermissionError):
        provider.resolve_assignment(
            scope,
            plan.schedule,
            actor_id=MANAGER,
            owner_subject_id=OWNER,
            owner_role="expansion-staff",
            requested_due_at=plan.schedule.due_at,
            reason="Synthetic assignment",
        )
    identities.set_account_scope(OWNER, Scope(tenant_id=TENANT))
    identities.set_account_roles(OWNER, {Role.AUDITOR})
    with pytest.raises(PermissionError):
        provider.resolve_assignment(
            scope,
            plan.schedule,
            actor_id=MANAGER,
            owner_subject_id=OWNER,
            owner_role="expansion-staff",
            requested_due_at=plan.schedule.due_at,
            reason="Synthetic assignment",
        )


def test_unchecked_client_deadline_cannot_override_keep_policy():
    provider, _, _ = _provider()
    scope = {"tenant_id": TENANT}
    plan = provider.resolve_initial(scope, AT)
    assigned = provider.resolve_assignment(
        scope,
        plan.schedule,
        actor_id=MANAGER,
        owner_subject_id=OWNER,
        owner_role="expansion-staff",
        requested_due_at=datetime(2099, 1, 1, tzinfo=UTC),
        reason="Synthetic proposal",
    )
    assert assigned.schedule == plan.schedule


def test_authorized_bounded_deadline_uses_working_minutes_and_preserves_versions():
    row = _workflow_row()
    p = deepcopy(row.parameters)
    p["deadline_override"] = {
        "mode": "BOUNDED_WORK_MINUTES",
        "minimum_minutes": 60,
        "maximum_minutes": 240,
        "actor_roles": ["site_reviewer"],
    }
    provider, _, _ = _provider(policy=replace(row, parameters=p))
    scope = {"tenant_id": TENANT}
    plan = provider.resolve_initial(scope, AT)
    deadline = datetime(2026, 10, 13, 3, 30, tzinfo=UTC)
    assigned = provider.resolve_assignment(
        scope,
        plan.schedule,
        actor_id=MANAGER,
        owner_subject_id=OWNER,
        owner_role="expansion-staff",
        requested_due_at=deadline,
        reason="Synthetic approved override",
    )
    assert assigned.schedule.due_at == deadline
    assert assigned.schedule.due_soon_at == datetime(2026, 10, 13, 2, 30, tzinfo=UTC)
    assert assigned.schedule.breach_at == datetime(2026, 10, 13, 5, 30, tzinfo=UTC)
    assert assigned.schedule.policy_version == plan.schedule.policy_version


def test_pause_excludes_business_time_and_preserves_explicit_registry_versions():
    provider, _, _ = _provider()
    scope = {"tenant_id": TENANT}
    plan = provider.resolve_initial(scope, AT)
    calendar = provider.calendar_for(scope)
    resumed = datetime(2026, 10, 13, 2, tzinfo=UTC)
    interval = SlaPauseInterval(AT, resumed, "Synthetic approved hold")
    assert calendar.permits_pause(plan.schedule, interval.reason, resumed)
    updated = calendar.resume_schedule(plan.schedule, interval, resumed)
    assert updated.due_at == datetime(2026, 10, 13, 4, tzinfo=UTC)
    assert updated.started_at == plan.schedule.started_at
    assert updated.policy_version == POLICY_ID and updated.calendar_version == CALENDAR_ID
    with pytest.raises(PermissionError):
        provider.pause_approval_account(plan.schedule, scope, APPROVER)
    assert provider.pause_approval_account(plan.schedule, scope, MANAGER) == APPROVER
