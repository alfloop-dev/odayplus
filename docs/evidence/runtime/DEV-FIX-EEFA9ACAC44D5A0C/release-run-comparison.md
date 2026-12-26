# dev 發版映像發布失敗比對

- 紀錄卡：DEV-FIX-EEFA9ACAC44D5A0C（原卡，本次更新）；子卡 -DEV（run 51571131136）、-DEV-2（run 51582577097 及其後）、-DEV-3（run 51598991962）、-DEV-4（run 51625661233）
- 接回位置：DEV-FIX-6D87A6B140C433A0（實際發版與外部驗收仍屬該卡）
- 查證日期：2026-12-24（文中時間皆為 UTC）
- 方法：只讀 GitHub Actions 日誌與 repo 內容，並執行離線測試。未連線雲端，未觸發或重跑 workflow。

## 現況與結論

**映像發布已恢復。** run 51634288033 首次通過標籤查詢，四個映像都完成推送、簽章、驗證與 SBOM 證明。

**先前五次失敗都是登錄庫的帳務拒絕，不是程式缺陷。** 專案是 `odayplus-runtime-20260825`（編號 767864276141）。

| 觀測 | 時間 | 來源 |
| --- | --- | --- |
| 最近一次被拒 | 2026-12-24T16:49:54Z | run 51625661233，標籤查詢 |
| 首次恢復正常 | 2026-12-24T17:40:51Z | run 51634288033，標籤查詢完成 |

**未知：** 帳務恢復的確切時間與原因，以及當初停用的時間與原因。日誌都沒有記載，也沒有直接查詢帳務設定。兩個觀測時間之間沒有其他發版 run。

**判定為外部原因的依據：** 被拒的候選 `5492332f2a` 與通過的候選 `374675f072`，建置與發布輸入完全相同（比對路徑見「重現方式」），結果卻不同。

## run 51634288033：映像發布成功

候選 `374675f0725af8f1dbdddc30cdeadb8b2ad448c0`（PR #2101 的合併），job 159603333213，結論 success。

| 步驟 | 起訖 | 結論 |
| --- | --- | --- |
| Look up existing release image tags in Artifact Registry | 17:40:43 至 17:40:51 | success |
| Build, publish, sign, and attest immutable container images | 17:40:51 至 17:46:49 | success |
| Write the build-once artifact handoff | 17:46:49 至 17:46:50 | success |
| Publish immutable image handoff | 17:46:50 | success |
| Publish candidate release manifest | 17:46:50 至 17:46:51 | success |

查詢結果是 `EXISTING_COUNT: 0`，也就是四個標籤原本都不存在，因此走完整建置路徑。

四個映像的推送 digest：

| 映像 | 推送完成 | digest |
| --- | --- | --- |
| `oday-api` | 17:41:40Z | `sha256:0ac23f81619c0260a0368dd056ea658860a3e30f55a25720807e7ac2e61cd817` |
| `oday-worker` | 17:43:57Z | `sha256:1e914fe1c2c4e421875e155e1060ae5db1d389e2c6082b8b5c76af39a6d9dc1c` |
| `oday-scheduler` | 17:44:24Z | `sha256:5526c14e76f0f450359f77c1dc0e9765d0fcc9ef737a7fbbc20aaede71f20452` |
| `oday-web` | 17:46:08Z | `sha256:cee6bfecc79beb77f66cd31d2f4450482789424459c7953e1b614ada04a3d2ec` |

每個映像的簽章、驗證與 SBOM 證明都有成功訊息。最後兩欄是流程從登錄庫解析回來的簽章與 SBOM 證明 digest：

| 映像 | 簽章成功 | `Verification PASSED.` | SBOM 證明成功 | 簽章 digest | SBOM 證明 digest |
| --- | --- | --- | --- | --- | --- |
| `oday-api` | 17:41:50Z | 17:41:53Z | 17:42:01Z | `sha256:cba53037f458e9209bccbe209a64347741410892406acae55c82f48e346545c7` | `sha256:5c6b92f9957cc27d10e0e6ecac5b482afa84bf9c5d554e823e41a5d86f2be530` |
| `oday-worker` | 17:44:09Z | 17:44:12Z | 17:44:18Z | `sha256:5c7503c36b335af88add01da7b3b2ce226681db9c3c863ce19052e5642690bf5` | `sha256:63f394bdd0682c2cc54c63ffc1c29fd705298a5bfc4d45ae03b1e1fee5e580d5` |
| `oday-scheduler` | 17:44:31Z | 17:44:33Z | 17:44:40Z | `sha256:ec44fd8a53a07815c4cef336f2f917a125be02f26076ee38305e43a6a1dce9f0` | `sha256:cf48a06be013251b6463d1aae26c9e55b9b10891bc36a11e3c60b77cc2585ccd` |
| `oday-web` | 17:46:20Z | 17:46:24Z | 17:46:31Z | `sha256:0f118b1fa624988b58708607a6b8a0fbf8edee79fa33fe1a69735beaf6d28b91` | `sha256:e199eeb965209e7e366858aa40db6b1c3c682bc87ed6cad8b7b432464ab9062f` |

整份 job 日誌（含腳本回顯）搜尋 `requires billing to be enabled` 與 `category=billing_disabled`，都是 0 筆。

### 部署結果（與映像發布分開看）

run 51634288033 整體結論為 success，18:01:56Z 結束。

- **admit：** job 159611582908 成功，17:47:55Z 結束。
- **部署：** job 159612106215「Deploy the admitted artifact by immutable digest」成功，18:01:55Z 結束，使用的四個 digest 與上表相同。日誌有 `Cloud Run deployment passed all live-data gates`。

**這不是業務驗收通過。** 同一份部署日誌明確記錄完整產品驗收未核准，六條業務流程都是 `NOT_ADMITTED`：

```text
2026-12-24T18:01:11.2251986Z Full product acceptance: NOT_ADMITTED journeys={'operations': 'NOT_ADMITTED', 'growth': 'NOT_ADMITTED', 'expansion': 'NOT_ADMITTED', 'governance': 'NOT_ADMITTED', 'franchise': 'NOT_ADMITTED', 'intake': 'NOT_ADMITTED'}
2026-12-24T18:01:11.2252920Z   - business_journeys:admission [release-profile]: release profile 'dev-admin' has no full business acceptance admission
```

更新的 run 51639013305（候選 `95fca5528a`）在 18:08:40Z 查詢時仍在建置 job，尚未執行到標籤查詢，結果未知。

## 標籤是否只發布一部分，以及重跑結果

以下依日誌與程式判讀，沒有直接讀取登錄庫。行號以 `95fca5528a` 的 `deploy-dev.yml` 為準。

| 候選 | 標籤狀態 | 同一候選再次執行到此步驟的結果 |
| --- | --- | --- |
| `374675f072` | 四個都已發布，不是只發布一部分 | 走重用路徑：只驗證既有簽章，不重建、不推送、不重簽 |
| `53021cfcaf`、`878025eebf`、`d770e5936f` | 日誌沒有 api 推送完成的 digest，另外三個未開始；沒有只發布一部分的證據 | 若四個都不存在，會全部重新建置 |
| `7b331d2230`、`5492332f2a` | 查詢 api 時就被拒，未建置也未推送；既有標籤狀態未知 | 由查詢結果決定：四個都有就重用，都沒有就建置，只有一部分就拒絕 |

重用路徑的依據：

- 查詢步驟只接受 0 個或 4 個標籤，其他數量會拒絕重建（第 771 至 774 行）。
- 數量為 4 時，直接使用既有 digest，並對四個映像逐一驗證（第 820 至 834 行）。
- 測試 `test_tag_lookup_complete_set_reuses_digests_and_verifies_only` 執行這兩個真實步驟，確認沒有任何 docker 呼叫，且簽章腳本只被呼叫四次 `verify`。

**限制：** dev 已有較新的合併（`95fca5528a`），上表各候選若走自動發版，會先因 superseded 被拒，不會執行到此步驟。重用路徑至今只有離線測試，尚無真實 run 的紀錄。

## 原卡七項驗收對照

| # | 驗收 | 結果 | 依據 |
| --- | --- | --- | --- |
| 1 | 記錄 run 51543780301 的失敗原文、映像與子步驟 | 符合 | job 159301928581，api 的 `docker push`，08:32:09Z；原文見下方 |
| 2 | 與最近一次通過的發版比對，說明根因 | 符合 | 失敗前最近一次通過是 run 51527515415，見「逐項比對」；恢復後是 run 51634288033 |
| 3 | 若為程式缺陷，離線重現並修正 | 不適用 | 根因是外部帳務，沒有要修正的缺陷。PR #2102 只把標籤查詢拆成獨立步驟，讓失敗容易辨識 |
| 4 | 簽章、驗證、SBOM 任一失敗仍拒絕發版，既有負例保留 | 符合 | 見下方「拒絕發版的檢查」 |
| 5 | 說明標籤是否只發布一部分與重跑結果 | 符合 | 見上一節 |
| 6 | 受影響的測試檔全部實跑並列出略過數 | 符合 | 見下方「測試結果」 |
| 7 | 非作者獨立審查並通過同版 CI | **待完成** | 由 Antigravity2 審查本次 PR |

驗收 1 的原文，不含憑證：

```text
2026-12-24T08:32:09.0277474Z error from registry: This API method requires billing to be enabled. Please enable billing on project #767864276141 by visiting https://console.developers.google.com/billing/enable?project=767864276141 then retry. If you enabled billing for this project recently, wait a few minutes for the action to propagate to our systems and retry.
```

子卡的合併紀錄：

| 子卡 | PR | 合併 SHA |
| --- | --- | --- |
| -DEV | #2099 | `d770e5936fee57e39d75a3ef94827499f5de16a7` |
| -DEV-2 | #2100 | `7b331d22305824ad68260c09fce22ebc96d62fd0` |
| -DEV-3 | #2102 | `5492332f2af2ca540df0935249a6a084ad8b14a5` |
| -DEV-4 | #2103 | `95fca5528a117848a4dbfd05a20d72fc699bd74f` |

### 拒絕發版的檢查

- `sign_images.sh` 與 `test_sign_images.py` 自 `53021cfcaf` 起沒有變更。`test_deploy_workflow_contract.py` 只有新增，沒有刪除任何一行。
- 用既有測試的假工具執行真實的兩個 workflow 步驟，並讓簽章腳本的指定操作以 exit 7 失敗：

| 路徑 | 失敗的操作 | 步驟 exit | 停止前的動作 | 是否產生交接資料 |
| --- | --- | --- | --- | --- |
| 建置 | sign | 7 | 推送 api | 否 |
| 建置 | verify | 7 | 推送 api、簽章 | 否 |
| 建置 | attest | 7 | 推送 api、簽章、驗證 | 否 |
| 重用 | verify | 7 | 無 | 否 |

這是一次性的探針，沒有加入 repo。它也顯示：如果 api 推送後才在簽章、驗證或 SBOM 失敗，同一候選就只有 api 標籤，重跑會被拒絕，需要新的 dev 候選。這五次帳務拒絕都不屬於這種情況。

### 測試結果

在 `95fca5528a` 上執行，本次變更只有本文件：

| 測試檔 | 通過 | 失敗 | 略過 |
| --- | --- | --- | --- |
| `tests/release/test_sign_images.py` | 2 | 0 | 0 |
| `tests/ops/test_deploy_workflow_contract.py` | 274 | 0 | 0 |
| `tests/security/test_release_signing_retry.py`（加跑） | 118 | 0 | 0 |
| `tests/security/test_supply_chain_security_gate.py`（加跑） | 37 | 0 | 0 |

最後一個檔案首次執行時，`test_sbom_and_provenance_present_and_valid` 失敗，因為本機沒有安裝 `node_modules`，無法重算套件授權。執行 `npm ci` 後單獨重跑該項即通過，SBOM 檔案沒有更動。

## 各次發版 run 的定因

以 2026-12-24T18:08:40Z 的查詢為準，新的在前：

| run | 候選 | job | 停在哪一步 | 定因 |
| --- | --- | --- | --- | --- |
| 51639013305 | `95fca5528a` | 159621806981 | 執行中 | 未知 |
| 51634288033 | `374675f072` | 159603333213 | 無，全部完成 | **成功** |
| 51625661233 | `5492332f2a` | 159575111868 | 獨立的標籤查詢步驟，api，16:49:54Z | **帳務拒絕** |
| 51598991962 | `7b331d2230` | 159485098563 | 映像步驟內的標籤查詢，api，14:07:46Z | **帳務拒絕** |
| 51594240421 | `50eac59d59` | 159469683937 | 「Discover the last successfully deployed dev manifest」，13:35:27Z | superseded，設計上的安全拒絕 |
| 51582577097 | `d770e5936f` | 159430804536 | 映像步驟，api `docker push`，12:28:27Z | **帳務拒絕** |
| 51580030554 | `ea6fc84541` | 159422487006 | 同 51594240421 的步驟，12:07:51Z | superseded，設計上的安全拒絕 |
| 51571131136 | `878025eebf` | 159393305869 | 映像步驟，api `docker push`，11:19:01Z | **帳務拒絕** |
| 51564259318 | `f3e01ded11` | 159373049582 | 同 51594240421 的步驟，10:38:21Z | superseded，設計上的安全拒絕 |
| 51543780301 | `53021cfcaf` | 159301928581 | 映像步驟，api `docker push`，08:32:09Z | **帳務拒絕** |

superseded 的 run 都略過映像步驟，不能用來判斷帳務當時是否正常。

## 重現方式

```bash
R=alfloop-dev/odayplus
gh api --allow-escape-sequences "repos/$R/actions/jobs/159603333213/logs" > ok.log
# 應為 0
grep -cE 'requires billing to be enabled|category=billing_disabled' ok.log
# 略過腳本回顯；digest、簽章、驗證、SBOM 各 4 行
grep -vF '[36;1m' ok.log | grep -E \
  'EXISTING_COUNT:|digest: sha256:|Signature generated|Verification PASSED|SBOM attestation generated|SIGNATURE_REFS:|SBOM_REFS:'
gh api "repos/$R/actions/runs/51634288033/jobs" \
  --jq '.jobs[] | "\(.name): \(.conclusion)", (.steps[] | "  \(.name): \(.conclusion) \(.completed_at)")'

# 被拒與通過的候選，建置與發布輸入的差異應為空
git diff --stat 5492332f2a 374675f072 -- \
  infra/docker infra/vendor uv.lock package-lock.json pyproject.toml .dockerignore \
  .github/workflows/deploy-dev.yml delivery_toolchain/security \
  product_ops/deployment/cloud_run_release_traffic.sh

uv run --frozen --python 3.12 pytest -o addopts= -q -rs \
  tests/release/test_sign_images.py tests/ops/test_deploy_workflow_contract.py
```

---

以下是各次失敗當時的詳細紀錄。其中的「下一次發版」與「恢復帳務後」等段落是當時的預期，現況以上文為準。

## run 51625661233：獨立查詢步驟首次真實執行

**失敗類別是帳務停用，不是程式缺陷。** PR #2102 新增的「Look up existing release image tags in Artifact Registry」步驟依設計辨識並停止，因此 workflow 與測試都不修改。

候選 `5492332f2af2ca540df0935249a6a084ad8b14a5`（PR #2102 的合併），job 159575111868，該步驟執行於 16:49:52 至 16:49:54：

```text
2026-12-24T16:49:54.0252093Z Error: Artifact Registry lookup failed for 'asia-east1-docker.pkg.dev/odayplus-runtime-20260825/oday-plus-dev/oday-api:release-5492332f2af2ca540df0935249a6a084ad8b14a5' (category=billing_disabled, exit=1).
2026-12-24T16:49:54.0255920Z Error: cannot verify whether release image tag 'asia-east1-docker.pkg.dev/odayplus-runtime-20260825/oday-plus-dev/oday-api:release-5492332f2af2ca540df0935249a6a084ad8b14a5' exists; refusing to build.
2026-12-24T16:49:54.0271106Z ##[error]Process completed with exit code 1.
```

- **映像與 exit 值：** 停在第一個查詢的映像 `oday-api`。`gcloud` 與步驟的 exit 值都是 1。web、worker、scheduler 尚未查詢，四個標籤是否存在仍未知。
- **與 run 51598991962 相同：** 該 run（job 159485098563，候選 `7b331d2230`，14:07:46Z）的兩行錯誤，除時間戳與候選 SHA 外完全相同，SHA-256 都是 `674a559ef44657c4b8012df538e0d5828a3e41de9fec7d267249163b4b4401ac`。當時查詢還在映像發布步驟內，現在由獨立步驟回報。
- **環境變數：** 專案、區域、儲存庫、四個映像名稱與 `IMAGE_TAG` 都有值，組出的映像路徑正確。
- **登入：** 「Authenticate to Google Cloud (WIF)」與「Set up Cloud SDK」都成功，後者的日誌有 `Successfully authenticated`。
- **查詢指令：** 日誌回顯的腳本與 PR #2102 一致。查詢函式 `resolve_image_digest` 所在的 `cloud_run_release_traffic.sh`，在兩個候選之間沒有變更。
- **拒絕發版仍有效：** 映像發布步驟與後面的 handoff、manifest 步驟都是 skipped，沒有建置、推送或簽章。後續驗證租約、admit 與部署的 job 也都是 skipped。

**判定依據與限制：** 查詢函式為避免洩漏憑證，不會印出 `gcloud` 的 stderr，所以這兩次 run 的日誌只有分類結果，沒有登錄庫的帳務原句。判定為帳務停用的依據是：

1. `billing_disabled` 只在 stderr 符合帳務或帳號停用字樣時產生（該候選的 `cloud_run_release_traffic.sh:60-61`）。離線以假 `gcloud` 執行同一函式，帳務原句得到 `billing_disabled`；權限不足、登入失效、參數錯誤與找不到指令都得到其他類別。
2. 同一專案、同一登錄庫在同日三次 `docker push` 被拒，日誌留有 `requires billing to be enabled` 的完整原句，見後文。

**恢復帳務後要看的訊號：** 下一次 dev 發版的這個查詢步驟結論為 success，日誌沒有 `category=billing_disabled`，並且映像發布步驟開始執行。其後的推送、簽章、驗證與 SBOM 訊號，仍依「Human/Ops 恢復帳務後的核對訊號」。查詢步驟成功只證明標籤可以查詢，不代表映像已發布或發版已完成。

重現方式：

```bash
R=alfloop-dev/odayplus
for J in 159575111868 159485098563; do
  gh api --allow-escape-sequences "repos/$R/actions/jobs/$J/logs" | grep -vF '[36;1m' \
    | grep -E 'lookup failed for|cannot verify whether' > "lookup-$J.txt"
  cat "lookup-$J.txt"
  cut -d' ' -f2- "lookup-$J.txt" | tr -d '\r' \
    | sed -E 's/release-[0-9a-f]{40}/release-<SHA>/' | sha256sum
done
gh api "repos/$R/actions/runs/51625661233/jobs" \
  --jq '.jobs[] | "\(.name): \(.conclusion)", (.steps[] | "  \(.name): \(.conclusion)")'
# 應無輸出
git diff --stat 7b331d2230 5492332f2a -- product_ops/deployment/cloud_run_release_traffic.sh
```

## run 51582577097

候選 `d770e5936fee57e39d75a3ef94827499f5de16a7`，job 159430804536，步驟「Build, publish, sign, and attest immutable container images」（12:28:04 至 12:28:27）：

```text
2026-12-24T12:28:10.3412889Z Building immutable api image...
2026-12-24T12:28:25.3989531Z The push refers to repository [asia-east1-docker.pkg.dev/odayplus-runtime-20260825/oday-plus-dev/oday-api]
2026-12-24T12:28:27.6004556Z error from registry: This API method requires billing to be enabled. Please enable billing on project #767864276141 by visiting https://console.developers.google.com/billing/enable?project=767864276141 then retry. If you enabled billing for this project recently, wait a few minutes for the action to propagate to our systems and retry.
2026-12-24T12:28:27.6033556Z ##[error]Process completed with exit code 1.
```

第一、二行之間是 `docker build` 的輸出，第二、三行之間只有各層的 `Waiting`，都已省略。原文不含憑證。

- **失敗的子步驟：** api 的 `docker build` 已完成，接著的 `docker push` 被拒（該候選的 `deploy-dev.yml:805`）。摘要解析、cosign sign、verify、attest 都沒有執行到。
- **同因依據：** `error from registry` 整行去掉時間戳後，與前兩次完全相同，雜湊見「逐項比對」。
- **輸入沒有變：** 該候選的建置與發布輸入，與前兩次失敗的候選完全相同，比對路徑見「前三次帳務拒絕的重現方式」。
- **各步驟結論：** 「Validate release phase inputs」job 全部 success。失敗 job 的第 1 至 19 步與第 21 步（Install Cosign）為 success，第 20 步（首次發版的 target 讀回）為 skipped，第 22 步（映像步驟）為 failure，第 23 至 26 步（handoff 與候選 manifest 的寫入及發布）為 skipped。
- **後續 job：** 核對 manifest、驗證租約與部署都被略過，沒有進入 admit 或部署。
- **既有紀錄：** DEV-FIX-5A92EA56F4C2C8D2 的收尾紀錄與 PR #2094 都沒有載入這次的錯誤原文，以上直接取自 job 日誌。

四個映像的狀態，只依日誌判讀：

| 映像 | 建置 | 推送 digest | 簽章 | 驗證 | SBOM 證明 |
| --- | --- | --- | --- | --- | --- |
| api（`oday-api`） | 完成 | 無，推送被拒 | 未執行 | 未執行 | 未執行 |
| worker（`oday-worker`） | 未開始 | 無，未執行 | 未執行 | 未執行 | 未執行 |
| scheduler（`oday-scheduler`） | 未開始 | 無，未執行 | 未執行 | 未執行 | 未執行 |
| web（`oday-web`） | 未開始 | 無，未執行 | 未執行 | 未執行 | 未執行 |

**未知：** 登錄庫是否在這次 run 之前就有該候選的標籤。這個候選仍使用 PR #2094 之前的標籤查詢，會丟棄查詢錯誤，因此日誌進入建置流程不能證明標籤不存在。

## run 51571131136 的失敗原文

run 51571131136，job 159393305869，候選 `878025eebf0b3a44658dc5268f4a1dd66bdbf976`，步驟「Build, publish, sign, and attest immutable container images」：

```text
2026-12-24T11:18:58.8117366Z The push refers to repository [asia-east1-docker.pkg.dev/odayplus-runtime-20260825/oday-plus-dev/oday-api]
2026-12-24T11:19:01.2136774Z error from registry: This API method requires billing to be enabled. Please enable billing on project #767864276141 by visiting https://console.developers.google.com/billing/enable?project=767864276141 then retry. If you enabled billing for this project recently, wait a few minutes for the action to propagate to our systems and retry.
2026-12-24T11:19:01.2166120Z ##[error]Process completed with exit code 1.
```

兩行之間只有各層的 `Waiting` 狀態，已省略。原文不含憑證。

## 逐項比對（run 51571131136）

| 項目 | 本次 51571131136 | 前次 51543780301 | 最近一次通過 51527515415 |
| --- | --- | --- | --- |
| job | 159393305869 | 159301928581 | 159248736247 |
| 候選 | `878025eebf` | `53021cfcaf` | `9454f8e713` |
| 步驟起訖 | 11:18:31 至 11:19:01 | 08:31:44 至 08:32:09 | 06:47:41 至 06:52:40 |
| api `docker build` | 完成（11:18:58） | 完成（08:32:06） | 完成 |
| api `docker push` | 被拒（11:19:01.2136774Z） | 被拒（08:32:09.0277474Z） | 完成（06:48:22） |
| 錯誤原文 | 未啟用帳務 | 未啟用帳務 | 無 |
| 後續映像 | 未開始 | 未開始 | 三個都完成 |
| runner 映像 | ubuntu-26.04 20261214.36.1 | 相同 | 相同 |

- 三次帳務拒絕（含 run 51582577097）的 `error from registry` 整行去掉時間戳後完全相同，SHA-256 都是 `002f72309cdc6a8698c15baf34108525980e5d7de79cdd21b118d903a9374fd8`。
- 三個候選的建置與發布輸入，Git 物件完全相同：`infra/docker`、`infra/vendor`、`uv.lock`、`package-lock.json`、`pyproject.toml`、`.dockerignore`、`deploy-dev.yml`、`cloud_run_release_traffic.sh`、`delivery_toolchain/security`。
- 候選之間的應用程式碼有變更，但兩次失敗的 api 映像都已建置完成，錯誤來自登錄庫。
- run 51527515415 的映像步驟通過，整個 run 後來停在 admit，與映像發布無關。

## 四個映像在 run 51571131136 的狀態

以下只依日誌判讀，沒有讀取登錄庫。

| 映像 | 建置 | 推送 | 簽章 | 驗證 | SBOM 證明 |
| --- | --- | --- | --- | --- | --- |
| api（`oday-api`） | 完成 | **被拒** | 未執行 | 未執行 | 未執行 |
| worker（`oday-worker`） | 未開始 | 未執行 | 未執行 | 未執行 | 未執行 |
| scheduler（`oday-scheduler`） | 未開始 | 未執行 | 未執行 | 未執行 | 未執行 |
| web（`oday-web`） | 未開始 | 未執行 | 未執行 | 未執行 | 未執行 |

- **沒有已推送映像的摘要可列。** 日誌沒有任何一層的 `Pushed`，也沒有推送完成的 `digest: sha256:` 行。
- 建置輸出的 `sha256:4dd1bd87…` 是 runner 本機的 manifest，不能當成已發布的摘要。
- 推送後的摘要解析也沒有執行到。

## 下一次發版的預期（PR #2094 合併後、帳務恢復前所寫）

PR #2094（DEV-FIX-5A92EA56F4C2C8D2）已在 2026-12-24T12:51:59Z 合併為 `50eac59d59`。上述三次帳務拒絕都發生在合併之前。該 PR 讓標籤查詢失敗時立即停止，沒有解除帳務問題。以下行號以 `50eac59d59` 為準。

| 情況 | 預期結果 |
| --- | --- |
| 帳務未恢復，標籤查詢也被拒 | 停在查詢，訊息含 `category=billing_disabled`（`cloud_run_release_traffic.sh:75`）與 `refusing to build`（`deploy-dev.yml:778`），不會出現 `docker push` 原文 |
| 帳務未恢復，但查詢仍明確回覆標籤不存在 | 與前三次相同，在 api `docker push`（`deploy-dev.yml:816`）被拒 |
| 帳務已恢復，四個標籤都不存在，候選仍是 dev 最新 | 四個映像全部重新建置並發布 |
| dev 已有較新的合併 | 舊候選因 superseded 被拒，須改用新的 dev 候選 |

- 前兩種都是帳務問題。實際會是哪一種，要等含 PR #2094 的 run 才知道。
- 三次失敗都沒有留下「只發布一部分標籤」的證據，因此預期不會觸發「tag set is incomplete」的拒絕（`deploy-dev.yml:784-787`）。

## Human/Ops 恢復帳務後的核對訊號（已由 run 51634288033 符合）

由有權限的人確認：

1. 專案 767864276141（`odayplus-runtime-20260825`）的帳務狀態為已啟用。登錄庫原文提示，啟用後可能需要幾分鐘才生效。

恢復後的下一次 dev 發版，在「Build, publish, sign, and attest immutable container images」步驟的日誌中確認：

2. 沒有 `requires billing to be enabled`，也沒有 `category=billing_disabled`。
3. api、worker、scheduler、web 各有一行 `release-<候選 SHA>: digest: sha256:… size: …`。
4. 四個映像各有 `Signature generated and attached successfully.`、`Verification PASSED.` 與 `SBOM attestation generated and attached successfully.`。
5. 該步驟結論為 success，且「Publish immutable image handoff」與「Publish candidate release manifest」也成功。

如果四個標籤都已存在，流程會改走重用路徑：日誌出現 `Immutable images already exist for <候選 SHA>`，只有驗證訊息，沒有第 3 項及第 4 項的簽章與 SBOM 訊息。

以上只證明映像發布恢復。發版是否完成，仍要看後續的 admit 與部署結果。如果 run 在更早的步驟因 superseded 停止，它不能證明帳務已恢復或未恢復。

## 前三次帳務拒絕的重現方式

```bash
R=alfloop-dev/odayplus
for J in 159430804536 159422487006 159393305869 159301928581 159248736247; do
  gh api --allow-escape-sequences "repos/$R/actions/jobs/$J/logs" > "$J.log"
  echo "== $J"
  # 略過以 [36;1m 開頭的腳本回顯，只看實際輸出
  grep -vF '[36;1m' "$J.log" | grep -E \
    'Building immutable|error from registry|release refused|digest: sha256:|Signature generated|Verification PASSED|SBOM attestation generated'
done

# 三次原文去掉時間戳後的雜湊應相同
for J in 159430804536 159393305869 159301928581; do
  grep 'error from registry' "$J.log" | cut -d' ' -f2- | tr -d '\r' | sha256sum
done

# 建置與發布輸入的差異應為空
for BASE in 878025eebf0b3a44658dc5268f4a1dd66bdbf976 53021cfcafdf62d0d44e900fda140d84277643de 9454f8e713e89e41642052d11625731658a9c3f0; do
  git diff --stat "$BASE" d770e5936fee57e39d75a3ef94827499f5de16a7 -- \
    infra/docker infra/vendor uv.lock package-lock.json pyproject.toml .dockerignore \
    .github/workflows/deploy-dev.yml delivery_toolchain/security \
    product_ops/deployment/cloud_run_release_traffic.sh
done

# 最新的發版 run 與各步驟結論
gh run list -R "$R" --workflow deploy-dev.yml -L 6
gh api "repos/$R/actions/runs/51582577097/jobs" \
  --jq '.jobs[] | .name, (.steps[] | "  \(.name): \(.conclusion)")'
```
