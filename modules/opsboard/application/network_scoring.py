"""Network SiteScore scoring service for Operator Console R4.

Owns the task-scoped scoring surface behind
``/api/v1/operator/network-scoring``:

- Candidate data-completeness **Gate**: address / geocode / rent / area /
  floor / hard-rule must all be present (geocode >= 0.80) before a candidate
  can be scored. Missing data blocks scoring *server-side* — the gate is
  enforced here, not only in the UI.
- Re-runnable SiteScore job: single-candidate and batch scoring persist
  deterministic scorecards and re-runs are idempotent.
- R4 scorecard: score, GO/WAIT/REJECT recommendation, M1/M3/M6/M12 revenue
  path, P10/P50/P90 band, six risk-breakdown sub-scores, support reasons,
  primary risks, and rec-specific conditions/reject reasons.
- Compare recommendation: primary (GO) / alternate / avoid (REJECT) derived
  consistently from the persisted, score-sorted results.

Local/test mode retains the deterministic fixture scorecards. Production mode
derives candidates from the tenant listing repository and delegates scoring to
the canonical SiteScore report service and production model runtime.
"""

from __future__ import annotations

import copy
import math
import uuid
from datetime import UTC, datetime
from typing import Any

from models.shared_ml.production_runtime import (
    ProductionModelApprovalError,
    ProductionModelLineageError,
    ProductionModelRuntimeError,
)
from modules.listing.application.candidate_score_context import (
    CandidateScoreContextReader,
    unverified_current_admission,
)
from modules.listing.application.intake_authorization import mask_listing
from modules.opsboard.application.network_read_scope import (
    scoped_audit_events,
    visible_candidate_ids,
)
from modules.site_economics.domain.formats import DEFAULT_FORMAT_REGISTRY, TargetFormatRegistry
from modules.sitescore.application.candidate_features import feature_from_candidate
from modules.sitescore.domain.scoring import SiteScoreReport
from shared.auth import Action, DataClassification, Principal
from shared.auth.rbac import rbac_allows
from shared.domain.models import MEASUREMENT_MEASURED

MODEL_VERSION = "SiteScore v2.3"

# GO >= 80, WAIT 60-79, REJECT < 60. Recommendation is derived from the score
# so that batch results and Compare stay consistent with the scorecard.
GO_THRESHOLD = 80
WAIT_THRESHOLD = 60

# Geocode confidence floor for the data-completeness gate.
GEOCODE_MIN_CONFIDENCE = 0.80


def _has_scalar_score(card: dict[str, Any]) -> bool:
    score = card.get("score")
    return isinstance(score, (int, float)) and not isinstance(score, bool) and math.isfinite(score)


def _score_order(card: dict[str, Any]) -> tuple[bool, float, str]:
    measured = _has_scalar_score(card)
    return not measured, -card["score"] if measured else 0.0, card["id"]


def _finite_real_measurement(value: Any) -> bool:
    """A recorded numeric measurement cannot be a bool, NaN or infinity."""
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return False
    try:
        return math.isfinite(value)
    except (OverflowError, ValueError):
        # A corrupt integer too large to represent is not a finite model input.
        return False


def _positive_amount_present(value: Any) -> bool:
    """Keep the existing > 0 gate while missing or malformed values fail closed."""
    return _finite_real_measurement(value) and value > 0


# The six required data dimensions the gate enforces before scoring.
REQUIRED_DATA_DIMENSIONS = ("address", "geocode", "rent", "area", "floor", "hardRule")


class NetworkScoringNotFound(RuntimeError):
    """Raised when a candidate id is unknown."""


class NetworkScoringGateError(RuntimeError):
    """Raised when scoring is attempted on a data-incomplete candidate."""

    def __init__(self, message: str, *, missing: list[str] | None = None) -> None:
        super().__init__(message)
        self.missing = missing or []


# Codes whose cause is a permanent property of the candidate's feature row.
# Retrying the same candidate reproduces the same failure, so the operator
# client must be told to fix the data instead of re-issuing the request.
NON_RETRYABLE_SCORING_CODES = frozenset({"SITESCORE_FEATURE_CONTRACT_INCOMPLETE"})


class NetworkScoringRuntimeUnavailable(RuntimeError):
    """Raised when canonical SiteScore execution cannot run in production."""

    def __init__(self, message: str, *, code: str = "SITESCORE_RUNTIME_UNAVAILABLE") -> None:
        super().__init__(message)
        self.code = code

    @property
    def retryable(self) -> bool:
        return self.code not in NON_RETRYABLE_SCORING_CODES

    def to_detail(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "message": str(self),
            "retryable": self.retryable,
        }


def _now() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _copy(value: Any) -> Any:
    return copy.deepcopy(value)


def _recommendation_for_score(score: int) -> str:
    if score >= GO_THRESHOLD:
        return "GO"
    if score >= WAIT_THRESHOLD:
        return "WAIT"
    return "REJECT"


def _seed_candidates() -> list[dict[str, Any]]:
    """Package-6 canonical Network R4 candidate set.

    CS-1001 信義松仁 (GO 82) is the golden-flow candidate derived from L-2024.
    CS-1002 板橋府中 (WAIT 76) exposes R4 conditions. CS-1004 大安和平
    (REJECT 49) exposes reject reasons. CS-1003 中壢中原 is gate-blocked:
    geocode 0.71 (< 0.80) plus missing field-survey/lease/address-confirm data
    so scoring is locked server-side.
    """

    return [
        {
            "id": "CS-1001",
            "listingId": "L-2024",
            "heatZoneId": "HZ-01",
            "title": "信義松仁候選點",
            "zoneLabel": "信義松仁 86",
            "address": "台北市信義區松仁路 96 號 1F",
            "district": "台北市信義區",
            "modelVersion": MODEL_VERSION,
            "datasetSnapshotId": "FS-20260704-0600",
            "generatedAt": "2026-07-04 06:10",
            "data": {
                "address": {"present": True, "note": "台北市信義區松仁路 96 號 1F"},
                "geocode": {"present": True, "confidence": 0.94, "note": "0.94（高）"},
                "rent": {"present": True, "note": "NT$58,000／月（區間 P45）"},
                "area": {"present": True, "note": "18 坪"},
                "floor": {"present": True, "note": "1F 臨路"},
                "hardRule": {"present": True, "pass": True, "note": "3/3 通過（面積／樓層／用途）"},
                "sourceConfidence": {"present": True, "note": "高"},
                "fieldSurvey": {"present": True, "note": "已完成（現勘照片 6 張）"},
                "brokerContact": {"present": True, "note": "已聯絡（王仲介）"},
            },
            "expected": {
                "score": 82,
                "payback": "22 個月",
                "confidence": "中高",
                "revenuePath": {"m1": 182, "m3": 268, "m6": 342, "m12": 428},
                "band": {"p10": "NT$356K", "p50": "NT$428K", "p90": "NT$512K"},
                "subScores": {
                    "rentReasonableness": "合理（區間 P45）",
                    "cannibalization": "4%（低）",
                    "competition": "中（無 24h 競店）",
                    "demand": "強（夜間人流 84）",
                    "poiFit": "高",
                    "access": "中（週末停車不易）",
                },
                "capex": "NT$1.6M（14 台配置）",
                "rentAssumption": "月租 NT$58,000（區間 P45）",
                "drivers": ["夜間人流指數 84", "千戶級社區 6 個", "無 24h 競店"],
                "reasons": [
                    "住宅＋商辦混合，夜間洗烘需求強",
                    "既有店 650m，稀釋僅 4%",
                    "降租後租金落於區間 P45，仍可接受",
                ],
                "risks": ["週末停車不易", "租約含 3% 年調條款", "晚間人流資料信心中等"],
                "conditions": [],
            },
        },
        {
            "id": "CS-1002",
            "listingId": "L-2025",
            "heatZoneId": "HZ-02",
            "title": "板橋府中候選點",
            "zoneLabel": "板橋府中 78",
            "address": "新北市板橋區府中路 XX 號 1F",
            "district": "新北市板橋區",
            "modelVersion": MODEL_VERSION,
            "datasetSnapshotId": "FS-20260703-0600",
            "generatedAt": "2026-07-13 16:42",
            "reviewId": "RV-701",
            "data": {
                "address": {"present": True, "note": "新北市板橋區府中路 XX 號 1F"},
                "geocode": {"present": True, "confidence": 0.92, "note": "0.92（高）"},
                "rent": {"present": True, "note": "NT$52,000／月（區間 P70）"},
                "area": {"present": True, "note": "22 坪"},
                "floor": {"present": True, "note": "1F 近捷運出口"},
                "hardRule": {"present": True, "pass": True, "note": "3/3 通過"},
                "sourceConfidence": {"present": True, "note": "高"},
                "fieldSurvey": {"present": True, "note": "已完成（6/28 現勘）"},
                "brokerContact": {"present": True, "note": "已聯絡（王仲介）"},
            },
            "expected": {
                "score": 76,
                "payback": "27 個月",
                "confidence": "中",
                "revenuePath": {"m1": 142, "m3": 221, "m6": 289, "m12": 372},
                "band": {"p10": "NT$308K", "p50": "NT$372K", "p90": "NT$431K"},
                "subScores": {
                    "rentReasonableness": "偏高（區間 P70）",
                    "cannibalization": "11%（中）",
                    "competition": "高（150m 強競店）",
                    "demand": "中高（通勤指數 82）",
                    "poiFit": "高（捷運＋學校＋超商 5）",
                    "access": "中（站前施工圍籬）",
                },
                "capex": "NT$1.8M（16 台配置）",
                "rentAssumption": "月租 NT$52,000（區間 P70）",
                "drivers": ["捷運通勤人流", "舊公寓無烘衣機比例高"],
                "reasons": ["人流量體大", "夜間治安佳", "距捷運出口 80m，通勤動線佳"],
                "risks": ["站前施工至 12 月", "與府中店重疊 11%", "晚間人流資料信心中等"],
                "conditions": [
                    "站前施工影響需於 Q4 前複評",
                    "租金議價至 NT$48,000 以下",
                    "補充晚間人流資料",
                ],
            },
        },
        {
            "id": "CS-1003",
            "listingId": "L-2026",
            "heatZoneId": "HZ-05",
            "title": "中壢中原候選點",
            "zoneLabel": "中壢中原 69",
            "address": "中壢區中北路 XX 號 1F",
            "district": "桃園市中壢區",
            "modelVersion": MODEL_VERSION,
            "datasetSnapshotId": "FS-20260704-0600",
            "generatedAt": "",
            # Gate-blocked: geocode below the 0.80 confidence floor plus three
            # missing evidence items. Scoring is locked server-side.
            "data": {
                "address": {"present": True, "note": "中壢區中北路 XX 號 1F（待人工確認）"},
                "geocode": {"present": False, "confidence": 0.71, "note": "0.71（中）— 待人工確認"},
                "rent": {"present": True, "note": "NT$36,000／月（區間 P25）"},
                "area": {"present": True, "note": "16 坪"},
                "floor": {"present": True, "note": "1F"},
                "hardRule": {"present": True, "pass": True, "note": "3/3 通過"},
                "sourceConfidence": {"present": True, "note": "中"},
                "fieldSurvey": {"present": False, "note": "未排定"},
                "brokerContact": {"present": False, "note": "未聯絡"},
            },
            "missingEvidence": ["平日人流樣本", "房東租期意願", "地址人工確認"],
            "expected": None,
        },
        {
            "id": "CS-1004",
            "listingId": "L-2027",
            "heatZoneId": "HZ-03",
            "title": "大安和平候選點",
            "zoneLabel": "大安和平 74",
            "address": "大安區和平東路二段 XX 號 1F",
            "district": "台北市大安區",
            "modelVersion": MODEL_VERSION,
            "datasetSnapshotId": "FS-20260630-0600",
            "generatedAt": "2026-06-30 14:20",
            "reviewId": "RV-698",
            "data": {
                "address": {"present": True, "note": "大安區和平東路二段 XX 號 1F"},
                "geocode": {"present": True, "confidence": 0.90, "note": "0.90（高）"},
                "rent": {"present": True, "note": "NT$64,000／月（區間 P90）"},
                "area": {"present": True, "note": "20 坪"},
                "floor": {"present": True, "note": "1F"},
                "hardRule": {"present": True, "pass": True, "note": "3/3 通過"},
                "sourceConfidence": {"present": True, "note": "高"},
                "fieldSurvey": {"present": True, "note": "已完成（6/24 現勘）"},
                "brokerContact": {"present": True, "note": "已聯絡"},
            },
            "expected": {
                "score": 49,
                "payback": "41 個月",
                "confidence": "中高",
                "revenuePath": {"m1": 102, "m3": 156, "m6": 203, "m12": 268},
                "band": {"p10": "NT$214K", "p50": "NT$268K", "p90": "NT$322K"},
                "subScores": {
                    "rentReasonableness": "過高（區間 P90）",
                    "cannibalization": "12%（中高）",
                    "competition": "中",
                    "demand": "中（學區穩定）",
                    "poiFit": "中（學校 3 · 傳統市場）",
                    "access": "低（巷弄面寬不足）",
                },
                "capex": "NT$1.7M（14 台配置）",
                "rentAssumption": "月租 NT$64,000（區間 P90）",
                "drivers": ["學區穩定需求"],
                "reasons": ["住宅密度高", "高齡住戶代收送潛力"],
                "risks": [
                    "租金 P90，回本期 41 個月",
                    "與大安和平店重疊 12%",
                    "停車與面寬條件弱",
                ],
                "conditions": [
                    "租金過高（P90），回本期 41 個月超出品牌上限 30 個月",
                    "與大安和平店服務圈重疊 12%，自家稀釋高",
                    "面寬與停車條件不足，大件洗客群流失",
                ],
            },
        },
    ]


# Candidates that begin already scored so the SiteScore Lab and Compare render
# a populated golden flow. CS-1003 stays unscored because its gate is blocked.
_INITIALLY_SCORED = ("CS-1001", "CS-1002", "CS-1004")

# Default compare basket — primary / alternate / avoid across the three scored
# recommendations (GO / WAIT / REJECT).
_DEFAULT_COMPARE_SET = ("CS-1001", "CS-1002", "CS-1004")


class NetworkScoringService:
    """Application service for R4 Candidate gate + SiteScore + Compare."""

    def __init__(
        self,
        *,
        initial_state: dict[str, Any] | None = None,
        seed_fixtures: bool = True,
        listing_repository: Any | None = None,
        sitescore_repository: Any | None = None,
        model_runtime: Any | None = None,
        require_canonical: bool = False,
        tenant_id: str = "",
        current_context_reader: CandidateScoreContextReader | None = None,
        current_model_admission: Any | None = None,
        execution_service: Any | None = None,
        defer_canonical_refresh: bool = False,
        format_registry: TargetFormatRegistry = DEFAULT_FORMAT_REGISTRY,
    ) -> None:
        self._format_registry = format_registry
        self._canonical_refresh_pending = require_canonical
        self._execution_service = execution_service
        self._seed_fixtures = seed_fixtures
        self._listing_repository = listing_repository
        self._current_context_reader = current_context_reader
        self._current_model_admission = current_model_admission
        self._sitescore_repository = sitescore_repository
        self._model_runtime = model_runtime
        self._require_canonical = require_canonical
        self._tenant_id = (
            tenant_id
            or getattr(listing_repository, "tenant_id", "")
            or getattr(sitescore_repository, "tenant_id", "")
        )
        if self._require_canonical:
            # Lazy observation cannot defer missing canonical sources. The model
            # runtime is a command dependency: reads stay available without it.
            self._require_canonical_dependencies()
        if initial_state is not None:
            self._candidates = _copy(initial_state.get("candidates", []))
            self._scores = _copy(initial_state.get("scores", {}))
            self._audit_events = _copy(initial_state.get("auditEvents", []))
            self._idempotency_cache = _copy(
                initial_state.get("idempotencyCache", {})
            )
            self._compare_set = list(initial_state.get("compareSet", []))
            if self._require_canonical and not defer_canonical_refresh:
                self._refresh_canonical()
            return

        self._candidates = _seed_candidates() if seed_fixtures else []
        self._scores: dict[str, dict[str, Any]] = {}
        self._audit_events: list[dict[str, Any]] = []
        self._idempotency_cache: dict[tuple[str, str], dict[str, Any]] = {}
        self._compare_set = (
            list(_DEFAULT_COMPARE_SET) if seed_fixtures else []
        )
        if seed_fixtures:
            for candidate in self._candidates:
                if candidate["id"] in _INITIALLY_SCORED:
                    self._scores[candidate["id"]] = self._build_scorecard(
                        candidate
                    )
        elif self._require_canonical and not defer_canonical_refresh:
            self._refresh_canonical()

    # -- public API ----------------------------------------------------

    def reset(self, *, read_principal: Principal | None = None) -> dict[str, Any]:
        self._require_command_model_runtime()
        if self._require_canonical:
            self._audit_events = []
            self._idempotency_cache = {}
            self._compare_set = []
            return self.snapshot(read_principal=read_principal)
        self.__init__(seed_fixtures=self._seed_fixtures)
        return self.snapshot(read_principal=read_principal)

    def export_state(self) -> dict[str, Any]:
        self._refresh_canonical_if_pending()
        return {
            "candidates": _copy(self._candidates),
            "scores": _copy(self._scores),
            "auditEvents": _copy(self._audit_events),
            "idempotencyCache": _copy(self._idempotency_cache),
            "compareSet": list(self._compare_set),
        }

    def snapshot(
        self, *, correlation_id: str | None = None,
        principal: Principal | None = None, scope_snapshot: dict[str, Any] | None = None,
        read_principal: Principal | None = None,
    ) -> dict[str, Any]:
        if self._require_canonical:
            self._refresh_canonical()
        visible = self._candidates
        scorecards = self._sorted_scorecards()
        audit_events = _copy(self._audit_events)
        compare_set = list(self._compare_set)
        if principal is not None:
            ids = visible_candidate_ids(principal, {
                **(scope_snapshot or {}), "candidates": self._candidates,
            })
            visible = [row for row in visible if row["id"] in ids]
            scorecards = [row for row in scorecards if row["id"] in ids]
            compare_set = [cid for cid in compare_set if cid in ids]
            audit_events = scoped_audit_events(audit_events, {"candidate": ids})
        candidates = [
            self._candidate_view(candidate, read_principal=read_principal or principal)
            for candidate in visible
        ]
        return {
            "source": "canonical" if self._require_canonical else "api",
            "targetFormat": self._target_format_read(read_principal),
            "modelVersion": (
                scorecards[0]["modelVersion"]
                if scorecards
                else None
                if self._require_canonical
                else MODEL_VERSION
            ),
            "candidates": candidates,
            "scorecards": scorecards,
            "batchResults": self._batch_results(scorecards),
            "compare": self._compare(scorecards),
            "compareSet": compare_set,
            "auditEvents": audit_events,
            "correlationId": correlation_id,
            "counts": {
                "candidates": len(visible),
                "scored": len(scorecards),
                "gateBlocked": sum(
                    1 for candidate in visible if not self._gate(candidate)["passed"]
                ),
            },
        }

    def score_candidate(
        self,
        *,
        candidate_id: str,
        actor_role_id: str,
        actor_name: str | None,
        idempotency_key: str | None,
        correlation_id: str | None,
        execution_command: Any = None,
        principal: Principal | None = None,
    ) -> dict[str, Any]:
        self._require_command_model_runtime()
        self._refresh_canonical_if_pending()
        if self._require_canonical and self._execution_service is not None:
            if execution_command is None or principal is None:
                raise NetworkScoringRuntimeUnavailable("SITESCORE_EXECUTION_COMMAND_REQUIRED")
            return {"executionRequest": self._execution_service.create(execution_command, principal=principal), "correlationId": correlation_id}
        cache_key = ("score", idempotency_key or "")
        if idempotency_key and cache_key in self._idempotency_cache:
            return _copy(self._idempotency_cache[cache_key])

        candidate = self._candidate(candidate_id)
        gate = self._gate(candidate)
        if not gate["passed"]:
            raise NetworkScoringGateError(
                gate["blockNote"] or f"{candidate_id} is missing required data and cannot be scored",
                missing=gate["missing"],
            )

        if self._require_canonical:
            self._validate_canonical_input(candidate)
            raise NetworkScoringRuntimeUnavailable("SITESCORE_EXECUTION_OWNER_UNAVAILABLE")
        else:
            scorecard = self._build_scorecard(candidate)
        self._scores[candidate_id] = scorecard
        audit = self._audit(
            action="sitescore.run",
            candidate_id=candidate_id,
            actor_role_id=actor_role_id,
            actor_name=actor_name,
            correlation_id=correlation_id,
            metadata={
                "score": scorecard["score"],
                "recommendation": scorecard["recommendation"],
                "modelVersion": scorecard["modelVersion"],
                "datasetSnapshotId": scorecard["datasetSnapshotId"],
            },
        )
        result = {
            "candidate": self._candidate_view(candidate),
            "scorecard": _copy(scorecard),
            "auditEvent": audit,
            "correlationId": correlation_id,
        }
        if idempotency_key:
            self._idempotency_cache[cache_key] = _copy(result)
        return result

    def score_batch(
        self,
        *,
        actor_role_id: str,
        actor_name: str | None,
        candidate_ids: list[str] | None,
        idempotency_key: str | None,
        correlation_id: str | None,
    ) -> dict[str, Any]:
        self._require_command_model_runtime()
        self._refresh_canonical_if_pending()
        if self._require_canonical:
            raise NetworkScoringRuntimeUnavailable("SITESCORE_EXECUTION_BATCH_CONTEXT_REQUIRED")
        cache_key = ("batch", idempotency_key or "")
        if idempotency_key and cache_key in self._idempotency_cache:
            return _copy(self._idempotency_cache[cache_key])

        targets = candidate_ids or [candidate["id"] for candidate in self._candidates]
        scored: list[str] = []
        skipped: list[dict[str, Any]] = []
        for candidate_id in targets:
            candidate = self._candidate(candidate_id)
            gate = self._gate(candidate)
            if not gate["passed"]:
                skipped.append(
                    {"candidateId": candidate_id, "reason": gate["blockNote"], "missing": gate["missing"]}
                )
                continue
            self._scores[candidate_id] = self._build_scorecard(candidate)
            scored.append(candidate_id)

        scorecards = self._sorted_scorecards()
        audit = self._audit(
            action="sitescore.batch",
            candidate_id="batch",
            actor_role_id=actor_role_id,
            actor_name=actor_name,
            correlation_id=correlation_id,
            metadata={"scored": scored, "skipped": [item["candidateId"] for item in skipped]},
        )
        result = {
            "scoredCandidateIds": scored,
            "skipped": skipped,
            "batchResults": self._batch_results(scorecards),
            "scorecards": scorecards,
            "compare": self._compare(scorecards),
            "auditEvent": audit,
            "correlationId": correlation_id,
        }
        if idempotency_key:
            self._idempotency_cache[cache_key] = _copy(result)
        return result

    def set_compare_set(
        self,
        *,
        candidate_ids: list[str],
        actor_role_id: str,
        actor_name: str | None,
        correlation_id: str | None,
    ) -> dict[str, Any]:
        self._require_command_model_runtime()
        self._refresh_canonical_if_pending()
        ordered: list[str] = []
        for candidate_id in candidate_ids:
            candidate = self._candidate(candidate_id)
            if candidate["id"] not in ordered:
                ordered.append(candidate["id"])
        self._compare_set = ordered
        audit = self._audit(
            action="compare.set",
            candidate_id="compare",
            actor_role_id=actor_role_id,
            actor_name=actor_name,
            correlation_id=correlation_id,
            metadata={"compareSet": ordered},
        )
        scorecards = self._sorted_scorecards()
        return {
            "compareSet": ordered,
            "compare": self._compare(scorecards),
            "auditEvent": audit,
            "correlationId": correlation_id,
        }

    # -- internals -----------------------------------------------------

    def _target_format_read(self, principal: Principal | None) -> dict[str, Any] | None:
        # The registry is global, not bound to any candidate/brand/area. A
        # collection read (including operator_network) is not a catalog grant.
        if (not self._require_canonical or principal is None
                or not self._tenant_id or principal.tenant_id != self._tenant_id
                or not rbac_allows(principal, "sitescore", Action.VIEW)):
            return None
        scope = principal.scope
        if (not scope.permits_module("operator_console")
                or not scope.permits_classification(DataClassification.CONFIDENTIAL)
                or not all(permits(None) for permits in (
                    scope.permits_brand, scope.permits_region, scope.permits_store,
                    scope.permits_assigned_area, scope.permits_heat_zone,
                ))):
            return None
        try:
            spec = self._format_registry.get("ODAY_G2", "2.1.0").to_dict()
            if (spec["format_code"], spec["format_version"]) != ("ODAY_G2", "2.1.0"):
                raise ValueError("unexpected target format identity")
            policies = ("utilities_spec", "maintenance_spec", "financing_spec", "tax_spec",
                        "ramp_spec", "seasonality_spec")
            if any(spec[key] is not None for key in policies):
                raise ValueError("target format policy projection requires review")
            # Reviewed residual knowledge: only the accepted fitout residual is
            # known; any other known residual policy needs a new review.
            residual_fields = ("equipment_salvage_ratio", "fitout_salvage_ratio",
                               "recover_lease_deposit", "decommissioning_and_reinstatement_cost")
            residual = spec["residual_spec"]
            if (set(residual) != {"spec_id", "version", *residual_fields}
                    or any(residual[key] is not None for key in residual_fields
                           if key != "fitout_salvage_ratio")
                    or type(residual["fitout_salvage_ratio"]) not in (int, float)
                    or not 0 <= residual["fitout_salvage_ratio"] <= 1):
                raise ValueError("target format residual projection requires review")
            # Explicit read allowlist: no description, source contract, internal
            # spec ids, derived aggregates or future financial policy bodies.
            return {
                **{key: spec[key] for key in (
                    "format_code", "format_name", "format_version", "package_total_untaxed",
                    "unallocated_package_cost", "daily_operating_hours", *policies,
                )},
                "residual_spec": {key: residual[key] for key in residual_fields},
                "machine_mix": {"items": [{
                    "quantity": item["quantity"],
                    "machine_model": {key: item["machine_model"][key] for key in (
                        "model_id", "machine_class", "capacity_kg", "unit_capex", "base_cycle_price",
                        "cycle_minutes", "baseline_turns_per_day", "useful_life_months",
                        "residual_value_ratio", "water_liters_per_cycle", "electricity_kwh_per_cycle",
                        "gas_kg_per_cycle", "detergent_cost_per_cycle", "monthly_maintenance_per_unit",
                    )},
                } for item in spec["machine_mix"]["items"]]},
                "capital_assets": [{key: asset[key] for key in (
                    "asset_id", "asset_kind", "quantity", "unit_capex", "useful_life_months",
                    "residual_value_ratio", "monthly_fixed_operating_cost",
                )} for asset in spec["capital_assets"]],
                "fitout_spec": {key: spec["fitout_spec"][key] for key in (
                    "base_fitout_cost", "fitout_useful_life_months",
                )},
            }
        except Exception as exc:
            raise NetworkScoringRuntimeUnavailable(
                "canonical target format read is unavailable",
                code="SITESCORE_TARGET_FORMAT_UNAVAILABLE",
            ) from exc

    def _require_canonical_dependencies(self) -> None:
        self._refuse_missing_dependencies(
            listing_repository=self._listing_repository,
            sitescore_repository=self._sitescore_repository,
        )

    def _require_command_model_runtime(self) -> None:
        """Refuse a canonical command before it refreshes or changes any state."""
        if self._require_canonical:
            self._refuse_missing_dependencies(model_runtime=self._model_runtime)

    @staticmethod
    def _refuse_missing_dependencies(**dependencies: Any) -> None:
        missing = [name for name, value in dependencies.items() if value is None]
        if missing:
            raise NetworkScoringRuntimeUnavailable(
                "canonical SiteScore dependencies are unavailable: "
                + ", ".join(missing),
                code="SITESCORE_CANONICAL_DEPENDENCY_UNAVAILABLE",
            )

    def _refresh_canonical(self) -> None:
        self._require_canonical_dependencies()
        drafts = self._listing_repository.list_candidates()
        reports = self._sitescore_repository.list_latest()
        self._candidates = [
            self._candidate_from_draft(draft)
            for draft in drafts
        ]
        # Model authority is service/tenant scoped, independent of a candidate.
        # Observe it once after the candidate-specific current-input/source/PIT
        # reads. This is a fresh observation for this refresh, never a cached
        # permission or a substitute for the execution owner's publication guard.
        model_observation = self._observe_current_model() if drafts else None
        if model_observation is not None:
            model_state, checked_at = model_observation
            for candidate in self._candidates:
                candidate["currentAdmission"]["model"] = _copy(model_state)
                candidate["currentAdmission"]["checkedAt"] = checked_at
        known = {candidate["id"] for candidate in self._candidates}
        scores: dict[str, dict[str, Any]] = {}
        report_ids: set[str] = set()
        for report in reports:
            # The listing repository owns the candidate relationship index.
            # Unrelated reports cannot supply candidate metadata or counts.
            if report.candidate_site_id not in known:
                continue
            if (
                any(not isinstance(value, str) or not value.strip()
                    for value in (report.report_id, report.sitescore_run_id))
                or not isinstance(report.report_version, int)
                or isinstance(report.report_version, bool)
                or report.report_version < 1
                or report.candidate_site_id in scores
                or report.report_id in report_ids
            ):
                # list_latest promises one immutable result per candidate.
                # A conflicting read is unavailable, never last-row-wins.
                raise NetworkScoringRuntimeUnavailable(
                    "canonical SiteScore report provenance is conflicting or incomplete",
                    code="SITESCORE_CANONICAL_REPORT_CONFLICT",
                )
            scores[report.candidate_site_id] = self._scorecard_from_report(report)
            report_ids.add(report.report_id)
        self._scores = scores
        self._compare_set = [
            candidate_id for candidate_id in self._compare_set if candidate_id in known
        ]
        self._canonical_refresh_pending = False

    def _refresh_canonical_if_pending(self) -> None:
        if self._require_canonical and self._canonical_refresh_pending:
            self._refresh_canonical()

    @staticmethod
    def _candidate_read_evidence(draft: Any) -> dict[str, Any]:
        """Project recorded measurements without evaluating a new admission gate.

        Legacy zero rent/area defaults have no measurement marker. Hard-rule
        evidence is the recorded listing verdict, never the draft's default
        empty feasibility flags. Address records carry no snapshot identifier.
        """
        def source_field(source: Any, name: str) -> Any:
            return source.get(name) if isinstance(source, dict) else getattr(source, name, None)

        listing = source_field(draft, "listing")
        address = source_field(draft, "address")
        candidate = source_field(draft, "candidate_site")
        snapshot_id = source_field(listing, "snapshot_id") or None

        def evidence(
            value: Any, *, record: Any, record_type: str, record_id: str,
            field_path: str, unit: str | None = None, numeric: bool = False,
            positive: bool = False, ratio: bool = False, verdict: bool = False,
            measurement_status: str | None = None,
        ) -> dict[str, Any]:
            availability, reason = "recorded", None
            if measurement_status is not None and measurement_status != MEASUREMENT_MEASURED:
                value, availability, reason = None, "unmeasured", measurement_status.upper()
            elif value is None or (isinstance(value, str) and not value.strip()):
                value, availability, reason = None, "unmeasured", "UNMEASURED"
            elif numeric:
                if (
                    not _finite_real_measurement(value) or (ratio and not 0 <= value <= 1)
                    or (positive and value < 0)
                ):
                    value, availability, reason = None, "invalid", "INVALID_RECORDED_VALUE"
                elif positive and value == 0:
                    value, availability, reason = None, "unmeasured", "DEFAULT_OR_UNMEASURED"
            elif verdict:
                if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
                    value, availability, reason = None, "invalid", "INVALID_RECORDED_VALUE"
            elif not isinstance(value, str):
                value, availability, reason = None, "invalid", "INVALID_RECORDED_VALUE"
            provenance: dict[str, Any] = {
                "recordType": record_type,
                "recordId": source_field(record, record_id),
                "fieldPath": field_path,
                "snapshotId": snapshot_id if record_type == "Listing" else None,
            }
            if measurement_status is not None:
                provenance["measurementStatus"] = measurement_status
            return {
                "value": _copy(value), "unit": unit, "availability": availability,
                "reason": reason, "provenance": provenance,
            }

        normalized = source_field(address, "normalized_address")
        address_field = "normalized_address" if normalized else "raw_address"
        currency = source_field(listing, "currency")
        listing_args = {"record": listing, "record_type": "Listing", "record_id": "listing_id"}
        address_args = {"record": address, "record_type": "AddressLocation", "record_id": "address_id"}
        confidence_status = source_field(listing, "effective_confidence_provenance")
        return {
            "source": "canonical",
            "candidateId": source_field(candidate, "candidate_site_id"),
            "listingId": source_field(listing, "listing_id"),
            "addressId": source_field(address, "address_id"),
            "datasetSnapshotId": snapshot_id,
            "fields": {
                "address": evidence(source_field(address, address_field), **address_args, field_path=address_field),
                "geocode": evidence(source_field(address, "geocode_confidence"), **address_args,
                                    field_path="geocode_confidence", unit="ratio", numeric=True, ratio=True),
                "rent": evidence(source_field(listing, "rent_amount"), **listing_args,
                                 field_path="rent_amount", unit=currency if isinstance(currency, str) and currency else None,
                                 numeric=True, positive=True),
                "area": evidence(source_field(listing, "area_ping"), **listing_args,
                                 field_path="area_ping", unit="ping", numeric=True, positive=True),
                "floor": evidence(source_field(listing, "floor"), **listing_args, field_path="floor"),
                "hardRule": evidence(source_field(listing, "hard_rule_failures"), **listing_args,
                                     field_path="hard_rule_failures", verdict=True),
                "sourceConfidence": evidence(source_field(listing, "effective_confidence"), **listing_args,
                                             field_path="confidence", unit="ratio", numeric=True, ratio=True,
                                             measurement_status=confidence_status),
            },
        }

    @staticmethod
    def _mask_candidate_read(candidate: dict[str, Any], principal: Principal) -> dict[str, Any]:
        """Reuse listing classification without letting address aliases bypass it."""
        result = _copy(candidate)
        fields = result["readEvidence"]["fields"]
        aliases = {"address": "address", "rent": "rentPerMonth", "area": "areaPing", "floor": "floor"}
        masked = mask_listing(principal, {alias: fields[key]["value"] for key, alias in aliases.items()})
        for key, alias in aliases.items():
            if masked.get(f"{alias}_masked"):
                fields[key].update(value=None, availability="denied", reason="FIELD_MASKED")
        if masked.get("address_masked"):
            result["address"] = None
            result["title"] = result["id"]
            for check in result["gate"]["checks"]:
                if check["key"] == "address":
                    check["note"] = ""
        return result

    def _candidate_from_draft(self, draft: Any) -> dict[str, Any]:
        canonical_draft = draft
        if self._current_context_reader is not None:
            context = self._current_context_reader.read(draft)
            current_admission = context.admission
            if context.current_draft is not None:
                draft = context.current_draft
        else:
            current_admission = unverified_current_admission(
                draft, "SITESCORE_CURRENT_CONTEXT_UNAVAILABLE",
            )
        listing = draft.listing if hasattr(draft, "listing") else draft["listing"]
        address = draft.address if hasattr(draft, "address") else draft["address"]
        candidate = draft.candidate_site if hasattr(draft, "candidate_site") else draft["candidate_site"]
        normalized_address = address.normalized_address or address.raw_address

        def field(name: str, default: Any = None) -> Any:
            """Read a draft field from either a dataclass or a mapping.

            ``getattr`` alone cannot express this: an attribute that is present
            but ``None`` must not fall through to the mapping lookup, otherwise
            an explicit "no value recorded" turns into a different default.
            """

            if isinstance(draft, dict):
                value = draft.get(name)
            else:
                value = getattr(draft, name, None)
            return default if value is None else value

        feasibility_flags = tuple(field("feasibility_flags", ()) or ())
        hard_rule_failures = getattr(listing, "hard_rule_failures", None)
        hard_rule_recorded = (isinstance(hard_rule_failures, list)
                              and all(isinstance(value, str) for value in hard_rule_failures))
        hard_rule_passed = hard_rule_recorded and not hard_rule_failures
        heat_zone_id = field("heat_zone_id", "")

        tenant_id = (
            self._tenant_id
            or field("tenant_id", "")
            or getattr(candidate, "tenant_id", "")
            or ""
        )

        return {
            "id": candidate.candidate_site_id,
            "listingId": listing.listing_id,
            "canonicalSiteStatus": getattr(candidate, "site_status", None),
            "heatZoneId": heat_zone_id,
            "title": normalized_address or candidate.candidate_site_id,
            "zoneLabel": address.district or heat_zone_id,
            "address": normalized_address,
            "district": address.district,
            "modelVersion": None,
            "datasetSnapshotId": listing.snapshot_id,
            "generatedAt": candidate.created_at.isoformat(),
            "readEvidence": self._candidate_read_evidence(draft),
            "missingEvidence": list(feasibility_flags),
            "data": {
                "address": {"present": bool(normalized_address)},
                "geocode": {
                    "present": address.latitude is not None and address.longitude is not None,
                    "confidence": address.geocode_confidence,
                },
                "rent": {"present": _positive_amount_present(listing.rent_amount)},
                "area": {"present": _positive_amount_present(listing.area_ping)},
                "floor": {"present": bool(listing.floor)},
                "hardRule": {
                    "present": hard_rule_recorded,
                    "pass": hard_rule_passed,
                    "note": ", ".join(hard_rule_failures) if hard_rule_recorded else "未記錄硬規則判定",
                },
            },
            "canonicalDraft": canonical_draft,
            "currentAdmission": current_admission,
            "canonicalTenantId": tenant_id,
        }

    def _observe_current_model(self) -> tuple[dict[str, Any], str] | None:
        from models.shared_ml.current_model_admission import CurrentModelAdmissionPort
        from modules.sitescore.domain.scoring import SITESCORE_FEATURE_VERSION

        observer = self._current_model_admission
        context_reader = self._current_context_reader
        if not (isinstance(observer, CurrentModelAdmissionPort) and context_reader is not None
                and observer.engine is context_reader.engine
                and getattr(context_reader, "tenant_id", None) == self._tenant_id
                and observer.tenant_id in (None, self._tenant_id)
                and getattr(getattr(observer.registry_repository, "_store", None), "tenant_id", None)
                in (None, self._tenant_id)):
            return None
        try:
            observer.read(service="sitescore", expected_feature_schema_version=SITESCORE_FEATURE_VERSION)
            model_state = {"state": "verified", "reasonCode": None}
        except (ProductionModelApprovalError, ProductionModelLineageError) as exc:
            model_state = {"state": "blocked", "reasonCode": exc.code}
        except ProductionModelRuntimeError as exc:
            model_state = {"state": "unverified", "reasonCode": exc.code}
        except Exception:
            model_state = {"state": "unverified", "reasonCode": "SITESCORE_CURRENT_MODEL_ADMISSION_UNVERIFIED"}
        return model_state, datetime.now(UTC).isoformat()

    def _validate_canonical_input(self, candidate: dict[str, Any]) -> None:
        # A read-only input error remains specific. Validation cannot enqueue,
        # infer or publish without the authoritative execution request owner.
        from models.model_ready.contracts import MODEL_SPECS
        from models.shared_ml.production_runtime import _validate_live_rows
        from modules.sitescore.domain.scoring import to_sitescore_model_row
        try:
            feature = feature_from_candidate(candidate["canonicalDraft"], tenant_id=candidate["canonicalTenantId"])
            spec = MODEL_SPECS["sitescore"]
            _validate_live_rows([to_sitescore_model_row(feature)], service="sitescore",
                expected_feature_schema_version=spec.feature_schema_version, required_features=spec.feature_columns)
        except (ProductionModelRuntimeError, ValueError) as exc:
            raise NetworkScoringRuntimeUnavailable(str(exc), code="SITESCORE_FEATURE_CONTRACT_INCOMPLETE") from exc

    def _run_canonical_score(self, candidate: dict[str, Any]) -> dict[str, Any]:
        self._validate_canonical_input(candidate)
        raise NetworkScoringRuntimeUnavailable("SITESCORE_EXECUTION_OWNER_UNAVAILABLE")

    @staticmethod
    def _scorecard_from_report(report: SiteScoreReport) -> dict[str, Any]:
        conditions = list(report.key_negative_factors)
        card: dict[str, Any] = {
            "id": report.candidate_site_id,
            "title": report.candidate_site_id,
            "zoneLabel": report.heat_zone_id,
            "heatZoneId": report.heat_zone_id,
            # SiteScoreReport supplies outcome bands and recommendation, but
            # no scalar suitability score. Confidence remains its own measure.
            "score": None,
            "recommendation": report.recommendation.value,
            "modelVersion": report.model_version,
            "datasetSnapshotId": (
                report.source_snapshot_ids[0]
                if report.source_snapshot_ids
                else ""
            ),
            "generatedAt": report.scored_at.isoformat(),
            "confidence": (
                report.confidence if report.confidence_status == MEASUREMENT_MEASURED else None
            ),
            "confidenceStatus": report.confidence_status,
            "payback": report.payback_p50_months,
            "revenuePath": {
                "m1": report.m1.to_dict(),
                "m3": report.m3.to_dict(),
                "m6": report.m6.to_dict(),
                "m12": report.m12.to_dict(),
            },
            "band": report.m12.to_dict(),
            "subScores": {
                "rentReasonableness": report.rent_reasonableness,
                "cannibalization": report.cannibalization_risk,
            },
            "capex": f"NT${value:,.0f}" if (value := getattr(report, "buildout_capex", None)) is not None else None,
            "rentAssumption": f"月租 NT${value:,.0f}" if (value := getattr(report, "monthly_rent", None)) is not None else None,
            "drivers": list(report.key_positive_factors),
            "reasons": list(report.key_positive_factors),
            "risks": list(report.key_negative_factors),
            "conditions": conditions,
            "conditionTitle": "模型風險與補充條件" if conditions else "",
            "reviewId": None,
            "reportId": report.report_id,
            "reportVersion": report.report_version,
            "sitescoreRunId": report.sitescore_run_id,
        }
        v3 = getattr(report, "sitescore_v3_assessment", None)
        feas = getattr(report, "feasibility_assessment", None)
        econ = getattr(report, "economics_assessment", None)
        prov = getattr(report, "decision_provenance", None)
        if any(item is not None for item in (v3, feas, econ, prov)):
            if isinstance(v3, dict):
                assessment = v3.get("assessment") if isinstance(v3.get("assessment"), dict) else {}
                card["sitescoreV3"] = {
                    "documentId": v3.get("document_id"),
                    "manifestId": v3.get("manifest_id"),
                    "contractVersion": v3.get("contract_version"),
                    "decision": assessment.get("decision"),
                    "readiness": assessment.get("readiness"),
                    "availability": assessment.get("availability"),
                    "components": _copy(assessment.get("components")),
                    "reasons": list(assessment.get("reasons") or ()),
                    "sourceMarketContextSha256": v3.get("source_market_context_sha256"),
                }
            if isinstance(feas, dict):
                decision = feas.get("decision") if isinstance(feas.get("decision"), dict) else {}
                metadata = feas.get("metadata") if isinstance(feas.get("metadata"), dict) else {}
                card["feasibility"] = {
                    "documentId": feas.get("document_id"),
                    "contractVersion": feas.get("contract_version"),
                    "recommendation": decision.get("recommendation"),
                    "reasons": list(decision.get("reasons") or ()),
                    "approvedSurveyIds": list(metadata.get("approved_survey_ids") or ()),
                    "bindingRecommendationAllowed": metadata.get("binding_recommendation_allowed"),
                    "policyVersion": metadata.get("policy_version"),
                    "sourceMarketContextId": metadata.get("source_market_context_id"),
                    "sourceMarketContextSha256": metadata.get("source_market_context_sha256"),
                }
            if isinstance(econ, dict):
                decision = econ.get("decision") if isinstance(econ.get("decision"), dict) else {}
                card["economics"] = {
                    "status": econ.get("status"),
                    "documentId": econ.get("document_id"),
                    "formatCode": econ.get("format_code"),
                    "formatVersion": econ.get("format_version"),
                    "assumptionVersion": econ.get("assumption_version"),
                    "engineVersion": econ.get("engine_version"),
                    "recommendation": decision.get("recommendation"),
                    "reasons": list(decision.get("reasons") or ()),
                    "riskFactors": list(decision.get("risk_flags") or ()),
                    "metrics": _copy(econ.get("metrics")),
                    "assumptions": _copy(econ.get("assumptions")),
                    "scenarios": _copy(econ.get("scenarios")),
                    "monthlySchedule": _copy(econ.get("monthly_schedule")),
                    "missingFields": list(econ.get("missing_fields") or ()),
                    "errorCode": econ.get("error_code"),
                }
            if isinstance(prov, dict):
                card["decisionProvenance"] = _copy(prov)
            missing = getattr(report, "missing_data_reasons", ()) or ()
            card["missingDataReasons"] = [_copy(item) for item in missing]
        return card

    def _candidate(self, candidate_id: str) -> dict[str, Any]:
        self._refresh_canonical_if_pending()
        for candidate in self._candidates:
            if candidate["id"] == candidate_id:
                return candidate
        raise NetworkScoringNotFound(f"candidate {candidate_id} not found")

    def _gate(self, candidate: dict[str, Any]) -> dict[str, Any]:
        """Evaluate the candidate data-completeness gate.

        Enforces the six required dimensions (address / geocode / rent / area /
        floor / hard-rule). Geocode also needs confidence >= 0.80. Returns a
        structured gate with per-dimension checks, an aggregate ``passed`` flag,
        the missing dimension labels, and the blocking note.
        """

        data = candidate.get("data", {})
        labels = {
            "address": "地址定位",
            "geocode": "Geocode ≥ 0.80",
            "rent": "租金",
            "area": "坪數",
            "floor": "樓層",
            "hardRule": "Hard rule",
        }
        checks: list[dict[str, Any]] = []
        missing: list[str] = []
        geocode_ok = True
        hard_rule_ok = True
        for dimension in REQUIRED_DATA_DIMENSIONS:
            field = data.get(dimension, {})
            present = bool(field.get("present"))
            if dimension == "geocode":
                confidence_value = field.get("confidence")
                present = (present and _finite_real_measurement(confidence_value)
                           and 0 <= confidence_value <= 1
                           and confidence_value >= GEOCODE_MIN_CONFIDENCE)
                geocode_ok = present
            if dimension == "hardRule":
                present = present and bool(field.get("pass", True))
                hard_rule_ok = present
            state = "ok" if present else "fail"
            checks.append(
                {"key": dimension, "label": labels[dimension], "state": state, "note": field.get("note", "")}
            )
            if not present:
                missing.append(labels[dimension])

        other_missing = list(candidate.get("missingEvidence", []))
        passed = not missing
        if not geocode_ok:
            state = "geo"
            block_note = "地址／Geocode 未確認 — 需人工確認地址後才能評分"
        elif not hard_rule_ok:
            state = "hard"
            block_note = (
                "硬規則判定未取得或無法驗證 — 需補充現行已記錄判定後才能評分"
                if not data.get("hardRule", {}).get("present")
                else "硬規則未通過 — 建議標記不適合並退回物件"
            )
        elif missing:
            state = "needdata"
            block_note = "缺必要資料：" + "、".join(missing)
        elif other_missing:
            # Non-blocking supplementary evidence still outstanding.
            state = "warn"
            block_note = "缺補充資料：" + "、".join(other_missing)
            passed = True
        else:
            state = "ready"
            block_note = ""

        return {
            "state": state,
            "passed": passed,
            "missing": missing + (other_missing if not passed else []),
            "otherMissing": other_missing,
            "blockNote": block_note,
            "checks": checks,
            "okCount": sum(1 for check in checks if check["state"] == "ok"),
            "totalCount": len(checks),
        }

    def _build_scorecard(self, candidate: dict[str, Any]) -> dict[str, Any]:
        if self._require_canonical:
            raise NetworkScoringRuntimeUnavailable("SITESCORE_CANONICAL_FIXTURE_SCORECARD_DENIED")
        expected = candidate.get("expected")
        if expected is None:
            raise NetworkScoringGateError(
                f"{candidate['id']} has no scoreable feature snapshot", missing=candidate.get("missingEvidence")
            )
        score = int(expected["score"])
        recommendation = _recommendation_for_score(score)
        conditions = list(expected.get("conditions", []))
        if recommendation == "GO":
            condition_title = ""
            conditions = []
        elif recommendation == "WAIT":
            condition_title = "通過條件 — 符合後可重評為 GO"
        else:
            condition_title = "拒絕原因"
        return {
            "id": candidate["id"],
            "title": candidate["title"],
            "zoneLabel": candidate["zoneLabel"],
            "heatZoneId": candidate["heatZoneId"],
            "score": score,
            "recommendation": recommendation,
            "modelVersion": candidate["modelVersion"],
            "datasetSnapshotId": candidate["datasetSnapshotId"],
            "generatedAt": candidate.get("generatedAt", ""),
            "confidence": expected.get("confidence", ""),
            "payback": expected.get("payback", ""),
            "revenuePath": _copy(expected.get("revenuePath", {})),
            "band": _copy(expected.get("band", {})),
            "subScores": _copy(expected.get("subScores", {})),
            "capex": expected.get("capex", ""),
            "rentAssumption": expected.get("rentAssumption", ""),
            "drivers": list(expected.get("drivers", [])),
            "reasons": list(expected.get("reasons", [])),
            "risks": list(expected.get("risks", [])),
            "conditions": conditions,
            "conditionTitle": condition_title,
            "reviewId": candidate.get("reviewId"),
        }

    def _sorted_scorecards(self) -> list[dict[str, Any]]:
        scored = [_copy(self._scores[cid]) for cid in self._scores]
        # Recorded numeric scores sort first; absent scores only use stable ID
        # order and do not create an inferred business rank.
        scored.sort(key=_score_order)
        return scored

    def _candidate_view(
        self, candidate: dict[str, Any], *, read_principal: Principal | None = None,
    ) -> dict[str, Any]:
        gate = self._gate(candidate)
        scorecard = self._scores.get(candidate["id"])
        model_version = candidate["modelVersion"]
        if self._require_canonical:
            # This is the committed report's model, not current model admission
            # or the draft's cached version. Missing metadata stays unknown.
            model_version = scorecard["modelVersion"] if scorecard else None
            if not isinstance(model_version, str) or not model_version.strip():
                model_version = None
        if self._require_canonical:
            persisted_status = candidate.get("canonicalSiteStatus")
            stage = persisted_status if isinstance(persisted_status, str) and persisted_status.strip() else "unknown"
        elif scorecard is not None:
            stage = "rejected" if scorecard["recommendation"] == "REJECT" else "evaluated"
            if candidate.get("reviewId") and scorecard["recommendation"] != "REJECT":
                stage = "pendingreview"
        elif not gate["passed"]:
            stage = "needdata"
        else:
            stage = "ready"
        result = {
            "id": candidate["id"],
            "listingId": candidate.get("listingId"),
            "heatZoneId": candidate["heatZoneId"],
            "title": candidate["title"],
            "zoneLabel": candidate["zoneLabel"],
            "address": candidate["address"],
            "district": candidate.get("district", ""),
            "modelVersion": model_version,
            "datasetSnapshotId": candidate["datasetSnapshotId"],
            "stage": stage,
            "gate": gate,
            "scored": scorecard is not None,
            "score": scorecard["score"] if scorecard else None,
            "recommendation": scorecard["recommendation"] if scorecard else None,
            "reviewId": candidate.get("reviewId"),
            "inCompare": candidate["id"] in self._compare_set,
        }
        if "currentAdmission" in candidate:
            result["currentAdmission"] = _copy(candidate["currentAdmission"])
        if self._require_canonical:
            result["canonicalSiteStatus"] = persisted_status if stage != "unknown" else None
        if "readEvidence" in candidate:
            result["readEvidence"] = _copy(candidate["readEvidence"])
            if read_principal is not None:
                result = self._mask_candidate_read(result, read_principal)
        return result

    def _batch_results(self, scorecards: list[dict[str, Any]]) -> list[dict[str, Any]]:
        ranked = all(_has_scalar_score(card) for card in scorecards)
        return [
            {
                "rank": index + 1 if ranked else None,
                "priority": f"P{index + 1}" if ranked else None,
                "id": card["id"],
                "title": card["title"],
                "score": card["score"],
                "recommendation": card["recommendation"],
                "m12P50": card["band"].get("p50", ""),
                "payback": card["payback"],
                "cannibalization": card["subScores"].get("cannibalization", ""),
                "inCompare": card["id"] in self._compare_set,
            }
            for index, card in enumerate(scorecards)
        ]

    def _compare(self, scorecards: list[dict[str, Any]]) -> dict[str, Any]:
        by_id = {card["id"]: card for card in scorecards}
        selected = [by_id[cid] for cid in self._compare_set if cid in by_id]
        selected.sort(key=_score_order)
        ranked = bool(selected) and all(_has_scalar_score(card) for card in selected)
        best = selected[0] if ranked else None
        avoid = next(
            (card for card in selected if card["recommendation"] == "REJECT" and (not best or card["id"] != best["id"])),
            None,
        )
        alternate = next(
            (
                card
                for card in selected
                if (not best or card["id"] != best["id"]) and (not avoid or card["id"] != avoid["id"])
            ),
            None,
        )

        metric_defs = [
            ("sitescore", "SiteScore", lambda c: f"{c['score'] if _has_scalar_score(c) else '—'} {c['recommendation']}"),
            ("m12", "M12 P50", lambda c: c["band"].get("p50", "")),
            ("payback", "回本期", lambda c: c["payback"]),
            ("cannibalization", "自家稀釋", lambda c: c["subScores"].get("cannibalization", "")),
            ("competition", "競店壓力", lambda c: c["subScores"].get("competition", "")),
            ("rent", "租金合理性", lambda c: c["subScores"].get("rentReasonableness", "")),
            ("confidence", "資料信心", lambda c: c["confidence"] if c["confidence"] is not None else "—"),
        ]
        columns = [
            {
                "id": card["id"],
                "title": card["title"],
                "priority": f"P{index + 1}" if ranked else None,
                "recommendation": card["recommendation"],
                "score": card["score"],
                "isBest": bool(best and card["id"] == best["id"]),
            }
            for index, card in enumerate(selected)
        ]
        metrics = [
            {
                "key": key,
                "label": label,
                "values": [
                    {"id": card["id"], "text": "—" if (value := pick(card)) is None else str(value),
                     "isBest": bool(best and card["id"] == best["id"])}
                    for card in selected
                ],
            }
            for key, label, pick in metric_defs
        ]

        recommendation = None
        if best is not None:
            recommendation = {
                "primary": {
                    "id": best["id"],
                    "title": best["title"],
                    "recommendation": best["recommendation"],
                    "score": best["score"],
                    "text": (
                        f"推薦：{best['title']}（{best['recommendation']} {best['score']}，"
                        f"回本 {best['payback']}）"
                    ),
                    "why": [
                        f"SiteScore {best['score']}，為目前最高分",
                        f"M12 P50 {best['band'].get('p50', '')}／月",
                        f"回本期 {best['payback']}",
                        f"自家稀釋 {best['subScores'].get('cannibalization', '')}",
                        f"租金可行性：{best['subScores'].get('rentReasonableness', '')}",
                    ],
                },
                "alternate": (
                    {
                        "id": alternate["id"],
                        "title": alternate["title"],
                        "recommendation": alternate["recommendation"],
                        "score": alternate["score"],
                        "text": (
                            f"備選：{alternate['title']}（{alternate['recommendation']} {alternate['score']}）"
                            + ("　— 條件改善後重評" if alternate["recommendation"] == "WAIT" else "")
                        ),
                    }
                    if alternate is not None
                    else None
                ),
                "avoid": (
                    {
                        "id": avoid["id"],
                        "title": avoid["title"],
                        "recommendation": avoid["recommendation"],
                        "score": avoid["score"],
                        "text": (
                            f"不建議：{avoid['title']} — "
                            + (avoid["conditions"][0] if avoid.get("conditions") else (avoid["risks"][0] if avoid.get("risks") else "風險過高"))
                        ),
                    }
                    if avoid is not None
                    else None
                ),
                "priorityList": [
                    {"priority": f"P{index + 1}", "id": card["id"], "title": card["title"], "score": card["score"], "recommendation": card["recommendation"]}
                    for index, card in enumerate(selected)
                ],
            }

        return {
            "columns": columns,
            "metrics": metrics,
            "recommendation": recommendation,
            "empty": not selected,
        }

    def _audit(
        self,
        *,
        action: str,
        candidate_id: str,
        actor_role_id: str,
        actor_name: str | None,
        correlation_id: str | None,
        metadata: dict[str, Any],
    ) -> dict[str, Any]:
        event = {
            "id": f"AUD-SCORE-{uuid.uuid4().hex[:10]}",
            "occurredAt": _now(),
            "actorRoleId": actor_role_id,
            "actorName": actor_name or "Expansion Manager",
            "category": "workflow",
            "action": action,
            "targetType": "candidate",
            "targetId": candidate_id,
            "message": f"{action} recorded for {candidate_id}",
            "correlationId": correlation_id,
            "metadata": metadata,
        }
        self._audit_events.insert(0, event)
        return _copy(event)


__all__ = [
    "MODEL_VERSION",
    "NetworkScoringGateError",
    "NetworkScoringNotFound",
    "NetworkScoringService",
]
