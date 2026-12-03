#!/usr/bin/env python3
"""Runtime Release 的階段前置檢查：build、deploy、dev auto 與 staging cleanup 的入場條件。

為什麼需要這一關
----------------

在這一關存在之前，`Runtime Release` 把 `admission`（簽章 lease 驗證）排在
`build` 之前。lease 由 Supervisor 綁定 `manifest_digest` 簽發，而 manifest 的
`components[*].image`、`sbom_refs`、`signature_refs` 只能由 build 產出——於是
「要 build 必須先有 lease，要有 lease 必須先 build」形成循環依賴，
`docs/evidence/gates/RELEASE_MANIFEST.json` 也因此長期停在 `blocked`。

修正方式是把單一管線切成兩個明確階段，而不是新增第二套 workflow：

* ``build``：不需要、也不接受 lease。它只需要 exact release SHA 與 OIDC/WIF，
  產出 immutable image digest、SBOM 與 Cosign 簽章，並寫出 build-once artifact
  handoff（image handoff + candidate release manifest）。
* ``deploy``：不再 build。它必須帶入 build 階段產出的四個 immutable image
  reference，以及一張只授權 ``deploy`` 動作的簽章 Supervisor lease。
* ``auto``：僅限 dev，採用 build 的輸入形狀；實際授權由 automatic_dev.py
  驗證 protected dev 的成功 CI 與同一執行產出的 manifest，接續既有 deploy。
* ``cleanup``：僅限 staging。驗證失敗而被 hold 保留的 ephemeral staging 沒有
  任何既有路徑會銷毀（唯一的 cleanup 呼叫者 ``staging_closeout`` 只在 production
  部署成功後執行），所以由 operator 對單一 release_sha 觸發既有的
  ``staging_lifecycle.py cleanup``。它不 build、不 deploy、不消費 lease 或
  handoff；除了 environment、release_sha、task_id 之外，所有輸入都必須維持空值
  或預設值，任何多餘輸入一律拒絕。staging environment 的 required reviewers 是
  人工核准閘。

這個模組是各階段共用的 fail-closed **輸入形狀**檢查：phase 是否合法、
release_sha 是否為 exact SHA、handoff 是否齊備且 immutable、lease 該不該在。
缺少任何一項一律拒絕並輸出中文收據；收據只記錄 lease 是否存在，永遠不記錄
lease 內容本身。

OIDC/WIF 與其他環境級變數**不在這裡檢查**。跑這個檢查的 job 刻意不綁定任何
GitHub environment（綁上去會把部署核准拉進純輸入驗證），而沒有綁定時
``vars.GCP_WORKLOAD_IDENTITY_PROVIDER`` 只會展開成空字串——在這裡讀它，得到的
永遠是「缺少 OIDC」，與實際設定無關。那一關屬於真的綁了 environment 的 job，
見 ``delivery_toolchain/release/check_release_environment.py``。
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from delivery_toolchain.release.release_manifest import (  # noqa: E402
    RELEASE_PROFILE_FULL,
    build_release_profile,
)

PHASES = ("build", "deploy", "auto", "cleanup")

# cleanup 只接受 environment、release_sha、task_id。下列 dispatch 輸入在 cleanup
# 必須維持 workflow 宣告的預設值（多數為空字串）；帶入任何值都代表呼叫者以為
# 這次執行會 build、deploy 或改變 release 內容，一律拒絕。release_lease 只以
# lease_supplied 進來，image handoff、manifest 座標與 release_profile 另有參數。
CLEANUP_INPUT_DEFAULTS = {
    "auto_ci_run_id": "",
    "data_snapshot_id": "",
    "data_snapshot_uri": "",
    "data_snapshot_object_generation": "",
    "data_snapshot_content_sha": "",
    "data_snapshot_file": "",
    "rollback_manifest": "",
    "initial_release_recovery": "false",
    "external_sources_enabled": "",
    "restore_ab_alembic_revision": "",
}

# `deploy_cloud_run_waji.sh` 以 deploy-by-digest 部署這四個 target；migration job
# 與 worker 共用同一個 image，所以 handoff 只需要四個 reference。
HANDOFF_COMPONENTS = ("api", "web", "worker", "scheduler")

IMAGE_REF_PATTERN = re.compile(r"^[^\s]+@sha256:[0-9a-f]{64}$")
SHA_PATTERN = re.compile(r"^[0-9a-f]{40}$")
MANIFEST_DIGEST_PATTERN = re.compile(r"^sha256:[0-9a-f]{64}$")
RUN_ID_PATTERN = re.compile(r"^[1-9][0-9]*$")

VERIFIER_NAME = "delivery_toolchain/release/check_release_phase.py"
RECEIPT_KIND = "runtime-release-phase-precheck"


def phase_errors(
    *,
    phase: str,
    release_sha: str,
    environment: str,
    images: dict[str, str],
    lease_supplied: bool,
    manifest_run_id: str = "",
    manifest_digest: str = "",
    release_profile: str = RELEASE_PROFILE_FULL,
    dispatch_inputs: dict[str, str] | None = None,
) -> list[str]:
    """回傳所有阻擋這個階段開始執行的理由（中文）；空 list 代表通過。

    ``dispatch_inputs`` 是其餘 workflow_dispatch 輸入（名稱 -> 值），目前只有
    cleanup 階段判讀：它必須涵蓋 ``CLEANUP_INPUT_DEFAULTS`` 的每一個名稱且全部
    維持預設值。
    """

    errors: list[str] = []

    if phase not in PHASES:
        errors.append(f"phase 必須是 {list(PHASES)} 其中之一，實際值為 {phase!r}。")

    if not SHA_PATTERN.fullmatch(release_sha or ""):
        errors.append("release_sha 必須是 40 字元小寫 git SHA；不接受分支名稱或縮寫。")

    if not environment.strip():
        errors.append("environment 不得為空；部署目標必須明確。")

    supplied = {name: value for name, value in images.items() if value.strip()}

    if phase == "auto" and environment != "dev":
        errors.append("auto 階段僅限 dev；staging 與 production 必須人工核准。")

    if phase == "cleanup":
        if environment != "staging":
            errors.append(
                "cleanup 階段僅限 staging；它只銷毀驗證失敗而被 hold 保留的 "
                f"ephemeral staging release，實際值為 {environment!r}。"
            )
        if supplied:
            errors.append(
                "cleanup 階段不得帶入 image handoff（"
                + "、".join(sorted(supplied))
                + "）；cleanup 不部署任何 artifact。"
            )
        if lease_supplied:
            errors.append("cleanup 階段不得帶入 Supervisor lease；lease 只授權 deploy 階段。")
        if manifest_run_id.strip() or manifest_digest.strip():
            errors.append("cleanup 階段不得帶入 manifest_run_id 或 manifest_digest。")
        if release_profile != RELEASE_PROFILE_FULL:
            errors.append(
                f"cleanup 階段不得帶入 release_profile（實際值為 {release_profile!r}）；"
                "必須維持預設值。"
            )
        provided = dispatch_inputs or {}
        missing_inputs = sorted(set(CLEANUP_INPUT_DEFAULTS) - set(provided))
        if missing_inputs:
            errors.append(
                "cleanup 階段無法確認下列 dispatch 輸入維持預設值（未傳入檢查）："
                + "、".join(missing_inputs)
                + "。"
            )
        unknown_inputs = sorted(set(provided) - set(CLEANUP_INPUT_DEFAULTS))
        if unknown_inputs:
            errors.append("cleanup 階段收到未知的 dispatch 輸入：" + "、".join(unknown_inputs) + "。")
        changed = sorted(
            name
            for name, default in CLEANUP_INPUT_DEFAULTS.items()
            if name in provided and provided[name].strip() != default
        )
        if changed:
            errors.append(
                "cleanup 階段只接受 environment、release_sha 與 task_id；下列輸入必須"
                "維持預設值：" + "、".join(changed) + "。"
            )

    if phase in {"build", "auto"}:
        if supplied:
            errors.append(
                "build 階段不得預先指定 image handoff（"
                + "、".join(sorted(supplied))
                + "）；build 階段的職責是產生 handoff，不是消費 handoff。"
            )
        if lease_supplied:
            errors.append(
                "build 階段不得帶入 Supervisor lease；lease 只授權 deploy 階段，"
                "在 build 階段接受 lease 會讓循環依賴重新出現。"
            )
        if manifest_run_id.strip() or manifest_digest.strip():
            errors.append(
                "build 階段不得帶入 manifest_run_id 或 manifest_digest；"
                "build 階段的職責是產生 candidate release manifest，"
                "接受既有 manifest 座標等同讓 build 宣稱自己的產出已被授權。"
            )
        # release profile 會在 build 收尾時封進 manifest digest；但那時 image 已經
        # push、簽章並 attest。未知 profile 或不可進入此 target 的 profile 必須在
        # 這裡、任何雲端寫入之前就拒絕，與 build_release_handoff 用同一份規則。
        try:
            build_release_profile(release_profile, target_environment=environment.strip())
        except ValueError as exc:
            errors.append(
                f"release_profile 不可用於這次 build：{exc}；"
                "必須在推送或簽章任何 image 之前拒絕。"
            )
    elif phase == "deploy":
        missing = [name for name in HANDOFF_COMPONENTS if not images.get(name, "").strip()]
        if missing:
            errors.append(
                "deploy 階段缺少 build-once artifact handoff："
                + "、".join(missing)
                + "；deploy 階段不得重新 build，缺少 artifact 時必須 fail closed。"
            )
        for name in HANDOFF_COMPONENTS:
            value = images.get(name, "").strip()
            if value and not IMAGE_REF_PATTERN.fullmatch(value):
                errors.append(
                    f"{name} 的 image handoff 必須是 immutable @sha256 reference，"
                    f"實際值為 {value!r}；可變 tag 無法證明部署的是同一個 artifact。"
                )
        unknown = sorted(set(supplied) - set(HANDOFF_COMPONENTS))
        if unknown:
            errors.append(
                "handoff 含有非預期的 component（" + "、".join(unknown) + "）。"
            )
        if not lease_supplied:
            errors.append(
                "deploy 階段缺少簽章 Supervisor lease；沒有 lease 就沒有部署授權，"
                "一律 fail closed。"
            )
        # manifest 的傳遞座標。build 與 deploy 是兩次分開的 dispatch，deploy 的
        # checkout 只有 release SHA 上 committed 的 manifest——那份不是這次 build
        # 產出的。缺少座標就沒有 exact manifest 可驗，必須擋在入場。
        run_id = manifest_run_id.strip()
        if not run_id:
            errors.append(
                "deploy 階段缺少 manifest_run_id；必須指名 build 階段那次 workflow run，"
                "deploy 才能取回該次 build 產出的 candidate release manifest artifact。"
            )
        elif not RUN_ID_PATTERN.fullmatch(run_id):
            errors.append(
                f"manifest_run_id 必須是正整數的 GitHub Actions run id，實際值為 {run_id!r}。"
            )
        digest = manifest_digest.strip()
        if not digest:
            errors.append(
                "deploy 階段缺少 manifest_digest；Supervisor lease 是對某一份 manifest "
                "簽發的，沒有指名 digest 就無法證明取回的 artifact 正是那一份。"
            )
        elif not MANIFEST_DIGEST_PATTERN.fullmatch(digest):
            errors.append(
                "manifest_digest 必須是 sha256:<64 位小寫十六進位> digest，"
                f"實際值為 {digest!r}。"
            )
        # deploy 的 scope 只能來自已核准 manifest 內封存的 profile；部署時帶入
        # 不同的 profile 等同用 deploy-only 旗標切換已建置 release 的範圍。
        if release_profile != RELEASE_PROFILE_FULL:
            errors.append(
                f"deploy 階段不得帶入 release_profile（實際值為 {release_profile!r}）；"
                "部署範圍只能取自已核准 manifest 封存的 profile。"
            )

    return errors


def build_receipt(
    *,
    phase: str,
    environment: str,
    release_sha: str,
    task_id: str,
    images: dict[str, str],
    lease_supplied: bool,
    errors: list[str],
    checked_at: datetime,
    manifest_run_id: str = "",
    manifest_digest: str = "",
    release_profile: str = RELEASE_PROFILE_FULL,
) -> dict[str, Any]:
    """組出中文 fail-closed 收據。收據永遠不含 lease 內容或任何 secret 值。"""

    admitted = not errors
    if admitted:
        summary = (
            f"{phase} 階段前置條件全部通過；release_sha={release_sha}、"
            f"environment={environment}。"
        )
    else:
        summary = (
            f"{phase} 階段被拒絕，共 {len(errors)} 項阻擋原因；"
            "此階段不得繼續執行。"
        )
    return {
        "receipt_kind": RECEIPT_KIND,
        "schema_version": 1,
        "verifier": VERIFIER_NAME,
        "phase": phase,
        "environment": environment,
        "release_sha": release_sha,
        "task_id": task_id,
        "admitted": admitted,
        "checked_at": checked_at.astimezone(UTC).replace(microsecond=0).isoformat(),
        # lease 只記錄「有沒有帶」。內容、簽章與 nonce 都不進收據。
        "lease_supplied": lease_supplied,
        "release_profile": release_profile,
        "image_handoff": {
            name: (images.get(name, "").strip() or None) for name in HANDOFF_COMPONENTS
        },
        # manifest 座標不是 secret：run id 與 digest 本來就要能被稽核比對。
        "manifest_handoff": {
            "run_id": manifest_run_id.strip() or None,
            "manifest_digest": manifest_digest.strip() or None,
        },
        "blockers_zh_tw": list(errors),
        "summary_zh_tw": summary,
        "secret_values_redacted": True,
    }


def _boolean(value: str) -> bool:
    return str(value).strip().lower() == "true"


def _write_receipt(receipt: dict[str, Any], receipt_path: Path | None) -> None:
    if receipt_path is None:
        return
    try:
        receipt_path.parent.mkdir(parents=True, exist_ok=True)
        receipt_path.write_text(
            json.dumps(receipt, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
        )
    except OSError as exc:
        print(f"warning: 無法寫入階段收據 {receipt_path}: {exc}", file=sys.stderr)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--phase", required=True)
    parser.add_argument("--environment", required=True)
    parser.add_argument("--release-sha", required=True)
    parser.add_argument("--task-id", default="")
    for name in HANDOFF_COMPONENTS:
        parser.add_argument(f"--{name}-image", default="")
    # lease 只以「有沒有帶」的形式傳入，避免把簽章文件放進 argv。
    parser.add_argument("--lease-supplied", default="false")
    parser.add_argument("--manifest-run-id", default="")
    parser.add_argument("--manifest-digest", default="")
    parser.add_argument("--release-profile", default=RELEASE_PROFILE_FULL)
    # 其餘 dispatch 輸入，形如 NAME=VALUE；cleanup 階段要求它們全部維持預設值。
    parser.add_argument("--dispatch-input", action="append", default=[])
    parser.add_argument("--receipt", type=Path, default=None)
    args = parser.parse_args(argv)

    images = {name: getattr(args, f"{name}_image") or "" for name in HANDOFF_COMPONENTS}
    lease_supplied = _boolean(args.lease_supplied)
    dispatch_inputs = dict(item.partition("=")[::2] for item in args.dispatch_input)

    errors = phase_errors(
        phase=args.phase,
        release_sha=args.release_sha,
        environment=args.environment,
        images=images,
        lease_supplied=lease_supplied,
        manifest_run_id=args.manifest_run_id or "",
        manifest_digest=args.manifest_digest or "",
        release_profile=args.release_profile,
        dispatch_inputs=dispatch_inputs,
    )
    receipt = build_receipt(
        phase=args.phase,
        environment=args.environment,
        release_sha=args.release_sha,
        task_id=args.task_id,
        images=images,
        lease_supplied=lease_supplied,
        errors=errors,
        checked_at=datetime.now(UTC),
        manifest_run_id=args.manifest_run_id or "",
        manifest_digest=args.manifest_digest or "",
        release_profile=args.release_profile,
    )
    _write_receipt(receipt, args.receipt)

    if errors:
        print(f"Runtime Release {args.phase} 階段前置檢查未通過：", file=sys.stderr)
        for error in errors:
            print(f"- {error}", file=sys.stderr)
        return 1

    print(receipt["summary_zh_tw"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
