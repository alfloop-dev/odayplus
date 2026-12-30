"""Unit and real-Chromium tests for delivery_toolchain/e2e/capture_visual_audit.mjs.

ALL browser scenarios run exclusively against an ephemeral local synthetic
HTTP server bound to ``127.0.0.1:0``. Test results prove only local tool
behavior with synthetic data and never claim F11 acceptance or any tier0/tier1/
tier2 environment approval.

CI runs this whole file, browser cases included, in the ``visual-audit-capture``
run of ``orchestrator-shard``, which installs Chromium first; product-lint-unit
ignores the file. The cases need no live environment, so they do not carry
``requires_live_env``: that marker would deselect them from the shard.

Missing Chromium fails closed via ``pytest.fail`` rather than ``pytest.skip``,
in CI and locally alike. In GitHub Actions the run also fails if any collected
case was skipped, deselected or did not pass (see ``_EveryCaseRan``). Locally
that extra check stays off, so a developer may still select one case with ``-k``.
"""

from __future__ import annotations

import functools
import hashlib
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote, unquote, urlparse

import pytest
from PIL import Image

ROOT = Path(__file__).resolve().parents[2]
CAPTURE_SCRIPT = ROOT / "delivery_toolchain/e2e/capture_visual_audit.mjs"
BUILDER_SCRIPT = ROOT / "delivery_toolchain/e2e/build_visual_approval_receipt.py"
GATE_SCRIPT = ROOT / "delivery_toolchain/e2e/check_product_grade_ci_gates.py"
PREREQ_SCRIPT = ROOT / "delivery_toolchain/e2e/check_chromium_prerequisites.py"

CANDIDATE_SHA = "a1b2c3d4e5f60718293a4b5c6d7e8f9012345678"
SYNTH_ENV_LABEL = "local-synthetic"
SYNTH_USERNAME = "local-synth-login-user-9f31c2"
SYNTH_PASSWORD = "local-synth-login-pass-7e28b4"
SYNTH_ACCOUNT_ID = "acct-local-synth-0001"
SYNTH_TENANT_ID = "tenant-local-synth-0001"
SYNTH_SESSION_COOKIE = "oday_synth_session"
SYNTH_SESSION_TOKEN = "sess-local-synth-ok-token"
SCORING_CORR_ID = "corr-net-scoring-503-test"
RELEASE_504_CORR_ID = "corr-release-identity-504-test"
BUSINESS_ROLES = [
    "operations_manager",
    "marketing_manager",
    "expansion_user",
    "site_reviewer",
    "executive",
]


def _load_module(name: str, path: Path) -> Any:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


GATE = _load_module("product_grade_ci_gates_for_capture_test", GATE_SCRIPT)
BUILDER = _load_module("build_visual_approval_receipt_for_capture_test", BUILDER_SCRIPT)
PREREQ = _load_module("chromium_prerequisites_for_capture_test", PREREQ_SCRIPT)


@dataclass
class StubConfig:
    login_should_succeed: bool = True
    principal_roles: list[str] = field(default_factory=lambda: list(BUSINESS_ROLES))
    account_id: str = SYNTH_ACCOUNT_ID
    network_scoring_status: int = 200
    network_scoring_corr_id: str = SCORING_CORR_ID
    release_identity_mode: str = "ok"  # "ok" | "504" | "missing_web_sha"
    release_identity_extra_fields: dict[str, Any] = field(default_factory=dict)
    include_intake_case: bool = False
    intake_case_id: str = "case-synth-101"
    dom_bare_intake_href_id: str | None = None
    operator_intake_ids: list[str] | None = None
    canonical_intake_ids: list[str] | None = None
    operator_intakes_status: int = 200
    canonical_intakes_status: int = 200
    canonical_intakes_detail: str | None = None
    include_fixture_marker: bool = False
    expire_session_after_release_identity: bool = False
    session_expired: bool = False
    overflow_ws: str | None = None
    overflow_width_px: int = 1600
    landing_write_path: str | None = None
    route_write_ws: str | None = None
    route_write_path: str | None = None
    route_write_method: str = "POST"
    delay_ws: str | None = None
    delay_seconds: float = 0.0
    stop_event: threading.Event = field(default_factory=threading.Event)
    requests: list[tuple[str, str]] = field(default_factory=list)
    lock: threading.Lock = field(default_factory=threading.Lock)

    def record(self, method: str, path: str) -> None:
        with self.lock:
            self.requests.append((method, path))

    def resolved_operator_intake_ids(self) -> list[str]:
        if self.operator_intake_ids is not None:
            return list(self.operator_intake_ids)
        return []

    def resolved_canonical_intake_ids(self) -> list[str]:
        if self.canonical_intake_ids is not None:
            return list(self.canonical_intake_ids)
        if self.include_intake_case and self.operator_intake_ids is None:
            return [self.intake_case_id]
        return []


def _route_palette(route_key: str) -> tuple[str, str, str]:
    """Return deterministic visual styling unique per non-aliased route."""
    canonical = "network-shared" if route_key in {"radar", "listings"} else route_key
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    bg = f"#{digest[0:2]}{digest[2:4]}{digest[4:6]}"
    accent = f"#{digest[6:8]}{digest[8:10]}{digest[10:12]}"
    label = "Network Surface" if canonical == "network-shared" else canonical.title()
    return bg, accent, label


def _render_operator_html(
    route_path: str,
    *,
    fetch_network_scoring: bool,
    include_intake_case: bool,
    intake_case_id: str,
    dom_bare_intake_href_id: str | None = None,
    overflow_width_px: int | None = None,
    write_probe: tuple[str, str] | None = None,
) -> str:
    parsed = urlparse(route_path)
    params = parse_qs(parsed.query)
    ws = params.get("ws", ["home"])[0]
    tab = params.get("tab", [""])[0]
    intake_detail_script = ""
    if parsed.path.startswith("/intake/"):
        raw_case_id = unquote(parsed.path.split("/")[2])
        intake_kind = params.get("intakeKind", [""])[0]
        key = f"intake-{raw_case_id}"
        heading = f"Intake Case {raw_case_id}"
        if intake_kind == "canonical":
            detail_url = f"/api/v1/canonical-intakes/{quote(raw_case_id, safe='')}"
            intake_detail_script = f"""
<script>
  window.__intakeDetailStatus = "loading";
  fetch({json.dumps(detail_url)})
    .then(function(res) {{
      window.__intakeDetailStatus = String(res.status);
      var el = document.getElementById("intake-detail-state");
      if (el) el.textContent = "detail status " + res.status;
      return res.text();
    }})
    .catch(function() {{
      window.__intakeDetailStatus = "error";
    }});
</script>
"""
        elif not intake_kind:
            detail_url = f"/api/v1/intakes/{quote(raw_case_id, safe='')}"
            intake_detail_script = f"""
<script>
  window.__intakeDetailStatus = "loading";
  fetch({json.dumps(detail_url)})
    .then(function(res) {{
      window.__intakeDetailStatus = String(res.status);
      var el = document.getElementById("intake-detail-state");
      if (el) el.textContent = "detail status " + res.status;
      return res.text();
    }})
    .catch(function() {{
      window.__intakeDetailStatus = "error";
    }});
</script>
"""
        else:
            intake_detail_script = """
<script>
  window.__intakeDetailStatus = "invalid";
  console.error("invalid intakeKind parameter");
</script>
"""
    elif ws == "network" and tab in {"radar", "listings"}:
        key = tab
        heading = "Network Overview"
    else:
        key = ws
        heading = f"Workspace {ws}"

    bg, accent, label = _route_palette(key)
    intake_row_html = ""
    if include_intake_case and ws == "network" and tab == "radar":
        # Mirror real UI (ListingInboxIntakeView.tsx / CanonicalIntakeCasePicker.tsx):
        # rows are buttons navigating via router.push / location.assign, never <a href="/intake/...">.
        intake_row_html = (
            f'<div data-testid="intake-inbox-row-{intake_case_id}">'
            f'<button type="button" data-testid="intake-row-open-{intake_case_id}" '
            f'onclick="window.location.assign(\'/intake/{intake_case_id}\')">'
            f"Open case {intake_case_id}</button></div>"
        )
        if dom_bare_intake_href_id is not None:
            intake_row_html += (
                f'<a href="/intake/{quote(dom_bare_intake_href_id, safe="")}">'
                f"Bare link {dom_bare_intake_href_id}</a>"
            )
    intake_detail_html = (
        '<p id="intake-detail-state">loading detail</p>'
        if parsed.path.startswith("/intake/")
        else ""
    )
    overflow_html = ""
    if overflow_width_px is not None:
        overflow_html = (
            f'<div style="width: {overflow_width_px}px; height: 48px; background: #fee2e2;" '
            f'data-testid="overflow-banner">wide overflow element</div>'
        )
    write_script = ""
    if write_probe is not None:
        write_method, write_path = write_probe
        write_script = f"""
<script>
  fetch({json.dumps(write_path)}, {{ method: {json.dumps(write_method)}, body: "{{}}" }}).catch(function() {{}});
</script>
"""
    scoring_script = ""
    if fetch_network_scoring:
        scoring_script = """
<script>
  window.__scoringStatus = "loading";
  fetch("/api/v1/operator/network-scoring")
    .then(function(res) {
      window.__scoringStatus = String(res.status);
      var el = document.getElementById("scoring-state");
      if (el) el.textContent = "scoring status " + res.status;
      return res.text();
    })
    .catch(function() {
      window.__scoringStatus = "error";
    });
</script>
"""
    return f"""<!DOCTYPE html>
<html lang="zh-Hant">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>{heading}</title>
  <style>
    * {{ box-sizing: border-box; }}
    html, body {{
      margin: 0;
      padding: 0;
      width: 100%;
      font-family: sans-serif;
      background: #f4f6f8;
      color: #0f172a;
    }}
    header {{
      background: {bg};
      color: #ffffff;
      padding: 16px;
      border-bottom: 6px solid {accent};
    }}
    main {{
      padding: 16px;
      max-width: 100%;
    }}
    .card {{
      background: #ffffff;
      border: 2px solid {accent};
      border-radius: 8px;
      padding: 16px;
      margin-bottom: 12px;
      word-break: break-word;
    }}
    .swatch {{
      height: 36px;
      width: 100%;
      background: linear-gradient(90deg, {bg}, {accent});
      border-radius: 4px;
    }}
  </style>
</head>
<body>
  <header>
    <h1>{heading}</h1>
    <p>{label} — Local Operator Console</p>
  </header>
  <main>
    <div class="card">
      <div class="swatch"></div>
      <p id="scoring-state">scoring ready</p>
      {intake_detail_html}
      {intake_row_html}
    </div>
    {overflow_html}
  </main>
  {scoring_script}
  {intake_detail_script}
  {write_script}
</body>
</html>
"""


def _make_handler(cfg: StubConfig) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def _is_authenticated(self) -> bool:
            raw = self.headers.get("Cookie", "")
            cookie = SimpleCookie()
            cookie.load(raw)
            morsel = cookie.get(SYNTH_SESSION_COOKIE)
            return morsel is not None and morsel.value == SYNTH_SESSION_TOKEN

        def _send_bytes(
            self,
            status: int,
            body: bytes,
            content_type: str,
            extra_headers: dict[str, str] | None = None,
        ) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            for k, v in (extra_headers or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def _send_json(
            self,
            status: int,
            payload: dict[str, Any],
            extra_headers: dict[str, str] | None = None,
        ) -> None:
            data = json.dumps(payload).encode("utf-8")
            self._send_bytes(status, data, "application/json; charset=utf-8", extra_headers)

        def _redirect(self, location: str, set_cookie: str | None = None) -> None:
            self.send_response(303)
            self.send_header("Location", location)
            self.send_header("Content-Length", "0")
            self.send_header("Cache-Control", "no-store")
            if set_cookie:
                self.send_header("Set-Cookie", set_cookie)
            self.end_headers()

        def do_GET(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            cfg.record("GET", parsed.path)

            if parsed.path == "/favicon.ico":
                self._send_bytes(204, b"", "image/x-icon")
                return

            if parsed.path == "/login":
                err = parse_qs(parsed.query).get("error", [""])[0]
                banner = f'<div role="alert">{err}</div>' if err else ""
                html = f"""<!DOCTYPE html>
<html lang="zh-Hant">
<head><meta charset="utf-8" /><title>Login</title></head>
<body>
  {banner}
  <form action="/login" method="POST">
    <input type="text" name="username" required />
    <input type="password" name="password" required />
    <button type="submit">登入</button>
  </form>
</body>
</html>"""
                self._send_bytes(200, html.encode("utf-8"), "text/html; charset=utf-8")
                return

            if not self._is_authenticated():
                self._redirect("/login")
                return

            if parsed.path == "/api/v1/auth/principal":
                self._send_json(
                    200,
                    {
                        "account_id": cfg.account_id,
                        "tenant_id": SYNTH_TENANT_ID,
                        "roles": list(cfg.principal_roles),
                    },
                )
                return

            if parsed.path == "/api/v1/operator/bootstrap":
                payload: dict[str, Any] = {
                    "ok": True,
                    "workspace": "operator",
                    "tenant_id": SYNTH_TENANT_ID,
                }
                if cfg.include_fixture_marker:
                    payload["data_origin"] = "fixture"
                    payload["source_id"] = "local-baseline-seed"
                self._send_json(200, payload)
                return

            if parsed.path == "/api/v1/platform/release-identity":
                if cfg.expire_session_after_release_identity:
                    with cfg.lock:
                        cfg.session_expired = True
                if cfg.release_identity_mode == "504":
                    self._send_json(
                        504,
                        {
                            "error": {
                                "code": "WEB_API_UPSTREAM_TIMEOUT",
                                "summary": "upstream timed out",
                                "retryable": True,
                                "correlation_id": RELEASE_504_CORR_ID,
                            }
                        },
                        {"X-Correlation-Id": RELEASE_504_CORR_ID},
                    )
                    return
                if cfg.release_identity_mode == "missing_web_sha":
                    payload_ri: dict[str, Any] = {
                        "release_sha": CANDIDATE_SHA,
                        "release_profile": "full",
                    }
                    payload_ri.update(cfg.release_identity_extra_fields)
                    self._send_json(200, payload_ri)
                    return
                payload_ri = {
                    "release_sha": CANDIDATE_SHA,
                    "web_release_sha": CANDIDATE_SHA,
                    "release_profile": "full",
                }
                payload_ri.update(cfg.release_identity_extra_fields)
                self._send_json(200, payload_ri)
                return

            if parsed.path == "/api/v1/intakes":
                if cfg.operator_intakes_status != 200:
                    self._send_json(
                        cfg.operator_intakes_status,
                        {"detail": "OPERATOR_INTAKES_UNAVAILABLE"},
                    )
                    return
                self._send_json(
                    200,
                    {
                        "items": [
                            {"intake_id": cid} for cid in cfg.resolved_operator_intake_ids()
                        ],
                        "next_cursor": None,
                        "page_size": 25,
                    },
                )
                return

            if parsed.path.startswith("/api/v1/intakes/"):
                case_id = unquote(parsed.path[len("/api/v1/intakes/") :])
                if not case_id or "/" in case_id:
                    self._send_json(404, {"detail": "INTAKE_NOT_FOUND"})
                    return
                if cfg.operator_intakes_status != 200:
                    self._send_json(
                        cfg.operator_intakes_status,
                        {"detail": "OPERATOR_INTAKES_UNAVAILABLE"},
                    )
                    return
                if case_id in cfg.resolved_operator_intake_ids():
                    self._send_json(
                        200,
                        {"intake_id": case_id, "source": "operator", "status": "open"},
                    )
                    return
                self._send_json(404, {"detail": "INTAKE_NOT_FOUND"})
                return

            if parsed.path == "/api/v1/canonical-intakes":
                if cfg.canonical_intakes_status != 200:
                    err_body: dict[str, Any] = {
                        "detail": cfg.canonical_intakes_detail or "CANONICAL_INTAKES_UNAVAILABLE"
                    }
                    self._send_json(cfg.canonical_intakes_status, err_body)
                    return
                self._send_json(
                    200,
                    {
                        "items": [
                            {"intake_id": cid} for cid in cfg.resolved_canonical_intake_ids()
                        ],
                        "next_cursor": None,
                    },
                )
                return

            if parsed.path.startswith("/api/v1/canonical-intakes/"):
                case_id = unquote(parsed.path[len("/api/v1/canonical-intakes/") :])
                if not case_id or "/" in case_id:
                    self._send_json(404, {"detail": "CANONICAL_INTAKE_NOT_FOUND"})
                    return
                if cfg.canonical_intakes_status != 200:
                    err_body = {
                        "detail": cfg.canonical_intakes_detail or "CANONICAL_INTAKES_UNAVAILABLE"
                    }
                    self._send_json(cfg.canonical_intakes_status, err_body)
                    return
                if case_id in cfg.resolved_canonical_intake_ids():
                    self._send_json(
                        200,
                        {"intake_id": case_id, "source": "canonical", "status": "open"},
                    )
                    return
                self._send_json(404, {"detail": "CANONICAL_INTAKE_NOT_FOUND"})
                return

            if parsed.path == "/api/v1/operator/network-scoring":
                if cfg.network_scoring_status >= 400:
                    self._send_json(
                        cfg.network_scoring_status,
                        {
                            "error": {
                                "code": "network_scoring_unavailable",
                                "summary": "network scoring backend unavailable",
                                "correlation_id": cfg.network_scoring_corr_id,
                            }
                        },
                        {"X-Correlation-Id": cfg.network_scoring_corr_id},
                    )
                    return
                self._send_json(200, {"scores": [], "status": "ok"})
                return

            if parsed.path == "/operator" or parsed.path.startswith("/intake/"):
                with cfg.lock:
                    expired = cfg.session_expired
                if expired:
                    self._redirect("/login")
                    return
                params = parse_qs(parsed.query)
                ws = params.get("ws", [""])[0]
                if cfg.delay_ws is not None and ws == cfg.delay_ws and cfg.delay_seconds > 0:
                    if cfg.stop_event.wait(cfg.delay_seconds):
                        return
                is_network_tab = ws == "network" and params.get(
                    "tab", [""]
                )[0] in {"radar", "listings"}
                overflow_px = (
                    cfg.overflow_width_px if cfg.overflow_ws is not None and ws == cfg.overflow_ws else None
                )
                write_probe: tuple[str, str] | None = None
                if parsed.path == "/operator" and not parsed.query and cfg.landing_write_path:
                    write_probe = ("POST", cfg.landing_write_path)
                elif cfg.route_write_ws is not None and ws == cfg.route_write_ws and cfg.route_write_path:
                    write_probe = (cfg.route_write_method, cfg.route_write_path)
                html = _render_operator_html(
                    self.path,
                    fetch_network_scoring=is_network_tab,
                    include_intake_case=cfg.include_intake_case,
                    intake_case_id=cfg.intake_case_id,
                    dom_bare_intake_href_id=cfg.dom_bare_intake_href_id,
                    overflow_width_px=overflow_px,
                    write_probe=write_probe,
                )
                try:
                    self._send_bytes(200, html.encode("utf-8"), "text/html; charset=utf-8")
                except (BrokenPipeError, ConnectionResetError, OSError):
                    return
                return

            self._send_json(404, {"error": {"code": "NOT_FOUND"}})

        def do_POST(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            cfg.record("POST", parsed.path)
            length = int(self.headers.get("Content-Length", "0"))
            raw_body = self.rfile.read(length).decode("utf-8", errors="replace")
            if parsed.path == "/login":
                form = parse_qs(raw_body)
                user = form.get("username", [""])[0]
                password = form.get("password", [""])[0]
                if cfg.login_should_succeed and user == SYNTH_USERNAME and password == SYNTH_PASSWORD:
                    self._redirect(
                        "/operator",
                        set_cookie=f"{SYNTH_SESSION_COOKIE}={SYNTH_SESSION_TOKEN}; HttpOnly; Path=/",
                    )
                else:
                    self._redirect("/login?error=AUTH_INVALID_CREDENTIALS")
                return
            self._send_json(405, {"error": {"code": "METHOD_NOT_ALLOWED"}})

        def do_PUT(self) -> None:  # noqa: N802
            cfg.record("PUT", urlparse(self.path).path)
            self._send_json(405, {"error": {"code": "METHOD_NOT_ALLOWED"}})

        def do_PATCH(self) -> None:  # noqa: N802
            cfg.record("PATCH", urlparse(self.path).path)
            self._send_json(405, {"error": {"code": "METHOD_NOT_ALLOWED"}})

        def do_DELETE(self) -> None:  # noqa: N802
            cfg.record("DELETE", urlparse(self.path).path)
            self._send_json(405, {"error": {"code": "METHOD_NOT_ALLOWED"}})

    return Handler


@contextmanager
def run_stub_server(cfg: StubConfig) -> Iterator[str]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _make_handler(cfg))
    host, port = server.server_address
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://{host}:{port}"
    finally:
        cfg.stop_event.set()
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def _run_node_capture(
    args: list[str],
    *,
    script: Path | str = CAPTURE_SCRIPT,
    node_args: tuple[str, ...] = (),
    cwd: Path = ROOT,
    env_override: dict[str, str | None] | None = None,
) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    if env_override is not None:
        for key, value in env_override.items():
            if value is None:
                env.pop(key, None)
            else:
                env[key] = value
    return subprocess.run(
        ["node", *node_args, str(script), *args],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def _assert_no_secrets_leaked(*texts: str) -> None:
    for text in texts:
        assert SYNTH_USERNAME not in text, "login username leaked"
        assert SYNTH_PASSWORD not in text, "login password leaked"


def _assert_no_non_read_writes(cfg: StubConfig) -> None:
    writes = [
        (method, path)
        for method, path in cfg.requests
        if method not in {"GET", "HEAD", "OPTIONS"}
    ]
    assert writes == [("POST", "/login")], f"unexpected write requests sent: {writes}"


def _run_builder_cli(audit_path: Path, output_path: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            sys.executable,
            str(BUILDER_SCRIPT),
            "--audit",
            str(audit_path),
            "--output",
            str(output_path),
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )


# ---------------------------------------------------------------------------
# Fast unit tests (no Chromium required)
# ---------------------------------------------------------------------------


def test_cli_refuses_missing_base_url_or_expected_sha(tmp_path: Path) -> None:
    out_dir = tmp_path / "out"
    env = {
        "ODP_VISUAL_AUDIT_USERNAME": SYNTH_USERNAME,
        "ODP_VISUAL_AUDIT_PASSWORD": SYNTH_PASSWORD,
    }
    res_no_url = _run_node_capture(
        ["--expected-sha", CANDIDATE_SHA, "--output-dir", str(out_dir)],
        env_override=env,
    )
    assert res_no_url.returncode == 2
    assert "--base-url is required" in res_no_url.stderr
    _assert_no_secrets_leaked(res_no_url.stdout, res_no_url.stderr)

    res_no_sha = _run_node_capture(
        ["--base-url", "http://127.0.0.1:9", "--output-dir", str(out_dir)],
        env_override=env,
    )
    assert res_no_sha.returncode == 2
    assert "--expected-sha" in res_no_sha.stderr
    _assert_no_secrets_leaked(res_no_sha.stdout, res_no_sha.stderr)


def test_cli_refuses_invalid_sha_and_embedded_url_credentials(tmp_path: Path) -> None:
    out_dir = tmp_path / "out"
    env = {
        "ODP_VISUAL_AUDIT_USERNAME": SYNTH_USERNAME,
        "ODP_VISUAL_AUDIT_PASSWORD": SYNTH_PASSWORD,
    }
    res_bad_sha = _run_node_capture(
        ["--base-url", "http://127.0.0.1:9", "--expected-sha", "abc123", "--output-dir", str(out_dir)],
        env_override=env,
    )
    assert res_bad_sha.returncode == 2
    assert "40-character" in res_bad_sha.stderr

    res_embed = _run_node_capture(
        [
            "--base-url",
            f"http://{SYNTH_USERNAME}:{SYNTH_PASSWORD}@127.0.0.1:9",
            "--expected-sha",
            CANDIDATE_SHA,
            "--output-dir",
            str(out_dir),
        ],
        env_override=env,
    )
    assert res_embed.returncode == 2
    assert "embedded credentials" in res_embed.stderr
    _assert_no_secrets_leaked(res_embed.stdout, res_embed.stderr)


@pytest.mark.parametrize("flag", ["--username", "--password", "--roles"])
def test_cli_refuses_credential_and_role_flags(tmp_path: Path, flag: str) -> None:
    res = _run_node_capture(
        [
            "--base-url",
            "http://127.0.0.1:9",
            "--expected-sha",
            CANDIDATE_SHA,
            "--output-dir",
            str(tmp_path / "out"),
            flag,
            SYNTH_PASSWORD,
        ],
        env_override={
            "ODP_VISUAL_AUDIT_USERNAME": SYNTH_USERNAME,
            "ODP_VISUAL_AUDIT_PASSWORD": SYNTH_PASSWORD,
        },
    )
    assert res.returncode == 2
    assert "Refused flag" in res.stderr
    _assert_no_secrets_leaked(res.stdout, res.stderr)


def test_cli_refuses_missing_credential_env_vars(tmp_path: Path) -> None:
    res = _run_node_capture(
        [
            "--base-url",
            "http://127.0.0.1:9",
            "--expected-sha",
            CANDIDATE_SHA,
            "--output-dir",
            str(tmp_path / "out"),
        ],
        env_override={
            "ODP_VISUAL_AUDIT_USERNAME": None,
            "ODP_VISUAL_AUDIT_PASSWORD": None,
        },
    )
    assert res.returncode == 2
    assert "ODP_VISUAL_AUDIT_USERNAME" in res.stderr
    assert "ODP_VISUAL_AUDIT_PASSWORD" in res.stderr


def test_cli_entry_paths_and_module_import(tmp_path: Path) -> None:
    env = {
        "ODP_VISUAL_AUDIT_USERNAME": SYNTH_USERNAME,
        "ODP_VISUAL_AUDIT_PASSWORD": SYNTH_PASSWORD,
    }
    file_link = tmp_path / "audit link.mjs"
    file_link.symlink_to(CAPTURE_SCRIPT)
    special_link = tmp_path / "audit #?link.mjs"
    special_link.symlink_to(CAPTURE_SCRIPT)
    dash_link = tmp_path / "-"
    dash_link.symlink_to(CAPTURE_SCRIPT)
    dir_link = tmp_path / "e2e-link"
    dir_link.symlink_to(CAPTURE_SCRIPT.parent, target_is_directory=True)

    direct = _run_node_capture(["--print-contract"])
    assert direct.returncode == 0, direct.stderr
    assert direct.stderr == ""
    direct_contract = json.loads(direct.stdout)
    assert set(direct_contract["routes"]) == set(GATE.REQUIRED_VISUAL_ROUTES)
    assert set(direct_contract["viewports"]) == set(GATE.REQUIRED_VISUAL_VIEWPORTS)
    assert set(direct_contract["data_dependent_routes"]) == set(GATE.DATA_DEPENDENT_VISUAL_ROUTES)

    entries: list[tuple[Path | str, tuple[str, ...], Path]] = [
        (CAPTURE_SCRIPT, (), ROOT),
        (CAPTURE_SCRIPT.relative_to(ROOT), (), ROOT),
        (file_link, (), tmp_path),
        (Path(file_link.name), (), tmp_path),
        (special_link, (), tmp_path),
        (dir_link / CAPTURE_SCRIPT.name, (), tmp_path),
        ("./-", (), tmp_path),
        (dash_link, (), tmp_path),
        (CAPTURE_SCRIPT, ("--preserve-symlinks-main",), ROOT),
        (file_link, ("--preserve-symlinks-main",), tmp_path),
        (Path(file_link.name), ("--preserve-symlinks-main",), tmp_path),
        (special_link, ("--preserve-symlinks-main",), tmp_path),
        (dir_link / CAPTURE_SCRIPT.name, ("--preserve-symlinks-main",), tmp_path),
        (file_link, ("--preserve-symlinks",), tmp_path),
    ]

    for script, node_args, cwd in entries:
        label = f"node {' '.join(node_args)} {script} (cwd={cwd})"
        missing = _run_node_capture([], script=script, node_args=node_args, cwd=cwd, env_override=env)
        assert missing.returncode == 2, f"{label}: {missing.stderr}"
        assert missing.stdout == "", label
        assert "--base-url is required" in missing.stderr, label
        _assert_no_secrets_leaked(missing.stdout, missing.stderr)

        result = _run_node_capture(["--print-contract"], script=script, node_args=node_args, cwd=cwd)
        assert result.returncode == 0, f"{label}: {result.stderr}"
        assert result.stderr == "", label
        assert result.stdout == direct.stdout, label
        assert json.loads(result.stdout) == direct_contract, label

        # An eval-looking option after the script is a CLI argument, not an eval program.
        refused = _run_node_capture(
            ["-e", "0"], script=script, node_args=node_args, cwd=cwd, env_override=env
        )
        assert refused.returncode == 2, f"{label}: {refused.stderr}"
        assert refused.stdout == "", label
        assert refused.stderr.startswith("capture_visual_audit: "), label
        _assert_no_secrets_leaked(refused.stdout, refused.stderr)

        # A literal "-" after the script is a CLI argument, not stdin mode.
        dash_arg = _run_node_capture(
            ["-"], script=script, node_args=node_args, cwd=cwd, env_override=env
        )
        assert dash_arg.returncode == 2, f"{label}: {dash_arg.stderr}"
        assert dash_arg.stdout == "", label
        assert "Unknown argument: -" in dash_arg.stderr, label
        _assert_no_secrets_leaked(dash_arg.stdout, dash_arg.stderr)


def test_module_import_never_starts_capture(tmp_path: Path) -> None:
    """Importing neither captures nor ends the caller, whatever the caller's arguments are."""
    env = os.environ | {
        "ODP_VISUAL_AUDIT_USERNAME": SYNTH_USERNAME,
        "ODP_VISUAL_AUDIT_PASSWORD": SYNTH_PASSWORD,
    }
    file_link = tmp_path / "audit link.mjs"
    file_link.symlink_to(CAPTURE_SCRIPT)
    dash_link = tmp_path / "-"
    dash_link.symlink_to(CAPTURE_SCRIPT)
    dir_link = tmp_path / "e2e-link"
    dir_link.symlink_to(CAPTURE_SCRIPT.parent, target_is_directory=True)
    importer = tmp_path / "importer.mjs"

    direct_contract = _run_node_capture(["--print-contract"])
    assert direct_contract.returncode == 0, direct_contract.stderr

    # argv[1] is the imported module itself: only the launch mode tells it from a CLI start.
    esm = (
        'import { pathToFileURL } from "node:url";\n'
        "await import(pathToFileURL(process.argv[1]).href);\n"
        'console.log("imported");'
    )
    commonjs = (
        'import(require("node:url").pathToFileURL(process.argv[1]).href)'
        '.then(() => console.log("imported"));'
    )
    for module in (CAPTURE_SCRIPT, file_link, dir_link / CAPTURE_SCRIPT.name):
        module_uri = json.dumps(module.as_uri())
        importer.write_text(f'import {module_uri};\nconsole.log("imported");\n', encoding="utf-8")
        esm_stdin = f'await import({module_uri});\nconsole.log("imported");\n'
        cjs_stdin = f'import({module_uri}).then(() => console.log("imported"));\n'

        cases: list[tuple[list[str], str | None, Path, bool]] = [
            ([str(importer)], None, ROOT, False),
            ([str(importer), str(module), "--print-contract"], None, ROOT, False),
            (["--preserve-symlinks", str(importer)], None, tmp_path, False),
            (["--preserve-symlinks-main", str(importer)], None, tmp_path, False),
            (["--input-type=module", "-e", esm, str(module)], None, ROOT, False),
            (["--input-type=module", "--eval", esm, str(module), "--print-contract"], None, ROOT, False),
            ([f"--eval={commonjs}", str(module)], None, ROOT, False),
            (["-p", f'{commonjs[:-1]}, "imported"', str(module)], None, ROOT, True),
            (["-pe", f'{commonjs[:-1]}, "imported"', str(module)], None, ROOT, True),
            (["--print", f'{commonjs[:-1]}, "imported"', str(module)], None, ROOT, True),
            # In tmp_path, a symlink literally named "-" points at capture_visual_audit.mjs.
            (["--input-type=module", "-"], esm_stdin, tmp_path, False),
            (["--input-type=module", "-", str(module), "--print-contract"], esm_stdin, tmp_path, False),
            (["--input-type=module", "--", "-"], esm_stdin, tmp_path, False),
            (["--input-type=module"], esm_stdin, tmp_path, False),
            (["--preserve-symlinks-main", "--input-type=module", "-"], esm_stdin, tmp_path, False),
            (["-"], cjs_stdin, tmp_path, False),
        ]
        for command, stdin_data, cwd, is_print_mode in cases:
            imported = subprocess.run(
                ["node", *command],
                input=stdin_data,
                cwd=cwd,
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            label = f"{module}: {command[:3]} (cwd={cwd})"
            assert imported.returncode == 0, f"{label}: {imported.stderr}"
            if is_print_mode:
                assert set(imported.stdout.splitlines()) == {"imported"}, label
            else:
                assert imported.stdout == "imported\n", label
            assert imported.stderr == "", label

    assert dash_link.is_symlink()
    contract_via_preserved_symlink = subprocess.run(
        [
            "node",
            "--preserve-symlinks",
            "--input-type=module",
            "-e",
            (
                f"import {{ loadVisualContractFromGate }} from {json.dumps(file_link.as_uri())};\n"
                "console.log(JSON.stringify(loadVisualContractFromGate(), null, 2));\n"
            ),
        ],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert contract_via_preserved_symlink.returncode == 0, contract_via_preserved_symlink.stderr
    assert contract_via_preserved_symlink.stderr == ""
    assert contract_via_preserved_symlink.stdout == direct_contract.stdout


def test_worker_and_tricky_imports_never_start_capture(tmp_path: Path) -> None:
    """Worker threads, query/hash imports, and --import preloads never trigger the CLI."""
    import base64

    env = os.environ | {
        "ODP_VISUAL_AUDIT_USERNAME": SYNTH_USERNAME,
        "ODP_VISUAL_AUDIT_PASSWORD": SYNTH_PASSWORD,
    }
    file_link = tmp_path / "audit link.mjs"
    file_link.symlink_to(CAPTURE_SCRIPT)
    special_link = tmp_path / "audit #?link.mjs"
    special_link.symlink_to(CAPTURE_SCRIPT)
    dir_link = tmp_path / "e2e-link"
    dir_link.symlink_to(CAPTURE_SCRIPT.parent, target_is_directory=True)
    unused_out_dir = tmp_path / "should-not-exist"

    worker_importer_src = (
        'import { parentPort } from "node:worker_threads";\n'
        'import { pathToFileURL } from "node:url";\n'
        "await import(pathToFileURL(process.argv[1]).href);\n"
        'parentPort.postMessage("imported");\n'
    )
    worker_file_src = (
        'import { parentPort } from "node:worker_threads";\n'
        'import { pathToFileURL } from "node:url";\n'
        "await import(pathToFileURL(process.argv[2]).href);\n"
        'parentPort.postMessage("imported");\n'
    )
    worker_query_src = (
        'import { parentPort } from "node:worker_threads";\n'
        'import { pathToFileURL } from "node:url";\n'
        'await import(pathToFileURL(process.argv[1]).href + "?imported=1#frag");\n'
        'parentPort.postMessage("imported");\n'
    )
    eval_worker_src = (
        'const { pathToFileURL } = require("node:url");\n'
        'const { parentPort } = require("node:worker_threads");\n'
        'import(pathToFileURL(process.argv[2]).href).then(() => parentPort.postMessage("imported"));\n'
    )
    worker_file = tmp_path / "worker-importer.mjs"
    worker_file.write_text(worker_file_src, encoding="utf-8")
    plain_importer = tmp_path / "plain-importer.mjs"
    plain_importer.write_text('console.log("imported");\n', encoding="utf-8")

    data_url = (
        "data:text/javascript;base64,"
        + base64.b64encode(worker_importer_src.encode("utf-8")).decode("ascii")
    )
    query_data_url = (
        "data:text/javascript;base64,"
        + base64.b64encode(worker_query_src.encode("utf-8")).decode("ascii")
    )

    worker_driver = (
        'import { Worker } from "node:worker_threads";\n'
        "const spec = JSON.parse(process.argv[1]);\n"
        "const target = spec.useUrl ? new URL(spec.entry) : spec.entry;\n"
        "const w = new Worker(target, spec.options);\n"
        "const messages = [];\n"
        'w.on("message", (msg) => messages.push(msg));\n'
        'w.on("error", (err) => { console.error(err); process.exitCode = 1; });\n'
        'w.on("exit", (code) => {\n'
        "  if (code !== 0) {\n"
        "    console.error(`worker exited ${code}`);\n"
        "    process.exit(code);\n"
        "  }\n"
        "  if (spec.expectMessage) {\n"
        '    if (messages.length !== 1 || messages[0] !== "imported") {\n'
        "      console.error(`unexpected messages: ${JSON.stringify(messages)}`);\n"
        "      process.exit(1);\n"
        "    }\n"
        '    console.log("imported");\n'
        "  } else if (messages.length !== 0) {\n"
        "    console.error(`unexpected messages: ${JSON.stringify(messages)}`);\n"
        "    process.exit(1);\n"
        "  }\n"
        "});\n"
    )

    for module in (CAPTURE_SCRIPT, file_link, special_link, dir_link / CAPTURE_SCRIPT.name):
        worker_cases: list[tuple[str, tuple[str, ...], dict[str, Any]]] = [
            (
                "data-url-bare",
                (),
                {
                    "entry": data_url,
                    "useUrl": True,
                    "expectMessage": True,
                    "options": {"argv": [str(module)], "execArgv": []},
                },
            ),
            (
                "data-url-print-contract",
                (),
                {
                    "entry": data_url,
                    "useUrl": True,
                    "expectMessage": True,
                    "options": {"argv": [str(module), "--print-contract"], "execArgv": []},
                },
            ),
            (
                "data-url-output-dir",
                (),
                {
                    "entry": data_url,
                    "useUrl": True,
                    "expectMessage": True,
                    "options": {
                        "argv": [str(module), "--output-dir", str(unused_out_dir)],
                        "execArgv": [],
                    },
                },
            ),
            (
                "data-url-preserve-parent-empty-exec",
                ("--preserve-symlinks-main",),
                {
                    "entry": data_url,
                    "useUrl": True,
                    "expectMessage": True,
                    "options": {"argv": [str(module), "--print-contract"], "execArgv": []},
                },
            ),
            (
                "data-url-preserve-both",
                ("--preserve-symlinks-main",),
                {
                    "entry": data_url,
                    "useUrl": True,
                    "expectMessage": True,
                    "options": {
                        "argv": [str(module), "--print-contract"],
                        "execArgv": ["--preserve-symlinks-main"],
                    },
                },
            ),
            (
                "eval-worker",
                (),
                {
                    "entry": eval_worker_src,
                    "useUrl": False,
                    "expectMessage": True,
                    "options": {
                        "eval": True,
                        "argv": [str(module), "--output-dir", str(unused_out_dir)],
                        "execArgv": [],
                    },
                },
            ),
            (
                "file-worker",
                (),
                {
                    "entry": str(worker_file),
                    "useUrl": False,
                    "expectMessage": True,
                    "options": {"argv": [str(module), "--print-contract"], "execArgv": []},
                },
            ),
            (
                "direct-worker-empty",
                (),
                {
                    "entry": str(module),
                    "useUrl": False,
                    "expectMessage": False,
                    "options": {"argv": [], "execArgv": []},
                },
            ),
            (
                "direct-worker-print-contract",
                (),
                {
                    "entry": str(module),
                    "useUrl": False,
                    "expectMessage": False,
                    "options": {"argv": ["--print-contract"], "execArgv": []},
                },
            ),
            (
                "query-hash-data-url-worker",
                (),
                {
                    "entry": query_data_url,
                    "useUrl": True,
                    "expectMessage": True,
                    "options": {"argv": [str(module)], "execArgv": []},
                },
            ),
        ]
        for case_name, node_args, spec in worker_cases:
            proc = subprocess.run(
                ["node", *node_args, "--input-type=module", "-e", worker_driver, json.dumps(spec)],
                cwd=tmp_path,
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            label = f"{module.name}: {case_name}"
            assert proc.returncode == 0, f"{label}: rc={proc.returncode} stderr={proc.stderr}"
            expected_stdout = "imported\n" if spec["expectMessage"] else ""
            assert proc.stdout == expected_stdout, label
            assert proc.stderr == "", label
            _assert_no_secrets_leaked(proc.stdout, proc.stderr)
            assert not unused_out_dir.exists(), label

        query_eval = subprocess.run(
            [
                "node",
                "--input-type=module",
                "-e",
                (
                    'import { pathToFileURL } from "node:url";\n'
                    'await import(pathToFileURL(process.argv[1]).href + "?imported=1#frag");\n'
                    'console.log("imported");\n'
                ),
                str(module),
            ],
            cwd=tmp_path,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        label = f"{module.name}: query-hash-eval-import"
        assert query_eval.returncode == 0, f"{label}: {query_eval.stderr}"
        assert query_eval.stdout == "imported\n", label
        assert query_eval.stderr == "", label
        _assert_no_secrets_leaked(query_eval.stdout, query_eval.stderr)

        for preload_label, preload_cmd, preload_stdin in (
            ("preload-file", [f"--import={module.as_uri()}", str(plain_importer)], None),
            (
                "preload-stdin",
                [f"--import={module.as_uri()}", "--input-type=module", "-"],
                'console.log("imported");\n',
            ),
        ):
            preload = subprocess.run(
                ["node", *preload_cmd],
                input=preload_stdin,
                cwd=tmp_path,
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            label = f"{module.name}: {preload_label}"
            assert preload.returncode == 0, f"{label}: {preload.stderr}"
            assert preload.stdout == "imported\n", label
            assert preload.stderr == "", label
            _assert_no_secrets_leaked(preload.stdout, preload.stderr)


@pytest.fixture
def entry_links(tmp_path: Path) -> dict[str, str]:
    """Links to the capture script, and callers that import it, all in ``tmp_path``."""
    for name in ("-audit.mjs", "link.mjs", "a #?b.mjs", "noext.js", "other/splice.mjs", "pkg/index.js"):
        link = tmp_path / name
        link.parent.mkdir(exist_ok=True)
        link.symlink_to(CAPTURE_SCRIPT)
    resume = (
        "await import(pathToFileURL(target).href);\n"
        'console.log("caller-resumed");\n'
    )
    header = 'import { pathToFileURL } from "node:url";\nconst target = process.argv[2];\n'
    splice = "process.argv.splice(1, 1);\n"
    files = {
        "plain.mjs": 'console.log("caller-resumed");\n',
        "splice.mjs": header + splice + resume,
        "assign.mjs": header + "process.argv[1] = target;\n" + resume,
        "chdir-splice.mjs": header + splice + 'process.chdir("/");\n' + resume,
        "clear.mjs": header + splice + 'process.execArgv = [];\nprocess.title = "x";\n' + resume,
        "splice.cjs": (
            'process.argv.splice(1, 1);\nimport(require("node:url").pathToFileURL(process.argv[1]).href)'
            '.then(() => console.log("caller-resumed"));\n'
        ),
        "chdir.mjs": 'process.chdir("/");\n',
        "set-argv.mjs": 'process.argv[1] = "/nonexistent.mjs";\n',
        "preload-importer.mjs": f'await import({json.dumps((tmp_path / "link.mjs").as_uri())});\n',
    }
    for name, content in files.items():
        (tmp_path / name).write_text(content, encoding="utf-8")
    return {
        "script": str(CAPTURE_SCRIPT),
        "script_url": CAPTURE_SCRIPT.as_uri(),
        "link": str(tmp_path / "link.mjs"),
        "link_url": (tmp_path / "link.mjs").as_uri(),
        "special_url": (tmp_path / "a #?b.mjs").as_uri(),
        "dash": str(tmp_path / "-audit.mjs"),
        "dash_url": (tmp_path / "-audit.mjs").as_uri(),
        "noext_url": (tmp_path / "noext.js").as_uri(),
        "same_name": str(tmp_path / "other/splice.mjs"),
    }


@functools.lru_cache(maxsize=1)
def _node_capabilities() -> dict[str, bool]:
    """Probe the active ``node`` binary's real capabilities (never assume by major version)."""
    def _probe(cmd: list[str], *, env_extra: dict[str, str] | None = None) -> bool:
        env = os.environ.copy()
        if env_extra:
            env.update(env_extra)
        res = subprocess.run(
            ["node", *cmd],
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
        return res.returncode == 0

    with tempfile.TemporaryDirectory() as td:
        cfg_path = Path(td) / "empty.config.json"
        cfg_path.write_text("{}", encoding="utf-8")
        return {
            "import_meta_main": _probe(
                ["--input-type=module", "-e", 'process.exit(typeof import.meta.main === "boolean" ? 0 : 1)']
            ),
            "vm_main_context_loader": _probe(
                ["-e", 'process.exit(require("node:vm").constants?.USE_MAIN_CONTEXT_DEFAULT_LOADER ? 0 : 1)']
            ),
            "permission_model": _probe(["--no-warnings", "--permission", "--allow-fs-read=*", "-e", ""])
            or _probe(["--no-warnings", "--experimental-permission", "--allow-fs-read=*", "-e", ""]),
            "entry_url_cli": _probe(["--no-warnings", "--entry-url", "-e", ""]),
            "entry_url_env": _probe(
                ["--no-warnings", "-e", ""],
                env_extra={"NODE_OPTIONS": "--entry-url"},
            ),
            "experimental_config_file": _probe(
                ["--no-warnings", f"--experimental-config-file={cfg_path}", "-e", ""]
            ),
            "specifier_resolution_cli": (
                _probe(["--no-warnings", "--experimental-specifier-resolution", "-e", ""])
                and _probe(["--no-warnings", "--es-module-specifier-resolution", "-e", ""])
            ),
        }


def _assert_unsupported_flag_refused(
    result: subprocess.CompletedProcess[str], capability: str
) -> None:
    expected_markers: dict[str, tuple[str, ...]] = {
        "entry_url_cli": ("bad option: --entry-url",),
        "entry_url_env": ("--entry-url is not allowed in NODE_OPTIONS", "bad option: --entry-url"),
        "experimental_config_file": ("bad option: --experimental-config-file",),
        "specifier_resolution_cli": (
            "bad option: --experimental-specifier-resolution",
            "bad option: --es-module-specifier-resolution",
        ),
    }
    assert result.returncode == 9, f"{capability}: expected rc=9, got {result.returncode}: {result.stderr}"
    assert result.stdout == "", f"{capability}: unexpected stdout: {result.stdout!r}"
    markers = expected_markers[capability]
    assert any(marker in result.stderr for marker in markers), (
        f"{capability}: stderr missing {markers}: {result.stderr!r}"
    )
    _assert_no_secrets_leaked(result.stdout, result.stderr)


def _run_launch(
    command: str | list[str],
    links: dict[str, str],
    cwd: Path,
    *args: str,
    stdin: str = "",
    env_extra: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run ``node <command>`` and return the CompletedProcess without masking errors."""
    raw_parts = command.split(" ") if isinstance(command, str) else command
    node_args = [part.format(**links) for part in raw_parts]
    env = os.environ | {
        "ODP_VISUAL_AUDIT_USERNAME": SYNTH_USERNAME,
        "ODP_VISUAL_AUDIT_PASSWORD": SYNTH_PASSWORD,
    }
    if env_extra:
        env.update(env_extra)
    result = subprocess.run(
        ["node", *node_args, *args],
        input=stdin,
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    _assert_no_secrets_leaked(result.stdout, result.stderr)
    return result


def _expected_gate_contract() -> dict[str, Any]:
    return {
        "routes": sorted(GATE.REQUIRED_VISUAL_ROUTES),
        "base_routes": sorted(GATE.REQUIRED_VISUAL_ROUTES - GATE.DATA_DEPENDENT_VISUAL_ROUTES),
        "viewports": sorted(GATE.REQUIRED_VISUAL_VIEWPORTS),
        "data_dependent_routes": sorted(GATE.DATA_DEPENDENT_VISUAL_ROUTES),
    }


def _assert_cli_launch_pair(
    command: str | list[str],
    links: dict[str, str],
    cwd: Path,
    required_capability: str | None,
    record_property: pytest.RecordProperty,
    *,
    env_extra: dict[str, str] | None = None,
    expected_stdout: str | None = None,
) -> None:
    caps = _node_capabilities()
    if required_capability is not None and not caps[required_capability]:
        if required_capability in {
            "entry_url_cli",
            "entry_url_env",
            "experimental_config_file",
            "specifier_resolution_cli",
        }:
            record_property("capability_mode", "runtime_unsupported_flag")
            record_property("unsupported_capability", required_capability)
            missing = _run_launch(command, links, cwd, env_extra=env_extra)
            _assert_unsupported_flag_refused(missing, required_capability)
            return
        record_property("capability_mode", f"requires_{required_capability}")
        record_property("unsupported_capability", required_capability)
        assert not caps[required_capability]
        return

    record_property("capability_mode", "executed")
    missing = _run_launch(command, links, cwd, env_extra=env_extra)
    assert missing.returncode == 2, missing.stderr
    assert missing.stdout == ""
    assert missing.stderr.startswith("capture_visual_audit: --base-url is required")

    printed = _run_launch(command, links, cwd, "--print-contract", env_extra=env_extra)
    assert printed.returncode == 0, printed.stderr
    assert printed.stderr == ""
    if expected_stdout is not None:
        assert printed.stdout == expected_stdout
    assert json.loads(printed.stdout) == _expected_gate_contract()


def _assert_import_resumes(
    command: str | list[str],
    links: dict[str, str],
    cwd: Path,
    args: tuple[str, ...],
    required_capability: str | None,
    record_property: pytest.RecordProperty,
    *,
    stdin: str = "",
    env_extra: dict[str, str] | None = None,
) -> None:
    caps = _node_capabilities()
    if required_capability is not None and not caps[required_capability]:
        if required_capability in {
            "entry_url_cli",
            "entry_url_env",
            "experimental_config_file",
            "specifier_resolution_cli",
        }:
            record_property("capability_mode", "runtime_unsupported_flag")
            record_property("unsupported_capability", required_capability)
            result = _run_launch(command, links, cwd, *args, stdin=stdin, env_extra=env_extra)
            _assert_unsupported_flag_refused(result, required_capability)
            return
        record_property("capability_mode", f"requires_{required_capability}")
        record_property("unsupported_capability", required_capability)
        assert not caps[required_capability]
        return

    record_property("capability_mode", "executed")
    result = _run_launch(command, links, cwd, *args, stdin=stdin, env_extra=env_extra)
    assert result.returncode == 0, result.stderr
    assert result.stdout == "caller-resumed\n"
    assert result.stderr == ""


@pytest.mark.parametrize(
    ("command", "required_capability"),
    [
        # Node leaves a leading "-" entry unresolved in argv[1].
        pytest.param("-- -audit.mjs", None, id="double-dash-leading-dash"),
        pytest.param("./-audit.mjs", None, id="dot-slash-leading-dash"),
        pytest.param("--import={dash_url} -- -audit.mjs", None, id="preload-eq-double-dash"),
        pytest.param("--import {dash_url} -- -audit.mjs", None, id="preload-space-double-dash"),
        pytest.param("--preserve-symlinks-main -- -audit.mjs", None, id="preserve-double-dash"),
        # A module that is both preload and entry is evaluated once, as a preload.
        pytest.param("--import={script_url} {script}", None, id="preload-eq-script"),
        pytest.param("--import={link_url} {link}", None, id="preload-eq-link-abs"),
        pytest.param("--import={script_url} link.mjs", None, id="preload-eq-script-rel-link"),
        pytest.param("--import=./preload-importer.mjs link.mjs", None, id="preload-importer-rel-link"),
        pytest.param("--no-warnings --entry-url {script_url}", "entry_url_cli", id="entry-url-script"),
        pytest.param("--no-warnings --entry-url {special_url}", "entry_url_cli", id="entry-url-special"),
        pytest.param(
            "--no-warnings --entry-url --import={script_url} {script_url}",
            "entry_url_cli",
            id="entry-url-preload-eq-script",
        ),
        pytest.param(
            "--no-warnings --entry-url --import={link_url} {link_url}",
            "entry_url_cli",
            id="entry-url-preload-eq-link",
        ),
        pytest.param(
            "--no-warnings --entry-url --import {special_url} {special_url}",
            "entry_url_cli",
            id="entry-url-preload-space-special",
        ),
        pytest.param(
            "--no-warnings --entry-url --import={link_url} ./link.mjs",
            "entry_url_cli",
            id="entry-url-preload-rel-link",
        ),
        pytest.param(
            "--no-warnings --entry-url --import={link_url}?a#b {link_url}?a#b",
            "entry_url_cli",
            id="entry-url-preload-query-hash",
        ),
        # Node finds these entries by extension and directory lookup.
        pytest.param("noext", None, id="extensionless-entry"),
        pytest.param("pkg", None, id="directory-index-entry"),
        pytest.param("--import={noext_url} noext", None, id="preload-extensionless-entry"),
        # Preloads may change the working directory or argv before the entry runs.
        pytest.param("--import=./chdir.mjs link.mjs", None, id="preload-chdir-rel-link"),
        pytest.param(
            "--import=./chdir.mjs --import={link_url} ./link.mjs",
            None,
            id="preload-chdir-and-preload-link",
        ),
        pytest.param("--import=./set-argv.mjs link.mjs", None, id="preload-mutates-argv1"),
        pytest.param("-i -e 1 {link}", None, id="interactive-eval-with-entry"),
    ],
)
def test_every_launch_mode_starts_cli(
    tmp_path: Path,
    entry_links: dict[str, str],
    command: str,
    required_capability: str | None,
    record_property: pytest.RecordProperty,
) -> None:
    _assert_cli_launch_pair(command, entry_links, tmp_path, required_capability, record_property)


@pytest.mark.parametrize(
    ("command", "required_capability"),
    [
        pytest.param("splice.mjs {link}", None, id="splice-link"),
        pytest.param("splice.mjs {script}", None, id="splice-script"),
        pytest.param("splice.mjs {dash}", None, id="splice-dash"),
        pytest.param("splice.mjs {same_name}", None, id="splice-same-name"),
        pytest.param("splice.cjs {link}", None, id="cjs-splice-link"),
        pytest.param("assign.mjs {link}", None, id="assign-link"),
        pytest.param("chdir-splice.mjs {link}", None, id="chdir-splice-link"),
        pytest.param("--no-warnings clear.mjs {link}", None, id="clear-exec-splice-link"),
        pytest.param("--preserve-symlinks-main splice.mjs {link}", None, id="preserve-splice-link"),
        pytest.param("--import={link_url} splice.mjs {link}", None, id="preload-splice-link"),
        pytest.param("--import={link_url} plain.mjs {link}", None, id="preload-plain-link"),
        pytest.param("--import={link_url} - {link}", None, id="preload-stdin-link"),
        # Known limit: before import.meta.main, --entry-url leaves only argv[1] to go by.
        pytest.param(
            "--no-warnings --entry-url ./splice.mjs {link}",
            "import_meta_main",
            id="entry-url-splice-link",
        ),
        pytest.param(
            "--no-warnings --entry-url --import={link_url} ./plain.mjs {link_url}",
            "entry_url_cli",
            id="entry-url-preload-plain",
        ),
    ],
)
@pytest.mark.parametrize("args", [(), ("--print-contract",)], ids=["bare", "print-contract"])
def test_import_resumes_caller_whatever_argv_says(
    tmp_path: Path,
    entry_links: dict[str, str],
    command: str,
    required_capability: str | None,
    args: tuple[str, ...],
    record_property: pytest.RecordProperty,
) -> None:
    _assert_import_resumes(
        command,
        entry_links,
        tmp_path,
        args,
        required_capability,
        record_property,
        stdin='console.log("caller-resumed");\n',
    )


@pytest.fixture
def round5_dirs(tmp_path: Path) -> dict[str, Any]:
    """Paired A/B directories with colliding names, execArgv mutators, and #? symlinks."""
    dir_a = tmp_path / "A"
    dir_b = tmp_path / "B"
    dir_a.mkdir()
    dir_b.mkdir()

    # Same-name collision (pure import): A/caller.mjs chdirs to B (where B/caller.mjs -> capture).
    (dir_a / "caller.mjs").write_text(
        f"process.chdir({json.dumps(str(dir_b))});\n"
        f"await import({json.dumps(CAPTURE_SCRIPT.as_uri())});\n"
        'console.log("caller-resumed");\n',
        encoding="utf-8",
    )
    (dir_b / "caller.mjs").symlink_to(CAPTURE_SCRIPT)
    (dir_a / "noop.mjs").write_text("", encoding="utf-8")

    # Same-name collision (CLI): A/link.mjs -> capture, B/link.mjs is another file.
    link_a = dir_a / "link.mjs"
    link_a.symlink_to(CAPTURE_SCRIPT)
    (dir_b / "link.mjs").write_text('console.log("other-file");\n', encoding="utf-8")
    (dir_a / "preload-chdir.mjs").write_text(
        f"process.chdir({json.dumps(str(dir_b))});\n"
        f"await import({json.dumps(link_a.as_uri())});\n",
        encoding="utf-8",
    )

    # execArgv mutations in both directions.
    (dir_a / "preload-clear-exec.mjs").write_text(
        "process.execArgv = [];\n"
        f"await import({json.dumps(link_a.as_uri())});\n",
        encoding="utf-8",
    )
    (dir_a / "preload-clear-and-chdir.mjs").write_text(
        "process.execArgv = [];\n"
        f"process.chdir({json.dumps(str(dir_b))});\n"
        f"await import({json.dumps(link_a.as_uri())});\n",
        encoding="utf-8",
    )
    (dir_a / "grow-exec.mjs").write_text(
        'import { pathToFileURL } from "node:url";\n'
        'process.execArgv.push("--dummy");\n'
        "await import(pathToFileURL(process.argv[2]).href);\n"
        'console.log("caller-resumed");\n',
        encoding="utf-8",
    )

    # Special `#?` symlink and plain caller for NODE_OPTIONS / --entry-url cross-checks.
    special_link = dir_a / "audit #?link.mjs"
    special_link.symlink_to(CAPTURE_SCRIPT)
    (dir_a / "plain.mjs").write_text('console.log("caller-resumed");\n', encoding="utf-8")

    return {
        "dir_a": dir_a,
        "dir_b": dir_b,
        "script": str(CAPTURE_SCRIPT),
        "script_url": CAPTURE_SCRIPT.as_uri(),
        "link_a": str(link_a),
        "link_a_url": link_a.as_uri(),
        "special_name": special_link.name,
        "special_url": special_link.as_uri(),
    }


@pytest.mark.parametrize(
    "case_spec",
    [
        pytest.param(
            ("preload-chdir-same-name", ["--import=./preload-chdir.mjs", "link.mjs"], None, None),
            id="preload-chdir-same-name",
        ),
        pytest.param(
            ("preload-clear-exec", ["--import=./preload-clear-exec.mjs", "link.mjs"], None, None),
            id="preload-clear-exec",
        ),
        pytest.param(
            (
                "preload-clear-and-chdir",
                ["--import=./preload-clear-and-chdir.mjs", "link.mjs"],
                None,
                None,
            ),
            id="preload-clear-and-chdir",
        ),
        pytest.param(
            (
                "node-options-title-eq-quoted",
                ["--import={special_url}", "{special_name}"],
                {"NODE_OPTIONS": '--title="review --entry-url title"'},
                None,
            ),
            id="node-options-title-eq-quoted",
        ),
        pytest.param(
            (
                "node-options-title-space-quoted",
                ["--import={special_url}", "{special_name}"],
                {"NODE_OPTIONS": '--title "review --entry-url title"'},
                None,
            ),
            id="node-options-title-space-quoted",
        ),
        pytest.param(
            (
                "cli-title-separate-arg",
                ["--title", "review --entry-url title", "--import={special_url}", "{special_name}"],
                None,
                None,
            ),
            id="cli-title-separate-arg",
        ),
        pytest.param(
            (
                "real-entry-url-env-special",
                ["--no-warnings", "--import={special_url}", "{special_url}"],
                {"NODE_OPTIONS": "--entry-url"},
                "entry_url_env",
            ),
            id="real-entry-url-env-special",
        ),
        pytest.param(
            (
                "real-entry-url-env-special-query-hash",
                ["--no-warnings", "--import={special_url}?q=1#h", "{special_url}?q=1#h"],
                {"NODE_OPTIONS": "--entry-url"},
                "entry_url_env",
            ),
            id="real-entry-url-env-special-query-hash",
        ),
        pytest.param(
            (
                "real-entry-url-env-negated",
                ["--no-warnings", "--no-entry-url", "--import={special_url}", "{special_name}"],
                {"NODE_OPTIONS": "--entry-url"},
                "entry_url_env",
            ),
            id="real-entry-url-env-negated",
        ),
        pytest.param(
            (
                "preserve-symlinks-main-preload-distinct-url",
                ["--preserve-symlinks-main", "--import={script_url}", "link.mjs"],
                None,
                None,
            ),
            id="preserve-symlinks-main-preload-distinct-url",
        ),
    ],
)
def test_round5_startup_identity_cli_modes(
    round5_dirs: dict[str, Any],
    case_spec: tuple[str, list[str], dict[str, str] | None, str | None],
    record_property: pytest.RecordProperty,
) -> None:
    """CLI startup stays authoritative across chdir, cleared execArgv, quoted flags, and entry-url."""
    direct = _run_node_capture(["--print-contract"])
    assert direct.returncode == 0, direct.stderr
    assert direct.stderr == ""
    assert json.loads(direct.stdout) == _expected_gate_contract()

    _, cmd, env_extra, required_capability = case_spec
    _assert_cli_launch_pair(
        cmd,
        round5_dirs,
        round5_dirs["dir_a"],
        required_capability,
        record_property,
        env_extra=env_extra,
        expected_stdout=direct.stdout,
    )


@pytest.mark.parametrize(
    "case_spec",
    [
        pytest.param(("caller-chdir-same-name", ["caller.mjs"], None, None), id="caller-chdir-same-name"),
        pytest.param(
            ("caller-chdir-same-name-with-noop-preload", ["--import=./noop.mjs", "caller.mjs"], None, None),
            id="caller-chdir-same-name-with-noop-preload",
        ),
        pytest.param(("grow-exec-script", ["grow-exec.mjs", "{script}"], None, None), id="grow-exec-script"),
        pytest.param(("grow-exec-link", ["grow-exec.mjs", "{link_a}"], None, None), id="grow-exec-link"),
        pytest.param(
            (
                "real-entry-url-env-plain-import",
                ["--no-warnings", "--import={link_a_url}", "./plain.mjs", "{link_a_url}"],
                {"NODE_OPTIONS": "--entry-url"},
                "entry_url_env",
            ),
            id="real-entry-url-env-plain-import",
        ),
    ],
)
@pytest.mark.parametrize("args", [(), ("--print-contract",)], ids=["bare", "print-contract"])
def test_round5_startup_identity_import_modes(
    round5_dirs: dict[str, Any],
    case_spec: tuple[str, list[str], dict[str, str] | None, str | None],
    args: tuple[str, ...],
    record_property: pytest.RecordProperty,
) -> None:
    """Pure imports resume the caller across chdir collisions, grown execArgv, and entry-url."""
    _, cmd, env_extra, required_capability = case_spec
    _assert_import_resumes(
        cmd,
        round5_dirs,
        round5_dirs["dir_a"],
        args,
        required_capability,
        record_property,
        env_extra=env_extra,
    )


@pytest.fixture
def round6_dirs(tmp_path: Path) -> dict[str, Any]:
    """Paired A/B directories reproducing all round-6 counterexamples and edge modes."""
    dir_a = tmp_path / "A"
    dir_b = tmp_path / "B"
    dir_a.mkdir()
    dir_b.mkdir()

    link_a = dir_a / "link.mjs"
    link_a.symlink_to(CAPTURE_SCRIPT)
    (dir_b / "link.mjs").write_text('console.log("other-file");\n', encoding="utf-8")

    caller_b = dir_b / "caller.mjs"
    caller_b.symlink_to(CAPTURE_SCRIPT)

    plain_a = dir_a / "plain.mjs"
    plain_a.write_text('console.log("caller-resumed");\n', encoding="utf-8")
    (dir_a / "noop.mjs").write_text("", encoding="utf-8")
    (dir_a / "clear-options.cjs").write_text("delete process.env.NODE_OPTIONS;\n", encoding="utf-8")

    # Counterexample 1 (CLI): preload appends valid args, chdirs to B, imports A/link.mjs.
    (dir_a / "preload-push-chdir.mjs").write_text(
        'process.argv.push("--environment", "local-review");\n'
        f"process.chdir({json.dumps(str(dir_b))});\n"
        f"await import({json.dumps(link_a.as_uri())});\n",
        encoding="utf-8",
    )
    # Counterexample 1 (Import): caller keeps argv length, rewrites argv[1] to B/caller.mjs, imports it.
    (dir_a / "caller.mjs").write_text(
        f"process.argv[1] = {json.dumps(str(caller_b))};\n"
        f"await import({json.dumps(caller_b.as_uri())});\n"
        'console.log("caller-resumed");\n',
        encoding="utf-8",
    )

    # Counterexample 2 (CLI/Import): relative --entry-url with preload chdir to B.
    (dir_a / "preload-chdir-only.mjs").write_text(
        f"process.chdir({json.dumps(str(dir_b))});\n"
        f"await import({json.dumps(link_a.as_uri())});\n",
        encoding="utf-8",
    )
    (dir_a / "preload-chdir-bcaller.mjs").write_text(
        f"process.chdir({json.dumps(str(dir_b))});\n"
        f"await import({json.dumps(caller_b.as_uri())});\n",
        encoding="utf-8",
    )
    (dir_a / "caller-plain.mjs").write_text('console.log("caller-resumed");\n', encoding="utf-8")

    # Counterexample 3b: config file import source.
    (dir_a / "node.config.json").write_text(
        json.dumps({"nodeOptions": {"import": [link_a.as_uri()]}}),
        encoding="utf-8",
    )

    # Preload timing: append --print-contract AFTER await import(A/link.mjs).
    (dir_a / "preload-push-after-import.mjs").write_text(
        f"await import({json.dumps(link_a.as_uri())});\n"
        'process.argv.push("--print-contract");\n',
        encoding="utf-8",
    )

    # argv[1] and the working directory change without the capture script being imported first.
    (dir_a / "set-argv-and-chdir.mjs").write_text(
        'process.argv[1] = "/nonexistent.mjs";\n'
        f"process.chdir({json.dumps(str(dir_b))});\n",
        encoding="utf-8",
    )
    (dir_a / "mutate-argv-and-chdir.mjs").write_text(
        f"process.argv[1] = {json.dumps(str(caller_b))};\n"
        f"process.chdir({json.dumps(str(dir_b))});\n",
        encoding="utf-8",
    )
    (dir_a / "static-mutator-caller.mjs").write_text(
        'import "./mutate-argv-and-chdir.mjs";\n'
        f"import {json.dumps(caller_b.as_uri())};\n"
        'console.log("caller-resumed");\n',
        encoding="utf-8",
    )

    # vm.runInThisContext isolation: hook must not confuse vm import() with run_main.
    vm_code = f"import({json.dumps(link_a.as_uri())})"
    (dir_a / "vm-import-caller.mjs").write_text(
        'import vm from "node:vm";\n'
        f"await import({json.dumps(link_a.as_uri())});\n"
        f"await vm.runInThisContext({json.dumps(vm_code)}, {{\n"
        "  importModuleDynamically: vm.constants.USE_MAIN_CONTEXT_DEFAULT_LOADER,\n"
        "});\n"
        'console.log("caller-resumed");\n',
        encoding="utf-8",
    )

    return {
        "dir_a": dir_a,
        "dir_b": dir_b,
        "link_a_url": link_a.as_uri(),
        "plain_a_url": plain_a.as_uri(),
    }


@pytest.mark.parametrize(
    ("cmd", "env_extra", "required_capability"),
    [
        pytest.param(
            ["--import=./preload-push-chdir.mjs", "./link.mjs"],
            None,
            None,
            id="preload-push-args-and-chdir-same-name",
        ),
        pytest.param(
            ["--no-warnings", "--entry-url", "--import=./preload-chdir-only.mjs", "./link.mjs"],
            None,
            "entry_url_cli",
            id="relative-entry-url-preload-chdir",
        ),
        pytest.param(
            ["--require", "./clear-options.cjs", "./link.mjs"],
            {"NODE_OPTIONS": "--import={link_a_url}"},
            None,
            id="cleared-node-options-import",
        ),
        pytest.param(
            ["--no-warnings", "--require", "./clear-options.cjs", "{link_a_url}"],
            {"NODE_OPTIONS": "--entry-url --import={link_a_url}"},
            "entry_url_env",
            id="cleared-node-options-entry-url-import",
        ),
        pytest.param(
            ["--no-warnings", "--experimental-config-file=./node.config.json", "./link.mjs"],
            None,
            "experimental_config_file",
            id="experimental-config-file-import",
        ),
        pytest.param(
            ["--no-warnings", "--experimental-specifier-resolution", "--import={link_a_url}", "./link.mjs"],
            None,
            None,
            id="experimental-specifier-resolution-preload",
        ),
        pytest.param(
            ["--import=./set-argv-and-chdir.mjs", "./link.mjs"],
            None,
            None,
            id="non-importing-preload-mutates-argv1-and-chdir",
        ),
        pytest.param(
            ["--preserve-symlinks", "--preserve-symlinks-main", "--import={link_a_url}", "./link.mjs"],
            None,
            None,
            id="dual-preserve-symlinks-preload",
        ),
    ],
)
def test_round6_paired_cli_modes(
    round6_dirs: dict[str, Any],
    cmd: list[str],
    env_extra: dict[str, str] | None,
    required_capability: str | None,
    record_property: pytest.RecordProperty,
) -> None:
    """Round-6 counterexamples must fail with exit 2 (missing args) and print exact gate contract."""
    direct = _run_node_capture(["--print-contract"])
    assert direct.returncode == 0, direct.stderr
    assert direct.stderr == ""
    assert json.loads(direct.stdout) == _expected_gate_contract()

    expanded_env = (
        {k: v.format(**round6_dirs) for k, v in env_extra.items()} if env_extra else None
    )
    _assert_cli_launch_pair(
        cmd,
        round6_dirs,
        round6_dirs["dir_a"],
        required_capability,
        record_property,
        env_extra=expanded_env,
        expected_stdout=direct.stdout,
    )


def test_round6_preload_timing_push_after_import(round6_dirs: dict[str, Any]) -> None:
    """Args appended by preload after awaiting import(link) are visible when CLI main runs."""
    direct = _run_node_capture(["--print-contract"])
    assert direct.returncode == 0, direct.stderr
    printed = _run_launch(
        ["--import=./preload-push-after-import.mjs", "./link.mjs"],
        round6_dirs,
        round6_dirs["dir_a"],
    )
    assert printed.returncode == 0, printed.stderr
    assert printed.stderr == ""
    assert printed.stdout == direct.stdout
    assert json.loads(printed.stdout) == _expected_gate_contract()


@pytest.mark.parametrize(
    ("cmd", "env_extra", "required_capability"),
    [
        pytest.param(
            ["--import=./noop.mjs", "./caller.mjs"],
            None,
            None,
            id="noop-preload-caller-rewrites-argv1-same-length",
        ),
        pytest.param(
            ["--no-warnings", "--entry-url", "--import=./preload-chdir-bcaller.mjs", "./caller-plain.mjs"],
            None,
            "entry_url_cli",
            id="relative-entry-url-preload-chdir-import-bcaller",
        ),
        pytest.param(
            ["--require", "./clear-options.cjs", "./plain.mjs"],
            {"NODE_OPTIONS": "--import={link_a_url}"},
            None,
            id="cleared-node-options-import-plain",
        ),
        pytest.param(
            ["--no-warnings", "--require", "./clear-options.cjs", "{plain_a_url}"],
            {"NODE_OPTIONS": "--entry-url --import={link_a_url}"},
            "entry_url_env",
            id="cleared-node-options-entry-url-import-plain",
        ),
        pytest.param(
            ["--no-warnings", "--experimental-config-file=./node.config.json", "./plain.mjs"],
            None,
            "experimental_config_file",
            id="experimental-config-file-import-plain",
        ),
        pytest.param(
            ["--no-warnings", "--experimental-specifier-resolution", "--import={link_a_url}", "./plain.mjs"],
            None,
            None,
            id="experimental-specifier-resolution-import-plain",
        ),
        pytest.param(
            ["./static-mutator-caller.mjs"],
            None,
            None,
            id="sibling-static-mutator-import-bcaller",
        ),
        pytest.param(
            ["--no-warnings", "./vm-import-caller.mjs"],
            None,
            "vm_main_context_loader",
            id="vm-run-in-this-context-import-isolation",
        ),
    ],
)
@pytest.mark.parametrize("args", [(), ("--print-contract",)], ids=["bare", "print-contract"])
def test_round6_paired_import_modes(
    round6_dirs: dict[str, Any],
    cmd: list[str],
    env_extra: dict[str, str] | None,
    required_capability: str | None,
    args: tuple[str, ...],
    record_property: pytest.RecordProperty,
) -> None:
    """Paired pure-import cases must always resume the caller without triggering CLI."""
    expanded_env = (
        {k: v.format(**round6_dirs) for k, v in env_extra.items()} if env_extra else None
    )
    _assert_import_resumes(
        cmd,
        round6_dirs,
        round6_dirs["dir_a"],
        args,
        required_capability,
        record_property,
        env_extra=expanded_env,
    )


@pytest.fixture
def round7_dir(tmp_path: Path) -> dict[str, Any]:
    """Links, callers and preloads for the round-7 counterexamples."""
    link = tmp_path / "link.mjs"
    link.symlink_to(CAPTURE_SCRIPT)
    imported = json.dumps(link.as_uri())
    resumed = 'console.log("caller-resumed");\n'
    vm_import = (
        f"await vm.runInThisContext({json.dumps(f'import({imported})')}, "
        "{ importModuleDynamically: vm.constants.USE_MAIN_CONTEXT_DEFAULT_LOADER });\n"
    )
    files = {
        "caller.mjs": f"await import({imported});\n{resumed}",
        "vm-first.mjs": f'import vm from "node:vm";\n{vm_import}{resumed}',
        "vm-argv.mjs": (
            f'import vm from "node:vm";\nprocess.argv[1] = {json.dumps(str(link))};\n{vm_import}{resumed}'
        ),
        "vm-again.mjs": f'import vm from "node:vm";\nawait import({imported});\n{vm_import}{resumed}',
        # The caller looks the link up by absolute path and names it in argv[1] before importing it.
        "lookup-caller.mjs": (
            'import { createRequire } from "node:module";\n'
            f"process.argv[1] = createRequire(import.meta.url).resolve({json.dumps(str(link))});\n"
            f"process.argv[1] = {json.dumps(str(link))};\n"
            f"await import({imported});\n{resumed}"
        ),
        # `--require` preloads look absolute paths up before Node resolves the entry.
        "loaded.cjs": "",
        "unloaded.cjs": "",
        "lookup-preload.cjs": (
            f"require({json.dumps(str(tmp_path / 'loaded.cjs'))});\n"
            f"require.resolve({json.dumps(str(tmp_path / 'unloaded.cjs'))});\n"
        ),
        "clear-options.cjs": (
            f"require.resolve({json.dumps(str(tmp_path / 'unloaded.cjs'))});\nprocess.execArgv = [];\n"
        ),
        "import-preload.cjs": f"import({imported});\n",
        "lookup-import-preload.cjs": (
            f"require.resolve({json.dumps(str(tmp_path / 'unloaded.cjs'))});\nimport({imported});\n"
        ),
        "import-timer-preload.cjs": f"import({imported});\nsetInterval(() => {{}}, 1000);\n",
        "set-argv-and-chdir.mjs": (
            'process.argv[1] = "/nonexistent.mjs";\n'
            f"process.chdir({json.dumps(str(tmp_path / 'elsewhere'))});\n"
        ),
        "timer-preload.mjs": f"await import({imported});\nsetInterval(() => {{}}, 1000);\n",
    }
    for name, content in files.items():
        (tmp_path / name).write_text(content, encoding="utf-8")
    # The same names in the other directory mean the opposite: a plain file and a link.
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "link.mjs").write_text('console.log("other-file");\n', encoding="utf-8")
    (elsewhere / "lookup-caller.mjs").symlink_to(CAPTURE_SCRIPT)
    return {
        "dir": tmp_path,
        "script": str(CAPTURE_SCRIPT),
        "link": str(link),
        "link_url": link.as_uri(),
        "lookup_preload": str(tmp_path / "lookup-preload.cjs"),
    }


@pytest.mark.parametrize(
    "command",
    [
        pytest.param("--no-async-stack-traces {script}", id="no-async-stacks-script"),
        pytest.param("--no-async-stack-traces {link}", id="no-async-stacks-link"),
        pytest.param("--no-async-stack-traces --import={link_url} ./link.mjs", id="no-async-stacks-preload"),
        pytest.param("--import=./timer-preload.mjs ./link.mjs", id="preload-importer-with-timer"),
        pytest.param(
            "--require={lookup_preload} --import={link_url} ./link.mjs",
            id="require-absolute-and-import-preload",
        ),
        # The import starts before, and finishes after, Node resolves the entry.
        pytest.param("--require=./import-preload.cjs ./link.mjs", id="require-preload-unawaited-import"),
        pytest.param(
            "--require=./import-timer-preload.cjs ./link.mjs", id="require-preload-unawaited-import-timer"
        ),
    ],
)
def test_round7_cli_modes(
    round7_dir: dict[str, Any], command: str, record_property: pytest.RecordProperty
) -> None:
    """The entry is recognised without stack traces, loader hooks or an untouched argv."""
    direct = _run_node_capture(["--print-contract"])
    assert direct.returncode == 0, direct.stderr
    _assert_cli_launch_pair(
        command,
        round7_dir,
        round7_dir["dir"],
        None,
        record_property,
        expected_stdout=direct.stdout,
    )


@pytest.mark.parametrize(
    ("command", "required_capability"),
    [
        pytest.param("--no-async-stack-traces ./caller.mjs", None, id="no-async-stacks-caller"),
        pytest.param("--no-warnings ./vm-first.mjs", "vm_main_context_loader", id="vm-import"),
        pytest.param(
            "--no-warnings ./vm-again.mjs", "vm_main_context_loader", id="vm-import-after-import"
        ),
        pytest.param(
            "--no-warnings ./vm-argv.mjs", "vm_main_context_loader", id="vm-import-names-link-in-argv"
        ),
        pytest.param(
            "--no-warnings --import={link_url} ./vm-again.mjs",
            "vm_main_context_loader",
            id="preload-then-vm-import",
        ),
        pytest.param("./lookup-caller.mjs {link}", None, id="caller-looks-link-up"),
        pytest.param(
            "--require=./import-preload.cjs ./caller.mjs {link}",
            None,
            id="require-preload-unawaited-import-caller",
        ),
        pytest.param(
            "--require={lookup_preload} ./caller.mjs {link}", None, id="require-absolute-preload-caller"
        ),
    ],
)
@pytest.mark.parametrize("args", [(), ("--print-contract",)], ids=["bare", "print-contract"])
def test_round7_import_modes(
    round7_dir: dict[str, Any],
    command: str,
    required_capability: str | None,
    args: tuple[str, ...],
    record_property: pytest.RecordProperty,
) -> None:
    """Importing stays inert when the same URL is loaded again through the VM loader."""
    _assert_import_resumes(
        command,
        round7_dir,
        round7_dir["dir"],
        args,
        required_capability,
        record_property,
    )


# Preloads that look files up, clear the options or import the script, each with and without
# another preload that rewrites argv[1] and changes to a directory with colliding names.
CROSS_REQUIRES = [
    pytest.param("--require=./loaded.cjs", id="require-empty"),
    pytest.param("--require=./lookup-preload.cjs", id="require-lookup"),
    pytest.param("--require ./clear-options.cjs", id="require-clears-options"),
    pytest.param("--require=./lookup-import-preload.cjs", id="require-lookup-and-import"),
]
CROSS_IMPORTS = [
    pytest.param("", id="argv-kept"),
    pytest.param("--import=./set-argv-and-chdir.mjs", id="argv-and-cwd-changed"),
]


@pytest.mark.parametrize("entry", ["{script}", "./link.mjs"], ids=["direct", "link"])
@pytest.mark.parametrize("import_preload", CROSS_IMPORTS)
@pytest.mark.parametrize("require_preload", CROSS_REQUIRES)
def test_preload_cross_starts_cli(
    round7_dir: dict[str, Any],
    require_preload: str,
    import_preload: str,
    entry: str,
    record_property: pytest.RecordProperty,
) -> None:
    """Preload lookups and rewritten argv together never hide a real CLI start."""
    direct = _run_node_capture(["--print-contract"])
    assert direct.returncode == 0, direct.stderr
    _assert_cli_launch_pair(
        " ".join(filter(None, [require_preload, import_preload, entry])),
        round7_dir,
        round7_dir["dir"],
        None,
        record_property,
        expected_stdout=direct.stdout,
    )


@pytest.mark.parametrize("args", [(), ("{link}", "--print-contract")], ids=["bare", "names-link"])
@pytest.mark.parametrize("import_preload", CROSS_IMPORTS)
@pytest.mark.parametrize("require_preload", CROSS_REQUIRES)
def test_preload_cross_import_resumes_caller(
    round7_dir: dict[str, Any],
    require_preload: str,
    import_preload: str,
    args: tuple[str, ...],
    record_property: pytest.RecordProperty,
) -> None:
    """A caller that looks the link up and puts it in argv[1] is not a CLI start under any preload."""
    _assert_import_resumes(
        " ".join(filter(None, [require_preload, import_preload, "./lookup-caller.mjs"])),
        round7_dir,
        round7_dir["dir"],
        tuple(arg.format(**round7_dir) for arg in args),
        None,
        record_property,
    )


@pytest.mark.parametrize("args", [(), ("--print-contract",)], ids=["bare", "print-contract"])
def test_round7_import_needs_only_file_reads_under_permission_model(
    round7_dir: dict[str, Any], args: tuple[str, ...], record_property: pytest.RecordProperty
) -> None:
    """With only the caller and script directories readable, a plain import needs no worker."""
    directories = [f"{round7_dir['dir']}/*", f"{CAPTURE_SCRIPT.parent}/*"]
    # The flag was renamed, and Node before 20.10 or so takes one comma-separated list instead
    # of repeated flags. A caller that does not import the script shows which form works.
    forms = [
        ["--no-warnings", flag, *reads]
        for flag in ("--permission", "--experimental-permission")
        for reads in (
            [f"--allow-fs-read={directory}" for directory in directories],
            [f"--allow-fs-read={','.join(directories)}"],
        )
    ]
    control = round7_dir["dir"] / "control.mjs"
    control.write_text('console.log("caller-resumed");\n', encoding="utf-8")
    usable = [
        form
        for form in forms
        if _run_launch([*form, "./control.mjs"], round7_dir, round7_dir["dir"]).returncode == 0
    ]
    assert bool(usable) == _node_capabilities()["permission_model"]
    _assert_import_resumes(
        [*(usable or forms)[0], "./caller.mjs"],
        round7_dir,
        round7_dir["dir"],
        args,
        "permission_model",
        record_property,
    )


def test_node_runtime_capability_matrix_reports_executed_vs_unsupported(
    record_property: pytest.RecordProperty,
) -> None:
    """Record exact runtime capability probe outcomes so executed vs unsupported stay visible."""
    caps = _node_capabilities()
    expected_keys = {
        "import_meta_main",
        "vm_main_context_loader",
        "permission_model",
        "entry_url_cli",
        "entry_url_env",
        "experimental_config_file",
        "specifier_resolution_cli",
    }
    assert set(caps.keys()) == expected_keys
    assert all(isinstance(v, bool) for v in caps.values())
    assert caps["specifier_resolution_cli"] is True

    executed = sorted(k for k, v in caps.items() if v)
    unsupported = sorted(k for k, v in caps.items() if not v)
    record_property("node_capabilities_executed", ",".join(executed))
    record_property("node_capabilities_unsupported", ",".join(unsupported))


def test_print_contract_matches_gate_without_duplicating_route_list() -> None:
    res = _run_node_capture(["--print-contract"])
    assert res.returncode == 0, res.stderr
    contract = json.loads(res.stdout)
    assert set(contract["routes"]) == set(GATE.REQUIRED_VISUAL_ROUTES)
    assert set(contract["viewports"]) == set(GATE.REQUIRED_VISUAL_VIEWPORTS)
    assert set(contract["data_dependent_routes"]) == set(GATE.DATA_DEPENDENT_VISUAL_ROUTES)

    source = CAPTURE_SCRIPT.read_text(encoding="utf-8")
    for route in GATE.REQUIRED_VISUAL_ROUTES - GATE.DATA_DEPENDENT_VISUAL_ROUTES:
        assert f'"{route}"' not in source, f"route literal duplicated in capture script: {route}"
    for width in GATE.REQUIRED_VISUAL_VIEWPORTS:
        assert str(width) not in source, f"viewport literal duplicated in capture script: {width}"


def test_stub_detail_endpoints_enforce_canonical_vs_operator_separation() -> None:
    import urllib.error
    import urllib.request

    cfg = StubConfig(
        canonical_intake_ids=["case-canon-sep"],
        operator_intake_ids=["case-op-sep"],
    )
    cookie_header = f"{SYNTH_SESSION_COOKIE}={SYNTH_SESSION_TOKEN}"
    with run_stub_server(cfg) as base_url:
        def _status(path: str) -> int:
            req = urllib.request.Request(f"{base_url}{path}", headers={"Cookie": cookie_header})
            try:
                with urllib.request.urlopen(req, timeout=5) as resp:
                    return resp.status
            except urllib.error.HTTPError as exc:
                return exc.code

        assert _status("/api/v1/intakes/case-canon-sep") == 404
        assert _status("/api/v1/canonical-intakes/case-canon-sep") == 200
        assert _status("/api/v1/intakes/case-op-sep") == 200
        assert _status("/api/v1/canonical-intakes/case-op-sep") == 404


def test_intake_case_helpers_preserve_source_and_block_dom_downgrade() -> None:
    script = f"""
import assert from "node:assert/strict";
import {{
  INTAKE_SOURCE_CANONICAL,
  INTAKE_SOURCE_OPERATOR,
  buildIntakeCaseEntry,
  parseDomIntakeLink,
  selectPrimaryIntakeCase,
  verifySlotFinalUrl,
}} from {json.dumps(CAPTURE_SCRIPT.as_uri())};

const origin = "http://127.0.0.1:4321";
const canon = buildIntakeCaseEntry("case-z", INTAKE_SOURCE_CANONICAL, origin, "api");
const op = buildIntakeCaseEntry("case-a", INTAKE_SOURCE_OPERATOR, origin, "api");
assert.equal(canon.route_path, "/intake/case-z?intakeKind=canonical");
assert.equal(canon.link, origin + "/intake/case-z?intakeKind=canonical");
assert.equal(op.route_path, "/intake/case-a");
assert.equal(op.link, origin + "/intake/case-a");
assert.equal(buildIntakeCaseEntry("new", INTAKE_SOURCE_CANONICAL, origin), null);
assert.equal(buildIntakeCaseEntry("a/b", INTAKE_SOURCE_OPERATOR, origin), null);
assert.equal(buildIntakeCaseEntry("case-x", "invalid", origin), null);

assert.equal(parseDomIntakeLink("/intake/case-z?intakeKind=canonical", origin).source, INTAKE_SOURCE_CANONICAL);
assert.equal(parseDomIntakeLink("/intake/case-z", origin).source, INTAKE_SOURCE_OPERATOR);
assert.equal(parseDomIntakeLink("/intake/case-z?intakeKind=bogus", origin), null);
assert.equal(parseDomIntakeLink("/intake/case-z?intakeKind=canonical&intakeKind=bogus", origin), null);
assert.equal(parseDomIntakeLink("https://evil.example/intake/case-z?intakeKind=canonical", origin), null);

const selected = selectPrimaryIntakeCase([op, canon]);
assert.equal(selected.selectedCase.source, INTAKE_SOURCE_CANONICAL);
assert.equal(selected.selectedCase.case_id, "case-z");
assert.deepEqual(selected.orderedCases.map((c) => c.case_id), ["case-z", "case-a"]);

verifySlotFinalUrl("/intake/case-z?intakeKind=canonical", origin, origin + "/intake/case-z?intakeKind=canonical");
verifySlotFinalUrl("/intake/case-a", origin, origin + "/intake/case-a");
assert.throws(() => verifySlotFinalUrl("/intake/case-z?intakeKind=canonical", origin, origin + "/intake/case-z"));
assert.throws(() => verifySlotFinalUrl("/intake/case-a", origin, origin + "/intake/case-a?intakeKind=canonical"));
assert.throws(() => verifySlotFinalUrl("/intake/case-a", origin, origin + "/intake/case-a?intakeKind=invalid"));
console.log("helpers-ok");
"""
    proc = subprocess.run(
        ["node", "--input-type=module", "-e", script],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert "helpers-ok" in proc.stdout


# ---------------------------------------------------------------------------
# Real-Chromium E2E tests (fail-closed if Chromium is absent; never skipped)
# ---------------------------------------------------------------------------


class _EveryCaseRan:
    """Fail a CI session in which a case of this file was collected but not passed.

    pytest exits 0 when cases are skipped or deselected, so a required check would
    stay green without having driven the browser. An empty file already exits 5.
    """

    PLUGIN_NAME = "visual-audit-capture-every-case-ran"

    def __init__(self) -> None:
        self.expected: set[str] = set()
        self.browser: set[str] = set()
        self.passed: set[str] = set()
        self.not_run: set[str] = set()

    def pytest_deselected(self, items: list[pytest.Item]) -> None:
        self.not_run.update(item.name for item in items if item.path == Path(__file__))

    def pytest_runtest_logreport(self, report: pytest.TestReport) -> None:
        path, _, name = report.nodeid.partition("::")
        if Path(path).name != Path(__file__).name:
            return
        if report.skipped:
            self.not_run.add(name)
        elif report.when == "call" and report.passed:
            self.passed.add(name.split("[", 1)[0])

    def problems(self) -> list[str]:
        found = [f"{name}: skipped or deselected" for name in sorted(self.not_run)]
        found += [f"{name}: no passing run" for name in sorted(self.expected - self.passed)]
        if not self.browser:
            found.append("no real-Chromium case was collected")
        return found

    def pytest_sessionfinish(self, session: pytest.Session) -> None:
        problems = self.problems()
        if problems:
            print("\n::error::visual audit capture cases did not all run: " + "; ".join(problems))
            session.exitstatus = session.exitstatus or pytest.ExitCode.TESTS_FAILED


def pytest_generate_tests(metafunc: pytest.Metafunc) -> None:
    """Record each case while pytest collects it, before any filter can drop it."""
    if os.environ.get("GITHUB_ACTIONS") != "true":
        return
    manager = metafunc.config.pluginmanager
    guard = manager.get_plugin(_EveryCaseRan.PLUGIN_NAME)
    if guard is None:
        guard = _EveryCaseRan()
        manager.register(guard, _EveryCaseRan.PLUGIN_NAME)
    guard.expected.add(metafunc.function.__name__)
    if "require_chromium" in metafunc.fixturenames:
        guard.browser.add(metafunc.function.__name__)


@pytest.fixture(scope="module")
def require_chromium() -> None:
    ok, message = PREREQ.check_chromium_prerequisites(ROOT)
    if not ok:
        pytest.fail(f"Chromium is required for visual audit capture tests (skip forbidden):\n{message}")


def _capture_against_stub(
    cfg: StubConfig,
    out_dir: Path,
    *,
    username: str = SYNTH_USERNAME,
    password: str = SYNTH_PASSWORD,
    timeout_ms: int | None = None,
) -> tuple[subprocess.CompletedProcess[str], Path]:
    cli_args = [
        "--expected-sha",
        CANDIDATE_SHA,
        "--output-dir",
        str(out_dir),
        "--environment",
        SYNTH_ENV_LABEL,
        "--settle-ms",
        "150",
    ]
    if timeout_ms is not None:
        cli_args.extend(["--timeout-ms", str(timeout_ms)])
    with run_stub_server(cfg) as base_url:
        proc = _run_node_capture(
            ["--base-url", base_url, *cli_args],
            env_override={
                "ODP_VISUAL_AUDIT_USERNAME": username,
                "ODP_VISUAL_AUDIT_PASSWORD": password,
            },
        )
    return proc, out_dir / "staging-business-visual-audit.json"


def test_chromium_clean_run_without_intake_case_and_read_only(
    require_chromium: None, tmp_path: Path
) -> None:
    cfg = StubConfig(include_intake_case=False)
    out_dir = tmp_path / "clean"
    proc, audit_path = _capture_against_stub(cfg, out_dir)

    assert proc.returncode == 0, proc.stderr
    assert audit_path.is_file()
    raw_text = audit_path.read_text(encoding="utf-8")
    audit = json.loads(raw_text)

    assert audit["environment"] == SYNTH_ENV_LABEL
    assert audit["expected_release_sha"] == CANDIDATE_SHA
    assert audit["read_only_enforced"] is True
    assert audit["blocked_write_requests"] == []
    assert audit["business_account"]["username"] == SYNTH_ACCOUNT_ID
    assert audit["business_account"]["roles"] == BUSINESS_ROLES
    assert audit["bootstrap_check"]["status"] == 200
    assert audit["release_identity"]["status"] == 200
    assert isinstance(audit["release_identity"]["duration_ms"], (int, float))
    assert audit["production_fixture_count"] == 0
    assert audit["fixture_scan"]["performed"] is True
    assert audit["discovered_intake_case"]["links"] == []
    assert audit["discovered_intake_case"]["cases"] == []
    assert audit["discovered_intake_case"]["selected_case_id"] is None
    assert audit["discovered_intake_case"]["selected_source"] is None
    assert audit["discovered_intake_case"]["selected_route_path"] is None
    assert len(audit["slots"]) == 18
    for slot in audit["slots"]:
        assert slot["console_errors"] == []
        assert slot["http_errors"] == []
        assert slot["has_horizontal_overflow"] is False
        assert slot["overflow_px"] == 0
        assert (out_dir / slot["file_name"]).is_file()
    _assert_no_non_read_writes(cfg)

    receipt_path = out_dir / "tier1-visual-approval-receipt.json"
    builder_proc = _run_builder_cli(audit_path, receipt_path)
    assert builder_proc.returncode == 0, builder_proc.stderr
    receipt_text = receipt_path.read_text(encoding="utf-8")
    receipt = json.loads(receipt_text)
    assert receipt["status"] == "automated_approved"
    assert receipt["na_routes"] == [
        {
            "route": "/intake/:intakeId",
            "reason": "raw audit discovered_intake_case.links is empty: 0 readable intake cases",
        }
    ]
    assert GATE.validate_remote_visual_approval(
        receipt_path, expected_release_sha=CANDIDATE_SHA, tier="tier1"
    ) == []
    assert GATE.validate_remote_visual_approval(
        receipt_path, expected_release_sha=CANDIDATE_SHA, tier="tier2"
    )
    _assert_no_secrets_leaked(proc.stdout, proc.stderr, raw_text, receipt_text)


def test_chromium_clean_run_with_readable_intake_case(
    require_chromium: None, tmp_path: Path
) -> None:
    cfg = StubConfig(
        include_intake_case=True,
        intake_case_id="case-synth-101",
        dom_bare_intake_href_id="case-synth-101",
    )
    out_dir = tmp_path / "with-intake"
    proc, audit_path = _capture_against_stub(cfg, out_dir)

    assert proc.returncode == 0, proc.stderr
    raw_text = audit_path.read_text(encoding="utf-8")
    audit = json.loads(raw_text)
    expected_route = "/intake/case-synth-101?intakeKind=canonical"
    assert audit["discovered_intake_case"]["links"] == [f"{audit['base_url']}{expected_route}"]
    assert audit["discovered_intake_case"]["selected_case_id"] == "case-synth-101"
    assert audit["discovered_intake_case"]["selected_source"] == "canonical"
    assert audit["discovered_intake_case"]["selected_route_path"] == expected_route
    assert len(audit["discovered_intake_case"]["cases"]) == 1
    assert audit["discovered_intake_case"]["cases"][0]["source"] == "canonical"
    assert audit["discovered_intake_case"]["cases"][0]["route_path"] == expected_route
    assert len(audit["slots"]) == 21
    intake_slots = [s for s in audit["slots"] if s["route_path"] == expected_route]
    assert sorted(s["width_px"] for s in intake_slots) == [390, 1024, 1440]
    for slot in intake_slots:
        assert slot["final_url"].endswith(expected_route)
        assert slot["console_errors"] == []
        assert slot["http_errors"] == []
    assert cfg.requests.count(("GET", "/api/v1/canonical-intakes/case-synth-101")) == 3
    assert ("GET", "/api/v1/intakes/case-synth-101") not in cfg.requests
    _assert_no_non_read_writes(cfg)

    receipt_path = out_dir / "tier1-visual-approval-receipt.json"
    builder_proc = _run_builder_cli(audit_path, receipt_path)
    assert builder_proc.returncode == 0, builder_proc.stderr
    receipt_text = receipt_path.read_text(encoding="utf-8")
    receipt = json.loads(receipt_text)
    assert receipt["status"] == "automated_approved"
    assert receipt["na_routes"] == []
    assert GATE.validate_remote_visual_approval(
        receipt_path, expected_release_sha=CANDIDATE_SHA, tier="tier1"
    ) == []
    _assert_no_secrets_leaked(proc.stdout, proc.stderr, raw_text, receipt_text)


def test_chromium_network_scoring_503_records_console_http_and_correlation_id(
    require_chromium: None, tmp_path: Path
) -> None:
    cfg = StubConfig(network_scoring_status=503, network_scoring_corr_id=SCORING_CORR_ID)
    out_dir = tmp_path / "scoring-503"
    proc, audit_path = _capture_against_stub(cfg, out_dir)

    assert proc.returncode == 0, proc.stderr
    raw_text = audit_path.read_text(encoding="utf-8")
    audit = json.loads(raw_text)
    network_slots = [
        s for s in audit["slots"] if "ws=network" in s["route_path"]
    ]
    assert len(network_slots) == 6
    for slot in network_slots:
        assert slot["console_errors"], f"missing console error for {slot['route_path']}@{slot['width_px']}"
        assert any(
            err["method"] == "GET"
            and err["path"] == "/api/v1/operator/network-scoring"
            and err["status"] == 503
            and err.get("correlation_id") == SCORING_CORR_ID
            for err in slot["http_errors"]
        ), f"missing expected 503 http error entry: {slot['http_errors']}"
    _assert_no_non_read_writes(cfg)

    receipt_path = out_dir / "tier1-visual-approval-receipt.json"
    builder_proc = _run_builder_cli(audit_path, receipt_path)
    assert builder_proc.returncode == 1, builder_proc.stderr
    receipt_text = receipt_path.read_text(encoding="utf-8")
    receipt = json.loads(receipt_text)
    assert receipt["status"] == "automated_rejected"
    assert receipt["automated_checks"]["console_errors"] >= 6
    assert receipt["automated_checks"]["http_errors"] == sum(
        len(slot["http_errors"]) for slot in audit["slots"]
    ) >= 6
    for slot in network_slots:
        assert any(
            d.startswith(f"{slot['route_path']} @{slot['width_px']} ") and "HTTP error" in d
            for d in receipt["defects"]
        )

    # Real captured evidence outvotes a hand-edited verdict and summary.
    receipt["status"] = "automated_approved"
    receipt["automated_checks"].update(console_errors=0, http_errors=0)
    edited_path = out_dir / "edited-receipt.json"
    edited_path.write_text(json.dumps(receipt), encoding="utf-8")
    errors = GATE.validate_remote_visual_approval(
        edited_path, expected_release_sha=CANDIDATE_SHA, tier="tier1"
    )
    assert any("automated_checks.http_errors is 0 but" in error for error in errors), errors
    assert any("automated_checks.console_errors is 0 but" in error for error in errors), errors

    # The same six failed responses without any console message still reject.
    for slot in audit["slots"]:
        slot["console_errors"] = []
    http_only_path = out_dir / "http-only-audit.json"
    http_only_path.write_text(json.dumps(audit), encoding="utf-8")
    http_only = _run_builder_cli(http_only_path, out_dir / "http-only-receipt.json")
    assert http_only.returncode == 1, http_only.stderr
    _assert_no_secrets_leaked(proc.stdout, proc.stderr, raw_text, receipt_text)


def test_chromium_release_identity_504_is_unobserved(
    require_chromium: None, tmp_path: Path
) -> None:
    cfg = StubConfig(release_identity_mode="504")
    out_dir = tmp_path / "ri-504"
    proc, audit_path = _capture_against_stub(cfg, out_dir)

    assert proc.returncode == 0, proc.stderr
    raw_text = audit_path.read_text(encoding="utf-8")
    audit = json.loads(raw_text)
    assert audit["release_identity"]["status"] == 504
    assert isinstance(audit["release_identity"]["duration_ms"], (int, float))
    assert audit["release_identity"]["correlation_id"] == RELEASE_504_CORR_ID
    assert audit["vdc"]["vdc_005_version_check"]["api_release_sha"] is None
    assert audit["vdc"]["vdc_005_version_check"]["web_release_sha"] is None
    _assert_no_non_read_writes(cfg)

    receipt_path = out_dir / "tier1-visual-approval-receipt.json"
    builder_proc = _run_builder_cli(audit_path, receipt_path)
    assert builder_proc.returncode == 1, builder_proc.stderr
    receipt_text = receipt_path.read_text(encoding="utf-8")
    receipt = json.loads(receipt_text)
    assert receipt["status"] == "automated_rejected"
    assert receipt["api_release_sha"] is None
    assert receipt["web_release_sha"] is None
    assert receipt["release_identity_observation"]["http_status"] == 504
    assert receipt["release_identity_observation"]["api_release_sha"] == "unobserved"
    assert receipt["release_identity_observation"]["web_release_sha"] == "unobserved"
    _assert_no_secrets_leaked(proc.stdout, proc.stderr, raw_text, receipt_text)


def test_chromium_release_identity_missing_web_sha_is_unobserved(
    require_chromium: None, tmp_path: Path
) -> None:
    cfg = StubConfig(release_identity_mode="missing_web_sha")
    out_dir = tmp_path / "ri-missing-web"
    proc, audit_path = _capture_against_stub(cfg, out_dir)

    assert proc.returncode == 0, proc.stderr
    raw_text = audit_path.read_text(encoding="utf-8")
    audit = json.loads(raw_text)
    assert audit["vdc"]["vdc_005_version_check"]["api_release_sha"] == CANDIDATE_SHA
    assert audit["vdc"]["vdc_005_version_check"]["web_release_sha"] is None
    _assert_no_non_read_writes(cfg)

    receipt_path = out_dir / "tier1-visual-approval-receipt.json"
    builder_proc = _run_builder_cli(audit_path, receipt_path)
    assert builder_proc.returncode == 1, builder_proc.stderr
    receipt_text = receipt_path.read_text(encoding="utf-8")
    receipt = json.loads(receipt_text)
    assert receipt["status"] == "automated_rejected"
    assert receipt["api_release_sha"] == CANDIDATE_SHA
    assert receipt["web_release_sha"] is None
    assert receipt["release_identity_observation"]["web_release_sha"] == "unobserved"
    _assert_no_secrets_leaked(proc.stdout, proc.stderr, raw_text, receipt_text)


def test_chromium_login_failure_refuses_audit_and_leaks_no_secrets(
    require_chromium: None, tmp_path: Path
) -> None:
    cfg = StubConfig(login_should_succeed=False)
    out_dir = tmp_path / "login-fail"
    proc, audit_path = _capture_against_stub(cfg, out_dir)

    assert proc.returncode == 3
    assert not audit_path.exists()
    assert not list(out_dir.glob("*.png")) if out_dir.exists() else True
    receipt_path = out_dir / "tier1-visual-approval-receipt.json"
    builder_proc = _run_builder_cli(audit_path, receipt_path)
    assert builder_proc.returncode == 2
    assert not receipt_path.exists()
    _assert_no_secrets_leaked(proc.stdout, proc.stderr)


def test_chromium_platform_admin_role_refuses_audit_and_skips_operator_routes(
    require_chromium: None, tmp_path: Path
) -> None:
    cfg = StubConfig(principal_roles=["operations_manager", "platform_admin"])
    out_dir = tmp_path / "admin-role"
    proc, audit_path = _capture_against_stub(cfg, out_dir)

    assert proc.returncode == 4
    assert not audit_path.exists()
    assert not list(out_dir.glob("*.png")) if out_dir.exists() else True
    assert ("GET", "/api/v1/auth/principal") in cfg.requests
    principal_idx = cfg.requests.index(("GET", "/api/v1/auth/principal"))
    assert cfg.requests[principal_idx + 1 :] == []
    receipt_path = out_dir / "tier1-visual-approval-receipt.json"
    builder_proc = _run_builder_cli(audit_path, receipt_path)
    assert builder_proc.returncode == 2
    assert not receipt_path.exists()
    _assert_no_secrets_leaked(proc.stdout, proc.stderr)


def test_chromium_fixture_marker_detected_and_rejected(
    require_chromium: None, tmp_path: Path
) -> None:
    cfg = StubConfig(include_fixture_marker=True)
    out_dir = tmp_path / "fixture-hit"
    proc, audit_path = _capture_against_stub(cfg, out_dir)

    assert proc.returncode == 0, proc.stderr
    raw_text = audit_path.read_text(encoding="utf-8")
    audit = json.loads(raw_text)
    assert audit["production_fixture_count"] >= 1
    assert audit["fixture_marker_hits"]
    assert any(h.get("value") == "fixture" for h in audit["fixture_marker_hits"])
    _assert_no_non_read_writes(cfg)

    receipt_path = out_dir / "tier1-visual-approval-receipt.json"
    builder_proc = _run_builder_cli(audit_path, receipt_path)
    assert builder_proc.returncode == 1, builder_proc.stderr
    receipt_text = receipt_path.read_text(encoding="utf-8")
    receipt = json.loads(receipt_text)
    assert receipt["status"] == "automated_rejected"
    assert receipt["production_fixture_count"] >= 1
    _assert_no_secrets_leaked(proc.stdout, proc.stderr, raw_text, receipt_text)


# ---------------------------------------------------------------------------
# Review regression tests ([1]-[5] and minor #2 from PR #2123 review)
# ---------------------------------------------------------------------------


def test_chromium_intake_discovery_via_api_without_anchor_links(
    require_chromium: None, tmp_path: Path
) -> None:
    rendered_html = _render_operator_html(
        "/operator?ws=network&tab=radar",
        fetch_network_scoring=False,
        include_intake_case=True,
        intake_case_id="case-op-201",
    )
    assert '<a href="/intake/' not in rendered_html
    assert 'data-testid="intake-row-open-case-op-201"' in rendered_html

    cfg = StubConfig(
        include_intake_case=True,
        intake_case_id="case-op-201",
        operator_intake_ids=["case-op-201"],
        canonical_intake_ids=[],
    )
    out_dir = tmp_path / "intake-api-discovery"
    proc, audit_path = _capture_against_stub(cfg, out_dir)

    assert proc.returncode == 0, proc.stderr
    raw_text = audit_path.read_text(encoding="utf-8")
    audit = json.loads(raw_text)
    assert len(audit["discovered_intake_case"]["links"]) == 1
    assert audit["discovered_intake_case"]["links"][0] == f"{audit['base_url']}/intake/case-op-201"
    assert audit["discovered_intake_case"]["selected_case_id"] == "case-op-201"
    assert audit["discovered_intake_case"]["selected_source"] == "operator"
    assert audit["discovered_intake_case"]["selected_route_path"] == "/intake/case-op-201"
    sources = {s["endpoint"]: s for s in audit["discovered_intake_case"]["sources"]}
    assert sources["/api/v1/intakes?page_size=25"]["source"] == "operator"
    assert sources["/api/v1/intakes?page_size=25"]["state"] == "ok"
    assert sources["/api/v1/intakes?page_size=25"]["item_count"] == 1
    assert sources["/api/v1/canonical-intakes?page_size=25"]["source"] == "canonical"
    assert sources["/api/v1/canonical-intakes?page_size=25"]["state"] == "ok"
    assert len(audit["slots"]) == 21
    intake_slots = [s for s in audit["slots"] if s["route_path"] == "/intake/case-op-201"]
    assert sorted(s["width_px"] for s in intake_slots) == [390, 1024, 1440]
    for slot in intake_slots:
        assert slot["final_url"].endswith("/intake/case-op-201")
        assert "intakeKind" not in slot["final_url"]
        assert slot["console_errors"] == []
        assert slot["http_errors"] == []
    assert cfg.requests.count(("GET", "/api/v1/intakes/case-op-201")) == 3
    assert ("GET", "/api/v1/canonical-intakes/case-op-201") not in cfg.requests
    _assert_no_non_read_writes(cfg)

    receipt_path = out_dir / "tier1-visual-approval-receipt.json"
    builder_proc = _run_builder_cli(audit_path, receipt_path)
    assert builder_proc.returncode == 0, builder_proc.stderr
    receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    assert receipt["status"] == "automated_approved"
    assert receipt["na_routes"] == []
    _assert_no_secrets_leaked(proc.stdout, proc.stderr, raw_text)


def test_chromium_canonical_only_intake_case_fetches_canonical_detail(
    require_chromium: None, tmp_path: Path
) -> None:
    case_id = "case-canon-301"
    expected_route = f"/intake/{case_id}?intakeKind=canonical"
    cfg = StubConfig(
        include_intake_case=True,
        intake_case_id=case_id,
        dom_bare_intake_href_id=case_id,
        canonical_intake_ids=[case_id],
        operator_intake_ids=[],
    )
    out_dir = tmp_path / "canonical-only"
    proc, audit_path = _capture_against_stub(cfg, out_dir)

    assert proc.returncode == 0, proc.stderr
    raw_text = audit_path.read_text(encoding="utf-8")
    audit = json.loads(raw_text)
    discovery = audit["discovered_intake_case"]
    assert discovery["links"] == [f"{audit['base_url']}{expected_route}"]
    assert discovery["selected_case_id"] == case_id
    assert discovery["selected_source"] == "canonical"
    assert discovery["selected_route_path"] == expected_route
    assert discovery["cases"] == [
        {
            "case_id": case_id,
            "source": "canonical",
            "route_path": expected_route,
            "link": f"{audit['base_url']}{expected_route}",
            "discovered_via": "api",
        }
    ]
    assert len(audit["slots"]) == 21
    intake_slots = [s for s in audit["slots"] if s["route_path"] == expected_route]
    assert sorted(s["width_px"] for s in intake_slots) == [390, 1024, 1440]
    for slot in intake_slots:
        assert slot["final_url"].endswith(expected_route)
        assert slot["console_errors"] == []
        assert slot["http_errors"] == []
    assert cfg.requests.count(("GET", f"/api/v1/canonical-intakes/{case_id}")) == 3
    assert ("GET", f"/api/v1/intakes/{case_id}") not in cfg.requests
    _assert_no_non_read_writes(cfg)

    receipt_path = out_dir / "tier1-visual-approval-receipt.json"
    builder_proc = _run_builder_cli(audit_path, receipt_path)
    assert builder_proc.returncode == 0, builder_proc.stderr
    receipt_text = receipt_path.read_text(encoding="utf-8")
    receipt = json.loads(receipt_text)
    assert receipt["status"] == "automated_approved"
    assert receipt["na_routes"] == []
    assert GATE.validate_remote_visual_approval(
        receipt_path, expected_release_sha=CANDIDATE_SHA, tier="tier1"
    ) == []
    _assert_no_secrets_leaked(proc.stdout, proc.stderr, raw_text, receipt_text)


@pytest.mark.parametrize(
    "operator_id,canonical_id",
    [
        ("case-a-op-401", "case-z-canon-402"),
        ("case-z-op-403", "case-a-canon-404"),
    ],
)
def test_chromium_both_canonical_and_operator_intake_cases_preserve_sources(
    require_chromium: None,
    tmp_path: Path,
    operator_id: str,
    canonical_id: str,
) -> None:
    expected_canon_route = f"/intake/{canonical_id}?intakeKind=canonical"
    expected_op_route = f"/intake/{operator_id}"
    cfg = StubConfig(
        include_intake_case=True,
        intake_case_id=canonical_id,
        dom_bare_intake_href_id=canonical_id,
        operator_intake_ids=[operator_id],
        canonical_intake_ids=[canonical_id],
    )
    out_dir = tmp_path / f"both-{operator_id}-{canonical_id}"
    proc, audit_path = _capture_against_stub(cfg, out_dir)

    assert proc.returncode == 0, proc.stderr
    raw_text = audit_path.read_text(encoding="utf-8")
    audit = json.loads(raw_text)
    discovery = audit["discovered_intake_case"]
    base_url = audit["base_url"]
    assert discovery["links"] == [
        f"{base_url}{expected_canon_route}",
        f"{base_url}{expected_op_route}",
    ]
    assert f"{base_url}/intake/{canonical_id}" not in discovery["links"]
    cases_by_id = {entry["case_id"]: entry for entry in discovery["cases"]}
    assert cases_by_id[canonical_id]["source"] == "canonical"
    assert cases_by_id[canonical_id]["route_path"] == expected_canon_route
    assert cases_by_id[operator_id]["source"] == "operator"
    assert cases_by_id[operator_id]["route_path"] == expected_op_route
    assert discovery["selected_case_id"] == canonical_id
    assert discovery["selected_source"] == "canonical"
    assert discovery["selected_route_path"] == expected_canon_route

    assert len(audit["slots"]) == 21
    intake_slots = [s for s in audit["slots"] if s["route_path"] == expected_canon_route]
    assert sorted(s["width_px"] for s in intake_slots) == [390, 1024, 1440]
    for slot in intake_slots:
        assert slot["final_url"].endswith(expected_canon_route)
        assert slot["console_errors"] == []
        assert slot["http_errors"] == []
    assert cfg.requests.count(("GET", f"/api/v1/canonical-intakes/{canonical_id}")) == 3
    assert ("GET", f"/api/v1/intakes/{canonical_id}") not in cfg.requests
    assert ("GET", f"/api/v1/intakes/{operator_id}") not in cfg.requests
    _assert_no_non_read_writes(cfg)

    receipt_path = out_dir / "tier1-visual-approval-receipt.json"
    builder_proc = _run_builder_cli(audit_path, receipt_path)
    assert builder_proc.returncode == 0, builder_proc.stderr
    receipt_text = receipt_path.read_text(encoding="utf-8")
    receipt = json.loads(receipt_text)
    assert receipt["status"] == "automated_approved"
    assert receipt["na_routes"] == []
    assert GATE.validate_remote_visual_approval(
        receipt_path, expected_release_sha=CANDIDATE_SHA, tier="tier1"
    ) == []
    _assert_no_secrets_leaked(proc.stdout, proc.stderr, raw_text, receipt_text)


@pytest.mark.parametrize(
    "cfg_kwargs,expected_endpoint",
    [
        ({"canonical_intakes_status": 503}, "/api/v1/canonical-intakes?page_size=25"),
        ({"operator_intakes_status": 500}, "/api/v1/intakes?page_size=25"),
    ],
)
def test_chromium_intake_list_failure_does_not_emit_empty_links(
    require_chromium: None,
    tmp_path: Path,
    cfg_kwargs: dict[str, Any],
    expected_endpoint: str,
) -> None:
    cfg = StubConfig(**cfg_kwargs)
    out_dir = tmp_path / "intake-list-fail"
    proc, audit_path = _capture_against_stub(cfg, out_dir)

    assert proc.returncode == 3
    assert expected_endpoint in proc.stderr
    assert not audit_path.exists()
    assert not list(out_dir.glob("*.png")) if out_dir.exists() else True
    _assert_no_secrets_leaked(proc.stdout, proc.stderr)


def test_chromium_canonical_intakes_feature_flag_disabled_falls_back_to_operator_list(
    require_chromium: None, tmp_path: Path
) -> None:
    cfg = StubConfig(
        canonical_intakes_status=403,
        canonical_intakes_detail="FEATURE_FLAG_DISABLED",
        operator_intake_ids=[],
    )
    out_dir = tmp_path / "intake-flag-disabled"
    proc, audit_path = _capture_against_stub(cfg, out_dir)

    assert proc.returncode == 0, proc.stderr
    audit = json.loads(audit_path.read_text(encoding="utf-8"))
    assert audit["discovered_intake_case"]["links"] == []
    sources = {s["endpoint"]: s for s in audit["discovered_intake_case"]["sources"]}
    assert sources["/api/v1/intakes?page_size=25"]["state"] == "ok"
    assert sources["/api/v1/canonical-intakes?page_size=25"]["state"] == "feature_flag_disabled"
    _assert_no_non_read_writes(cfg)


def test_chromium_session_expiry_redirect_to_login_fails_closed(
    require_chromium: None, tmp_path: Path
) -> None:
    cfg = StubConfig(expire_session_after_release_identity=True)
    out_dir = tmp_path / "session-expired"
    proc, audit_path = _capture_against_stub(cfg, out_dir)

    assert proc.returncode == 3
    assert "/login" in proc.stderr
    assert not audit_path.exists()
    assert not list(out_dir.glob("*.png")) if out_dir.exists() else True
    receipt_path = out_dir / "tier1-visual-approval-receipt.json"
    builder_proc = _run_builder_cli(audit_path, receipt_path)
    assert builder_proc.returncode == 2
    assert not receipt_path.exists()
    _assert_no_secrets_leaked(proc.stdout, proc.stderr)


def test_chromium_horizontal_overflow_preserved_with_viewport_png_width(
    require_chromium: None, tmp_path: Path
) -> None:
    cfg = StubConfig(overflow_ws="store", overflow_width_px=1600)
    out_dir = tmp_path / "overflow-store"
    proc, audit_path = _capture_against_stub(cfg, out_dir)

    assert proc.returncode == 0, proc.stderr
    raw_text = audit_path.read_text(encoding="utf-8")
    audit = json.loads(raw_text)
    assert len(audit["slots"]) == 18
    store_slots = [s for s in audit["slots"] if s["route_path"] == "/operator?ws=store"]
    assert len(store_slots) == 3
    for slot in store_slots:
        assert slot["has_horizontal_overflow"] is True
        assert slot["overflow_px"] > 0
        assert slot["png_width"] == slot["width_px"]
        with Image.open(out_dir / slot["file_name"]) as img:
            assert img.width == slot["width_px"]
    _assert_no_non_read_writes(cfg)

    receipt_path = out_dir / "tier1-visual-approval-receipt.json"
    builder_proc = _run_builder_cli(audit_path, receipt_path)
    assert builder_proc.returncode == 1, builder_proc.stderr
    receipt_text = receipt_path.read_text(encoding="utf-8")
    receipt = json.loads(receipt_text)
    assert receipt["status"] == "automated_rejected"
    assert receipt["automated_checks"]["horizontal_overflow_count"] == 3
    assert any(
        "/operator?ws=store" in d and "horizontal overflow" in d
        for d in receipt["defects"]
    )
    _assert_no_secrets_leaked(proc.stdout, proc.stderr, raw_text, receipt_text)


def test_chromium_blocks_write_request_on_post_login_landing_page(
    require_chromium: None, tmp_path: Path
) -> None:
    cfg = StubConfig(landing_write_path="/api/v1/business-write")
    out_dir = tmp_path / "landing-write"
    proc, audit_path = _capture_against_stub(cfg, out_dir)

    assert proc.returncode == 3
    assert "Read-only invariant violated" in proc.stderr
    assert "/api/v1/business-write" in proc.stderr
    _assert_no_non_read_writes(cfg)
    assert not audit_path.exists()
    assert not list(out_dir.glob("*.png")) if out_dir.exists() else True
    _assert_no_secrets_leaked(proc.stdout, proc.stderr)


def test_chromium_blocks_write_request_on_captured_route(
    require_chromium: None, tmp_path: Path
) -> None:
    cfg = StubConfig(
        route_write_ws="growth",
        route_write_path="/api/v1/business-write",
        route_write_method="PUT",
    )
    out_dir = tmp_path / "route-write"
    proc, audit_path = _capture_against_stub(cfg, out_dir)

    assert proc.returncode == 3
    assert "Read-only invariant violated" in proc.stderr
    assert "/api/v1/business-write" in proc.stderr
    _assert_no_non_read_writes(cfg)
    assert not audit_path.exists()
    assert not list(out_dir.glob("*.png")) if out_dir.exists() else True
    _assert_no_secrets_leaked(proc.stdout, proc.stderr)


def test_chromium_navigation_timeout_fails_explicitly_without_stale_page(
    require_chromium: None, tmp_path: Path
) -> None:
    cfg = StubConfig(delay_ws="store", delay_seconds=5.0)
    out_dir = tmp_path / "nav-timeout"
    proc, audit_path = _capture_against_stub(cfg, out_dir, timeout_ms=1500)

    assert proc.returncode == 3
    assert "/operator?ws=store" in proc.stderr
    assert "Navigation failed" in proc.stderr or "Timeout" in proc.stderr
    assert "Execution context was destroyed" not in proc.stderr
    assert not audit_path.exists()
    assert not list(out_dir.glob("*.png")) if out_dir.exists() else True
    _assert_no_secrets_leaked(proc.stdout, proc.stderr)


def test_chromium_release_identity_json_body_scrubs_secrets(
    require_chromium: None, tmp_path: Path
) -> None:
    cfg = StubConfig(
        release_identity_extra_fields={
            "debug_echo": f"user={SYNTH_USERNAME} pass={SYNTH_PASSWORD}",
        }
    )
    out_dir = tmp_path / "ri-scrub"
    proc, audit_path = _capture_against_stub(cfg, out_dir)

    assert proc.returncode == 0, proc.stderr
    raw_text = audit_path.read_text(encoding="utf-8")
    audit = json.loads(raw_text)
    assert audit["release_identity"]["body"]["debug_echo"] == "user=[REDACTED] pass=[REDACTED]"
    _assert_no_non_read_writes(cfg)

    receipt_path = out_dir / "tier1-visual-approval-receipt.json"
    builder_proc = _run_builder_cli(audit_path, receipt_path)
    assert builder_proc.returncode == 0, builder_proc.stderr
    receipt_text = receipt_path.read_text(encoding="utf-8")
    _assert_no_secrets_leaked(proc.stdout, proc.stderr, raw_text, receipt_text)


def test_chromium_preserve_symlinks_main_symlink_captures_and_builds_receipt(
    require_chromium: None, tmp_path: Path
) -> None:
    link = tmp_path / "audit-link.mjs"
    link.symlink_to(CAPTURE_SCRIPT)
    cfg = StubConfig(include_intake_case=False)
    out_dir = tmp_path / "preserve-symlink-capture"
    cli_args = [
        "--expected-sha",
        CANDIDATE_SHA,
        "--output-dir",
        str(out_dir),
        "--environment",
        SYNTH_ENV_LABEL,
        "--settle-ms",
        "150",
    ]
    with run_stub_server(cfg) as base_url:
        proc = _run_node_capture(
            ["--base-url", base_url, *cli_args],
            script=Path(link.name),
            node_args=("--preserve-symlinks-main",),
            cwd=tmp_path,
            env_override={
                "ODP_VISUAL_AUDIT_USERNAME": SYNTH_USERNAME,
                "ODP_VISUAL_AUDIT_PASSWORD": SYNTH_PASSWORD,
            },
        )
    assert proc.returncode == 0, proc.stderr
    audit_path = out_dir / "staging-business-visual-audit.json"
    assert audit_path.is_file()
    raw_text = audit_path.read_text(encoding="utf-8")
    audit = json.loads(raw_text)
    assert len(audit["slots"]) == 18
    _assert_no_non_read_writes(cfg)

    receipt_path = out_dir / "tier1-visual-approval-receipt.json"
    builder_proc = _run_builder_cli(audit_path, receipt_path)
    assert builder_proc.returncode == 0, builder_proc.stderr
    receipt_text = receipt_path.read_text(encoding="utf-8")
    _assert_no_secrets_leaked(proc.stdout, proc.stderr, raw_text, receipt_text)
