# ODP-STAGING-ADMISSION-P10-20261226

本目錄保存 F11 遠端視覺驗收用候選 `d6145c31476698976a11b8b9dafd443a4d921770` 進入 staging 的查核證據。授權只限 staging，不含 production。本目錄不代表已部署。

## 候選

- 含 #2171、#2163、#2168、#2082（四個合併提交都是候選的祖先）。
- 原候選 `b8eac0bf333f`（build `51924313272`）沒有採用：dev 之後併入 #2172、#2174 的產品改動與 #2176 的 `AGENTS.md`，`check_candidate_ancestry` 會拒絕。
- 綁定後若再有非證據類改動併入 dev，本候選同樣會失效，必須重建。

## 查核結果

| 項目 | 結果 |
|---|---|
| merge_group CI `51934664427` | `success`，在 `d6145c314766` 執行，29 個 job 成功、1 個略過 |
| push CI `51940187550` | 記錄當時（2026-12-26T11:39Z）仍在執行，未計為通過 |
| staging build `51940365609` | 成功，core-ops，`rollback_release` 為 `odp-23959badb6e5`，沒有部署 |
| manifest | `sha256:3352c9a4b808aee0ca8bcc4fd5ea0fbcf9fe5fbf2c7dcd6300b66350a21d1a4b`，與 build 成品逐位元組一致 |

build 成品原檔在 `hosted-artifacts/run-51940365609/`。

## Gate 狀態

- gate-0：通過，依據同一 SHA 的 CI。
- gate-2：有差異通過。使用者另行接受三項：外部來源全部關閉，來源合約與樣本資料審查不適用；core-ops 不提供模型，時點正確性檢查不適用；資料新鮮度與血緣證據延到 staging 驗證時補。
- gate-1、3、4、5、6：未重新驗證，維持 `blocked`。

## 部署後待補

- 資料新鮮度與血緣證據（gate-2 第三項，是延後，不是免除）。
- web 與 api 版本等於候選 SHA 的讀回，並回寫 `ODP-P10-REMOTE-VISUAL-APPROVAL-001`。

## 授權

依據是使用者（GitHub `ajoe734`）2026-12-26 的指示，以及同日對 gate-2 三項差異的答覆，兩者都記在本任務卡。沒有引用 12 月 8 日或更早的授權。GitHub `staging` 環境的核准仍須由使用者本人按。
