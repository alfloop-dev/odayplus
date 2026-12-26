"""Contract tests for the Operator Console R4 Network SiteScore API.

Covers ODP-OC-R4-006 acceptance: the batch scoring job sorts persisted
results, CS-1001 returns GO 82 (SiteScore v2.3 / FS-20260704-0600), CS-1002
WAIT 76 and CS-1004 REJECT 49 expose R4 conditions/reasons, Compare recommends
primary/alternate/avoid consistently, and missing address/geocode/rent/area/
floor/hard-rule data blocks scoring server-side.
"""

from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from apps.api.app.routes.operator_modules import network_scoring as network_scoring_routes
from apps.api.oday_api.main import create_app
from modules.opsboard.application.network_scoring import (
    NetworkScoringRuntimeUnavailable,
    NetworkScoringService,
)
from shared.observability import ListSink, StructuredLogger

SCORING_HEADERS = {
    "x-subject-id": "operator-expansion-manager",
    "x-roles": "site_reviewer,expansion_user",
    "x-operator-role": "expansion-manager",
    "x-tenant-id": "tenant-a",
}


def _client() -> TestClient:
    return TestClient(create_app())


def test_candidate_snapshot_exposes_sitescore_golden_flow() -> None:
    client = _client()
    response = client.get(
        "/api/v1/operator/network-scoring",
        headers={**SCORING_HEADERS, "x-correlation-id": "corr-r4-006-snapshot"},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["source"] == "api"
    assert body["modelVersion"] == "SiteScore v2.3"

    ids = {candidate["id"] for candidate in body["candidates"]}
    assert ids >= {"CS-1001", "CS-1002", "CS-1003", "CS-1004"}

    # Scorecards are persisted score-sorted (GO 82 > WAIT 76 > REJECT 49).
    ordered = [(card["id"], card["score"], card["recommendation"]) for card in body["scorecards"]]
    assert ordered == [
        ("CS-1001", 82, "GO"),
        ("CS-1002", 76, "WAIT"),
        ("CS-1004", 49, "REJECT"),
    ]

    cs1001 = next(card for card in body["scorecards"] if card["id"] == "CS-1001")
    assert cs1001["modelVersion"] == "SiteScore v2.3"
    assert cs1001["datasetSnapshotId"] == "FS-20260704-0600"
    assert cs1001["conditions"] == []  # GO has no gating conditions


def test_candidate_wait_and_reject_expose_conditions_and_reasons() -> None:
    client = _client()
    body = client.get("/api/v1/operator/network-scoring", headers=SCORING_HEADERS).json()
    cards = {card["id"]: card for card in body["scorecards"]}

    wait = cards["CS-1002"]
    assert wait["recommendation"] == "WAIT"
    assert wait["conditionTitle"] == "通過條件 — 符合後可重評為 GO"
    assert any("站前施工" in item for item in wait["conditions"])
    assert wait["revenuePath"]["m12"] == 372
    assert wait["band"]["p50"] == "NT$372K"

    reject = cards["CS-1004"]
    assert reject["recommendation"] == "REJECT"
    assert reject["conditionTitle"] == "拒絕原因"
    assert any("回本期 41 個月" in item for item in reject["conditions"])


def test_sitescore_gate_blocks_missing_data_candidate_server_side() -> None:
    client = _client()
    body = client.get("/api/v1/operator/network-scoring", headers=SCORING_HEADERS).json()
    cs1003 = next(candidate for candidate in body["candidates"] if candidate["id"] == "CS-1003")
    assert cs1003["scored"] is False
    assert cs1003["gate"]["passed"] is False
    assert "Geocode ≥ 0.80" in cs1003["gate"]["missing"]

    blocked = client.post(
        "/api/v1/operator/network-scoring/candidates/CS-1003/score",
        headers=SCORING_HEADERS,
        json={"actorRoleId": "expansionManager"},
    )
    assert blocked.status_code == 422, blocked.text
    detail = blocked.json()["detail"]
    assert "需人工確認地址" in detail["message"]
    assert detail["missing"]


def test_batch_sitescore_job_sorts_and_skips_gated_candidate() -> None:
    client = _client()
    response = client.post(
        "/api/v1/operator/network-scoring/score",
        headers={
            **SCORING_HEADERS,
            "idempotency-key": "idem-r4-006-batch",
            "x-correlation-id": "corr-r4-006-batch",
        },
        json={"actorRoleId": "expansionManager", "actorName": "王若寧"},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["scoredCandidateIds"] == ["CS-1001", "CS-1002", "CS-1004"]
    assert [item["candidateId"] for item in body["skipped"]] == ["CS-1003"]

    priorities = [(row["priority"], row["id"], row["score"]) for row in body["batchResults"]]
    assert priorities == [
        ("P1", "CS-1001", 82),
        ("P2", "CS-1002", 76),
        ("P3", "CS-1004", 49),
    ]

    # Batch re-runs are idempotent on the same Idempotency-Key.
    replay = client.post(
        "/api/v1/operator/network-scoring/score",
        headers={**SCORING_HEADERS, "idempotency-key": "idem-r4-006-batch"},
        json={"actorRoleId": "expansionManager"},
    )
    assert replay.json()["auditEvent"]["id"] == body["auditEvent"]["id"]


def test_compare_recommends_primary_alternate_avoid_consistently() -> None:
    client = _client()
    body = client.get("/api/v1/operator/network-scoring", headers=SCORING_HEADERS).json()
    recommendation = body["compare"]["recommendation"]
    assert recommendation is not None

    assert recommendation["primary"]["id"] == "CS-1001"
    assert recommendation["primary"]["recommendation"] == "GO"
    assert recommendation["primary"]["score"] == 82

    assert recommendation["alternate"]["id"] == "CS-1002"
    assert recommendation["alternate"]["recommendation"] == "WAIT"

    assert recommendation["avoid"]["id"] == "CS-1004"
    assert recommendation["avoid"]["recommendation"] == "REJECT"

    # SiteScore row for every compared candidate reads "<score> <rec>".
    sitescore_row = next(
        metric for metric in body["compare"]["metrics"] if metric["key"] == "sitescore"
    )
    by_id = {value["id"]: value["text"] for value in sitescore_row["values"]}
    assert by_id["CS-1001"] == "82 GO"
    assert by_id["CS-1004"] == "49 REJECT"


def test_sitescore_scoring_requires_execute_permission() -> None:
    client = _client()
    # Missing roles -> fail-closed 403 on both read and write.
    anon = {"x-subject-id": "nobody", "x-tenant-id": "tenant-a"}
    assert client.get("/api/v1/operator/network-scoring", headers=anon).status_code == 403
    assert (
        client.post(
            "/api/v1/operator/network-scoring/candidates/CS-1001/score",
            headers=anon,
            json={"actorRoleId": "expansionManager"},
        ).status_code
        == 403
    )


def test_command_permissions_match_the_compare_write_guard() -> None:
    client = _client()
    # An executive may hold the same console persona, which grants nothing.
    for roles, allowed in (("executive", False), ("site_reviewer,expansion_user", True)):
        headers = {**SCORING_HEADERS, "x-roles": roles}
        read = client.get("/api/v1/operator/network-scoring", headers=headers)
        assert read.status_code == 200, read.text
        assert read.json()["commandPermissions"] == {"execute": allowed}
        write = client.post(
            "/api/v1/operator/network-scoring/compare",
            json={"candidateIds": ["CS-1001", "CS-1002"]},
            headers=headers,
        )
        assert write.status_code == (200 if allowed else 403), write.text


# (service method, HTTP method, path suffix, request body, logged route name)
UNAVAILABLE_ROUTES = [
    pytest.param("snapshot", "GET", "", None, "get_network_scoring", id="snapshot"),
    pytest.param(
        "score_candidate",
        "POST",
        "/candidates/CS-1001/score",
        {"actorName": "private-actor-name"},
        "score_candidate",
        id="score-candidate",
    ),
    pytest.param(
        "score_batch",
        "POST",
        "/score",
        {"actorName": "private-actor-name"},
        "score_batch",
        id="score-batch",
    ),
    pytest.param(
        "set_compare_set",
        "POST",
        "/compare",
        {"actorName": "private-actor-name", "candidateIds": ["CS-1001"]},
        "set_compare",
        id="compare",
    ),
]
UNDERLYING_TEXT = "postgresql://user:private-password@db/oday rejected the row"


def _request_unavailable(monkeypatch, service_method, method, suffix, body, *, code, sink):
    def unavailable(*_args, **_kwargs):
        raise NetworkScoringRuntimeUnavailable(UNDERLYING_TEXT, code=code)

    monkeypatch.setattr(NetworkScoringService, service_method, unavailable)
    # raising=False: without a route logger the sink simply stays empty.
    monkeypatch.setattr(
        network_scoring_routes, "_LOGGER", StructuredLogger("oday-api", sink=sink), raising=False
    )
    return _client().request(
        method,
        f"/api/v1/operator/network-scoring{suffix}",
        headers={**SCORING_HEADERS, "x-correlation-id": "corr-unavailable"},
        json=body,
    )


@pytest.mark.parametrize(
    ("code", "retryable"),
    [
        ("SITESCORE_CANONICAL_DEPENDENCY_UNAVAILABLE", True),
        ("SITESCORE_FEATURE_CONTRACT_INCOMPLETE", False),
    ],
)
@pytest.mark.parametrize(
    ("service_method", "method", "suffix", "body", "route"), UNAVAILABLE_ROUTES
)
def test_runtime_unavailable_503_logs_a_searchable_reason(
    monkeypatch, service_method, method, suffix, body, route, code, retryable
) -> None:
    sink = ListSink()
    response = _request_unavailable(
        monkeypatch, service_method, method, suffix, body, code=code, sink=sink
    )

    assert response.status_code == 503, response.text
    assert response.json()["detail"] == {
        "code": code,
        "message": UNDERLYING_TEXT,
        "retryable": retryable,
    }

    assert len(sink.records) == 1, "503 returned without a searchable reason log"
    entry = json.loads(sink.records[0].to_json())
    assert entry["level"] == "WARNING"
    assert entry["message"] == "network_scoring_unavailable"
    assert entry["error_code"] == code
    assert entry["correlation_id"] == "corr-unavailable"
    assert entry["action"] == route
    # Only the code is logged: never the exception text, body or identity.
    rendered = json.dumps(entry)
    for private in (UNDERLYING_TEXT, "private-password", "private-actor-name",
                    SCORING_HEADERS["x-subject-id"]):
        assert private not in rendered


@pytest.mark.parametrize(
    ("service_method", "method", "suffix", "body", "route"), UNAVAILABLE_ROUTES
)
def test_failing_log_sink_keeps_the_original_503(
    monkeypatch, service_method, method, suffix, body, route
) -> None:
    attempts = []

    def broken_sink(record) -> None:
        attempts.append(record.action)
        raise OSError("log stream closed")

    response = _request_unavailable(
        monkeypatch, service_method, method, suffix, body,
        code="SITESCORE_RUNTIME_UNAVAILABLE", sink=broken_sink,
    )

    assert attempts == [route]
    assert response.status_code == 503, response.text
    assert response.json()["detail"] == {
        "code": "SITESCORE_RUNTIME_UNAVAILABLE",
        "message": UNDERLYING_TEXT,
        "retryable": True,
    }
