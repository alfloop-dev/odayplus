#!/usr/bin/env python3
"""Cross-root deferred-approval resume regression tests.

Live failure being pinned (2026-07-29, ODP-ORCH-APPROVAL-RESUME-ROOT-001):

    hook executable : /home/lupin/oday-plus/.orchestrator/permission_broker.py
    PANTHEON_STATUS_ROOT : /home/lupin/oday-plus-supervisor-live

The supervisor resolved approval ``apr-20260729T083018Z-f3737b93`` as a one-time
allow in the supervisor-live queue, but the resumed hook read the control root's
queue -- where the very same tool signature was still merely ``pending`` as
``apr-20260729T082950Z-578a3304`` -- so it re-deferred the exact command it had
just been allowed to run, and the temporary allow rule was stranded in the live
root's ``.claude/settings.local.json``.

These tests model both roots on disk and drive the real hook entrypoints.
"""
from __future__ import annotations

import io
import json
import os
import queue
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

THIS_DIR = Path(__file__).resolve().parent
if str(THIS_DIR) not in sys.path:
    sys.path.insert(0, str(THIS_DIR))

import approval_queue
import common
import permission_broker
from common import approval_tool_input_signature

APPROVED_COMMAND = (
    'docker rm -f odp-probe-pg >/dev/null 2>&1; '
    'docker run -d --name odp-probe-pg -e POSTGRES_PASSWORD=probe postgres:16'
)
APPROVED_INPUT = {"command": APPROVED_COMMAND, "description": "Start isolated probe postgres"}
APPROVED_RULE = f"Bash({APPROVED_COMMAND})"
SUSPENDED_ASK_RULE = "Bash(docker run *)"
SESSION_ID = "c2cafc00-aa5f-4340-8c49-5eb1aedd30b2"
LIVE_APPROVAL_ID = "apr-20260729T083018Z-f3737b93"
CONTROL_APPROVAL_ID = "apr-20260729T082950Z-578a3304"


def _write_json(path: Path, payload: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


class TwoRootFixture(unittest.TestCase):
    """A control root that owns the hook binary and a live root that owns the queue."""

    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)
        base = Path(self.tmpdir.name)
        self.control_root = base / "oday-plus"
        self.live_root = base / "oday-plus-supervisor-live"
        self.signature = approval_tool_input_signature(APPROVED_INPUT)

        for root in (self.control_root, self.live_root):
            _write_json(root / ".orchestrator" / "config.json", self._config_for(root))
            _write_json(root / ".claude" / "settings.local.json", {"permissions": {"allow": [], "ask": []}})
            _write_json(root / ".orchestrator" / "state.json", {"workers": {}, "queue": {"events": {}}})
            (root / ".orchestrator" / "event-queue.jsonl").write_text("", encoding="utf-8")
            _write_json(root / "ai-status.json", {"tasks": [], "agents": []})

        # The control root only ever saw the request; it was never resolved there.
        _write_json(
            self.control_root / ".orchestrator" / "approval-queue.json",
            {"version": 2, "pending": [self._pending_item()], "history": []},
        )
        # The live root is where the coordinator actually granted the one-time allow.
        _write_json(
            self.live_root / ".orchestrator" / "approval-queue.json",
            {"version": 2, "pending": [], "history": [self._resolved_allow_item()]},
        )
        # The supervisor inserted the temporary allow rule and suspended the ask
        # rule in the live root when it granted that approval.
        _write_json(
            self.live_root / ".claude" / "settings.local.json",
            {"permissions": {"allow": [APPROVED_RULE], "ask": []}},
        )

    @staticmethod
    def _config_for(root: Path) -> dict:
        return {
            "paths": {
                "status_file": "ai-status.json",
                "activity_log": "ai-activity-log.jsonl",
                "current_work": "current-work.md",
                "state_file": ".orchestrator/state.json",
                "event_queue": ".orchestrator/event-queue.jsonl",
                "approval_queue": ".orchestrator/approval-queue.json",
                "evidence_dir": ".orchestrator/evidence",
            },
            "providers": {"claude": {"delivery_mode": "claude_cli", "broker": {"approval_wait_seconds": 60}}},
        }

    def _pending_item(self) -> dict:
        return {
            "approval_id": CONTROL_APPROVAL_ID,
            "status": "pending",
            "decision": None,
            "provider": "claude",
            "session_id": SESSION_ID,
            "tool_name": "Bash",
            "tool_input": APPROVED_INPUT,
            "tool_input_signature": self.signature,
            "risk_class": "needs_review",
            "resume_override_active": False,
            "created_at": "2026-07-29T08:29:50Z",
        }

    def _resolved_allow_item(self, **overrides: object) -> dict:
        item = {
            "approval_id": LIVE_APPROVAL_ID,
            "status": "resolved",
            "decision": "allow",
            "provider": "claude",
            "session_id": SESSION_ID,
            "tool_name": "Bash",
            "tool_input": APPROVED_INPUT,
            "tool_input_signature": self.signature,
            "risk_class": "needs_review",
            "resume_override_active": True,
            "resume_override_rule": APPROVED_RULE,
            "resume_override_rule_inserted": True,
            "resume_override_suspended_ask_rules": [SUSPENDED_ASK_RULE],
            "resume_override_consumed_at": None,
            "note": "Coordinator one-time allow: exact command only.",
            "created_at": "2026-07-29T08:30:18Z",
            "resolved_at": "2026-07-29T08:31:07Z",
        }
        item.update(overrides)
        return item

    def _hook_env(self, status_root: Path | None) -> dict[str, str]:
        env = {"ORCH_PROVIDER": "claude", "ORCH_SESSION_ID": SESSION_ID}
        if status_root is not None:
            env[common.STATUS_ROOT_ENV_VAR] = str(status_root)
        return env

    def _as_control_root_module(self, status_root: Path | None):
        """Pretend this process is the hook binary that lives in the control root.

        ``load_config()`` means "the config of the checkout this module lives in",
        which for the live defect is the control root -- so that is what the
        module-root fallback must resolve to.
        """
        return (
            mock.patch.object(permission_broker, "ROOT", self.control_root),
            mock.patch.object(
                permission_broker,
                "load_config",
                lambda *_args, **_kwargs: self._config_for(self.control_root),
            ),
            mock.patch.dict(os.environ, self._hook_env(status_root), clear=True),
        )

    def _resolve(self, status_root: Path | None) -> tuple[dict, Path, str]:
        root_patch, config_patch, env_patch = self._as_control_root_module(status_root)
        with root_patch, config_patch, env_patch:
            return permission_broker.resolve_hook_config()

    def _run_hook(self, event: str, payload: dict, *, status_root: Path | None) -> dict | None:
        config, _root, _source = self._resolve(status_root)
        buffer = io.StringIO()
        root_patch, config_patch, env_patch = self._as_control_root_module(status_root)
        with root_patch, config_patch, env_patch, redirect_stdout(buffer):
            permission_broker.hook_mode(config, event, payload)
        emitted = buffer.getvalue().strip()
        return json.loads(emitted) if emitted else None

    def _pre_tool_use(self, tool_input: dict, *, status_root: Path | None, session_id: str = SESSION_ID) -> dict | None:
        return self._run_hook(
            "PreToolUse",
            {"session_id": session_id, "tool_name": "Bash", "tool_input": tool_input},
            status_root=status_root,
        )

    def _live_settings(self) -> dict:
        return json.loads((self.live_root / ".claude" / "settings.local.json").read_text(encoding="utf-8"))

    def _control_settings(self) -> dict:
        return json.loads((self.control_root / ".claude" / "settings.local.json").read_text(encoding="utf-8"))

    def _live_queue(self) -> dict:
        return json.loads((self.live_root / ".orchestrator" / "approval-queue.json").read_text(encoding="utf-8"))


class StatusRootResolutionTests(TwoRootFixture):
    def test_declared_status_root_wins_over_the_module_checkout(self) -> None:
        config, root, source = self._resolve(self.live_root)
        self.assertEqual(root, self.live_root)
        self.assertEqual(source, "status_root_env")
        self.assertEqual(
            Path(config["paths"]["approval_queue"]),
            self.live_root / ".orchestrator" / "approval-queue.json",
        )

    def test_falls_back_to_the_module_checkout_when_unset(self) -> None:
        config, root, source = self._resolve(None)
        self.assertEqual(root, self.control_root)
        self.assertEqual(source, "module_root")
        # Without the env var the hook keeps exactly its previous behaviour:
        # its own checkout's queue, never a guess at some other root.
        self.assertEqual(
            Path(config["paths"]["approval_queue"]),
            self.control_root / ".orchestrator" / "approval-queue.json",
        )

    def test_resolution_fails_closed_on_unusable_roots(self) -> None:
        not_a_root = Path(self.tmpdir.name) / "empty"
        not_a_root.mkdir()
        cases = {
            "blank": "   ",
            "relative": "oday-plus-supervisor-live",
            "missing": str(Path(self.tmpdir.name) / "does-not-exist"),
            "not_an_orchestrator_root": str(not_a_root),
            "a_file_not_a_dir": str(self.live_root / "ai-status.json"),
        }
        for label, value in cases.items():
            with self.subTest(label=label):
                self.assertIsNone(common.authoritative_status_root({common.STATUS_ROOT_ENV_VAR: value}))

    def test_absolute_path_overrides_are_left_alone(self) -> None:
        explicit = "/var/lib/pantheon/ai-status.json"
        anchored = common.anchor_config_paths(
            {"paths": {"status_file": explicit, "approval_queue": ".orchestrator/approval-queue.json"}},
            self.live_root,
        )
        self.assertEqual(anchored["paths"]["status_file"], explicit)
        self.assertEqual(
            Path(anchored["paths"]["approval_queue"]),
            self.live_root / ".orchestrator" / "approval-queue.json",
        )


class CrossRootResumeTests(TwoRootFixture):
    def test_reproduces_the_live_re_defer_when_the_hook_reads_the_control_root(self) -> None:
        """The exact live failure: the control root has no override, so it re-defers."""
        response = self._pre_tool_use(APPROVED_INPUT, status_root=None)
        self.assertIsNotNone(response)
        self.assertEqual(response["hookSpecificOutput"]["permissionDecision"], "defer")
        # And the live root's one-time allow is still sitting there unconsumed.
        self.assertIsNone(self._live_queue()["history"][0]["resume_override_consumed_at"])

    def test_resume_allows_the_exact_approved_input_from_the_authoritative_root(self) -> None:
        response = self._pre_tool_use(APPROVED_INPUT, status_root=self.live_root)
        self.assertIsNotNone(response)
        output = response["hookSpecificOutput"]
        self.assertEqual(output["permissionDecision"], "allow")
        self.assertIn("Coordinator one-time allow", output["permissionDecisionReason"])

    def test_a_different_command_in_the_same_session_still_defers(self) -> None:
        """The override is signature-scoped; honouring the root broadens nothing."""
        response = self._pre_tool_use(
            {"command": "docker run -d --name something-else postgres:16"},
            status_root=self.live_root,
        )
        self.assertIsNotNone(response)
        self.assertEqual(response["hookSpecificOutput"]["permissionDecision"], "defer")

    def test_an_override_from_another_session_is_not_honoured(self) -> None:
        """Actor validation is unchanged: session id remains part of the match."""
        response = self._pre_tool_use(
            APPROVED_INPUT,
            status_root=self.live_root,
            session_id="11111111-2222-3333-4444-555555555555",
        )
        self.assertIsNotNone(response)
        self.assertEqual(response["hookSpecificOutput"]["permissionDecision"], "defer")

    def test_a_resolved_deny_never_allows(self) -> None:
        _write_json(
            self.live_root / ".orchestrator" / "approval-queue.json",
            {
                "version": 2,
                "pending": [],
                "history": [
                    self._resolved_allow_item(
                        decision="deny",
                        resume_override_active=False,
                        resume_override_rule_inserted=False,
                        note="Coordinator denied: container churn not authorised.",
                    )
                ],
            },
        )
        response = self._pre_tool_use(APPROVED_INPUT, status_root=self.live_root)
        self.assertIsNotNone(response)
        self.assertNotEqual(response["hookSpecificOutput"]["permissionDecision"], "allow")

    def test_permission_request_event_also_honours_the_authoritative_root(self) -> None:
        response = self._run_hook(
            "PermissionRequest",
            {"session_id": SESSION_ID, "tool_name": "Bash", "tool_input": APPROVED_INPUT},
            status_root=self.live_root,
        )
        self.assertIsNotNone(response)
        self.assertEqual(response["hookSpecificOutput"]["decision"]["behavior"], "allow")


class OverrideConsumptionTests(TwoRootFixture):
    def _post_tool_use(self) -> None:
        self._run_hook(
            "PostToolUse",
            {"session_id": SESSION_ID, "tool_name": "Bash", "tool_input": APPROVED_INPUT},
            status_root=self.live_root,
        )

    def test_post_tool_use_consumes_the_override_in_the_authoritative_root(self) -> None:
        self._post_tool_use()
        item = self._live_queue()["history"][0]
        self.assertEqual(item["approval_id"], LIVE_APPROVAL_ID)
        self.assertTrue(item["resume_override_consumed_at"])
        self.assertEqual(item["resume_override_consumed_reason"], "PostToolUse:Bash")

    def test_consumption_clears_the_temporary_rule_from_the_authoritative_root(self) -> None:
        self.assertIn(APPROVED_RULE, self._live_settings()["permissions"]["allow"])
        self._post_tool_use()
        live = self._live_settings()["permissions"]
        self.assertNotIn(APPROVED_RULE, live["allow"])
        self.assertIn(SUSPENDED_ASK_RULE, live["ask"])
        # The control root's rule file is never touched by another fleet's resume.
        control = self._control_settings()["permissions"]
        self.assertEqual(control["allow"], [])
        self.assertEqual(control["ask"], [])

    def test_the_override_is_single_use(self) -> None:
        self.assertEqual(
            self._pre_tool_use(APPROVED_INPUT, status_root=self.live_root)["hookSpecificOutput"][
                "permissionDecision"
            ],
            "allow",
        )
        self._post_tool_use()
        replayed = self._pre_tool_use(APPROVED_INPUT, status_root=self.live_root)
        self.assertEqual(replayed["hookSpecificOutput"]["permissionDecision"], "defer")

    def test_activity_log_records_the_queue_root_that_answered(self) -> None:
        self._pre_tool_use(APPROVED_INPUT, status_root=self.live_root)
        rows = [
            json.loads(line)
            for line in (self.live_root / "ai-activity-log.jsonl").read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        hooks = [row for row in rows if row.get("type") == "permission_hook"]
        self.assertTrue(hooks, "the hook decision must be auditable in the authoritative root")
        audit = hooks[-1]["approval_root"]
        self.assertEqual(Path(audit["status_root"]), self.live_root)
        self.assertEqual(Path(audit["module_root"]), self.control_root)
        self.assertEqual(
            Path(audit["approval_queue_path"]),
            self.live_root / ".orchestrator" / "approval-queue.json",
        )
        # The control root must not have absorbed this fleet's audit trail.
        self.assertFalse((self.control_root / "ai-activity-log.jsonl").exists())


class WorkerWorktreeWorkspaceTests(unittest.TestCase):
    """The hook root is not the worker's root either.

    Same split as the queue defect, one layer down: the hook binary lives in the
    control root while the worker runs in a per-task worktree outside it. The
    Supervisor injects ``ORCH_WORKSPACE_PATH``; if the broker ignores it, every
    ``Edit``/``Write`` a worker makes in its own worktree classifies as
    ``out_of_workspace`` **deny** — a fleet-wide stall, not degraded mode.

    This pins the boundary in both directions: the named workspace is allowed,
    and nothing else is.
    """

    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)
        base = Path(self.tmpdir.name)
        self.root = base / "control-root"
        self.worktree = base / "worktrees" / "odp-task-001"
        self.elsewhere = base / "not-a-workspace"
        for path in (self.root, self.worktree, self.elsewhere):
            path.mkdir(parents=True)
        patcher = mock.patch.object(permission_broker, "ROOT", self.root)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.config: dict[str, object] = {"permission_broker": {"allowed_workspace_roots": ["."]}}

    def _decide(self, target: Path, workspace: str | None) -> dict[str, object]:
        env = {k: v for k, v in os.environ.items() if k != "ORCH_WORKSPACE_PATH"}
        if workspace is not None:
            env["ORCH_WORKSPACE_PATH"] = workspace
        with mock.patch.dict(os.environ, env, clear=True):
            return permission_broker.evaluate_tool_request(
                "Write", {"file_path": str(target)}, self.config
            )

    def test_worker_may_write_inside_the_worktree_the_supervisor_named(self) -> None:
        verdict = self._decide(self.worktree / "docs/evidence/note.md", str(self.worktree))
        self.assertEqual(verdict["decision"], "allow")
        self.assertEqual(verdict["risk_class"], "repo_write")

    def test_without_the_injected_workspace_the_same_write_is_denied(self) -> None:
        verdict = self._decide(self.worktree / "docs/evidence/note.md", None)
        self.assertEqual(verdict["decision"], "deny")
        self.assertEqual(verdict["risk_class"], "out_of_workspace")

    def test_naming_a_workspace_does_not_widen_the_boundary_anywhere_else(self) -> None:
        verdict = self._decide(self.elsewhere / "note.md", str(self.worktree))
        self.assertEqual(verdict["decision"], "deny")
        self.assertEqual(verdict["risk_class"], "out_of_workspace")

    def test_a_relative_workspace_value_is_ignored_rather_than_anchored_to_root(self) -> None:
        self.assertNotIn(
            Path("relative/worktree").resolve(),
            permission_broker._allowed_workspace_roots(self.config),
        )
        with mock.patch.dict(os.environ, {"ORCH_WORKSPACE_PATH": "relative/worktree"}):
            roots = permission_broker._allowed_workspace_roots(self.config)
        # config "." dedupes into ROOT, so a widened list would be visible here.
        self.assertEqual(roots, [self.root, self.root.parent / "pantheon"])

    def test_the_control_root_hunk_is_present_so_a_publish_cannot_drop_it(self) -> None:
        source = Path(permission_broker.__file__).read_text(encoding="utf-8")
        self.assertIn("ORCH_WORKSPACE_PATH", source)


MCP_ENTRYPOINT = THIS_DIR / "claude_permission_prompt_mcp.py"
MCP_REPLY_SECONDS = 20
MCP_RUN_ID = "claude-20261224T000000Z-mcpstdio"


class McpStdioTransportTests(TwoRootFixture):
    """Drive the real MCP entrypoint as a subprocess, the way the Claude CLI does.

    MCP stdio is one JSON message per line. The server used to read LSP
    ``Content-Length`` frames, so it never answered ``initialize``: the CLI
    reported ``CONNECT_TIMEOUT`` after 30 seconds and no Claude worker could
    reach an approver.
    """

    def _start(self, *, wait_seconds: int = 60, workspace: Path | None = None) -> subprocess.Popen:
        config = self._config_for(self.live_root)
        config["providers"]["claude"]["broker"]["approval_wait_seconds"] = wait_seconds
        _write_json(self.live_root / ".orchestrator" / "config.json", config)
        # A complete environment, so neither the live board nor any credential
        # of the process running the suite can reach the server.
        env = {
            "PATH": os.environ.get("PATH", ""),
            "PYTHONUNBUFFERED": "1",
            common.STATUS_ROOT_ENV_VAR: str(self.live_root),
            "ORCH_PROVIDER": "claude",
            "ORCH_RUN_ID": MCP_RUN_ID,
            "ORCH_TASK_ID": "MCP-STDIO-TEST",
            "ORCH_AGENT_ID": "claude_slot_1",
        }
        if workspace is not None:
            env["ORCH_WORKSPACE_PATH"] = str(workspace)
        server = subprocess.Popen(
            [sys.executable, str(MCP_ENTRYPOINT), "--config", ".orchestrator/config.json"],
            cwd=self.control_root,
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        self.lines: queue.Queue[bytes] = queue.Queue()
        self.stderr_lines: list[bytes] = []
        readers = [
            threading.Thread(target=lambda: [self.lines.put(line) for line in server.stdout], daemon=True),
            threading.Thread(target=lambda: self.stderr_lines.extend(server.stderr), daemon=True),
        ]
        for reader in readers:
            reader.start()

        def stop() -> None:
            if server.poll() is None:
                server.kill()
            server.wait(timeout=MCP_REPLY_SECONDS)
            for reader in readers:
                reader.join(timeout=MCP_REPLY_SECONDS)
            for stream in (server.stdin, server.stdout, server.stderr):
                stream.close()

        self.addCleanup(stop)
        return server

    @staticmethod
    def _send_raw(server: subprocess.Popen, data: bytes) -> None:
        server.stdin.write(data)
        server.stdin.flush()

    def _send(self, server: subprocess.Popen, method: str, *, params: dict | None = None, **fields: object) -> None:
        message = {"jsonrpc": "2.0", "method": method, **fields}
        if params is not None:
            message["params"] = params
        self._send_raw(server, json.dumps(message).encode("utf-8") + b"\n")

    def _reply(self) -> dict:
        try:
            line = self.lines.get(timeout=MCP_REPLY_SECONDS)
        except queue.Empty:
            self.fail(f"the MCP server sent no line within {MCP_REPLY_SECONDS}s")
        reply = json.loads(line)
        self.assertEqual(reply["jsonrpc"], "2.0")
        return reply

    def _ask(self, server: subprocess.Popen, request_id: int, tool_input: dict, tool_name: str = "Bash") -> None:
        # The argument names the installed CLI sends to a permission prompt tool.
        self._send(
            server,
            "tools/call",
            id=request_id,
            params={
                "name": "approval_prompt",
                "arguments": {
                    "tool_name": tool_name,
                    "input": tool_input,
                    "tool_use_id": f"toolu_{request_id}",
                },
            },
        )

    def _verdict(self, request_id: int) -> dict:
        reply = self._reply()
        self.assertEqual(reply["id"], request_id)
        (content,) = reply["result"]["content"]
        self.assertEqual(content["type"], "text")
        return json.loads(content["text"])

    def _wait_pending(self, count: int = 1) -> list[dict]:
        deadline = time.monotonic() + MCP_REPLY_SECONDS
        while time.monotonic() < deadline:
            pending = self._live_queue()["pending"]
            if len(pending) >= count:
                return pending
            if not self.lines.empty():
                unexpected = json.loads(self.lines.get_nowait())
                self.fail(
                    f"MCP server answered before creating a pending approval: "
                    f"reply={unexpected!r}, pending={pending!r}"
                )
            time.sleep(0.05)
        self.fail(f"no pending approval reached the authoritative queue within {MCP_REPLY_SECONDS}s")

    def _resolve_live(self, approval_id: str, decision: str, note: str) -> None:
        config = common.anchor_config_paths(self._config_for(self.live_root), self.live_root)
        approval_queue.resolve_approval(config, approval_id, decision=decision, note=note)

    def test_every_request_gets_one_json_line_carrying_its_id(self) -> None:
        server = self._start()
        self._send(
            server,
            "initialize",
            id=0,
            params={"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "0"}},
        )
        initialized = self._reply()
        self.assertEqual(initialized["id"], 0)
        self.assertEqual(initialized["result"]["serverInfo"]["name"], "orchestrator_approval_broker")

        self._send(server, "notifications/initialized")
        self._send(server, "tools/list", id="list-1")
        listed = self._reply()
        self.assertEqual(listed["id"], "list-1")
        self.assertEqual([tool["name"] for tool in listed["result"]["tools"]], ["approval_prompt"])

        safe_input = {"file_path": str(self.control_root / "README.md"), "note": "狀態"}
        self._ask(server, 2, safe_input, tool_name="Read")
        self.assertEqual(self._verdict(2), {"behavior": "allow", "updatedInput": safe_input})

        server.stdin.close()
        self.assertEqual(server.wait(timeout=MCP_REPLY_SECONDS), 0)
        self.assertTrue(self.lines.empty(), "stdout may carry nothing but the three replies")

    def test_notifications_blank_lines_and_invalid_json_get_no_reply_and_keep_the_server_up(self) -> None:
        server = self._start()
        self._send(server, "notifications/cancelled", params={"requestId": 9, "reason": "test"})
        self._send_raw(server, b"\n\r\n   \n")
        self._send_raw(server, b"{not json}\n\xff\xfe\n[1]\n")
        self._send(server, "ping", id=1)
        # The first line out answers the ping, so none of the above was answered.
        self.assertEqual(self._reply(), {"jsonrpc": "2.0", "id": 1, "result": {}})
        server.stdin.close()
        self.assertEqual(server.wait(timeout=MCP_REPLY_SECONDS), 0)
        self.assertTrue(self.lines.empty())
        # Dropped input is reported where it cannot corrupt the protocol.
        self.assertEqual(len([line for line in self.stderr_lines if b"Ignored" in line]), 3)

    def test_an_approval_waits_in_the_authoritative_queue_and_allows_only_that_input(self) -> None:
        control_queue = self.control_root / ".orchestrator" / "approval-queue.json"
        control_before = control_queue.read_bytes()
        _write_json(self.live_root / ".claude" / "settings.local.json", {"permissions": {"allow": [], "ask": []}})
        server = self._start()
        self._ask(server, 1, APPROVED_INPUT)
        (pending,) = self._wait_pending()
        self.assertEqual(pending["worker_run_id"], MCP_RUN_ID)
        self.assertEqual(pending["tool_use_id"], "toolu_1")
        self.assertEqual(pending["tool_input_signature"], self.signature)
        self.assertTrue(self.lines.empty(), "nothing may be answered before a decision exists")

        self._resolve_live(pending["approval_id"], "allow", "exact command only")
        self.assertEqual(self._verdict(1), {"behavior": "allow", "updatedInput": APPROVED_INPUT})
        self.assertEqual(self._live_queue()["pending"], [])
        self.assertEqual(control_queue.read_bytes(), control_before)
        # The answer is the approval's one use: no rule or override outlives it.
        self.assertTrue(self._live_queue()["history"][-1]["resume_override_consumed_at"])
        self.assertEqual(self._live_settings()["permissions"]["allow"], [])

        # Neither another command nor a repeat of the approved one rides on it.
        for request_id, tool_input in ((2, {"command": "docker run -d --name other postgres:16"}), (3, APPROVED_INPUT)):
            with self.subTest(request_id=request_id):
                self._ask(server, request_id, tool_input)
                (again,) = self._wait_pending()
                self.assertNotEqual(again["approval_id"], pending["approval_id"])
                self.assertTrue(self.lines.empty())
                self._resolve_live(again["approval_id"], "deny", "not this one")
                self.assertEqual(self._verdict(request_id), {"behavior": "deny", "message": "not this one"})

    def test_a_timeout_and_a_policy_denial_both_answer_deny(self) -> None:
        server = self._start(wait_seconds=1)
        self._ask(server, 1, APPROVED_INPUT)
        self.assertEqual(self._verdict(1), {"behavior": "deny", "message": "Approval timed out"})
        self._ask(server, 2, {"file_path": str(self.live_root / "outside.txt"), "content": "x"}, "Write")
        self.assertEqual(self._verdict(2)["behavior"], "deny")

    def test_escalated_git_push_creates_pending_approval_and_allows_once(self) -> None:
        control_queue = self.control_root / ".orchestrator" / "approval-queue.json"
        control_before = control_queue.read_bytes()
        _write_json(
            self.live_root / ".claude" / "settings.local.json",
            {"permissions": {"allow": [], "ask": ["Bash(git push *)"]}},
        )
        push_input = {
            "command": "git push origin 68185e665500f73c285f94aa2be16678f0302359:refs/heads/fix/reread-tooling-test"
        }
        server = self._start()
        self._ask(server, 1, push_input)
        (pending,) = self._wait_pending()
        self.assertEqual(pending["worker_run_id"], MCP_RUN_ID)
        self.assertEqual(pending["tool_use_id"], "toolu_1")
        self.assertEqual(pending["tool_name"], "Bash")
        self.assertEqual(pending["tool_input_signature"], approval_tool_input_signature(push_input))
        self.assertEqual(control_queue.read_bytes(), control_before)
        self.assertTrue(self.lines.empty(), "nothing may be answered before a decision exists")

        self._resolve_live(pending["approval_id"], "allow", "exact push only")
        self.assertEqual(self._verdict(1), {"behavior": "allow", "updatedInput": push_input})
        self.assertEqual(self._live_queue()["pending"], [])
        self.assertTrue(self._live_queue()["history"][-1]["resume_override_consumed_at"])
        live_perms = self._live_settings()["permissions"]
        self.assertEqual(live_perms["allow"], [])
        self.assertIn("Bash(git push *)", live_perms["ask"])

        # Re-sending the exact same command must require a fresh approval.
        self._ask(server, 2, push_input)
        (again,) = self._wait_pending()
        self.assertNotEqual(again["approval_id"], pending["approval_id"])
        self.assertTrue(self.lines.empty())
        self._resolve_live(again["approval_id"], "deny", "not again")
        self.assertEqual(self._verdict(2), {"behavior": "deny", "message": "not again"})

    def test_escalated_unlisted_and_chained_bash_commands_require_approval(self) -> None:
        _write_json(
            self.live_root / ".claude" / "settings.local.json",
            {"permissions": {"allow": [], "ask": []}},
        )
        server = self._start()
        cases = [
            (1, "unlisted", {"command": "custom-unlisted-tool --apply"}, "deny", "unlisted command denied"),
            (
                2,
                "and_chained",
                {"command": 'date && git push origin feature-branch && echo "push exit=$?"'},
                "allow",
                "chained push allowed once",
            ),
            (
                3,
                "semicolon_chained",
                {"command": "echo start; git push origin feature-branch"},
                "deny",
                "chained command denied",
            ),
        ]
        for request_id, label, tool_input, decision, note in cases:
            with self.subTest(case=label):
                self._ask(server, request_id, tool_input)
                (pending,) = self._wait_pending()
                self.assertEqual(pending["tool_name"], "Bash")
                self.assertEqual(pending["tool_use_id"], f"toolu_{request_id}")
                self.assertEqual(pending["tool_input_signature"], approval_tool_input_signature(tool_input))
                self.assertTrue(self.lines.empty(), "nothing may be answered before a decision exists")
                self._resolve_live(pending["approval_id"], decision, note)
                if decision == "allow":
                    self.assertEqual(self._verdict(request_id), {"behavior": "allow", "updatedInput": tool_input})
                    self.assertTrue(self._live_queue()["history"][-1]["resume_override_consumed_at"])
                    self.assertEqual(self._live_settings()["permissions"]["allow"], [])
                else:
                    self.assertEqual(self._verdict(request_id), {"behavior": "deny", "message": note})
                self.assertEqual(self._live_queue()["pending"], [])

    def test_escalated_bash_timeout_returns_deny_after_creating_pending_approval(self) -> None:
        server = self._start(wait_seconds=1)
        push_input = {"command": "git push origin feature-branch"}
        self._ask(server, 1, push_input)
        (pending,) = self._wait_pending()
        self.assertEqual(pending["tool_name"], "Bash")
        self.assertEqual(pending["tool_input_signature"], approval_tool_input_signature(push_input))
        self.assertEqual(self._verdict(1), {"behavior": "deny", "message": "Approval timed out"})

    def test_broker_policy_deny_rejects_immediately_without_creating_pending_approval(self) -> None:
        worktree = Path(self.tmpdir.name) / "worker-worktree"
        worktree.mkdir()
        server = self._start(workspace=worktree)
        self._ask(server, 1, {"command": "git push --force origin feature-branch"}, tool_name="Bash")
        self.assertEqual(self._verdict(1)["behavior"], "deny")
        self.assertEqual(self._live_queue()["pending"], [])

        self._ask(
            server,
            2,
            {"file_path": str(self.live_root / "outside.txt"), "content": "x"},
            tool_name="Write",
        )
        self.assertEqual(self._verdict(2)["behavior"], "deny")
        self.assertEqual(self._live_queue()["pending"], [])

    def test_read_only_tools_and_in_workspace_edits_keep_auto_allowing(self) -> None:
        worktree = Path(self.tmpdir.name) / "worker-worktree"
        worktree.mkdir()
        server = self._start(workspace=worktree)
        cases = [
            (1, "Read", {"file_path": str(worktree / "README.md")}),
            (2, "Grep", {"pattern": "approval_prompt", "path": str(worktree)}),
            (3, "Glob", {"pattern": "**/*.py", "path": str(worktree)}),
            (4, "Edit", {"file_path": str(worktree / "notes.md"), "old_string": "a", "new_string": "b"}),
            (5, "Write", {"file_path": str(worktree / "docs" / "out.md"), "content": "ok"}),
        ]
        for request_id, tool_name, tool_input in cases:
            with self.subTest(tool_name=tool_name):
                self._ask(server, request_id, tool_input, tool_name=tool_name)
                self.assertEqual(self._verdict(request_id), {"behavior": "allow", "updatedInput": tool_input})
                self.assertEqual(self._live_queue()["pending"], [])


if __name__ == "__main__":
    unittest.main()
