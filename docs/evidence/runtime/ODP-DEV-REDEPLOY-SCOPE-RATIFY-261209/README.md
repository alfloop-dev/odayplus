# ODP-DEV-REDEPLOY-SCOPE-RATIFY-261209

負責人追認 ODP-DEV-MANUAL-REDEPLOY-261204 的 dev 部署超出原核准範圍的部分。

- 原核准 `HUMANOPS-DEV-ADMISSION-20261209A`／`HUMANOPS-DEV-LEASE-20261209A`：1 張 lease、1 次 deploy phase（`ODP-DEV-ADMISSION-F3D96EB6C-261209/humanops-dev-deploy-authorization-20261209.json`）。
- 實際用了 2 張 lease、2 次 deploy phase，都是同一組 f3d96eb6c／build 48090841765：
  - run 48231583506（`lease-1c36360a…`）：live-e2e 登出遇到 edge 502 而失敗，已自動退回 c149044f866b。
  - run 48233977902（`lease-52440bed…`）：新 dispatch，成功。
- 負責人 蔡尚志 於 2026-12-09 在 Claude Code 對話回覆「追認，補一份 evidence」。紀錄見 `humanops-dev-scope-ratification-20261209.json`（`HUMANOPS-DEV-SCOPE-RATIFY-20261209A`）。這是 Claude 轉錄，不是外部身分系統簽章。
- 只追認上述第二張 lease 和第二次部署，不擴大其他核准。本 PR 只加 evidence，不動登錄、不部署。
