# Dev 發版連續兩次停在映像建置階段：原因與 staging 候選可否建置

- 紀錄卡：ODP-STAGING-ADMISSION-P10-20261226-DEV-2
- 原卡與接回位置：ODP-STAGING-ADMISSION-P10-20261226，作為甘特圖修正合併後能否建置新候選的依據
- 查證時間：2026-12-31T20:55Z 至 20:57Z（文中時間皆為 UTC）
- 方法：只讀 GitHub Actions 日誌與 repo，並用假工具離線重現。沒有連線雲端，沒有觸發或重跑 workflow。

## 結論

**目前不能建置新的 staging 候選。** 最近一次標籤查詢（2026-12-31T20:42:44Z）被登錄庫以帳務停用拒絕，之後沒有新的發版 run，也就沒有恢復的證據。staging 建置使用同一個專案與登錄庫，會走同一個查詢步驟。

兩次失敗停在不同步驟，要分開看：

| run | 候選 | 第一個失敗步驟 | 判定 |
| --- | --- | --- | --- |
| 53031277632 | `819c16e9bf` | 標籤查詢 | **外部條件：帳務停用**（`category=billing_disabled`） |
| 53029960617 | `774b1bb33a` | 映像發布，`oday-web` 的 `cosign sign` | **未知**，日誌沒有留下原因 |

- 兩次都沒有找到程式缺陷，因此沒有要修正的檔案。
- 帳務停用的確切時間與原因未知。登錄庫最後一次確認可用是 20:25:03Z，第一次確認被拒是 20:42:44Z。

## 需要誰做什麼

**由有專案 `odayplus-runtime-20260825`（編號 767864276141）帳務權限的人處理：**

1. 查看專案是否仍連結有效的帳務帳戶，以及該帳戶的付款狀態，並恢復帳務。
2. 查明再次停用的原因。前一次有紀錄的是 2026-12-24，當時的停用與恢復原因也沒有紀錄。

恢復後，看下一次發版的建置 job：

1. 「Look up existing release image tags in Artifact Registry」為 success，日誌沒有 `category=billing_disabled`。
2. 「Build, publish, sign, and attest immutable container images」為 success。若是全新候選，日誌應有推送 digest、簽章、驗證、SBOM 證明各四筆。
3. 「Publish immutable image handoff」與「Publish candidate release manifest」為 success。

只有第 1 項通過，不能證明 run 53029960617 的簽章問題也已消失，必須看到第 2 項。

## 兩次失敗的紀錄

兩次都是 `Deploy Dev` 的 dev 自動發版，attempt 都是 1，失敗的 job 都是「Build once and publish the immutable artifact handoff」。後續的 admit 與部署 job 都是 skipped。

### run 53029960617

- 候選：`774b1bb33a63ca4d2ef9c70d205e5c7940b64499`（PR #2310 的合併）
- job：164206657150，20:09:20 至 20:25:12
- 第一個失敗步驟：第 23 步「Build, publish, sign, and attest immutable container images」，20:20:24 至 20:25:05
- 前一步的標籤查詢成功，`EXISTING_COUNT: 0`，四個標籤原本都不存在。

```text
2026-12-31T20:25:00.5567737Z release-774b1bb33a63ca4d2ef9c70d205e5c7940b64499: digest: sha256:a5c6706a5de106567c5943fc13f8cc2203b123f20683eea5f1a61122628afdbb size: 1881
2026-12-31T20:25:03.4370462Z Running: cosign sign --yes asia-east1-docker.pkg.dev/odayplus-runtime-20260825/oday-plus-dev/oday-web@sha256:a5c6706a5de106567c5943fc13f8cc2203b123f20683eea5f1a61122628afdbb
2026-12-31T20:25:05.0711555Z Error: cosign sign failed (attempt 1/3, exit 1); non-retryable diagnostics withheld.
2026-12-31T20:25:05.0875483Z ##[error]Process completed with exit code 1.
```

| 映像 | 推送完成 | digest | 簽章、驗證、SBOM 證明 |
| --- | --- | --- | --- |
| `oday-api` | 20:21:04Z | `sha256:5fb9ab41a6478f62224712ade2dfbb129f23666a35e5f619c8fc6c95f6d7dcc7` | 三項都成功 |
| `oday-worker` | 20:23:04Z | `sha256:acc3e257db076a70e39b27178554e6cb87b983f94f65eeab8d314fe91b541e84` | 三項都成功 |
| `oday-scheduler` | 20:23:29Z | `sha256:814612d15365685dac2d9f930d82dae41e34f5fa2d538110443891da6c5c3f19` | 三項都成功 |
| `oday-web` | 20:25:00Z | `sha256:a5c6706a5de106567c5943fc13f8cc2203b123f20683eea5f1a61122628afdbb` | **簽章失敗**，驗證與 SBOM 證明未執行 |

**原因為什麼是未知：** `sign_images.sh` 為避免洩漏憑證，不印 cosign 原文。離線以假 `cosign` 分別回傳帳務、權限、連線中斷與 Rekor 503 的錯誤，四種都得到上面同一行訊息。

- 帳務停用：有可能。17 分鐘後就確認帳務被拒，但這只是時間接近，不是證明。
- 暫時性網路或簽章服務錯誤：無法排除。
- 程式缺陷：沒有證據。同一 job 以同一腳本剛完成另外三個映像的簽章。

### run 53031277632

- 候選：`819c16e9bf962d843c87674f49a83b1d0aea44ae`（PR #2311 的合併，查證時的 `origin/dev`）
- job：164217334449，20:33:33 至 20:42:47
- 第一個失敗步驟：第 22 步「Look up existing release image tags in Artifact Registry」，20:42:42 至 20:42:44
- 第 23 步以後的發布步驟都是 skipped，沒有建置、推送或簽章。

```text
2026-12-31T20:42:44.1850392Z Error: Artifact Registry lookup failed for 'asia-east1-docker.pkg.dev/odayplus-runtime-20260825/oday-plus-dev/oday-api:release-819c16e9bf962d843c87674f49a83b1d0aea44ae' (category=billing_disabled, exit=1).
2026-12-31T20:42:44.1852461Z Error: cannot verify whether release image tag 'asia-east1-docker.pkg.dev/odayplus-runtime-20260825/oday-plus-dev/oday-api:release-819c16e9bf962d843c87674f49a83b1d0aea44ae' exists; refusing to build.
2026-12-31T20:42:44.1864713Z ##[error]Process completed with exit code 1.
```

- **這是查詢失敗，不是標籤只存在一部分。** 後者的訊息是 `release image tag set is incomplete`，日誌沒有出現。查詢停在第一個映像 `oday-api`，四個標籤是否存在未知。
- **不是網路、權限或登入錯誤。** `resolve_image_digest` 只在 gcloud 的錯誤符合帳務或帳號停用字樣時回報 `billing_disabled`。離線以假 `gcloud` 執行同一函式，帳務錯誤得到 `billing_disabled`；權限、網路、登入與無法辨識的錯誤各得到其他類別；找不到映像則回傳 3，不算失敗。
- **限制：** 函式不印 gcloud 原文，所以這次沒有登錄庫的帳務原句。

## 與先前紀錄對照

12 月 24 日的資料取自 [release-run-comparison.md](../DEV-FIX-EEFA9ACAC44D5A0C/release-run-comparison.md)。

| 項目 | 12-24 帳務停用，run 51625661233 | 最近一次成功建置，run 53006582201 | run 53029960617 | run 53031277632 |
| --- | --- | --- | --- | --- |
| 候選 | `5492332f2a` | `678bc1cbe8` | `774b1bb33a` | `819c16e9bf` |
| 建置 job | 159575111868 | 164129925308 | 164206657150 | 164217334449 |
| 標籤查詢 | 被拒，16:49:54Z | 成功，17:35:26Z | 成功，20:20:24Z | 被拒，20:42:44Z |
| category | `billing_disabled` | 無 | 無 | `billing_disabled` |
| 推送／簽章／驗證／SBOM 證明 | 未執行 | 4／4／4／4 | 4／3／3／3 | 未執行 |
| runner 映像版本 | 未比對 | 20261214.36.1 | 20261220.41.1 | 20261214.36.1 |

- 兩次 `billing_disabled` 的錯誤行，去掉時間戳與候選 SHA 後完全相同。
- **建置與發布輸入沒有變更。** 成功的 `678bc1cbe8` 與兩個失敗候選之間，下列路徑的差異為空：`infra/docker`、`infra/vendor`、`uv.lock`、`package-lock.json`、`pyproject.toml`、`.dockerignore`、`deploy-dev.yml`、`delivery_toolchain/security`、`cloud_run_release_traffic.sh`。
- **發版流程有一項變更，但不是失敗點。** PR #2310 改了 `delivery_toolchain/release/automatic_dev.py` 與 `ci.yml` 的 CI 結果重用。使用該程式的「Discover the last successfully deployed dev manifest」在兩次 run 都成功。
- PR #2311 另外改了 `models/model_ready/storage.py`，屬於應用程式碼。run 53031277632 在建置前就停止，與它無關。
- run 53029960617 的 runner 映像較新。同一 job 前三個映像簽章都成功，所以沒有證據指向 runner。

## 之後的發版 run

2026-12-31T20:56:34Z 查詢時，最新的發版 run 仍是 53031277632。**尚未觀測到恢復。**

## 對 staging 候選的影響

| 問題 | 答案 |
| --- | --- |
| staging 是否用同一登錄庫 | 是。最近一次成功的 staging 建置 run 52634728103（`b1a6430c0a`）的專案、區域與儲存庫都和 dev 相同 |
| 現在能否建置新候選 | 不能，須先恢復帳務，並看到上述恢復訊號 |
| 最新 dev `819c16e9bf` 的 CI | merge_group 53025654636 與 push 53031135255 都是 success，阻擋建置的不是 CI |
| `774b1bb33a` 能否當候選 | 不建議。四個標籤都已推送，再次執行會走重用路徑，只驗證、不補簽章；`oday-web` 若沒有有效簽章就會被拒 |
| 甘特圖修正合併後 | 用合併後的新 dev SHA。標籤以 SHA 命名，不會碰到 `774b1bb33a` 的標籤 |
| 已建置的 `b1a6430c0a` | 不需重新建置。帳務未恢復時能否部署未知，本次沒有查證 |

甘特圖修正合併後，建置新候選前要全部符合：帳務已恢復、該 SHA 的必要 CI 成功、改動已通過獨立審查。

原卡第 5 項仍需使用者本人在 GitHub 核准。本文件不代表部署或驗收通過。

## 重現方式

```bash
R=alfloop-dev/odayplus
for J in 164129925308 164206657150 164217334449; do
  gh api --allow-escape-sequences "repos/$R/actions/jobs/$J/logs" | grep -vF '[36;1m' > "$J.log"
  echo "== $J"
  grep -E 'EXISTING_COUNT:|digest: sha256:.*size|Signature generated and|Verification PASSED|SBOM attestation generated and|lookup failed for|cosign sign failed|Process completed' "$J.log"
done

# 建置與發布輸入的差異應為空
for C in 774b1bb33a 819c16e9bf; do
  git diff --stat 678bc1cbe8 "$C" -- infra/docker infra/vendor uv.lock package-lock.json \
    pyproject.toml .dockerignore .github/workflows/deploy-dev.yml \
    delivery_toolchain/security product_ops/deployment/cloud_run_release_traffic.sh
done

# 是否已有新的發版 run
gh run list -R "$R" --workflow deploy-dev.yml -L 5

# 離線重現訊息：假工具只回傳 FAKE_ERR，不連線
D=$(mktemp -d)
printf '#!/bin/bash\necho "$FAKE_ERR" >&2\nexit 1\n' | tee "$D/gcloud" > "$D/cosign"
chmod +x "$D/gcloud" "$D/cosign"
for E in 'This API method requires billing to be enabled.' 'PERMISSION_DENIED: denied' \
  'connection reset by peer' 'rekor 503 Service Unavailable'; do
  FAKE_ERR="ERROR: $E" PATH="$D:$PATH" bash -c \
    'source product_ops/deployment/cloud_run_release_traffic.sh; resolve_image_digest example.invalid/r/i:t'
  FAKE_ERR="ERROR: $E" PATH="$D:$PATH" bash delivery_toolchain/security/sign_images.sh \
    sign example.invalid/r/i@sha256:0
done
```
