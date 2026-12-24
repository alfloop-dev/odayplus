from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import permission_broker
import provider_permissions
import provider_runtime
import pytest
from provider_permissions import ROOT, _verified_claude_hooks


class ProviderPermissionsTest(unittest.TestCase):
    def setUp(self) -> None:
        # Capability reports resolve a Claude profile even when its auth check
        # is mocked; keep that off the login of whoever runs the tests.
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        env = mock.patch.dict(os.environ, {"HOME": home.name}, clear=False)
        env.start()
        self.addCleanup(env.stop)
        for key in ("CLAUDE_CONFIG_DIR", "CLAUDE_CODE_OAUTH_TOKEN"):
            os.environ.pop(key, None)

    def test_shared_provider_binary_resolves_nested_cli(self) -> None:
        config = {"providers": {"copilot": {"cloud": {"cli": "/opt/bin/gh"}}}}
        with mock.patch.object(provider_runtime, "command_exists", return_value="/opt/bin/gh") as exists:
            binary = provider_runtime.configured_provider_binary(
                config,
                provider_id="copilot",
                section="cloud",
                default="gh",
            )

        self.assertEqual(binary, "/opt/bin/gh")
        exists.assert_called_once_with("/opt/bin/gh")

    def test_shared_github_auth_token_normalizes_empty_output(self) -> None:
        completed = mock.Mock(stdout="  token-value  ")
        with mock.patch.object(provider_runtime, "run_command", return_value=completed) as run:
            token = provider_runtime.github_auth_token("/opt/bin/gh")

        self.assertEqual(token, "token-value")
        run.assert_called_once_with(["/opt/bin/gh", "auth", "token"])

    def test_codex_config_health_rejects_invalid_service_tier(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            codex_home = Path(tmpdir)
            (codex_home / "config.toml").write_text('service_tier = "turbo"\n', encoding="utf-8")
            config = {
                "providers": {
                    "codex": {
                        "delivery_mode": "codex",
                        "codex": {"codex_home": str(codex_home)},
                    }
                }
            }

            health = provider_permissions.codex_config_health(config, "codex")

        self.assertFalse(health["valid"])
        self.assertIn("unsupported service_tier", health["error"])
        self.assertEqual(health["checks"]["service_tier"], "turbo")

    def test_codex_config_health_accepts_priority_service_tier(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            codex_home = Path(tmpdir)
            (codex_home / "config.toml").write_text('service_tier = "priority"\n', encoding="utf-8")
            config = {
                "providers": {
                    "codex": {
                        "delivery_mode": "codex",
                        "codex": {"codex_home": str(codex_home)},
                    }
                }
            }

            health = provider_permissions.codex_config_health(config, "codex")

        self.assertTrue(health["valid"])
        self.assertEqual(health["checks"]["service_tier"], "priority")

    def test_provider_capabilities_marks_invalid_codex_config_blocked(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            codex_home = Path(tmpdir)
            (codex_home / "config.toml").write_text('service_tier = "turbo"\n', encoding="utf-8")
            config = {
                "paths": {
                    "status_file": ".orchestrator/ai-status.json",
                    "activity_log": "ai-activity-log.jsonl",
                    "current_work": "current-work.md",
                    "dashboard": "dashboard-bundle.json",
                    "claude_mcp_config": ".orchestrator/claude-approval-broker.mcp.json",
                },
                "agents": {},
                "providers": {
                    "claude": {},
                    "gemini": {},
                    "codex": {
                        "delivery_mode": "codex",
                        "codex": {
                            "cli": "/opt/pantheon/bin/codex",
                            "codex_home": str(codex_home),
                        },
                    },
                    "copilot": {},
                },
            }

            with (
                mock.patch.object(provider_permissions, "_code_cli_info", return_value={}),
                mock.patch.object(provider_permissions, "_workspace_settings", return_value={}),
                mock.patch.object(provider_permissions, "_find_extension", return_value=(None, None)),
                mock.patch.object(provider_permissions, "_claude_local_settings", return_value={"permissions": {}}),
                mock.patch.object(provider_permissions, "_gemini_settings", return_value={}),
                mock.patch.object(provider_permissions, "_gemini_auth_ready", return_value=False),
                mock.patch.object(provider_permissions, "_gemini_selected_auth_type", return_value=None),
                mock.patch.object(provider_permissions, "_custom_agents_info", return_value={}),
                mock.patch.object(provider_permissions, "_relevant_extensions", return_value=[]),
                mock.patch.object(
                    provider_permissions,
                    "desired_workspace_settings",
                    return_value={
                        "claudeCode.initialPermissionMode": "acceptEdits",
                        "claudeCode.allowDangerouslySkipPermissions": False,
                        "geminicodeassist.agentYoloMode": False,
                        "github.copilot.chat.backgroundAgent.enabled": False,
                        "github.copilot.chat.cloudAgent.enabled": False,
                        "github.copilot.chat.claudeAgent.enabled": False,
                    },
                ),
                mock.patch.object(
                    provider_permissions,
                    "desired_claude_local_settings",
                    return_value={"permissions": {"defaultMode": "acceptEdits"}},
                ),
                mock.patch.object(
                    provider_permissions,
                    "desired_gemini_settings",
                    return_value={
                        "general": {"defaultApprovalMode": "auto_edit"},
                        "security": {
                            "enablePermanentToolApproval": True,
                            "autoAddToPolicyByDefault": True,
                            "disableYoloMode": False,
                        },
                    },
                ),
                mock.patch.object(
                    provider_permissions,
                    "command_exists",
                    side_effect=(
                        lambda cmd: "/opt/pantheon/bin/codex"
                        if cmd == "/opt/pantheon/bin/codex"
                        else None
                    ),
                ),
                mock.patch.object(
                    provider_permissions,
                    "cli_probe",
                    return_value={"ok": True, "verdict": "ran", "returncode": 0, "error": None},
                ),
                mock.patch.object(provider_permissions, "claude_auth_ready", return_value=False),
            ):
                report = provider_permissions.provider_capabilities(config)

        codex_report = report["providers"]["codex"]
        self.assertFalse(codex_report["config_valid"])
        self.assertEqual(codex_report["verified"], "blocked")
        self.assertIn("unsupported service_tier", codex_report["config_error"])
        self.assertEqual(codex_report["config_checks"]["service_tier"], "turbo")
        self.assertTrue(codex_report["local_cli_worker_supported"])
        self.assertTrue(codex_report["supports_auto_approve"])
        self.assertEqual(codex_report["paths"]["binary"], "/opt/pantheon/bin/codex")

    def test_cli_probe_rejects_wrapper_whose_target_is_gone(self) -> None:
        """A wrapper that resolves but cannot exec is not an installed CLI.

        This is the 2026-08-05 Codex outage in miniature: `~/.npm-global` was
        removed, `.orchestrator/bin/codex` stayed exactly where it was, and the
        capability report kept saying installed=true while every dispatch died
        in under a second.
        """

        with tempfile.TemporaryDirectory() as tmpdir:
            wrapper = Path(tmpdir) / "codex"
            wrapper.write_text(
                '#!/usr/bin/env bash\necho "Codex CLI binary not found at /x or on PATH." >&2\nexit 1\n',
                encoding="utf-8",
            )
            wrapper.chmod(0o755)

            probe = provider_permissions.cli_probe(str(wrapper))

        self.assertFalse(probe["ok"])
        self.assertEqual(probe["verdict"], "missing")
        self.assertEqual(probe["returncode"], 1)
        self.assertIn("not found", probe["error"])
        self.assertTrue(provider_permissions.cli_is_dead(probe))

    def test_nonzero_exit_without_a_missing_binary_is_inconclusive(self) -> None:
        """`--version` is a convention, not a liveness contract.

        The Copilot wrapper answers it with exit 2 and no output while being
        perfectly healthy. A two-valued probe read that as a dead lane and would
        have made supervisor refuse to dispatch to it -- the same silent
        shutdown this probe exists to prevent, pointed the other way. Any CLI
        can also start exiting non-zero for a login or update prompt.
        """

        with tempfile.TemporaryDirectory() as tmpdir:
            binary = Path(tmpdir) / "copilot"
            binary.write_text("#!/usr/bin/env bash\nexit 2\n", encoding="utf-8")
            binary.chmod(0o755)

            probe = provider_permissions.cli_probe(str(binary))

        self.assertFalse(probe["ok"])
        self.assertEqual(probe["verdict"], "inconclusive")
        self.assertEqual(probe["returncode"], 2)
        # The whole point: inconclusive must not condemn the lane.
        self.assertFalse(provider_permissions.cli_is_dead(probe))

    def test_a_live_cli_that_exits_nonzero_keeps_its_capability(self) -> None:
        config = {
            "paths": {
                "status_file": ".orchestrator/ai-status.json",
                "activity_log": "ai-activity-log.jsonl",
                "current_work": "current-work.md",
                "dashboard": "dashboard-bundle.json",
                "claude_mcp_config": ".orchestrator/claude-approval-broker.mcp.json",
            },
            "agents": {},
            "providers": {
                "claude": {},
                "gemini": {},
                "codex": {"delivery_mode": "codex", "codex": {"cli": "/opt/pantheon/bin/codex"}},
                "copilot": {},
            },
        }

        with (
            mock.patch.object(provider_permissions, "_code_cli_info", return_value={}),
            mock.patch.object(provider_permissions, "_workspace_settings", return_value={}),
            mock.patch.object(provider_permissions, "_find_extension", return_value=(None, None)),
            mock.patch.object(provider_permissions, "_claude_local_settings", return_value={"permissions": {}}),
            mock.patch.object(provider_permissions, "_gemini_settings", return_value={}),
            mock.patch.object(provider_permissions, "_gemini_auth_ready", return_value=False),
            mock.patch.object(provider_permissions, "_gemini_selected_auth_type", return_value=None),
            mock.patch.object(provider_permissions, "_custom_agents_info", return_value={}),
            mock.patch.object(provider_permissions, "_relevant_extensions", return_value=[]),
            mock.patch.object(
                provider_permissions,
                "desired_workspace_settings",
                return_value={
                    "claudeCode.initialPermissionMode": "acceptEdits",
                    "claudeCode.allowDangerouslySkipPermissions": False,
                    "geminicodeassist.agentYoloMode": False,
                    "github.copilot.chat.backgroundAgent.enabled": False,
                    "github.copilot.chat.cloudAgent.enabled": False,
                    "github.copilot.chat.claudeAgent.enabled": False,
                },
            ),
            mock.patch.object(
                provider_permissions,
                "desired_claude_local_settings",
                return_value={"permissions": {"defaultMode": "acceptEdits"}},
            ),
            mock.patch.object(
                provider_permissions,
                "desired_gemini_settings",
                return_value={
                    "general": {"defaultApprovalMode": "auto_edit"},
                    "security": {
                        "enablePermanentToolApproval": True,
                        "autoAddToPolicyByDefault": True,
                        "disableYoloMode": False,
                    },
                },
            ),
            mock.patch.object(
                provider_permissions,
                "command_exists",
                side_effect=(lambda cmd: "/opt/pantheon/bin/codex" if cmd == "/opt/pantheon/bin/codex" else None),
            ),
            # Exit 2, no output -- exactly what the Copilot wrapper does.
            mock.patch.object(
                provider_permissions,
                "cli_probe",
                return_value={
                    "ok": False,
                    "verdict": "inconclusive",
                    "returncode": 2,
                    "error": "`--version` exited 2 with no output",
                },
            ),
            mock.patch.object(provider_permissions, "claude_auth_ready", return_value=False),
        ):
            report = provider_permissions.provider_capabilities(config)

        codex_report = report["providers"]["codex"]
        self.assertTrue(codex_report["installed"])
        self.assertTrue(codex_report["local_cli_worker_supported"])
        self.assertTrue(codex_report["supports_auto_approve"])
        # Reported, so the operator can see it, but not acted on.
        self.assertEqual(codex_report["cli_probe"]["verdict"], "inconclusive")
        self.assertTrue(any("inconclusive" in note for note in codex_report["notes"]))

    def test_cli_probe_accepts_binary_that_reports_a_version(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            binary = Path(tmpdir) / "codex"
            binary.write_text('#!/usr/bin/env bash\necho "codex-cli 0.146.0"\n', encoding="utf-8")
            binary.chmod(0o755)

            probe = provider_permissions.cli_probe(str(binary))

        self.assertTrue(probe["ok"])
        self.assertEqual(probe["verdict"], "ran")
        self.assertEqual(probe["returncode"], 0)
        self.assertIsNone(probe["error"])

    def test_cli_probe_reports_missing_binary_without_raising(self) -> None:
        probe = provider_permissions.cli_probe(None)
        self.assertFalse(probe["ok"])
        self.assertEqual(probe["error"], "no binary resolved")

        probe = provider_permissions.cli_probe("/nonexistent/pantheon/bin/codex")
        self.assertFalse(probe["ok"])
        self.assertEqual(probe["verdict"], "missing")
        self.assertIsNotNone(probe["error"])

    def test_codex_is_not_installed_when_its_cli_cannot_run(self) -> None:
        """Dispatch is CLI-only, so a dead CLI has to read as an unavailable lane."""

        config = {
            "paths": {
                "status_file": ".orchestrator/ai-status.json",
                "activity_log": "ai-activity-log.jsonl",
                "current_work": "current-work.md",
                "dashboard": "dashboard-bundle.json",
                "claude_mcp_config": ".orchestrator/claude-approval-broker.mcp.json",
            },
            "agents": {},
            "providers": {
                "claude": {},
                "gemini": {},
                "codex": {"delivery_mode": "codex", "codex": {"cli": "/opt/pantheon/bin/codex"}},
                "copilot": {},
            },
        }

        with (
            mock.patch.object(provider_permissions, "_code_cli_info", return_value={}),
            mock.patch.object(provider_permissions, "_workspace_settings", return_value={}),
            # The VS Code extension is present, as it was throughout the outage.
            mock.patch.object(provider_permissions, "_find_extension", return_value=(Path("/ext/openai.chatgpt"), "26.727.40816")),
            mock.patch.object(provider_permissions, "_claude_local_settings", return_value={"permissions": {}}),
            mock.patch.object(provider_permissions, "_gemini_settings", return_value={}),
            mock.patch.object(provider_permissions, "_gemini_auth_ready", return_value=False),
            mock.patch.object(provider_permissions, "_gemini_selected_auth_type", return_value=None),
            mock.patch.object(provider_permissions, "_custom_agents_info", return_value={}),
            mock.patch.object(provider_permissions, "_relevant_extensions", return_value=[]),
            mock.patch.object(
                provider_permissions,
                "desired_workspace_settings",
                return_value={
                    "claudeCode.initialPermissionMode": "acceptEdits",
                    "claudeCode.allowDangerouslySkipPermissions": False,
                    "geminicodeassist.agentYoloMode": False,
                    "github.copilot.chat.backgroundAgent.enabled": False,
                    "github.copilot.chat.cloudAgent.enabled": False,
                    "github.copilot.chat.claudeAgent.enabled": False,
                },
            ),
            mock.patch.object(
                provider_permissions,
                "desired_claude_local_settings",
                return_value={"permissions": {"defaultMode": "acceptEdits"}},
            ),
            mock.patch.object(
                provider_permissions,
                "desired_gemini_settings",
                return_value={
                    "general": {"defaultApprovalMode": "auto_edit"},
                    "security": {
                        "enablePermanentToolApproval": True,
                        "autoAddToPolicyByDefault": True,
                        "disableYoloMode": False,
                    },
                },
            ),
            # The wrapper is still on disk and still executable.
            mock.patch.object(
                provider_permissions,
                "command_exists",
                side_effect=(lambda cmd: "/opt/pantheon/bin/codex" if cmd == "/opt/pantheon/bin/codex" else None),
            ),
            mock.patch.object(
                provider_permissions,
                "cli_probe",
                return_value={"ok": False, "verdict": "missing", "returncode": 1, "error": "Codex CLI binary not found at /x."},
            ),
            mock.patch.object(provider_permissions, "claude_auth_ready", return_value=False),
        ):
            report = provider_permissions.provider_capabilities(config)

        codex_report = report["providers"]["codex"]
        self.assertFalse(codex_report["installed"])
        self.assertFalse(codex_report["local_cli_worker_supported"])
        self.assertFalse(codex_report["supports_auto_approve"])
        self.assertEqual(codex_report["verified"], "unavailable")
        self.assertEqual(codex_report["host_layer"], "VS Code extension")
        self.assertFalse(codex_report["cli_probe"]["ok"])
        # The reason has to reach whoever reads doctor output, not just the bool.
        self.assertTrue(any("is not installed" in note for note in codex_report["notes"]))

    def test_verified_claude_hooks_use_absolute_broker_path(self) -> None:
        expected = str(Path(ROOT) / ".orchestrator" / "permission_broker.py")
        hooks = _verified_claude_hooks()
        for entries in hooks.values():
            command = entries[0]["hooks"][0]["command"]
            self.assertIn(expected, command)
            self.assertTrue(command.startswith("python3 /"))

    def test_toolsearch_is_auto_allowed(self) -> None:
        evaluation = permission_broker.evaluate_tool_request("ToolSearch", {}, {})

        self.assertEqual(evaluation["decision"], "allow")
        self.assertEqual(evaluation["risk_class"], "safe_read")

    def test_taskoutput_is_auto_allowed_as_exact_read_only_tool(self) -> None:
        evaluation = permission_broker.evaluate_tool_request(
            "TaskOutput",
            {"task_id": "byld6bjnj", "block": True, "timeout": 600000},
            {},
        )

        self.assertEqual(evaluation["decision"], "allow")
        self.assertEqual(evaluation["risk_class"], "safe_read")
        self.assertEqual(evaluation["reason"], "TaskOutput is read-only.")

    def test_taskoutput_allow_does_not_broaden_adjacent_permission_classes(self) -> None:
        cases = {
            "unknown": (
                permission_broker.evaluate_tool_request("TaskOutputWrite", {}, {}),
                ("defer", "unknown"),
            ),
            "network": (
                permission_broker.evaluate_tool_request("WebFetch", {"url": "https://example.com"}, {}),
                ("defer", "network"),
            ),
            "bash": (
                permission_broker.evaluate_tool_request("Bash", {"command": "curl https://example.com"}, {}),
                ("defer", "needs_review"),
            ),
            "edit": (
                permission_broker.evaluate_tool_request("Edit", {"file_path": "/tmp/outside.txt"}, {}),
                ("deny", "out_of_workspace"),
            ),
            "agent": (
                permission_broker.evaluate_tool_request(
                    "Agent",
                    {
                        "description": "Implement a fix",
                        "prompt": "Edit the permission broker and update tests.",
                        "subagent_type": "Explore",
                    },
                    {},
                ),
                ("defer", "unknown"),
            ),
        }

        for name, (evaluation, expected) in cases.items():
            with self.subTest(name=name):
                self.assertEqual(
                    (evaluation["decision"], evaluation["risk_class"]),
                    expected,
                )

    def test_read_only_agent_explore_request_is_auto_allowed(self) -> None:
        evaluation = permission_broker.evaluate_tool_request(
            "Agent",
            {
                "description": "Verify KW-04/KW-05/CW-02 routes live",
                "prompt": "Explore the repo, grep route declarations, and report file paths plus line numbers.",
                "subagent_type": "Explore",
            },
            {},
        )

        self.assertEqual(evaluation["decision"], "allow")
        self.assertEqual(evaluation["risk_class"], "safe_read")

    def test_read_only_agent_explore_request_allows_execute_plans_repo_path(self) -> None:
        evaluation = permission_broker.evaluate_tool_request(
            "Agent",
            {
                "description": "Explore execute-plans repo BFF structure",
                "prompt": (
                    "Explore the repository at /home/lupin/code/execute-plans and give me the "
                    "directory tree under src/lib/bff/, existing BFF files, package.json, and "
                    "TypeScript config files. List findings only."
                ),
                "subagent_type": "Explore",
            },
            {},
        )

        self.assertEqual(evaluation["decision"], "allow")
        self.assertEqual(evaluation["risk_class"], "safe_read")

    def test_read_only_agent_explore_request_allows_safe_git_inspection(self) -> None:
        evaluation = permission_broker.evaluate_tool_request(
            "Agent",
            {
                "description": "Deep check task board and push status",
                "prompt": (
                    "Audit the task board. Run `git status` and `git log --oneline -20`, "
                    "then report the current branch state."
                ),
                "subagent_type": "Explore",
            },
            {},
        )

        self.assertEqual(evaluation["decision"], "allow")
        self.assertEqual(evaluation["risk_class"], "safe_read")

    def test_mutating_agent_request_still_requires_review(self) -> None:
        evaluation = permission_broker.evaluate_tool_request(
            "Agent",
            {
                "description": "Implement missing routes",
                "prompt": "Explore the repo and edit the BFF to add the missing endpoints, then update tests.",
                "subagent_type": "Explore",
            },
            {},
        )

        self.assertEqual(evaluation["decision"], "defer")
        self.assertEqual(evaluation["risk_class"], "unknown")

    @pytest.mark.requires_live_env
    def test_edit_allows_configured_execute_plans_workspace_root(self) -> None:
        target_path = str((permission_broker.ROOT / "../execute-plans/src/lib/bff/client.ts").resolve())
        evaluation = permission_broker.evaluate_tool_request(
            "Edit",
            {"file_path": target_path},
            {
                "permission_broker": {
                    "allowed_workspace_roots": ["../execute-plans"],
                }
            },
        )

        self.assertEqual(evaluation["decision"], "allow")
        self.assertEqual(evaluation["risk_class"], "repo_write")

    def test_edit_outside_configured_workspace_roots_is_denied(self) -> None:
        evaluation = permission_broker.evaluate_tool_request(
            "Edit",
            {"file_path": "/tmp/outside.ts"},
            {
                "permission_broker": {
                    "allowed_workspace_roots": ["../execute-plans"],
                }
            },
        )

        self.assertEqual(evaluation["decision"], "deny")
        self.assertEqual(evaluation["risk_class"], "out_of_workspace")

    def test_agent_execute_command_request_still_requires_review(self) -> None:
        evaluation = permission_broker.evaluate_tool_request(
            "Agent",
            {
                "description": "Explore repo and execute command checks",
                "prompt": "Run shell probes and execute commands to inspect package scripts.",
                "subagent_type": "Explore",
            },
            {},
        )

        self.assertEqual(evaluation["decision"], "defer")
        self.assertEqual(evaluation["risk_class"], "unknown")

    def test_workspace_mkdir_is_auto_allowed(self) -> None:
        command = f"mkdir -p {ROOT / 'tmp' / 'worker-artifacts'}"

        self.assertEqual(permission_broker.classify_command(command), "allow")

    def test_module_unittest_is_auto_allowed(self) -> None:
        command = "python3 -m unittest services.execution.test_artifact_loader 2>&1"

        self.assertEqual(permission_broker.classify_command(command), "allow")

    def test_module_pytest_is_auto_allowed(self) -> None:
        command = (
            "python3 -m pytest services/control-plane/governance/test_capital_pool.py "
            "services/control-plane/governance/test_persona_capital_binding.py -v 2>&1 | head -80"
        )

        self.assertEqual(permission_broker.classify_command(command), "allow")

    def test_apt_get_python3_pytest_install_is_auto_allowed(self) -> None:
        command = "apt-get install -y python3-pytest 2>&1 | tail -5"

        self.assertEqual(permission_broker.classify_command(command), "allow")

    def test_python_module_pip_pytest_install_and_verify_is_auto_allowed(self) -> None:
        command = "python3 -m pip install pytest --user --quiet 2>&1 | tail -5 && python3 -m pytest --version"

        self.assertEqual(permission_broker.classify_command(command), "allow")

    def test_python_module_test_dependency_install_and_verify_is_auto_allowed(self) -> None:
        command = (
            "pip install pytest fastapi httpx pydantic --quiet 2>&1 | tail -5 && "
            "python3 -m pytest services/governance/test_governance_api.py -v 2>&1"
        )

        self.assertEqual(permission_broker.classify_command(command), "allow")

    def test_semicolon_split_test_dependency_install_and_verify_is_auto_allowed(self) -> None:
        command = (
            "python3 -m pip install -q fastapi pydantic httpx pytest 2>/dev/null; "
            "python3 -m pytest test_governance_api.py -v 2>&1 | tail -60"
        )

        self.assertEqual(permission_broker.classify_command(command), "allow")

    def test_pip3_anyio_test_dependency_install_is_auto_allowed(self) -> None:
        command = "pip3 install -q fastapi pydantic httpx pytest anyio 2>&1 | tail -5"

        self.assertEqual(permission_broker.classify_command(command), "allow")

    def test_pip3_pytest_install_is_auto_allowed(self) -> None:
        command = "pip3 install pytest -q 2>&1 | tail -3"

        self.assertEqual(permission_broker.classify_command(command), "allow")

    def test_repo_git_add_directory_is_auto_allowed(self) -> None:
        command = "git add services/governance/"

        self.assertEqual(permission_broker.classify_command(command), "allow")

    def test_repo_git_add_then_status_is_auto_allowed(self) -> None:
        command = (
            "git add services/control-plane/bff/read_store.py "
            "services/control-plane/bff/main.py "
            "services/control-plane/bff/test_consultation_surfaces.py && "
            "git status --short"
        )

        self.assertEqual(permission_broker.classify_command(command), "allow")

    def test_git_add_dot_still_requires_review(self) -> None:
        command = "git add ."

        self.assertEqual(permission_broker.classify_command(command), "defer")

    def test_repo_git_commit_with_heredoc_message_is_auto_allowed(self) -> None:
        command = """git commit -m "$(cat <<'EOF'
BP5-SVC-014: realize consultation read surfaces CS-01 to CS-06

Adds the missing consultation BFF surfaces.
EOF
)\""""

        self.assertEqual(permission_broker.classify_command(command), "allow")

    def test_repo_git_add_then_heredoc_commit_with_stderr_merge_is_auto_allowed(self) -> None:
        command = """git add docs/operations/postgres-cutoff-wave3-runbook.md && git commit -m "$(cat <<'EOF'
SVC-BLUEPRINT-POSTGRES-CUTOFF-WAVE3: owner closeout finalization

Add closeout verification section to runbook.

LLM-Agent: Claude
Task-ID: SVC-BLUEPRINT-POSTGRES-CUTOFF-WAVE3
Reviewer: Codex
EOF
)\" 2>&1"""

        self.assertEqual(permission_broker.classify_command(command), "allow")

    def test_repo_git_push_without_force_is_auto_allowed(self) -> None:
        command = "git push origin feature/bp5-svc-014"

        self.assertEqual(permission_broker.classify_command(command), "allow")

    def test_git_submodule_status_is_auto_allowed(self) -> None:
        command = "git submodule status lean 2>/dev/null"

        self.assertEqual(permission_broker.classify_command(command), "allow")

    def test_docker_read_checks_are_auto_allowed(self) -> None:
        command = "docker ps 2>/dev/null | head -5; docker images 2>/dev/null | head -10"

        self.assertEqual(permission_broker.classify_command(command), "allow")

    def test_docker_exec_python_import_probe_is_auto_allowed(self) -> None:
        command = (
            "docker exec pantheon-control-plane-router-1 "
            "python3 -c \"import pytest, fastapi, pydantic, httpx; print('all ok')\" 2>&1"
        )

        self.assertEqual(permission_broker.classify_command(command), "allow")

    def test_docker_compose_config_is_auto_allowed(self) -> None:
        command = "docker compose -f docker-compose.control.yml config --quiet 2>&1"

        self.assertEqual(permission_broker.classify_command(command), "allow")

    def test_docker_compose_config_with_env_file_is_auto_allowed(self) -> None:
        command = (
            "docker compose --env-file env/prod-control.env.example "
            "-f docker-compose.control.yml config --quiet 2>&1"
        )

        self.assertEqual(permission_broker.classify_command(command), "allow")

    def test_docker_compose_config_with_echo_ok_is_auto_allowed(self) -> None:
        command = 'docker compose -f docker-compose.control.yml config --quiet 2>&1 && echo "OK"'

        self.assertEqual(permission_broker.classify_command(command), "allow")

    def test_docker_compose_up_still_requires_review(self) -> None:
        command = "docker compose -f docker-compose.control.yml up -d"

        self.assertEqual(permission_broker.classify_command(command), "defer")

    def test_docker_compose_up_with_echo_ok_still_requires_review(self) -> None:
        command = 'docker compose -f docker-compose.control.yml up -d && echo "OK"'

        self.assertEqual(permission_broker.classify_command(command), "defer")

    def test_docker_compose_config_rejects_option_shaped_file_value(self) -> None:
        command = "docker compose -f --env-file config --quiet"

        self.assertEqual(permission_broker.classify_command(command), "defer")

    def test_mixed_safe_and_mutating_docker_chain_still_requires_review(self) -> None:
        command = "docker ps 2>/dev/null | head -5; docker rm -f pantheon-control-plane-router-1"

        self.assertEqual(permission_broker.classify_command(command), "defer")

    def test_docker_exec_python_write_probe_still_requires_review(self) -> None:
        command = (
            "docker exec pantheon-control-plane-router-1 "
            "python3 -c \"import pathlib; pathlib.Path('/tmp/x').write_text('bad')\" 2>&1"
        )

        self.assertEqual(permission_broker.classify_command(command), "defer")

    def test_package_inventory_probe_is_auto_allowed(self) -> None:
        command = (
            'apt list --installed 2>/dev/null | grep -i pip; '
            'find /usr/local/bin /usr/bin -name "pip*" 2>/dev/null; '
            'find /usr/local/lib /usr/lib -name "pip" -type d 2>/dev/null | head -5'
        )

        self.assertEqual(permission_broker.classify_command(command), "allow")

    def test_other_apt_get_install_still_requires_review(self) -> None:
        command = "apt-get install -y ripgrep 2>&1 | tail -5"

        self.assertEqual(permission_broker.classify_command(command), "defer")

    def test_other_pip_install_still_requires_review(self) -> None:
        command = "python3 -m pip install requests --user --quiet 2>&1 | tail -5"

        self.assertEqual(permission_broker.classify_command(command), "defer")

    def test_non_whitelisted_test_dependency_install_still_requires_review(self) -> None:
        command = "pip install pytest requests --quiet 2>&1 | tail -5 && python3 -m pytest --version"

        self.assertEqual(permission_broker.classify_command(command), "defer")

    def test_npm_test_is_auto_allowed(self) -> None:
        command = "npm test -- --runInBand"

        self.assertEqual(permission_broker.classify_command(command), "allow")

    def test_cargo_test_is_auto_allowed(self) -> None:
        command = "cargo test --lib -- --nocapture"

        self.assertEqual(permission_broker.classify_command(command), "allow")

    def test_go_test_is_auto_allowed(self) -> None:
        command = "go test ./... -run TestApprovalBroker"

        self.assertEqual(permission_broker.classify_command(command), "allow")

    def test_named_smoke_test_is_auto_allowed(self) -> None:
        command = "python3 services/execution/smoke_test_artifact_loader.py 2>&1"

        self.assertEqual(permission_broker.classify_command(command), "allow")

    def test_status_sync_with_quoted_env_value_is_auto_allowed(self) -> None:
        command = (
            'AI_NAME=Claude REVIEW_NOTES_ZH="審查通過：全部測試通過。" '
            'python3 scripts/ai_status.py approve EX-001 "Review approved by Claude."'
        )

        self.assertEqual(permission_broker.classify_command(command), "allow")

    def test_status_sync_with_absolute_workspace_path_is_auto_allowed(self) -> None:
        command = (
            f'AI_NAME=Claude python3 {ROOT / "scripts" / "ai_status.py"} '
            'progress EV-002 "Resubmitting for review." 2>&1'
        )

        self.assertEqual(permission_broker.classify_command(command), "allow")

    def test_status_sync_help_via_cd_is_auto_allowed(self) -> None:
        command = f"cd {ROOT} && python3 scripts/ai_status.py --help 2>&1 | head -40"

        self.assertEqual(permission_broker.classify_command(command), "allow")

    def test_status_sync_shell_wrapper_via_cd_is_auto_allowed(self) -> None:
        command = f"cd {ROOT} && bash scripts/ai-status.sh sync"

        self.assertEqual(permission_broker.classify_command(command), "allow")

    def test_permission_broker_uses_provider_specific_rule_default_mode(self) -> None:
        config = {
            "providers": {
                "claude2": {
                    "delivery_mode": "claude_cli",
                    "approval": {"rule_default_mode": "auto"},
                }
            }
        }

        with mock.patch.dict(os.environ, {"ORCH_PROVIDER": "claude2"}, clear=False):
            evaluation = permission_broker.evaluate_tool_request("Read", {}, config)

        self.assertEqual(evaluation["policy_default_mode"], "auto")

    def test_provider_capabilities_include_custom_claude_cli_provider(self) -> None:
        config = {
            "paths": {
                "status_file": ".orchestrator/ai-status.json",
                "activity_log": "ai-activity-log.jsonl",
                "current_work": "current-work.md",
                "dashboard": "dashboard-bundle.json",
                "claude_mcp_config": ".orchestrator/claude-approval-broker.mcp.json",
            },
            "agents": {},
            "providers": {
                "claude": {
                    "delivery_mode": "claude_cli",
                    "runtime": {"cli": "claude"},
                },
                "claude2": {
                    "delivery_mode": "claude_cli",
                    "runtime": {"cli": "claude", "home": "~/.claude2"},
                },
                "gemini": {},
                "codex": {},
                "copilot": {},
            },
        }

        def fake_find_extension(prefix: str) -> tuple[Path | None, str | None]:
            if prefix == "anthropic.claude-code":
                return Path("/tmp/anthropic.claude-code-2.1.118"), "2.1.118"
            return None, None

        def fake_claude_auth_ready(binary: str | None, *, env: dict[str, str] | None = None) -> bool:
            home = str((env or {}).get("HOME") or "")
            return bool(binary) and home.endswith(".claude2")

        with (
            mock.patch.object(provider_permissions, "_code_cli_info", return_value={}),
            mock.patch.object(provider_permissions, "_workspace_settings", return_value={}),
            mock.patch.object(provider_permissions, "_find_extension", side_effect=fake_find_extension),
            mock.patch.object(provider_permissions, "_claude_local_settings", return_value={"permissions": {"defaultMode": "acceptEdits"}}),
            mock.patch.object(provider_permissions, "_gemini_settings", return_value={}),
            mock.patch.object(provider_permissions, "_custom_agents_info", return_value={}),
            mock.patch.object(provider_permissions, "_relevant_extensions", return_value=[]),
            mock.patch.object(
                provider_permissions,
                "desired_workspace_settings",
                return_value={
                    "claudeCode.initialPermissionMode": "acceptEdits",
                    "claudeCode.allowDangerouslySkipPermissions": False,
                    "geminicodeassist.agentYoloMode": False,
                    "github.copilot.chat.backgroundAgent.enabled": False,
                    "github.copilot.chat.cloudAgent.enabled": False,
                    "github.copilot.chat.claudeAgent.enabled": False,
                },
            ),
            mock.patch.object(
                provider_permissions,
                "desired_claude_local_settings",
                return_value={"permissions": {"defaultMode": "acceptEdits"}},
            ),
            mock.patch.object(
                provider_permissions,
                "desired_gemini_settings",
                return_value={
                    "general": {"defaultApprovalMode": "auto_edit"},
                    "security": {
                        "enablePermanentToolApproval": True,
                        "autoAddToPolicyByDefault": True,
                        "disableYoloMode": False,
                    },
                },
            ),
            mock.patch.object(
                provider_permissions,
                "command_exists",
                side_effect=lambda cmd: "/usr/bin/claude" if cmd == "claude" else None,
            ),
            mock.patch.object(
                provider_runtime,
                "command_exists",
                side_effect=lambda cmd: "/usr/bin/claude" if cmd == "claude" else None,
            ),
            mock.patch.object(
                provider_permissions,
                "cli_probe",
                return_value={"ok": True, "verdict": "ran", "returncode": 0, "error": None},
            ),
            mock.patch.object(provider_permissions, "claude_auth_ready", side_effect=fake_claude_auth_ready),
        ):
            report = provider_permissions.provider_capabilities(config)

        self.assertIn("claude2", report["providers"])
        self.assertNotIn("helper", report["providers"])
        self.assertTrue(report["providers"]["claude2"]["auth_ready"])
        self.assertTrue(report["providers"]["claude2"]["supports_auto_approve"])
        self.assertEqual(report["providers"]["claude2"]["paths"]["home"], os.path.expanduser("~/.claude2"))

    def test_provider_capabilities_include_custom_gemini_provider(self) -> None:
        config = {
            "paths": {
                "status_file": ".orchestrator/ai-status.json",
                "activity_log": "ai-activity-log.jsonl",
                "current_work": "current-work.md",
                "dashboard": "dashboard-bundle.json",
                "claude_mcp_config": ".orchestrator/claude-approval-broker.mcp.json",
            },
            "agents": {},
            "providers": {
                "gemini": {
                    "delivery_mode": "gemini",
                    "gemini": {"cli": "gemini"},
                },
                "gemini2": {
                    "delivery_mode": "gemini",
                    "gemini": {
                        "cli": "gemini",
                        "config_home": "~/.gemini2",
                        "model": "gemini-2.5-flash-lite",
                        "env": {"GOOGLE_CLOUD_PROJECT": "gemini2-project"},
                    },
                },
                "claude": {},
                "codex": {},
                "copilot": {},
            },
        }

        def fake_find_extension(prefix: str) -> tuple[Path | None, str | None]:
            if prefix == "google.geminicodeassist":
                return Path("/tmp/google.geminicodeassist-2.79.0"), "2.79.0"
            return None, None

        with (
            mock.patch.object(provider_permissions, "_code_cli_info", return_value={}),
            mock.patch.object(provider_permissions, "_workspace_settings", return_value={"geminicodeassist.agentYoloMode": False}),
            mock.patch.object(provider_permissions, "_find_extension", side_effect=fake_find_extension),
            mock.patch.object(provider_permissions, "_claude_local_settings", return_value={"permissions": {}}),
            mock.patch.object(
                provider_permissions,
                "_gemini_settings",
                return_value={
                    "general": {"defaultApprovalMode": "auto_edit"},
                    "security": {
                        "enablePermanentToolApproval": True,
                        "autoAddToPolicyByDefault": True,
                        "disableYoloMode": False,
                        "auth": {"selectedType": "oauth-personal"},
                    },
                },
            ),
            mock.patch.object(provider_permissions, "_gemini_auth_ready", return_value=True),
            mock.patch.object(provider_permissions, "_gemini_selected_auth_type", return_value="oauth-personal"),
            mock.patch.object(provider_permissions, "_custom_agents_info", return_value={}),
            mock.patch.object(provider_permissions, "_relevant_extensions", return_value=[]),
            mock.patch.object(
                provider_permissions,
                "desired_workspace_settings",
                return_value={
                    "claudeCode.initialPermissionMode": "acceptEdits",
                    "claudeCode.allowDangerouslySkipPermissions": False,
                    "geminicodeassist.agentYoloMode": False,
                    "github.copilot.chat.backgroundAgent.enabled": False,
                    "github.copilot.chat.cloudAgent.enabled": False,
                    "github.copilot.chat.claudeAgent.enabled": False,
                },
            ),
            mock.patch.object(provider_permissions, "desired_claude_local_settings", return_value={"permissions": {"defaultMode": "acceptEdits"}}),
            mock.patch.object(
                provider_permissions,
                "desired_gemini_settings",
                return_value={
                    "general": {"defaultApprovalMode": "auto_edit"},
                    "security": {
                        "enablePermanentToolApproval": True,
                        "autoAddToPolicyByDefault": True,
                        "disableYoloMode": False,
                        "auth": {"selectedType": "oauth-personal"},
                    },
                },
            ),
            mock.patch.object(provider_permissions, "command_exists", side_effect=lambda cmd: "/usr/bin/gemini" if cmd == "gemini" else None),
            mock.patch.object(provider_runtime, "command_exists", side_effect=lambda cmd: "/usr/bin/gemini" if cmd == "gemini" else None),
            mock.patch.object(
                provider_permissions,
                "cli_probe",
                return_value={"ok": True, "verdict": "ran", "returncode": 0, "error": None},
            ),
            mock.patch.object(provider_permissions, "claude_auth_ready", return_value=False),
        ):
            report = provider_permissions.provider_capabilities(config)

        self.assertIn("gemini2", report["providers"])
        self.assertNotIn("helper", report["providers"])
        self.assertTrue(report["providers"]["gemini2"]["auth_ready"])
        self.assertTrue(report["providers"]["gemini2"]["supports_auto_approve"])
        self.assertEqual(report["providers"]["gemini2"]["paths"]["binary"], "/usr/bin/gemini")
        self.assertEqual(report["providers"]["gemini2"]["paths"]["home"], os.path.expanduser("~/.gemini2"))
        self.assertEqual(report["providers"]["gemini2"]["selected_model"], "gemini-2.5-flash-lite")
        self.assertEqual(report["providers"]["gemini2"]["settings"]["gemini.model"], "gemini-2.5-flash-lite")
        self.assertEqual(report["providers"]["gemini2"]["settings"]["env.GOOGLE_CLOUD_PROJECT"], "gemini2-project")

    def test_force_push_is_denied(self) -> None:
        command = "git push --force origin HEAD"

        self.assertEqual(permission_broker.classify_command(command), "deny")

    def test_finalize_commit_sequence_is_denied_for_immutable_approved_head(self) -> None:
        command = (
            "git add ai-status.json ai-activity-log.jsonl current-work.md && "
            "git commit -m \"BG-006 finalize\""
        )
        config = {"agents": {"claude": {"display_name": "Claude"}}}
        runtime_state = {
            "workers": {
                "run-123": {
                    "task_id": "BG-006",
                    "request_snapshot": {"reason": "owned_finalize_dispatch"},
                }
            }
        }
        status_state = {
            "tasks": [
                {
                    "id": "BG-006",
                    "owner": "Claude",
                    "reviewer": "Codex",
                    "status": "review_approved",
                }
            ]
        }

        with (
            mock.patch.dict(
                permission_broker.os.environ,
                {"ORCH_RUN_ID": "run-123", "ORCH_TASK_ID": "BG-006", "ORCH_AGENT_ID": "claude"},
                clear=False,
            ),
            mock.patch.object(permission_broker, "load_runtime_state", return_value=runtime_state),
            mock.patch.object(permission_broker, "load_status", return_value=status_state),
        ):
            evaluation = permission_broker.evaluate_tool_request("Bash", {"command": command}, config)

        self.assertEqual(evaluation["decision"], "deny")
        self.assertEqual(evaluation["risk_class"], "immutable_review_head")
        self.assertIn("BG-006", evaluation["reason"])

    def test_finalize_heredoc_commit_sequence_with_stderr_merge_is_denied(self) -> None:
        command = """git add docs/operations/postgres-cutoff-wave3-runbook.md && git commit -m "$(cat <<'EOF'
SVC-BLUEPRINT-POSTGRES-CUTOFF-WAVE3: owner closeout finalization

LLM-Agent: Claude
Task-ID: SVC-BLUEPRINT-POSTGRES-CUTOFF-WAVE3
Reviewer: Codex
EOF
)\" 2>&1"""
        config = {"agents": {"claude": {"display_name": "Claude"}}}
        runtime_state = {
            "workers": {
                "run-123": {
                    "task_id": "SVC-BLUEPRINT-POSTGRES-CUTOFF-WAVE3",
                    "request_snapshot": {"reason": "owned_finalize_dispatch"},
                }
            }
        }
        status_state = {
            "tasks": [
                {
                    "id": "SVC-BLUEPRINT-POSTGRES-CUTOFF-WAVE3",
                    "owner": "Claude",
                    "reviewer": "Codex",
                    "status": "review_approved",
                }
            ]
        }

        with (
            mock.patch.dict(
                permission_broker.os.environ,
                {
                    "ORCH_RUN_ID": "run-123",
                    "ORCH_TASK_ID": "SVC-BLUEPRINT-POSTGRES-CUTOFF-WAVE3",
                    "ORCH_AGENT_ID": "claude",
                },
                clear=False,
            ),
            mock.patch.object(permission_broker, "load_runtime_state", return_value=runtime_state),
            mock.patch.object(permission_broker, "load_status", return_value=status_state),
        ):
            evaluation = permission_broker.evaluate_tool_request("Bash", {"command": command}, config)

        self.assertEqual(evaluation["decision"], "deny")
        self.assertEqual(evaluation["risk_class"], "immutable_review_head")
        self.assertIn("SVC-BLUEPRINT-POSTGRES-CUTOFF-WAVE3", evaluation["reason"])

    def test_non_finalize_commit_follows_safe_bash_classification(self) -> None:
        command = "git add ai-status.json && git commit -m \"BG-006 finalize\""

        with (
            mock.patch.dict(
                permission_broker.os.environ,
                {"ORCH_RUN_ID": "run-123", "ORCH_TASK_ID": "BG-006", "ORCH_AGENT_ID": "claude"},
                clear=False,
            ),
            mock.patch.object(permission_broker, "load_runtime_state", return_value={}),
            mock.patch.object(permission_broker, "load_status", return_value={"tasks": []}),
        ):
            evaluation = permission_broker.evaluate_tool_request("Bash", {"command": command}, {})

        self.assertEqual(evaluation["decision"], "allow")
        self.assertEqual(evaluation["risk_class"], "safe_bash")

    def _evaluate_during_finalize_dispatch(self, command: str) -> dict[str, object]:
        config = {"agents": {"claude": {"display_name": "Claude"}}}
        runtime_state = {
            "workers": {
                "run-123": {
                    "task_id": "BG-006",
                    "request_snapshot": {"reason": "owned_finalize_dispatch"},
                }
            }
        }
        status_state = {
            "tasks": [
                {
                    "id": "BG-006",
                    "owner": "Claude",
                    "reviewer": "Codex",
                    "status": "review_approved",
                }
            ]
        }

        with (
            mock.patch.dict(
                permission_broker.os.environ,
                {"ORCH_RUN_ID": "run-123", "ORCH_TASK_ID": "BG-006", "ORCH_AGENT_ID": "claude"},
                clear=False,
            ),
            mock.patch.object(permission_broker, "load_runtime_state", return_value=runtime_state),
            mock.patch.object(permission_broker, "load_status", return_value=status_state),
        ):
            return permission_broker.evaluate_tool_request("Bash", {"command": command}, config)

    def test_finalize_direct_verification_commands_are_denied_for_immutable_approved_head(self) -> None:
        verification_commands = [
            "uv run pytest",
            "uv run pytest .orchestrator/test_watch_events.py -q",
            "uv run --python 3.12 pytest .orchestrator/test_provider_permissions.py",
            "uv run --frozen -q pytest",
            "uv run python -m pytest .orchestrator/test_watch_events.py",
            "PYTHONPATH=. uv run pytest",
            "pytest",
            "python3 -m pytest services/test_foo.py -v",
            "python3 -m unittest discover",
            "uv run ruff check .",
            "mypy services/",
            "npm test",
            "npm --prefix apps/web run test",
            "npm --prefix apps/web run build",
            "npm --prefix apps/web run lint",
            "npm --prefix apps/web run typecheck",
            "npm --prefix apps/web run test:e2e",
            "npm --prefix apps/web exec vitest run",
            "npx playwright test",
            "git status --short && uv run pytest",
        ]

        for command in verification_commands:
            with self.subTest(command=command):
                evaluation = self._evaluate_during_finalize_dispatch(command)

                self.assertEqual(evaluation["decision"], "deny")
                self.assertEqual(evaluation["risk_class"], "immutable_review_head")
                self.assertIn("BG-006", evaluation["reason"])
                self.assertIn("immutable", evaluation["reason"])

    def test_finalize_receipt_reads_stay_allowed_during_finalize(self) -> None:
        """The closeout toolkit is read-only, so the deny must not reach it."""
        safe_commands = [
            "git status --short",
            "git log -n 5 --oneline",
            "git show --stat HEAD",
            "cat docs/evidence/receipt.json",
            "head -n 20 ci.log",
            "tail -n 30 verification-summary.txt",
            "uv run python -c \"import json; print(json.load(open('docs/evidence/receipt.json'))['head_sha'])\"",
            "uv run --with pytest python -c \"print('receipt ok')\"",
            "python3 scripts/ai_status.py show BG-006",
            "npm --prefix apps/web run --silent",
        ]

        for command in safe_commands:
            with self.subTest(command=command):
                evaluation = self._evaluate_during_finalize_dispatch(command)

                self.assertNotEqual(evaluation["decision"], "deny")
                self.assertNotEqual(evaluation["risk_class"], "immutable_review_head")

    def test_verification_outside_finalize_dispatch_is_not_denied(self) -> None:
        """Implementation workers still run their tests; only finalize is read-only."""
        with (
            mock.patch.dict(
                permission_broker.os.environ,
                {"ORCH_RUN_ID": "run-123", "ORCH_TASK_ID": "BG-006", "ORCH_AGENT_ID": "claude"},
                clear=False,
            ),
            mock.patch.object(permission_broker, "load_runtime_state", return_value={}),
            mock.patch.object(permission_broker, "load_status", return_value={"tasks": []}),
        ):
            evaluation = permission_broker.evaluate_tool_request("Bash", {"command": "uv run pytest"}, {})

        self.assertNotEqual(evaluation["decision"], "deny")
        self.assertNotEqual(evaluation["risk_class"], "immutable_review_head")

    def test_finalize_verification_deny_is_bounded_to_direct_invocations(self) -> None:
        """Document the boundary: wrapped and piped forms are the prompt's job.

        The broker recognises the canonical direct invocations only. Shell `-c`
        strings, pipelines and unknown runners deliberately fall through to the
        normal classification -- the finalize dispatch prompt and
        `.orchestrator/skills/task-closeout-finalization.md` carry the full ban.
        """
        out_of_scope_commands = [
            "bash -c 'uv run pytest'",
            "uv run pytest 2>&1 | tail -50",
            "./scripts/run_verification.sh",
        ]

        for command in out_of_scope_commands:
            with self.subTest(command=command):
                evaluation = self._evaluate_during_finalize_dispatch(command)

                self.assertNotEqual(evaluation["risk_class"], "immutable_review_head")


class AgentPRCreationIsDeniedTests(unittest.TestCase):
    """`gh pr create` belongs to ReviewBus, not to agents.

    ReviewBus bases task PRs on the branch workflow target; an agent that runs
    `gh pr create` chooses its own --base and can route work straight at the
    promotion target, bypassing dev CI.
    """

    def _evaluate(self, command: str) -> dict:
        with (
            mock.patch.object(permission_broker, "load_runtime_state", return_value={}),
            mock.patch.object(permission_broker, "load_status", return_value={"tasks": []}),
        ):
            return permission_broker.evaluate_tool_request("Bash", {"command": command}, {})

    def test_agent_gh_pr_create_is_denied(self) -> None:
        for command in (
            "gh pr create --base dev --head task/ODP-X-001 --title t --body b",
            "gh pr create --base main --head task/ODP-X-001 --title t --body b",
            "gh pr create --fill",
        ):
            with self.subTest(command=command):
                evaluation = self._evaluate(command)
                self.assertEqual(evaluation["decision"], "deny")
                self.assertEqual(evaluation["risk_class"], "destructive_bash")

    def test_neighbouring_gh_commands_are_unaffected(self) -> None:
        evaluation = self._evaluate("gh issue comment 12 --body hello")

        self.assertEqual(evaluation["decision"], "allow")
        self.assertEqual(evaluation["risk_class"], "safe_bash")

    def test_claude_policy_denies_pr_creation_and_does_not_allow_it(self) -> None:
        policy = provider_permissions._verified_claude_policy({})

        # `allow` wins over `deny` in desired_claude_local_settings, so the rule
        # only takes effect if it is absent from the allow list.
        self.assertNotIn("Bash(gh pr create *)", policy["allow"])
        self.assertIn("Bash(gh pr create *)", policy["deny"])

    def test_deny_rule_survives_merge_into_local_settings(self) -> None:
        merged = provider_permissions.desired_claude_local_settings({}, {"permissions": {"allow": [], "ask": [], "deny": []}})

        self.assertIn("Bash(gh pr create *)", merged["permissions"]["deny"])
        self.assertNotIn("Bash(gh pr create *)", merged["permissions"]["allow"])


class HighImpactCommandsNeedApprovalTests(unittest.TestCase):
    """A high-impact command is never allowed because of what surrounds it.

    Every command here is only classified, never executed.
    """

    WRAPPINGS = (
        "{}",
        "cd /tmp/work && {}",
        "echo ready && {}",
        "git status --short; {}",
        "git status --short\n{}",
        "false || {}",
        "{} 2>&1 | tail -5",
        "printf y | {}",
        "GH_TOKEN=x FOO='a b' {}",
        "cd /tmp/work && FOO=1 {} && echo done",
        "env FOO=1 {}",
        "timeout 60 {}",
        "if true; then {}; fi",
        "({})",
        "echo \"$({})\"",
        "echo \"at `date`\" && {}",
        "bash -lc '{}'",
    )

    DEFERRED = (
        "gh pr merge 12 --squash --auto",
        "gh -R owner/repo pr merge 12",
        "gh workflow run deploy.yml --ref dev",
        "gh run rerun 123 --failed",
        "gh api -X POST repos/o/r/actions/workflows/deploy.yml/dispatches -f ref=dev",
        "gh api --method PUT repos/o/r/pulls/12/merge",
        "gcloud run deploy api --image x --region asia-east1",
        "gcloud --project demo run services update api --no-traffic",
        "gcloud run services delete list",
        "gcloud run jobs execute seed --wait",
        "gcloud beta builds submit .",
        "gcloud projects add-iam-policy-binding demo --member x --role y",
        "rm -rf build",
        "rm -fr build",
        "rm -r -f build",
        "rm --recursive --force build",
        "/bin/rm -Rf build",
        "git push origin dev",
        "git push origin main",
        "git push origin seed-dev-data-backfill",
        "git push origin HEAD:dev",
        "git push -u origin HEAD:refs/heads/main",
        "git push origin 68185e66:seed-dev-data-backfill",
        "git push origin task/X-1 HEAD:dev",
        "git -C /tmp/work push origin dev",
        # The target is not in the command, so it cannot be cleared here.
        "git push",
        "git push origin",
        "git push -u origin HEAD",
        "git push origin $BRANCH",
        "git push origin refs/heads/*:refs/heads/*",
    )

    DENIED = (
        "gh pr create --base dev --fill",
        "gh pr close 12",
        "gh pr merge 12 --delete-branch",
        "gh pr merge 12 -d",
        "gh pr merge 12 --delete-branch=true",
        "gh api -X DELETE repos/o/r/git/refs/heads/x",
        "gh api --method=DELETE repos/o/r/git/refs/heads/x",
        "git push --force origin task/X-1",
        "git push --force-with-lease=task/X-1:abc origin task/X-1",
        "git push -fu origin task/X-1",
        "git push origin +HEAD:dev",
        "git push origin --delete task/X-1",
        "git push -d origin task/X-1",
        "git push origin :task/X-1",
        "git -C /tmp/work push --force origin task/X-1",
        "rm -rf /",
        "rm -rf /*",
        "git reset --hard HEAD~1",
        "git checkout -- a.txt",
        "sudo ls",
    )

    ALLOWED = (
        "git push origin task/X-1",
        "git push -u origin fix/seed-dev-orders",
        "git push origin HEAD:refs/heads/task/X-1",
        "git push origin HEAD:fix/dev",
        "gh pr view 12 --json state",
        "gh pr checks 12",
        "gh run view 123 --log-failed",
        "gh workflow list",
        "gh api repos/o/r/pulls/12",
        "gh api repos/o/r/pulls/12/merge",
        "gh api -X GET repos/o/r/git/refs/heads/dev",
        "gcloud run services describe update --region asia-east1",
        "gcloud run services list --format=json",
        "gcloud logging read severity=ERROR --limit 5",
        "gcloud auth print-access-token",
        "gcloud config get-value project",
        "gcloud deploy releases list",
        "find . -name sudo",
        "command -v sudo",
        "gcloud run deploy --help",
        "rm -f build.log",
        "rm -r build",
        "uv run pytest .orchestrator/test_provider_permissions.py",
        "./delivery_toolchain/git/task_finalize.sh X-1",
    )

    def _assert_decision(self, command: str, expected: str) -> None:
        self.assertEqual(permission_broker.classify_command(command), expected)
        with (
            mock.patch.object(permission_broker, "load_runtime_state", return_value={}),
            mock.patch.object(permission_broker, "load_status", return_value={"tasks": []}),
        ):
            evaluation = permission_broker.evaluate_tool_request("Bash", {"command": command}, {})
        self.assertEqual(evaluation["decision"], expected)

    def _assert_in_every_wrapping(self, commands: tuple[str, ...], expected: str) -> None:
        for command in commands:
            for wrapping in self.WRAPPINGS:
                wrapped = wrapping.format(command)
                with self.subTest(command=wrapped):
                    self._assert_decision(wrapped, expected)

    def test_high_impact_commands_are_deferred_in_every_position(self) -> None:
        self._assert_in_every_wrapping(self.DEFERRED, "defer")

    def test_denied_commands_stay_denied_in_every_position(self) -> None:
        self._assert_in_every_wrapping(self.DENIED, "deny")

    def test_ordinary_commands_stay_allowed_in_every_position(self) -> None:
        self._assert_in_every_wrapping(self.ALLOWED, "allow")

    def test_deny_outranks_defer_whatever_the_order(self) -> None:
        self._assert_decision("git push origin dev && gh pr create --fill", "deny")
        self._assert_decision("gh pr create --fill; git push origin dev", "deny")

    def test_status_command_does_not_clear_what_follows_it(self) -> None:
        self._assert_decision("bash scripts/ai-status.sh sync && gh pr merge 12", "defer")

    def test_commands_run_through_xargs_find_and_heredoc_are_checked(self) -> None:
        for command in (
            "ls -d build* | xargs -n 1 rm -rf",
            "find . -name git -exec rm -rf {} +",
            "bash <<'EOF'\ngh pr merge 12\nEOF",
            "timeout 60 bash <<'EOF'\ngh pr merge 12\nEOF",
            "cat <<EOF\\n$(gh pr merge 12)\\nEOF",
            "trap 'rm -rf \"$tmp\"' EXIT",
        ):
            with self.subTest(command=command):
                self._assert_decision(command, "defer")

    def test_mentioning_a_high_impact_command_is_not_running_it(self) -> None:
        for command in (
            "rg -n 'gh pr merge|rm -rf' docs",
            'echo "next: gh pr merge 12; git push origin dev"',
            "gh issue comment 12 --body 'then && gcloud run deploy api'",
            "echo ok # gh pr merge 12",
            "cat > note.md <<'EOF'\ngit push origin dev\nrm -rf build\nEOF\ngit status",
            "git commit -m \"$(cat <<'EOF'\nX-1: say \"no\" to it\n\ngit push origin dev\nEOF\n)\"",
        ):
            with self.subTest(command=command):
                self._assert_decision(command, "allow")


if __name__ == "__main__":
    unittest.main()
