#!/usr/bin/env python3
from __future__ import annotations

import argparse
import re
import sys
import time
from collections.abc import Collection
from pathlib import Path
from typing import Any

THIS_DIR = Path(__file__).resolve().parent
if str(THIS_DIR) not in sys.path:
    sys.path.insert(0, str(THIS_DIR))
SCRIPTS_DIR = THIS_DIR.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import ai_status as runtime_ai_status
from common import (
    agent_config_for,
    display_name_for,
    execution_context_files,
    load_config,
    load_status,
    normalize_agent_id,
    render_template,
    resolve_path,
    snapshot_task,
    utc_now,
    write_activity_log,
)
from provider_runtime import provider_config
from runtime_state import enqueue_event, load_runtime_state, save_runtime_state
from task_archive import DEFAULT_RECENT_LIMIT, recent_terminal_summaries

HANDOFF_REASON = "handoff_pending"


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Watch ai-status.json and wake the right local agent with a minimal event.")
    parser.add_argument("--config", default=".orchestrator/config.json", help="Path to orchestrator config.")
    parser.add_argument("--once", action="store_true", help="Run one scan and exit.")
    parser.add_argument("--replay", action="store_true", help="Replay pending events immediately on startup.")
    parser.add_argument("--poll-interval", type=float, default=None, help="Override poll interval seconds.")
    return parser.parse_args()


def handoff_key(handoff: dict[str, Any]) -> str:
    parts = [
        str(handoff.get("task_id") or ""),
        str(handoff.get("from") or ""),
        str(handoff.get("to") or ""),
        str(handoff.get("created_at") or ""),
        str(handoff.get("message") or ""),
    ]
    return "|".join(parts)


def pending_handoffs(config: dict[str, Any], status: dict[str, Any]) -> list[dict[str, Any]]:
    pending = {s.lower() for s in config.get("events", {}).get("pending_handoff_statuses", ["pending"])}
    return [
        handoff
        for handoff in status.get(config.get("schema", {}).get("handoffs_path", "handoffs")) or []
        if isinstance(handoff, dict) and str(handoff.get("status") or "").lower() in pending
    ]


def review_statuses(config: dict[str, Any]) -> set[str]:
    return {value.lower() for value in config.get("events", {}).get("review_statuses", ["review"])}


def is_role_notification(config: dict[str, Any], reason: str) -> bool:
    """Whether a watcher wake asks a task's reviewer to review or an addressee to take a handoff."""
    lowered = reason.lower()
    return lowered == HANDOFF_REASON or lowered in {f"status:{value}" for value in review_statuses(config)}


def stale_role_notification_reason(
    config: dict[str, Any],
    event: dict[str, Any],
    task_map: dict[str, dict[str, Any]],
    pending_handoff_keys: Collection[str],
) -> str | None:
    """Why the board no longer supports a wake `is_role_notification` accepts, or None.

    The watcher's own rules answer it: a handoff is the one it was queued for only
    while that exact handoff is pending, and a review wake is current only while
    the board would still produce it for the same reviewer. `seen_event_keys` is
    not consulted, so dropping a wake neither repeats nor forgets one.
    """
    reason = str(event.get("reason") or "").lower()
    if reason == HANDOFF_REASON:
        handoff = (event.get("metadata") or {}).get("handoff")
        if not isinstance(handoff, dict):
            return "event carries no original handoff."
        if handoff_key(handoff) not in pending_handoff_keys:
            return "the handoff it was queued for is no longer pending."
        if str(handoff.get("task_id") or "") != str(event.get("task_id") or "") or normalize_agent_id(
            str(handoff.get("to") or "")
        ) != normalize_agent_id(str(event.get("target_agent") or "")):
            return "event does not address its original handoff."
        return None
    task_id = str(event.get("task_id") or "")
    task = task_map.get(task_id)
    if not task:
        return "task is not on the board."
    current = build_task_status_event(
        task_id, snapshot_task(task, config["schema"]), str(task.get(config["schema"]["status_field"]) or ""), config
    )
    if current is None or current["reason"].lower() != reason:
        return f"task is no longer in {reason.removeprefix('status:')}."
    if normalize_agent_id(current["target_agent"]) != normalize_agent_id(str(event.get("target_agent") or "")):
        return f"the reviewer is now {current['target_agent']}."
    return None


def enqueue_runtime_events_enabled(config: dict[str, Any]) -> bool:
    return bool(config.get("events", {}).get("enqueue_runtime_events", False))


def build_snapshot(config: dict[str, Any], status: dict[str, Any]) -> dict[str, Any]:
    schema = config["schema"]
    tasks_path = schema["tasks_path"]
    tasks = {
        task.get(schema["task_id_field"]): snapshot_task(task, schema)
        for task in status.get(tasks_path, [])
        if task.get(schema["task_id_field"])
    }
    # Role notifications carry the version and pre-review they observed, including
    # handoffs. A later submission by the same people cannot authorize an old
    # wake/retry, and a run is not credited with a pre-review it started after.
    for task in status.get(tasks_path, []):
        snapshot = tasks.get(task.get(schema["task_id_field"]))
        if snapshot is None:
            continue
        submission = task.get("review_submission")
        if isinstance(submission, dict):
            snapshot["review_head"] = submission.get("remote_sha")
            snapshot["pre_review_at"] = (runtime_ai_status.current_pre_review(task) or {}).get("at")
            if submission.get("source_base"):
                snapshot["source_base"] = submission.get("source_base")
            if submission.get("source_head"):
                snapshot["source_head"] = submission.get("source_head")
        if task.get("approved_head"):
            snapshot["approved_head"] = task["approved_head"]
    pending = pending_handoffs(config, status)
    recent_limit = int(config.get("watcher", {}).get("recent_terminal_limit", DEFAULT_RECENT_LIMIT))
    return {
        "tasks": tasks,
        "recent_terminal_tasks": recent_terminal_summaries(limit=recent_limit),
        "pending_handoff_keys": [handoff_key(item) for item in pending],
        "pending_handoffs": pending,
        "status_updated_at": status.get("updated_at"),
    }


def resolve_target_for_status(task: dict[str, Any], status_value: str, config: dict[str, Any]) -> str | None:
    status_targets = config.get("events", {}).get("status_targets", {})
    target_field = status_targets.get(status_value)
    if not target_field:
        return None
    if target_field == "owner":
        return task.get(config["schema"]["assignee_field"])
    if target_field == "reviewer":
        return task.get(config["schema"]["reviewer_field"])
    return task.get(target_field)


def resolve_target_for_waiting_status(status_value: str, config: dict[str, Any]) -> str | None:
    for pattern in config.get("events", {}).get("waiting_status_patterns", []):
        match = re.match(pattern, status_value)
        if not match:
            continue
        if match.groupdict().get("agent"):
            return match.group("agent")
    return None


def _review_submission_binding(task: dict[str, Any]) -> tuple[str, str, str]:
    """Return `(review_head, source_base, source_head)` for a task snapshot or board record."""
    sub = task.get("review_submission") if isinstance(task.get("review_submission"), dict) else {}
    source_base = str(task.get("source_base") or sub.get("source_base") or "").strip()
    source_head = str(task.get("source_head") or sub.get("source_head") or "").strip()
    review_head = str(task.get("review_head") or sub.get("remote_sha") or source_head or "").strip()
    return (review_head, source_base, source_head)


def build_task_status_event(task_id: str, task: dict[str, Any], new_status: str, config: dict[str, Any]) -> dict[str, Any] | None:
    lower_status = new_status.lower()
    if lower_status in review_statuses(config) and task.get("reviewer"):
        review_head, source_base, source_head = _review_submission_binding(task)
        head_ref = source_head or review_head
        key = f"{task_id}:status:{lower_status}:{task.get('reviewer')}"
        if source_base:
            key = f"{key}:{source_base}:{head_ref}"
        elif head_ref:
            key = f"{key}:{head_ref}"
        return {
            "key": key,
            "task_id": task_id,
            "target_agent": task.get("reviewer"),
            "reason": f"status:{new_status}",
            "task": task,
        }

    waiting_target = resolve_target_for_waiting_status(new_status, config)
    if waiting_target:
        return {
            "key": f"{task_id}:status:{lower_status}:{waiting_target}",
            "task_id": task_id,
            "target_agent": waiting_target,
            "reason": f"status:{new_status}",
            "task": task,
        }

    target = resolve_target_for_status(task, new_status, config)
    if target:
        return {
            "key": f"{task_id}:status:{lower_status}:{target}",
            "task_id": task_id,
            "target_agent": target,
            "reason": f"status:{new_status}",
            "task": task,
        }
    return None


def compute_replay_events(current: dict[str, Any], config: dict[str, Any]) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    for task_id, task in current.get("tasks", {}).items():
        new_status = str(task.get("status") or "")
        if not new_status:
            continue
        event = build_task_status_event(task_id, task, new_status, config)
        if event:
            events.append(event)

    if config.get("events", {}).get("watch_handoffs", True):
        for handoff in current.get("pending_handoffs", []):
            events.append(
                {
                    "key": f"handoff:{handoff_key(handoff)}",
                    "task_id": handoff.get("task_id"),
                    "target_agent": handoff.get("to"),
                    "reason": HANDOFF_REASON,
                    "task": {
                        **current.get("tasks", {}).get(handoff.get("task_id"), {}),
                        "id": handoff.get("task_id"),
                        "next": handoff.get("message"),
                    },
                    "handoff": handoff,
                }
            )
    return events


def compute_events(previous: dict[str, Any], current: dict[str, Any], config: dict[str, Any]) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    previous_tasks = previous.get("tasks", {})
    current_tasks = current.get("tasks", {})
    for task_id, task in current_tasks.items():
        old_task = previous_tasks.get(task_id)
        if not old_task:
            continue

        if config.get("events", {}).get("watch_assignee_changes", True) and task.get("owner") != old_task.get("owner") and task.get("owner"):
            events.append(
                {
                    "key": f"{task_id}:owner:{task.get('owner')}:{task.get('status')}",
                    "task_id": task_id,
                    "target_agent": task.get("owner"),
                    "reason": "assignee_changed",
                    "task": task,
                }
            )

        if config.get("events", {}).get("watch_reviewer_changes", False) and task.get("reviewer") != old_task.get("reviewer") and task.get("reviewer"):
            events.append(
                {
                    "key": f"{task_id}:reviewer:{task.get('reviewer')}:{task.get('status')}",
                    "task_id": task_id,
                    "target_agent": task.get("reviewer"),
                    "reason": "reviewer_changed",
                    "task": task,
                }
            )

        new_status = str(task.get("status") or "")
        old_status = str(old_task.get("status") or "")
        review_binding_changed = (
            new_status.lower() in review_statuses(config)
            and new_status == old_status
            and _review_submission_binding(task) != _review_submission_binding(old_task)
        )
        if new_status == old_status and not review_binding_changed:
            continue

        event = build_task_status_event(task_id, task, new_status, config)
        if event:
            events.append(event)

    if config.get("events", {}).get("watch_handoffs", True):
        previous_pending = set(previous.get("pending_handoff_keys", []))
        for handoff in current.get("pending_handoffs", []):
            key = handoff_key(handoff)
            if key in previous_pending:
                continue
            events.append(
                {
                    "key": f"handoff:{key}",
                    "task_id": handoff.get("task_id"),
                    "target_agent": handoff.get("to"),
                    "reason": HANDOFF_REASON,
                    "task": {
                        **current.get("tasks", {}).get(handoff.get("task_id"), {}),
                        "id": handoff.get("task_id"),
                        "next": handoff.get("message"),
                    },
                    "handoff": handoff,
                }
            )
    return events


def render_wakeup_message(config: dict[str, Any], event: dict[str, Any], target_agent: str) -> str:
    agent = agent_config_for(config, target_agent)
    template_path = resolve_path(agent.get("wake_template") or ".orchestrator/templates/wakeup.txt")
    if template_path is None:
        raise RuntimeError("Unable to resolve wake-up template path")
    context_files = event.get("context_files") or execution_context_files(config, event.get("task_id"))
    target_files = event.get("task", {}).get("artifacts") or []
    task_payload = event.get("task", {}) or {}
    sidecar_guardrails = ""
    if str(task_payload.get("task_class") or "").lower() == "sidecar":
        helper_parent = str(task_payload.get("helper_parent") or "").strip() or "(unknown parent)"
        helper_kind = str(task_payload.get("helper_kind") or "").strip() or "support_slice"
        sidecar_guardrails = (
            "\n這是一個 sidecar support slice，不是主線 canonical 實作。\n"
            f"- Parent Task: {helper_parent}\n"
            f"- Helper Kind: {helper_kind}\n"
            "- 只允許建立或更新支援性材料與 handoff packet。\n"
            "- 不要修改 L1 canonical truth、核心 contract 真相、或主要 runtime/registry/governance 實作。\n"
            "- 盡量把輸出限制在上面列出的相關檔案；若需新增檔案，只能新增 support artifact。\n"
            "- 完成後請交接給指定 reviewer，由 parent owner 決定是否吸收進主線。\n"
        )
    task_id = str(event.get("task_id") or "").strip()
    reason = str(event.get("reason") or "wakeup").strip()
    normalized_reason = reason.lower()
    is_nonmutating = task_payload.get("mutates_canonical") is False or str(task_payload.get("mutates_canonical", "")).strip().lower() == "false"
    agent_display_name = display_name_for(config, agent["id"])
    if normalized_reason == "owned_finalize_dispatch":
        lifecycle_guardrails = (
            "這次是 immutable finalize dispatch。不得修改 tracked files、merge/rebase dev、"
            "建立 commit、push branch 或再次執行 task_finalize.sh。明確禁止執行 pytest、npm test、"
            "build、lint、security scan 與 E2E 等驗證命令；送審前已完成驗證，finalizer 僅讀取與核對 exact approved head 的 "
            "PR、CI 與 receipt。PR 尚未 merge 就保持 review_approved 並退出，merge 後才由 owner 執行 done。"
        )
    elif normalized_reason in {"review_ready_dispatch", "status:review"}:
        lifecycle_guardrails = (
            "這次是 reviewer dispatch。程序退出前必須做出可稽核的 review 決定："
            "發現問題立即 reopen／退回 in_progress。核對已送審的完整 SHA、PR 與 CI。"
            "若已完成獨立審查且沒有問題，CI 仍在執行時請執行 "
            f'AI_NAME={agent_display_name} "$PANTHEON_STATUS_ROOT/scripts/ai-status.sh" pre_review "{task_id}" '
            '"<完整送審SHA>" "<檢查範圍與結論>" 並退出，勿輪詢。'
            "只有同一 SHA 的 CI 全部通過後才可 approve。若已有 pre_review，讀取紀錄並核對該版差異與最新 CI 後再決定。"
            "只新增一般 review note、讓 task 留在 review 會被判為 no-progress failure。"
        )
    elif normalized_reason in {
        "owned_ready_dispatch",
        "owned_in_progress_dispatch",
    }:
        if is_nonmutating:
            lifecycle_guardrails = (
                "這次是 non-mutating owner dispatch。明確禁止建立空 PR、commit、執行 task_finalize.sh 與不必要的測試；"
                f"完成既有狀態交接後，請使用 `AI_NAME={agent_display_name} \"$PANTHEON_STATUS_ROOT/scripts/ai-status.sh\" supersede {task_id or '<task-id>'} \"<checkpoint message>\"` 封存任務。"
            )
        else:
            lifecycle_guardrails = (
                "這次是 owner dispatch。若工作已可送審，程序退出前必須先用 "
                "delivery_toolchain/git/task_finalize.sh 推送 task branch、建立 PR 並原子記錄 review submission；"
                "不得直接 handoff／re_review 製造沒有遠端 PR 證明的 review。只寫『ready/awaiting review』"
                "但不完成正式提交，會被判定為 "
                "no-progress failure。若只完成一段增量，至少要留下新的 task branch commit 或實質 next 狀態。"
            )
    else:
        lifecycle_guardrails = ""
    branch_workflow = config.get("branch_workflow") if isinstance(config.get("branch_workflow"), dict) else {}
    base_branch = str(branch_workflow.get("dev_branch") or "dev")
    task_branch_prefix = str(branch_workflow.get("task_branch_prefix") or "task/")
    task_id_kebab = re.sub(r"[^a-z0-9]+", "-", task_id.lower()).strip("-") if task_id else "none"
    branch_name = f"{task_branch_prefix}{task_id}" if task_id else f"{task_branch_prefix}(none)"
    lane = re.sub(r"[^a-z0-9]+", "-", str(target_agent or "").lower()).strip("-") or "unknown"
    if normalized_reason == "owned_finalize_dispatch":
        branch_work_guardrails = (
            "這是 reviewer-approved immutable head 的 finalize lane：\n"
            f"- 核准分支是 `{branch_name}`；只能讀取與核對，不可更新 branch。\n"
            "- 即使 branch 落後 dev，也不可 merge、rebase、cherry-pick、commit 或 push；merge queue 會在暫存 ref 組合 base。\n"
            "- working tree 若有 tracked diff，回報 blocker 並停止，不可把它納入已核准交付。\n"
            "- 禁止執行 pytest、npm test、build、lint、security scan 與 E2E 等測試或驗證命令；僅讀取 exact approved head 的 PR、CI 與 receipt。"
        )
        finalize_guardrails = (
            "依 `.orchestrator/skills/task-closeout-finalization.md` 的 immutable finalize 流程："
            "僅讀取 exact approved head 的 PR、CI 與 receipt 證據，不得重跑測試；確認 exact approved SHA 的 PR 已 merged，再用 "
            f"`AI_NAME={agent_display_name} \"$PANTHEON_STATUS_ROOT/scripts/ai-status.sh\" done` 結案。"
        )
    elif is_nonmutating and normalized_reason in {"owned_ready_dispatch", "owned_in_progress_dispatch"}:
        branch_work_guardrails = (
            "這是 non-mutating recovery / coordination 任務（mutates_canonical=false）：\n"
            "- 不得切換或建立 task 分支，不執行 `./delivery_toolchain/git/task_start.sh`。\n"
            "- 禁止修改程式庫檔案、禁止建立 commit、禁止建立空 PR，亦不執行 `task_finalize.sh`。\n"
            "- 明確禁止執行 pytest、npm test、build、lint、security scan 與 E2E 等不必要的測試或驗證命令。\n"
            "- 完成既有狀態交接或復原後，使用 `supersede` 封存任務。"
        )
        finalize_guardrails = ""
    elif normalized_reason in {"review_ready_dispatch", "status:review"}:
        submission = task_payload.get("review_submission") if isinstance(task_payload.get("review_submission"), dict) else {}
        source_base = str(task_payload.get("source_base") or submission.get("source_base") or "").strip()
        source_head = str(task_payload.get("source_head") or submission.get("source_head") or "").strip()
        submitted_sha = str(
            source_head
            or task_payload.get("review_head")
            or submission.get("remote_sha")
            or ""
        ).strip()
        # dispatch_engine.build_dispatch_event strips review_submission down to
        # review_head/pre_review_at; ONLY look up source_base/source_head from the
        # canonical status record when the event ITSELF carries a submitted_sha
        # matching the board record. Never invent a fixed SHA or diff command
        # from the current board when submitted_sha is missing (merged deleted-branch
        # tasks can switch between queueing and launch).
        if submitted_sha and (not source_base or not source_head) and task_id and isinstance(config.get("paths"), dict):
            try:
                status_doc = load_status(config)
                tasks_path = (config.get("schema") or {}).get("tasks_path", "tasks")
                task_id_field = (config.get("schema") or {}).get("task_id_field", "id")
                board_task = next(
                    (
                        item for item in (status_doc.get(tasks_path) or [])
                        if isinstance(item, dict) and str(item.get(task_id_field) or "").strip() == task_id
                    ),
                    None,
                )
                board_sub = board_task.get("review_submission") if isinstance(board_task, dict) else None
                if isinstance(board_sub, dict):
                    b_base = str(board_sub.get("source_base") or "").strip()
                    b_head = str(board_sub.get("source_head") or "").strip()
                    b_remote = str(board_sub.get("remote_sha") or "").strip()
                    if b_base and b_head and submitted_sha in {b_head, b_remote}:
                        source_base = source_base or b_base
                        source_head = source_head or b_head
            except (KeyError, OSError, TypeError, ValueError):
                pass
        if submitted_sha:
            sha_ref = submitted_sha
            diff_cmd = (
                f"git diff {source_base}...{source_head}"
                if (source_base and source_head)
                else f"git diff <canonical-source-base>...{sha_ref}"
            )
            source_guidance = (
                f"- 同任務同 SHA（`{sha_ref}`）重審時，重用已核實的唯讀工作樹並使用唯讀 Git 查詢"
                f"（`git show {sha_ref}:<path>`、`{diff_cmd}`、`git ls-tree -r {sha_ref}`）；"
                "禁止以 `git archive`、`cp -r` 或 `git clone` 解包或複製完整專案副本到 `$ORCH_SCRATCH_DIR` 或 `/tmp`。\n"
            )
        else:
            source_guidance = (
                "- 此事件未綁定 submitted SHA；請先於已核實的唯讀工作樹核對 `git rev-parse HEAD` "
                "與 canonical `ai-status.json` 的 `review_submission`（`source_base` / `source_head`）一致，"
                "再以唯讀 Git 查詢核對（`git show HEAD:<path>`、`git diff <canonical-source-base>...HEAD`、`git ls-tree -r HEAD`）；"
                "禁止依臆測的固定 SHA 產生差異指令，亦禁止以 `git archive`、`cp -r` 或 `git clone` 解包或複製完整專案副本到 `$ORCH_SCRATCH_DIR` 或 `/tmp`。\n"
            )
        branch_work_guardrails = (
            "進入 task 審查前，先確認你在正確的審查狀態上：\n"
            f"- 預期審查分支或 exact submitted head：`{branch_name}`（若為 merged PR 則為 exact submitted source 鎖定狀態）。\n"
            f"- 如果目前工作區狀態不對，優先使用 `./delivery_toolchain/git/task_start.sh \"{task_id}\"` 核對，不要手寫臨時 branch 規則。\n"
            "- 審查工作區為唯讀核對；如果 working tree 有未 commit diff，回報 blocker，不要 stash、不要繼續。\n"
            + source_guidance
            + "- 每輪 `$ORCH_SCRATCH_DIR` 保持獨立可寫，僅存放小型審查筆記、差異摘要或測試紀錄；不得共用可寫暫存或刪除他輪暫存。\n"
            "- 若送審 SHA 與先前不同，仍於已核實的工作樹以唯讀 Git 查詢核對新 SHA 與差異，不得解包完整副本。\n"
            "- 不得修改程式碼或推送新 commit；依上述規則執行 pre_review、approve 或 reopen。"
        )
        finalize_guardrails = ""
    else:
        branch_work_guardrails = (
            "進入 task 工作前，先確認你在正確的 branch 上：\n"
            f"- 預期 branch 名稱：`{branch_name}`（從 `{base_branch}` 開出的 per-task branch；task id kebab: `{task_id_kebab}`）。\n"
            f"- 如果目前 branch 不對，優先使用 `./delivery_toolchain/git/task_start.sh \"{task_id}\"`，不要手寫臨時 branch 規則。\n"
            "- 如果 working tree 有未 commit diff 且不屬於這個 task，回報 blocker，不要 stash、不要繼續。\n"
            "- 任何跨檔案或 routing 接點的 task-owned 改動，到可描述的中間狀態就依 worker-anchor-commit 規則做 anchor commit。\n"
            f"- Anchor commit subject 建議：`{task_id}: anchor <scope>`；commit body 保留必要 trailers。"
        )
        finalize_guardrails = ""
    variables = {
        "context_files": "\n".join(f"- {path}" for path in context_files) if context_files else "- AI_COLLABORATION_GUIDE.md",
        "task_id": task_id or "(none)",
        "task_id_kebab": task_id_kebab,
        "lane": lane,
        "base_branch": base_branch,
        "branch_name": branch_name,
        "branch_start_command": f"./delivery_toolchain/git/task_start.sh \"{task_id}\"" if task_id else "./delivery_toolchain/git/task_start.sh <TASK-ID>",
        "anchor_commit_subject": f"{task_id}: anchor <scope>" if task_id else "<TASK-ID>: anchor <scope>",
        "reason": reason,
        "target_files": "\n".join(f"- {path}" for path in target_files) if target_files else "- (none inferred)",
        "sidecar_guardrails": sidecar_guardrails.rstrip(),
        "target_agent_display_name": agent_display_name,
        "lifecycle_guardrails": lifecycle_guardrails,
        "branch_work_guardrails": branch_work_guardrails,
        "finalize_guardrails": finalize_guardrails,
    }
    return render_template(template_path, variables).strip() + "\n"


def queue_delivery_event(config: dict[str, Any], event: dict[str, Any]) -> bool:
    target_agent = event.get("target_agent")
    if not target_agent:
        write_activity_log(
            config,
            {
                "type": "wake_skipped",
                "task_id": event.get("task_id"),
                "message": f"Skipped wake-up with no target agent for reason {event.get('reason')}.",
            },
        )
        return False

    agent = agent_config_for(config, target_agent)
    context_files = event.get("context_files") or execution_context_files(config, event.get("task_id"))
    event["context_files"] = context_files
    message = render_wakeup_message(config, event, target_agent)
    queue_payload = {
        "event_key": event.get("key"),
        "task_id": event.get("task_id"),
        "target_agent": agent["id"],
        "target_display_name": display_name_for(config, agent["id"]),
        "provider": agent.get("provider", agent["id"]),
        "reason": event.get("reason"),
        "message": message,
        "context_files": context_files,
        "target_files": event.get("task", {}).get("artifacts") or [],
        "metadata": {"handoff": event.get("handoff"), "task": event.get("task", {})},
    }
    queue_payload = enqueue_event(config, queue_payload)
    write_activity_log(
        config,
        {
            "type": "wake_queued",
            "task_id": event.get("task_id"),
            "target_agent": display_name_for(config, agent["id"]),
            "delivery_mode": provider_config(
                config, agent.get("provider", agent["id"])
            ).get("delivery_mode", agent.get("adapter", "file_inbox")),
            "message": f"Wake-up queued for supervisor: {event.get('reason')}",
            "queue_event_id": queue_payload["event_id"],
        },
    )
    return True


def trim_seen_events(state: dict[str, Any], max_entries: int) -> None:
    seen = state.get("seen_event_keys", {})
    if len(seen) <= max_entries:
        return
    ordered = sorted(seen.items(), key=lambda item: item[1])
    state["seen_event_keys"] = dict(ordered[-max_entries:])


def run_scan(config: dict[str, Any], state: dict[str, Any], replay: bool) -> bool:
    # The supervisor owns runtime state.  A disabled event transport must not
    # still mirror the canonical task store into that state: the mirror is a
    # stale second truth and used to be rewritten on every loop.
    if not enqueue_runtime_events_enabled(config):
        return False
    status = load_status(config)
    snapshot = build_snapshot(config, status)
    is_first_run = not state.get("initialized_at")
    if is_first_run and not replay and not config.get("watcher", {}).get("replay_on_start", False):
        state["initialized_at"] = utc_now()
        state["last_scan_at"] = utc_now()
        state["tasks"] = snapshot["tasks"]
        state["recent_terminal_tasks"] = snapshot.get("recent_terminal_tasks", [])
        state["pending_handoff_keys"] = snapshot["pending_handoff_keys"]
        save_runtime_state(config, state)
        return False

    events = compute_events(state, snapshot, config)
    if replay:
        merged_events: dict[str, dict[str, Any]] = {}
        for event in compute_replay_events(snapshot, config):
            merged_events[event["key"]] = event
        for event in events:
            merged_events[event["key"]] = event
        events = list(merged_events.values())

    seen = state.setdefault("seen_event_keys", {})
    changed = False
    for event in events:
        if event["key"] in seen and not replay:
            continue
        queued = queue_delivery_event(config, event)
        if queued:
            seen[event["key"]] = utc_now()
            changed = True

    state["initialized_at"] = state.get("initialized_at") or utc_now()
    state["last_scan_at"] = utc_now()
    state["tasks"] = snapshot["tasks"]
    state["recent_terminal_tasks"] = snapshot.get("recent_terminal_tasks", [])
    state["pending_handoff_keys"] = snapshot["pending_handoff_keys"]
    trim_seen_events(state, int(config.get("watcher", {}).get("max_seen_events", 2000)))
    save_runtime_state(config, state)
    return changed


def main() -> int:
    args = parse_args()
    config = load_config(args.config)
    state = load_runtime_state(config)

    poll_interval = args.poll_interval or float(config.get("watcher", {}).get("poll_interval_seconds", 2.0))
    run_scan(config, state, replay=args.replay)
    if args.once:
        return 0

    while True:
        time.sleep(poll_interval)
        state = load_runtime_state(config)
        run_scan(config, state, replay=False)


if __name__ == "__main__":
    raise SystemExit(main())
