# ODP-STAGING-ADMISSION-P10-20261226

本目錄保存 F11 遠端視覺驗收用候選進入 staging 的查核證據。現行候選是 `f26ec738153169635df5e01b206902e79244ed86`，由 `ODP-STAGING-ADMISSION-P10-20261226-DEV` 重新綁定。授權只限 staging，不含 production。本目錄不代表已部署。

## 現行候選

- 含 #2171、#2163、#2168、#2082，也含之後併入 dev 的 #2191、#2194、#2196、#2199、#2203、#2204、#2208、#2211、#1950 與 #2190（合併提交都是候選的祖先）。
- 前一候選 `6141dc09a9b7`（build `51999207429`，由 #2180 併入 dev）已失效。#2196 改動 `product_ops/modeling/README.md`，#2199 改動 `docs/design/ODP_BUSINESS_LIVE_JOURNEYS.md` 與 `tests/e2e/test_live_journey_evidence_coverage.py`，正式 `check_candidate_ancestry` 會拒絕。
- `2d6dc66845bc`（build `52066492976`）已失效：#2204 改動 `models/model_ready/contracts.py` 與 `tests/integration/test_model_training_release.py`。該綁定只存在於本分支的 `d83e04f465`，沒有併入 dev。
- `f8d24e0a9214`（build `52077636446`）已失效，沒有綁定：#2211 改動 `apps/data_platform/store.py` 與 `tests/integration/test_order_run_settlement.py`，#1950 改動 `scripts/restart-supervisor.sh`、`scripts/supervisor_watchdog_install.py` 與 `scripts/test_supervisor_watchdog_install.py`。
- `aefb03a7db9f` 與 `9b20dcd42419` 沒有建置：前者被 #1950 拒絕，後者被 #2190 的 `models/sitescore/opening_outcome.py`、`product_ops/modeling/sitescore_outcome_benchmark.py` 與 `tests/models/test_sitescore_opening_outcome.py` 拒絕。
- 綁定後若再有非證據類改動併入 dev，本候選同樣失效，必須重建。

## 查核結果

| 項目 | 結果 |
|---|---|
| merge_group CI `52094103687`（第 1 次） | `success`，30 個 job 中 29 個成功、1 個略過；沒有其他 attempt |
| push CI `52100675469`（第 1 次） | `success`，30 個 job 全部成功；沒有其他 attempt |
| staging build `52100742650`（第 1 次） | `success`，2 個 job 成功、5 個略過；core-ops，`rollback_release` 為 `odp-23959badb6e5`；沒有租約，沒有部署 |
| staging manifest | `sha256:65ccb2c33efc8f8209c76d03799b00d9f1f1c978499d7e82fa00d23d02edf612`（檔案 SHA256 `a6833ec9c4708b22aee5e22b2baf5fd3c575a5b0b5987392f62eba4d78ab4f02`），`docs/evidence/gates/RELEASE_MANIFEST.json` 與 build 成品逐位元組一致 |
| dev auto `52112094981`（第 1 次） | `success`，4 個 job 成功、3 個略過；`release_id=odp-f26ec7381531`，`dev-admin`，dev manifest `sha256:b1a6b062acead6423966f05d286018b412f35e2b0f0dede94efe6dc9ffc8aeb7` |
| dev 實機驗證 | `live-e2e-gate` `84/84`（0 blocker）、`cloud-run-preflight` `65/65`、`cloud-run-smoke` `16/16`、migration `7/7`、worker `7/7`、scheduler `7/7`、`public-egress-probe` `passed`（預期 denied） |
| dev migration compatibility | `2/2`。這項在切換前檢查上一版 `aefb03a7db9f` 的 API/Web，不是新版的 smoke |
| npm audit | staging build `passed`（0 critical / 0 high / 1 moderate / 0 low），dev build `passed`（0 critical / 0 high / 1 moderate / 0 low），門檻為 `high` |

dev 的 `dev-admin` 範圍回報完整業務驗收為 `NOT_ADMITTED`，也不聲稱模型就緒。

## 原始成品

- `staging-rebuild/`：build `52100742650` 的 5 份成品。
- `dev-rebuild/`：dev auto `52112094981` 的 15 份成品。`release-environment-receipt.json` 取自 deploy 階段。
- `candidate-ci-rebuild.json`：各 run 的逐 job 結果，以及每份成品的來源 run、attempt、成品名稱、成品 ID、大小與 SHA256。
- 兩份只記摘要、沒有存檔：dev 的 `deployed-release-manifest-dev` 與 `dev-rebuild/RELEASE_MANIFEST.json` 逐位元組一致；dev build 階段的環境收據與 deploy 階段同名。

## Gate 狀態

- gate-0：通過，依據同一 SHA 的 merge_group CI 與 push CI。
- gate-2：有差異通過，依據同一 SHA 的 CI 與 dev 實機驗證收據。使用者 2026-12-26 接受的三項差異不變：外部來源全部關閉，來源合約與樣本資料審查不適用；core-ops 不提供模型，時點正確性檢查不適用；資料新鮮度與血緣證據延到 staging 驗證時補。
- gate-1、3、4、5、6：未重新驗證，維持 `blocked`。

## 授權

- 依據仍是使用者（GitHub `ajoe734`）2026-12-26 的指示，以及同日對 gate-2 三項差異的答覆（event `fced6799d5ae4677bcb8421cf7ca93fa`）。兩者的範圍都是母卡以最新 dev 重建的 staging core-ops 候選，沒有任何 staging 部署用過。
- 這次重建沒有新的簽核。`humanops-staging-admission-authorization-20261226-p10.json` 保留原件，內容仍寫舊候選 `6141dc09a9b7`，沒有改寫。
- 沒有簽發租約。GitHub `staging` 環境的核准仍須由使用者本人按。

## 交回母卡

母卡 `ODP-STAGING-ADMISSION-P10-20261226` 要做的事：

- 簽發前重查 dev 與候選的祖先關係，再用上表的候選 SHA、manifest digest 與 run `52100742650` 登記部署請求。
- 由使用者本人核准 staging 部署，核對 web 與 api 版本等於候選 SHA，並回寫 `ODP-P10-REMOTE-VISUAL-APPROVAL-001`。
- 補 gate-2 延後的資料新鮮度與血緣證據。

## 歷史：候選 `6141dc09a9b7`（已失效）

以下是 #2180 當時的紀錄，只供追溯，不能用來部署。

本目錄保存 F11 遠端視覺驗收用候選 `6141dc09a9b758f7840e0c635aa567a7a59ed7d6` 進入 staging 的查核證據。授權只限 staging，不含 production。本目錄不代表已部署。

### 候選

- 含 #2171、#2163、#2168、#2082、#2175、#2181、#2182、#2183、#2184 與 #2185（十個合併提交都是候選的祖先）。
- `b8eac0bf333f`（build `51924313272`）已失效：dev 之後併入 #2172、#2174 的產品改動與 #2176 的 `AGENTS.md`，`check_candidate_ancestry` 會拒絕。#2177 的綁定證據保留在 `ODP-STAGING-ADMISSION-B8EAC0BF33-P10/`。
- `d6145c314766`（build `51940365609`）已失效：#2175 併入 dev，改動 `PlanGanttChart.tsx`、`planGanttChart.module.css` 與 `operator-shell-layout.spec.ts`。該綁定只存在於本分支的 `fae12b2ca5`，沒有併入 dev。
- `4a0586951a61`（build `51950732487`）已失效：#2181 併入 dev，改動 `apps/api`、`modules/listing` 與 `docs/operations`。該綁定只存在於本分支的 `510ff700b9`，沒有併入 dev。
- `67a9487096d5`（build `51961264940`）已失效：#2182 併入 dev 改動 `AGENTS.md`，#2183 併入 dev 改動 `tests/e2e/operator-shell-layout.spec.ts`。該綁定只存在於本分支的 `fe931dd00a`，沒有併入 dev。
- `130408744046`（build `51981387661`）已失效：#2184 併入 dev 改動 `delivery_toolchain/release/assisted_listing_intake/drills.py`、`run.py` 與 `tests/ops/test_assisted_listing_intake_release.py`；#2185 併入 dev 改動 `tests/unit/test_network_listing_geocode_adoption.py`。該綁定只存在於本分支的 `beaf1d0c5f`，沒有併入 dev。
- 綁定後若再有非證據類改動併入 dev，本候選同樣會失效，必須重建。

### 查核結果

| 項目 | 結果 |
|---|---|
| merge_group CI `51994042162` | `success`，在 `6141dc09a9b7` 執行，30 個 job 中 29 個成功、1 個略過（含 `product-e2e-acceptance`、`product-e2e-gate` 與 `product`） |
| push CI `51999065115`（第 2 次） | `success`，30 個 job 全部成功（第 1 次的 `product-api-contract` 因 `actions/checkout@v4` 15 分鐘逾時遭取消，整次結論為 `cancelled`；重跑失敗 job 後第 2 次通過，並觸發 `Request automatic dev release after checks`） |
| dev auto `52006027336` | `success`（`release_id=odp-6141dc09a9b7`，`release_profile=dev-admin`，dev manifest `sha256:b0b2065bed18117bac4f79d516871a6a5ac97e0984d5b5f74ddd4b6331b77def`，4 個執行 job 成功、3 個略過）；`cloud-run-preflight` `65/65`、`cloud-run-migration-compatibility` `2/2`、`cloud-run-smoke` `16/16`、`live-e2e-gate` `84/84`（0 blocker，`worker` `store-ops-materialize` 成功）、migration/worker/scheduler job 驗證各 `7/7`、`public-egress-probe` `passed`（預期 denied / `public_canary_denied`）、dev `npm audit` `passed`（0 critical / 0 high / 0 low / 1 moderate）。注意：先前的 `52002455963` 部署的是 `d31407a43f`，未納入本候選證據 |
| staging build `51999207429` | 成功（`run_attempt=1`，`runNumber=1414`，2 個 job 成功、5 個略過），core-ops，`rollback_release` 為 `odp-23959badb6e5`，沒有部署 |
| npm audit（build `51999207429`） | `passed`（0 critical / 0 high / 0 low / 1 moderate，低於 `high` 門檻） |
| manifest | `sha256:2d82708dd57566f77f7a171d9d2c6f0be9f4058b4de6e432d1f061281bbd4651`（檔案 SHA256 `1dd75f1b7747b89d23e433f160a7869305482cf2bf4fa5624615014262dbb974`），與 build 成品逐位元組一致 |

build 成品原檔在 `hosted-artifacts/run-51999207429/`；dev auto 驗證成品原檔在 `hosted-artifacts/run-52006027336/`（`docs/evidence/gates/RELEASE_MANIFEST.json` 維持綁定 staging core-ops build `51999207429` 的成品，未以 dev manifest 覆蓋）。

### Gate 狀態

- gate-0：通過，依據同一 SHA 的 `merge_group` CI `51994042162` 與 `push` CI `51999065115` 第 2 次（均 `success`）。
- gate-2：有差異通過，依據同一 SHA 的 CI（`51994042162`、`51999065115` 第 2 次）與 dev auto 實機部署驗證收據（`52006027336`，`live-e2e-gate` `84/84`、0 blocker）。使用者另行接受三項差異：外部來源全部關閉，來源合約與樣本資料審查不適用；core-ops 不提供模型，時點正確性檢查不適用；資料新鮮度與血緣證據延到 staging 驗證時補。
- gate-1、3、4、5、6：未重新驗證，維持 `blocked`。

### 部署後待補

- 資料新鮮度與血緣證據（gate-2 第三項，是延後，不是免除）。
- web 與 api 版本等於候選 SHA 的讀回，並回寫 `ODP-P10-REMOTE-VISUAL-APPROVAL-001`。

### 授權

依據是使用者（GitHub `ajoe734`）2026-12-26 的指示，以及同日對 gate-2 三項差異的答覆，兩者都記在本任務卡。沒有引用 12 月 8 日或更早的授權。GitHub `staging` 環境的核准仍須由使用者本人按。
