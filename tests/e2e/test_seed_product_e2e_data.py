from __future__ import annotations

import json
import sys

from delivery_toolchain.e2e import seed_product_e2e_data

PLATFORM_FRESHNESS = {
    "availability": {"status": "AVAILABLE", "source": "data_platform"},
    "freshness": [{"source_snapshot_id": "foundation-release-1"}],
}


def test_seed_requests_carry_verified_tenant_scope(monkeypatch) -> None:
    requests = []

    class JsonResponse:
        def __enter__(self):
            return self

        def __exit__(self, *_args) -> None:
            return None

        def read(self) -> bytes:
            return json.dumps({"ok": True}).encode()

    def open_url(request, *, timeout: int):
        requests.append((request, timeout))
        return JsonResponse()

    monkeypatch.setattr(seed_product_e2e_data, "urlopen", open_url)

    seed_product_e2e_data.get_json("http://api/external-data/freshness")
    seed_product_e2e_data.post_json("http://api/heatzones/score-jobs", {})

    assert [request.get_header("X-tenant-id") for request, _timeout in requests] == [
        seed_product_e2e_data.TENANT_ID,
        seed_product_e2e_data.TENANT_ID,
    ]


def test_seed_records_platform_freshness_and_never_asks_for_a_fetch(monkeypatch, tmp_path) -> None:
    """The whole seed runs; ingestion history is neither triggered nor invented."""
    posted: list[str] = []

    def post(url, _payload):
        posted.append(url.removeprefix("http://api"))
        return {
            "case_id": "case-1", "job_id": "job-1", "export_id": "export-1",
            "audit_event_id": "evt-1",
        }

    def get(url):
        return PLATFORM_FRESHNESS if url.endswith("/external-data/freshness") else {"ok": True}

    monkeypatch.setattr(seed_product_e2e_data, "post_json", post)
    monkeypatch.setattr(seed_product_e2e_data, "get_json", get)
    monkeypatch.setattr(sys, "argv", [
        "seed", "--api-url", "http://api", "--source-stub-url", "http://stub",
        "--diagnostics-dir", str(tmp_path),
    ])

    assert seed_product_e2e_data.main() == 0

    assert posted == ["/avm/cases", "/heatzones/score-jobs", "/jobs", "/audit/evidence/export"]
    summary = json.loads((tmp_path / "seed-summary.json").read_text())
    assert summary["external_freshness"] == PLATFORM_FRESHNESS
    assert summary["external_freshness_source"] == "data_platform"
    assert not {"external_ingestion_run_id", "cutover_mode"} & set(summary)


def test_web_readiness_retries_transient_disconnect(monkeypatch) -> None:
    attempts = iter((OSError("server closed startup connection"), None))

    class ReadyResponse:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *_args) -> None:
            return None

    def open_url(_url: str, *, timeout: int):
        assert timeout == 10
        outcome = next(attempts)
        if outcome is not None:
            raise outcome
        return ReadyResponse()

    monkeypatch.setattr(seed_product_e2e_data, "urlopen", open_url)
    monkeypatch.setattr(seed_product_e2e_data.time, "sleep", lambda _seconds: None)

    seed_product_e2e_data.wait_for_http_url("http://127.0.0.1:3100")
