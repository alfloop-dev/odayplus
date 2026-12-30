"""Lease contract primitives, admissibility checker, and dataset loader (ODP-FR-NET-002).

Single source of truth for NetPlan lease hard constraints (Decision D18, WP-32B).
Used identically by:
- the domain option builder (`modules/netplan/domain/planning.py`),
- the library MIP solver (`solver/netplan/optimizer.py`), and
- the production CP-SAT solver (`modules/netplan/application/production.py`).

Design invariants:
1. Missing (`None`) is strictly distinct from measured zero (`0.0`).
   `None` triggers fail-closed (`UNMEASURED`, `fail_closed_triggered=True`).
   Measured `0.0` is an admissible input (`FEASIBLE`).
2. `MOVE` enforces dual-side validation against both the source store's lease
   contract and the destination candidate site's commercial lease terms,
   including overlap duration and fitout grace offset.
3. Simulated pilot inputs are carried through the exact same schema and loader
   as authoritative exports, and always retain explicit `is_simulated`
   provenance so receipts and metadata never misrepresent simulated data as
   live or real-data validation.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

from solver.netplan.model import (
    LandlordConsentStatus,
    LeaseAdmissibilityResult,
    LeaseAdmissibilityStatus,
    NetworkAction,
    _require_bool,
)

DEFAULT_MAX_OVERLAP_DAYS = 60
SIMULATED_SOURCE_MARKERS = frozenset({"SIMULATED_PILOT", "MOCK_FIXTURE"})
VALID_STORE_SOURCE_SYSTEMS = frozenset(
    {"ERP_SAP", "CLM_DOCTRACK", "MANUAL_VERIFIED_EXPORT", "SIMULATED_PILOT", "MOCK_FIXTURE"}
)
VALID_CANDIDATE_SOURCE_FEEDS = frozenset(
    {"PARTNER_FEED_EXPANSION", "ASSISTED_INTAKE_VERIFIED", "SIMULATED_PILOT", "MOCK_FIXTURE"}
)

_QUARTER_RE = re.compile(r"^(?P<year>\d{4})-?Q(?P<quarter>[1-4])$")
_MONTH_RE = re.compile(r"^(?P<year>\d{4})-(?P<month>0[1-9]|1[0-2])$")
_DATE_RANGE_RE = re.compile(
    r"^(?P<start>\d{4}-\d{2}-\d{2})\.\.(?P<end>\d{4}-\d{2}-\d{2})$"
)


def _parse_date(value: date | str | None, *, field_name: str) -> date | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        raise ValueError(f"{field_name} must be a date, not datetime: {value!r}")
    if isinstance(value, date):
        return value
    raw = str(value).strip()
    if not raw:
        return None
    try:
        return date.fromisoformat(raw)
    except ValueError as exc:
        raise ValueError(f"invalid ISO date for {field_name}: {value!r}") from exc


def _validate_evaluation_window(evaluation_date: date, horizon_end: date) -> None:
    if isinstance(evaluation_date, datetime) or not isinstance(evaluation_date, date):
        raise ValueError(
            "evaluation_date must be a datetime.date (not datetime), "
            f"got {evaluation_date!r} ({type(evaluation_date).__name__})"
        )
    if isinstance(horizon_end, datetime) or not isinstance(horizon_end, date):
        raise ValueError(
            "horizon_end must be a datetime.date (not datetime), "
            f"got {horizon_end!r} ({type(horizon_end).__name__})"
        )
    if evaluation_date > horizon_end:
        raise ValueError(
            f"evaluation_date ({evaluation_date.isoformat()}) cannot be after "
            f"horizon_end ({horizon_end.isoformat()})"
        )


def _earliest_contractual_exit_date(
    store: StoreLeaseContract,
    *,
    evaluation_date: date,
) -> date:
    """Return the earliest exit date permitted by ``store`` as of ``evaluation_date``.

    When ``break_clause_allowed`` is True, the tenant may exercise the early
    break clause after ``break_notice_months`` even if natural expiry also
    falls within the planning horizon; whichever occurs first governs the
    earliest feasible exit. When ``break_clause_allowed`` is False, only
    natural expiry at ``lease_expiry_date`` is permitted.
    """
    if store.break_clause_allowed:
        earliest_break = evaluation_date + timedelta(
            days=store.break_notice_months * 30
        )
        return min(store.lease_expiry_date, earliest_break)
    return store.lease_expiry_date


def _require_date(value: date | str, *, field_name: str) -> date:
    parsed = _parse_date(value, field_name=field_name)
    if parsed is None:
        raise ValueError(f"{field_name} is required and must be a valid ISO date")
    return parsed


def _optional_non_negative_float(value: Any, *, field_name: str) -> float | None:
    if value is None:
        return None
    numeric = float(value)
    if numeric < 0.0:
        raise ValueError(f"{field_name} must be non-negative, got {numeric}")
    return numeric


def _optional_non_negative_int(value: Any, *, field_name: str) -> int | None:
    if value is None:
        return None
    numeric = int(value)
    if numeric < 0:
        raise ValueError(f"{field_name} must be non-negative, got {numeric}")
    return numeric


def parse_planning_horizon(planning_horizon: str) -> tuple[date, date]:
    """Resolve a planning horizon string (e.g. '2026Q4', '2026-Q4', '2026-10', or 'YYYY-MM-DD..YYYY-MM-DD')."""
    cleaned = str(planning_horizon or "").strip()
    quarter_match = _QUARTER_RE.fullmatch(cleaned)
    if quarter_match:
        year = int(quarter_match.group("year"))
        quarter = int(quarter_match.group("quarter"))
        start_month = (quarter - 1) * 3 + 1
        start_date = date(year, start_month, 1)
        if quarter == 4:
            end_date = date(year, 12, 31)
        else:
            end_date = date(year, start_month + 3, 1) - timedelta(days=1)
        return start_date, end_date

    month_match = _MONTH_RE.fullmatch(cleaned)
    if month_match:
        year = int(month_match.group("year"))
        month = int(month_match.group("month"))
        start_date = date(year, month, 1)
        if month == 12:
            end_date = date(year, 12, 31)
        else:
            end_date = date(year, month + 1, 1) - timedelta(days=1)
        return start_date, end_date

    range_match = _DATE_RANGE_RE.fullmatch(cleaned)
    if range_match:
        start_date = date.fromisoformat(range_match.group("start"))
        end_date = date.fromisoformat(range_match.group("end"))
        if end_date < start_date:
            raise ValueError(
                f"planning_horizon end {end_date} precedes start {start_date}"
            )
        return start_date, end_date

    raise ValueError(
        f"unsupported planning_horizon {planning_horizon!r}; expected 'YYYYQn', 'YYYY-Qn', 'YYYY-MM', or 'YYYY-MM-DD..YYYY-MM-DD'"
    )


@dataclass(frozen=True)
class StoreLeaseContract:
    """Authoritative or clearly flagged simulated lease snapshot for an existing store."""

    store_id: str
    lease_contract_id: str
    lease_start_date: date
    lease_expiry_date: date
    monthly_rent: float
    deposit_amount: float
    break_clause_allowed: bool
    break_notice_months: int
    early_termination_penalty: float | None = None
    restoration_cost_estimate: float | None = None
    renewal_option_flag: bool = False
    renewal_notice_deadline_days: int | None = None
    rent_escalation_cap_rate: float | None = None
    landlord_consent_status: LandlordConsentStatus = LandlordConsentStatus.UNKNOWN
    alteration_permitted: bool = False
    source_system: str = "MANUAL_VERIFIED_EXPORT"
    source_snapshot_id: str = ""
    is_simulated: bool = False

    def __post_init__(self) -> None:
        if not self.store_id.strip():
            raise ValueError("store_id must be non-empty")
        if not self.lease_contract_id.strip():
            raise ValueError("lease_contract_id must be non-empty")
        _require_bool(self.break_clause_allowed, field_name="break_clause_allowed")
        _require_bool(self.renewal_option_flag, field_name="renewal_option_flag")
        _require_bool(self.alteration_permitted, field_name="alteration_permitted")
        _require_bool(self.is_simulated, field_name="is_simulated")
        if self.lease_expiry_date < self.lease_start_date:
            raise ValueError(
                f"lease_expiry_date ({self.lease_expiry_date}) must be >= "
                f"lease_start_date ({self.lease_start_date})"
            )
        if self.monthly_rent < 0.0:
            raise ValueError("monthly_rent must be >= 0.0")
        if self.deposit_amount < 0.0:
            raise ValueError("deposit_amount must be >= 0.0")
        if self.break_notice_months < 0:
            raise ValueError("break_notice_months must be >= 0")
        if self.early_termination_penalty is not None and self.early_termination_penalty < 0.0:
            raise ValueError("early_termination_penalty must be >= 0.0 or None")
        if self.restoration_cost_estimate is not None and self.restoration_cost_estimate < 0.0:
            raise ValueError("restoration_cost_estimate must be >= 0.0 or None")
        if self.renewal_notice_deadline_days is not None and self.renewal_notice_deadline_days < 0:
            raise ValueError("renewal_notice_deadline_days must be >= 0 or None")
        if self.rent_escalation_cap_rate is not None and not (
            0.0 <= self.rent_escalation_cap_rate <= 1.0
        ):
            raise ValueError("rent_escalation_cap_rate must be in [0.0, 1.0] or None")
        if self.source_system not in VALID_STORE_SOURCE_SYSTEMS:
            raise ValueError(
                f"unsupported source_system {self.source_system!r}; "
                f"expected one of {sorted(VALID_STORE_SOURCE_SYSTEMS)}"
            )
        if not self.source_snapshot_id.strip():
            raise ValueError("source_snapshot_id must be non-empty")

    @property
    def effective_is_simulated(self) -> bool:
        return self.is_simulated or self.source_system in SIMULATED_SOURCE_MARKERS

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any]) -> StoreLeaseContract:
        source_system = str(data.get("source_system", "MANUAL_VERIFIED_EXPORT"))
        explicit_sim = _require_bool(
            data.get("is_simulated", False), field_name="is_simulated"
        )
        return cls(
            store_id=str(data["store_id"]),
            lease_contract_id=str(data["lease_contract_id"]),
            lease_start_date=_require_date(
                data["lease_start_date"], field_name="lease_start_date"
            ),
            lease_expiry_date=_require_date(
                data["lease_expiry_date"], field_name="lease_expiry_date"
            ),
            monthly_rent=float(data["monthly_rent"]),
            deposit_amount=float(data["deposit_amount"]),
            break_clause_allowed=_require_bool(
                data["break_clause_allowed"], field_name="break_clause_allowed"
            ),
            break_notice_months=int(data["break_notice_months"]),
            early_termination_penalty=_optional_non_negative_float(
                data.get("early_termination_penalty"),
                field_name="early_termination_penalty",
            ),
            restoration_cost_estimate=_optional_non_negative_float(
                data.get("restoration_cost_estimate"),
                field_name="restoration_cost_estimate",
            ),
            renewal_option_flag=_require_bool(
                data["renewal_option_flag"], field_name="renewal_option_flag"
            ),
            renewal_notice_deadline_days=_optional_non_negative_int(
                data.get("renewal_notice_deadline_days"),
                field_name="renewal_notice_deadline_days",
            ),
            rent_escalation_cap_rate=_optional_non_negative_float(
                data.get("rent_escalation_cap_rate"),
                field_name="rent_escalation_cap_rate",
            ),
            landlord_consent_status=LandlordConsentStatus(
                str(data["landlord_consent_status"]).upper()
            ),
            alteration_permitted=_require_bool(
                data["alteration_permitted"], field_name="alteration_permitted"
            ),
            source_system=source_system,
            source_snapshot_id=str(data["source_snapshot_id"]),
            is_simulated=explicit_sim or source_system in SIMULATED_SOURCE_MARKERS,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "store_id": self.store_id,
            "lease_contract_id": self.lease_contract_id,
            "lease_start_date": self.lease_start_date.isoformat(),
            "lease_expiry_date": self.lease_expiry_date.isoformat(),
            "monthly_rent": self.monthly_rent,
            "deposit_amount": self.deposit_amount,
            "break_clause_allowed": self.break_clause_allowed,
            "break_notice_months": self.break_notice_months,
            "early_termination_penalty": self.early_termination_penalty,
            "restoration_cost_estimate": self.restoration_cost_estimate,
            "renewal_option_flag": self.renewal_option_flag,
            "renewal_notice_deadline_days": self.renewal_notice_deadline_days,
            "rent_escalation_cap_rate": self.rent_escalation_cap_rate,
            "landlord_consent_status": self.landlord_consent_status.value,
            "alteration_permitted": self.alteration_permitted,
            "source_system": self.source_system,
            "source_snapshot_id": self.source_snapshot_id,
            "is_simulated": self.effective_is_simulated,
        }


@dataclass(frozen=True)
class CandidateSiteLeaseTerms:
    """Authoritative or clearly flagged simulated lease terms for a candidate site."""

    candidate_site_id: str
    listing_id: str
    available_from: date | None
    available_to: date | None = None
    signing_deadline: date | None = None
    target_lease_term_years: int = 3
    expected_monthly_rent: float = 0.0
    security_deposit: float | None = None
    fitout_grace_days: int = 0
    zoning_commercial_permitted: bool = True
    source_feed_id: str = "PARTNER_FEED_EXPANSION"
    source_snapshot_id: str = ""
    is_simulated: bool = False

    def __post_init__(self) -> None:
        if not self.candidate_site_id.strip():
            raise ValueError("candidate_site_id must be non-empty")
        if not self.listing_id.strip():
            raise ValueError("listing_id must be non-empty")
        _require_bool(
            self.zoning_commercial_permitted,
            field_name="zoning_commercial_permitted",
        )
        _require_bool(self.is_simulated, field_name="is_simulated")
        if (
            self.available_from is not None
            and self.available_to is not None
            and self.available_to < self.available_from
        ):
            raise ValueError(
                f"available_to ({self.available_to}) must be >= "
                f"available_from ({self.available_from})"
            )
        if self.target_lease_term_years < 1:
            raise ValueError("target_lease_term_years must be >= 1")
        if self.expected_monthly_rent < 0.0:
            raise ValueError("expected_monthly_rent must be >= 0.0")
        if self.security_deposit is not None and self.security_deposit < 0.0:
            raise ValueError("security_deposit must be >= 0.0 or None")
        if self.fitout_grace_days < 0:
            raise ValueError("fitout_grace_days must be >= 0")
        if self.source_feed_id not in VALID_CANDIDATE_SOURCE_FEEDS:
            raise ValueError(
                f"unsupported source_feed_id {self.source_feed_id!r}; "
                f"expected one of {sorted(VALID_CANDIDATE_SOURCE_FEEDS)}"
            )
        if not self.source_snapshot_id.strip():
            raise ValueError("source_snapshot_id must be non-empty")

    @property
    def effective_is_simulated(self) -> bool:
        return self.is_simulated or self.source_feed_id in SIMULATED_SOURCE_MARKERS

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any]) -> CandidateSiteLeaseTerms:
        source_feed_id = str(data.get("source_feed_id", "PARTNER_FEED_EXPANSION"))
        explicit_sim = _require_bool(
            data.get("is_simulated", False), field_name="is_simulated"
        )
        return cls(
            candidate_site_id=str(data["candidate_site_id"]),
            listing_id=str(data["listing_id"]),
            available_from=_parse_date(
                data.get("available_from"), field_name="available_from"
            ),
            available_to=_parse_date(
                data.get("available_to"), field_name="available_to"
            ),
            signing_deadline=_parse_date(
                data.get("signing_deadline"), field_name="signing_deadline"
            ),
            target_lease_term_years=int(data["target_lease_term_years"]),
            expected_monthly_rent=float(data["expected_monthly_rent"]),
            security_deposit=_optional_non_negative_float(
                data.get("security_deposit"), field_name="security_deposit"
            ),
            fitout_grace_days=int(data.get("fitout_grace_days", 0)),
            zoning_commercial_permitted=_require_bool(
                data["zoning_commercial_permitted"],
                field_name="zoning_commercial_permitted",
            ),
            source_feed_id=source_feed_id,
            source_snapshot_id=str(data["source_snapshot_id"]),
            is_simulated=explicit_sim or source_feed_id in SIMULATED_SOURCE_MARKERS,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "candidate_site_id": self.candidate_site_id,
            "listing_id": self.listing_id,
            "available_from": (
                self.available_from.isoformat() if self.available_from is not None else None
            ),
            "available_to": (
                self.available_to.isoformat() if self.available_to is not None else None
            ),
            "signing_deadline": (
                self.signing_deadline.isoformat()
                if self.signing_deadline is not None
                else None
            ),
            "target_lease_term_years": self.target_lease_term_years,
            "expected_monthly_rent": self.expected_monthly_rent,
            "security_deposit": self.security_deposit,
            "fitout_grace_days": self.fitout_grace_days,
            "zoning_commercial_permitted": self.zoning_commercial_permitted,
            "source_feed_id": self.source_feed_id,
            "source_snapshot_id": self.source_snapshot_id,
            "is_simulated": self.effective_is_simulated,
        }


@dataclass(frozen=True)
class LeaseDataset:
    """Canonical lease dataset loaded identically for simulated or real exports."""

    existing_stores: tuple[StoreLeaseContract, ...]
    candidate_sites: tuple[CandidateSiteLeaseTerms, ...]
    dataset_id: str = ""
    is_simulated: bool = False

    def __post_init__(self) -> None:
        _require_bool(self.is_simulated, field_name="is_simulated")
        if not self.is_simulated:
            return
        # A dataset declared SIMULATED marks every record it carries. Rows are
        # persisted and re-read individually, so the flag has to live on each
        # row or a simulated input would read back as authoritative evidence.
        object.__setattr__(
            self,
            "existing_stores",
            tuple(
                contract
                if contract.is_simulated
                else replace(contract, is_simulated=True)
                for contract in self.existing_stores
            ),
        )
        object.__setattr__(
            self,
            "candidate_sites",
            tuple(
                terms if terms.is_simulated else replace(terms, is_simulated=True)
                for terms in self.candidate_sites
            ),
        )

    @property
    def stores_by_id(self) -> dict[str, StoreLeaseContract]:
        return {contract.store_id: contract for contract in self.existing_stores}

    @property
    def candidates_by_id(self) -> dict[str, CandidateSiteLeaseTerms]:
        return {terms.candidate_site_id: terms for terms in self.candidate_sites}

    @property
    def any_simulated(self) -> bool:
        return (
            self.is_simulated
            or any(c.effective_is_simulated for c in self.existing_stores)
            or any(s.effective_is_simulated for s in self.candidate_sites)
        )


def parse_lease_dataset(payload: Mapping[str, Any]) -> LeaseDataset:
    """Parse a canonical lease dataset payload (real H05 export or simulated pilot)."""
    metadata = payload.get("metadata", {})
    raw_dataset_simulated = (
        payload["is_simulated"]
        if "is_simulated" in payload
        else metadata.get("is_simulated", False)
    )
    dataset_simulated = _require_bool(
        raw_dataset_simulated, field_name="is_simulated"
    )
    dataset_id = str(
        payload.get("dataset_id", metadata.get("dataset_id", ""))
    )

    raw_stores = payload.get("existing_stores", ())
    raw_candidates = payload.get("candidate_sites", ())

    def _row_simulated(item: Mapping[str, Any], *, record_id: str) -> bool:
        row_flag = _require_bool(
            item.get("is_simulated", dataset_simulated), field_name="is_simulated"
        )
        if dataset_simulated and not row_flag:
            raise ValueError(
                f"lease record {record_id!r} declares is_simulated=false inside a "
                "dataset declared is_simulated=true; a simulated dataset cannot "
                "carry authoritative rows"
            )
        return row_flag

    stores = tuple(
        StoreLeaseContract.from_mapping(
            {
                **dict(item),
                "is_simulated": _row_simulated(
                    item, record_id=str(item.get("store_id", "?"))
                ),
            }
        )
        for item in raw_stores
    )
    candidates = tuple(
        CandidateSiteLeaseTerms.from_mapping(
            {
                **dict(item),
                "is_simulated": _row_simulated(
                    item, record_id=str(item.get("candidate_site_id", "?"))
                ),
            }
        )
        for item in raw_candidates
    )
    return LeaseDataset(
        existing_stores=stores,
        candidate_sites=candidates,
        dataset_id=dataset_id,
        is_simulated=dataset_simulated
        or any(s.effective_is_simulated for s in stores)
        or any(c.effective_is_simulated for c in candidates),
    )


def load_lease_dataset(path: str | Path) -> LeaseDataset:
    """Load a canonical lease dataset JSON file from disk."""
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(raw, Mapping):
        raise ValueError("lease dataset root must be a JSON object")
    return parse_lease_dataset(raw)


class LeaseAdmissibilityChecker:
    """Deterministic hard-constraint evaluator for NetPlan lease admissibility."""

    def __init__(
        self,
        *,
        max_overlap_days: int = DEFAULT_MAX_OVERLAP_DAYS,
        require_signing_deadline: bool = True,
        min_improve_remaining_months: int = 0,
    ) -> None:
        if max_overlap_days < 0:
            raise ValueError("max_overlap_days must be >= 0")
        if min_improve_remaining_months < 0:
            raise ValueError("min_improve_remaining_months must be >= 0")
        self.max_overlap_days = max_overlap_days
        self.require_signing_deadline = require_signing_deadline
        self.min_improve_remaining_months = min_improve_remaining_months

    def evaluate_existing_store(
        self,
        store: StoreLeaseContract | None,
        action: NetworkAction,
        *,
        evaluation_date: date,
        horizon_end: date,
        entity_id: str | None = None,
        base_keep_cost: float = 0.0,
        base_improve_cost: float = 0.0,
    ) -> LeaseAdmissibilityResult:
        _validate_evaluation_window(evaluation_date, horizon_end)
        resolved_id = entity_id or (store.store_id if store is not None else "unknown-store")
        if action not in {NetworkAction.KEEP, NetworkAction.IMPROVE, NetworkAction.EXIT}:
            raise ValueError(
                f"evaluate_existing_store handles KEEP/IMPROVE/EXIT, got {action.value}"
            )
        if store is None:
            return LeaseAdmissibilityResult(
                entity_id=resolved_id,
                action=action,
                status=LeaseAdmissibilityStatus.UNMEASURED,
                fail_closed_triggered=True,
                adjusted_budget_cost=None,
                overlap_window_days=None,
                reason=f"Missing store lease contract for {resolved_id}; fail-closed rejection for {action.value}.",
                evidence_snapshot_id="missing-store-lease-contract",
                is_simulated=False,
            )
        if entity_id is not None and entity_id.strip() != store.store_id.strip():
            raise ValueError(
                f"store lease contract store_id {store.store_id!r} does not match expected entity_id {entity_id!r}"
            )

        snap = store.source_snapshot_id
        sim = store.effective_is_simulated

        if store.lease_start_date > evaluation_date:
            return LeaseAdmissibilityResult(
                entity_id=store.store_id,
                action=action,
                status=LeaseAdmissibilityStatus.INFEASIBLE_WINDOW,
                fail_closed_triggered=True,
                adjusted_budget_cost=None,
                overlap_window_days=None,
                reason=(
                    f"Lease contract is not yet in effect: lease_start_date "
                    f"({store.lease_start_date.isoformat()}) is after evaluation_date "
                    f"({evaluation_date.isoformat()})."
                ),
                evidence_snapshot_id=snap,
                is_simulated=sim,
            )

        if action is NetworkAction.KEEP:
            if horizon_end <= store.lease_expiry_date:
                return LeaseAdmissibilityResult(
                    entity_id=store.store_id,
                    action=NetworkAction.KEEP,
                    status=LeaseAdmissibilityStatus.FEASIBLE,
                    fail_closed_triggered=False,
                    adjusted_budget_cost=float(base_keep_cost),
                    overlap_window_days=None,
                    reason=(
                        f"Lease valid from {store.lease_start_date.isoformat()} through "
                        f"{store.lease_expiry_date.isoformat()}, covering horizon "
                        f"{evaluation_date.isoformat()}..{horizon_end.isoformat()}."
                    ),
                    evidence_snapshot_id=snap,
                    is_simulated=sim,
                    lease_cost_delta=0.0,
                )
            if not store.renewal_option_flag:
                return LeaseAdmissibilityResult(
                    entity_id=store.store_id,
                    action=NetworkAction.KEEP,
                    status=LeaseAdmissibilityStatus.INFEASIBLE_WINDOW,
                    fail_closed_triggered=True,
                    adjusted_budget_cost=None,
                    overlap_window_days=None,
                    reason=(
                        f"Lease expires {store.lease_expiry_date.isoformat()} before horizon end "
                        f"{horizon_end.isoformat()} and renewal_option_flag is false."
                    ),
                    evidence_snapshot_id=snap,
                    is_simulated=sim,
                )
            if store.landlord_consent_status is LandlordConsentStatus.REJECTED:
                return LeaseAdmissibilityResult(
                    entity_id=store.store_id,
                    action=NetworkAction.KEEP,
                    status=LeaseAdmissibilityStatus.INFEASIBLE_LANDLORD,
                    fail_closed_triggered=True,
                    adjusted_budget_cost=None,
                    overlap_window_days=None,
                    reason=(
                        f"Lease expires {store.lease_expiry_date.isoformat()} and landlord "
                        "rejected renewal (landlord_consent_status=REJECTED)."
                    ),
                    evidence_snapshot_id=snap,
                    is_simulated=sim,
                )
            if store.landlord_consent_status is LandlordConsentStatus.UNKNOWN:
                return LeaseAdmissibilityResult(
                    entity_id=store.store_id,
                    action=NetworkAction.KEEP,
                    status=LeaseAdmissibilityStatus.UNMEASURED,
                    fail_closed_triggered=True,
                    adjusted_budget_cost=None,
                    overlap_window_days=None,
                    reason=(
                        f"Lease expires {store.lease_expiry_date.isoformat()} before horizon end "
                        "and landlord_consent_status is UNKNOWN; fail-closed rejection."
                    ),
                    evidence_snapshot_id=snap,
                    is_simulated=sim,
                )
            if store.renewal_notice_deadline_days is not None:
                cutoff = store.lease_expiry_date - timedelta(
                    days=store.renewal_notice_deadline_days
                )
                if (
                    evaluation_date > cutoff
                    and store.landlord_consent_status is not LandlordConsentStatus.APPROVED
                ):
                    return LeaseAdmissibilityResult(
                        entity_id=store.store_id,
                        action=NetworkAction.KEEP,
                        status=LeaseAdmissibilityStatus.INFEASIBLE_WINDOW,
                        fail_closed_triggered=True,
                        adjusted_budget_cost=None,
                        overlap_window_days=None,
                        reason=(
                            f"Renewal notice deadline ({cutoff.isoformat()}) passed before "
                            f"evaluation date ({evaluation_date.isoformat()}) without landlord approval."
                        ),
                        evidence_snapshot_id=snap,
                        is_simulated=sim,
                    )
            return LeaseAdmissibilityResult(
                entity_id=store.store_id,
                action=NetworkAction.KEEP,
                status=LeaseAdmissibilityStatus.FEASIBLE,
                fail_closed_triggered=False,
                adjusted_budget_cost=float(base_keep_cost),
                overlap_window_days=None,
                reason=(
                    f"Renewal option available with landlord consent {store.landlord_consent_status.value} "
                    f"beyond expiry {store.lease_expiry_date.isoformat()}."
                ),
                evidence_snapshot_id=snap,
                is_simulated=sim,
                lease_cost_delta=0.0,
            )

        if action is NetworkAction.IMPROVE:
            if not store.alteration_permitted:
                return LeaseAdmissibilityResult(
                    entity_id=store.store_id,
                    action=NetworkAction.IMPROVE,
                    status=LeaseAdmissibilityStatus.INFEASIBLE_LANDLORD,
                    fail_closed_triggered=True,
                    adjusted_budget_cost=None,
                    overlap_window_days=None,
                    reason="Lease agreement forbids structural alteration (alteration_permitted=false).",
                    evidence_snapshot_id=snap,
                    is_simulated=sim,
                )
            if store.landlord_consent_status is LandlordConsentStatus.UNKNOWN:
                return LeaseAdmissibilityResult(
                    entity_id=store.store_id,
                    action=NetworkAction.IMPROVE,
                    status=LeaseAdmissibilityStatus.UNMEASURED,
                    fail_closed_triggered=True,
                    adjusted_budget_cost=None,
                    overlap_window_days=None,
                    reason="Landlord consent status is UNKNOWN for IMPROVE; fail-closed rejection.",
                    evidence_snapshot_id=snap,
                    is_simulated=sim,
                )
            if store.landlord_consent_status is not LandlordConsentStatus.APPROVED:
                return LeaseAdmissibilityResult(
                    entity_id=store.store_id,
                    action=NetworkAction.IMPROVE,
                    status=LeaseAdmissibilityStatus.INFEASIBLE_LANDLORD,
                    fail_closed_triggered=True,
                    adjusted_budget_cost=None,
                    overlap_window_days=None,
                    reason=(
                        f"IMPROVE requires landlord_consent_status=APPROVED, "
                        f"got {store.landlord_consent_status.value}."
                    ),
                    evidence_snapshot_id=snap,
                    is_simulated=sim,
                )
            if horizon_end > store.lease_expiry_date and not store.renewal_option_flag:
                return LeaseAdmissibilityResult(
                    entity_id=store.store_id,
                    action=NetworkAction.IMPROVE,
                    status=LeaseAdmissibilityStatus.INFEASIBLE_WINDOW,
                    fail_closed_triggered=True,
                    adjusted_budget_cost=None,
                    overlap_window_days=None,
                    reason=(
                        f"Lease expires {store.lease_expiry_date.isoformat()} before horizon end "
                        f"{horizon_end.isoformat()} without renewal option."
                    ),
                    evidence_snapshot_id=snap,
                    is_simulated=sim,
                )
            if self.min_improve_remaining_months > 0 and not store.renewal_option_flag:
                remaining_days = (store.lease_expiry_date - evaluation_date).days
                required_days = self.min_improve_remaining_months * 30
                if remaining_days < required_days:
                    return LeaseAdmissibilityResult(
                        entity_id=store.store_id,
                        action=NetworkAction.IMPROVE,
                        status=LeaseAdmissibilityStatus.INFEASIBLE_WINDOW,
                        fail_closed_triggered=True,
                        adjusted_budget_cost=None,
                        overlap_window_days=None,
                        reason=(
                            f"Remaining lease term ({remaining_days} days) is below required "
                            f"payback period ({required_days} days)."
                        ),
                        evidence_snapshot_id=snap,
                        is_simulated=sim,
                    )
            return LeaseAdmissibilityResult(
                entity_id=store.store_id,
                action=NetworkAction.IMPROVE,
                status=LeaseAdmissibilityStatus.FEASIBLE,
                fail_closed_triggered=False,
                adjusted_budget_cost=float(base_improve_cost),
                overlap_window_days=None,
                reason="Alteration permitted and landlord consent APPROVED.",
                evidence_snapshot_id=snap,
                is_simulated=sim,
                lease_cost_delta=0.0,
            )

        # NetworkAction.EXIT
        naturally_expiring = store.lease_expiry_date <= horizon_end
        if not naturally_expiring and not store.break_clause_allowed:
            return LeaseAdmissibilityResult(
                entity_id=store.store_id,
                action=NetworkAction.EXIT,
                status=LeaseAdmissibilityStatus.INFEASIBLE_LANDLORD,
                fail_closed_triggered=True,
                adjusted_budget_cost=None,
                overlap_window_days=None,
                reason=(
                    f"Break clause is prohibited (break_clause_allowed=false) and lease does not "
                    f"expire until {store.lease_expiry_date.isoformat()}."
                ),
                evidence_snapshot_id=snap,
                is_simulated=sim,
            )

        if (
            store.early_termination_penalty is None
            or store.restoration_cost_estimate is None
        ):
            missing_fields = [
                name
                for name, val in (
                    ("early_termination_penalty", store.early_termination_penalty),
                    ("restoration_cost_estimate", store.restoration_cost_estimate),
                )
                if val is None
            ]
            return LeaseAdmissibilityResult(
                entity_id=store.store_id,
                action=NetworkAction.EXIT,
                status=LeaseAdmissibilityStatus.UNMEASURED,
                fail_closed_triggered=True,
                adjusted_budget_cost=None,
                overlap_window_days=None,
                reason=(
                    f"Unmeasured exit cost field(s) {', '.join(missing_fields)} (None); "
                    "fail-closed rejection (never default to 0.0)."
                ),
                evidence_snapshot_id=snap,
                is_simulated=sim,
            )

        earliest_exit = _earliest_contractual_exit_date(
            store, evaluation_date=evaluation_date
        )
        if earliest_exit > horizon_end:
            return LeaseAdmissibilityResult(
                entity_id=store.store_id,
                action=NetworkAction.EXIT,
                status=LeaseAdmissibilityStatus.INFEASIBLE_WINDOW,
                fail_closed_triggered=True,
                adjusted_budget_cost=None,
                overlap_window_days=None,
                reason=(
                    f"Break notice ({store.break_notice_months} months -> earliest exit "
                    f"{earliest_exit.isoformat()}) exceeds horizon end {horizon_end.isoformat()}."
                ),
                evidence_snapshot_id=snap,
                is_simulated=sim,
            )

        total_exit_cost = float(
            Decimal(str(float(store.early_termination_penalty)))
            + Decimal(str(float(store.restoration_cost_estimate)))
        )
        status = (
            LeaseAdmissibilityStatus.PENALTY_REQUIRED
            if total_exit_cost > 0.0
            else LeaseAdmissibilityStatus.FEASIBLE
        )
        exit_mode = (
            "early break clause"
            if earliest_exit < store.lease_expiry_date
            else "natural expiry"
        )
        return LeaseAdmissibilityResult(
            entity_id=store.store_id,
            action=NetworkAction.EXIT,
            status=status,
            fail_closed_triggered=False,
            adjusted_budget_cost=total_exit_cost,
            overlap_window_days=None,
            reason=(
                f"Measured exit cost TWD {total_exit_cost:.2f} "
                f"(penalty={store.early_termination_penalty:.2f}, "
                f"restoration={store.restoration_cost_estimate:.2f}; "
                f"{exit_mode})."
            ),
            evidence_snapshot_id=snap,
            is_simulated=sim,
            lease_cost_delta=total_exit_cost,
        )

    def evaluate_candidate_site(
        self,
        site: CandidateSiteLeaseTerms | None,
        *,
        evaluation_date: date,
        horizon_end: date,
        entity_id: str | None = None,
        base_open_cost: float = 0.0,
    ) -> LeaseAdmissibilityResult:
        _validate_evaluation_window(evaluation_date, horizon_end)
        resolved_id = entity_id or (
            site.candidate_site_id if site is not None else "unknown-candidate"
        )
        if site is None:
            return LeaseAdmissibilityResult(
                entity_id=resolved_id,
                action=NetworkAction.OPEN,
                status=LeaseAdmissibilityStatus.UNMEASURED,
                fail_closed_triggered=True,
                adjusted_budget_cost=None,
                overlap_window_days=None,
                reason=f"Missing candidate site lease terms for {resolved_id}; fail-closed rejection for OPEN.",
                evidence_snapshot_id="missing-candidate-lease-terms",
                is_simulated=False,
            )
        if entity_id is not None and entity_id.strip() != site.candidate_site_id.strip():
            raise ValueError(
                f"candidate site lease candidate_site_id {site.candidate_site_id!r} does not match expected entity_id {entity_id!r}"
            )

        snap = site.source_snapshot_id
        sim = site.effective_is_simulated

        missing_fields: list[str] = []
        if site.available_from is None:
            missing_fields.append("available_from")
        if self.require_signing_deadline and site.signing_deadline is None:
            missing_fields.append("signing_deadline")
        if site.security_deposit is None:
            missing_fields.append("security_deposit")
        if missing_fields:
            return LeaseAdmissibilityResult(
                entity_id=site.candidate_site_id,
                action=NetworkAction.OPEN,
                status=LeaseAdmissibilityStatus.UNMEASURED,
                fail_closed_triggered=True,
                adjusted_budget_cost=None,
                overlap_window_days=None,
                reason=(
                    f"Unmeasured candidate lease field(s) {', '.join(missing_fields)} (None); "
                    "fail-closed rejection for OPEN."
                ),
                evidence_snapshot_id=snap,
                is_simulated=sim,
            )

        if not site.zoning_commercial_permitted:
            return LeaseAdmissibilityResult(
                entity_id=site.candidate_site_id,
                action=NetworkAction.OPEN,
                status=LeaseAdmissibilityStatus.INFEASIBLE_LANDLORD,
                fail_closed_triggered=True,
                adjusted_budget_cost=None,
                overlap_window_days=None,
                reason="Commercial zoning is not permitted (zoning_commercial_permitted=false).",
                evidence_snapshot_id=snap,
                is_simulated=sim,
            )

        if site.signing_deadline is not None and site.signing_deadline < evaluation_date:
            return LeaseAdmissibilityResult(
                entity_id=site.candidate_site_id,
                action=NetworkAction.OPEN,
                status=LeaseAdmissibilityStatus.INFEASIBLE_WINDOW,
                fail_closed_triggered=True,
                adjusted_budget_cost=None,
                overlap_window_days=None,
                reason=(
                    f"Candidate signing_deadline ({site.signing_deadline.isoformat()}) "
                    f"expired before evaluation date ({evaluation_date.isoformat()})."
                ),
                evidence_snapshot_id=snap,
                is_simulated=sim,
            )

        assert site.available_from is not None
        assert site.security_deposit is not None
        if site.available_from > horizon_end:
            return LeaseAdmissibilityResult(
                entity_id=site.candidate_site_id,
                action=NetworkAction.OPEN,
                status=LeaseAdmissibilityStatus.INFEASIBLE_WINDOW,
                fail_closed_triggered=True,
                adjusted_budget_cost=None,
                overlap_window_days=None,
                reason=(
                    f"Candidate available_from ({site.available_from.isoformat()}) "
                    f"is after planning horizon end ({horizon_end.isoformat()})."
                ),
                evidence_snapshot_id=snap,
                is_simulated=sim,
            )

        if site.available_to is not None and site.available_to < evaluation_date:
            return LeaseAdmissibilityResult(
                entity_id=site.candidate_site_id,
                action=NetworkAction.OPEN,
                status=LeaseAdmissibilityStatus.INFEASIBLE_WINDOW,
                fail_closed_triggered=True,
                adjusted_budget_cost=None,
                overlap_window_days=None,
                reason=(
                    f"Candidate available_to ({site.available_to.isoformat()}) "
                    f"expired before evaluation date ({evaluation_date.isoformat()})."
                ),
                evidence_snapshot_id=snap,
                is_simulated=sim,
            )

        deposit_dec = Decimal(str(float(site.security_deposit)))
        deposit_surcharge = float(deposit_dec)
        adjusted = float(Decimal(str(float(base_open_cost))) + deposit_dec)
        return LeaseAdmissibilityResult(
            entity_id=site.candidate_site_id,
            action=NetworkAction.OPEN,
            status=LeaseAdmissibilityStatus.FEASIBLE,
            fail_closed_triggered=False,
            adjusted_budget_cost=adjusted,
            overlap_window_days=None,
            reason=(
                f"Candidate site admissible (available_from={site.available_from.isoformat()}, "
                f"security_deposit={site.security_deposit:.2f}, open_cost={float(base_open_cost):.2f})."
            ),
            evidence_snapshot_id=snap,
            is_simulated=sim,
            lease_cost_delta=deposit_surcharge,
        )

    def evaluate_move(
        self,
        source: StoreLeaseContract | None,
        dest: CandidateSiteLeaseTerms | None,
        *,
        evaluation_date: date,
        horizon_end: date,
        entity_id: str | None = None,
        source_entity_id: str | None = None,
        destination_entity_id: str | None = None,
        base_move_cost: float = 0.0,
        max_overlap_days: int | None = None,
    ) -> LeaseAdmissibilityResult:
        _validate_evaluation_window(evaluation_date, horizon_end)
        overlap_cap = (
            self.max_overlap_days if max_overlap_days is None else max_overlap_days
        )
        if source_entity_id is not None or destination_entity_id is not None:
            expected_source: str | None = None
            expected_dest: str | None = None
            if source_entity_id is not None:
                expected_source = source_entity_id.strip()
                if not expected_source:
                    raise ValueError("MOVE source_entity_id must be a non-empty string")
            if destination_entity_id is not None:
                expected_dest = destination_entity_id.strip()
                if not expected_dest:
                    raise ValueError(
                        "MOVE destination_entity_id must be a non-empty string"
                    )
            if entity_id is not None:
                trimmed_entity_id = entity_id.strip()
                if " -> " not in trimmed_entity_id:
                    raise ValueError(
                        f"MOVE entity_id must have '<source> -> <dest>' format, got {entity_id!r}"
                    )
                if expected_source is not None and expected_dest is not None:
                    expected_pair = f"{expected_source} -> {expected_dest}"
                    if trimmed_entity_id != expected_pair:
                        raise ValueError(
                            f"MOVE entity_id {entity_id!r} does not match expected "
                            f"endpoints {expected_pair!r}"
                        )
                elif expected_source is not None:
                    prefix = f"{expected_source} -> "
                    if not trimmed_entity_id.startswith(prefix):
                        raise ValueError(
                            f"MOVE entity_id {entity_id!r} does not start with "
                            f"expected source {expected_source!r}"
                        )
                    expected_dest = trimmed_entity_id[len(prefix) :].strip()
                    if not expected_dest:
                        raise ValueError(
                            f"MOVE entity_id must have '<source> -> <dest>' format, got {entity_id!r}"
                        )
                else:
                    assert expected_dest is not None
                    suffix = f" -> {expected_dest}"
                    if not trimmed_entity_id.endswith(suffix):
                        raise ValueError(
                            f"MOVE entity_id {entity_id!r} does not end with "
                            f"expected destination {expected_dest!r}"
                        )
                    expected_source = trimmed_entity_id[: -len(suffix)].strip()
                    if not expected_source:
                        raise ValueError(
                            f"MOVE entity_id must have '<source> -> <dest>' format, got {entity_id!r}"
                        )
            if (
                source is not None
                and expected_source is not None
                and expected_source != source.store_id.strip()
            ):
                raise ValueError(
                    f"MOVE source store lease store_id {source.store_id!r} does not match expected source {expected_source!r}"
                )
            if (
                dest is not None
                and expected_dest is not None
                and expected_dest != dest.candidate_site_id.strip()
            ):
                raise ValueError(
                    f"MOVE destination candidate lease candidate_site_id {dest.candidate_site_id!r} does not match expected destination {expected_dest!r}"
                )
            source_label = (
                source.store_id
                if source is not None
                else (expected_source or "missing-source")
            )
            dest_label = (
                dest.candidate_site_id
                if dest is not None
                else (expected_dest or "missing-dest")
            )
            pair_id = f"{source_label} -> {dest_label}"
        elif entity_id is not None:
            trimmed_entity_id = entity_id.strip()
            if " -> " not in trimmed_entity_id:
                raise ValueError(
                    f"MOVE entity_id must have '<source> -> <dest>' format, got {entity_id!r}"
                )
            if trimmed_entity_id.count(" -> ") == 1:
                expected_source, expected_dest = (
                    part.strip() for part in trimmed_entity_id.split(" -> ", 1)
                )
                if source is not None and expected_source != source.store_id.strip():
                    raise ValueError(
                        f"MOVE source store lease store_id {source.store_id!r} does not match expected source {expected_source!r}"
                    )
                if (
                    dest is not None
                    and expected_dest != dest.candidate_site_id.strip()
                ):
                    raise ValueError(
                        f"MOVE destination candidate lease candidate_site_id {dest.candidate_site_id!r} does not match expected destination {expected_dest!r}"
                    )
                source_label = (
                    source.store_id
                    if source is not None
                    else (expected_source or "missing-source")
                )
                dest_label = (
                    dest.candidate_site_id
                    if dest is not None
                    else (expected_dest or "missing-dest")
                )
                pair_id = f"{source_label} -> {dest_label}"
            elif source is not None and dest is not None:
                source_id = source.store_id.strip()
                dest_id = dest.candidate_site_id.strip()
                concrete_pair = f"{source_id} -> {dest_id}"
                matches_source = trimmed_entity_id.startswith(f"{source_id} -> ")
                matches_dest = trimmed_entity_id.endswith(f" -> {dest_id}")
                if trimmed_entity_id == concrete_pair:
                    pair_id = f"{source.store_id} -> {dest.candidate_site_id}"
                elif matches_source and not matches_dest:
                    expected_dest = trimmed_entity_id[len(source_id) + 4 :].strip()
                    raise ValueError(
                        f"MOVE destination candidate lease candidate_site_id {dest.candidate_site_id!r} does not match expected destination {expected_dest!r}"
                    )
                elif matches_dest and not matches_source:
                    expected_source = trimmed_entity_id[: -(len(dest_id) + 4)].strip()
                    raise ValueError(
                        f"MOVE source store lease store_id {source.store_id!r} does not match expected source {expected_source!r}"
                    )
                else:
                    raise ValueError(
                        f"MOVE leases ({source.store_id!r}, {dest.candidate_site_id!r}) "
                        f"do not match expected entity_id {entity_id!r}"
                    )
            else:
                raise ValueError(
                    f"MOVE entity_id {entity_id!r} contains multiple ' -> ' delimiters; "
                    "pass source_entity_id and destination_entity_id explicitly"
                )
        else:
            pair_id = (
                f"{source.store_id if source is not None else 'missing-source'}"
                f" -> {dest.candidate_site_id if dest is not None else 'missing-dest'}"
            )
        combined_sim = bool(
            (source is not None and source.effective_is_simulated)
            or (dest is not None and dest.effective_is_simulated)
        )
        source_snap = source.source_snapshot_id if source is not None else "missing-source"
        dest_snap = dest.source_snapshot_id if dest is not None else "missing-dest"
        combined_snap = f"{source_snap}+{dest_snap}"

        if source is None or dest is None:
            missing_side = (
                "source and destination"
                if source is None and dest is None
                else ("source store" if source is None else "destination candidate site")
            )
            return LeaseAdmissibilityResult(
                entity_id=pair_id,
                action=NetworkAction.MOVE,
                status=LeaseAdmissibilityStatus.UNMEASURED,
                fail_closed_triggered=True,
                adjusted_budget_cost=None,
                overlap_window_days=None,
                reason=f"Dual-side MOVE requires both leases; missing {missing_side} lease data.",
                evidence_snapshot_id=combined_snap,
                is_simulated=combined_sim,
            )

        # 1. Source side exit admissibility
        source_eval = self.evaluate_existing_store(
            source,
            NetworkAction.EXIT,
            evaluation_date=evaluation_date,
            horizon_end=horizon_end,
            entity_id=source.store_id,
        )
        if not source_eval.is_admissible:
            return LeaseAdmissibilityResult(
                entity_id=pair_id,
                action=NetworkAction.MOVE,
                status=source_eval.status,
                fail_closed_triggered=True,
                adjusted_budget_cost=None,
                overlap_window_days=None,
                reason=f"MOVE source side rejected: {source_eval.reason}",
                evidence_snapshot_id=combined_snap,
                is_simulated=combined_sim,
            )

        # 2. Destination side open admissibility
        dest_eval = self.evaluate_candidate_site(
            dest,
            evaluation_date=evaluation_date,
            horizon_end=horizon_end,
            entity_id=dest.candidate_site_id,
            base_open_cost=0.0,
        )
        if not dest_eval.is_admissible:
            return LeaseAdmissibilityResult(
                entity_id=pair_id,
                action=NetworkAction.MOVE,
                status=dest_eval.status,
                fail_closed_triggered=True,
                adjusted_budget_cost=None,
                overlap_window_days=None,
                reason=f"MOVE destination side rejected: {dest_eval.reason}",
                evidence_snapshot_id=combined_snap,
                is_simulated=combined_sim,
            )

        # 3. Dual-side overlap timing & double-rent calculation
        assert dest.available_from is not None
        assert dest.security_deposit is not None
        assert source.early_termination_penalty is not None
        assert source.restoration_cost_estimate is not None

        source_exit_date = _earliest_contractual_exit_date(
            source, evaluation_date=evaluation_date
        )

        # Destination handover (acquisition / move-in) date: the earliest day
        # the site can be taken over and not before the evaluation date. The
        # candidate-side check above already proved this falls inside the
        # destination availability window [available_from, available_to];
        # available_to is the landlord's listing cut-off (field dictionary
        # section 3), not a bound on when the *source* lease ends, so the source
        # exit date is checked only against the overlap cap below.
        handover_date = max(dest.available_from, evaluation_date)
        if dest.available_to is not None and handover_date > dest.available_to:
            return LeaseAdmissibilityResult(
                entity_id=pair_id,
                action=NetworkAction.MOVE,
                status=LeaseAdmissibilityStatus.INFEASIBLE_WINDOW,
                fail_closed_triggered=True,
                adjusted_budget_cost=None,
                overlap_window_days=None,
                reason=(
                    f"Destination handover date ({handover_date.isoformat()}) falls after "
                    f"destination available_to ({dest.available_to.isoformat()})."
                ),
                evidence_snapshot_id=combined_snap,
                is_simulated=combined_sim,
            )

        overlap_days = max(0, (source_exit_date - handover_date).days)
        if overlap_days > overlap_cap:
            return LeaseAdmissibilityResult(
                entity_id=pair_id,
                action=NetworkAction.MOVE,
                status=LeaseAdmissibilityStatus.INFEASIBLE_WINDOW,
                fail_closed_triggered=True,
                adjusted_budget_cost=None,
                overlap_window_days=overlap_days,
                reason=(
                    f"MOVE overlap window ({overlap_days} days between handover "
                    f"{handover_date.isoformat()} and exit {source_exit_date.isoformat()}) "
                    f"exceeds max_overlap_days ({overlap_cap})."
                ),
                evidence_snapshot_id=combined_snap,
                is_simulated=combined_sim,
            )

        uncovered_overlap_days = max(0, overlap_days - dest.fitout_grace_days)
        overlap_double_rent = round(
            uncovered_overlap_days * (source.monthly_rent / 30.0), 2
        )
        lease_surcharge_dec = (
            Decimal(str(float(source.early_termination_penalty)))
            + Decimal(str(float(source.restoration_cost_estimate)))
            + Decimal(str(float(dest.security_deposit)))
            + Decimal(str(overlap_double_rent))
        )
        lease_surcharge = float(lease_surcharge_dec)
        adjusted_budget_cost = float(Decimal(str(float(base_move_cost))) + lease_surcharge_dec)
        requires_penalty = (
            source.early_termination_penalty > 0.0
            or source.restoration_cost_estimate > 0.0
            or overlap_double_rent > 0.0
        )
        status = (
            LeaseAdmissibilityStatus.PENALTY_REQUIRED
            if requires_penalty
            else LeaseAdmissibilityStatus.FEASIBLE
        )
        return LeaseAdmissibilityResult(
            entity_id=pair_id,
            action=NetworkAction.MOVE,
            status=status,
            fail_closed_triggered=False,
            adjusted_budget_cost=adjusted_budget_cost,
            overlap_window_days=overlap_days,
            reason=(
                f"Dual-side MOVE admissible (handover={handover_date.isoformat()}, "
                f"exit={source_exit_date.isoformat()}, "
                f"overlap={overlap_days}d, grace={dest.fitout_grace_days}d, "
                f"penalty={source.early_termination_penalty:.2f}, "
                f"restoration={source.restoration_cost_estimate:.2f}, "
                f"deposit={dest.security_deposit:.2f}, "
                f"overlap_rent={overlap_double_rent:.2f}, "
                f"base_move_cost={float(base_move_cost):.2f})."
            ),
            evidence_snapshot_id=combined_snap,
            is_simulated=combined_sim,
            lease_cost_delta=lease_surcharge,
        )


__all__ = [
    "DEFAULT_MAX_OVERLAP_DAYS",
    "SIMULATED_SOURCE_MARKERS",
    "VALID_CANDIDATE_SOURCE_FEEDS",
    "VALID_STORE_SOURCE_SYSTEMS",
    "CandidateSiteLeaseTerms",
    "LandlordConsentStatus",
    "LeaseAdmissibilityChecker",
    "LeaseAdmissibilityResult",
    "LeaseAdmissibilityStatus",
    "LeaseDataset",
    "StoreLeaseContract",
    "load_lease_dataset",
    "parse_lease_dataset",
    "parse_planning_horizon",
]
