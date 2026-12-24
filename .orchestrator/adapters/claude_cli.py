from __future__ import annotations

import json
import os
from pathlib import Path

from common import (
    ROOT,
    claude_auth_ready,
    claude_login_launchable,
    claude_model_selection_args,
    config_path,
    delivery_workspace_root,
    load_json,
    shell_quote,
)
from provider_runtime import (
    claude_runtime_env,
    configured_provider_binary,
    inbox_fallback_enabled,
    provider_key,
    provider_section,
)

from adapters.base import DeliveryCapability, DeliveryRequest, DeliveryResult
from adapters.file_inbox import FileInboxAdapter

# A slot held back for one of these reasons is not missing a login, so the
# inbox fallback meant for a missing login does not apply: an inbox run would
# leave the slot looking ready to a capability report taken earlier, and the
# supervisor would requeue the same wake-up into the inbox again. The probe and
# the launch report the same reason and leave the slot to the existing
# unavailable flow. The wording stays clear of the words the supervisor reads
# for another lifecycle: "slot" (a capacity wait that keeps the wake-up
# pending, auto_dispatch_block_is_temporary_capacity), and "auth", "inbox",
# "auto-deliver", "config" and "invalid" (account_pool_runtime_state).
LOGIN_RECORD_HELD_BACK = (
    "Claude CLI is held back because its login-copy record could not be read or written; "
    "it stays unavailable until that record works"
)
LOGIN_STATUS_UNANSWERED = (
    "Claude CLI is held back because its login status check did not answer; "
    "it stays unavailable until that check answers"
)


def _login_held_back(env: dict[str, str], *, ready: bool) -> str | None:
    """Why a slot with a usable CLI must not start, though its login is not missing.

    `ready` is `claude_auth_ready()` on `env`. Only a launch passes True, and
    then also takes the launch gate, which records a dropped login copy.
    """
    if ready:
        return None if claude_login_launchable(env) else LOGIN_RECORD_HELD_BACK
    if getattr(env, "login_unsettled", False):
        return LOGIN_RECORD_HELD_BACK
    if getattr(env, "login_status_unanswered", False):
        return LOGIN_STATUS_UNANSWERED
    return None


def _broker_mcp_config(path: Path, *, approval_wait_seconds: float) -> str:
    """The MCP config at `path` as inline JSON a waiting approval can rely on.

    The CLI starts MCP servers in the worker's cwd, so the relative broker path
    names whatever that worktree holds: nothing in another repository, an older
    broker on an older branch. Once `--permission-prompt-tool` names the broker,
    a broker that does not start ends the whole run with exit 1 at the first
    prompt. The worker must therefore get the broker of the checkout launching it.

    The CLI also aborts a stdio tool call after 30 silent minutes, sooner than
    the broker stops waiting. The per-server `timeout` raises that limit, with a
    minute to spare so that the broker's own timeout answers first.
    """
    document = load_json(path, default={})
    for server in document.get("mcpServers", {}).values():
        server["args"] = [str(ROOT / arg) if (ROOT / arg).is_file() else arg for arg in server.get("args", [])]
        server["timeout"] = int((approval_wait_seconds + 60) * 1000)
    return json.dumps(document)


class ClaudeCLIAdapter(FileInboxAdapter):
    name = "claude_cli"

    def capability(self, agent_id: str, *, provider_id: str | None = None) -> DeliveryCapability:
        provider_id = provider_key(self.config, default="claude", agent_id=agent_id, provider_id=provider_id)
        cli = configured_provider_binary(
            self.config, provider_id=provider_id, section="runtime", default="claude"
        )
        env = claude_runtime_env(self.config, provider_id)
        auth_ready = claude_auth_ready(cli, env=env)
        if cli and auth_ready:
            return DeliveryCapability(
                adapter=self.name,
                supported=True,
                requires_manual_confirmation=False,
                can_auto_deliver=True,
                can_auto_approve_edits=True,
                delivery_mode="claude_cli",
                verified="verified",
                host="Claude Code CLI",
                notes="Uses non-interactive Claude CLI sessions with the local approval broker hooks.",
            )
        # The read-only probe sees only an unreadable record; one that cannot
        # be written shows up when deliver() tries to record.
        held_back = _login_held_back(env, ready=False) if cli else None
        if held_back:
            return DeliveryCapability(
                adapter=self.name,
                supported=True,
                requires_manual_confirmation=False,
                can_auto_deliver=False,
                can_auto_approve_edits=False,
                delivery_mode="claude_cli",
                verified="partial",
                host="Claude Code CLI",
                notes=f"{held_back}.",
            )
        missing_reason = "Claude CLI is not installed" if not cli else "Claude CLI is installed but not authenticated"
        if not inbox_fallback_enabled(self.config, default="claude", provider_id=provider_id):
            return DeliveryCapability(
                adapter=self.name,
                supported=bool(cli),
                requires_manual_confirmation=False,
                can_auto_deliver=False,
                can_auto_approve_edits=False,
                delivery_mode="claude_cli",
                verified="partial" if cli else "unavailable",
                host="Claude Code CLI",
                notes=f"{missing_reason}; inbox fallback is disabled for this provider.",
            )
        fallback = super().capability(agent_id)
        return DeliveryCapability(
            adapter=self.name,
            supported=fallback.supported,
            requires_manual_confirmation=True,
            can_auto_deliver=False,
            can_auto_approve_edits=fallback.can_auto_approve_edits,
            delivery_mode="file_inbox",
            verified="partial",
            host="Claude Code CLI + inbox fallback",
            notes=f"{missing_reason}, so delivery falls back to the workspace inbox path.",
        )

    def deliver(self, request: DeliveryRequest) -> DeliveryResult:
        provider_id = provider_key(
            self.config, default="claude", agent_id=request.agent_id, provider_id=request.provider
        )
        cli = configured_provider_binary(
            self.config, provider_id=provider_id, section="runtime", default="claude"
        )
        env = claude_runtime_env(self.config, provider_id)
        # Same offline rule as capability(): no token refresh happens here. The
        # CLI renews its own login during the one run launched below, so a
        # copy of that login the env dropped is recorded first. A slot that
        # cannot record it, whose token could not be settled, or whose login
        # status check did not answer starts nothing and fails explicitly
        # whatever the inbox policy says.
        auth_ready = claude_auth_ready(cli, env=env)
        held_back = _login_held_back(env, ready=auth_ready) if cli else None
        if held_back:
            return DeliveryResult(
                ok=False,
                adapter=self.name,
                mode="claude_cli",
                target=request.agent_id,
                auto_delivered=False,
                manual_confirmation_required=False,
                error=f"{held_back}.",
                notes=f"{held_back}.",
            )
        if not cli or not auth_ready:
            state = "unavailable" if not cli else "not authenticated"
            if not inbox_fallback_enabled(self.config, default="claude", provider_id=provider_id):
                reason = f"Claude CLI is {state}; inbox fallback is disabled for this provider."
                return DeliveryResult(
                    ok=False,
                    adapter=self.name,
                    mode="claude_cli",
                    target=request.agent_id,
                    auto_delivered=False,
                    manual_confirmation_required=False,
                    error=reason,
                    notes=reason,
                )
            result = super().deliver(request)
            result.adapter = self.name
            result.mode = "file_inbox"
            result.notes = f"{result.notes}. Claude CLI is {state}, so inbox fallback was used."
            return result

        runtime = provider_section(
            self.config, provider_id=provider_id, section="runtime", default="claude"
        )
        workspace_root = delivery_workspace_root(self.config, request.metadata)
        output_format = runtime.get("output_format", "stream-json")
        command = [
            # `cli` is this same `runtime.cli` value already resolved to an
            # absolute path by command_exists; preferring the raw config string
            # threw that resolution away. The worker is spawned with cwd set to
            # its workspace, so a relative argv[0] like `.orchestrator/bin/claude`
            # resolved only while that workspace happened to be the pantheon
            # checkout. Every cross-repository worker died on it -- observed
            # 2026-08-19T07:35:38Z finalizing DPF-GOV-001 from the
            # oday-data-platform worktree: FileNotFoundError on
            # '.orchestrator/bin/claude'. `deliver` has already returned the
            # inbox fallback when `cli` is falsy, so it is set by this point.
            cli,
            "-p",
            request.message,
            "--output-format",
            output_format,
        ]
        if output_format == "stream-json":
            command.append("--verbose")
        if runtime.get("include_hook_events", True):
            command.append("--include-hook-events")
        command.extend(claude_model_selection_args(runtime))

        provider_info = (
            (self.provider_capabilities or {}).get("providers", {}).get(provider_id)
            or (self.provider_capabilities or {}).get("providers", {}).get("claude", {})
        )
        if runtime.get("enable_auto_mode_if_supported", True) and provider_info.get("supports_auto_approve"):
            command.extend(["--permission-mode", runtime.get("auto_permission_mode", "auto")])
        else:
            command.extend(["--permission-mode", runtime.get("permission_mode", "acceptEdits")])

        permission_prompt_tool = runtime.get("permission_prompt_tool")
        if runtime.get("mcp_config"):
            mcp_config = config_path(self.config, "claude_mcp_config")
            if permission_prompt_tool:
                broker = provider_section(self.config, provider_id=provider_id, section="broker", default="claude")
                mcp_config = _broker_mcp_config(
                    mcp_config, approval_wait_seconds=float(broker.get("approval_wait_seconds", 3600))
                )
            command.extend(["--mcp-config", str(mcp_config)])
        if permission_prompt_tool:
            command.extend(["--permission-prompt-tool", permission_prompt_tool])

        env.update(
            {
                "ORCH_CONTEXT_FILES": "\n".join(request.context_files),
                "ORCH_TARGET_FILES": "\n".join(request.target_files),
            }
        )
        return self.spawn_cli_delivery(
            request,
            provider_id=provider_id,
            mode="claude_cli",
            display_name=request.agent_id,
            command=command,
            notes="Claude CLI wake-up started in the background.",
            workspace_root=workspace_root,
            env_overrides=env,
            # `env` is complete. The worker env starts from os.environ, which
            # must not bring back a profile directory or token that
            # claude_runtime_env() dropped as not belonging to this slot.
            remove_env=tuple(key for key in os.environ if key not in env),
            metadata={
                "shell_command": shell_quote(command),
            },
        )
