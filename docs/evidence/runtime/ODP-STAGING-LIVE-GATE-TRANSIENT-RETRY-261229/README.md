# staging live gate：`/operator` 502 的調查與有限次重試

Task：`ODP-STAGING-LIVE-GATE-TRANSIENT-RETRY-261229`　日期：2026-12-30

## 結論

- 重試只用在 live gate 的 `auth:web_operator_requires_login`，只重試匿名的 `GET /operator` 與 `GET /login`，只認 502、503、504。
- 那次 502 的根因**查不到直接紀錄**。當時負載平衡器沒有開啟請求紀錄，因此「查不到負載平衡 5xx」不能當成「沒有發生」。
- 最可能的情況是 web 沒有常駐執行個體，又剛經過回復演練的流量切換。這是推論，沒有紀錄可證。對應設定已由 PR #2263 修正，不需另開缺陷卡。

## 重試規則

| 項目 | 數值 | 理由 |
| --- | --- | --- |
| 可重試狀態 | 502、503、504 | 閘道或上游暫時不可用；其他回應都是要判定的結果 |
| 每頁上限 | 4 次（首次加 3 次重試） | 紀錄中的 502 是單一回應，前後約 20 秒內其他請求正常 |
| 間隔 | 5 秒 | 用完次數共等 15 秒，足以越過單次錯誤，又不會遮住較長的中斷 |
| 整體時限 | 60 秒，兩頁共用 | 含等待與回應時間；下一次重試若落在時限外就停止，每次請求的逾時也不超過剩餘時間。跨過時限才回來的正常回應也判失敗（`answered_after_deadline`） |

- 500、403、其他狀態、連線失敗、跨來源或錯誤轉址、錯誤 `returnTo`：第一次或重試後出現都立即判失敗。
- 導向 `/login`、`returnTo=/operator`、登入頁 200 的斷言沒有改變。
- 登入、改密碼、登出、建立工作不經過這段程式，仍只送一次。
- 密碼流程中的其他 GET 也不重試：它們帶 session，部分會寫稽核，不能視為沒有副作用。API 的 `/readiness` 503 是有意義的未就緒回應，同樣不重試。這些請求若遇到單次 502，仍會使 gate 失敗。

## 證據格式

報告的 `web_login_attempts` 逐次記錄 `path`（不含查詢字串）、`attempt`、`at`（UTC）、`elapsed_seconds`、`status`、`transport_failed`。遇到 502、503、504 時，檢查的 `detail` 另寫次數：

- 重試後成功：`operator status=307 login=status=200 attempts: /operator=2 /login=1`
- 用完仍失敗：`operator status=502 (expected redirect to /login) attempts: /operator=4`

staging 的演練收據由 `staging_lifecycle.py` 的 `staging_live_gate_proof` 產生，現在也帶 `web_login_attempts`，欄位與上述相同。每個值都先檢查型別與範圍：

- `path` 只能是 `/operator` 或 `/login`；`attempt` 每頁從 1 連續編號，最多 4；`at` 只能是 UTC 毫秒時間；`elapsed_seconds` 在 0 到 60 之間。
- `status` 是 100 到 599，連線失敗時為 0；`transport_failed` 是布林值，且必須與 `status` 相符。
- 出現查詢字串、任意文字、多餘或缺少的欄位、編號跳號時，整份紀錄拒收，該階段判失敗，錯誤訊息不重複內容。不採「略過該列」，因為那會藏掉一次重試。

## 修正前後對照

同一序列（第一次 502，第二次 307 到正確登入頁）分別送進 `origin/dev` `5f5d56247` 與本次的 `evaluate_gate`，使用注入時鐘：

| 版本 | 結果 | 送出的請求 |
| --- | --- | --- |
| 修正前 | 失敗，`operator status=502 (expected redirect to /login)`，與 run 52387924212 的失敗訊息相同 | `/operator` 1 次 |
| 修正後 | 通過，三次嘗試都留在 `web_login_attempts` | `/operator` 2 次、`/login` 1 次 |

其他序列直接送進兩版的 `_check_web_login`，結果：

| 序列 | 修正前 | 修正後 |
| --- | --- | --- |
| `/operator` 持續 502 | 失敗，1 次 | 失敗，4 次，注入時鐘共等 15 秒，訊息含 `attempts: /operator=4` |
| 307、`/login` 503、200 | 失敗 | 通過，`/login` 2 次 |
| 307、200 | 通過 | 通過，請求與 `detail` 完全相同 |

完整 staging 演練也有對應案例（`StagingWebOriginLiveGateRegressionTests`）：502 後恢復會得到 `verified`，收據列出三次嘗試；持續 502 用完四次則為 `verification_failed`，且不會送出第五次。

## 502 調查

### 已確認

| 來源 | 內容 |
| --- | --- |
| run 52387924212 的 `staging-rehearsal-receipt.json` | 73 項 live gate 檢查只有 `auth:web_operator_requires_login` 失敗；11 個階段過 10 個 |
| 同一收據 | `web_custom_domain` 在 live gate 之前已通過：DNS、憑證、網域皆 ACTIVE，且經同一公開網域讀到正確導向。所以不是網域或憑證尚未生效 |
| 同一收據 | live gate 之前的 `rollback_rehearsal` 對 web 把 100% 流量切到 `…-web-rb-…`，再切回 `…-web-00001-zc4` |
| 同一 gate 的其他檢查 | 502 之後，經同一公開網域的登入、session、管理頁、登出檢查全部通過，中斷很短 |
| 候選 `d00527660` 的 Terraform | web 為 `min_instance_count = 0`，沒有常駐執行個體 |
| 候選 `d00527660` 的 `load_balancer.tf` | staging 的 `web_lb_release` 沒有 `log_config`，未設定後端請求紀錄 |
| job 162045879266 的步驟時間與 log | 驗證階段為 21:28:44Z 到 21:38:39Z；log 沒有各階段或各請求的時間，無法定出 502 的秒數 |

### 取自先前紀錄，本次無法重新查證

`ODP-STAGING-ADMISSION-P10-20261226` 2026-12-29 的紀錄：當時 web 的 Cloud Run 沒有 5xx，也查不到負載平衡 5xx；同一網址 21:38:16Z 到 21:38:37Z 的其他請求正常；21:39Z 後重測 2 次正常。

本次在 2026-12-30 16:50Z 前後重查 Cloud Logging 與負載平衡設定，因主機預設 GCP 帳號需要本人重新驗證而失敗，沒有改用其他帳號。

### 判斷

| 可能原因 | 判斷 |
| --- | --- |
| 網域或憑證剛生效 | 排除，前面階段已通過 |
| 應用程式自己回 502 | 不支持：先前紀錄顯示 web 沒有 5xx |
| 冷啟動，或流量切回後上游尚未就緒 | 最可能，但沒有請求紀錄可證 |
| 負載平衡或網路的其他瞬間錯誤 | 無法排除，當時沒有開啟紀錄 |

PR #2263（`979e616bb`，2026-12-29 併入 dev）已把 staging web 改為常駐 1 個執行個體，並為負載平衡後端開啟 100% 請求紀錄。這兩項晚於失敗的部署。負載平衡設定屬於 staging foundation，**是否已實際套用尚未確認**，需在 GCP 登入恢復後讀回。若已套用後仍出現 502，就能由 `web_login_attempts` 的時間對到負載平衡紀錄，屆時應另開卡處理。

## 對各環境的影響

- staging、dev、production 都由 `evaluate_gate` 執行同一規則。沒有遇到 502、503、504 時，請求次數與判定都不變，只多一項限制：兩頁合計滿 60 秒才回來的結果判失敗。遇到時，每頁最多多等 15 秒、多送 3 次匿名 GET，兩頁合計仍不超過 60 秒時限。
- dev 與 production 的部署會寫出完整報告，包含 `web_login_attempts`。
- `staging_lifecycle.py` 直接呼叫 `_check_web_login` 的階段（API／Web 冒煙、自訂網域、回復演練）沒有提供紀錄清單，所以仍各送一次。自訂網域階段原本就有外層輪詢，不會重複疊加。

## 不在本次範圍

重新部署 staging、代按核准、改正式環境、放寬其他驗證、訂單重讀第 58 步。本次修改 `delivery_toolchain`，併入 dev 會使既有 staging 候選失效，重新部署須另取得使用者同意。
