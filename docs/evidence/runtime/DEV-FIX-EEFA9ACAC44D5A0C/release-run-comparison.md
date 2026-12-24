# dev 發版映像發布失敗比對

- 紀錄卡：DEV-FIX-EEFA9ACAC44D5A0C-DEV（run 51571131136）、DEV-FIX-EEFA9ACAC44D5A0C-DEV-2（run 51582577097 及其後）、DEV-FIX-EEFA9ACAC44D5A0C-DEV-4（run 51625661233）
- 接回原卡：DEV-FIX-EEFA9ACAC44D5A0C（等待 Human/Ops 處理帳務）
- 查證日期：2026-12-24（文中時間皆為 UTC）
- 方法：只讀 GitHub Actions 日誌與 repo 內容。未連線雲端，未觸發或重跑 workflow，未改程式。

## 結論

本節截至 2026-12-24T13:23:49Z。之後的 run 51625661233 同樣是帳務問題，見下一節。

**三次映像步驟失敗都是同一種帳務拒絕，不是程式缺陷。帳務等待仍成立。**

- **最近一次被拒：2026-12-24T12:28:27.6004556Z**，run 51582577097，候選 `d770e5936f`。
- 三次都在推送 **api** 映像時（`docker push`）被登錄庫拒絕，理由是專案 767864276141 未啟用帳務。
- 截至 13:23:49Z，沒有比 run 51582577097 更新的發版 run。12:28:27Z 之後帳務是否已恢復，日誌無法得知。

日誌沒有說明帳務為何或何時停用，本文不推測。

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

## 各次發版 run 的定因

以 2026-12-24T13:23:49Z 的 `deploy-dev.yml` 查詢為準，新的在前：

| run | 候選 | 失敗 job | 停在哪一步 | 定因 |
| --- | --- | --- | --- | --- |
| 尚無 | `50eac59d59`（當時 dev 最新） | 無 | 尚未觸發發版 | push CI run 51588874033 未完成 |
| 51582577097 | `d770e5936f` | 159430804536 | 映像步驟，api `docker push`，12:28:27Z | **帳務拒絕** |
| 51580030554 | `ea6fc84541` | 159422487006 | 「Discover the last successfully deployed dev manifest」，12:07:51Z | superseded，設計上的安全拒絕 |
| 51571131136 | `878025eebf` | 159393305869 | 映像步驟，api `docker push`，11:19:01Z | **帳務拒絕** |
| 51564259318 | `f3e01ded11` | 159373049582 | 同 51580030554 的步驟，10:38:21Z | superseded，設計上的安全拒絕 |
| 51543780301 | `53021cfcaf` | 159301928581 | 映像步驟，api `docker push`，08:32:09Z | **帳務拒絕** |

兩個 superseded 的 run 都略過映像步驟，不能用來判斷帳務當時是否正常。run 51580030554 的候選在 12:06:32Z 被 PR #2099 的合併（`d770e5936f`）取代，原文：

```text
2026-12-24T12:07:51.2070181Z Automatic dev release refused: Candidate was superseded; the newer dev CI owns the next release.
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
- **輸入沒有變：** 該候選的建置與發布輸入，與前兩次失敗的候選完全相同，比對路徑見「審查者重現方式」。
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

## 下一次發版的預期

PR #2094（DEV-FIX-5A92EA56F4C2C8D2）已在 2026-12-24T12:51:59Z 合併為 `50eac59d59`。上述三次帳務拒絕都發生在合併之前。該 PR 讓標籤查詢失敗時立即停止，沒有解除帳務問題。以下行號以 `50eac59d59` 為準。

| 情況 | 預期結果 |
| --- | --- |
| 帳務未恢復，標籤查詢也被拒 | 停在查詢，訊息含 `category=billing_disabled`（`cloud_run_release_traffic.sh:75`）與 `refusing to build`（`deploy-dev.yml:778`），不會出現 `docker push` 原文 |
| 帳務未恢復，但查詢仍明確回覆標籤不存在 | 與前三次相同，在 api `docker push`（`deploy-dev.yml:816`）被拒 |
| 帳務已恢復，四個標籤都不存在，候選仍是 dev 最新 | 四個映像全部重新建置並發布 |
| dev 已有較新的合併 | 舊候選因 superseded 被拒，須改用新的 dev 候選 |

- 前兩種都是帳務問題。實際會是哪一種，要等含 PR #2094 的 run 才知道。
- 三次失敗都沒有留下「只發布一部分標籤」的證據，因此預期不會觸發「tag set is incomplete」的拒絕（`deploy-dev.yml:784-787`）。

## Human/Ops 恢復帳務後的核對訊號

由有權限的人確認：

1. 專案 767864276141（`odayplus-runtime-20260825`）的帳務狀態為已啟用。登錄庫原文提示，啟用後可能需要幾分鐘才生效。

恢復後的下一次 dev 發版，在「Build, publish, sign, and attest immutable container images」步驟的日誌中確認：

2. 沒有 `requires billing to be enabled`，也沒有 `category=billing_disabled`。
3. api、worker、scheduler、web 各有一行 `release-<候選 SHA>: digest: sha256:… size: …`。
4. 四個映像各有 `Signature generated and attached successfully.`、`Verification PASSED.` 與 `SBOM attestation generated and attached successfully.`。
5. 該步驟結論為 success，且「Publish immutable image handoff」與「Publish candidate release manifest」也成功。

如果四個標籤都已存在，流程會改走重用路徑：日誌出現 `Immutable images already exist for <候選 SHA>`，只有驗證訊息，沒有第 3 項及第 4 項的簽章與 SBOM 訊息。

以上只證明映像發布恢復。發版是否完成，仍要看後續的 admit 與部署結果。如果 run 在更早的步驟因 superseded 停止，它不能證明帳務已恢復或未恢復。

## 審查者重現方式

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
