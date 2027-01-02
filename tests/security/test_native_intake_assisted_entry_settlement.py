"""Settlement orchestration only; current SQL ownership is covered by PG cases."""

from contextlib import contextmanager
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from modules.external_data.application.native_intake_process import (
    NativeIORejected,
    NativeIOUnreaped,
)
from modules.listing.application import native_intake_assisted_entry_runtime as runtime_module
from modules.listing.application.native_intake_assisted_entry_execution import (
    NativeAssistedExecutionReads,
)
from modules.listing.application.native_intake_assisted_entry_policy import (
    NativeAssistedEntryConflict,
    NativeAssistedEntryUnavailable,
)
from modules.listing.application.native_intake_assisted_entry_runtime import (
    NativeIntakeAssistedEntryRuntime,
)
from modules.listing.application.native_intake_assisted_entry_settlement import (
    _ALLOWED_SOURCE_POLICY_CONFLICT_CODES,
    _DEFAULT_SETTLEMENT_REASON,
    _SOURCE_POLICY_SETTLEMENT_REASONS,
    _settlement_reason,
)
from modules.listing.application.native_intake_source_policy import (
    NativeIntakeSourcePolicyConflict,
    NativeSourcePolicyReevaluationRequired,
)
from shared.jobs.queue import JobFenceRejectedError


class Leases:
    business_fence = 17

    @contextmanager
    def root(self):
        yield


@pytest.fixture
def settlement_case(monkeypatch):
    owner = SimpleNamespace(graph=None, engine=None, queue=None,
        delivery_identity=lambda _: ("3fc06c20-5718-41b8-bb17-39f433a8e2c1", 1))
    runtime, calls = NativeIntakeAssistedEntryRuntime(owner), []

    def negative(delivery, error, *, business_fence, leases):
        calls.append((delivery, error, business_fence, leases))
        return "owned-negative-attempted"

    runtime.settlement = SimpleNamespace(replay=lambda *_, **__: {"terminal": False, "result": None}, negative=negative)
    # Simulate a positive read that happened BEFORE a later authority change.
    # This is deliberately not evidence of current SQL permission or ownership.
    monkeypatch.setattr(NativeAssistedExecutionReads, "retry_context", lambda *_, **__: SimpleNamespace(
        job={"status": "RUNNING", "attempt": 1, "max_attempts": 3},
        physical=SimpleNamespace(attempts=1, max_retries=3)))

    def no_retry(*_, **__):
        raise AssertionError("A retired cleanup authority must not use the earlier retry context")

    monkeypatch.setattr(runtime_module, "prepare_assisted_retry", no_retry)
    return runtime, calls, Leases(), object()


@pytest.mark.parametrize("error", [NativeAssistedEntryUnavailable("SYNTHETIC_CONFIG_RETIRED"),
    PermissionError("SYNTHETIC_ACCOUNT_DISABLED"), HTTPException(401), HTTPException(403)])
def test_authority_lost_at_cleanup_attempts_only_fresh_fenced_negative_settlement(settlement_case, error):
    runtime, calls, leases, delivery = settlement_case

    def cleanup():
        raise error

    result = runtime._settle(delivery, leases, NativeIORejected("SYNTHETIC_TEMPORARY_IO_FAILURE", status=503),
        io=SimpleNamespace(terminal_attempted=False, cleanup_known_unreferenced=cleanup))
    assert result == "owned-negative-attempted" and calls == [(delivery, error, leases.business_fence, leases)]


@pytest.mark.parametrize("error", [HTTPException(503), NativeIOUnreaped("SYNTHETIC_UNREAPED")])
def test_cleanup_outage_or_unreaped_child_cannot_be_claimed_as_closed_work(settlement_case, error):
    runtime, calls, leases, delivery = settlement_case

    def cleanup():
        raise error

    with pytest.raises(type(error)) as raised:
        runtime._settle(delivery, leases, NativeIORejected("SYNTHETIC_TEMPORARY_IO_FAILURE", status=503),
            io=SimpleNamespace(terminal_attempted=False, cleanup_known_unreferenced=cleanup))
    assert raised.value is error and calls == []


class SyntheticQueryCanceled(Exception):
    sqlstate = "57014"


@pytest.mark.parametrize(("refusal", "expected"), [(PermissionError("SYNTHETIC_ACCOUNT_DISABLED"), 1),
    (JobFenceRejectedError("SYNTHETIC_RETRY_REFUSED"), 1), (SyntheticQueryCanceled(), 3)])
def test_only_an_aborted_schedule_root_is_repeated_not_a_refusal_raised_while_handling_one(
        settlement_case, monkeypatch, refusal, expected):
    runtime, calls, leases, _ = settlement_case
    prepared = []

    def prepare(*_, **__):
        prepared.append(refusal)
        raise refusal

    monkeypatch.setattr(runtime_module, "prepare_assisted_retry", prepare)
    monkeypatch.setattr(runtime, "_retry_prepared", lambda _: False)
    delivery = SimpleNamespace(max_retries=3)
    try:
        raise SyntheticQueryCanceled
    except SyntheticQueryCanceled as error:
        # The refusal's implicit __context__ is this transient error.
        assert runtime._settle(delivery, leases, error, io=None) == "owned-negative-attempted"
    assert len(prepared) == expected and calls == [(delivery, refusal, leases.business_fence, leases)]


def test_settlement_reason_distinguishes_deadline_and_reachable_source_policy_conflicts():
    deadline_code = "NATIVE_SOURCE_POLICY_ADMISSION_DEADLINE_EXPIRED"
    deadline_reason = _settlement_reason(NativeIntakeSourcePolicyConflict(deadline_code), cancelled=False)
    assert deadline_reason == _SOURCE_POLICY_SETTLEMENT_REASONS[deadline_code]
    assert deadline_reason != _DEFAULT_SETTLEMENT_REASON
    for code in _ALLOWED_SOURCE_POLICY_CONFLICT_CODES:
        if code == deadline_code:
            continue
        reason = _settlement_reason(NativeIntakeSourcePolicyConflict(code), cancelled=False)
        assert reason == _SOURCE_POLICY_SETTLEMENT_REASONS[code]
        assert reason != deadline_reason
        assert reason != _DEFAULT_SETTLEMENT_REASON


def test_settlement_reason_rejects_cancellation_other_types_subclasses_and_forged_messages():
    deadline_code = "NATIVE_SOURCE_POLICY_ADMISSION_DEADLINE_EXPIRED"

    class SubConflict(NativeIntakeSourcePolicyConflict):
        pass

    class SpoofStr(str):
        pass

    assert _settlement_reason(NativeIntakeSourcePolicyConflict(deadline_code), cancelled=True) == _DEFAULT_SETTLEMENT_REASON
    for error in (
        ValueError(deadline_code),
        RuntimeError(deadline_code),
        JobFenceRejectedError(deadline_code),
        NativeAssistedEntryConflict(deadline_code),
        NativeSourcePolicyReevaluationRequired(deadline_code),
        SubConflict(deadline_code),
        NativeIntakeSourcePolicyConflict(SpoofStr(deadline_code)),
        NativeIntakeSourcePolicyConflict("SYNTHETIC_SECRET_TOKEN raw request PII"),
        NativeIntakeSourcePolicyConflict(f"{deadline_code} extra"),
        NativeIntakeSourcePolicyConflict(deadline_code, "extra-arg"),
        NativeIntakeSourcePolicyConflict(),
        NativeIntakeSourcePolicyConflict(123),
        None,
    ):
        reason = _settlement_reason(error, cancelled=False)
        assert reason == _DEFAULT_SETTLEMENT_REASON
        assert deadline_code not in reason
        assert "SECRET" not in reason and "PII" not in reason

    with pytest.raises(TypeError):
        _SOURCE_POLICY_SETTLEMENT_REASONS["FORGED"] = "FORGED"
