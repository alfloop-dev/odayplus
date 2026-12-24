#!/usr/bin/env python3
from __future__ import annotations

import argparse
import fnmatch
import json
import os
import re
import shlex
import sys
from pathlib import Path
from typing import Any

THIS_DIR = Path(__file__).resolve().parent
if str(THIS_DIR) not in sys.path:
    sys.path.insert(0, str(THIS_DIR))

from approval_queue import (
    approval_signature,
    consume_resume_override,
    create_approval,
    find_resume_override,
)
from common import (
    ROOT,
    anchor_config_paths,
    authoritative_status_root,
    config_path,
    load_config,
    load_config_for_status_root,
    load_json,
    load_status,
    normalize_agent_id,
    repo_root_for_config,
    utc_now,
    write_activity_log,
    write_json,
)
from provider_permissions import CLAUDE_LOCAL_SETTINGS_PATH, _verified_claude_policy
from provider_runtime import claude_approval_provider as _approval_provider
from provider_runtime import provider_config
from runtime_state import load_approval_state, load_runtime_state

SAFE_BASH_PATTERNS = [
    re.compile(r"^pwd$"),
    re.compile(r"^echo(\s|$)"),
    re.compile(r"^printf(\s|$)"),
    re.compile(r"^ls(\s|$)"),
    re.compile(r"^find(\s|$)"),
    re.compile(r"^grep(\s|$)"),
    re.compile(r"^rg(\s|$)"),
    re.compile(r"^cat(\s|$)"),
    re.compile(r"^sed(\s|$)"),
    re.compile(r"^head(\s|$)"),
    re.compile(r"^tail(\s|$)"),
    re.compile(r"^wc(\s|$)"),
    re.compile(r"^sort(\s|$)"),
    re.compile(r"^uniq(\s|$)"),
    re.compile(r"^awk(\s|$)"),
    re.compile(r"^jq(\s|$)"),
    re.compile(r"^ps(\s|$)"),
    re.compile(r"^pgrep(\s|$)"),
    re.compile(r"^which(\s|$)"),
    re.compile(r"^type(\s|$)"),
    re.compile(r"^date(\s|$)"),
    re.compile(r"^sleep(\s|$)"),
    re.compile(r"^git status(\s|$)"),
    re.compile(r"^git diff(\s|$)"),
    re.compile(r"^git show(\s|$)"),
    re.compile(r"^git log(\s|$)"),
    re.compile(r"^git branch(\s|$)"),
    re.compile(r"^git push(\s|$)"),
    re.compile(r"^git submodule status(\s|$)"),
    re.compile(r"^git -C .+ (status|diff|show|log|remote -v|submodule status)(\s|$)"),
    re.compile(r"^gh issue comment(\s|$)"),
    re.compile(r"^git remote -v$"),
    re.compile(r"^git -C .+ (add|commit|push|remote set-url|submodule|rm)"),
    re.compile(r"^git rm(\s|$)"),
    re.compile(r"^python3 scripts/ai_status\.py(\s|$)"),
    re.compile(r"^python3 -m unittest(\s|$)"),
    re.compile(r"^cd .+ && python3 -m unittest(\s|$)"),
    re.compile(r"^python3 -m unittest discover(\s|$)"),
    re.compile(r"^cd .+ && python3 -m unittest discover(\s|$)"),
    re.compile(r"^python3 -m pytest(\s|$)"),
    re.compile(r"^cd .+ && python3 -m pytest(\s|$)"),
    re.compile(r"^pytest(\s|$)"),
    re.compile(r"^cd .+ && pytest(\s|$)"),
    re.compile(r"^apt(?:-get)? install(?:\s+-\S+)*\s+python3-pytest(?=\s|$)"),
    re.compile(r"^npm test(\s|$)"),
    re.compile(r"^cd .+ && npm test(\s|$)"),
    re.compile(r"^npm run test(\s|$)"),
    re.compile(r"^cd .+ && npm run test(\s|$)"),
    re.compile(r"^cargo test(\s|$)"),
    re.compile(r"^cd .+ && cargo test(\s|$)"),
    re.compile(r"^go test(\s|$)"),
    re.compile(r"^cd .+ && go test(\s|$)"),
    re.compile(r"^python3 -m py_compile(\s|$)"),
    re.compile(r"^cd .+ && python3 -m py_compile(\s|$)"),
    re.compile(r"^python3 (?:[A-Za-z0-9_./-]+/)?smoke_test\.py(?:\s|$)"),
    re.compile(r"^python3 (?:[A-Za-z0-9_./-]*/)?smoke_test[A-Za-z0-9_./-]*\.py(?:\s|$)"),
    re.compile(r"^cd .+ && python3 smoke_test\.py(?:\s|$)"),
    re.compile(r"^cd .+ && python3 (?:[A-Za-z0-9_./-]*/)?smoke_test[A-Za-z0-9_./-]*\.py(?:\s|$)"),
    re.compile(r"^python3 \.orchestrator/approval_queue\.py(\s|$)"),
    re.compile(r"^python3 \.orchestrator/doctor\.py(\s|$)"),
    re.compile(r"^python3 \.orchestrator/supervisor\.py(\s|$)"),
    re.compile(r"^nohup python3 \.orchestrator/supervisor\.py"),
    re.compile(r"^nohup python3 -m http\.server"),
    re.compile(r"^fuser \d+"),
    re.compile(r"^lsof -i:"),
    re.compile(r"^lsof -iTCP:"),
    re.compile(r"^kill \d+"),
    re.compile(r"^pkill(\s|$)"),
    # Dashboard server
    re.compile(r"^(?:(?:[A-Za-z_][A-Za-z0-9_]*=\S+)\s+)*bash\s+(?:\S+/)?scripts/launch-docs-site\.sh"),
    re.compile(r"^(?:(?:[A-Za-z_][A-Za-z0-9_]*=\S+)\s+)*bash\s+(?:\S+/)?scripts/run-dashboard\.sh"),
    re.compile(r"^(?:(?:[A-Za-z_][A-Za-z0-9_]*=\S+)\s+)*python3\s+(?:\S+/)?scripts/dashboard_server\.py"),
    re.compile(r"^nohup\s+(?:(?:[A-Za-z_][A-Za-z0-9_]*=\S+)\s+)*bash\s+(?:\S+/)?scripts/launch-docs-site\.sh"),
    # Cloudflared tunnel
    re.compile(r"^bash\s+(?:\S+/)?scripts/start_dashboard_tunnel\.sh"),
    re.compile(r"^cloudflared\s+tunnel"),
    re.compile(r"^tmux\s+(new-session|kill-session|attach|capture-pane|ls)"),
    # Misc dev tools
    re.compile(r"^node(\s|$)"),
    re.compile(r"^npx(\s|$)"),
    re.compile(r"^curl\s+-[fsS]"),  # safe read-only curl (no -o write)
    re.compile(r"^ss\s+"),
    re.compile(r"^netstat\s+"),
]
DEFER_BASH_PATTERNS = [
    re.compile(r"^git (add|commit|remote set-url|submodule)(\s|$)"),
    re.compile(r"^(curl|wget)(\s|$)"),
    re.compile(r"^(apt|apt-get)(\s|$)"),
    re.compile(r"^npm install(\s|$)"),
    re.compile(r"^python3\s+-m\s+pip install(\s|$)"),
    re.compile(r"^pip install(\s|$)"),
    re.compile(r"^pip3 install(\s|$)"),
    re.compile(r"^docker(\s|$)"),
]
DENY_BASH_PATTERNS = [
    # Task PRs are opened by ReviewBus (github_bus.upsert_review_pr), which
    # bases them on the branch workflow target. An agent running `gh pr create`
    # picks its own --base and can route work straight at the promotion target,
    # bypassing dev CI. ReviewBus itself shells out directly and never reaches
    # this broker, so denying here closes the bypass without disabling it.
    re.compile(r"^gh pr create(\s|$)"),
    re.compile(r"^git reset --hard"),
    re.compile(r"^git checkout --(\s|$)"),
    re.compile(r"^git push(?:\s|$).*?(?:--force(?:-with-lease)?|-f|--mirror|--delete|--all|--tags|--prune|--atomic)(?:\s|$)"),
    # The line above denies destroying a published ref via git. `gh` reaches the
    # same repository over the API and was not covered, so the same capability
    # stayed open through a different tool. On 2026-08-20 PR #822 was closed at
    # 08:48:23Z and its head branch `single-runtime-release-0d1603cf` deleted at
    # 08:58:57Z -- two deliberate steps, ten minutes apart, by the shared
    # `ajoe734` account, with no matching command in any worker log and no code
    # path in this repository that closes a PR or deletes a remote branch. The
    # actor was never identified; what is certain is that this was the only
    # unguarded route to it. Deny the capability rather than one spelling of it.
    re.compile(r"^gh pr close(\s|$)"),
    re.compile(r"^gh pr(?:\s|$).*?--delete-branch(?:\s|$)"),
    re.compile(r"^gh api(?:\s|$).*?(?:-X\s*DELETE|--method[\s=]\s*DELETE)(?:\s|$)"),
    re.compile(r"^gh repo delete(\s|$)"),
    re.compile(r"^gh release delete(\s|$)"),
    re.compile(r"^sudo(\s|$)"),
    re.compile(r"^rm -rf /\*?$"),
    re.compile(r"^chmod 777(\s|$)"),
]

# A push that lands here starts CI/CD or changes what other tasks build on.
# dev/main/master match delivery_toolchain/git/worker_commit.py.
PROTECTED_PUSH_BRANCHES = {"dev", "main", "master", "seed-dev-data-backfill"}
GIT_PUSH_DENIED_FLAGS = {
    "--force",
    "--force-with-lease",
    "--mirror",
    "--delete",
    "--all",
    "--branches",
    "--tags",
    "--prune",
    "--atomic",
}
GIT_PUSH_VALUE_FLAGS = {"-o", "--push-option", "--receive-pack", "--exec", "--repo"}
GIT_GLOBAL_VALUE_FLAGS = {"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--exec-path", "--config-env"}
GH_REPO_FLAGS = {"-R", "--repo"}
GH_API_HIGH_IMPACT = re.compile(
    r"/dispatches\b|/merges?$|/rerun|/git/refs\b|mergePullRequest|enablePullRequestAutoMerge|enqueuePullRequest"
)
GH_API_WRITE_FLAG = re.compile(r"^(?:-X|--method|-f|-F|--field|--raw-field|--input)")
GCLOUD_VALUE_FLAGS = {
    "--project",
    "--region",
    "--zone",
    "--location",
    "--account",
    "--configuration",
    "--format",
    "--filter",
    "--impersonate-service-account",
    "--verbosity",
}
# gcloud has too many mutating verbs to list, so the read-only ones are listed
# and the first verb decides: `services delete list` is a delete.
GCLOUD_READ_VERB = re.compile(
    r"^(?:(?:list|describe|get|print|search|read)(?:-[a-z-]+)?|tail|log|info|version|help|access|ls|cat|du|hash)$"
)
GCLOUD_CHANGE_VERB = re.compile(
    r"^(?:deploy|submit|create|delete|update|set|unset|add|remove|execute|run|patch|replace|import|export|restore"
    r"|enable|disable|start|stop|restart|resume|pause|cancel|cp|mv|rm|rsync|publish|pull|call|ssh|scp)(?:-[a-z-]+)?$"
)

SHELL_PLAIN_TEXT = re.compile(r"[^\\$`\"'#<>&;|()\s]+")
SHELL_DOUBLE_QUOTED_TEXT = re.compile(r"[^\\$`\"]+")
SHELL_REDIRECT = re.compile(r"&>>?|<<<|<<-|<<|<&|<>|<|>>|>&|>\||>")
SHELL_QUOTED_WORD = re.compile(r"[ \t]*['\"\\]")
SHELL_NAMES = {"bash", "sh", "zsh", "dash"}
# These run the command given in their own arguments.
COMMAND_WRAPPERS = {
    "env",
    "command",
    "exec",
    "nohup",
    "nice",
    "setsid",
    "stdbuf",
    "timeout",
    "time",
    "xargs",
}
WRAPPER_VALUE_FLAGS = {"-a", "-C", "-d", "-E", "-I", "-k", "-L", "-n", "-P", "-s", "-u"}
FIND_EXEC_FLAGS = {"-exec", "-execdir", "-ok", "-okdir"}
SHELL_KEYWORDS = {"if", "then", "elif", "else", "do", "while", "until", "!", "{", "time"}

SAFE_TOOLS = {
    "Read",
    "Grep",
    "Glob",
    "LS",
    "Task",
    "TaskOutput",
    "TodoRead",
    "TodoWrite",
    "ReadNotebook",
    "ToolSearch",
}
EDIT_TOOLS = {"Edit", "MultiEdit", "Write"}
NETWORK_TOOLS = {"WebFetch", "WebSearch"}
SAFE_AGENT_SUBAGENT_TYPES = {"explore", "review"}
SAFE_AGENT_MARKERS = (
    "verify",
    "find",
    "confirm",
    "locate",
    "report",
    "read",
    "grep",
    "search",
    "inspect",
    "check",
    "audit",
    "review",
    "explore",
    "list",
    "summarize",
)
UNSAFE_AGENT_MARKERS = (
    "edit",
    "write",
    "modify",
    "change",
    "create",
    "delete",
    "remove",
    "rename",
    "move",
    "commit",
    "push",
    "apply patch",
    "implement",
    "fix",
    "refactor",
    "generate",
    "add ",
    "update",
    "execute command",
    "execute commands",
    "execute shell",
    "execute bash",
    "execute script",
    "execute tests",
    "run ",
    "launch",
)
SAFE_AGENT_RUN_PATTERNS = (
    re.compile(r"(?:^|[/\s])run\.(?:py|ts|js)\b"),
    re.compile(r"\brun\s+`?git\s+status\b"),
    re.compile(r"\brun\s+`?git\s+log\b"),
    re.compile(r"\brun\s+`?git\s+diff\b"),
    re.compile(r"\brun\s+`?git\s+show\b"),
    re.compile(r"\brun\s+`?git\s+branch\b"),
    re.compile(r"\brun\s+`?git\s+remote\s+-v\b"),
    re.compile(r"\brun\s+`?rg\b"),
    re.compile(r"\brun\s+`?grep\b"),
    re.compile(r"\brun\s+`?find\b"),
    re.compile(r"\brun\s+`?ls\b"),
    re.compile(r"\brun\s+`?cat\b"),
    re.compile(r"\brun\s+`?sed\b"),
    re.compile(r"\brun\s+`?head\b"),
    re.compile(r"\brun\s+`?tail\b"),
    re.compile(r"\brun\s+`?wc\b"),
)

UNSAFE_PYTHON_ONE_LINER_MARKERS = (
    ".write(",
    "write_text(",
    "write_bytes(",
    "append(",
    "unlink(",
    "rmdir(",
    "mkdir(",
    "rename(",
    "replace(",
    "chmod(",
    "chown(",
    "subprocess",
    "os.system",
    "requests.",
    "urllib.",
    "socket.",
)

STATUS_SYNC_BASH_PATTERNS = (
    re.compile(r"^(?:(?:[A-Za-z_][A-Za-z0-9_]*=\S+)\s+)*(?:bash\s+)?scripts/ai-status\.sh(?:\s|$)"),
    re.compile(r"^(?:(?:[A-Za-z_][A-Za-z0-9_]*=\S+)\s+)*python3\s+scripts/ai_status\.py(?:\s|$)"),
    re.compile(r"^cd\s+.+\s+&&\s+(?:(?:[A-Za-z_][A-Za-z0-9_]*=\S+)\s+)*python3\s+scripts/ai_status\.py(?:\s|$)"),
    re.compile(r"^cd\s+.+\s+&&\s+(?:(?:[A-Za-z_][A-Za-z0-9_]*=\S+)\s+)*(?:bash\s+)?scripts/ai-status\.sh(?:\s|$)"),
)

SAFE_PYTEST_VERIFY_PATTERNS = (
    re.compile(r"^python3 -m pytest(\s|$)"),
    re.compile(r"^pytest(\s|$)"),
    re.compile(r"^pip3? show pytest(\s|$)"),
)

FINALIZE_DISPATCH_REASON = "owned_finalize_dispatch"
FINALIZE_GIT_MESSAGE_FLAGS = {"-m", "--message"}
FINALIZE_GIT_ALLOWED_COMMIT_FLAGS = {"--amend", *FINALIZE_GIT_MESSAGE_FLAGS}

# Verification runners this repo actually uses. A finalize worker reads the
# approved head's receipts instead of rerunning any of them.
FINALIZE_DENIED_VERIFICATION_TOOLS = {"pytest", "ruff", "mypy", "eslint", "vitest", "jest", "playwright"}
FINALIZE_DENIED_PYTHON_MODULES = {"pytest", "unittest", "ruff", "mypy"}
FINALIZE_DENIED_NPM_SCRIPTS = {"test", "build", "lint", "typecheck", "e2e"}
FINALIZE_NPM_LOCATION_FLAGS = {"--prefix", "-C", "--workspace", "-w"}
FINALIZE_UV_RUN_VALUE_FLAGS = {"--python", "-p", "--with", "--directory", "--project", "--package", "--extra"}
FINALIZE_UV_RUN_BOOLEAN_FLAGS = {"--frozen", "--locked", "--no-sync", "--no-project", "--isolated", "--offline", "-q", "--quiet"}


def _matches_workspace_script(path_token: str, relative_path: str) -> bool:
    candidate = Path(path_token)
    expected = ROOT / relative_path
    try:
        resolved = candidate.resolve(strict=False) if candidate.is_absolute() else (ROOT / candidate).resolve(strict=False)
    except OSError:
        return False
    return resolved == expected.resolve(strict=False)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Deterministic permission broker for Claude hooks and local approval broker flows.")
    subparsers = parser.add_subparsers(dest="command", required=True)

    classify = subparsers.add_parser("classify", help="Classify a shell command as allow/defer/deny.")
    classify.add_argument("shell_command")

    evaluate = subparsers.add_parser("evaluate", help="Evaluate a Claude tool request.")
    evaluate.add_argument("tool_name")
    evaluate.add_argument("tool_input_json")

    hook = subparsers.add_parser("hook", help="Handle a Claude hook event.")
    hook.add_argument("event_name")

    log_hook = subparsers.add_parser("log-hook", help="Backward-compatible logging-only hook entrypoint.")
    log_hook.add_argument("event_name")

    remember = subparsers.add_parser("remember", help="Persist a suggested allow/deny rule into .claude/settings.local.json.")
    remember.add_argument("decision", choices=["allow", "deny", "ask"])
    remember.add_argument("rule")

    subparsers.add_parser("print-policy", help="Print the deterministic Claude permission policy as JSON.")
    return parser.parse_args()


def hook_payload() -> dict[str, Any]:
    raw = sys.stdin.read().strip()
    if not raw:
        return {}
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return {"raw": raw}


def classify_command(shell_command: str) -> str:
    # The safe patterns below only look at how the string starts, so every
    # command it would run is checked for deny and high impact before them.
    commands = _executed_commands(shell_command)
    decisions = {_high_impact_decision(command) for command in commands}
    candidates = [shell_command, *(" ".join(command) for command in commands)]
    if "deny" in decisions or any(
        pattern.search(candidate) for pattern in DENY_BASH_PATTERNS for candidate in candidates
    ):
        return "deny"
    if "defer" in decisions:
        return "defer"
    if _is_safe_status_sync_command(shell_command):
        return "allow"
    if _is_safe_python_one_liner(shell_command):
        return "allow"
    if _is_safe_docker_command(shell_command):
        return "allow"
    if _is_safe_package_inventory_command(shell_command):
        return "allow"
    if _is_safe_pytest_install_command(shell_command):
        return "allow"
    if _is_safe_git_stage_flow_command(shell_command):
        return "allow"
    if _is_safe_git_commit_command(shell_command):
        return "allow"
    if _is_safe_git_push_command(shell_command):
        return "allow"
    if _is_safe_workspace_mkdir_command(shell_command):
        return "allow"
    for pattern in SAFE_BASH_PATTERNS:
        if pattern.search(shell_command):
            return "allow"
    for pattern in DEFER_BASH_PATTERNS:
        if pattern.search(shell_command):
            return "defer"
    # Default: allow anything not explicitly denied or deferred.
    # settings.local.json has Bash(*) in the allow list; this aligns the broker.
    return "allow"


def _parse_shell(text: str, index: int = 0, closer: str = "") -> tuple[list[list[str]], int]:
    """Split shell text into the word lists of the commands it would run.

    Quoting decides what is a command: an operator inside quotes, a comment, or
    a heredoc body is data, while `$(...)` runs even inside double quotes and
    unquoted heredocs. Substitutions stay in the surrounding word as `$()`, so a caller can tell
    that part of the word is unknown. Redirections are dropped. Returns the
    commands and the index after `closer`.
    """
    commands: list[list[str]] = []
    nested: list[list[str]] = []
    words: list[str] = []
    word: str | None = None
    redirect = ""
    heredocs: list[tuple[str, bool, bool]] = []
    literal_body = False
    line_start = 0
    depth = 0
    in_double = False

    def end_word() -> None:
        nonlocal word, redirect
        if word is None:
            return
        if redirect.startswith("<<") and redirect != "<<<":
            heredocs.append((word, redirect == "<<-", literal_body))
        elif not redirect:
            words.append(word)
        word, redirect = None, ""

    def end_command() -> None:
        nonlocal words, redirect
        end_word()
        redirect = ""
        if words:
            commands.append(words)
        words = []

    while index < len(text):
        char = text[index]
        plain = (SHELL_DOUBLE_QUOTED_TEXT if in_double else SHELL_PLAIN_TEXT).match(text, index)
        if plain:
            word = (word or "") + plain.group(0)
            index = plain.end()
        elif char == closer and depth == 0 and not in_double:
            index += 1
            break
        elif char == "\\":
            if text[index + 1 : index + 2] != "\n":
                word = (word or "") + text[index + 1 : index + 2]
            index += 2
        elif text.startswith("$(", index) or char == "`":
            opener = "$(" if char == "$" else "`"
            inner, index = _parse_shell(text, index + len(opener), ")" if char == "$" else "`")
            nested.extend(inner)
            word = (word or "") + "$()"
        elif char == '"':
            in_double = not in_double
            word = word or ""
            index += 1
        elif in_double:
            word = (word or "") + char
            index += 1
        elif char == "'":
            end = text.find("'", index + 1)
            end = len(text) if end < 0 else end
            word = (word or "") + text[index + 1 : end]
            index = end + 1
        elif char == "#" and word is None:
            end = text.find("\n", index)
            index = len(text) if end < 0 else end
        elif char in "<>" or text.startswith("&>", index):
            if word is not None and word.isdigit():
                word = None
            end_word()
            operator = SHELL_REDIRECT.match(text, index)
            redirect = operator.group(0) if operator else char
            index += len(redirect)
            literal_body = bool(SHELL_QUOTED_WORD.match(text, index))
        elif char == "\n":
            end_command()
            index += 1
            runs_input = any(Path(item).name in SHELL_NAMES for command in commands[line_start:] for item in command)
            for delimiter, strip_tabs, literal in heredocs:
                body: list[str] = []
                while index < len(text):
                    end = text.find("\n", index)
                    end = len(text) if end < 0 else end
                    line = text[index:end]
                    index = end + 1
                    if (line.lstrip("\t") if strip_tabs else line) == delimiter:
                        break
                    body.append(line)
                if runs_input:
                    nested.extend(_parse_shell("\n".join(body))[0])
                elif not literal:
                    # The shell expands substitutions here, as in double quotes.
                    nested.extend(_parse_shell('"' + "\n".join(body).replace('"', "") + '"')[0])
            heredocs = []
            line_start = len(commands)
        elif char in ";&|()":
            depth += {"(": 1, ")": -1}.get(char, 0)
            end_command()
            index += 1
        elif char.isspace():
            end_word()
            index += 1
        else:
            word = (word or "") + char
            index += 1
    end_command()
    return commands + nested, index


def _executed_commands(shell_command: str) -> list[list[str]]:
    """The commands a shell string runs, without prefixes or wrappers."""
    return [command for words in _parse_shell(shell_command)[0] for command in _unwrap_command(words)]


def _unwrap_command(words: list[str]) -> list[list[str]]:
    while words and (words[0] in SHELL_KEYWORDS or re.match(r"^[A-Za-z_][A-Za-z0-9_]*\+?=", words[0])):
        words = words[1:]
    if not words:
        return []
    name, args = Path(words[0]).name, words[1:]
    if name in COMMAND_WRAPPERS and not (name == "command" and args[:1] in (["-v"], ["-V"])):
        args = _strip_leading_flags(args, WRAPPER_VALUE_FLAGS)
        return _unwrap_command(args[1:] if name == "timeout" else args)
    if name == "find":
        starts = [index + 1 for index, arg in enumerate(args) if arg in FIND_EXEC_FLAGS]
        return [[name, *args], *(command for start in starts for command in _unwrap_command(args[start:]))]
    if name in SHELL_NAMES:
        flag = next((index for index, arg in enumerate(args) if re.match(r"^-[a-z]*c[a-z]*$", arg)), None)
        if flag is not None:
            return _executed_commands(" ".join(args[flag + 1 : flag + 2]))
    if name == "eval":
        return _executed_commands(" ".join(args))
    if name == "trap":
        return _executed_commands(" ".join(args[:1]))
    if name == "git":
        args = _strip_leading_flags(args, GIT_GLOBAL_VALUE_FLAGS)
    if name == "gh":
        args = _without_flags(args, GH_REPO_FLAGS)
    return [[name, *args]]


def _strip_leading_flags(args: list[str], value_flags: set[str]) -> list[str]:
    while args and args[0].startswith("-"):
        args = args[2:] if args[0] in value_flags else args[1:]
    return args


def _without_flags(args: list[str], value_flags: set[str]) -> list[str]:
    """Drop the given flags together with their values."""
    kept: list[str] = []
    skip = False
    for arg in args:
        if skip or arg in value_flags:
            skip = not skip
        elif arg.split("=", 1)[0] not in value_flags:
            kept.append(arg)
    return kept


def _has_short_flag(args: list[str], letters: str) -> bool:
    return any(re.match(rf"^-[A-Za-z]*[{letters}]", arg) for arg in args)


def _high_impact_decision(command: list[str]) -> str | None:
    """`deny`, `defer`, or None when the command is not a high-impact one."""
    name, args = command[0], command[1:]
    if name == "rm":
        recursive = "--recursive" in args or _has_short_flag(args, "rR")
        return "defer" if recursive and ("--force" in args or _has_short_flag(args, "f")) else None
    if name == "git":
        return _git_push_decision(args[1:]) if args[:1] == ["push"] else None
    if name not in {"gh", "gcloud"}:
        return None
    # `--help` only prints, unless it is the value of the flag before it.
    if args[-1:] == ["--help"] and not (len(args) > 1 and args[-2].startswith("-")):
        return None
    if name == "gcloud":
        path = [arg for arg in _without_flags(args, GCLOUD_VALUE_FLAGS) if not arg.startswith("-")]
        if path[:1] in (["alpha"], ["beta"]):
            path = path[1:]
        for position, arg in enumerate(path):
            if GCLOUD_READ_VERB.match(arg):
                return None
            # The first word is a group even when it reads like a verb: `run`, `deploy`.
            if position and GCLOUD_CHANGE_VERB.match(arg):
                return "defer"
        return "defer" if path else None
    verb = [arg for arg in args if not arg.startswith("-")][:2]
    if verb == ["pr", "merge"]:
        return "deny" if "--delete-branch=true" in args or _has_short_flag(args, "d") else "defer"
    if verb in (["workflow", "run"], ["run", "rerun"]):
        return "defer"
    if verb[:1] == ["api"]:
        method = next((value for flag, value in zip(args, args[1:], strict=False) if flag in {"-X", "--method"}), "")
        reads = method.upper() == "GET" or "-XGET" in args or "--method=GET" in args
        writes = not reads and any(GH_API_WRITE_FLAG.match(arg) for arg in args)
        return "defer" if writes and any(GH_API_HIGH_IMPACT.search(arg) for arg in args) else None
    return None


def _git_push_decision(args: list[str]) -> str | None:
    args = _without_flags(args, GIT_PUSH_VALUE_FLAGS)
    flags = [arg for arg in args if arg.startswith("-")]
    refspecs = [arg for arg in args if not arg.startswith("-")][1:]
    if (
        any(flag.split("=", 1)[0] in GIT_PUSH_DENIED_FLAGS for flag in flags)
        or _has_short_flag(flags, "fd")
        or any(ref.startswith("+") or re.match(r"^:.", ref) for ref in refspecs)
    ):
        return "deny"
    # Without a refspec, or with HEAD, a variable or a glob, the branch depends
    # on checkout state this broker cannot see. It may be a protected one.
    if not refspecs:
        return "defer"
    for ref in refspecs:
        target = ref.rsplit(":", 1)[-1].removeprefix("refs/").removeprefix("heads/")
        if target in PROTECTED_PUSH_BRANCHES or target in {"", "HEAD", "@"} or re.search(r"[$*?\[{]", target):
            return "defer"
    return None


def _is_safe_python_one_liner(shell_command: str) -> bool:
    command = shell_command.strip()
    if not (command.startswith('python3 -c "') or command.startswith("python3 -c '")):
        return False
    try:
        parts = shlex.split(command)
    except ValueError:
        return False
    if len(parts) < 3 or parts[0] != "python3" or parts[1] != "-c":
        return False
    return _is_safe_python_inline_code(parts[2], require_import=False)


def _is_safe_python_inline_code(code: str, *, require_import: bool) -> bool:
    stripped = code.strip()
    if not stripped:
        return False
    if any(marker in stripped for marker in UNSAFE_PYTHON_ONE_LINER_MARKERS):
        return False
    chunks = [chunk.strip() for chunk in stripped.split(";") if chunk.strip()]
    if not chunks:
        return False
    saw_import = False
    for chunk in chunks:
        if chunk.startswith("import ") or chunk.startswith("from "):
            saw_import = True
            continue
        if chunk.startswith("print("):
            continue
        return False
    return saw_import if require_import else True


def _shell_command_segments(shell_command: str) -> list[str]:
    segments: list[str] = []
    current: list[str] = []
    quote: str | None = None
    escape = False
    for char in shell_command:
        if escape:
            current.append(char)
            escape = False
            continue
        if char == "\\":
            current.append(char)
            escape = True
            continue
        if quote:
            current.append(char)
            if char == quote:
                quote = None
            continue
        if char in {"'", '"'}:
            current.append(char)
            quote = char
            continue
        if char == ";":
            segment = "".join(current).strip()
            if segment:
                segments.append(segment)
            current = []
            continue
        current.append(char)
    tail = "".join(current).strip()
    if tail:
        segments.append(tail)
    return segments


def _shell_command_segments_with_and(shell_command: str) -> list[str]:
    segments: list[str] = []
    current: list[str] = []
    quote: str | None = None
    escape = False
    index = 0
    while index < len(shell_command):
        char = shell_command[index]
        if escape:
            current.append(char)
            escape = False
            index += 1
            continue
        if char == "\\":
            current.append(char)
            escape = True
            index += 1
            continue
        if quote:
            current.append(char)
            if char == quote:
                quote = None
            index += 1
            continue
        if char in {"'", '"'}:
            current.append(char)
            quote = char
            index += 1
            continue
        if char == ";" or shell_command.startswith("&&", index):
            segment = "".join(current).strip()
            if segment:
                segments.append(segment)
            current = []
            index += 2 if shell_command.startswith("&&", index) else 1
            continue
        current.append(char)
        index += 1
    tail = "".join(current).strip()
    if tail:
        segments.append(tail)
    return segments


def _primary_shell_fragment(segment: str) -> str:
    return segment.split("|", 1)[0].strip()


def _shell_tokens(fragment: str) -> list[str] | None:
    try:
        tokens = shlex.split(fragment)
    except ValueError:
        return None
    cleaned = [token for token in tokens if ">" not in token and "<" not in token]
    return cleaned or None


def _is_safe_docker_exec_probe(tokens: list[str]) -> bool:
    if len(tokens) < 6 or tokens[0] != "docker" or tokens[1] != "exec":
        return False
    index = 2
    while index < len(tokens) and tokens[index].startswith("-"):
        option = tokens[index]
        index += 1
        if option in {"-e", "--env", "-u", "--user", "-w", "--workdir"}:
            if index >= len(tokens):
                return False
            index += 1
        elif option in {"-i", "-t", "-it", "--interactive", "--tty"}:
            continue
        else:
            return False
    if index >= len(tokens):
        return False
    index += 1  # container name
    if len(tokens) <= index + 2:
        return False
    if tokens[index] not in {"python", "python3"} or tokens[index + 1] != "-c":
        return False
    return _is_safe_python_inline_code(tokens[index + 2], require_import=True)


def _is_safe_compose_option_value(token: str) -> bool:
    return bool(re.match(r"^[A-Za-z0-9_.:/@-]+$", str(token or "")))


def _is_safe_compose_path_value(token: str) -> bool:
    value = str(token or "").strip()
    return bool(value and not value.startswith("-") and _looks_like_safe_repo_path(value))


def _is_safe_docker_compose_config(tokens: list[str]) -> bool:
    if len(tokens) < 3 or tokens[:2] != ["docker", "compose"]:
        return False
    index = 2
    saw_config = False
    path_options = {"-f", "--file", "--env-file", "--project-directory"}
    value_options = {"-p", "--project-name", "--profile", "--ansi", "--progress"}
    while index < len(tokens):
        token = tokens[index]
        if token == "config":
            saw_config = True
            index += 1
            break
        if token in path_options:
            if index + 1 >= len(tokens) or not _is_safe_compose_path_value(tokens[index + 1]):
                return False
            index += 2
            continue
        matched_path_option = next((option for option in path_options if token.startswith(f"{option}=")), None)
        if matched_path_option:
            value = token.split("=", 1)[1]
            if not _is_safe_compose_path_value(value):
                return False
            index += 1
            continue
        if token in value_options:
            if index + 1 >= len(tokens) or not _is_safe_compose_option_value(tokens[index + 1]):
                return False
            index += 2
            continue
        matched_value_option = next((option for option in value_options if token.startswith(f"{option}=")), None)
        if matched_value_option:
            value = token.split("=", 1)[1]
            if not _is_safe_compose_option_value(value):
                return False
            index += 1
            continue
        return False

    if not saw_config:
        return False

    config_flags = {
        "--quiet",
        "-q",
        "--services",
        "--volumes",
        "--profiles",
        "--images",
        "--hash",
        "--no-interpolate",
        "--no-normalize",
        "--no-consistency",
        "--resolve-image-digests",
    }
    while index < len(tokens):
        token = tokens[index]
        if token in config_flags:
            index += 1
            continue
        if token == "--format":
            if index + 1 >= len(tokens) or tokens[index + 1] not in {"json", "yaml"}:
                return False
            index += 2
            continue
        if token.startswith("--format="):
            if token.split("=", 1)[1] not in {"json", "yaml"}:
                return False
            index += 1
            continue
        return False
    return True


def _is_safe_docker_segment(segment: str) -> bool:
    fragment = _primary_shell_fragment(segment)
    tokens = _shell_tokens(fragment)
    if not tokens or tokens[0] != "docker":
        return False
    if tokens[:2] in (["docker", "ps"], ["docker", "images"], ["docker", "inspect"], ["docker", "logs"]):
        return True
    if len(tokens) >= 3 and tokens[:3] in (["docker", "compose", "ps"], ["docker", "compose", "images"]):
        return True
    if _is_safe_docker_compose_config(tokens):
        return True
    return _is_safe_docker_exec_probe(tokens)


def _is_safe_echo_segment(segment: str) -> bool:
    tokens = _shell_tokens(_primary_shell_fragment(segment))
    return bool(tokens and tokens[0] == "echo")


def _is_safe_docker_command(shell_command: str) -> bool:
    segments = _shell_command_segments_with_and(shell_command.strip())
    if not segments:
        return False
    return all(_is_safe_docker_segment(segment) or _is_safe_echo_segment(segment) for segment in segments)


def _is_safe_package_inventory_segment(segment: str) -> bool:
    fragment = _primary_shell_fragment(segment)
    tokens = _shell_tokens(fragment)
    if not tokens:
        return False
    if tokens[:2] == ["apt", "list"] and "--installed" in tokens:
        return True
    if tokens[0] == "find":
        allowed_roots = {"/usr", "/usr/bin", "/usr/local/bin", "/usr/local/lib", "/usr/lib"}
        index = 1
        roots: list[str] = []
        while index < len(tokens) and tokens[index].startswith("/"):
            roots.append(tokens[index])
            index += 1
        if not roots or not set(roots).issubset(allowed_roots):
            return False
        tail = tokens[index:]
        return tail in (
            ["-name", "pip*"],
            ["-name", "pip", "-type", "d"],
        )
    if tokens[0] in {"which", "type"} and all("pip" in token for token in tokens[1:]):
        return True
    return False


def _is_safe_package_inventory_command(shell_command: str) -> bool:
    segments = _shell_command_segments(shell_command.strip())
    if not segments:
        return False
    return all(_is_safe_package_inventory_segment(segment) for segment in segments)


def _is_safe_status_sync_command(shell_command: str) -> bool:
    command = shell_command.strip()
    try:
        parts = shlex.split(command)
    except ValueError:
        return any(pattern.search(command) for pattern in STATUS_SYNC_BASH_PATTERNS)
    if "&&" in parts:
        try:
            amp_index = parts.index("&&")
        except ValueError:
            amp_index = -1
        if amp_index == 2 and parts[0] == "cd":
            cd_target = parts[1]
            if not _paths_within_workspace([Path(cd_target)]):
                return False
            parts = parts[amp_index + 1 :]
    index = 0
    while index < len(parts) and re.match(r"^[A-Za-z_][A-Za-z0-9_]*=.*$", parts[index]):
        index += 1
    if index >= len(parts):
        return False
    remaining = parts[index:]
    if len(remaining) >= 2 and remaining[0] == "python3" and (
        remaining[1] == "scripts/ai_status.py" or _matches_workspace_script(remaining[1], "scripts/ai_status.py")
    ):
        return True
    if len(remaining) >= 2 and remaining[0] == "bash" and (
        remaining[1] == "scripts/ai-status.sh" or _matches_workspace_script(remaining[1], "scripts/ai-status.sh")
    ):
        return True
    if remaining[0] == "scripts/ai-status.sh" or _matches_workspace_script(remaining[0], "scripts/ai-status.sh"):
        return True
    return any(pattern.search(command) for pattern in STATUS_SYNC_BASH_PATTERNS)


def _is_safe_workspace_mkdir_command(shell_command: str) -> bool:
    command = shell_command.strip()
    if not command.startswith("mkdir -p "):
        return False
    raw_paths = [item for item in command[len("mkdir -p ") :].split() if item]
    if not raw_paths:
        return False
    return _paths_within_workspace([Path(item) for item in raw_paths])


SAFE_TEST_DEPENDENCY_NAMES = {"pytest", "fastapi", "httpx", "pydantic", "anyio"}


def _is_safe_test_dependency_spec(token: str) -> bool:
    match = re.match(r"^([A-Za-z0-9_.-]+)(?:[=<>!~].+)?$", token)
    if not match:
        return False
    return match.group(1) in SAFE_TEST_DEPENDENCY_NAMES


def _split_safe_verification_segments(shell_command: str) -> list[str]:
    segments: list[str] = []
    current: list[str] = []
    quote: str | None = None
    index = 0
    while index < len(shell_command):
        char = shell_command[index]
        if quote:
            current.append(char)
            if char == quote:
                quote = None
            index += 1
            continue
        if char in {"'", '"'}:
            quote = char
            current.append(char)
            index += 1
            continue
        if shell_command.startswith("&&", index):
            segment = "".join(current).strip()
            if segment:
                segments.append(segment)
            current = []
            index += 2
            continue
        if char == ";":
            segment = "".join(current).strip()
            if segment:
                segments.append(segment)
            current = []
            index += 1
            continue
        current.append(char)
        index += 1

    tail = "".join(current).strip()
    if tail:
        segments.append(tail)
    return segments


def _is_shell_redirection_token(token: str) -> bool:
    return bool(re.match(r"^\d?(?:>>?|<<?|>&)\S*$", token))


def _is_safe_stderr_merge_token(token: str) -> bool:
    return str(token or "").strip() == "2>&1"


def _is_safe_pytest_install_command(shell_command: str) -> bool:
    command = shell_command.strip()
    if not command:
        return False

    segments = _split_safe_verification_segments(command)
    if not segments:
        return False

    install_fragment = segments[0].split("|", 1)[0].strip()
    try:
        tokens = shlex.split(install_fragment)
    except ValueError:
        return False

    package_tokens: list[str]
    if tokens[:4] == ["python3", "-m", "pip", "install"]:
        package_tokens = tokens[4:]
    elif tokens[:2] in (["pip", "install"], ["pip3", "install"]):
        package_tokens = tokens[2:]
    else:
        return False

    package_specs = [
        token
        for token in package_tokens
        if not token.startswith("-") and not _is_shell_redirection_token(token)
    ]
    if not package_specs or not all(_is_safe_test_dependency_spec(token) for token in package_specs):
        return False

    for remainder in segments[1:]:
        remainder = remainder.strip()
        if not remainder:
            continue
        if any(pattern.search(remainder) for pattern in SAFE_PYTEST_VERIFY_PATTERNS):
            continue
        return False

    return True


def _collect_paths(tool_input: dict[str, Any]) -> list[Path]:
    candidates: list[Path] = []
    for key, value in tool_input.items():
        if key not in {"path", "file_path", "old_path", "new_path", "paths", "files"}:
            continue
        if isinstance(value, str):
            candidates.append(Path(value))
        elif isinstance(value, list):
            candidates.extend(Path(item) for item in value if isinstance(item, str))
    return candidates


def _allowed_workspace_roots(config: dict[str, Any] | None = None) -> list[Path]:
    roots = [ROOT, ROOT.parent / "pantheon"]
    # A worker runs in a per-task worktree outside ROOT, so without this its own
    # workspace is out-of-workspace and every Edit/Write is denied. The value is
    # injected into the worker process by the Supervisor (common.worker_env /
    # supervisor.resume_claude_worker); the hook subprocess inherits it from the
    # CLI, so a tool call cannot set it for its own hook. Relative values are
    # ignored rather than resolved against ROOT — an unanchored value must not
    # widen the boundary.
    runtime_workspace = str(os.environ.get("ORCH_WORKSPACE_PATH") or "").strip()
    if runtime_workspace:
        candidate = Path(runtime_workspace).expanduser()
        if candidate.is_absolute():
            roots.append(candidate.resolve())
    configured = ((config or {}).get("permission_broker", {}) or {}).get("allowed_workspace_roots", [])
    if isinstance(configured, list):
        for item in configured:
            if not isinstance(item, str) or not item.strip():
                continue
            candidate = Path(item).expanduser()
            if not candidate.is_absolute():
                candidate = ROOT / candidate
            roots.append(candidate.resolve())
    return list(dict.fromkeys(roots))


def _paths_within_workspace(paths: list[Path], config: dict[str, Any] | None = None) -> bool:
    if not paths:
        return True
    allowed_roots = _allowed_workspace_roots(config)
    for path in paths:
        resolved = path.expanduser()
        resolved = resolved if resolved.is_absolute() else ROOT / resolved
        resolved = resolved.resolve()
        if not any(
            _is_relative_to(resolved, root) for root in allowed_roots
        ):
            return False
    return True


def _is_relative_to(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def _split_shell_segments(shell_command: str) -> list[list[str]] | None:
    try:
        tokens = shlex.split(shell_command)
    except ValueError:
        return None
    if not tokens:
        return None
    segments: list[list[str]] = []
    current: list[str] = []
    for token in tokens:
        if token in {"||", ";", "|"}:
            return None
        if token == "&&":
            if not current:
                return None
            segments.append(current)
            current = []
            continue
        current.append(token)
    if not current:
        return None
    segments.append(current)
    return segments


def _looks_like_safe_repo_path(token: str) -> bool:
    value = str(token or "").strip()
    if not value or value in {".", ".."}:
        return False
    if any(char in value for char in "*?[]{}"):
        return False
    path = Path(value)
    if any(part == ".." for part in path.parts):
        return False
    return _paths_within_workspace([path])


def _strip_workspace_cd_segment(segments: list[list[str]]) -> list[list[str]] | None:
    if not segments:
        return None
    if segments[0][0] != "cd":
        return segments
    if len(segments[0]) != 2:
        return None
    if not _paths_within_workspace([Path(segments[0][1])]):
        return None
    return segments[1:]


def _is_safe_git_read_segment(segment: list[str]) -> bool:
    if len(segment) < 2 or segment[0] != "git":
        return False
    return segment[1] in {"status", "diff", "show", "log", "branch"}


def _is_safe_git_stage_flow_command(shell_command: str) -> bool:
    segments = _split_shell_segments(shell_command)
    if not segments:
        return False

    normalized = _strip_workspace_cd_segment(segments)
    if not normalized:
        return False
    if not _is_safe_finalize_git_add(normalized[0]):
        return False
    # Allow trailing git commit segment after git add (e.g. git add ... && git commit -m "...")
    remaining = normalized[1:]
    if remaining and _is_safe_finalize_git_commit(remaining[-1]):
        remaining = remaining[:-1]
    return all(_is_safe_git_read_segment(segment) for segment in remaining)


def _is_safe_git_commit_command(shell_command: str) -> bool:
    segments = _split_shell_segments(shell_command)
    if not segments:
        return False
    normalized = _strip_workspace_cd_segment(segments)
    if not normalized or len(normalized) != 1:
        return False
    return _is_safe_finalize_git_commit(normalized[0])


def _is_safe_git_push_command(shell_command: str) -> bool:
    segments = _split_shell_segments(shell_command)
    if not segments:
        return False
    normalized = _strip_workspace_cd_segment(segments)
    if not normalized or len(normalized) != 1:
        return False
    return _is_safe_finalize_git_push(normalized[0])


def _is_safe_finalize_git_add(segment: list[str]) -> bool:
    if len(segment) < 3 or segment[:2] != ["git", "add"]:
        return False
    args = segment[2:]
    if any(arg.startswith("-") for arg in args):
        return False
    return all(_looks_like_safe_repo_path(arg) for arg in args)


def _is_safe_finalize_git_commit(segment: list[str]) -> bool:
    if len(segment) < 4 or segment[:2] != ["git", "commit"]:
        return False
    args = segment[2:]
    saw_message = False
    index = 0
    while index < len(args):
        token = args[index]
        if _is_safe_stderr_merge_token(token):
            index += 1
            continue
        if token not in FINALIZE_GIT_ALLOWED_COMMIT_FLAGS:
            return False
        if token in FINALIZE_GIT_MESSAGE_FLAGS:
            index += 1
            if index >= len(args) or not str(args[index]).strip():
                return False
            saw_message = True
        index += 1
    return saw_message


def _looks_like_safe_push_ref(token: str) -> bool:
    value = str(token or "").strip()
    if not value or value.startswith("-") or value.startswith(":") or ":" in value:
        return False
    return bool(re.match(r"^[A-Za-z0-9._/@-]+$", value))


def _is_safe_finalize_git_push(segment: list[str]) -> bool:
    if len(segment) < 2 or segment[:2] != ["git", "push"]:
        return False
    args = segment[2:]
    if len(args) > 2:
        return False
    return all(_looks_like_safe_push_ref(arg) for arg in args)


def _load_finalize_dispatch_context(config: dict[str, Any]) -> dict[str, Any] | None:
    run_id = str(os.environ.get("ORCH_RUN_ID") or "").strip()
    task_id = str(os.environ.get("ORCH_TASK_ID") or "").strip()
    agent_id = normalize_agent_id(os.environ.get("ORCH_AGENT_ID"))
    if not run_id or not task_id or not agent_id:
        return None

    try:
        runtime_state = load_runtime_state(config)
        status_state = load_status(config)
    except Exception:
        return None

    worker = runtime_state.get("workers", {}).get(run_id)
    if not isinstance(worker, dict):
        return None
    if str(worker.get("task_id") or "").strip() != task_id:
        return None

    request_snapshot = worker.get("request_snapshot") or {}
    if str(request_snapshot.get("reason") or "").strip() != FINALIZE_DISPATCH_REASON:
        return None

    tasks = status_state.get("tasks", [])
    if not isinstance(tasks, list):
        return None
    task = next((item for item in tasks if str(item.get("id") or "").strip() == task_id), None)
    if not isinstance(task, dict):
        return None
    if str(task.get("status") or "").strip() != "review_approved":
        return None
    if normalize_agent_id(task.get("owner")) != agent_id:
        return None

    return {
        "run_id": run_id,
        "task_id": task_id,
        "agent_id": agent_id,
        "worker": worker,
        "task": task,
    }


def _finalize_git_decision(shell_command: str, task_id: str) -> dict[str, str] | None:
    segments = _split_shell_segments(shell_command)
    if not segments or len(segments) > 3:
        return None

    index = 0
    saw_commit = False
    saw_push = False

    if _is_safe_finalize_git_add(segments[index]):
        index += 1
        if index >= len(segments):
            return None

    if _is_safe_finalize_git_commit(segments[index]):
        saw_commit = True
        index += 1
        if index < len(segments):
            if not _is_safe_finalize_git_push(segments[index]):
                return None
            saw_push = True
            index += 1
    elif _is_safe_finalize_git_push(segments[index]):
        saw_push = True
        index += 1
    else:
        return None

    if index != len(segments):
        return None
    if not saw_commit and not saw_push:
        return None

    verbs: list[str] = []
    if saw_commit:
        verbs.append("git commit")
    if saw_push:
        verbs.append("git push")
    verb_phrase = " and ".join(verbs)
    return {
        "decision": "deny",
        "reason": (
            f"Denied {verb_phrase} for {task_id} during {FINALIZE_DISPATCH_REASON}: "
            "the reviewer-approved branch head is immutable. Return to review before changing it."
        ),
        "risk_class": "immutable_review_head",
    }


def _finalize_verification_verb(segment: list[str]) -> str | None:
    """Name the verification runner a single command segment invokes directly.

    Bounded on purpose: only the canonical direct invocations are recognised.
    Anything wrapped (a shell `-c` string, a pipeline, an unknown runner) is not
    matched here -- the finalize dispatch prompt and
    `.orchestrator/skills/task-closeout-finalization.md` remain the normative
    ban on rerunning verification, and this deny is the backstop for the forms
    the broker would otherwise allow outright.
    """
    tokens = [token for token in segment if not _is_shell_redirection_token(token)]
    while tokens and re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", tokens[0]):
        tokens = tokens[1:]

    if tokens[:2] == ["uv", "run"]:
        stripped = _strip_uv_run_flags(tokens[2:])
        if stripped is None:
            return None
        tokens = stripped

    if not tokens:
        return None
    command = tokens[0]

    if command in FINALIZE_DENIED_VERIFICATION_TOOLS:
        return command

    if command in {"python", "python3"}:
        # `-m <runner>` only; `python -c` stays open for reading receipts.
        if tokens[1:2] == ["-m"] and len(tokens) > 2 and tokens[2] in FINALIZE_DENIED_PYTHON_MODULES:
            return f"{command} -m {tokens[2]}"
        return None

    if command == "npx":
        if len(tokens) > 1 and tokens[1] in FINALIZE_DENIED_VERIFICATION_TOOLS:
            return f"npx {tokens[1]}"
        return None

    if command == "npm":
        return _finalize_npm_verification_verb(tokens)

    return None


def _strip_uv_run_flags(tokens: list[str]) -> list[str] | None:
    """Drop known `uv run` options so the wrapped command becomes visible.

    Returns None on an unrecognised option so an unfamiliar `uv run` invocation
    never turns into a deny; `uv run --with pytest python -c ...` must keep
    reading receipts.
    """
    while tokens and tokens[0].startswith("-"):
        if tokens[0] in FINALIZE_UV_RUN_VALUE_FLAGS:
            if len(tokens) < 2:
                return None
            tokens = tokens[2:]
            continue
        if tokens[0] in FINALIZE_UV_RUN_BOOLEAN_FLAGS:
            tokens = tokens[1:]
            continue
        return None
    return tokens


def _finalize_npm_verification_verb(tokens: list[str]) -> str | None:
    args = tokens[1:]
    while len(args) > 1 and args[0] in FINALIZE_NPM_LOCATION_FLAGS:
        args = args[2:]
    if not args:
        return None
    if args[0] == "test":
        return "npm test"
    if args[0] in {"run", "run-script"} and len(args) > 1:
        script = args[1]
        if script.split(":", 1)[0] in FINALIZE_DENIED_NPM_SCRIPTS:
            return f"npm run {script}"
    if args[0] == "exec" and len(args) > 1 and args[1] in FINALIZE_DENIED_VERIFICATION_TOOLS:
        return f"npm exec {args[1]}"
    return None


def _finalize_verification_decision(shell_command: str, task_id: str) -> dict[str, str] | None:
    segments = _split_shell_segments(shell_command)
    if not segments:
        return None
    normalized = _strip_workspace_cd_segment(segments)
    if not normalized:
        return None

    verb = next(
        (found for found in (_finalize_verification_verb(segment) for segment in normalized) if found),
        None,
    )
    if verb is None:
        return None

    return {
        "decision": "deny",
        "reason": (
            f"Denied {verb} for {task_id} during {FINALIZE_DISPATCH_REASON}: "
            "verification is completed before review submission and the reviewer-approved "
            "head is immutable, so tests must not be rerun. Read the exact approved head's "
            "PR, CI status, and verification receipts instead."
        ),
        "risk_class": "immutable_review_head",
    }


def _finalize_decision(shell_command: str, config: dict[str, Any]) -> dict[str, str] | None:
    context = _load_finalize_dispatch_context(config)
    if context is None:
        return None
    task_id = str(context["task_id"])
    git_decision = _finalize_git_decision(shell_command, task_id)
    if git_decision is not None:
        return git_decision
    return _finalize_verification_decision(shell_command, task_id)


def evaluate_tool_request(tool_name: str, tool_input: dict[str, Any] | None, config: dict[str, Any]) -> dict[str, Any]:
    tool_input = tool_input or {}
    decision = "defer"
    reason = f"Deferred by default for {tool_name}."
    risk_class = "unknown"
    suggested_rule = None

    if tool_name in SAFE_TOOLS:
        decision = "allow"
        reason = f"{tool_name} is read-only."
        risk_class = "safe_read"
    elif tool_name == "Agent":
        agent_decision = _evaluate_agent_request(tool_input)
        if agent_decision is not None:
            decision = agent_decision["decision"]
            reason = agent_decision["reason"]
            risk_class = agent_decision["risk_class"]
    elif tool_name in EDIT_TOOLS:
        if _paths_within_workspace(_collect_paths(tool_input), config):
            decision = "allow"
            reason = f"{tool_name} stays within the repository workspace."
            risk_class = "repo_write"
        else:
            decision = "deny"
            reason = f"{tool_name} targets a path outside {ROOT}."
            risk_class = "out_of_workspace"
    elif tool_name == "Bash":
        shell_command = tool_input.get("command") or tool_input.get("cmd") or tool_input.get("raw_command") or ""
        finalize_decision = _finalize_decision(str(shell_command), config)
        if finalize_decision is not None:
            decision = finalize_decision["decision"]
            risk_class = finalize_decision["risk_class"]
            reason = finalize_decision["reason"]
        else:
            decision = classify_command(str(shell_command))
            risk_class = {
                "allow": "safe_bash",
                "deny": "destructive_bash",
                "defer": "needs_review",
            }[decision]
            reason = f"Bash command classified as {decision}: {shell_command}"
        suggested_rule = f"Bash({shell_command})" if shell_command else None
    elif tool_name in NETWORK_TOOLS:
        decision = "defer"
        reason = f"{tool_name} requires network approval."
        risk_class = "network"

    provider_id = _approval_provider(config)
    return {
        "decision": decision,
        "reason": reason,
        "risk_class": risk_class,
        "suggested_rule": suggested_rule,
        "tool_name": tool_name,
        "tool_input": tool_input,
        "evaluated_at": utc_now(),
        "policy_default_mode": provider_config(config, provider_id)
        .get("approval", {})
        .get("rule_default_mode", "acceptEdits"),
    }


def _contains_marker(text: str, markers: tuple[str, ...]) -> bool:
    for marker in markers:
        if re.search(rf"\b{re.escape(marker.strip())}\b", text):
            return True
    return False


def _contains_unsafe_agent_push_marker(text: str) -> bool:
    for match in re.finditer(r"\bpush\b", text):
        after = text[match.end() : match.end() + 16]
        if re.match(r"[_\s-]*(status|state)\b", after):
            continue
        return True
    return False


def _contains_unsafe_agent_marker(text: str) -> bool:
    non_run_markers = tuple(marker for marker in UNSAFE_AGENT_MARKERS if marker.strip() not in {"push", "run"})
    if _contains_marker(text, non_run_markers):
        return True
    if _contains_unsafe_agent_push_marker(text):
        return True
    if not _contains_marker(text, ("run",)):
        return False
    return not any(pattern.search(text) for pattern in SAFE_AGENT_RUN_PATTERNS)


def _evaluate_agent_request(tool_input: dict[str, Any]) -> dict[str, str] | None:
    description = str(tool_input.get("description") or "")
    prompt = str(tool_input.get("prompt") or "")
    subagent_type = str(tool_input.get("subagent_type") or "").strip().lower()
    combined = f"{description}\n{prompt}".strip().lower()
    if not combined:
        return None
    if _contains_unsafe_agent_marker(combined):
        return None
    if subagent_type in SAFE_AGENT_SUBAGENT_TYPES or _contains_marker(combined, SAFE_AGENT_MARKERS):
        return {
            "decision": "allow",
            "reason": "Agent request is scoped to read-only repo exploration/review.",
            "risk_class": "safe_read",
        }
    return None


def resolve_hook_config() -> tuple[dict[str, Any], Path, str]:
    """Load the config whose approval queue is authoritative for this process.

    The Claude hook wiring pins one absolute ``permission_broker.py`` path, so
    the same executable serves every fleet on the host. ``PANTHEON_STATUS_ROOT``
    is the supervisor's own declaration of which fleet owns this worker, so it
    -- not ``__file__`` -- decides which approval queue, activity log, and
    permission-rule file the hook reads and writes.

    Falls back to the module-local root whenever the environment does not name
    a usable orchestrator root, which keeps standalone and test invocations on
    exactly their current behaviour.
    """
    status_root = authoritative_status_root()
    if status_root is None:
        return anchor_config_paths(load_config(), ROOT), ROOT, "module_root"
    if status_root == ROOT:
        return anchor_config_paths(load_config(), ROOT), ROOT, "status_root_env"
    return load_config_for_status_root(status_root), status_root, "status_root_env"


def claude_local_settings_path(config: dict[str, Any]) -> Path:
    """Resolve the settings file holding the permission rules for ``config``'s fleet.

    ``CLAUDE_LOCAL_SETTINGS_PATH`` is anchored to the running module's checkout.
    A hook that restores rules there while the supervisor suspended them in
    another root would strand a temporary allow rule in the authoritative fleet.
    """
    try:
        root = repo_root_for_config(config)
    except KeyError:
        return CLAUDE_LOCAL_SETTINGS_PATH
    return root / ".claude" / "settings.local.json"


def approval_queue_audit(config: dict[str, Any]) -> dict[str, str]:
    """Non-secret provenance for every hook decision: which queue root answered."""
    audit: dict[str, str] = {"module_root": str(ROOT)}
    try:
        audit["status_root"] = str(repo_root_for_config(config))
    except KeyError:
        pass
    try:
        audit["approval_queue_path"] = str(config_path(config, "approval_queue"))
    except KeyError:
        pass
    return audit


def remember_rule(config: dict[str, Any], *, decision: str, rule: str) -> dict[str, Any]:
    settings_path = claude_local_settings_path(config)
    settings = load_json(settings_path, default={}) or {}
    permissions = settings.get("permissions", {})
    bucket = permissions.get(decision, []) or []
    if rule not in bucket:
        bucket.append(rule)
    permissions[decision] = bucket
    settings["permissions"] = permissions
    write_json(settings_path, settings)
    write_activity_log(
        config,
        {
            "type": "permission_rule_remembered",
            "provider": _approval_provider(config),
            "message": f"Remembered Claude rule in {decision}: {rule}",
            "decision": decision,
            "rule": rule,
        },
    )
    return settings


def _parse_permission_rule(rule: str) -> tuple[str | None, str | None]:
    match = re.match(r"^([A-Za-z0-9_]+)\((.*)\)$", rule)
    if match:
        return match.group(1), match.group(2)
    if rule:
        return rule, None
    return None, None


def _bash_rule_matches(rule_content: str, shell_command: str) -> bool:
    if "*" in rule_content:
        return fnmatch.fnmatchcase(shell_command, rule_content)
    return shell_command == rule_content


def _permission_rule_matches(rule: str, *, tool_name: str, tool_input: dict[str, Any]) -> bool:
    parsed_tool_name, rule_content = _parse_permission_rule(rule)
    if not parsed_tool_name or parsed_tool_name != tool_name:
        return False
    if rule_content is None:
        return True
    if tool_name == "Bash":
        shell_command = str(tool_input.get("command") or tool_input.get("cmd") or tool_input.get("raw_command") or "")
        return _bash_rule_matches(rule_content, shell_command)
    return False


def suspend_matching_rules(
    config: dict[str, Any],
    *,
    bucket: str,
    tool_name: str,
    tool_input: dict[str, Any],
) -> list[str]:
    settings_path = claude_local_settings_path(config)
    settings = load_json(settings_path, default={}) or {}
    permissions = settings.get("permissions", {})
    existing_rules = list(permissions.get(bucket, []) or [])
    removed_rules = [rule for rule in existing_rules if _permission_rule_matches(rule, tool_name=tool_name, tool_input=tool_input)]
    if not removed_rules:
        return []
    permissions[bucket] = [rule for rule in existing_rules if rule not in removed_rules]
    settings["permissions"] = permissions
    write_json(settings_path, settings)
    write_activity_log(
        config,
        {
            "type": "permission_rule_temporary_removed",
            "provider": _approval_provider(config),
            "message": f"Temporarily removed Claude {bucket} rule(s): {', '.join(removed_rules)}",
            "bucket": bucket,
            "rules": removed_rules,
        },
    )
    return removed_rules


def restore_rules(config: dict[str, Any], *, bucket: str, rules: list[str]) -> list[str]:
    if not rules:
        return []
    settings_path = claude_local_settings_path(config)
    settings = load_json(settings_path, default={}) or {}
    permissions = settings.get("permissions", {})
    existing_rules = list(permissions.get(bucket, []) or [])
    restored: list[str] = []
    for rule in rules:
        if rule not in existing_rules:
            existing_rules.append(rule)
            restored.append(rule)
    if not restored:
        return []
    permissions[bucket] = existing_rules
    settings["permissions"] = permissions
    write_json(settings_path, settings)
    write_activity_log(
        config,
        {
            "type": "permission_rule_temporary_restored",
            "provider": _approval_provider(config),
            "message": f"Restored Claude {bucket} rule(s): {', '.join(restored)}",
            "bucket": bucket,
            "rules": restored,
        },
    )
    return restored


def add_temporary_allow_rule(config: dict[str, Any], *, rule: str | None) -> bool:
    if not rule:
        return False
    settings_path = claude_local_settings_path(config)
    settings = load_json(settings_path, default={}) or {}
    permissions = settings.get("permissions", {})
    allow_rules = list(permissions.get("allow", []) or [])
    if rule in allow_rules:
        return False
    allow_rules.append(rule)
    permissions["allow"] = allow_rules
    settings["permissions"] = permissions
    write_json(settings_path, settings)
    write_activity_log(
        config,
        {
            "type": "permission_rule_temporary_added",
            "provider": _approval_provider(config),
            "message": f"Temporarily added Claude allow rule: {rule}",
            "rule": rule,
        },
    )
    return True


def remove_temporary_allow_rule(config: dict[str, Any], *, rule: str | None) -> bool:
    if not rule:
        return False
    settings_path = claude_local_settings_path(config)
    settings = load_json(settings_path, default={}) or {}
    permissions = settings.get("permissions", {})
    allow_rules = list(permissions.get("allow", []) or [])
    if rule not in allow_rules:
        return False
    permissions["allow"] = [entry for entry in allow_rules if entry != rule]
    settings["permissions"] = permissions
    write_json(settings_path, settings)
    write_activity_log(
        config,
        {
            "type": "permission_rule_temporary_removed",
            "provider": _approval_provider(config),
            "message": f"Removed temporary Claude allow rule: {rule}",
            "rule": rule,
        },
    )
    return True


def emit_hook_response(payload: dict[str, Any]) -> None:
    print(json.dumps(payload, ensure_ascii=False))


def log_event(config: dict[str, Any], event_name: str, payload: dict[str, Any]) -> None:
    message = payload.get("tool_name") or payload.get("toolName") or payload.get("raw") or event_name
    provider_id = _approval_provider(config)
    write_activity_log(
        config,
        {
            "type": "permission_hook",
            "provider": provider_id,
            "message": f"{event_name}: {message}",
            "hook_event": event_name,
            "hook_payload": payload,
            "approval_root": approval_queue_audit(config),
            "ts_local": utc_now(),
        },
    )


def _approval_context(payload: dict[str, Any], config: dict[str, Any]) -> dict[str, Any]:
    provider_id = _approval_provider(config)
    return {
        "provider": provider_id,
        "task_id": os.environ.get("ORCH_TASK_ID") or payload.get("task_id") or payload.get("taskId"),
        "worker_run_id": os.environ.get("ORCH_RUN_ID"),
        "agent_id": os.environ.get("ORCH_AGENT_ID"),
        "session_id": payload.get("session_id") or payload.get("sessionId") or os.environ.get("ORCH_SESSION_ID"),
        "tool_use_id": payload.get("tool_use_id") or payload.get("toolUseId"),
        "expires_at": None,
    }


def _decision_response(event_name: str, permission_decision: str, reason: str) -> dict[str, Any]:
    return {
        "hookSpecificOutput": {
            "hookEventName": event_name,
            "permissionDecision": permission_decision,
            "permissionDecisionReason": reason,
        }
    }


def _permission_request_response(
    behavior: str,
    *,
    message: str | None = None,
    updated_input: dict[str, Any] | None = None,
    updated_permissions: list[dict[str, Any]] | None = None,
    interrupt: bool | None = None,
) -> dict[str, Any]:
    decision: dict[str, Any] = {"behavior": behavior}
    if behavior == "allow":
        if updated_input is not None:
            decision["updatedInput"] = updated_input
        if updated_permissions:
            decision["updatedPermissions"] = updated_permissions
    elif behavior == "deny":
        if message:
            decision["message"] = message
        if interrupt is not None:
            decision["interrupt"] = interrupt
    return {
        "hookSpecificOutput": {
            "hookEventName": "PermissionRequest",
            "decision": decision,
        }
    }


def _permission_rule(tool_name: str, tool_input: dict[str, Any]) -> dict[str, Any] | None:
    if not tool_name:
        return None
    if tool_name == "Bash":
        shell_command = tool_input.get("command") or tool_input.get("cmd") or tool_input.get("raw_command")
        if shell_command:
            return {"toolName": "Bash", "ruleContent": str(shell_command)}
    return {"toolName": tool_name}


def _session_allow_updates(tool_name: str, tool_input: dict[str, Any]) -> list[dict[str, Any]]:
    rule = _permission_rule(tool_name, tool_input)
    if not rule:
        return []
    return [
        {
            "type": "addRules",
            "rules": [rule],
            "behavior": "allow",
            "destination": "session",
        }
    ]


def _matching_approval(
    config: dict[str, Any],
    *,
    session_id: str | None,
    tool_name: str,
    tool_input: dict[str, Any],
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    state = load_approval_state(config)
    signature = approval_signature(session_id, tool_name, tool_input)
    pending_match = None
    history_match = None
    for item in state.get("pending", []):
        item_signature = approval_signature(
            item.get("session_id"),
            item.get("tool_name") or "",
            tool_input_signature=item.get("tool_input_signature"),
        )
        if item_signature == signature:
            pending_match = item
    for item in reversed(state.get("history", [])):
        item_signature = approval_signature(
            item.get("session_id"),
            item.get("tool_name") or "",
            tool_input_signature=item.get("tool_input_signature"),
        )
        if item_signature == signature:
            history_match = item
            break
    return pending_match, history_match


def hook_mode(config: dict[str, Any], event_name: str, payload: dict[str, Any]) -> int:
    if event_name in {"PostToolUse", "PostToolUseFailure"}:
        tool_name = payload.get("tool_name") or payload.get("toolName") or ""
        tool_input = payload.get("tool_input") or payload.get("toolInput") or {}
        session_id = payload.get("session_id") or payload.get("sessionId")
        active_override = find_resume_override(
            config,
            session_id=session_id,
            tool_name=tool_name,
            tool_input=tool_input,
        )
        if active_override:
            consumed = consume_resume_override(
                config,
                approval_id=active_override["approval_id"],
                reason=f"{event_name}:{tool_name}",
            )
            log_event(
                config,
                event_name,
                {
                    **payload,
                    "resume_override": {
                        "approval_id": active_override.get("approval_id"),
                        "consumed_at": consumed.get("resume_override_consumed_at") if consumed else None,
                        "reason": consumed.get("resume_override_consumed_reason") if consumed else None,
                    },
                },
            )
            return 0
        log_event(config, event_name, payload)
        return 0

    if event_name in {"PreToolUse", "PermissionRequest"}:
        tool_name = payload.get("tool_name") or payload.get("toolName") or ""
        tool_input = payload.get("tool_input") or payload.get("toolInput") or {}
        session_id = payload.get("session_id") or payload.get("sessionId")
        active_override = find_resume_override(
            config,
            session_id=session_id,
            tool_name=tool_name,
            tool_input=tool_input,
        )
        pending_match, history_match = _matching_approval(
            config,
            session_id=session_id,
            tool_name=tool_name,
            tool_input=tool_input,
        )
        decision = evaluate_tool_request(
            tool_name,
            tool_input,
            config,
        )
        effective_decision = decision["decision"]
        effective_reason = decision["reason"]
        matched_approval_id = None

        if event_name == "PermissionRequest":
            if active_override:
                effective_decision = "allow"
                effective_reason = active_override.get("note") or f"Resuming approved {tool_name} request."
                matched_approval_id = active_override.get("approval_id")
                log_event(
                    config,
                    event_name,
                    {
                        **payload,
                        "broker_decision": decision,
                        "effective_decision": effective_decision,
                        "effective_reason": effective_reason,
                        "matched_approval_id": matched_approval_id,
                        "updated_permissions": _session_allow_updates(tool_name, tool_input),
                    },
                )
                emit_hook_response(
                    _permission_request_response(
                        "allow",
                        updated_input=tool_input,
                        updated_permissions=_session_allow_updates(tool_name, tool_input),
                    )
                )
                return 0
            if history_match:
                behavior = "allow" if history_match.get("decision") == "allow" else "deny"
                message = history_match.get("note") or decision["reason"]
                effective_decision = behavior
                effective_reason = message
                matched_approval_id = history_match.get("approval_id")
                log_event(
                    config,
                    event_name,
                    {
                        **payload,
                        "broker_decision": decision,
                        "effective_decision": effective_decision,
                        "effective_reason": effective_reason,
                        "matched_approval_id": matched_approval_id,
                    },
                )
                emit_hook_response(_permission_request_response(behavior, message=message))
                return 0
            if decision["decision"] in {"allow", "deny"}:
                behavior = "allow" if decision["decision"] == "allow" else "deny"
                effective_decision = behavior
                effective_reason = decision["reason"]
                log_event(
                    config,
                    event_name,
                    {
                        **payload,
                        "broker_decision": decision,
                        "effective_decision": effective_decision,
                        "effective_reason": effective_reason,
                    },
                )
                emit_hook_response(_permission_request_response(behavior, message=decision["reason"]))
            else:
                # Defer: log it but don't emit a hook response.
                # This lets Claude Code's native approval UI ask the user,
                # instead of silently denying.
                effective_decision = "defer"
                effective_reason = decision["reason"]
                log_event(
                    config,
                    event_name,
                    {
                        **payload,
                        "broker_decision": decision,
                        "effective_decision": effective_decision,
                        "effective_reason": effective_reason,
                    },
                )
                # No emit_hook_response → Claude Code falls through to its own prompt
            return 0

        if active_override:
            effective_decision = "allow"
            effective_reason = active_override.get("note") or f"Resuming approved {tool_name} request."
            matched_approval_id = active_override.get("approval_id")
            log_event(
                config,
                event_name,
                {
                    **payload,
                    "broker_decision": decision,
                    "effective_decision": effective_decision,
                    "effective_reason": effective_reason,
                    "matched_approval_id": matched_approval_id,
                },
            )
            emit_hook_response(_decision_response(event_name, "allow", effective_reason))
            return 0

        if decision["decision"] in {"allow", "deny"}:
            effective_decision = decision["decision"]
            effective_reason = decision["reason"]
            log_event(
                config,
                event_name,
                {
                    **payload,
                    "broker_decision": decision,
                    "effective_decision": effective_decision,
                    "effective_reason": effective_reason,
                },
            )
            emit_hook_response(_decision_response(event_name, decision["decision"], decision["reason"]))
            return 0

        if pending_match is None:
            create_approval(
                config,
                {
                    **_approval_context(payload, config),
                    "tool_name": decision["tool_name"],
                    "tool_input": decision["tool_input"],
                    "risk_class": decision["risk_class"],
                    "suggested_rule": decision.get("suggested_rule"),
                    "request_payload": payload,
                    "broker_decision": decision,
                },
            )
        effective_decision = "defer"
        effective_reason = decision["reason"]
        log_event(
            config,
            event_name,
            {
                **payload,
                "broker_decision": decision,
                "effective_decision": effective_decision,
                "effective_reason": effective_reason,
            },
        )
        emit_hook_response(_decision_response(event_name, "defer", decision["reason"]))
        return 0

    log_event(config, event_name, payload)
    return 0


def main() -> int:
    args = parse_args()
    config, _status_root, _config_source = resolve_hook_config()

    if args.command == "classify":
        print(classify_command(args.shell_command))
        return 0

    if args.command == "evaluate":
        tool_input = json.loads(args.tool_input_json)
        print(json.dumps(evaluate_tool_request(args.tool_name, tool_input, config), indent=2, ensure_ascii=False))
        return 0

    if args.command == "print-policy":
        print(json.dumps(_verified_claude_policy(config), indent=2, ensure_ascii=False))
        return 0

    if args.command == "remember":
        remember_rule(config, decision=args.decision, rule=args.rule)
        print(json.dumps({"ok": True, "decision": args.decision, "rule": args.rule}, ensure_ascii=False))
        return 0

    payload = hook_payload()
    if args.command == "log-hook":
        log_event(config, args.event_name, payload)
        return 0
    return hook_mode(config, args.event_name, payload)


if __name__ == "__main__":
    raise SystemExit(main())
