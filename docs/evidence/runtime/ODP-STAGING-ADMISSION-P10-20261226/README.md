# ODP-STAGING-ADMISSION-P10-20261226

本目錄保存 F11 遠端視覺驗收用候選 `13040874404653e0bdf9848657f0d51b02527e8e` 進入 staging 的查核證據。授權只限 staging，不含 production。本目錄不代表已部署。

## 候選

- 含 #2171、#2163、#2168、#2082、#2175、#2181、#2182 與 #2183（八個合併提交都是候選的祖先）。
- `b8eac0bf333f`（build `51924313272`）已失效：dev 之後併入 #2172、#2174 的產品改動與 #2176 的 `AGENTS.md`，`check_candidate_ancestry` 會拒絕。#2177 的綁定證據保留在 `ODP-STAGING-ADMISSION-B8EAC0BF33-P10/`。
- `d6145c314766`（build `51940365609`）已失效：#2175 併入 dev，改動 `PlanGanttChart.tsx`、`planGanttChart.module.css` 與 `operator-shell-layout.spec.ts`。該綁定只存在於本分支的 `fae12b2ca5`，沒有併入 dev。
- `4a0586951a61`（build `51950732487`）已失效：#2181 併入 dev，改動 `apps/api`、`modules/listing` 與 `docs/operations`。該綁定只存在於本分支的 `510ff700b9`，沒有併入 dev。
- `67a9487096d5`（build `51961264940`）已失效：#2182 併入 dev 改動 `AGENTS.md`，#2183 併入 dev 改動 `tests/e2e/operator-shell-layout.spec.ts`。該綁定只存在於本分支的 `fe931dd00a`，沒有併入 dev。
- 綁定後若再有非證據類改動併入 dev（例如目前在合併佇列中的 #2184），本候選同樣會失效，必須重建。

## 查核結果

| 項目 | 結果 |
|---|---|
| merge_group CI `51971679748` | `success`，在 `130408744046` 執行，29 個 job 成功、1 個略過（含 `product-e2e-acceptance` 與 `product-e2e-gate`） |
| push CI `51979449204` | `success`，在 `130408744046` 執行，30 個 job 全部成功（含 `product-e2e-acceptance`、`product-e2e-gate` 與 `product`） |
| staging build `51981387661` | 成功（`run_attempt=1`，`runNumber=1412`，2 個 job 成功、5 個略過），core-ops，`rollback_release` 為 `odp-23959badb6e5`，沒有部署 |
| manifest | `sha256:25180a4d308806481c78711bcdcdade86c5974af2edc7a4c250c4b9795536d4d`（檔案 SHA256 `8e5d82cf531b11c6edb36f4a47c34a229410bcba5c2c6e627d8f40a4f23e6a3e`），與 build 成品逐位元組一致 |

build 成品原檔在 `hosted-artifacts/run-51981387661/`。

## Gate 狀態

- gate-0：通過，依據同一 SHA 的 CI。
- gate-2：有差異通過。使用者另行接受三項：外部來源全部關閉，來源合約與樣本資料審查不適用；core-ops 不提供模型，時點正確性檢查不適用；資料新鮮度與血緣證據延到 staging 驗證時補。
- gate-1、3、4、5、6：未重新驗證，維持 `blocked`。

## 部署後待補

- 資料新鮮度與血緣證據（gate-2 第三項，是延後，不是免除）。
- web 與 api 版本等於候選 SHA 的讀回，並回寫 `ODP-P10-REMOTE-VISUAL-APPROVAL-001`。

## 授權

依據是使用者（GitHub `ajoe734`）2026-12-26 的指示，以及同日對 gate-2 三項差異的答覆，兩者都記在本任務卡。沒有引用 12 月 8 日或更早的授權。GitHub `staging` 環境的核准仍須由使用者本人按。
