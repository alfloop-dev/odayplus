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


def _run_launch(
    command: list[str], cwd: Path, *, stdin: str = "", timeout: float = 12
) -> subprocess.CompletedProcess[str]:
    """Run ``node <command>`` with synthetic credentials, which no launch may print."""
    result = subprocess.run(
        ["node", *command],
        input=stdin,
        cwd=cwd,
        env=os.environ
        | {
            "ODP_VISUAL_AUDIT_USERNAME": SYNTH_USERNAME,
            "ODP_VISUAL_AUDIT_PASSWORD": SYNTH_PASSWORD,
        },
        capture_output=True,
        text=True,
        check=False,
        timeout=timeout,
    )
    _assert_no_secrets_leaked(result.stdout, result.stderr)
    return result


@functools.lru_cache(maxsize=1)
def _direct_contract_output() -> str:
    """Contract text of a plain direct launch, checked against the gate; other launches match it."""
    direct = _run_node_capture(["--print-contract"])
    assert direct.returncode == 0, direct.stderr
    assert direct.stderr == ""
    assert json.loads(direct.stdout) == {
        "routes": sorted(GATE.REQUIRED_VISUAL_ROUTES),
        "base_routes": sorted(GATE.REQUIRED_VISUAL_ROUTES - GATE.DATA_DEPENDENT_VISUAL_ROUTES),
        "viewports": sorted(GATE.REQUIRED_VISUAL_VIEWPORTS),
        "data_dependent_routes": sorted(GATE.DATA_DEPENDENT_VISUAL_ROUTES),
    }
    return direct.stdout


@functools.lru_cache(maxsize=8)
def _node_accepts(option: str) -> bool:
    return subprocess.run(["node", option, "--version"], capture_output=True, check=False).returncode == 0


@functools.lru_cache(maxsize=1)
def _node_has_import_meta_main() -> bool:
    program = "console.log(typeof import.meta.main)"
    command = ["node", "--input-type=module", "-e", program]
    return subprocess.run(command, capture_output=True, text=True, check=True).stdout == "boolean\n"


@dataclass
class LaunchFiles:
    """A start directory with links to the script, programs that import it, and preloads.

    Its parent has the same names with the opposite meaning, so a name resolved in the wrong
    directory gives the wrong answer.
    """

    directory: Path
    names: dict[str, str]

    def expand(self, command: str) -> list[str]:
        """Split on spaces first: ``{empty}`` stays an argument of its own."""
        parts: list[str] = []
        for part in filter(None, command.split(" ")):
            if part == "PERMISSION":
                flag = "--permission" if _node_accepts("--permission") else "--experimental-permission"
                parts += ["--no-warnings", flag]
                parts += [f"--allow-fs-read={d}/*" for d in (self.directory, CAPTURE_SCRIPT.parent)]
            else:
                parts.append(part.format(**self.names))
        return parts


def _launch_files(tmp_path: Path, name: str = "start") -> LaunchFiles:
    directory = tmp_path / name
    directory.mkdir()
    for link_name in ("link.mjs", "-audit.mjs", "-", "a #?b.mjs", "noext.js", "other/splice.mjs", "pkg/index.js"):
        (directory / link_name).parent.mkdir(exist_ok=True)
        (directory / link_name).symlink_to(CAPTURE_SCRIPT)
    (directory / "e2e").symlink_to(CAPTURE_SCRIPT.parent, target_is_directory=True)
    for other in ("link.mjs", "load-late.mjs", "leave-and-load.mjs", "leave-and-load-late.mjs"):
        (tmp_path / other).write_text('console.log("other-file");\n', encoding="utf-8")
    for caller in ("caller.mjs", "assign.mjs", "vm-first.mjs", "same.mjs"):
        (tmp_path / caller).symlink_to(CAPTURE_SCRIPT)

    link = directory / "link.mjs"
    link_js = json.dumps(str(link))
    load = f"import({json.dumps(link.as_uri())})"
    leave = f"process.chdir({json.dumps(str(tmp_path))});\n"
    resumed = 'console.log("caller-resumed");\n'
    interval = "setInterval(() => {}, 1000);\n"
    # Printed only if the process lives that long, so a CLI that waited for it cannot pass.
    timeout = 'setTimeout(() => console.log("timer-fired"), 1900);\n'
    vm_load = (
        f"vm.runInThisContext({json.dumps(f'import({json.dumps(CAPTURE_SCRIPT.as_uri())})')}, "
        "{ importModuleDynamically: vm.constants.USE_MAIN_CONTEXT_DEFAULT_LOADER })"
    )
    load_argument = (
        'const { href } = (await import("node:url")).pathToFileURL(process.argv[2]);\n'
        "{change}await import(href);\n" + resumed
    )
    files = {
        # Programs that import the script, some after making themselves look like a CLI start.
        "plain.mjs": resumed,
        "caller.mjs": f"await {load};\n{resumed}",
        "static.mjs": f"import {json.dumps(link.as_uri())};\n{resumed}",
        "same.mjs": (
            'import { pathToFileURL } from "node:url";\n'
            f"process.argv[1] = {json.dumps(str(tmp_path / 'same.mjs'))};\n"
            "await import(pathToFileURL(process.argv[1]));\n" + resumed
        ),
        "splice.mjs": load_argument.replace("{change}", "process.argv.splice(1, 1);\n"),
        "splice.cjs": (
            'process.argv.splice(1, 1);\nimport(require("node:url").pathToFileURL(process.argv[1]).href)'
            '.then(() => console.log("caller-resumed"));\n'
        ),
        "chdir-splice.mjs": load_argument.replace(
            "{change}", 'process.argv.splice(1, 1);\nprocess.chdir("/");\n'
        ),
        "clear.mjs": load_argument.replace(
            "{change}", 'process.argv.splice(1, 1);\nprocess.execArgv = [];\nprocess.title = "x";\n'
        ),
        "grow-exec.mjs": load_argument.replace("{change}", 'process.execArgv.push("--dummy");\n'),
        "assign.mjs": f"process.argv[1] = {link_js};\nawait {load};\n{resumed}",
        "vm-first.mjs": f'import vm from "node:vm";\nawait {vm_load};\n{resumed}',
        "vm-argv.mjs": f'import vm from "node:vm";\nprocess.argv[1] = {link_js};\nawait {vm_load};\n{resumed}',
        "vm-again.mjs": f'import vm from "node:vm";\nawait {load};\nawait {vm_load};\n{resumed}',
        "vm-caller.cjs": (
            f'const vm = require("node:vm");\n{vm_load}.then(() => console.log("caller-resumed"));\n'
        ),
        # `--import` preloads.
        "load.mjs": f"await {load};\n",
        "load-late.mjs": f"{load};\n",
        "load-and-tick.mjs": f"await {load};\n{interval}",
        "vm-load.mjs": f'import vm from "node:vm";\nawait {vm_load};\n',
        "leave-and-load.mjs": f"{leave}await {load};\n",
        "leave-and-load-late.mjs": f"{leave}{load};\n",
        "tick-and-leave.mjs": f"{interval}{leave}",
        "timeout-and-leave.mjs": f"{timeout}{leave}",
        "set-argv-and-leave.mjs": f'process.argv[1] = "/nonexistent.mjs";\n{leave}',
        "clear-push-leave-and-load.mjs": (
            f'process.execArgv = [];\nprocess.argv.push("--environment", "local-review");\n{leave}await {load};\n'
        ),
        "delay.mjs": (
            "await new Promise((resolve) => setTimeout(resolve, 1800));\n"
            'process.argv.push("--print-contract");\n'
        ),
        # `--require` preloads, which run before Node resolves the entry.
        "loaded.cjs": "",
        "resumed.cjs": resumed,
        "look-up.cjs": "".join(
            f"require.resolve({json.dumps(str(place / shared))});\n"
            for place in (tmp_path, directory)
            for shared in ("link.mjs", "caller.mjs", "vm-first.mjs")
        ),
        "clear-exec.cjs": "process.execArgv = [];\n",
        "load.cjs": f"{load};\n",
        "tick.cjs": f"{load};\n{interval}",
        "timeout.cjs": f"{load};\n{timeout}",
    }
    for file_name, content in files.items():
        (directory / file_name).write_text(content, encoding="utf-8")
    names = {
        "empty": "",
        "dir": str(directory),
        "dir_name": name,
        "script": str(CAPTURE_SCRIPT),
        "script_url": CAPTURE_SCRIPT.as_uri(),
        "link": str(link),
        "link_url": link.as_uri(),
        "special_name": "a #?b.mjs",
        "special_url": (directory / "a #?b.mjs").as_uri(),
        "same_name": str(directory / "other/splice.mjs"),
    }
    return LaunchFiles(directory, names)


def _assert_starts_cli(files: LaunchFiles, command: str) -> None:
    """Missing arguments exit 2 with one safe diagnostic; the contract is printed exactly once."""
    launch = files.expand(command)
    # Every launch is bounded, including fire-and-forget imports and busy preloads.
    missing = _run_launch(launch, files.directory)
    assert missing.returncode == 2, missing.stderr
    assert missing.stdout == ""
    assert missing.stderr.startswith("capture_visual_audit: --base-url is required")
    assert missing.stderr.count("capture_visual_audit:") == 1

    if "PERMISSION" in command:  # The gate is a child process, which this model refuses.
        return
    printed = _run_launch([*launch, "--print-contract"], files.directory)
    assert printed.returncode == 0, printed.stderr
    assert printed.stderr == ""
    assert printed.stdout == _direct_contract_output()


@pytest.mark.parametrize("entry", ["{script}", "{link}", "./link.mjs"], ids=["direct", "link", "relative"])
@pytest.mark.parametrize(
    "options",
    [
        "",
        "--",
        "--preserve-symlinks",
        "--preserve-symlinks-main",
        "--no-async-stack-traces",
        # An option value is empty; an option takes no value.
        "--title {empty}",
        "--require=./loaded.cjs --title {empty}",
        "--require=./look-up.cjs --expose-gc",
        # A preload imports the script, changes the directory or keeps the event loop busy.
        "--import={link_url}",
        "--import=./load.mjs",
        "--preserve-symlinks-main --import=./load.mjs",
        "--import=./load-late.mjs",
        "--import=./load-and-tick.mjs",
        "--no-warnings --import=./vm-load.mjs",
        "--import=./leave-and-load.mjs",
        "--import=./leave-and-load-late.mjs",
        "--import=./tick-and-leave.mjs",
        "--import=./timeout-and-leave.mjs",
        "--require=./load.cjs",
        "--require=./tick.cjs",
        "--require=./timeout.cjs",
    ],
)
def test_direct_and_link_launches_start_cli(tmp_path: Path, options: str, entry: str) -> None:
    _assert_starts_cli(_launch_files(tmp_path), f"{options} {entry}")


@pytest.mark.parametrize(
    "command",
    [
        "./-",
        "./-audit.mjs",
        "-- -audit.mjs",
        "--preserve-symlinks-main -- -audit.mjs",
        "../{dir_name}/link.mjs",
        "e2e/capture_visual_audit.mjs",
        "--preserve-symlinks-main e2e/capture_visual_audit.mjs",
        "--import={special_url} {special_name}",
        # Node finds these by extension and directory lookup.
        "noext",
        "pkg",
        # A preload clears execArgv, appends args, changes cwd, and imports the script.
        "--import=./clear-push-leave-and-load.mjs {script}",
    ],
)
@pytest.mark.parametrize("directory", ["start", "node_modules"])
def test_other_entry_forms_start_cli(tmp_path: Path, directory: str, command: str) -> None:
    _assert_starts_cli(_launch_files(tmp_path, directory), command)


def _probe_runtime_observables(
    tmp_path: Path,
    directory: str,
    preload_args: list[str],
    entry: str,
    *,
    is_static_import: bool = False,
) -> dict[str, Any]:
    """Run a minimal probe recording only official Node runtime observables."""
    probe = tmp_path / "obs_probe.mjs"
    probe.write_text(
        'import module from "node:module";\n'
        'import process from "node:process";\n'
        "const req = module.createRequire(import.meta.url);\n"
        "const stack = (new Error().stack || '').split('\\n').slice(1).map((l) => l.trim());\n"
        "console.log(JSON.stringify({\n"
        "  main: import.meta.main ?? null,\n"
        "  argv: process.argv,\n"
        "  execArgv: process.execArgv,\n"
        "  cwd: process.cwd(),\n"
        "  reqMain: req.main ? req.main.filename : null,\n"
        "  stack: stack.filter((l) => !l.includes('obs_probe.mjs')),\n"
        "}));\n",
        encoding="utf-8",
    )
    start_dir = tmp_path / directory
    if is_static_import:
        importer = start_dir / "obs_static.mjs"
        importer.write_text(f"import {json.dumps(probe.as_uri())};\n", encoding="utf-8")
        target = "./obs_static.mjs"
    else:
        target = entry
        if entry == "./obs_link.mjs":
            obs_link = start_dir / "obs_link.mjs"
            if not obs_link.exists():
                obs_link.symlink_to(probe)
    result = _run_launch([*preload_args, target], start_dir)
    assert result.returncode == 0, result.stderr
    assert result.stderr == ""
    return json.loads(result.stdout.strip())


@pytest.mark.parametrize("directory", ["start", "node_modules"])
@pytest.mark.parametrize(
    "command",
    [
        "--import=./set-argv-and-leave.mjs {script}",
        "--import=./set-argv-and-leave.mjs {link}",
        "--import=./set-argv-and-leave.mjs ./link.mjs",
        "--require=./look-up.cjs --import=./set-argv-and-leave.mjs {link}",
        "--require=./look-up.cjs --import=./set-argv-and-leave.mjs ./link.mjs",
    ],
)
def test_mutated_argv_preload_entry_contract(tmp_path: Path, directory: str, command: str) -> None:
    files = _launch_files(tmp_path, directory)
    if _node_has_import_meta_main():
        _assert_starts_cli(files, command)
        return
    # On Node < 22.18 (`import.meta.main` absent), mutating argv[1] before entry evaluation
    # leaves identical official runtime observables for a direct link launch and a static import.
    # Verify the pure static import still resumes cleanly and record the exact observable equality.
    for args in ((), ("--print-contract",)):
        static_res = _run_launch(
            [*files.expand("--import=./set-argv-and-leave.mjs ./static.mjs"), *args],
            files.directory,
        )
        assert static_res.returncode == 0, static_res.stderr
        assert static_res.stdout == "caller-resumed\n"
        assert static_res.stderr == ""
    preload_flags = files.expand(command)[:-1]
    pos_obs = _probe_runtime_observables(tmp_path, directory, preload_flags, "./obs_link.mjs")
    neg_obs = _probe_runtime_observables(
        tmp_path, directory, preload_flags, "./obs_link.mjs", is_static_import=True
    )
    assert pos_obs == neg_obs


def test_runbook_entry_with_mutated_argv_preload(tmp_path: Path) -> None:
    """Repo-root runbook invocation with an --import preload that overwrites process.argv[1]."""
    preload = tmp_path / "set-argv.mjs"
    preload.write_text('process.argv[1] = "/nonexistent.mjs";\n', encoding="utf-8")
    rel_script = str(CAPTURE_SCRIPT.relative_to(ROOT))
    if not _node_has_import_meta_main():
        probe = tmp_path / "runbook_probe.mjs"
        probe.write_text(
            'import process from "node:process";\n'
            "console.log(JSON.stringify({ main: import.meta.main ?? null, argv1: process.argv[1] }));\n",
            encoding="utf-8",
        )
        importer = tmp_path / "runbook_static.mjs"
        importer.write_text(f"import {json.dumps(probe.as_uri())};\n", encoding="utf-8")
        p_pos = _run_launch([f"--import={preload}", str(probe)], ROOT)
        p_neg = _run_launch([f"--import={preload}", str(importer)], ROOT)
        assert json.loads(p_pos.stdout) == json.loads(p_neg.stdout)
        return
    missing = _run_launch([f"--import={preload}", rel_script], ROOT)
    assert missing.returncode == 2, missing.stderr
    assert missing.stdout == ""
    assert missing.stderr.startswith("capture_visual_audit: --base-url is required")
    assert missing.stderr.count("capture_visual_audit:") == 1
    printed = _run_launch([f"--import={preload}", rel_script, "--print-contract"], ROOT)
    assert printed.returncode == 0, printed.stderr
    assert printed.stderr == ""
    assert printed.stdout == _direct_contract_output()


@pytest.mark.parametrize("kind", ["esm-unawaited", "cjs-require-unawaited"])
def test_unawaited_preload_observable_equivalence(tmp_path: Path, kind: str) -> None:
    """Fire-and-forget preload imports share identical official observables with an assign importer."""
    d = tmp_path / "start"
    d.mkdir()
    probe = tmp_path / "unawaited_probe.mjs"
    probe.write_text(
        'import module from "node:module";\n'
        'import process from "node:process";\n'
        "const req = module.createRequire(import.meta.url);\n"
        "const stack = (new Error().stack || '').split('\\n').slice(1).map((l) => l.trim());\n"
        # Wait one short turn so obs_assign.mjs's synchronous argv[1] rewrite has executed
        # before snapshotting on Node 20 (where the unawaited import can evaluate first).
        "setTimeout(() => console.log(JSON.stringify({\n"
        "  main: import.meta.main ?? null,\n"
        "  argv: process.argv,\n"
        "  execArgv: process.execArgv,\n"
        "  cwd: process.cwd(),\n"
        "  reqMain: req.main ? req.main.filename : null,\n"
        "  stack: stack.filter((l) => !l.includes('unawaited_probe.mjs')),\n"
        "})), 50);\n",
        encoding="utf-8",
    )
    obs_link = d / "obs_link.mjs"
    obs_link.symlink_to(probe)
    (d / "obs_assign.mjs").write_text(f"process.argv[1] = {json.dumps(str(obs_link))};\n", encoding="utf-8")
    if kind == "esm-unawaited":
        (d / "preload.mjs").write_text(f"import({json.dumps(obs_link.as_uri())});\n", encoding="utf-8")
        preload_args = ["--import=./preload.mjs"]
    else:
        (d / "preload.cjs").write_text(f"import({json.dumps(obs_link.as_uri())});\n", encoding="utf-8")
        preload_args = ["--require=./preload.cjs"]
    p_pos = _run_launch([*preload_args, "./obs_link.mjs"], d)
    p_neg = _run_launch([*preload_args, "./obs_assign.mjs"], d)
    assert p_pos.returncode == 0 and p_neg.returncode == 0
    assert json.loads(p_pos.stdout) == json.loads(p_neg.stdout)

    # Confirm our real capture script still lets the unawaited-preload importer resume cleanly.
    files = _launch_files(tmp_path, "resume")
    flag = "--import=./load-late.mjs" if kind == "esm-unawaited" else "--require=./load.cjs"
    for args in ((), ("--print-contract",)):
        res = _run_launch([*files.expand(f"{flag} ./assign.mjs"), *args], files.directory)
        assert res.returncode == 0, res.stderr
        assert res.stdout == "caller-resumed\n"
        assert res.stderr == ""


@pytest.mark.parametrize("entry", ["{script}", "{link}", "./link.mjs"], ids=["direct", "link", "relative"])
@pytest.mark.parametrize(
    "options",
    [
        "--title ./plain.mjs",
        "PERMISSION --require=./loaded.cjs",
        "--require ./clear-exec.cjs",
        "--require ./clear-exec.cjs --title ./plain.mjs",
    ],
)
def test_launches_without_a_readable_command_line_start_cli(
    tmp_path: Path, options: str, entry: str
) -> None:
    """A title overwrites the command line, and the other options hide it or what Node read of it."""
    _assert_starts_cli(_launch_files(tmp_path), f"{options} {entry}")


@pytest.mark.parametrize("argument", ["-", "-e"])
@pytest.mark.parametrize("entry", ["{script}", "./link.mjs"], ids=["direct", "relative"])
def test_launch_like_script_arguments_are_cli_arguments(
    tmp_path: Path, entry: str, argument: str
) -> None:
    files = _launch_files(tmp_path)
    result = _run_launch([*files.expand(entry), argument], files.directory)
    assert result.returncode == 2, result.stderr
    assert result.stdout == ""
    assert f"Unknown argument: {argument}" in result.stderr


@pytest.mark.parametrize("entry", ["{script}", "{link}", "./link.mjs"], ids=["direct", "link", "relative"])
@pytest.mark.parametrize(
    ("order", "preloads"),
    [
        ("after", ""),
        ("after", "--require=./loaded.cjs"),
        ("after", "--import=./tick-and-leave.mjs"),
        ("before", "--import=./load.mjs"),
        ("after", "--import=./load.mjs"),
        ("before", "--no-warnings --import=./vm-load.mjs"),
        ("after", "--no-warnings --import=./vm-load.mjs"),
        ("after", "--import={link_url}"),
    ],
)
def test_cli_waits_for_an_unfinished_preload(
    tmp_path: Path, order: str, preloads: str, entry: str
) -> None:
    """``delay.mjs`` adds --print-contract after 1800ms; the contract is then printed once."""
    files = _launch_files(tmp_path)
    delay = "--import={dir}/delay.mjs"
    combo = f"{preloads} {delay} {entry}" if order == "before" else f"{delay} {preloads} {entry}"
    launch = files.expand(combo)
    printed = _run_launch(launch, files.directory, timeout=12)
    assert printed.returncode == 0, printed.stderr
    assert printed.stderr == ""
    assert printed.stdout == _direct_contract_output()


@pytest.mark.parametrize("entry", ["{script}", "{link}", "./link.mjs"], ids=["direct", "link", "relative"])
def test_import_self_before_delay_waits_when_import_meta_main_exists(
    tmp_path: Path, entry: str
) -> None:
    """On Node >= 22.18, ``import.meta.main === false`` separates ``--import=<self>`` from entry."""
    files = _launch_files(tmp_path)
    if _node_has_import_meta_main():
        launch = files.expand(f"--import={{link_url}} --import={{dir}}/delay.mjs {entry}")
        printed = _run_launch(launch, files.directory, timeout=12)
        assert printed.returncode == 0, printed.stderr
        assert printed.stderr == ""
        assert printed.stdout == _direct_contract_output()
        return
    # On Node < 22.18 (`import.meta.main` absent), both direct entry and `--import=<self>` enter
    # inside `asyncRunEntryPointWithESMLoader` with no distinct preload function frame.
    probe = tmp_path / "self_probe.mjs"
    probe.write_text(
        "const fns = (new Error().stack || '').split('\\n').slice(1)"
        ".map((l) => l.trim().split(':')[0]);\n"
        "console.log(JSON.stringify({ main: import.meta.main ?? null, hasRunMain: "
        "fns.some((f) => f.includes('asyncRunEntryPointWithESMLoader')) }));\n",
        encoding="utf-8",
    )
    link = files.directory / "self_link.mjs"
    link.symlink_to(probe)
    p_direct = _run_launch([str(link)], files.directory)
    p_preload = _run_launch([f"--import={link.as_uri()}", str(link)], files.directory)
    assert json.loads(p_direct.stdout) == json.loads(p_preload.stdout)


@pytest.mark.parametrize("entry", ["{script}", "{link}", "./link.mjs"], ids=["direct", "link", "relative"])
def test_vm_first_preload_runs_caller_then_cli_once(tmp_path: Path, entry: str) -> None:
    """``vm-first.mjs`` resumes and prints its marker before the real CLI entry runs once."""
    files = _launch_files(tmp_path)
    launch = files.expand(f"--no-warnings --import=./vm-first.mjs {entry}")
    missing = _run_launch(launch, files.directory, timeout=12)
    assert missing.returncode == 2, missing.stderr
    assert missing.stdout == "caller-resumed\n"
    assert missing.stderr.startswith("capture_visual_audit: --base-url is required")
    assert missing.stderr.count("capture_visual_audit:") == 1

    printed = _run_launch([*launch, "--print-contract"], files.directory, timeout=12)
    assert printed.returncode == 0, printed.stderr
    assert printed.stderr == ""
    assert printed.stdout == "caller-resumed\n" + _direct_contract_output()


@pytest.mark.parametrize("args", [(), ("--print-contract",)], ids=["bare", "print-contract"])
@pytest.mark.parametrize("directory", ["start", "node_modules"])
@pytest.mark.parametrize(
    "command",
    [
        "./caller.mjs",
        "./static.mjs {script}",
        "./same.mjs",
        "--preserve-symlinks ./caller.mjs",
        "--preserve-symlinks-main ./caller.mjs",
        "--no-async-stack-traces ./caller.mjs",
        "PERMISSION --require=./loaded.cjs ./assign.mjs",
        # The program changes argv, execArgv or its directory to look like a CLI start.
        "splice.mjs {link}",
        "splice.mjs {script}",
        "splice.mjs {same_name}",
        "splice.cjs {link}",
        "chdir-splice.mjs {link}",
        "grow-exec.mjs {link}",
        "--no-warnings clear.mjs {link}",
        "--require=./loaded.cjs --expose-gc clear.mjs {link}",
        "./assign.mjs ./link.mjs",
        # The link is an option value, or an argument after an option that takes no value.
        "--title ./link.mjs ./assign.mjs",
        "--title {empty} ./assign.mjs ./link.mjs",
        "--require ./clear-exec.cjs --title ./link.mjs ./assign.mjs",
        "--require=./loaded.cjs --expose-gc ./assign.mjs --environment ./link.mjs",
        # A preload imports the script or changes what it sees, but something else is the entry.
        "--import={link_url} ./plain.mjs {link}",
        "--import=./load-late.mjs ./assign.mjs {link}",
        "--require=./load.cjs ./caller.mjs {link}",
        "--import=./set-argv-and-leave.mjs ./caller.mjs",
        "--require=./look-up.cjs --import=./set-argv-and-leave.mjs ./caller.mjs",
        "--require ./clear-exec.cjs --import=./set-argv-and-leave.mjs ./assign.mjs {link}",
        # A VM import has no parent module, so it sets import.meta.main like an entry.
        "--no-warnings ./vm-first.mjs",
        "--no-async-stack-traces --no-warnings ./vm-first.mjs",
        "--no-warnings ./vm-argv.mjs",
        "--no-warnings --title x ./vm-argv.mjs",
        "--no-async-stack-traces --no-warnings --title x ./vm-argv.mjs",
        "--no-warnings ./vm-again.mjs",
        "--no-warnings ./vm-caller.cjs",
        "--no-warnings ./vm-caller.cjs {link}",
        "--no-warnings --import=./vm-load.mjs ./resumed.cjs",
        "--no-async-stack-traces --no-warnings --import=./vm-load.mjs ./resumed.cjs",
        "--no-warnings --import=./load.mjs --import=./vm-load.mjs ./resumed.cjs",
        "--no-warnings --import=./vm-load.mjs ./plain.mjs",
        "--no-warnings --require=./look-up.cjs --import=./set-argv-and-leave.mjs ./vm-first.mjs",
        "PERMISSION --require=./clear-exec.cjs ./vm-first.mjs",
        "--no-warnings --title ./link.mjs ./vm-first.mjs",
        # The program comes from stdin.
        "- {link}",
        "--title ./link.mjs -",
        "--import={link_url} - {link}",
    ],
)
def test_import_resumes_caller(
    tmp_path: Path, command: str, directory: str, args: tuple[str, ...]
) -> None:
    """The importing program runs to its end and prints its own 15 bytes, and nothing else does."""
    files = _launch_files(tmp_path, directory)
    stdin = 'console.log("caller-resumed");\n'
    result = _run_launch([*files.expand(command), *args], files.directory, stdin=stdin)
    assert result.returncode == 0, result.stderr
    assert result.stdout == "caller-resumed\n"
    assert result.stderr == ""


ESM_IMPORT = (
    'import {{ pathToFileURL }} from "node:url";\n'
    'await import(pathToFileURL({target}).href + "{suffix}");\n{done}\n'
)


@pytest.mark.parametrize("args", [(), ("--print-contract",)], ids=["bare", "print-contract"])
@pytest.mark.parametrize("module", ["{script}", "{link}", "{dir}/a #?b.mjs", "{dir}/e2e/capture_visual_audit.mjs"])
def test_eval_print_and_stdin_programs_import_without_starting_cli(
    tmp_path: Path, module: str, args: tuple[str, ...]
) -> None:
    """Here argv[1] is the imported module itself, or a "-" that is also a link to it."""
    files = _launch_files(tmp_path)
    target = module.format(**files.names)
    done = 'console.log("imported");'
    esm = ESM_IMPORT.format(target="process.argv[1]", suffix="", done=done)
    query = ESM_IMPORT.format(target="process.argv[1]", suffix="?imported=1#frag", done=done)
    stdin = ESM_IMPORT.format(target=json.dumps(target), suffix="", done=done)
    commonjs = 'import(require("node:url").pathToFileURL(process.argv[1]).href).then(() => console.log("imported"))'
    module_input = "--input-type=module"
    for command, stdin_data in (
        ([module_input, "-e", esm, target, *args], ""),
        ([module_input, "--eval", query, target, *args], ""),
        ([f"--eval={commonjs}", target, *args], ""),
        (["-p", f'{commonjs}, "imported"', target, *args], ""),
        (["--print", f'{commonjs}, "imported"', target, *args], ""),
        ([module_input], stdin),
        ([module_input, "-", *args], stdin),
        ([module_input, "--", "-", *args], stdin),
        (["--preserve-symlinks-main", module_input, "-", target, *args], stdin),
    ):
        result = _run_launch(command, files.directory, stdin=stdin_data)
        assert result.returncode == 0, f"{command}: {result.stderr}"
        assert set(result.stdout.splitlines()) == {"imported"}, command
        assert result.stderr == "", command


@pytest.mark.parametrize("node_args", [(), ("--preserve-symlinks-main",)], ids=["plain", "preserve"])
@pytest.mark.parametrize("module", ["{script}", "{link}"], ids=["direct", "link"])
def test_worker_programs_import_without_starting_cli(
    tmp_path: Path, module: str, node_args: tuple[str, ...]
) -> None:
    """A worker's argv is chosen by its parent, so it can equal that of a CLI start."""
    files = _launch_files(tmp_path)
    target = module.format(**files.names)
    driver = (
        'import { Worker } from "node:worker_threads";\n'
        "const [entry, options] = JSON.parse(process.argv[1]);\n"
        'const worker = new Worker(entry.startsWith("data:") ? new URL(entry) : entry, options);\n'
        'worker.on("message", (message) => console.log(message));\n'
        'worker.on("exit", (code) => console.log(`exit ${code}`));\n'
    )
    done = 'import { parentPort } from "node:worker_threads";\nparentPort.postMessage("imported");'
    in_argv1 = ESM_IMPORT.format(target="process.argv[1]", suffix="", done=done)
    (files.directory / "worker.mjs").write_text(
        ESM_IMPORT.format(target="process.argv[2]", suffix="", done=done), encoding="utf-8"
    )
    data_url = f"data:text/javascript,{quote(in_argv1)}"
    eval_code = (
        'import(require("node:url").pathToFileURL(process.argv[2]).href)'
        '.then(() => require("node:worker_threads").parentPort.postMessage("imported"));'
    )
    output_dir = files.directory / "should-not-exist"
    arguments = [target, "--print-contract", "--output-dir", str(output_dir)]
    for entry, options, messages in (
        (data_url, {"argv": [target], "execArgv": []}, "imported\n"),
        (data_url, {"argv": arguments, "execArgv": list(node_args)}, "imported\n"),
        (eval_code, {"eval": True, "argv": arguments, "execArgv": []}, "imported\n"),
        (str(files.directory / "worker.mjs"), {"argv": arguments, "execArgv": []}, "imported\n"),
        (target, {"argv": [], "execArgv": []}, ""),
        (target, {"argv": ["--print-contract"], "execArgv": []}, ""),
    ):
        command = [*node_args, "--input-type=module", "-e", driver, json.dumps([entry, options])]
        result = _run_launch(command, files.directory)
        assert result.returncode == 0, result.stderr
        assert result.stdout == f"{messages}exit 0\n", entry
        assert result.stderr == "", entry
        assert not output_dir.exists()


def test_imported_link_reads_the_contract_next_to_the_real_script(tmp_path: Path) -> None:
    files = _launch_files(tmp_path)
    program = (
        f"import {{ loadVisualContractFromGate }} from {json.dumps(files.names['link_url'])};\n"
        "console.log(JSON.stringify(loadVisualContractFromGate(), null, 2));\n"
    )
    result = _run_launch(
        ["--preserve-symlinks", "--input-type=module", "-e", program], files.directory
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout == _direct_contract_output()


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
