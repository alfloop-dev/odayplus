"""NetPlan <- EMGI decision integration.

Provides contract: odayplus.netplan-emgi.v1
Requires contract: emgi.site-market-context.v1
Requires contract: odayplus.sitescore-v3.v1
Requires contract: odayplus.physical-feasibility.v1
Requires contract: odayplus.site-economics.v1

This module is the only place where NetPlan reads the EMGI decision stack.
It turns a versioned market context plus the three decision products into
solver-ready :class:`~modules.netplan.domain.planning.CandidateSiteInput`
options, and it refuses to do so unless the provenance chain is intact.

Two rules drive every branch below:

1. *Versioned inputs only.*  A candidate is admitted only when the market
   context, SiteScore v3, feasibility and economics documents all agree on
   the same point-in-time manifest and market-context identity.  Documents
   that merely resemble the contracts are rejected, not coerced.
2. *Fail closed.*  Anything unknown, missing, unparsable or unrecognised
   withholds the candidate from the binding plan.  Admission never falls out
   of a default value.

Admission is still not approval: the emitted document always carries
``requires_human_approval``.  Binding sign-off lives in OpsBoard
(:mod:`modules.opsboard.integrations.emgi`).
"""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from dataclasses import fields as dataclass_fields
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any
from uuid import uuid4

from modules.netplan.domain.planning import CandidateSiteInput
from modules.site_economics.application.context_inputs import (
    ContextSnapshot,
    SiteEconomicsInputError,
    content_sha256,
    select_market_context,
)
from modules.site_economics.domain.contracts import (
    CONTRACT_ID as ECONOMICS_CONTRACT_ID,
)
from modules.site_economics.domain.contracts import (
    CONTRACT_VERSION as ECONOMICS_CONTRACT_VERSION,
)
from modules.site_economics.domain.contracts import (
    SimulationAssumptionsSnapshot,
)
from modules.site_economics.domain.models import EconomicsDecision
from modules.site_feasibility.domain.contracts import (
    CONTRACT_ID as FEASIBILITY_CONTRACT_ID,
)
from modules.site_feasibility.domain.contracts import (
    CONTRACT_VERSION as FEASIBILITY_CONTRACT_VERSION,
)
from modules.site_feasibility.domain.models import FeasibilityDecision
from modules.sitescore.v3.domain.contracts import (
    CONTRACT_ID as SITESCORE_CONTRACT_ID,
)
from modules.sitescore.v3.domain.contracts import (
    CONTRACT_VERSION as SITESCORE_CONTRACT_VERSION,
)
from modules.sitescore.v3.domain.contracts import validate_sitescore_v3_payload
from modules.sitescore.v3.domain.models import (
    DecisionReadiness,
    ScoreAvailability,
    SiteScoreDecision,
)
from packages.oday_data_product_contracts_client.models.site_market_context import (
    CONTRACT_ID as MARKET_CONTEXT_CONTRACT_ID,
)
from packages.oday_data_product_contracts_client.models.site_market_context import (
    CONTRACT_VERSION as MARKET_CONTEXT_CONTRACT_VERSION,
)
from packages.oday_data_product_contracts_client.models.site_market_context import (
    PeriodGrain,
)

CONTRACT_ID = "odayplus.netplan-emgi.v1"
CONTRACT_VERSION = "1.0.0"
CONTRACT_CATEGORY = "decision_product"

#: Bumped whenever the admission rules or the economics -> solver mapping
#: changes.  It is persisted on every emitted document so a past plan stays
#: reproducible after this file evolves.
INTEGRATION_POLICY_VERSION = "netplan-emgi-admission-v3"


class CandidateAdmission(StrEnum):
    """Whether a candidate site may enter the binding network plan."""

    ADMITTED = "ADMITTED"
    WITHHELD_PROVENANCE = "WITHHELD_PROVENANCE"
    WITHHELD_INCOMPLETE = "WITHHELD_INCOMPLETE"
    REJECTED = "REJECTED"


# Precedence used when several checks fail at once.  Provenance outranks a
# business rejection on purpose: when the chain of custody is broken we cannot
# claim the site was rejected on its merits, only that we may not act on it.
_ADMISSION_PRECEDENCE: dict[CandidateAdmission, int] = {
    CandidateAdmission.ADMITTED: 0,
    CandidateAdmission.WITHHELD_INCOMPLETE: 1,
    CandidateAdmission.REJECTED: 2,
    CandidateAdmission.WITHHELD_PROVENANCE: 3,
}


class NetPlanEmgiContractError(ValueError):
    """Raised when a netplan-emgi document violates its own contract."""


def _as_mapping(value: Any) -> Mapping[str, Any]:
    """Read either a wire mapping or a released contract document."""

    if isinstance(value, Mapping):
        return value
    to_dict = getattr(value, "to_dict", None)
    if callable(to_dict):
        rendered = to_dict()
        if isinstance(rendered, Mapping):
            return rendered
    return {}


def _field(value: Any, name: str) -> Any:
    mapping = _as_mapping(value)
    if name in mapping:
        return mapping[name]
    if value is None:
        return None
    return getattr(value, name, None)


def _text(value: Any) -> str | None:
    if isinstance(value, StrEnum):
        return value.value
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


_SUPPORTED_CURRENCIES = frozenset({"TWD"})
_SUPPORTED_SOURCE_PERIOD_GRAINS = frozenset({PeriodGrain.MONTHLY.value})
_SUPPORTED_FINANCIAL_PERIOD_UNITS = frozenset({"month"})
_VERSIONED_BASIS_FIELDS = (
    "as_of",
    "effective_as_of",
    "knowledge_as_of",
    "currency",
    "period_grain",
    "period_key",
    "dataset_version",
    "source_version",
    "product_version",
)


def _numbers_close(left: Any, right: Any, *, abs_tol: float = 1e-6) -> bool:
    left_num = _number(left)
    right_num = _number(right)
    return (
        left_num is not None
        and right_num is not None
        and math.isclose(left_num, right_num, rel_tol=0.0, abs_tol=abs_tol)
    )


def _exact_int_equal(left: Any, right: Any) -> bool:
    if (
        isinstance(left, bool)
        or isinstance(right, bool)
        or left is None
        or right is None
    ):
        return False
    try:
        return int(left) == int(right) and float(left) == int(left) and float(right) == int(right)
    except (TypeError, ValueError):
        return False


def _economics_cross_checks_consistent(
    *,
    assumptions_map: Mapping[str, Any],
    operating_snapshot: Mapping[str, Any],
    target_format_snapshot: Mapping[str, Any],
    metrics_map: Mapping[str, Any],
    base_scenario: Mapping[str, Any],
) -> bool:
    """Verify persisted SiteEconomics snapshots agree without recomputing SiteEconomics."""
    if not (
        assumptions_map
        and operating_snapshot
        and target_format_snapshot
        and metrics_map
        and base_scenario
    ):
        return False
    if not (
        _numbers_close(
            operating_snapshot.get("monthly_base_rent"),
            assumptions_map.get("monthly_base_rent"),
        )
        and _numbers_close(
            operating_snapshot.get("area_ping"),
            assumptions_map.get("area_ping"),
        )
        and _exact_int_equal(
            operating_snapshot.get("lease_term_months"),
            assumptions_map.get("lease_term_months"),
        )
        and _exact_int_equal(
            operating_snapshot.get("lease_deposit_months"),
            assumptions_map.get("lease_deposit_months"),
        )
        and _exact_int_equal(
            operating_snapshot.get("rent_free_months"),
            assumptions_map.get("rent_free_months"),
        )
    ):
        return False
    if not (
        _numbers_close(
            base_scenario.get("monthly_rent"),
            assumptions_map.get("monthly_base_rent"),
        )
        and _numbers_close(
            base_scenario.get("demand_multiplier"),
            assumptions_map.get("demand_multiplier"),
        )
        and _numbers_close(
            base_scenario.get("competitor_discount"),
            assumptions_map.get("competitor_discount"),
        )
    ):
        return False
    financing_spec = _as_mapping(target_format_snapshot.get("financing_spec"))
    tax_spec = _as_mapping(target_format_snapshot.get("tax_spec"))
    residual_spec = _as_mapping(target_format_snapshot.get("residual_spec"))
    if not (
        _exact_int_equal(
            financing_spec.get("loan_term_months"),
            assumptions_map.get("loan_term_months"),
        )
        and _numbers_close(
            tax_spec.get("corporate_tax_rate"),
            assumptions_map.get("corporate_tax_rate"),
        )
        and _numbers_close(
            residual_spec.get("equipment_salvage_ratio"),
            assumptions_map.get("equipment_salvage_ratio"),
        )
    ):
        return False
    if not (
        _numbers_close(
            metrics_map.get("total_initial_cash_outlay"),
            assumptions_map.get("total_initial_cash_outlay"),
        )
        and _numbers_close(
            metrics_map.get("average_monthly_ebitda"),
            base_scenario.get("average_monthly_ebitda"),
        )
        and _numbers_close(
            metrics_map.get("levered_npv"),
            base_scenario.get("levered_npv"),
        )
        and _numbers_close(
            metrics_map.get("unlevered_npv"),
            base_scenario.get("unlevered_npv"),
        )
    ):
        return False
    return True


_ECONOMICS_ASSUMPTION_TEXT_FIELDS = frozenset({"format_code", "format_version"})


def economics_assumptions_contract_gaps(assumptions_map: Mapping[str, Any]) -> tuple[str, ...]:
    """Producer-contract fields of a persisted assumptions snapshot that are missing or invalid.

    SiteEconomics persists ``SimulationAssumptionsSnapshot.to_dict()``; every field of that
    contract is required here so an absent value is never defaulted or treated as zero.
    """
    gaps: list[str] = []
    for contract_field in dataclass_fields(SimulationAssumptionsSnapshot):
        name = contract_field.name
        value = assumptions_map.get(name)
        if name in _ECONOMICS_ASSUMPTION_TEXT_FIELDS:
            if _text(value) is None:
                gaps.append(name)
        elif _number(value) is None:
            gaps.append(name)
    if not gaps:
        try:
            SimulationAssumptionsSnapshot.from_dict(assumptions_map)
        except (KeyError, TypeError, ValueError):
            gaps.append("assumptions")
    return tuple(gaps)


def compute_economics_assumptions_sha256(
    economics_doc: Any, *, currency: str = "TWD"
) -> str | None:
    """Hash a SiteEconomics document's persisted assumptions and snapshots without recomputing."""

    if economics_doc is None or currency not in _SUPPORTED_CURRENCIES:
        return None
    assumptions_map = _as_mapping(_field(economics_doc, "assumptions"))
    doc_horizon = _field(economics_doc, "horizon_months")
    discount_rate = _field(economics_doc, "annual_discount_rate")
    econ_meta = _as_mapping(_field(economics_doc, "metadata"))
    target_format_sha = _text(econ_meta.get("target_format_sha256"))
    target_format_snapshot = _as_mapping(econ_meta.get("target_format_snapshot"))
    operating_snapshot = _as_mapping(econ_meta.get("operating_parameters_snapshot"))
    metrics_map = _as_mapping(_field(economics_doc, "metrics"))
    scenarios_map = _as_mapping(_field(economics_doc, "scenarios"))
    base_scenario = _as_mapping(scenarios_map.get("base"))
    doc_format_code = _text(_field(economics_doc, "format_code"))
    doc_format_version = _text(_field(economics_doc, "format_version"))
    assumptions_format_code = _text(assumptions_map.get("format_code"))
    assumptions_format_version = _text(assumptions_map.get("format_version"))
    snapshot_format_code = _text(target_format_snapshot.get("format_code"))
    snapshot_format_version = _text(target_format_snapshot.get("format_version"))
    if (
        not assumptions_map
        or economics_assumptions_contract_gaps(assumptions_map)
        or doc_horizon is None
        or discount_rate is None
        or target_format_sha is None
        or not target_format_snapshot
        or not operating_snapshot
        or not metrics_map
        or not base_scenario
        or doc_format_code is None
        or doc_format_version is None
        or doc_format_code != assumptions_format_code
        or doc_format_code != snapshot_format_code
        or doc_format_version != assumptions_format_version
        or doc_format_version != snapshot_format_version
    ):
        return None
    if not _economics_cross_checks_consistent(
        assumptions_map=assumptions_map,
        operating_snapshot=operating_snapshot,
        target_format_snapshot=target_format_snapshot,
        metrics_map=metrics_map,
        base_scenario=base_scenario,
    ):
        return None
    try:
        if content_sha256(dict(target_format_snapshot)) != target_format_sha:
            return None
        operating_parameters_sha256 = content_sha256(dict(operating_snapshot))
        return content_sha256(
            {
                "assumptions": dict(assumptions_map),
                "target_format_sha256": target_format_sha,
                "operating_parameters_sha256": operating_parameters_sha256,
                "horizon_months": int(doc_horizon),
                "annual_discount_rate": float(discount_rate),
                "currency": currency,
            }
        )
    except (SiteEconomicsInputError, TypeError, ValueError):
        return None


def _parse_utc_instant(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str) and value.strip():
        try:
            parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        except ValueError:
            return None
    else:
        return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return None
    return parsed.astimezone(UTC)


def _number(value: Any) -> float | None:
    """Return a finite float, or ``None`` for anything we must not guess at."""

    if isinstance(value, bool) or value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _clamp(value: float, *, minimum: float = 0.0, maximum: float = 1.0) -> float:
    return max(minimum, min(maximum, value))


def _canonical_json(payload: Any) -> str:
    return json.dumps(payload, sort_keys=True, default=str)


def _digest(value: Any) -> str | None:
    """Prefer a document's own digest, else hash its canonical wire form."""

    declared = _text(getattr(value, "digest", None))
    if declared is not None:
        return declared
    mapping = _as_mapping(value)
    if not mapping:
        return None
    return hashlib.sha256(_canonical_json(dict(mapping)).encode("utf-8")).hexdigest()


def _manifest_ids(value: Any) -> set[str]:
    """Collect the manifest references one context or document level declares.

    Sibling ``contexts`` are deliberately *not* traversed: a manifest that only
    another site's context carries must not vouch for this candidate's
    point-in-time inputs.  Callers union the site-scoped context with the
    document root, which is the only level whose refs are legitimately shared.
    """

    manifest_ids: set[str] = set()

    def collect(source: Any) -> None:
        mapping = _as_mapping(source)
        for name in (
            "manifest_id",
            "product_manifest_id",
            "feature_manifest_id",
            "source_manifest_id",
            "release_id",
        ):
            candidate = _text(mapping.get(name))
            if candidate is not None:
                manifest_ids.add(candidate)
        children = mapping.get("component_manifest_refs")
        if isinstance(children, Sequence) and not isinstance(children, (str, bytes)):
            for child in children:
                collect(child)
        metadata = mapping.get("metadata")
        if metadata is not None:
            metadata_mapping = _as_mapping(metadata)
            for name in ("manifest_id", "product_manifest_id"):
                candidate = _text(metadata_mapping.get(name))
                if candidate is not None:
                    manifest_ids.add(candidate)

    collect(value)
    return manifest_ids


def _declares_contract(value: Any, contract_id: str) -> bool:
    """Check a contract id on a document or on one of its component refs.

    The generated ``emgi.site-market-context.v1`` model stores the contract id
    in ``contract_version``, and hand-built contexts carry it only on their
    component manifest refs, so all three placements are accepted.
    """

    mapping = _as_mapping(value)
    for name in ("contract_id", "contract_version"):
        if _text(mapping.get(name)) == contract_id:
            return True
    for name in ("component_manifest_refs",):
        children = mapping.get(name)
        if isinstance(children, Sequence) and not isinstance(children, (str, bytes)):
            for child in children:
                if _declares_contract(child, contract_id):
                    return True
    return False


def _market_context_id(context: Mapping[str, Any], document: Any) -> str | None:
    """Return the identity feasibility/economics stamp as their source."""

    return (
        _text(context.get("context_id"))
        or _text(context.get("document_id"))
        or _text(_field(document, "document_id"))
    )


def _market_context_digest(context: Mapping[str, Any], document: Any) -> str | None:
    """Hash the selected finite content; declared digest strings grant no trust."""
    try:
        return content_sha256(context) if context else None
    except SiteEconomicsInputError:
        return None


def _source_market_context_id(document: Any) -> str | None:
    """Read the producer-stamped market-context reference from a decision doc."""

    mapping = _as_mapping(document)
    direct = _text(mapping.get("source_market_context_id"))
    if direct is not None:
        return direct
    return _text(_as_mapping(mapping.get("metadata")).get("source_market_context_id"))


@dataclass(frozen=True, slots=True)
class EvidenceRef:
    """One versioned document that a candidate decision was derived from."""

    label: str
    contract_id: str
    contract_version: str
    document_id: str | None = None
    sha256: str | None = None

    @property
    def snapshot_id(self) -> str:
        return f"{self.contract_id}:{self.document_id or 'unidentified'}"

    def to_dict(self) -> dict[str, Any]:
        return {
            "label": self.label,
            "contract_id": self.contract_id,
            "contract_version": self.contract_version,
            "document_id": self.document_id,
            "sha256": self.sha256,
        }


@dataclass(frozen=True, slots=True)
class DecisionEvidence:
    """Persisted evidence and policy versions behind one candidate decision.

    ``policy_versions`` is stored as ordered pairs rather than a dict so the
    evidence stays frozen, hashable and byte-stable across serialisations.
    """

    manifest_id: str | None
    market_context_id: str | None
    market_context_sha256: str | None
    policy_versions: tuple[tuple[str, str], ...] = ()
    refs: tuple[EvidenceRef, ...] = ()
    financial_basis: tuple[tuple[str, Any], ...] = ()

    @property
    def snapshot_ids(self) -> tuple[str, ...]:
        return tuple(sorted({ref.snapshot_id for ref in self.refs}))

    def policy_version(self, label: str) -> str | None:
        for name, version in self.policy_versions:
            if name == label:
                return version
        return None

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "manifest_id": self.manifest_id,
            "market_context_id": self.market_context_id,
            "market_context_sha256": self.market_context_sha256,
            "policy_versions": dict(self.policy_versions),
            "refs": [ref.to_dict() for ref in self.refs],
            "snapshot_ids": list(self.snapshot_ids),
        }
        if self.financial_basis:
            payload["financial_basis"] = dict(self.financial_basis)
        return payload


@dataclass(frozen=True, slots=True)
class NetPlanEmgiPolicy:
    """Versioned mapping from site economics onto NetPlan solver inputs."""

    #: Horizon used to turn a monthly EBITDA into the solver's planning-period
    #: gross margin.  It is persisted so a plan can be re-derived later.
    gross_margin_horizon_months: int = 12
    #: Risk added per economics risk flag, on top of ``1 - confidence_score``.
    risk_per_flag: float = 0.05
    default_capacity_delta: int = 1
    policy_version: str = INTEGRATION_POLICY_VERSION

    def to_dict(self) -> dict[str, Any]:
        return {
            "gross_margin_horizon_months": self.gross_margin_horizon_months,
            "risk_per_flag": self.risk_per_flag,
            "default_capacity_delta": self.default_capacity_delta,
            "policy_version": self.policy_version,
        }


DEFAULT_POLICY = NetPlanEmgiPolicy()


@dataclass(frozen=True, slots=True)
class CandidateDecisionRequest:
    """The per-site decision stack handed to the integration."""

    site_id: str
    sitescore_doc: Any
    feasibility_doc: Any
    economics_doc: Any
    capacity_delta: int | None = None


@dataclass(frozen=True, slots=True)
class NetPlanCandidateDecision:
    """A candidate site's admission verdict plus its evidence trail."""

    candidate_site_id: str
    admission: CandidateAdmission
    evidence: DecisionEvidence
    reasons: tuple[str, ...] = ()
    candidate_input: CandidateSiteInput | None = None
    #: Admission is a machine gate, never a sign-off.  OpsBoard owns the
    #: binding decision, so this stays true even for admitted candidates.
    requires_human_approval: bool = True

    @property
    def is_admitted(self) -> bool:
        return self.admission == CandidateAdmission.ADMITTED

    def to_dict(self) -> dict[str, Any]:
        return {
            "candidate_site_id": self.candidate_site_id,
            "admission": self.admission.value,
            "reasons": list(self.reasons),
            "requires_human_approval": self.requires_human_approval,
            "evidence": self.evidence.to_dict(),
            "candidate_input": (
                {
                    "candidate_site_id": self.candidate_input.candidate_site_id,
                    "expected_gross_margin": self.candidate_input.expected_gross_margin,
                    "open_cost": self.candidate_input.open_cost,
                    "risk_score": self.candidate_input.risk_score,
                    "capacity_delta": self.candidate_input.capacity_delta,
                    "source_snapshot_ids": list(self.candidate_input.source_snapshot_ids),
                }
                if self.candidate_input is not None
                else None
            ),
        }


@dataclass(frozen=True, slots=True)
class NetPlanEmgiDocument:
    """Root canonical document for contract ``odayplus.netplan-emgi.v1``."""

    document_id: str
    tenant_id: str
    scenario_key: str
    manifest_id: str
    candidates: tuple[NetPlanCandidateDecision, ...]
    policy: NetPlanEmgiPolicy = DEFAULT_POLICY
    contract_id: str = CONTRACT_ID
    contract_version: str = CONTRACT_VERSION
    generated_at: str = field(default_factory=lambda: datetime.now(UTC).isoformat())
    requires_human_approval: bool = True
    metadata: dict[str, Any] = field(default_factory=dict)

    @property
    def digest(self) -> str:
        return netplan_emgi_document_digest(self)

    @property
    def admitted_candidates(self) -> tuple[NetPlanCandidateDecision, ...]:
        return tuple(candidate for candidate in self.candidates if candidate.is_admitted)

    def candidate_site_inputs(self) -> tuple[CandidateSiteInput, ...]:
        """Solver inputs for the admitted candidates only."""

        return tuple(
            candidate.candidate_input
            for candidate in self.admitted_candidates
            if candidate.candidate_input is not None
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "contract_id": self.contract_id,
            "contract_version": self.contract_version,
            "document_id": self.document_id,
            "tenant_id": self.tenant_id,
            "scenario_key": self.scenario_key,
            "manifest_id": self.manifest_id,
            "generated_at": self.generated_at,
            "requires_human_approval": self.requires_human_approval,
            "policy": self.policy.to_dict(),
            "candidates": [candidate.to_dict() for candidate in self.candidates],
            "metadata": self.metadata,
        }

    def to_json(self, indent: int = 2) -> str:
        return json.dumps(self.to_dict(), indent=indent, default=str)


def netplan_emgi_document_digest(doc: NetPlanEmgiDocument | Mapping[str, Any]) -> str:
    """Canonical SHA256 of a netplan-emgi document, in object or wire form.

    OpsBoard pins an approval to this digest, so it must be computable from a
    stored payload and not only from a live document object.
    """

    data = doc.to_dict() if isinstance(doc, NetPlanEmgiDocument) else dict(doc)
    return hashlib.sha256(_canonical_json(data).encode("utf-8")).hexdigest()


def validate_netplan_emgi_document(doc: NetPlanEmgiDocument | Mapping[str, Any]) -> None:
    """Validate the wire shape of the netplan-emgi product contract."""

    data = doc.to_dict() if isinstance(doc, NetPlanEmgiDocument) else doc
    if not isinstance(data, Mapping):
        raise NetPlanEmgiContractError("netplan-emgi document must be a mapping")
    if data.get("contract_id") != CONTRACT_ID:
        raise NetPlanEmgiContractError(
            f"Invalid contract_id: expected '{CONTRACT_ID}', got '{data.get('contract_id')}'"
        )
    if data.get("contract_version") != CONTRACT_VERSION:
        raise NetPlanEmgiContractError(
            f"Invalid contract_version: expected '{CONTRACT_VERSION}', "
            f"got '{data.get('contract_version')}'"
        )
    for name in ("document_id", "tenant_id", "scenario_key", "manifest_id", "generated_at"):
        if _text(data.get(name)) is None:
            raise NetPlanEmgiContractError(f"{name} is required")
    if data.get("requires_human_approval") is not True:
        raise NetPlanEmgiContractError(
            "requires_human_approval must stay true; OpsBoard owns the binding decision"
        )
    policy = data.get("policy")
    if not isinstance(policy, Mapping) or _text(policy.get("policy_version")) is None:
        raise NetPlanEmgiContractError("policy.policy_version is required")
    candidates = data.get("candidates")
    if not isinstance(candidates, Sequence) or isinstance(candidates, (str, bytes)):
        raise NetPlanEmgiContractError("candidates must be an array")

    allowed = {admission.value for admission in CandidateAdmission}
    for candidate in candidates:
        if not isinstance(candidate, Mapping):
            raise NetPlanEmgiContractError("each candidate must be a mapping")
        if _text(candidate.get("candidate_site_id")) is None:
            raise NetPlanEmgiContractError("candidate_site_id is required")
        admission = candidate.get("admission")
        if admission not in allowed:
            raise NetPlanEmgiContractError(f"Invalid candidate admission: {admission!r}")
        evidence = candidate.get("evidence")
        if not isinstance(evidence, Mapping):
            raise NetPlanEmgiContractError("candidate evidence is required")
        if not evidence.get("policy_versions"):
            raise NetPlanEmgiContractError("candidate evidence must persist policy versions")
        refs = evidence.get("refs")
        if not isinstance(refs, Sequence) or isinstance(refs, (str, bytes)) or not refs:
            raise NetPlanEmgiContractError("candidate evidence must persist document refs")
        if admission == CandidateAdmission.ADMITTED.value:
            if candidate.get("candidate_input") is None:
                raise NetPlanEmgiContractError("an admitted candidate must carry solver inputs")
            if _text(evidence.get("manifest_id")) is None:
                raise NetPlanEmgiContractError(
                    "an admitted candidate must carry its point-in-time manifest"
                )
        elif candidate.get("candidate_input") is not None:
            raise NetPlanEmgiContractError("a withheld candidate must not carry solver inputs")


class _Verdict:
    """Accumulates admission downgrades and their reasons for one candidate."""

    def __init__(self) -> None:
        self.admission = CandidateAdmission.ADMITTED
        self._reasons: list[str] = []

    def downgrade(self, admission: CandidateAdmission, reason: str) -> None:
        if _ADMISSION_PRECEDENCE[admission] > _ADMISSION_PRECEDENCE[self.admission]:
            self.admission = admission
        if reason not in self._reasons:
            self._reasons.append(reason)

    @property
    def reasons(self) -> tuple[str, ...]:
        return tuple(self._reasons)


class NetPlanEmgiIntegrationService:
    """Builds NetPlan solver inputs from the versioned EMGI decision stack."""

    def __init__(
        self,
        policy: NetPlanEmgiPolicy | None = None,
        *,
        clock: Callable[[], datetime] | None = None,
        id_factory: Callable[[], str] | None = None,
    ) -> None:
        self.policy = policy or DEFAULT_POLICY
        self._clock = clock or (lambda: datetime.now(UTC))
        self._id_factory = id_factory or (lambda: uuid4().hex)

    def build_candidate(
        self,
        *,
        site_id: str,
        manifest_id: str,
        market_context: Any,
        sitescore_doc: Any,
        feasibility_doc: Any,
        economics_doc: Any,
        capacity_delta: int | None = None,
        tenant_id: str | None = None,
    ) -> NetPlanCandidateDecision:
        """Return the admission verdict and evidence for one candidate site."""

        verdict = _Verdict()
        expected_manifest_id = _text(manifest_id)
        if expected_manifest_id is None:
            verdict.downgrade(
                CandidateAdmission.WITHHELD_PROVENANCE, "Evaluation manifest is missing."
            )

        selected_snapshot: ContextSnapshot | None
        try:
            selected_snapshot = select_market_context(
                market_context, site_id=site_id,
                tenant_id=tenant_id or _text(_field(economics_doc, "tenant_id")),
            )
            context = selected_snapshot.context
        except SiteEconomicsInputError:
            selected_snapshot = None
            context = {}
        if not context:
            verdict.downgrade(
                CandidateAdmission.WITHHELD_PROVENANCE,
                "Market context does not cover this candidate site.",
            )
        elif not (_declares_contract(context, MARKET_CONTEXT_CONTRACT_ID)
                  or _declares_contract(market_context, MARKET_CONTEXT_CONTRACT_ID)):
            verdict.downgrade(
                CandidateAdmission.WITHHELD_PROVENANCE,
                f"Market context does not declare {MARKET_CONTEXT_CONTRACT_ID}.",
            )

        context_manifest_ids = _manifest_ids(context) | _manifest_ids(market_context)
        if expected_manifest_id is not None and expected_manifest_id not in context_manifest_ids:
            verdict.downgrade(
                CandidateAdmission.WITHHELD_PROVENANCE,
                "Market context manifest does not match the evaluation manifest.",
            )

        market_context_id = _market_context_id(context, market_context)
        if market_context_id is None:
            verdict.downgrade(
                CandidateAdmission.WITHHELD_PROVENANCE, "Market context identity is missing."
            )

        self._check_feasibility(feasibility_doc, market_context_id, verdict)
        self._check_economics(economics_doc, market_context_id, verdict)
        financial_basis = self._check_financial_basis(
            context,
            market_context,
            economics_doc,
            verdict,
            selected_snapshot=selected_snapshot,
        )
        actual_context_hash = _market_context_digest(context, market_context)
        if actual_context_hash is None or _field(economics_doc, "source_market_context_sha256") != actual_context_hash:
            verdict.downgrade(CandidateAdmission.WITHHELD_PROVENANCE,
                              "Economics source market context content hash mismatch or missing.")
        for label, source in (("Feasibility", feasibility_doc), ("SiteScore v3", sitescore_doc)):
            mapping = _as_mapping(source)
            metadata = _as_mapping(_field(source, "metadata"))
            hashes = [record["source_market_context_sha256"] for record in (mapping, metadata)
                      if "source_market_context_sha256" in record]
            if actual_context_hash is None or not hashes or any(
                value != actual_context_hash for value in hashes
            ):
                verdict.downgrade(CandidateAdmission.WITHHELD_PROVENANCE,
                                  label + " source market context content hash mismatch or missing.")
        for label, source in (("Feasibility", feasibility_doc), ("Economics", economics_doc)):
            if _field(source, "site_id") != site_id:
                verdict.downgrade(CandidateAdmission.WITHHELD_PROVENANCE,
                                  label + " document belongs to another site.")
        if tenant_id is not None and _field(economics_doc, "tenant_id") != tenant_id:
            verdict.downgrade(CandidateAdmission.WITHHELD_PROVENANCE,
                              "Economics document belongs to another tenant.")
        self._check_sitescore(sitescore_doc, site_id, expected_manifest_id, verdict)

        evidence = self._build_evidence(
            manifest_id=expected_manifest_id,
            market_context=market_context,
            context=context,
            market_context_id=market_context_id,
            sitescore_doc=sitescore_doc,
            feasibility_doc=feasibility_doc,
            economics_doc=economics_doc,
            financial_basis=financial_basis,
        )
        if evidence.policy_version("feasibility_gate") is None:
            verdict.downgrade(
                CandidateAdmission.WITHHELD_PROVENANCE,
                "Feasibility policy version is missing from the evidence chain.",
            )
        if evidence.policy_version("economics_engine") is None:
            verdict.downgrade(
                CandidateAdmission.WITHHELD_PROVENANCE,
                "Economics engine version is missing from the evidence chain.",
            )

        candidate_input: CandidateSiteInput | None = None
        if verdict.admission == CandidateAdmission.ADMITTED:
            candidate_input = self._build_candidate_input(
                site_id=site_id,
                economics_doc=economics_doc,
                evidence=evidence,
                capacity_delta=capacity_delta,
                verdict=verdict,
            )

        return NetPlanCandidateDecision(
            candidate_site_id=site_id,
            admission=verdict.admission,
            evidence=evidence,
            reasons=verdict.reasons,
            candidate_input=candidate_input,
        )

    def build_plan_document(
        self,
        *,
        tenant_id: str,
        scenario_key: str,
        manifest_id: str,
        market_context: Any,
        requests: Sequence[CandidateDecisionRequest],
        metadata: Mapping[str, Any] | None = None,
    ) -> NetPlanEmgiDocument:
        """Build the plan-level product OpsBoard reviews and approves."""

        candidates = tuple(
            self.build_candidate(
                site_id=request.site_id,
                manifest_id=manifest_id,
                market_context=market_context,
                sitescore_doc=request.sitescore_doc,
                feasibility_doc=request.feasibility_doc,
                economics_doc=request.economics_doc,
                capacity_delta=request.capacity_delta,
                tenant_id=tenant_id,
            )
            for request in requests
        )
        document = NetPlanEmgiDocument(
            document_id=f"netplan-emgi-{self._id_factory()}",
            tenant_id=tenant_id,
            scenario_key=scenario_key,
            manifest_id=manifest_id,
            candidates=candidates,
            policy=self.policy,
            generated_at=self._clock().isoformat(),
            metadata=dict(metadata or {}),
        )
        # Validate at the producer boundary so OpsBoard never has to review a
        # document that only resembles the netplan-emgi contract.
        validate_netplan_emgi_document(document)
        return document

    def _check_feasibility(
        self, document: Any, market_context_id: str | None, verdict: _Verdict
    ) -> None:
        if not self._check_contract(
            "Feasibility",
            document,
            FEASIBILITY_CONTRACT_ID,
            FEASIBILITY_CONTRACT_VERSION,
            verdict,
        ):
            return
        source_id = _source_market_context_id(document)
        if source_id is None:
            verdict.downgrade(
                CandidateAdmission.WITHHELD_PROVENANCE,
                "Feasibility document does not reference a market context.",
            )
        elif market_context_id is not None and source_id != market_context_id:
            verdict.downgrade(
                CandidateAdmission.WITHHELD_PROVENANCE,
                "Feasibility source market context mismatch.",
            )

        recommendation = _text(_field(_field(document, "decision"), "recommendation"))
        if recommendation is None:
            verdict.downgrade(
                CandidateAdmission.WITHHELD_INCOMPLETE, "Feasibility decision is missing."
            )
        elif recommendation == FeasibilityDecision.INFEASIBLE.value:
            verdict.downgrade(CandidateAdmission.REJECTED, "Site is physically infeasible.")
        elif recommendation == FeasibilityDecision.UNKNOWN_REQUIRES_SURVEY.value:
            verdict.downgrade(
                CandidateAdmission.WITHHELD_INCOMPLETE,
                "Feasibility is unknown and requires a survey.",
            )
        elif recommendation == FeasibilityDecision.CONDITIONAL.value:
            verdict.downgrade(
                CandidateAdmission.WITHHELD_INCOMPLETE,
                "Feasibility is conditional and requires resolution.",
            )
        elif recommendation != FeasibilityDecision.FEASIBLE.value:
            # An unrecognised value is not a pass: newer producers may add
            # decisions this policy version has never been reviewed against.
            verdict.downgrade(
                CandidateAdmission.WITHHELD_INCOMPLETE,
                f"Feasibility decision is unrecognized: {recommendation}.",
            )

    def _check_economics(
        self, document: Any, market_context_id: str | None, verdict: _Verdict
    ) -> None:
        if not self._check_contract(
            "Economics",
            document,
            ECONOMICS_CONTRACT_ID,
            ECONOMICS_CONTRACT_VERSION,
            verdict,
        ):
            return
        source_id = _source_market_context_id(document)
        if source_id is None:
            verdict.downgrade(
                CandidateAdmission.WITHHELD_PROVENANCE,
                "Economics document does not reference a market context.",
            )
        elif market_context_id is not None and source_id != market_context_id:
            verdict.downgrade(
                CandidateAdmission.WITHHELD_PROVENANCE,
                "Economics source market context mismatch.",
            )

        recommendation = _text(_field(_field(document, "decision"), "recommendation"))
        if recommendation is None:
            verdict.downgrade(
                CandidateAdmission.WITHHELD_INCOMPLETE, "Economics decision is missing."
            )
        elif recommendation == EconomicsDecision.REJECT.value:
            verdict.downgrade(CandidateAdmission.REJECTED, "Economics rejected the site.")
        elif recommendation == EconomicsDecision.CONDITIONAL_GO.value:
            verdict.downgrade(
                CandidateAdmission.WITHHELD_INCOMPLETE,
                "Economics is conditional and requires resolution.",
            )
        elif recommendation == EconomicsDecision.INVESTIGATE.value:
            verdict.downgrade(
                CandidateAdmission.WITHHELD_INCOMPLETE, "Economics requires investigation."
            )
        elif recommendation != EconomicsDecision.GO.value:
            verdict.downgrade(
                CandidateAdmission.WITHHELD_INCOMPLETE,
                f"Economics decision is unrecognized: {recommendation}.",
            )

    def _check_financial_basis(
        self,
        context: Mapping[str, Any],
        market_context: Any,
        economics_doc: Any,
        verdict: _Verdict,
        *,
        selected_snapshot: ContextSnapshot | None = None,
    ) -> tuple[tuple[str, Any], ...]:
        """Verify versioned as_of/currency/period/assumption/source bindings without recomputing SiteEconomics."""

        root = _as_mapping(market_context)
        is_wrapper = selected_snapshot is not None and selected_snapshot.document_id is not None

        def _ctx_value(name: str) -> Any:
            if name in context and context[name] is not None:
                return context[name]
            if name in root and root[name] is not None:
                return root[name]
            return None

        if is_wrapper:
            for field_name in _VERSIONED_BASIS_FIELDS:
                child_val = context.get(field_name)
                root_val = root.get(field_name)
                if child_val is not None and root_val is not None and child_val != root_val:
                    verdict.downgrade(
                        CandidateAdmission.WITHHELD_PROVENANCE,
                        "Market context wrapper and site context disagree on financial basis version.",
                    )
                    break

        econ_meta = _as_mapping(_field(economics_doc, "metadata"))
        recorded_doc_sha = _text(econ_meta.get("source_market_context_document_sha256"))
        recorded_doc_id = _text(econ_meta.get("source_market_context_document_id"))
        has_doc_meta = (
            "source_market_context_document_sha256" in econ_meta
            or "source_market_context_document_id" in econ_meta
        )
        has_versioned_context = any(
            _ctx_value(field_name) is not None for field_name in _VERSIONED_BASIS_FIELDS
        )
        has_outer_versioning = is_wrapper and any(
            root.get(field_name) is not None for field_name in _VERSIONED_BASIS_FIELDS
        )
        if selected_snapshot is not None:
            if has_doc_meta:
                if recorded_doc_sha != selected_snapshot.document_sha256:
                    verdict.downgrade(
                        CandidateAdmission.WITHHELD_PROVENANCE,
                        "Economics source market context document content hash mismatch.",
                    )
                if recorded_doc_id != selected_snapshot.document_id:
                    verdict.downgrade(
                        CandidateAdmission.WITHHELD_PROVENANCE,
                        "Economics source market context document identity mismatch.",
                    )
            elif has_versioned_context or has_outer_versioning:
                verdict.downgrade(
                    CandidateAdmission.WITHHELD_PROVENANCE,
                    "Economics document is missing producer market context document hash.",
                )

        ctx_as_of_raw = _ctx_value("as_of")
        ctx_effective_as_of_raw = _ctx_value("effective_as_of")
        ctx_knowledge_as_of_raw = _ctx_value("knowledge_as_of")
        ctx_currency_raw = _ctx_value("currency")
        ctx_period_grain_raw = _ctx_value("period_grain")
        ctx_period_key_raw = _ctx_value("period_key")
        ctx_dataset_version = _text(_ctx_value("dataset_version"))
        ctx_source_version = _text(_ctx_value("source_version"))
        ctx_product_version = _text(_ctx_value("product_version"))
        expected_sv = ctx_dataset_version or ctx_source_version or ctx_product_version

        ctx_currency: str | None = None
        if ctx_currency_raw is not None:
            ctx_currency = _text(ctx_currency_raw)
            if ctx_currency not in _SUPPORTED_CURRENCIES:
                verdict.downgrade(
                    CandidateAdmission.WITHHELD_PROVENANCE,
                    "Economics financial basis currency mismatch or unsupported.",
                )

        ctx_as_of: datetime | None = None
        if ctx_as_of_raw is not None:
            ctx_as_of = _parse_utc_instant(ctx_as_of_raw)
            if ctx_as_of is None:
                verdict.downgrade(
                    CandidateAdmission.WITHHELD_PROVENANCE,
                    "Economics financial basis as_of is invalid.",
                )

        ctx_effective_as_of: datetime | None = None
        if ctx_effective_as_of_raw is not None:
            ctx_effective_as_of = _parse_utc_instant(ctx_effective_as_of_raw)
            if ctx_effective_as_of is None:
                verdict.downgrade(
                    CandidateAdmission.WITHHELD_PROVENANCE,
                    "Market context effective_as_of is invalid.",
                )

        ctx_knowledge_as_of: datetime | None = None
        if ctx_knowledge_as_of_raw is not None:
            ctx_knowledge_as_of = _parse_utc_instant(ctx_knowledge_as_of_raw)
            if ctx_knowledge_as_of is None:
                verdict.downgrade(
                    CandidateAdmission.WITHHELD_PROVENANCE,
                    "Market context knowledge_as_of is invalid.",
                )

        if (
            ctx_effective_as_of is not None
            and ctx_as_of is not None
            and ctx_effective_as_of != ctx_as_of
        ):
            verdict.downgrade(
                CandidateAdmission.WITHHELD_PROVENANCE,
                "Market context effective_as_of disagrees with as_of.",
            )
        resolved_ctx_as_of = ctx_effective_as_of or ctx_as_of or ctx_knowledge_as_of

        if (
            ctx_period_grain_raw is not None
            and _text(ctx_period_grain_raw) not in _SUPPORTED_SOURCE_PERIOD_GRAINS
        ):
            verdict.downgrade(
                CandidateAdmission.WITHHELD_PROVENANCE,
                "Market context period_grain must be 'MONTHLY'.",
            )

        assumptions_map = _as_mapping(_field(economics_doc, "assumptions"))
        operating_snapshot = _as_mapping(econ_meta.get("operating_parameters_snapshot"))
        doc_format_code = _text(_field(economics_doc, "format_code"))
        doc_format_version = _text(_field(economics_doc, "format_version"))
        if (
            assumptions_map
            or has_versioned_context
            or _as_mapping(econ_meta.get("financial_basis"))
        ):
            assumption_gaps = economics_assumptions_contract_gaps(assumptions_map)
            if assumption_gaps:
                verdict.downgrade(
                    CandidateAdmission.WITHHELD_PROVENANCE,
                    "Economics assumptions snapshot is missing required producer-contract "
                    f"fields: {', '.join(assumption_gaps)}.",
                )
        if assumptions_map:
            assumptions_outlay = _number(assumptions_map.get("total_initial_cash_outlay"))
            metrics_outlay = _number(
                _field(_field(economics_doc, "metrics"), "total_initial_cash_outlay")
            )
            if (
                assumptions_outlay is None
                or metrics_outlay is None
                or not math.isclose(metrics_outlay, assumptions_outlay, rel_tol=0.0, abs_tol=1e-6)
            ):
                verdict.downgrade(
                    CandidateAdmission.WITHHELD_PROVENANCE,
                    "Economics metrics total_initial_cash_outlay does not match persisted assumptions snapshot.",
                )
            if operating_snapshot and not (
                _numbers_close(
                    operating_snapshot.get("monthly_base_rent"),
                    assumptions_map.get("monthly_base_rent"),
                )
                and _numbers_close(
                    operating_snapshot.get("area_ping"),
                    assumptions_map.get("area_ping"),
                )
                and _exact_int_equal(
                    operating_snapshot.get("lease_term_months"),
                    assumptions_map.get("lease_term_months"),
                )
                and _exact_int_equal(
                    operating_snapshot.get("lease_deposit_months"),
                    assumptions_map.get("lease_deposit_months"),
                )
                and _exact_int_equal(
                    operating_snapshot.get("rent_free_months"),
                    assumptions_map.get("rent_free_months"),
                )
            ):
                verdict.downgrade(
                    CandidateAdmission.WITHHELD_PROVENANCE,
                    "Economics operating_parameters_snapshot does not match persisted assumptions snapshot.",
                )
            target_snapshot = _as_mapping(econ_meta.get("target_format_snapshot"))
            if (
                doc_format_code is None
                or doc_format_version is None
                or doc_format_code != _text(assumptions_map.get("format_code"))
                or doc_format_version != _text(assumptions_map.get("format_version"))
                or (
                    target_snapshot
                    and (
                        doc_format_code != _text(target_snapshot.get("format_code"))
                        or doc_format_version != _text(target_snapshot.get("format_version"))
                    )
                )
            ):
                verdict.downgrade(
                    CandidateAdmission.WITHHELD_PROVENANCE,
                    "Economics format_code or format_version does not match persisted format snapshot.",
                )

        # Verify persisted metrics/decision/assumptions match the persisted base scenario summary
        # without recomputing SiteEconomics.
        scenarios_map = _as_mapping(_field(economics_doc, "scenarios"))
        base_scenario = _as_mapping(scenarios_map.get("base"))
        fb = _as_mapping(econ_meta.get("financial_basis"))
        if base_scenario:
            econ_metrics = _field(economics_doc, "metrics")
            metrics_ebitda = _number(_field(econ_metrics, "average_monthly_ebitda"))
            base_ebitda = _number(base_scenario.get("average_monthly_ebitda"))
            if (
                metrics_ebitda is None
                or base_ebitda is None
                or not math.isclose(metrics_ebitda, base_ebitda, rel_tol=0.0, abs_tol=1e-6)
            ):
                verdict.downgrade(
                    CandidateAdmission.WITHHELD_PROVENANCE,
                    "Economics metrics average_monthly_ebitda does not match persisted base scenario.",
                )
            for metric_name in ("levered_npv", "unlevered_npv"):
                metric_val = _number(_field(econ_metrics, metric_name))
                base_val = _number(base_scenario.get(metric_name))
                if (
                    metric_val is None
                    or base_val is None
                    or not math.isclose(metric_val, base_val, rel_tol=0.0, abs_tol=1e-6)
                ):
                    verdict.downgrade(
                        CandidateAdmission.WITHHELD_PROVENANCE,
                        f"Economics metrics {metric_name} does not match persisted base scenario.",
                    )
            if assumptions_map and not (
                _numbers_close(
                    base_scenario.get("monthly_rent"),
                    assumptions_map.get("monthly_base_rent"),
                )
                and _numbers_close(
                    base_scenario.get("demand_multiplier"),
                    assumptions_map.get("demand_multiplier"),
                )
                and _numbers_close(
                    base_scenario.get("competitor_discount"),
                    assumptions_map.get("competitor_discount"),
                )
            ):
                verdict.downgrade(
                    CandidateAdmission.WITHHELD_PROVENANCE,
                    "Economics persisted base scenario does not match persisted assumptions snapshot.",
                )
            doc_rec = _text(_field(_field(economics_doc, "decision"), "recommendation"))
            base_rec = _text(base_scenario.get("recommendation"))
            if doc_rec is not None and base_rec is not None and doc_rec != base_rec:
                verdict.downgrade(
                    CandidateAdmission.WITHHELD_PROVENANCE,
                    "Economics decision recommendation does not match persisted base scenario.",
                )
        elif (
            assumptions_map
            or has_versioned_context
            or bool(fb)
            or "scenarios" in _as_mapping(economics_doc)
        ):
            verdict.downgrade(
                CandidateAdmission.WITHHELD_PROVENANCE,
                "Economics document is missing persisted base scenario summary.",
            )

        hash_currency = ctx_currency or _text(fb.get("currency")) or "TWD"
        computed_assumptions_sha = compute_economics_assumptions_sha256(
            economics_doc, currency=hash_currency
        )

        # Case A: explicit financial_basis metadata stamped on the economics document.
        if fb:
            fb_as_of = _parse_utc_instant(fb.get("as_of"))
            if fb_as_of is None:
                verdict.downgrade(
                    CandidateAdmission.WITHHELD_PROVENANCE,
                    "Economics financial basis as_of is missing or invalid.",
                )
            elif resolved_ctx_as_of is not None and fb_as_of != resolved_ctx_as_of:
                verdict.downgrade(
                    CandidateAdmission.WITHHELD_PROVENANCE,
                    "Economics financial basis as_of mismatch.",
                )

            fb_effective_as_of: datetime | None = None
            if fb.get("effective_as_of") is not None:
                fb_effective_as_of = _parse_utc_instant(fb.get("effective_as_of"))
                if fb_effective_as_of is None:
                    verdict.downgrade(
                        CandidateAdmission.WITHHELD_PROVENANCE,
                        "Economics financial basis effective_as_of is invalid.",
                    )
                elif ctx_effective_as_of is not None and fb_effective_as_of != ctx_effective_as_of:
                    verdict.downgrade(
                        CandidateAdmission.WITHHELD_PROVENANCE,
                        "Economics financial basis effective_as_of mismatch.",
                    )
                elif fb_as_of is not None and fb_effective_as_of != fb_as_of:
                    verdict.downgrade(
                        CandidateAdmission.WITHHELD_PROVENANCE,
                        "Economics financial basis effective_as_of disagrees with as_of.",
                    )
            elif ctx_effective_as_of is not None:
                verdict.downgrade(
                    CandidateAdmission.WITHHELD_PROVENANCE,
                    "Economics financial basis effective_as_of is missing.",
                )

            fb_knowledge_as_of: datetime | None = None
            if fb.get("knowledge_as_of") is not None:
                fb_knowledge_as_of = _parse_utc_instant(fb.get("knowledge_as_of"))
                if fb_knowledge_as_of is None:
                    verdict.downgrade(
                        CandidateAdmission.WITHHELD_PROVENANCE,
                        "Economics financial basis knowledge_as_of is invalid.",
                    )
                elif ctx_knowledge_as_of is not None and fb_knowledge_as_of != ctx_knowledge_as_of:
                    verdict.downgrade(
                        CandidateAdmission.WITHHELD_PROVENANCE,
                        "Economics financial basis knowledge_as_of mismatch.",
                    )
            elif ctx_knowledge_as_of is not None:
                verdict.downgrade(
                    CandidateAdmission.WITHHELD_PROVENANCE,
                    "Economics financial basis knowledge_as_of is missing.",
                )

            fb_currency = _text(fb.get("currency"))
            if fb_currency not in _SUPPORTED_CURRENCIES:
                verdict.downgrade(
                    CandidateAdmission.WITHHELD_PROVENANCE,
                    "Economics financial basis currency is missing or unsupported.",
                )
            elif ctx_currency is not None and fb_currency != ctx_currency:
                verdict.downgrade(
                    CandidateAdmission.WITHHELD_PROVENANCE,
                    "Economics financial basis currency mismatch.",
                )

            fb_period_unit = _text(fb.get("period_unit"))
            if fb_period_unit not in _SUPPORTED_FINANCIAL_PERIOD_UNITS:
                verdict.downgrade(
                    CandidateAdmission.WITHHELD_PROVENANCE,
                    "Economics financial basis period_unit must be 'month'.",
                )

            fb_period_grain = _text(fb.get("period_grain"))
            if fb_period_grain not in _SUPPORTED_SOURCE_PERIOD_GRAINS:
                verdict.downgrade(
                    CandidateAdmission.WITHHELD_PROVENANCE,
                    "Economics financial basis period_grain must be 'MONTHLY'.",
                )
            elif ctx_period_grain_raw is not None and fb_period_grain != _text(ctx_period_grain_raw):
                verdict.downgrade(
                    CandidateAdmission.WITHHELD_PROVENANCE,
                    "Economics financial basis period_grain mismatch.",
                )

            fb_period_key = _text(fb.get("period_key"))
            if ctx_period_key_raw is not None and fb_period_key != _text(ctx_period_key_raw):
                verdict.downgrade(
                    CandidateAdmission.WITHHELD_PROVENANCE,
                    "Economics financial basis period_key mismatch.",
                )

            fb_source_version = _text(fb.get("source_version"))
            if expected_sv is not None and fb_source_version != expected_sv:
                verdict.downgrade(
                    CandidateAdmission.WITHHELD_PROVENANCE,
                    "Economics financial basis source_version mismatch.",
                )

            doc_horizon = _field(economics_doc, "horizon_months")
            if doc_horizon is not None and fb.get("horizon_months") != doc_horizon:
                verdict.downgrade(
                    CandidateAdmission.WITHHELD_PROVENANCE,
                    "Economics financial basis horizon_months mismatch.",
                )

            if (
                "lease_term_months" in assumptions_map
                and fb.get("lease_term_months") != assumptions_map["lease_term_months"]
            ):
                verdict.downgrade(
                    CandidateAdmission.WITHHELD_PROVENANCE,
                    "Economics financial basis lease_term_months mismatch.",
                )

            fb_assumption_version = _text(fb.get("assumption_version"))
            if fb_assumption_version is None:
                verdict.downgrade(
                    CandidateAdmission.WITHHELD_PROVENANCE,
                    "Economics financial basis assumption_version is missing.",
                )
            elif (
                computed_assumptions_sha is not None
                and doc_format_code is not None
                and doc_format_version is not None
            ):
                expected_assumption_version = (
                    f"{doc_format_code}:{doc_format_version}:{computed_assumptions_sha[:12]}"
                )
                if fb_assumption_version != expected_assumption_version:
                    verdict.downgrade(
                        CandidateAdmission.WITHHELD_PROVENANCE,
                        "Economics financial basis assumption_version mismatch.",
                    )

            fb_assumptions_sha = _text(fb.get("assumptions_sha256"))
            if fb_assumptions_sha is None:
                verdict.downgrade(
                    CandidateAdmission.WITHHELD_PROVENANCE,
                    "Economics financial basis assumptions_sha256 is missing.",
                )
            elif computed_assumptions_sha is None:
                verdict.downgrade(
                    CandidateAdmission.WITHHELD_PROVENANCE,
                    "Economics financial basis assumptions snapshot is missing or unverifiable.",
                )
            elif computed_assumptions_sha != fb_assumptions_sha:
                verdict.downgrade(
                    CandidateAdmission.WITHHELD_PROVENANCE,
                    "Economics financial basis assumptions content hash mismatch.",
                )

            return (
                ("as_of", fb_as_of.isoformat() if fb_as_of is not None else fb.get("as_of")),
                (
                    "effective_as_of",
                    fb_effective_as_of.isoformat()
                    if fb_effective_as_of is not None
                    else fb.get("effective_as_of"),
                ),
                (
                    "knowledge_as_of",
                    fb_knowledge_as_of.isoformat()
                    if fb_knowledge_as_of is not None
                    else fb.get("knowledge_as_of"),
                ),
                ("currency", fb_currency),
                ("period_unit", fb_period_unit),
                ("period_grain", fb_period_grain),
                ("period_key", fb_period_key),
                ("horizon_months", fb.get("horizon_months")),
                ("lease_term_months", fb.get("lease_term_months")),
                ("assumption_version", fb_assumption_version),
                ("assumptions_sha256", fb_assumptions_sha),
                ("source_version", fb_source_version),
                (
                    "valuation_perspective",
                    _text(fb.get("valuation_perspective"))
                    or "greenfield_cashflow_dcf_tax_shield",
                ),
                (
                    "depreciation_semantics",
                    _text(fb.get("depreciation_semantics"))
                    or "straight_line_tax_shield_over_useful_life",
                ),
            )

        # Case B: real SiteEconomicsDocument with full persisted assumptions snapshot.
        if computed_assumptions_sha is not None:
            resolved_as_of = resolved_ctx_as_of or _parse_utc_instant(
                _field(economics_doc, "evaluated_at")
            )
            if resolved_as_of is None:
                verdict.downgrade(
                    CandidateAdmission.WITHHELD_PROVENANCE,
                    "Economics financial basis as_of is missing or invalid.",
                )
            resolved_currency = ctx_currency or "TWD"
            resolved_period_grain = _text(ctx_period_grain_raw) or PeriodGrain.MONTHLY.value
            resolved_period_key = _text(ctx_period_key_raw)
            format_code = _text(_field(economics_doc, "format_code")) or "unknown"
            format_version = _text(_field(economics_doc, "format_version")) or "unknown"
            assumption_version = (
                f"{format_code}:{format_version}:{computed_assumptions_sha[:12]}"
            )
            lease_term_months = _as_mapping(_field(economics_doc, "assumptions")).get(
                "lease_term_months"
            )
            return (
                ("as_of", resolved_as_of.isoformat() if resolved_as_of is not None else None),
                (
                    "effective_as_of",
                    ctx_effective_as_of.isoformat() if ctx_effective_as_of is not None else None,
                ),
                (
                    "knowledge_as_of",
                    ctx_knowledge_as_of.isoformat() if ctx_knowledge_as_of is not None else None,
                ),
                ("currency", resolved_currency),
                ("period_unit", "month"),
                ("period_grain", resolved_period_grain),
                ("period_key", resolved_period_key),
                ("horizon_months", _field(economics_doc, "horizon_months")),
                ("lease_term_months", lease_term_months),
                ("assumption_version", assumption_version),
                ("assumptions_sha256", computed_assumptions_sha),
                ("source_version", expected_sv),
                ("valuation_perspective", "greenfield_cashflow_dcf_tax_shield"),
                ("depreciation_semantics", "straight_line_tax_shield_over_useful_life"),
            )

        # Case C: stripped wire document lacking both financial_basis and assumptions snapshot.
        has_partial_assumptions_snapshot = bool(
            _as_mapping(_field(economics_doc, "assumptions"))
            or any(
                key in econ_meta
                for key in (
                    "target_format_snapshot",
                    "target_format_sha256",
                    "operating_parameters_snapshot",
                )
            )
        )
        if has_versioned_context or has_partial_assumptions_snapshot:
            verdict.downgrade(
                CandidateAdmission.WITHHELD_PROVENANCE,
                "Economics document is missing verifiable financial basis or assumptions snapshot.",
            )
        return ()

    def _check_sitescore(
        self,
        document: Any,
        site_id: str,
        expected_manifest_id: str | None,
        verdict: _Verdict,
    ) -> None:
        if not self._check_contract(
            "SiteScore v3",
            document,
            SITESCORE_CONTRACT_ID,
            SITESCORE_CONTRACT_VERSION,
            verdict,
        ):
            return
        if not validate_sitescore_v3_payload(_as_mapping(document)):
            verdict.downgrade(
                CandidateAdmission.WITHHELD_INCOMPLETE,
                "SiteScore v3 state or component scores are invalid.",
            )
        if _text(_field(document, "site_id")) != site_id:
            verdict.downgrade(
                CandidateAdmission.WITHHELD_PROVENANCE,
                "SiteScore v3 document belongs to another site.",
            )
        manifest_id = _text(_field(document, "manifest_id"))
        if manifest_id is None:
            verdict.downgrade(
                CandidateAdmission.WITHHELD_PROVENANCE, "SiteScore v3 manifest is missing."
            )
        elif expected_manifest_id is not None and manifest_id != expected_manifest_id:
            verdict.downgrade(
                CandidateAdmission.WITHHELD_PROVENANCE, "SiteScore v3 manifest mismatch."
            )

        assessment = _field(document, "assessment")
        readiness = _text(_field(assessment, "readiness"))
        availability = _text(_field(assessment, "availability"))
        decision = _text(_field(assessment, "decision"))

        if readiness != DecisionReadiness.READY.value:
            verdict.downgrade(
                CandidateAdmission.WITHHELD_INCOMPLETE,
                f"SiteScore v3 decision readiness is {readiness or 'missing'}.",
            )
        if availability != ScoreAvailability.AVAILABLE.value:
            verdict.downgrade(
                CandidateAdmission.WITHHELD_INCOMPLETE,
                f"SiteScore v3 score availability is {availability or 'missing'}.",
            )
        if decision == SiteScoreDecision.NO_GO.value:
            verdict.downgrade(CandidateAdmission.REJECTED, "SiteScore v3 returned NO_GO.")
        elif decision != SiteScoreDecision.GO.value:
            verdict.downgrade(
                CandidateAdmission.WITHHELD_INCOMPLETE,
                f"SiteScore v3 decision is {decision or 'missing'}.",
            )

    def _check_contract(
        self,
        label: str,
        document: Any,
        contract_id: str,
        contract_version: str,
        verdict: _Verdict,
    ) -> bool:
        """Reject anything that does not declare the exact expected contract."""

        if document is None:
            verdict.downgrade(
                CandidateAdmission.WITHHELD_PROVENANCE, f"{label} document is missing."
            )
            return False
        actual_id = _text(_field(document, "contract_id"))
        actual_version = _text(_field(document, "contract_version"))
        if actual_id != contract_id:
            verdict.downgrade(
                CandidateAdmission.WITHHELD_PROVENANCE,
                f"{label} document declares contract {actual_id or 'none'}, "
                f"expected {contract_id}.",
            )
            return False
        if actual_version != contract_version:
            verdict.downgrade(
                CandidateAdmission.WITHHELD_PROVENANCE,
                f"{label} document declares version {actual_version or 'none'}, "
                f"expected {contract_version}.",
            )
            return False
        return True

    def _build_evidence(
        self,
        *,
        manifest_id: str | None,
        market_context: Any,
        context: Mapping[str, Any],
        market_context_id: str | None,
        sitescore_doc: Any,
        feasibility_doc: Any,
        economics_doc: Any,
        financial_basis: tuple[tuple[str, Any], ...] = (),
    ) -> DecisionEvidence:
        policy_versions: list[tuple[str, str]] = [
            ("netplan_emgi_integration", self.policy.policy_version)
        ]
        feasibility_policy = _text(
            _as_mapping(_field(feasibility_doc, "metadata")).get("policy_version")
        )
        if feasibility_policy is not None:
            policy_versions.append(("feasibility_gate", feasibility_policy))
        economics_engine = _text(_field(economics_doc, "engine_version"))
        if economics_engine is not None:
            policy_versions.append(("economics_engine", economics_engine))
        fb_map = dict(financial_basis)
        if fb_map.get("assumption_version"):
            policy_versions.append(("economics_assumption", str(fb_map["assumption_version"])))
        if fb_map.get("source_version"):
            policy_versions.append(("economics_source_version", str(fb_map["source_version"])))
        sitescore_version = _text(_field(sitescore_doc, "contract_version"))
        if sitescore_version is not None:
            policy_versions.append(("sitescore_contract", sitescore_version))
        product_version = _text(_field(market_context, "product_version")) or _text(
            context.get("product_version")
        )
        if product_version is not None:
            policy_versions.append(("market_context_product", product_version))

        market_context_digest = _market_context_digest(context, market_context)
        refs = (
            EvidenceRef(
                label="market_context",
                contract_id=MARKET_CONTEXT_CONTRACT_ID,
                contract_version=MARKET_CONTEXT_CONTRACT_VERSION,
                document_id=market_context_id,
                sha256=market_context_digest,
            ),
            self._evidence_ref("sitescore_v3", sitescore_doc, SITESCORE_CONTRACT_ID),
            self._evidence_ref("feasibility", feasibility_doc, FEASIBILITY_CONTRACT_ID),
            self._evidence_ref("economics", economics_doc, ECONOMICS_CONTRACT_ID),
        )
        return DecisionEvidence(
            manifest_id=manifest_id,
            market_context_id=market_context_id,
            market_context_sha256=market_context_digest,
            policy_versions=tuple(policy_versions),
            refs=refs,
            financial_basis=financial_basis,
        )

    @staticmethod
    def _evidence_ref(label: str, document: Any, fallback_contract_id: str) -> EvidenceRef:
        return EvidenceRef(
            label=label,
            contract_id=_text(_field(document, "contract_id")) or fallback_contract_id,
            contract_version=_text(_field(document, "contract_version")) or "unknown",
            document_id=_text(_field(document, "document_id")),
            sha256=_digest(document),
        )

    def _build_candidate_input(
        self,
        *,
        site_id: str,
        economics_doc: Any,
        evidence: DecisionEvidence,
        capacity_delta: int | None,
        verdict: _Verdict,
    ) -> CandidateSiteInput | None:
        """Map site economics onto the solver's candidate option.

        Every input is read explicitly; a missing or non-finite figure
        withholds the candidate instead of silently defaulting to a value that
        would make the site look cheap or safe.
        """

        metrics = _field(economics_doc, "metrics")
        monthly_ebitda = _number(_field(metrics, "average_monthly_ebitda"))
        open_cost = _number(_field(metrics, "total_initial_cash_outlay"))
        decision = _field(economics_doc, "decision")
        confidence = _number(_field(decision, "confidence_score"))

        if monthly_ebitda is None:
            verdict.downgrade(
                CandidateAdmission.WITHHELD_INCOMPLETE,
                "Economics metrics are missing an average monthly EBITDA.",
            )
        if open_cost is None:
            verdict.downgrade(
                CandidateAdmission.WITHHELD_INCOMPLETE,
                "Economics metrics are missing a total initial cash outlay.",
            )
        if confidence is None:
            verdict.downgrade(
                CandidateAdmission.WITHHELD_INCOMPLETE,
                "Economics decision is missing a confidence score.",
            )
        elif not 0.0 <= confidence <= 1.0:
            # Out of range is corrupt input; clamping it would quietly turn a
            # nonsense confidence into a zero-risk candidate.
            verdict.downgrade(
                CandidateAdmission.WITHHELD_INCOMPLETE,
                f"Economics confidence score is out of range: {confidence}.",
            )
            confidence = None
        if monthly_ebitda is None or open_cost is None or confidence is None:
            return None

        risk_flags = _field(decision, "risk_flags") or ()
        if isinstance(risk_flags, (str, bytes)) or not isinstance(risk_flags, Sequence):
            risk_flags = ()
        risk_score = _clamp(_clamp(1.0 - confidence) + self.policy.risk_per_flag * len(risk_flags))

        return CandidateSiteInput(
            candidate_site_id=site_id,
            expected_gross_margin=round(
                monthly_ebitda * self.policy.gross_margin_horizon_months, 4
            ),
            open_cost=round(open_cost, 4),
            risk_score=round(risk_score, 6),
            capacity_delta=(
                capacity_delta if capacity_delta is not None else self.policy.default_capacity_delta
            ),
            # The solver keeps these on the chosen action, so the executed plan
            # can be traced back to the exact documents that justified it.
            source_snapshot_ids=evidence.snapshot_ids,
        )


__all__ = [
    "CONTRACT_CATEGORY",
    "CONTRACT_ID",
    "CONTRACT_VERSION",
    "DEFAULT_POLICY",
    "INTEGRATION_POLICY_VERSION",
    "MARKET_CONTEXT_CONTRACT_ID",
    "MARKET_CONTEXT_CONTRACT_VERSION",
    "CandidateAdmission",
    "CandidateDecisionRequest",
    "DecisionEvidence",
    "EvidenceRef",
    "NetPlanCandidateDecision",
    "NetPlanEmgiContractError",
    "NetPlanEmgiDocument",
    "NetPlanEmgiIntegrationService",
    "NetPlanEmgiPolicy",
    "compute_economics_assumptions_sha256",
    "netplan_emgi_document_digest",
    "validate_netplan_emgi_document",
]
