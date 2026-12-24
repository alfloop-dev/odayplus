#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

THIS_DIR = Path(__file__).resolve().parent
if str(THIS_DIR) not in sys.path:
    sys.path.insert(0, str(THIS_DIR))

from approval_queue import consume_resume_override, create_approval, wait_for_decision
from common import (
    ROOT,
    anchor_config_paths,
    authoritative_status_root,
    load_config,
    load_config_for_status_root,
    write_activity_log,
)
from permission_broker import evaluate_tool_request
from provider_runtime import claude_approval_provider, provider_config

SERVER_NAME = "orchestrator_approval_broker"
TOOL_NAME = "approval_prompt"


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Minimal MCP server for Claude permission prompts.")
    parser.add_argument("--config", default=".orchestrator/config.json")
    return parser.parse_args()


def read_message() -> dict[str, Any] | None:
    """Return the next client message, or None once stdin closes.

    MCP stdio carries one JSON message per line. A line that is not a message
    has no id to answer, so it is reported on stderr and skipped.
    """
    for line in sys.stdin.buffer:
        if not line.strip():
            continue
        try:
            message = json.loads(line)
        except ValueError as error:
            print(f"Ignored invalid JSON on stdin: {error}", file=sys.stderr)
            continue
        if isinstance(message, dict):
            return message
        print("Ignored a JSON value on stdin that is not a message object.", file=sys.stderr)
    return None


def write_message(payload: dict[str, Any]) -> None:
    # json.dumps escapes newlines inside strings, so one message is one line.
    sys.stdout.buffer.write(json.dumps(payload, ensure_ascii=False).encode("utf-8") + b"\n")
    sys.stdout.buffer.flush()


def text_result(payload: dict[str, Any]) -> dict[str, Any]:
    return {
        "content": [
            {
                "type": "text",
                "text": json.dumps(payload, ensure_ascii=False),
            }
        ]
    }


def resolve_broker_config(config_path: str) -> dict[str, Any]:
    """Load the config whose approval queue is authoritative for this process.

    The MCP server is launched with a workspace-relative ``--config`` path, so
    the config it finds depends on the CLI's cwd rather than on which fleet owns
    the worker. ``PANTHEON_STATUS_ROOT`` is the supervisor's own declaration of
    that fleet, so it decides which queue this server enqueues into and waits
    on. Falls back to ``--config`` when the environment names no usable root.
    """
    status_root = authoritative_status_root()
    if status_root is None:
        return anchor_config_paths(load_config(config_path), ROOT)
    if status_root == ROOT:
        return anchor_config_paths(load_config(config_path), ROOT)
    return load_config_for_status_root(status_root)


def approval_context() -> dict[str, Any]:
    return {
        "worker_run_id": os.environ.get("ORCH_RUN_ID"),
        "task_id": os.environ.get("ORCH_TASK_ID"),
        "agent_id": os.environ.get("ORCH_AGENT_ID"),
    }


def handle_tool_call(config: dict[str, Any], args: dict[str, Any]) -> dict[str, Any]:
    tool_name = args.get("tool_name") or args.get("toolName")
    tool_input = args.get("input") or args.get("tool_input") or args.get("toolInput") or {}
    decision = evaluate_tool_request(str(tool_name or ""), tool_input, config)
    context = approval_context()
    provider_id = claude_approval_provider(config)

    timeout = float(
        provider_config(config, provider_id)
        .get("broker", {})
        .get("approval_wait_seconds", 3600)
    )
    expires_at = (
        datetime.now(UTC) + timedelta(seconds=timeout)
    ).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    # Reaching this MCP entrypoint means Claude CLI already escalated the call
    # for approval, so Bash requests never auto-allow here even when the broker
    # classifies them as allow. Policy denies still reject immediately, while
    # read-only tools and in-workspace edits keep auto-allowing.
    if decision["decision"] == "allow" and tool_name != "Bash":
        write_activity_log(
            config,
            {
                "type": "approval_auto_allow",
                "provider": provider_id,
                "task_id": context.get("task_id"),
                "message": f"Auto-approved {tool_name}",
                "worker_run_id": context.get("worker_run_id"),
                "tool_name": tool_name,
            },
        )
        return text_result({"behavior": "allow", "updatedInput": tool_input})

    if decision["decision"] == "deny":
        write_activity_log(
            config,
            {
                "type": "approval_auto_deny",
                "provider": provider_id,
                "task_id": context.get("task_id"),
                "message": f"Auto-denied {tool_name}",
                "worker_run_id": context.get("worker_run_id"),
                "tool_name": tool_name,
            },
        )
        return text_result({"behavior": "deny", "message": decision["reason"]})

    approval = create_approval(
        config,
        {
            "provider": provider_id,
            "task_id": context.get("task_id"),
            "worker_run_id": context.get("worker_run_id"),
            "agent_id": context.get("agent_id"),
            "session_id": os.environ.get("ORCH_SESSION_ID"),
            "tool_use_id": args.get("tool_use_id") or args.get("toolUseId"),
            "tool_name": tool_name,
            "tool_input": tool_input,
            "risk_class": decision["risk_class"],
            "suggested_rule": decision.get("suggested_rule"),
            "expires_at": expires_at,
            "request_payload": args,
            "broker_decision": decision,
        },
    )
    resolved = wait_for_decision(config, approval["approval_id"], timeout_seconds=timeout)
    if resolved.get("decision") == "allow":
        # Answering is this approval's one use. The PostToolUse hook cannot
        # retire it: it matches on a session id this request never carries.
        consume_resume_override(config, approval_id=approval["approval_id"], reason=f"{TOOL_NAME}:{tool_name}")
        return text_result({"behavior": "allow", "updatedInput": tool_input})
    message = resolved.get("note") or "Approval was denied or timed out."
    return text_result({"behavior": "deny", "message": message})


def main() -> int:
    args = parse_args()
    config = resolve_broker_config(args.config)
    while True:
        message = read_message()
        if message is None:
            return 0
        method = message.get("method")
        if "id" not in message and method != "exit":
            # A notification; JSON-RPC forbids answering it.
            continue
        if method == "initialize":
            write_message(
                {
                    "jsonrpc": "2.0",
                    "id": message.get("id"),
                    "result": {
                        "protocolVersion": "2024-11-05",
                        "capabilities": {"tools": {}},
                        "serverInfo": {"name": SERVER_NAME, "version": "0.1.0"},
                    },
                }
            )
            continue
        if method == "ping":
            write_message({"jsonrpc": "2.0", "id": message.get("id"), "result": {}})
            continue
        if method == "tools/list":
            write_message(
                {
                    "jsonrpc": "2.0",
                    "id": message.get("id"),
                    "result": {
                        "tools": [
                            {
                                "name": TOOL_NAME,
                                "description": "Decide whether Claude may proceed with a permission-requiring tool call.",
                                "inputSchema": {
                                    "type": "object",
                                    "properties": {
                                        "tool_name": {"type": "string"},
                                        "input": {"type": "object"},
                                    },
                                    "required": ["tool_name", "input"],
                                },
                            }
                        ]
                    },
                }
            )
            continue
        if method == "tools/call":
            params = message.get("params", {})
            if params.get("name") != TOOL_NAME:
                write_message(
                    {
                        "jsonrpc": "2.0",
                        "id": message.get("id"),
                        "error": {"code": -32601, "message": f"Unknown tool {params.get('name')}"},
                    }
                )
                continue
            result = handle_tool_call(config, params.get("arguments", {}))
            write_message({"jsonrpc": "2.0", "id": message.get("id"), "result": result})
            continue
        if method == "shutdown":
            write_message({"jsonrpc": "2.0", "id": message.get("id"), "result": {}})
            continue
        if method == "exit":
            return 0
        write_message(
            {
                "jsonrpc": "2.0",
                "id": message.get("id"),
                "error": {"code": -32601, "message": f"Unsupported method: {method}"},
            }
        )


if __name__ == "__main__":
    raise SystemExit(main())
