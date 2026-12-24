# 發版 run 51571131136 映像發布失敗比對

- 本卡：DEV-FIX-EEFA9ACAC44D5A0C-DEV
- 接回原卡：DEV-FIX-EEFA9ACAC44D5A0C（等待 Human/Ops 處理帳務）
- 查證日期：2026-12-24（文中時間皆為 UTC）
- 方法：只讀 GitHub Actions 日誌與 repo 內容。未連線雲端，未觸發或重跑 workflow，未改程式。

## 結論

**與 run 51543780301 是同一種帳務拒絕，不是程式缺陷。**

run 51571131136 在推送 **api** 映像時（`docker push`）被登錄庫拒絕，理由是專案 767864276141 未啟用帳務。截至 2026-12-24T11:19:01Z，登錄庫仍以這個理由拒絕推送。

日誌沒有說明帳務為何或何時停用，本文不推測。11:19:01Z 之後是否已恢復，本卡沒有查證。

## 失敗原文

run 51571131136，job 159393305869，候選 `878025eebf0b3a44658dc5268f4a1dd66bdbf976`，步驟「Build, publish, sign, and attest immutable container images」：

```text
2026-12-24T11:18:58.8117366Z The push refers to repository [asia-east1-docker.pkg.dev/odayplus-runtime-20260825/oday-plus-dev/oday-api]
2026-12-24T11:19:01.2136774Z error from registry: This API method requires billing to be enabled. Please enable billing on project #767864276141 by visiting https://console.developers.google.com/billing/enable?project=767864276141 then retry. If you enabled billing for this project recently, wait a few minutes for the action to propagate to our systems and retry.
2026-12-24T11:19:01.2166120Z ##[error]Process completed with exit code 1.
```

兩行之間只有各層的 `Waiting` 狀態，已省略。原文不含憑證。

## 逐項比對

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

- 兩次的 `error from registry` 整行去掉時間戳後完全相同，SHA-256 都是 `002f72309cdc6a8698c15baf34108525980e5d7de79cdd21b118d903a9374fd8`。
- 三個候選的建置與發布輸入，Git 物件完全相同：`infra/docker`、`infra/vendor`、`uv.lock`、`package-lock.json`、`pyproject.toml`、`.dockerignore`、`deploy-dev.yml`、`cloud_run_release_traffic.sh`、`delivery_toolchain/security`。
- 候選之間的應用程式碼有變更，但兩次失敗的 api 映像都已建置完成，錯誤來自登錄庫。
- run 51527515415 的映像步驟通過，整個 run 後來停在 admit，與映像發布無關。
- 兩次帳務拒絕之間的 run 51564259318（job 159373049582）在 10:38:21Z 因候選已被較新的 dev 取代而停止，沒有執行映像步驟。它不能用來判斷帳務當時是否正常。

## 四個映像在本次 run 的狀態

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

## 同一候選重跑的結果

本次沒有留下「只發布一部分標籤」的證據，因此預期不會觸發「tag set is incomplete」的拒絕（`.github/workflows/deploy-dev.yml:773-776`）。

| 重跑時的情況 | 預期結果 |
| --- | --- |
| 帳務仍未恢復 | 再次失敗。以目前程式，會在 api 推送時得到相同原文 |
| 帳務已恢復，四個標籤都不存在，候選仍是 dev 最新 | 四個映像全部重新建置並發布 |
| dev 已有較新的合併 | 舊候選因 superseded 被拒，須改用新的 dev 候選 |

限制：標籤查詢會丟棄 gcloud 的錯誤（`cloud_run_release_traffic.sh:16-17`），呼叫端再以 `|| true` 接住（`deploy-dev.yml:766`）。日誌進入重建流程，只表示四次查詢都沒有取得摘要，不能證明標籤確實不存在。

## 與 PR #2094 的關係

上述查詢缺陷由 DEV-FIX-5A92EA56F4C2C8D2 在 PR #2094 處理。查證時該 PR 尚未合併。

- 它不是本次失敗的原因：`docker push` 自己收到帳務拒絕，不經過標籤查詢。
- 本次的標籤查詢是否也被帳務拒絕，日誌無法得知，因為錯誤已被丟棄。
- PR #2094 合併後，若查詢本身也被帳務拒絕，發版會提早停在查詢，訊息含 `category=billing_disabled`。屆時不會出現 `docker push` 的原文，但仍是帳務問題。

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
for J in 159393305869 159301928581 159248736247; do
  gh api --allow-escape-sequences "repos/$R/actions/jobs/$J/logs" > "$J.log"
  echo "== $J"
  # 略過以 [36;1m 開頭的腳本回顯，只看實際輸出
  grep -vF '[36;1m' "$J.log" | grep -E \
    'Building immutable|error from registry|digest: sha256:|Signature generated|Verification PASSED|SBOM attestation generated'
done

# 兩次原文去掉時間戳後的雜湊應相同
for J in 159393305869 159301928581; do
  grep 'error from registry' "$J.log" | cut -d' ' -f2- | tr -d '\r' | sha256sum
done

# 建置與發布輸入的差異應為空
for BASE in 53021cfcafdf62d0d44e900fda140d84277643de 9454f8e713e89e41642052d11625731658a9c3f0; do
  git diff --stat "$BASE" 878025eebf0b3a44658dc5268f4a1dd66bdbf976 -- \
    infra/docker infra/vendor uv.lock package-lock.json pyproject.toml .dockerignore \
    .github/workflows/deploy-dev.yml delivery_toolchain/security \
    product_ops/deployment/cloud_run_release_traffic.sh
done
```
