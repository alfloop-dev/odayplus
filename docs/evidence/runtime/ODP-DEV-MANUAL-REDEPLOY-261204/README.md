# ODP-DEV-MANUAL-REDEPLOY-261204：簽章手動部署 dev 408521c85b9e

目標是真的把 dev tip `408521c85b9e`（含 PR #1860）部署到 dev，讓自動 dev 部署恢復。

自動部署目前全部在 preflight 被拒。原因是 run 47127386695 attempt 1 的 live step 失敗後，該 run 在 2026-12-03T15:07Z 被 rerun，讀回收據 artifact 因此消失，線上版本被判為未知。

## 已完成

| 項目 | 結果 | 檔案 |
|---|---|---|
| 線上讀回（02:23:11Z） | api/web 100% 在 c149044f866b，兩個 Scheduler trigger 指向 c149 job | `dev-live-readback-20261204T0223Z.json` |
| Build-only dispatch | Runtime Release run [47251274335](https://github.com/alfloop-dev/odayplus/actions/runs/47251274335) 成功；所有 deploy job 都 skip | `dev-build-47251274335.json` |
| Manifest | `sha256:28aae7de…bbd86`，dev-admin，rollback 為 `odp-c149044f866b`；與 artifact 位元組相同 | `built-RELEASE_MANIFEST-408521c85b9e.json` |
| c5 原檔備份 | registry `69c5b6c3…`、manifest `88d66947…` | `c5-saved-*.json` |
| gate-0 | merge group CI 47237557769 全部 lane 成功；push CI 47243621635 有一支 product-node focus flake（已揭露，未重跑） | `candidate-ci-408521c85b9e.json` |
| gate-1 | c149..408521c8：OpenAPI 完全相同；只新增 3 張表；solver 新欄位皆為選填 | `contract-review-408521c85b9e.json` |
| gate-4 證據 | production npm audit 0；dev-only 6 moderate＋1 high（ws，經 happy-dom） | `npm-audit-408521c85b9e.json`、`build-npm-audit-receipt-47251274335.json` |
| Registry 換綁 | 已套用在 task branch，`decision: no-go`；gate-0/1 passed，gate-4 blocked | `docs/evidence/gates/*` |

模擬結果：在暫存副本上只補 GO 簽核與 gate-4 處置，`registry_admission_errors(dev)` 回傳空清單，簽發器的兩項綁定檢查也是空清單。

## 等待負責人（Human/Ops）

完整的精確組合寫在 `humanops-dev-go-request.json`：

1. **D1**：dev GO。
2. **D2**：gate-4 偏差處置。H01 仍缺；dev-only 的 `ws` high 是新出現的。
3. **D3**：接受 gate-0／gate-1。
4. **D4**：一張 lease。

worker 不寫任何 approval、GO 或 lease。

## 之後的步驟

1. PR 合進 dev。
2. 更新 canonical 工作樹的兩個 registry 檔。
3. 登記 lease，由 Supervisor 簽發並部署。
4. 部署結束後，把 c5 原檔逐位元組還回，用 sha256 證明。
5. 唯讀重跑 `automatic_dev.previous_deployment()`。
