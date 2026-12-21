"""Technical bindings to existing native cases, not a second approval policy."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from hashlib import sha256
from typing import Any

from modules.adlift.domain.campaign import CampaignUnavailable
from modules.adlift.domain.incrementality import IncrementalityReport
from shared.audit.integrity import canonical_json


def _unsigned_zero(value: Any) -> Any:
    """PostgreSQL JSONB stores -0.0 as 0.0; equal numbers must digest equally."""
    if isinstance(value, dict):
        return {key: _unsigned_zero(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_unsigned_zero(item) for item in value]
    return 0.0 if isinstance(value, float) and value == 0 else value


def content_digest(value: Any) -> str:
    """Compare a persisted record with its readback on either SQL dialect."""
    try:
        return sha256(canonical_json(_unsigned_zero(value)).encode()).hexdigest()
    except (TypeError, ValueError, OverflowError) as exc:
        raise CampaignUnavailable("CAMPAIGN_CANONICAL_CONTENT_INVALID") from exc


def _signed_digest(value: Any) -> str:
    """The digest as written before zero signs were ignored."""
    return sha256(canonical_json(value).encode()).hexdigest()


def matches_digest(value: Any, expected: str) -> bool:
    """Accept either digest generation; both bind every other byte of content."""
    return expected in (content_digest(value), _signed_digest(value))


_STORE_RESULT_KEYS = frozenset({"store_results", "campaign_period_start", "campaign_period_end"})
_CONTEXTUAL_MATCHING_REPORT_KEYS = frozenset({
    "matching_mode",
    "matching_window",
    "effective_control_count",
    "control_candidates",
    "matching_balance",
    "placebo_test",
    "uncertainty_reasons",
})
_CONTEXTUAL_MATCHED_CONTROL_KEYS = frozenset({
    "revenue_distance",
    "eligibility_status",
    "match_reasons",
    "uncertainty_reasons",
    "feature_distances",
})


def _strip_contextual_matching(payload: dict[str, Any]) -> dict[str, Any]:
    cleaned = {key: value for key, value in payload.items() if key not in _CONTEXTUAL_MATCHING_REPORT_KEYS}
    matched = cleaned.get("matched_controls")
    if isinstance(matched, list):
        cleaned["matched_controls"] = [
            {k: v for k, v in item.items() if k not in _CONTEXTUAL_MATCHED_CONTROL_KEYS}
            if isinstance(item, dict) else item
            for item in matched
        ]
    return cleaned


def is_pre_contextual_matching_report(report: IncrementalityReport) -> bool:
    """True for pickled reports created before contextual matching fields existed."""
    return "matching_window" not in report.__dict__


def is_pre_contextual_matching_output(output: Any) -> bool:
    """True for serialized report outputs written before contextual matching fields existed."""
    return isinstance(output, dict) and not (_CONTEXTUAL_MATCHING_REPORT_KEYS & set(output))


def is_pre_store_result_output(output: Any) -> bool:
    """A serialized report written before store actuals and period existed."""
    return isinstance(output, dict) and not _STORE_RESULT_KEYS & set(output)


def pre_store_result_content(report: IncrementalityReport) -> dict[str, Any] | None:
    """The content such a report was digested with, or None for a current one.

    The calculation now always records its period, so a report cannot pass as
    an old one by leaving the newer evidence empty.
    """
    if report.store_results or report.campaign_period_start or report.campaign_period_end:
        return None
    payload = report.to_dict()
    if is_pre_contextual_matching_report(report):
        payload = _strip_contextual_matching(payload)
    return {key: value for key, value in payload.items() if key not in _STORE_RESULT_KEYS}


def report_canonical_content(report: IncrementalityReport) -> dict[str, Any]:
    """Return the exact serialized representation a report was originally digested with."""
    payload = report.to_dict()
    if is_pre_contextual_matching_report(report):
        payload = _strip_contextual_matching(payload)
        if not (report.store_results or report.campaign_period_start or report.campaign_period_end):
            payload = {key: value for key, value in payload.items() if key not in _STORE_RESULT_KEYS}
        return payload
    older = pre_store_result_content(report)
    return payload if older is None else older


def report_matches_digest(report: IncrementalityReport, expected: str) -> bool:
    return matches_digest(report_canonical_content(report), expected)


@dataclass(frozen=True)
class CampaignReadiness:
    tenant_id: str
    campaign_id: str
    configuration_revision: int
    configuration_sha256: str
    declared_data_version: str
    report: IncrementalityReport
    report_sha256: str
    analysis_store_ids: tuple[str, ...] = ()
    # Actual canonical store/tenant/brand ownership at analysis time. A later
    # same-tenant brand transfer is not the same panel, even if IDs still match.
    store_ownership: tuple[tuple[str, str, str], ...] = ()


@dataclass(frozen=True)
class NativeBudgetBinding:
    tenant_id: str
    campaign_id: str
    configuration_revision: int
    configuration_sha256: str
    proposal_revision: int
    declared_data_version: str
    treatment_store_ids: tuple[str, ...]
    before_authorization_revision: int | None
    before_amount: str | None
    after_amount: str
    currency: str
    readiness_sha256: str

    @property
    def is_increase(self) -> bool:
        # None is unapproved, not an approved zero. A first allocation still
        # requires every original per-store native approval below.
        return self.before_amount is not None and Decimal(self.after_amount) > Decimal(self.before_amount)

    def to_dict(self) -> dict[str, Any]:
        return {"schema": "adlift.native-budget-binding.v1", **self.__dict__,
                "treatment_store_ids": list(self.treatment_store_ids)}

    @property
    def digest(self) -> str:
        return content_digest(self.to_dict())


@dataclass(frozen=True)
class NativeCampaignRound:
    version: int
    binding: NativeBudgetBinding
    # Each identity is created by the existing native workflow, never a body
    # APPROVED flag or caller-supplied list of supposed approval records.
    cases: tuple[tuple[str, str], ...] = ()
    # Only a completed canonical job computed after every native execution may
    # bind an outcome. Readiness remains immutable approval evidence.
    outcome: dict[str, Any] | None = None


@dataclass(frozen=True)
class CampaignBudgetAuthorization:
    revision: int
    binding: NativeBudgetBinding
    # store_id, native intervention_id, actual approved version, actual audit id
    native_approval_references: tuple[tuple[str, str, int, str], ...]
    authorized_by: str
    authorized_at: datetime
    correlation_id: str

    def to_dict(self) -> dict[str, Any]:
        return {"revision": self.revision, "binding": self.binding.to_dict(),
                "native_approval_references": [list(r) for r in self.native_approval_references],
                "authorized_by": self.authorized_by, "authorized_at": self.authorized_at.isoformat(),
                "correlation_id": self.correlation_id,
                "external_execution_acknowledged": False}


@dataclass(frozen=True)
class CampaignBudgetHistory:
    version: int
    authorizations: tuple[CampaignBudgetAuthorization, ...]
