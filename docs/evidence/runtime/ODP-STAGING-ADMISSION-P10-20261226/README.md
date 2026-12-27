# ODP-STAGING-ADMISSION-P10-20261226

本目錄保存 F11 遠端視覺驗收用候選 `6141dc09a9b758f7840e0c635aa567a7a59ed7d6` 進入 staging 的查核證據。授權只限 staging，不含 production。本目錄不代表已部署。

## 候選

- 含 #2171、#2163、#2168、#2082、#2175、#2181、#2182、#2183、#2184 與 #2185（十個合併提交都是候選的祖先）。
- `b8eac0bf333f`（build `51924313272`）已失效：dev 之後併入 #2172、#2174 的產品改動與 #2176 的 `AGENTS.md`，`check_candidate_ancestry` 會拒絕。#2177 的綁定證據保留在 `ODP-STAGING-ADMISSION-B8EAC0BF33-P10/`。
- `d6145c314766`（build `51940365609`）已失效：#2175 併入 dev，改動 `PlanGanttChart.tsx`、`planGanttChart.module.css` 與 `operator-shell-layout.spec.ts`。該綁定只存在於本分支的 `fae12b2ca5`，沒有併入 dev。
- `4a0586951a61`（build `51950732487`）已失效：#2181 併入 dev，改動 `apps/api`、`modules/listing` 與 `docs/operations`。該綁定只存在於本分支的 `510ff700b9`，沒有併入 dev。
- `67a9487096d5`（build `51961264940`）已失效：#2182 併入 dev 改動 `AGENTS.md`，#2183 併入 dev 改動 `tests/e2e/operator-shell-layout.spec.ts`。該綁定只存在於本分支的 `fe931dd00a`，沒有併入 dev。
- `130408744046`（build `51981387661`）已失效：#2184 併入 dev 改動 `delivery_toolchain/release/assisted_listing_intake/drills.py`、`run.py` 與 `tests/ops/test_assisted_listing_intake_release.py`；#2185 併入 dev 改動 `tests/unit/test_network_listing_geocode_adoption.py`。該綁定只存在於本分支的 `beaf1d0c5f`，沒有併入 dev。
- 綁定後若再有非證據類改動併入 dev，本候選同樣會失效，必須重建。

## 查核結果

| 項目 | 結果 |
|---|---|
| merge_group CI `51994042162` | `success`，在 `6141dc09a9b7` 執行，30 個 job 中 29 個成功、1 個略過（含 `product-e2e-acceptance`、`product-e2e-gate` 與 `product`） |
| push CI `51999065115`（第 2 次） | `success`，30 個 job 全部成功（第 1 次的 `product-api-contract` 因 `actions/checkout@v4` 15 分鐘逾時遭取消，整次結論為 `cancelled`；重跑失敗 job 後第 2 次通過，並觸發 `Request automatic dev release after checks`） |
| dev auto `52006027336` | `success`（`release_id=odp-6141dc09a9b7`，`release_profile=dev-admin`，dev manifest `sha256:b0b2065bed18117bac4f79d516871a6a5ac97e0984d5b5f74ddd4b6331b77def`，4 個執行 job 成功、3 個略過）；`cloud-run-preflight` `65/65`、`cloud-run-migration-compatibility` `2/2`、`cloud-run-smoke` `16/16`、`live-e2e-gate` `84/84`（0 blocker，`worker` `store-ops-materialize` 成功）、migration/worker/scheduler job 驗證各 `7/7`、`public-egress-probe` `passed`（預期 denied / `public_canary_denied`）、dev `npm audit` `passed`（0 critical / 0 high / 0 low / 1 moderate）。注意：先前的 `52002455963` 部署的是 `d31407a43f`，未納入本候選證據 |
| staging build `51999207429` | 成功（`run_attempt=1`，`runNumber=1414`，2 個 job 成功、5 個略過），core-ops，`rollback_release` 為 `odp-23959badb6e5`，沒有部署 |
| npm audit（build `51999207429`） | `passed`（0 critical / 0 high / 0 low / 1 moderate，低於 `high` 門檻） |
| manifest | `sha256:2d82708dd57566f77f7a171d9d2c6f0be9f4058b4de6e432d1f061281bbd4651`（檔案 SHA256 `1dd75f1b7747b89d23e433f160a7869305482cf2bf4fa5624615014262dbb974`），與 build 成品逐位元組一致 |

build 成品原檔在 `hosted-artifacts/run-51999207429/`；dev auto 驗證成品原檔在 `hosted-artifacts/run-52006027336/`（`docs/evidence/gates/RELEASE_MANIFEST.json` 維持綁定 staging core-ops build `51999207429` 的成品，未以 dev manifest 覆蓋）。

## Gate 狀態

- gate-0：通過，依據同一 SHA 的 `merge_group` CI `51994042162` 與 `push` CI `51999065115` 第 2 次（均 `success`）。
- gate-2：有差異通過，依據同一 SHA 的 CI（`51994042162`、`51999065115` 第 2 次）與 dev auto 實機部署驗證收據（`52006027336`，`live-e2e-gate` `84/84`、0 blocker）。使用者另行接受三項差異：外部來源全部關閉，來源合約與樣本資料審查不適用；core-ops 不提供模型，時點正確性檢查不適用；資料新鮮度與血緣證據延到 staging 驗證時補。
- gate-1、3、4、5、6：未重新驗證，維持 `blocked`。

## 部署後待補

- 資料新鮮度與血緣證據（gate-2 第三項，是延後，不是免除）。
- web 與 api 版本等於候選 SHA 的讀回，並回寫 `ODP-P10-REMOTE-VISUAL-APPROVAL-001`。

## 授權

依據是使用者（GitHub `ajoe734`）2026-12-26 的指示，以及同日對 gate-2 三項差異的答覆，兩者都記在本任務卡。沒有引用 12 月 8 日或更早的授權。GitHub `staging` 環境的核准仍須由使用者本人按。
