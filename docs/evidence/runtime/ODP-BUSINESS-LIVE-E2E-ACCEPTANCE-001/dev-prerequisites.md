# 六組 live E2E 的 Dev 前置盤點（SIMULATED）

- 任務：`ODP-BUSINESS-LIVE-E2E-ACCEPTANCE-001-DEV-8`，接回 `ODP-BUSINESS-LIVE-E2E-ACCEPTANCE-001`
- 作者 Claude2；獨立審查 Antigravity2
- 盤點時間：2026-12-24T22:46Z 至 23:10Z；程式基準 `585c8443b6936abc038e7ea49baf6b36d8e655c9`
- 更新：`ODP-BUSINESS-LIVE-E2E-ACCEPTANCE-001-DEV-9`，2026-12-25，作者 Claude，獨立審查 Antigravity2。更新了 Dev 版本（第 1 節、4.2），並以部署時的唯讀計數收據取代人工查詢（第 5 節）。其他盤點結果仍是上述時間的狀態
- 更新：`ODP-BUSINESS-LIVE-E2E-ACCEPTANCE-001-DEV-10`，2026-12-25，作者 Claude，獨立審查 Antigravity2。讀回第一筆 Dev 計數收據（第 5.1 節），據此更新第 1、2、4、5、6、7 節。第 3、8 節與附錄 A 未改
- 更新：`ODP-BUSINESS-LIVE-E2E-ACCEPTANCE-001-DEV-11`，2026-12-25，作者 Claude，獨立審查 Antigravity2。查明 `d4fe5181` 管理員與受邀帳號的來源（4.3），列出待邀請帳號（4.4）與各流程的前置（4.6），改寫下一步（6.1）。程式基準 `124e5caa79e542475021eecfbe4d3975c11ffdd1`；驗收程式與 `585c8443` 相比沒有變動，行號仍適用
- 更新：`ODP-BUSINESS-LIVE-E2E-ACCEPTANCE-001-DEV-13`，2026-12-26，作者 Antigravity2，獨立審查 Claude。接續 DEV-11（`#2156`）與 DEV-12（`#2166`，合併提交 `ffed3e00c2`），對齊 `delivery_toolchain/e2e/live_business_journeys.py`（程式基準 `6141dc09a9`）的六組共 17 個角色位置（`3+3+3+4+2+2`）、兩個外租戶位置（`operations.foreign_reader`、`governance.foreign_exporter`）、9 個待邀請帳號名單、外租戶本人拒絕前後讀回、scope v2 與 receipt v3 及現行行號（第 1、2、4.4、4.6、5.1、6.1、7 節）。參考 Dev 部署 run `52002455963`（workflow 觸發版本 `headSha`：`6141dc09a9b758f7840e0c635aa567a7a59ed7d6`；實際部署版本 `candidate_sha`/`release_sha`：`d31407a43f850d7cafad86b2691bf27f53d34bf8`）的唯讀 GitHub Actions 產物（manifest 與 `deployment/cloud-run-jobs/acceptance-prerequisite-counts.json`，`2026-12-26T20:48:58Z`，`counted`：`1/6`、`1/5`、`0/0`，未連線 Dev 執行環境；S15）。保留歷史時間性、DEV-11 原 16 位置紀錄、`#1891`、既有簽署、產品程式與帳號；離線交付不代表六組驗收通過。
- 性質：**SIMULATED**。這是前置盤點與離線重現，不是驗收收據。六組流程都沒有執行，本文不代表任何一組通過。

## 1. 結論

目前還不能開始六組 SIMULATED 實跑。

| 前置 | 狀態 | 說明 |
| --- | --- | --- |
| Dev release 含 `585c8443` | **齊備** | Dev 已部署 `11744e76`，包含 `585c8443`；後續 Dev 部署 run `52002455963`（2026-12-26，workflow 觸發版本 `headSha` 為 `6141dc09a9b758f7840e0c635aa567a7a59ed7d6`）實際部署版本為 `d31407a43f850d7cafad86b2691bf27f53d34bf8`，已包含 `#2166`（`ffed3e00c2`）；API 與 Web 自行回報的 `release-identity`（SHA、profile、manifest digest）仍**未知**（未登入 Dev 讀回，4.2） |
| `e34f2117` 有啟用中的 `platform_admin` | **齊備** | 計數 6；13:05Z 部署後檢查也實際登入並讀回 |
| `d4fe5181` 有啟用中的 `platform_admin` | **齊備** | 計數 1，來源已查明（4.3）。目前由誰保管、可否用於本驗收仍**未知** |
| 六組流程的虛構帳號 | **缺少** | `d4fe5181` 只有 1 個受邀帳號（`operations_manager`），而且是每日排程在用的帳號；`e34f2117` 缺少可用的外租戶匯出帳號（`governance.foreign_exporter`）與外租戶營運讀取帳號（`operations.foreign_reader`）（4.4） |
| expansion、intake 主要角色的權限 | **缺少** | 只給驗收程式要求的角色會被產品權限擋下（403），邀請時要多給一個角色（4.4） |
| 兩租戶各一筆已完成的 SiteScore 決策 | **缺少** | 兩租戶都是 0；SiteScore 模型仍停用，且沒有任務負責解除（4.5） |
| AdLift、NetPlan 模型版本 | **未知** | 部署的程式碼版本相符，但沒有讀到 Dev 的實際執行結果 |

計數來自 run `51778484049` 的收據，`recorded_at` 為 2026-12-25T12:56:55Z。這裡的 0 都是成功讀到且沒有資料，不是 `unknown`。後續參考 run `52002455963`（workflow 觸發版本 `headSha`：`6141dc09a9b758f7840e0c635aa567a7a59ed7d6`；實際部署版本 `candidate_sha`/`release_sha`：`d31407a43f850d7cafad86b2691bf27f53d34bf8`，`recorded_at` 為 `2026-12-26T20:48:58Z`，`status: counted`）：兩租戶（`d4fe5181`/`e34f2117`）依序仍為 `active_platform_admins` `1/6`、`active_invited_accounts` `1/5`、`completed_sitescore_decisions` `0/0`（5.1、S15）。

**下一步：請負責人回答第 6.1 節的一個問題。** 管理員帳號的來源已查明，但沒有紀錄說明目前由誰保管，也沒有紀錄明確授權用它發出本驗收的邀請。契約 §7.2 不需要修改，第 6.2 節的方案不採用。

SiteScore 決策只擋 governance。其他五組不依賴它，帳號與紀錄 ID 備妥後可以先跑（4.6）。

## 2. 兩個管理員環境變數各屬哪個租戶

以下行號皆為 `delivery_toolchain/e2e/live_business_journeys.py` 在基準 SHA `6141dc09a9`（含 `#2166`）的內容。

| 變數 | 必須屬於 | 依據 |
| --- | --- | --- |
| `ODP_DEV_ADMIN_USERNAME` | `d4fe5181-da2c-5438-bd12-230036ea6f59` | 變數定義 191；非 foreign 時預期租戶是 `scope.tenant_id`（7017），登入後的 principal 租戶必須相等（7053）；SIMULATED 的 `scope.tenant_id` 只能是 `SIMULATED_TENANT_ID`（188、12457） |
| `ODP_DEV_FOREIGN_ADMIN_USERNAME` | scope 的 `foreign_tenant_id` | 變數定義 194；預期租戶 7017；必須是不同於主租戶的 UUID（6121）。只用於讀回 `FOREIGN_ACTOR_SLOTS`（524、7144、12051）——即 `operations.foreign_reader` 與 `governance.foreign_exporter`——的身分與邀請稽核，絕不讀取主租戶資料。程式沒有寫死是哪一個租戶，沿用既有紀錄時就是 `e34f2117-de4b-478c-82fd-13c4ef428d42` |

兩者都必須具有 `platform_admin`（7055），而且不能是流程中的任何業務帳號（7056）。

**同名變數有衝突。** 部署流程也使用 `ODP_DEV_ADMIN_USERNAME`（`.github/workflows/deploy-dev.yml:2345`），而現行部署收據顯示它綁定的是 `e34f2117` 的管理員。直接沿用會在 7053 的租戶檢查被擋下。實跑時應只在該次執行的環境內把它設為 `d4fe5181` 的管理員，不要更改 GitHub 上供部署使用的設定。

任務提到的兩份 2026-10 文件只當線索。上述 `e34f2117` 的現況來自部署收據；2026-12-25 的部署（S9）綁定的仍是同一租戶。

## 3. 離線重現（SIMULATED，隔離 PostgreSQL）

腳本在附錄 A。它執行正式入口 `python -m shared.identity.bootstrap`，再透過正式的邀請與接受路由操作，使用正式的登入、session 與權限檢查。唯一的替代是以一條 SQL 清除首位管理員的「首次登入須改密碼」標記，代替 Web 改密碼頁。相關的 `bootstrap.py`、`invitation_service.py`、`users_roles.py` 與盤點時的 Dev 版本 `1ac29400` 逐位元相同，到現行版本 `2fcda441` 也沒有變動。

實際輸出（結束碼 0）：

```text
A1 bootstrap e34f2117 (empty database): [0, {"account_id": "6f8417a5-4951-4c5a-a95b-d840b5208013", "audit_event": "identity.account.bootstrap", "audit_event_id": "3362fae7-6fd5-4121-91f8-d51d4cc97bd5", "must_change": true, "role": "platform_admin", "status": "created", "tenant_id": "e34f2117-de4b-478c-82fd-13c4ef428d42", "username": "sim-home-admin"}]
A2 bootstrap d4fe5181 (e34f2117 admin active): [0, {"account_id": null, "audit_event": null, "audit_event_id": null, "must_change": false, "role": "platform_admin", "status": "noop_active_account_exists", "tenant_id": "d4fe5181-da2c-5438-bd12-230036ea6f59", "username": "sim-tenant-admin"}]
A2 tables compared / rows written / content changed: [22, 0, false]
A2 accounts per tenant: {"d4fe5181": 0, "e34f2117": 1}
A3 control: d4fe5181 on an empty database: [0, {"account_id": "c125fff3-3966-4a2c-af50-b663b3c7a22a", "audit_event": "identity.account.bootstrap", "audit_event_id": "34c7b4b6-2512-4bf5-bf7c-0a239808337f", "must_change": true, "role": "platform_admin", "status": "created", "tenant_id": "d4fe5181-da2c-5438-bd12-230036ea6f59", "username": "sim-tenant-admin"}]
B1 invite naming scope.tenant_id=d4fe5181: {"error": "INVITATION_SCOPE_INVALID", "status": 422, "tenant_id": null}
B2 admin invitation with tenant_id=d4fe5181 in body: {"error": "INVITATION_INPUT_INVALID", "status": 422, "tenant_id": null}
B1+B2 invitations per tenant: {"d4fe5181": 0, "e34f2117": 0}
B3 invite with forged X-Tenant-Id=d4fe5181: {"error": null, "status": 201, "tenant_id": "e34f2117-de4b-478c-82fd-13c4ef428d42"}
B4 admin invitation with forged X-Tenant-Id=d4fe5181: {"error": null, "status": 201, "tenant_id": "e34f2117-de4b-478c-82fd-13c4ef428d42"}
B5 accept B3: {"status": 201, "tenant_id": "e34f2117-de4b-478c-82fd-13c4ef428d42"}
B6 accept B4: {"status": 201, "tenant_id": "e34f2117-de4b-478c-82fd-13c4ef428d42"}
B7 accounts per tenant: {"d4fe5181": 0, "e34f2117": 3}
B7 invitations per tenant: {"d4fe5181": 0, "e34f2117": 2}
B7 roles in e34f2117: [["sim-admin2", "platform_admin"], ["sim-home-admin", "platform_admin"], ["sim-ops", "operations_manager"]]
B8 audit chain ok: true
```

判讀：

- **A2**：`e34f2117` 已有管理員時，為 `d4fe5181` 執行 bootstrap 得到 `noop_active_account_exists`。比對 `identity` 與 `odp_runtime` 共 22 張表，寫入 0 筆、內容無變化。原因在 `shared/identity/bootstrap.py:241-247`，檢查的是全資料庫任一啟用帳號，不分租戶。
- **A3 對照組**：同一指令在空資料庫會成功，因此 A2 不是輸入錯誤造成。
- **B1、B2**：指定別的租戶會被拒絕（422），不留下邀請。
- **B3 至 B7**：偽造 `X-Tenant-Id` 沒有作用，邀請和接受後的帳號都落在發出者的 `e34f2117`，包括 `platform_admin` 邀請；`d4fe5181` 始終是 0 個帳號。

Dev 現有的 `d4fe5181` 管理員不是這項結論的反例：它是在 `e34f2117` 受邀建立，之後由腳本直接改資料庫的租戶欄位移過去的（4.3）。

結束碼 0 不代表建立了管理員。日後任何部署步驟都必須檢查 `status` 是否為 `created`。

另外執行既有測試（同樣使用隔離 PostgreSQL）：`tests/identity/test_identity_bootstrap.py` 21 項通過；`tests/security/test_dev_smoke_invitation.py` 以 `-k "exporter or general_invite or provenance_roundtrip"` 選出的 4 項通過。

## 4. Dev 逐項盤點

### 4.1 使用的唯讀來源

| 代號 | 來源 | 資料時間 |
| --- | --- | --- |
| S1 | GitHub Actions run `51671565672` 的 artifact `runtime-release-dev-validation`（`sha256:da08f470bd4b649f6670ce529e46af60d1afae64572aa2e2181f8ab8eed2e2fc`），內含 `live-e2e-gate.json` 與 `cloud-run-smoke.json` | 2026-12-24T22:13Z 至 22:16Z |
| S2 | 同一 run 的 artifact `deployed-release-manifest-dev`（`sha256:4feab609cde7f42929b93544d81084bc810d719c613c8d373ba3cc2d1822485c`） | 22:17:30Z |
| S3 | 同一 run 的部署工作記錄，job `159735928183` | 22:14Z 至 22:17Z |
| S4 | 未登入的 GET／HEAD，對象為 Dev Web 公開網址的 `/login`、`/auth/session`、`/api/v1/platform/release-identity` | 22:49Z |
| S5 | GitHub 部署紀錄與 `deploy-dev.yml` 執行清單 | 22:57Z |
| S6 | 歷史記錄：帳號建立 run `48302753905`、`48319256058`（2026-12-09）與其程式 `21be48827:.github/scripts/seed_dev_stage3_actors_driver.py` | 2026-12-09 |
| S8 | GitHub Actions run `51683999844`（部署 `2fcda441`，結果成功）的 artifact `runtime-release-dev-validation`（`sha256:e60d6e47c7b35ea074b791da39f33b9f6c1c7e5a1eb06c40cdff10591ae77ba0`）、`deployed-release-manifest-dev`（`sha256:c0204691a22081d264e6cd977714a316c164eb5c840decd708943bb76044add2`）與部署工作記錄 job `159775226801` | 2026-12-24T23:31Z 至 23:44Z |
| S9 | GitHub Actions run `51778484049`（attempt 1，部署 `11744e76`，結果成功）的 artifact 與部署工作記錄 job `160092204424`。雜湊見 5.1 | 2026-12-25T12:52Z 至 13:07Z |
| S10 | GitHub Actions run `42812756281`（workflow ID `413241368`，提交 `48c4d1a47b24bd74d95e8d55fbade4855890e435`）的程式與工作記錄。該分支已不存在，提交仍可由 GitHub API 讀取 | 2026-11-10T12:05Z |
| S11 | run `43040029121`（`seed-dev-data`，提交 `7affee09de49b23ba875c038ea72892cd5da7c8d`）的程式與工作記錄 | 2026-11-11T14:36Z 至 14:37Z |
| S12 | 唯讀診斷 run `48300409813`、`48322890446`（`seed-dev-forecast-train`，動作 `diagnose`）的帳號清單 | 2026-12-09T12:24Z、14:30Z |
| S13 | 每日排程 run `44442915042`、`51707806296`（`seed-dev-orders-daily`）的工作記錄 | 2026-11-19T02:16Z、2026-12-25T02:18Z |
| S14 | GitHub `dev` 環境的 secret 名稱與更新時間，沒有讀取內容 | 2026-12-25 |
| S15 | GitHub Actions run `52002455963`（`Deploy Dev`，`workflow_dispatch` on `dev`，workflow 觸發版本 `headSha` 為 `6141dc09a9b758f7840e0c635aa567a7a59ed7d6`，實際部署版本 `candidate_sha`/`release_sha` 為 `d31407a43f850d7cafad86b2691bf27f53d34bf8`）的 `deployed-release-manifest-dev`（`sha256:d9a86b3e0c87edbc645c2f65d7b67ab331508456e8d4fd07627901aaae511154`）、`runtime-release-dev-validation`（`sha256:dc6541b4aaffb6d570c20146d33863e5fc410146f655a4708aff5dc9f5701697`）與 `release-phase-receipt-dev-auto`（`sha256:8781483ef1b1ce4dbf05c7797415d4d94503999283058e85e55957e3bb24d65e`） | 2026-12-26T20:13Z 至 20:58Z |
| S7 | 歷史收據：PR #1891 固定提交 `65db5e74` 的 `sim-six-journeys-receipt.json` | 2026-12-09 |

查詢方式：`gh run download 51671565672 -n <artifact>`、`gh run view <run> --log`、`gh run list --workflow deploy-dev.yml`、`git show`、`curl`。S1 至 S3、S8 與 S9 是部署自行產生的紀錄，不是本卡登入 Dev 取得；之後若有變動，這些資料不會反映。S6、S7 只能說明當時的情況。

### 4.2 Release identity

現行版本來自 S9：

| 項目 | API | Web |
| --- | --- | --- |
| SHA | `11744e7689059ccd354dbd5ed90b3f426fcf6128`；只有部署流程自己的檢查從 `/platform/version` 讀到（13:03Z、13:05Z），之後沒有再讀回 | 流量 100% 在 `oday-web-11744e768905-r51778484049-a1`（13:05Z）；Web 自行回報的 SHA **未知** |
| Profile | `dev-admin`，`valid=true`；同樣只有部署檢查讀到 | 部署設定為 `dev-admin`；Web 自行回報的值 **未知** |
| Manifest digest | 部署值如下；API 自行回報的值 **未知** | 部署值如下；Web 自行回報的值 **未知** |

- 部署的 manifest digest：`sha256:6b0507cbc3f0ad9c380369b807375318c57ec59850301d17edd1f891f9f9c31a`。以 `compute_manifest_digest` 重算，結果相同。
- **API 與 Web 的 `/api/v1/platform/release-identity` 都還沒有讀回**，該路徑未登入時回 401（S4）。實跑前仍要從兩端讀回 SHA、profile、digest。
- **包含 `585c8443`、`42fa552b`（DEV-9 的計數收據）與 `47bfbbba`（把收據加入部署產物）**：三者對 `11744e76` 執行 `git merge-base --is-ancestor`，結束碼都是 0。
- 先前的版本：盤點當時為 `1ac2940012129b63860e75887887815a1c7e539d`（S1 至 S3），之後為 `2fcda441918973decc735dc10afc2b58f09e8f00`（S8），都已被取代。

### 4.3 管理員

| 租戶 | 狀態 | 依據 |
| --- | --- | --- |
| `e34f2117` | **齊備** | 計數收據：啟用中的 `platform_admin` 6 個（12:56Z）。部署後檢查以密碼登入其中一個，角色為 `auditor`、`platform_admin`；使用者清單 7 筆，身分稽核 25 筆，其中 bootstrap 事件 1 筆（S9，13:05Z） |
| `d4fe5181` | **齊備** | 計數收據：啟用中的 `platform_admin` 1 個（12:56Z） |

**兩個帳號的來源（DEV-11 查明）**

| | `d4fe5181` 的管理員 | `d4fe5181` 受邀的 `operations_manager` |
| --- | --- | --- |
| 帳號 | `6b52f8cf-c327-4613-964f-04cd59054cd0`；使用者名稱可對應到個人，本文不列 | `1a25ddd2-d4f6-45b7-a3a6-bc8e164f0fc3`，`dev-forecast-bot` |
| 帳號存在 | 2026-12-09 兩次診斷都在 `d4fe5181`、啟用中，具全部 19 個角色（S12） | 同兩次診斷：`d4fe5181`、啟用中，只有 `operations_manager`，沒有限定門市（S12） |
| 建立途徑 | 2026-11-10T12:05:22Z 由 `e34f2117` 的管理員發出正式邀請 `6bcb9358-c558-4bab-88ff-e9f7adc4b53f`，12:05:24Z 接受，帳號建立在 `e34f2117`（S10）。2026-11-11T14:37:18Z 由 seed 腳本以一條 SQL 把 `identity.accounts.tenant_id` 改為 `d4fe5181`，影響 1 筆（S11） | 正式邀請：收據把它算入已接受的邀請（S9）。發出者與時間**未知**，不是由 GitHub workflow 建立。最晚 2026-11-19T02:16:45Z 已能使用（S13） |
| 保管角色 | 初始密碼當時存於 GitHub `dev` 環境的 secret；現在的清單已沒有這一項（S14）。首次登入得到 `PASSWORD_CHANGE_REQUIRED`，必須改密碼才能使用（S10）。改後的密碼由誰保管：**未知** | GitHub `dev` 環境的 secret `ODP_DEV_FORECAST_BOT_PASSWORD`（2026-11-19T01:45:20Z 設定），由每日排程使用；2026-12-25 仍能登入寫入（S13、S14） |
| 可否供本驗收使用 | **未知**。見下方 | **未知**。只有供每日預測排程使用的紀錄（提交 `782b2c84`） |

判讀：

- **與第 3 節不矛盾。** 邀請確實落在發出者的租戶 `e34f2117`；是之後的 SQL 更新把帳號移到 `d4fe5181`。這一步不是正式途徑，腳本也沒有寫入身分稽核事件，不應再使用。
- **收據為何沒把管理員算成受邀帳號。** 計數要求帳號與邀請同租戶（`product_ops/deployment/cloud_run_job_entrypoint.py:304`），而它的邀請仍屬於 `e34f2117`。DEV-10 寫「沒有完整的邀請紀錄」並不正確，在此更正。
- **對應關係是推論。** 收據不含帳號 ID。兩個帳號在 2026-12-09 的租戶、角色、狀態都與收據相符，之後也沒有找到其他來源，但不能排除有人在網頁上另做變更。
- **受邀帳號的發出者。** 邀請只能由同租戶的管理員發出，而 2026-12-09 時該租戶只有上述一位管理員，所以很可能由它發出；沒有直接紀錄。

授權方面查到的依據，都不足以認定可直接使用該管理員帳號：

- 建立時填寫的理由是依負責人指示，用於 Dev 的實際操作與驗收（S10）。這是當時的用途，由代理程式轉述，沒有提到本驗收。
- 原卡轉錄的負責人決定：2026-12-01 同意在 `d4fe5181` 以模擬資料執行六組流程；2026-12-11 要求帳號一律走正式邀請、不得直接寫入身分表。兩者都沒有指定由哪個管理員帳號發出邀請，也沒有指定保管人。

已查範圍與方法：

| 範圍 | 方法 | 結果 |
| --- | --- | --- |
| 看板歸檔、目前與 55 份封存的活動紀錄 | 以租戶代號、帳號名稱、workflow 名稱搜尋 | 沒有兩個帳號的建立紀錄 |
| `ODP-SIM-JOURNEY-INVITE-261213`（PR #1982）、PR #1985 | 讀 PR 說明與檔案清單 | 只改邀請紀錄的驗證程式與測試，沒有建立帳號 |
| 2026-12-09 之後的 GitHub Actions | 逐一列出部署與 `seed-dev-*` 等 26 個 workflow 的執行清單，共 309 次 | 會寫入帳號的只有 S6 的 `seed-dev-stage3-actors`，最後一次是 2026-12-09T14:03Z。107 次部署的記錄沒有逐份閱讀 |
| 2026-11-10 至 11-20 的 GitHub Actions | 列出非 `dev`／`main`／任務分支的執行 | 找到 S10、S11；沒有建立 `dev-forecast-bot` 的執行 |
| git 歷史與所有遠端分支 | 搜尋寫入 `identity.accounts` 或呼叫邀請 API 的部署腳本 | 除產品程式與 `provision_dev_smoke.py` 外，只有 S6 與 S11 的兩支腳本 |

更正：DEV-8 推論該租戶「很可能沒有」管理員，收據證明這個推論不成立。

### 4.4 虛構帳號

六組流程現行共有 **`3+3+3+4+2+2 = 17` 個角色位置**（`JOURNEYS_BY_ID`；主租戶 `d4fe5181` 共 15 個，外租戶 `FOREIGN_ACTOR_SLOTS`〔524〕共 2 個：`operations.foreign_reader` 與 `governance.foreign_exporter`）。

- 兩個外租戶角色位置都必須屬於 `foreign_tenant_id`（沿用既有紀錄時為 `e34f2117`），由**該外租戶自己的管理員**發出邀請並管理，本人接受；SIMULATED 期間僅能透過 `ODP_DEV_FOREIGN_ADMIN_USERNAME` 讀回其身分與邀請稽核。
- 其餘 15 個位置都必須在 `d4fe5181`，並有正式邀請與本人接受的稽核紀錄。同一流程內的帳號不可重複（6145）。

| 流程（位置數） | 位置與所需角色（程式行號） | 狀態 |
| --- | --- | --- |
| operations（3） | `primary`：`operations_manager`；`denied`：`regional_supervisor`／`franchisee`／`pricing_manager`（980-987；注意 `SIMULATED_BUSINESS_ROLES` 不含 `regional_supervisor`，SIMULATED 改用 `pricing_manager` 或 `franchisee`） | `primary` **角色相符**；`denied` **缺少** |
| operations（外租戶） | `foreign_reader`：外租戶的 `operations_manager`（985；拒絕前後須以本人讀回同一 `foreign_records.issue_id`，`read_foreign_issue` 1028／`_probe_cross_tenant_issue` 9016；若有限定 `store_ids` 必屬該外租戶且含 `foreign_records.store_id`、不得含主租戶 `store_id`，6963） | **缺少** |
| growth（3） | `primary`：`pricing_manager`；`marketer`：`marketing_manager`；`denied`：`marketing_manager`／`operations_manager`（1054-1062） | `primary`、`marketer` **缺少**；`denied` **角色相符** |
| expansion（3） | `primary`、`approver`：兩位不同的 `executive`；`denied`：`marketing_manager`／`pricing_manager`（1183-1191） | **缺少** |
| governance（4） | `primary`：`operations_manager`／`executive`；`exporter`：`auditor`／`compliance_officer`；`denied`：`expansion_user`／`marketing_manager`（1416-1425） | `primary` **角色相符**；`exporter`、`denied` **缺少** |
| governance（外租戶） | `foreign_exporter`：外租戶的 `auditor`／`compliance_officer`（1422） | **缺少** |
| franchise（2） | `primary`：`franchisee`；`denied`：`operations_manager`（1574-1581） | `primary` **缺少**；`denied` **角色相符** |
| intake（2） | `primary`：`site_reviewer`；`denied`：`pricing_manager`／`franchisee`（1641-1648） | **缺少** |

狀態依據是計數收據的 `active_invited_accounts`（S9；S15 run `52002455963` 的總數與 `by_role` 相同：`d4fe5181` 為 `operations_manager` 1、`e34f2117` 為 `platform_admin` 5，詳見 5.1）：

- `d4fe5181`：1 個，角色為 `operations_manager`（S9）。「角色相符」都是指這個帳號；它的門市範圍沒有核對，不等於可用。
- `e34f2117`：5 個，角色都只有 `platform_admin`（S9）。流程帳號不得具有 `platform_admin`（6851），所以都不能擔任 `foreign_exporter` 或 `foreign_reader`。

**位置與實際帳號的區別，以及為何由 8 個增為 9 個待邀請帳號。**

- **17 個角色位置**（`3+3+3+4+2+2`）不等於 17 個實際帳號。跨流程可以共用帳號，同一流程內不可重複（6145）。共用後實際需要 **10 個業務帳號**：主租戶 7 個新邀請＋主租戶 1 個 `operations_manager`（既有的 `dev-forecast-bot` 或另邀 `sim-acc-opsmgr-01`）＋外租戶 **2 個**新邀請。
- **依既有共用規則，必須增加第 9 個待邀請帳號（外租戶 `operations_manager`），無法維持原 8 個：**
  1. `operations.foreign_reader` 必須屬於 `foreign_tenant_id`，不能共用主租戶 `d4fe5181` 的 `operations_manager`。
  2. `governance.foreign_exporter` 禁止同時具有 `operations_manager`／`executive`（`_slot_business_role_requirements`，6822）；`operations.foreign_reader` 禁止具有稽核角色（`_slot_audit_roles`，6837 只放行 governance 兩個匯出位置），因此兩個外租戶位置**不可共用同一個帳號**。
  3. `e34f2117` 現有 5 個受邀帳號都只有 `platform_admin`，全數禁止擔任業務位置（6851）。
  4. 故必須由該外租戶的管理員額外邀請第 9 個帳號（建議 `sim-acc-foreign-ops-01`）。

**待邀請的 9 個帳號（SIMULATED；主租戶 7 個＋外租戶 2 個）。** 不同流程可以共用帳號，同一流程內不可重複（6145）。

| 使用者名稱（建議） | 租戶 | 角色 | 範圍 | 權限等級 | 用在 |
| --- | --- | --- | --- | --- | --- |
| `sim-acc-pricing-01` | `d4fe5181` | `pricing_manager` | 全租戶 | `CONFIDENTIAL` | growth primary；operations、expansion、intake 的 denied |
| `sim-acc-marketing-01` | `d4fe5181` | `marketing_manager` | 全租戶 | `CONFIDENTIAL` | growth marketer；governance denied |
| `sim-acc-exec-01` | `d4fe5181` | `executive`＋`expansion_user`（註 1） | 全租戶 | `CONFIDENTIAL` | expansion primary |
| `sim-acc-exec-02` | `d4fe5181` | `executive` | 全租戶 | `CONFIDENTIAL` | expansion approver |
| `sim-acc-franchisee-01` | `d4fe5181` | `franchisee` | `store_ids` 只含 `43c5bb03-30ac-5d75-8e5d-25144f1c06e8`（註 2） | `CONFIDENTIAL` | franchise primary |
| `sim-acc-reviewer-01` | `d4fe5181` | `site_reviewer`＋`expansion_user`（註 1） | 全租戶 | `CONFIDENTIAL` | intake primary |
| `sim-acc-exporter-01` | `d4fe5181` | `auditor`＋`site_reviewer` | 全租戶 | `HIGHLY_RESTRICTED` | governance exporter |
| `sim-acc-foreign-exporter-01` | `e34f2117`（外租戶管理） | `auditor`＋`site_reviewer` | 全租戶 | `HIGHLY_RESTRICTED` | governance foreign_exporter |
| `sim-acc-foreign-ops-01` | `e34f2117`（外租戶管理） | `operations_manager` | 全租戶（或 `store_ids` 僅含該外租戶 issue 所屬 `store_id`，且不得含主租戶 `store_id`） | `CONFIDENTIAL` | operations foreign_reader |

「全租戶」是指品牌、區域、門市、分派區域、熱區、模組六個欄位都留空。`CONFIDENTIAL` 是邀請的預設值；匯出帳號若沒有明確填 `HIGHLY_RESTRICTED` 就會不足。匯出帳號的 `auditor` 可改為 `compliance_officer`。

- **註 1：只給單一角色會被擋下。** expansion primary 要讀取並更新 `listing`（`read_rebalance_projection` 1219、`solve` 1236），`executive` 兩者都沒有；intake primary 要更新 `listing`（`decide` 1689），`site_reviewer` 只能讀取與建立。在驗收程式允許的角色中，只有 `expansion_user` 補得上，加上後也符合它的角色規則。這比原卡列的角色多一個，需負責人一併同意；另一個做法是修改產品權限，不在本卡範圍。
- **註 2：** 這是 2026-12-09 的門市（S6、S12），邀請前要確認仍存在。它必須與 franchise 的 `records.store_id` 相同。
- **角色與範圍必須一次給對。** 接受後再改角色或狀態，驗收就會判定不合格（`shared/identity/invitation_provenance.py:528`）。

歷史紀錄（DEV-11，2026-12-25，`#2166` 合併前，共 16 位置）：當時以上述 8 個待邀請帳號搭配主租戶 `operations_manager` 呼叫驗收程式的 `_slot_business_roles_authorized`，六組共 16 個位置全部通過；再對照 `shared/auth/rbac.py`，各步驟宣告的權限也都具備。該紀錄只檢查當時的角色與權限，未含 `#2166` 新增的 `operations.foreign_reader`，亦沒有連線 Dev。

現行核對（DEV-13，2026-12-26，含 `#2166`，共 17 位置）：以上述 **9 個待邀請帳號**搭配主租戶 `operations_manager`（共 10 個業務帳號）呼叫 `_slot_business_roles_authorized`（6844）、`_slot_audit_roles`（6837）、`_slot_store_requirements`（6958）、`SIMULATED_BUSINESS_ROLES` 與 `shared/auth/rbac.py`，六組 **`3+3+3+4+2+2 = 17` 個位置**全部通過，並已在 `tests/e2e/test_live_journey_evidence_coverage.py` 加入離線回歸（含 8 帳號合併衝突阻擋與 `foreign_reader` 門市範圍核對）。這只檢查隔離規則與離線替身，沒有連線 Dev。

| 驗收程式的檢查 | 行號 | 對名單的影響 |
| --- | --- | --- |
| 每個位置至少具有指定角色之一，且不得有 `platform_admin` | 6844 | 所以 4.3 的管理員與 `e34f2117` 既有的 5 個 `platform_admin` 都不能兼任流程帳號 |
| governance 各位置互斥 | 6818-6835 | 匯出帳號不得有 `operations_manager`／`executive`；primary 不得有稽核角色；denied 兩者都不得有 |
| 稽核角色只准用於兩個匯出位置 | 6837 | `auditor`／`compliance_officer` 不得加給其他帳號，故 `foreign_reader` 與 `foreign_exporter` 不能共用 |
| 同一流程內帳號不得重複 | 6145 | 跨流程可共用，但單一流程各位置必須為不同帳號 |
| 門市範圍 | 6958（`foreign_reader`：6963） | franchisee 必須明確限定主租戶門市；`foreign_reader` 若有限定門市，必屬外租戶且含 `foreign_records.store_id`、不得含主租戶 `store_id`；其餘帳號留空即可 |
| 登入者、租戶、角色與 scope 一致，且不能讀使用者管理 | 7504-7539 | 帳號須先完成首次改密碼，否則回 403 |
| 邀請與接受紀錄完整 | 7124 起 | 必須由同租戶管理員發出、本人接受；外租戶兩個位置由 `ODP_DEV_FOREIGN_ADMIN_*` 讀回 |

依情況還可能需要：

- **`operations_manager` 1 個**（建議 `sim-acc-opsmgr-01`）：現有的 `dev-forecast-bot` 是排程帳號，密碼在 GitHub secret 中無法讀回，也沒有供本驗收使用的紀錄。不使用它，就要另邀 1 個，用於 operations、governance 的 primary 與 growth、franchise 的 denied。
- **`records_manager` 1 個**：intake 的來源封鎖測試需要該租戶已核准的 `intake_audit_retention` 政策。負責人 2026-12-11 同意由 SIMULATED `records_manager` 核准；是否已核准**未知**。

S6 的帳號為何不合格：記錄列出 `d4fe5181` 的 10 個帳號，由腳本直接寫入 `identity.accounts`，沒有邀請事件：

`sim-ops-mgr`、`sim-pricing-mgr`、`sim-expansion-user`、`sim-site-reviewer`、`sim-exec-approver`、`sim-franchisee-s1`、`sim-viewer-denied`、`sim-pricing-approver`、`sim-auditor`、`sim-exec-approver-2`

帳號 ID 也能佐證。該腳本以固定規則產生 ID，S7 中 7 個帳號的 ID 與規則算出的完全相同；正式邀請產生的則是隨機 ID。這補上了先前 `SIMULATED_ASSUMPTIONS.md` 列為未知的帳號來源。

後續邀請要注意：

- 上表的使用者名稱沒有出現在 repo 或 2026-12-09 的帳號清單，但目前的清單沒有讀到，邀請前要再核對。
- 這 10 個使用者名稱不能重用。邀請時只要同租戶已有相同名稱或信箱，不論狀態都會被拒（`shared/identity/invitation_service.py:246-251`）。
- `sim-auditor` 還缺 `site_reviewer` 角色，且權限等級是 `CONFIDENTIAL`；匯出帳號需要 `HIGHLY_RESTRICTED`。

### 4.5 SiteScore 決策與模型版本

| 項目 | 狀態 | 依據 |
| --- | --- | --- |
| `d4fe5181` 已完成的 SiteScore 決策 | **缺少**（0 筆） | 計數收據，`counted`（S9，12:56Z） |
| `e34f2117` 已完成的 SiteScore 決策 | **缺少**（0 筆） | 同上 |
| SiteScore 模型 | **缺少** | `available=False`，原因 `DATA_CONTRACT_NOT_MATURE`，且沒有 production 版本（S9，13:04Z 至 13:05Z）。推論：現況無法用正式評分產生第一筆決策 |
| AdLift `adlift-statsmodels-matched-did-v2`、特徵 `matched-control-view-v1` | 讀回 **未知** | 兩個值是程式常數，Dev 版本 `11744e76` 的 `modules/adlift/domain/incrementality.py:18-19` 相符；沒有讀到 Dev 的 AdLift 報告 |
| NetPlan `netplan-ortools-cp-sat-v3` | 讀回 **未知** | 程式常數，Dev 版本 `11744e76` 的 `modules/netplan/application/production.py:177` 相符；沒有讀到 Dev 的求解結果 |

S7 記錄 2026-12-09 的 AdLift 工作成功但報告回 404，NetPlan 求解回 500。兩者都沒有留下版本值，也不能代表現況。

**SiteScore 停用由哪張卡處理：沒有卡負責解除，缺口交回 Supervisor。**

- 停用寫在程式裡：`models/shared_ml/production_contracts.py` 的 `sitescore` 契約。解除條件是 `model_ready.candidate_site_view` 至少 200 筆合格標記資料，並由標記負責單位獨立核准。附帶的「0 筆」觀測值是 2026-07-25 的固定紀錄，不是這次部署的讀數。
- 最接近的是 `ODP-PRODUCTION-MODEL-REGISTRY-001`（2026-12-25 查詢時為 `todo`）。負責人 2026-12-01 的決定只允許它以模擬資料訓練並登錄 DEV 候選；再往上放行要具名核准。它的驗收沒有列出解除這項停用，所以完成 DEV 候選後，SiteScore 仍會是停用。
- 需要 Supervisor 決定：把「取得標記核准並解除 SiteScore 停用」併入該卡，或另開一張。不得直接寫入決策資料來湊數。

### 4.6 各流程是否依賴 SiteScore 決策、執行順序與仍缺的紀錄 ID

只有 governance 需要已完成的 SiteScore 決策。它需要兩筆，主租戶與另一租戶各一；缺少時整組在開始前就停止（6153、6161、12460），不能只跑其中的核准部分。

| 順序 | 流程 | 依賴 SiteScore 決策 | 必要紀錄（行號） | 仍缺的紀錄 ID 與其他前置 |
| --- | --- | --- | --- | --- |
| 1 | franchise | 否 | `store_id`（1582-1583） | 主租戶門市已知（4.4 註 2，需重新確認）；缺另一租戶的 `store_id` |
| 2 | operations | 否 | `issue_id`（989-990） | 兩租戶的 `issue_id`（外租戶 `foreign_records.issue_id` 須真實存在）；外租戶經正式邀請的 `operations_manager`（`foreign_reader`）；SIMULATED 所需的 `ODP_DEV_FOREIGN_ADMIN_*` 帳密；若限定 `foreign_records.store_id` 且 `foreign_reader` 限定門市，`store_ids` 必屬外租戶且含該門市、不得含主租戶門市 |
| 3 | growth | 否 | `plan_id`、`campaign_id`（1063-1064） | 兩租戶的 `plan_id`、主租戶的 `campaign_id`。若動作選 `approve`，計畫建立者不可是核准者（4745），須由另一位定價人員建立 |
| 4 | intake | 否 | `intake_id`（1649-1650） | 兩租戶的 `intake_id`；`expansion_user` 角色與留存政策（4.4） |
| 5 | expansion | 否 | `scenario_id`、`rebalance_store_id`、`modelled_class`、`unmodelled_class`（1192-1198） | 以上全部，加上另一租戶的 `scenario_id`；門市須為 `avmready`（1222）；`expansion_user` 角色；具名核准的 `approval_ref`（1206） |
| 6 | governance | **是** | `approval_id`、`evidence_decision_id`（1427-1428，匯出時使用於 1532） | 兩租戶的 `approval_id` 與 `evidence_decision_id`；`approval_id` 須為待核准（1562）；具名核准的 `approval_ref`（1445） |

順序依缺少的前置由少到多排列。可以用 `--journey` 逐組執行（15223），但六組都完成才算整體通過（12488）。

**schema 版本：** scope 授權檔為 **`schema_version: 2`**（`odp.live-business-journey-scope`，`SCOPE_SCHEMA_VERSION = 2`，140）；封存收據為 **`schema_version: 3`**（`odp.live-business-journeys`，`RECEIPT_SCHEMA_VERSION = 3`，135，綁定 `evidence_class` 與 `runner` 身分；舊版 v1/v2 收據皆會被拒絕）。

關於紀錄 ID 與跨租戶隔離驗證（更正）：

- 2026-12-09 的 Dev 有可供尋找的資料：`d4fe5181` 有 15 間門市、3 個 NetPlan 情境、5 個 AdLift 活動設定、12 筆物件（S12）。這些是當時的數量，沒有取得可用的 ID；S7 的 issue 已處理過，也不能當成現在可用。
- **`e34f2117` 可能沒有對應紀錄。** 2026-12-09 的 `core.stores` 沒有它的門市（S12）。**更正（`#2166`）：** 現行 `operations` 已**不再**只憑拒絕碼判定跨租戶隔離通過（`_probe_cross_tenant_issue`，9016）。主租戶取得無內容的 403/404 拒絕（`CROSS_TENANT_ISSUE_REFUSALS`，177）**前後**，都必須由外租戶本人的 `operations_manager`（`foreign_reader`）成功讀回同一筆 `foreign_records.issue_id`（`read_foreign_issue` 1028 與 `foreign-owner-reread` 9021），核對 `issue.id`、`issue.tenantId` 與一致的 `issue.storeId`；不存在的 issue 會阻擋或失敗。其餘流程的通用 `probe_cross_tenant`（9003）仍驗證 403/404/422 拒絕（`governance` 另由 `foreign_exporter` 驗證外租戶匯出隔離），但外租戶 ID 仍應由該租戶自己的讀取結果佐證。
- **`operations` 與 `governance`**（具 `FOREIGN_ACTOR_SLOTS` 的兩組）都需要真實外租戶、真實紀錄、該租戶管理員正式邀請的外租戶帳號，以及 `ODP_DEV_FOREIGN_ADMIN_*` 帳密；其餘四組的 `foreign_tenant_id` 只要求是不同的租戶 UUID（6121），不一定要用 `e34f2117`。
- S7 用作「另一租戶」的門市 `dd3f0382-bb6c-595d-991c-7472ee5290a6` 其實屬於 `d4fe5181`（S12），不能沿用。

## 5. 計數收據與仍缺少的存取

### 5.1 部署時的唯讀計數收據

**第一筆 Dev 收據（DEV-10 讀回）**

| 項目 | 值 |
| --- | --- |
| Run | `51778484049`，attempt 1，`Deploy Dev`，結果成功；部署 SHA `11744e7689059ccd354dbd5ed90b3f426fcf6128` |
| 收據所在產物 | `runtime-release-dev-validation`，`sha256:6d26c214f059db826d1c5b450962f23d1703e6d4d5b28119bef47090b2cccafe` |
| 收據檔案 | `deployment/cloud-run-jobs/acceptance-prerequisite-counts.json`，`sha256:26225bf792c5f77e6d7347dc15cbb955da657dd4da08b5abf88d8c288d7cb09a` |
| Manifest 產物 | `deployed-release-manifest-dev`，`sha256:feea2a2ebedb54e84941eb8eb4e7c41e8ef607b59f54dd83534ad4e8b327409e` |
| `recorded_at` | 2026-12-25T12:56:55Z |
| `status` | `counted`，沒有 `readback_error` |

| 項目 | `status` | `d4fe5181` | `e34f2117` |
| --- | --- | --- | --- |
| `active_platform_admins` | `counted` | 1 | 6 |
| `active_invited_accounts` | `counted` | 1（`operations_manager` 1） | 5（`platform_admin` 5） |
| `completed_sitescore_decisions` | `counted` | 0 | 0 |

核對結果：

- 兩個產物下載後計算的雜湊，與 GitHub 記錄的相同。
- 收據的 `release_sha` 等於 manifest 的 `candidate_sha`，`environment` 等於 manifest 的 `target_environment`（`dev`）。
- 重算的 manifest digest 相同（4.2）。
- 產物內有收據，所以不需要改查工作記錄。仍以下方第 1 項的指令對照，該 run 只有一筆收據，內容相同。

數字是 12:56:55Z 的狀態，之後的變動不會反映。

**最新參考計數（DEV-13 唯讀讀回 GitHub Actions 產物 S15，未連線 Dev）**

以下由 GitHub Actions run `52002455963` 的中繼資料與非機密產物唯讀核對，明確區分 workflow 觸發版本（`headSha`）與實際部署版本（`candidate_sha` / `release_sha`）：

| 項目 | 值 |
| --- | --- |
| Run | `52002455963`（`Deploy Dev`，`workflow_dispatch` on `dev`，結果成功，2026-12-26T20:13:26Z 至 20:58:38Z） |
| Workflow 觸發版本（`headSha`） | `6141dc09a9b758f7840e0c635aa567a7a59ed7d6`（PR #2185 合併提交） |
| 實際部署版本（`candidate_sha` / `release_sha`） | `d31407a43f850d7cafad86b2691bf27f53d34bf8`（`release_id: odp-d31407a43f85`；`RELEASE_MANIFEST.json`、`release-phase-receipt.json` 與計數收據一致，已含 `#2166`／`ffed3e00c2`，為 `6141dc09a9` 祖先） |
| Manifest 產物 | `deployed-release-manifest-dev`（`sha256:d9a86b3e0c87edbc645c2f65d7b67ab331508456e8d4fd07627901aaae511154`），內含 `RELEASE_MANIFEST.json`（`sha256:f02f7950b0bb31f56fe479ef16b2400889c7cdf09288fb56e1dd6ee6f27e4fc0`；`manifest_digest`：`sha256:1648b5dcadc336c463062b56a9b11315145ced14be298f0f094f77f48c56fbdc`，以 `compute_manifest_digest` 重算相符；`release_profile`: `dev-admin`） |
| 收據所在產物 | `runtime-release-dev-validation`（`sha256:dc6541b4aaffb6d570c20146d33863e5fc410146f655a4708aff5dc9f5701697`） |
| 收據檔案 | `deployment/cloud-run-jobs/acceptance-prerequisite-counts.json`（`sha256:a850af2423e312cc162cd2e26c4ced8380a00b6c9d65588ad701c0a28703d6d4`；`cloud_run_execution`: `oday-migration-r-d31407a43f85-z682p`） |
| `recorded_at` | `2026-12-26T20:48:58Z` |
| `status` | `counted` |
| `active_platform_admins`（`d4fe5181`/`e34f2117`） | `1` / `6` |
| `active_invited_accounts`（`d4fe5181`/`e34f2117`） | `1`（`operations_manager` 1） / `5`（`platform_admin` 5） |
| `completed_sitescore_decisions`（`d4fe5181`/`e34f2117`） | `0` / `0` |
| API／Web 自行回報的 `release-identity` | **未知**（未登入 Dev 實測讀回） |

以下說明收據的格式與判讀方式。

Dev 部署的 migrate 工作在 migration 成功收據之後，多輸出一行 `receipt_kind` 為 `acceptance_prerequisite_counts` 的收據。只有 `ODP_DEPLOY_ENV` 剛好是 `dev` 才會查詢與輸出。

程式在 `product_ops/deployment/cloud_run_job_entrypoint.py` 的 `_emit_acceptance_prerequisite_counts`。它另開一條連線，在 `REPEATABLE READ READ ONLY` 交易內查詢，單一查詢上限 10 秒、等待鎖定上限 5 秒。查詢失敗不影響 migration 的收據與結束碼。

| 欄位 | 內容 |
| --- | --- |
| `status` | `counted`：三項都數到。`unknown`：至少一項讀不到 |
| `error_class` | 只在連線或整個交易失敗時出現，只有錯誤類別，沒有訊息 |
| `counts.<項目>.status` | 該項是 `counted` 或 `unknown` |
| `counts.<項目>.error_class` | 該項讀不到的錯誤類別，例如 `UndefinedTable`、`QueryCanceled`、`LockNotAvailable`、`InsufficientPrivilege` |
| `counts.<項目>.by_tenant` | 兩個租戶代號各自的數量；`unknown` 時沒有這個欄位 |
| `counts.active_invited_accounts.by_role` | 各租戶依角色的帳號數；一個帳號有多個角色時每個角色各算一次 |
| `release_sha`、`environment`、`recorded_at`、`cloud_run_execution` 等 | 與其他工作收據相同的共用欄位 |

收據不含帳號名稱、電子郵件、決策內容或連線字串。

| 項目 | 計算方式 | 判讀 |
| --- | --- | --- |
| `active_platform_admins` | `identity.accounts` 為 `active` 且具 `platform_admin` | `d4fe5181` 為 0：確定沒有管理員，進入 6.1 第 3 步。1 以上：跳過 6.2 |
| `active_invited_accounts` | `active` 帳號，且有已接受、未撤銷的邀請，並有成功的邀請與接受稽核事件 | 直接寫入身分表的帳號不算。數量夠不代表六組都齊備：是否為不同的人、範圍與權限等級仍由驗收程式逐一檢查 |
| `completed_sitescore_decisions` | 以產品使用的 `DurableDecisionStore` 讀各租戶的決策，狀態為 `APPROVED` 或 `REJECTED` | 兩個租戶都要 1 以上。不代表該筆決策的報告與稽核一定可以匯出 |

- **0 與 `unknown` 不同。** 0 是成功讀到且沒有資料；`unknown` 表示不知道，不得當成 0。
- 若資料表的列級安全限制會隱藏資料，查詢會直接失敗並標為 `unknown`（`InsufficientPrivilege`），不會少算。依現有 migration，這三項使用的資料表都沒有啟用列級安全限制。

**部署後在哪裡讀：**

1. **部署工作記錄**：`Deploy Dev` 該次 run 的「Deploy the admitted artifact by immutable digest」工作。指令：`gh run view <run> --log | grep '"receipt_kind": "acceptance_prerequisite_counts"'`。
2. **部署產物（建議）**：`gh run download <run> -n runtime-release-dev-validation`，再開啟 `deployment/cloud-run-jobs/acceptance-prerequisite-counts.json`。檔案不存在時上傳步驟不會失敗，所以缺檔不代表 0，請改查第 1 項。
3. **Cloud Logging 原始輸出**：工作 `oday-migration-r-<release SHA 前 12 碼>`，需要專案的讀取權限。

DEV-9 回報的缺口（產物不含這個檔案）已由 `DEV-FIX-A9229740EF95E0AD`（PR #2127）補上。

部署腳本讀不到收據時，檔案內容會是 `status: "unknown"` 加上 `readback_error`，沒有 `counts`，部署照常繼續：

| `readback_error` | 意思 |
| --- | --- |
| `execution_unreadable` | 找不到 migration 的執行名稱 |
| `log_read_failed` | 讀取 Cloud Logging 失敗 |
| `receipt_not_visible` | 讀了六次（間隔 5 秒）仍沒有看到；可改用第 3 項查原始輸出 |
| `receipt_rejected` | 內容無法解析、有重複，或不屬於這個版本或環境 |

### 5.2 仍缺少的存取

DEV-8 至 DEV-11 都沒有登入 Dev，也沒有使用 Dev 資料庫連線。執行主機上雖有設定好的 gcloud 登入，但那是個人帳號，沒有紀錄授權使用，因此沒有用它讀取 Dev。

| 缺少的存取 | 影響的欄位 |
| --- | --- |
| `d4fe5181` 管理員的唯讀登入（使用者清單、身分稽核） | 該租戶各帳號與邀請的明細（數量改由 5.1 提供） |
| `e34f2117` 管理員的唯讀登入 | 其餘帳號的明細 |
| 任一有效的 Dev Web 登入 | API 與 Web 自行回報的 SHA、profile、digest |
| 兩租戶各一個具 `sitescore:VIEW` 的帳號 | 決策的 ID 與內容（數量改由 5.1 提供） |
| `d4fe5181` 可讀 AdLift 與 NetPlan 結果的帳號 | 實際執行的模型版本 |

### 5.3 備查：人工查詢

正常情況使用 5.1 的收據。只有收據一直是 `unknown` 時，才由資料庫負責人在既有授權內執行下列唯讀查詢，只回傳數量：

```sql
SELECT a.tenant_id, a.status, count(*)
FROM identity.accounts a JOIN identity.account_roles r USING (account_id)
WHERE r.role = 'platform_admin'
  AND a.tenant_id IN ('d4fe5181-da2c-5438-bd12-230036ea6f59', 'e34f2117-de4b-478c-82fd-13c4ef428d42')
GROUP BY 1, 2;
```

## 6. 下一步與最小修正方案

### 6.1 順序

**要請負責人回答的問題：**

> 是否同意由 `d4fe5181` 的管理員帳號 `6b52f8cf` 依 4.4 的名單發出邀請，並在六組 SIMULATED 實跑時用來讀取該租戶的使用者與身分稽核？若同意，請指明目前由誰保管並操作這個帳號。

需要詢問，是因為來源已有紀錄，但保管人與本驗收的授權都沒有（4.3）。取得答覆前不列出可直接執行的邀請步驟。若已沒有人能登入，請負責人決定如何恢復；6.2 不適用，因為該租戶已有管理員。

答覆之後的順序：

1. `d4fe5181` 管理員邀請主租戶的 7 個帳號，`e34f2117` 的管理員邀請外租戶的 2 個帳號（`governance.foreign_exporter` 與 `operations.foreign_reader`，由外租戶自行管理），並依 4.4 決定是否加邀主租戶 `sim-acc-opsmgr-01` 與 `records_manager`。由各帳號使用者本人接受並完成首次改密碼。
2. 下一次 Dev 部署後，從新收據的 `active_invited_accounts` 核對數量與角色。
3. 用有效登入讀回 API 與 Web 兩端的 SHA、profile、digest（4.2），並取得 4.6 仍缺的紀錄 ID（含外租戶真實存在的 `foreign_records.issue_id`，及若需門市範圍時的 `foreign_records.store_id`）。
4. 在執行當次環境設定第 2 節的兩組管理員變數（`ODP_DEV_ADMIN_*` 與 `ODP_DEV_FOREIGN_ADMIN_*`）後，由原卡依 4.6 的順序安排不依賴 SiteScore 決策的五組。
5. 解除 SiteScore 停用後，在兩個租戶各以正式流程完成一筆決策（4.5），再跑 governance。這項準備可與前面各步同時進行。

| 誰可以做 | 項目 |
| --- | --- |
| 可自行執行 | Supervisor 為 SiteScore 停用指定負責的卡（4.5）；下一次部署後唯讀讀回新收據 |
| 須負責人決定或本人操作 | 回答上述問題；發出與接受邀請；登入 Dev；SiteScore 的標記核准與模型放行 |

**母卡交接與未核准清單（DEV-13 接回 `ODP-BUSINESS-LIVE-E2E-ACCEPTANCE-001`）**

下列項目尚未核准或尚未完成，DEV-13 離線補件不代替任何一項：

| 狀態 | 項目 | 負責／核准 |
| --- | --- | --- |
| 未核准 | `d4fe5181` 管理員 `6b52f8cf` 目前保管人與用於發出邀請／讀回稽核的授權 | 負責人 |
| 未核准 | `expansion.primary`（`executive`＋`expansion_user`）與 `intake.primary`（`site_reviewer`＋`expansion_user`）加配角色（4.4 註 1） | 負責人 |
| 未完成 | 正式邀請、本人接受與首次改密碼：主租戶 7 個＋外租戶 2 個（`sim-acc-foreign-exporter-01`、`sim-acc-foreign-ops-01`）＋視需要加邀 `sim-acc-opsmgr-01` 與 `records_manager` | 兩租戶各自管理員與使用者本人 |
| 未取得 | 外租戶真實 `foreign_records.issue_id`（及若需門市範圍時的 `store_id`）與其餘 4.6 缺少的紀錄 ID | 獲授權人員 |
| 未讀回 | API 與 Web `/api/v1/platform/release-identity` 登入讀回的 SHA、profile、manifest digest | 獲授權人員 |
| 未設定 | 執行當次的 `ODP_DEV_ADMIN_*`（`d4fe5181`）與 `ODP_DEV_FOREIGN_ADMIN_*`（外租戶） | 執行者 |
| 未核准／缺少 | SiteScore 200 筆合格標記核准、解除停用，與兩租戶各一筆已完成決策 | Supervisor 指派＋標記負責單位／負責人 |
| 未核准 | `expansion` 與 `governance` 具名核准 `approval_ref` | 具名業務核准人 |
| 未執行 | 六組 SIMULATED 實跑（產出 receipt v3）、獨立收據審查與具名業務簽收 | 母卡／獨立審查者／負責人 |

### 6.2 方案：部署期的「租戶首位管理員」模式（目前不採用，僅備查）

2026-12-25 的收據確認 `d4fe5181` 已有管理員，因此不需要這個方案。

在現有的 `shared/identity/bootstrap.py` 增加一個必須明確開啟的模式，不新增第二套流程，也不新增 HTTP 路由。

- **預設不變**：沒有開啟時，任一租戶有啟用帳號仍然不寫入。
- **開啟條件**：部署執行者以環境變數明確指定模式，並提供負責人核准的編號。執行環境必須是 `dev`，目標租戶必須與核准內容相同且已存在。任一項不符就拒絕，不寫入。
- **只能一次**：目標租戶已有任何狀態的 `platform_admin`，或稽核中已有該租戶的 bootstrap 事件，就不寫入。只檢查啟用帳號並不夠：`d4fe5181` 已有業務帳號，而且停用管理員後不應能再建一次。
- **並行安全**：沿用現有的全域鎖，再取得邀請服務使用的租戶鎖（`invitation_service.py:108`），避免與邀請同時進行。
- **稽核**：沿用 `identity.account.bootstrap`，在同一交易內寫入帳號與事件，並記下模式與核准編號；稽核寫入失敗就全部不成立。
- **密碼**：沿用一次性、最長 72 小時、首次登入必須更改的規則，輸出不含密碼。

需要修改的檔案：

| 檔案 | 內容 |
| --- | --- |
| `shared/identity/bootstrap.py` | 新模式與檢查 |
| `tests/identity/test_identity_bootstrap.py` | 預設仍不寫入（保留第 137 行既有測試）、成功一次、重跑、停用後重跑、並行、與邀請同時進行、環境或核准不符、稽核失敗還原 |
| `docs/design/ODP_WEB_PASSWORD_FIRST_AUTH_CONTRACT.md` | §7.2 現在規定任一啟用帳號存在就不動作，需加入這個例外，**須負責人同意** |
| `docs/design/ODP_DEV_ADMIN_RELEASE_PROFILE.md` | §5.1 操作說明 |

目前 repo 內只有臨時 staging 環境接上這個入口（`infra/terraform/modules/ephemeral_staging/main.tf:1693`），Dev 沒有。建議由獲授權的部署者以現行 release 的 worker image 單次執行，不加入自動部署。若要做成 workflow，應另開任務審查。

不採用的做法：直接寫入身分表；把預設檢查改成只看單一租戶；放寬邀請或讀取的跨租戶限制；暫時停用 `e34f2117` 的帳號以繞過檢查；放寬驗收程式的固定租戶。

## 7. 沒有做的事

DEV-13 只在隔離工作樹對齊三份文件與離線回歸測試，並唯讀檢視 GitHub Actions run `52002455963` 的中繼資料與非機密 manifest／計數產物（S15），以區分 workflow 觸發版本（`headSha`：`6141dc09a9b758f7840e0c635aa567a7a59ed7d6`）與實際部署版本（`candidate_sha`/`release_sha`：`d31407a43f850d7cafad86b2691bf27f53d34bf8`），再執行指定的離線 pytest 驗證。沒有連線或登入 Dev 執行環境、讀取憑證／金鑰／個資／受保護路徑（`tests/sources`、`test_listing_production_asset.py*`）、存取外部來源、發出邀請，也沒有修改 `#1891`、既有簽署、產品程式、帳號、排程或部署。API 與 Web 自行回報的 `release-identity` 仍標示未知；離線交付與測試通過不代表六組驗收通過。

DEV-11 只讀取 GitHub 上的執行清單、工作記錄、PR 與 secret 名稱，以及 git 歷史和看板紀錄，並在本機離線核對角色規則。沒有登入或連線 Dev、使用主機上的個人 gcloud 登入、建立帳號、發出邀請、觸發部署或 workflow、寫入 SiteScore 決策、讀取秘密內容，也沒有修改契約 §7.2 或產品程式。

DEV-10 只讀取 GitHub 上 run `51778484049` 的紀錄與產物，並更新本文。沒有登入或連線 Dev、觸發部署、重跑 CI、建立帳號、寫入決策或修改產品程式。

DEV-9 只加入唯讀計數與讀回，並以本機隔離 PostgreSQL 測試。沒有連線 Dev、觸發部署、建立管理員、修改契約 §7.2、寫入決策或啟用模型。GitHub 上的部署紀錄（S8）只有讀取。以下是 DEV-8 的範圍：

沒有執行六組流程、建立 Dev 帳號、寫入 Dev、部署或觸發 workflow，也沒有修改產品程式。對 Dev 只送出 S4 的未登入讀取。第 6 節只是方案，尚未實作。六組實跑、收據獨審與具名業務驗收仍屬原卡。

## 8. DEV-9 的測試結果

環境：本機隔離的 PostGIS 16 容器，程式基準 `441fef2f7d7ef34c01a6be612f597ebbfaeaab37`。沒有連線 Dev，也沒有觸發部署。

| 範圍 | 通過 | 失敗 | 略過 |
| --- | --- | --- | --- |
| 修改的兩個測試檔，加上部署 workflow、收據、egress 讀回測試 | 1253 | 0 | 0 |
| 其中本卡新增的計數測試（含 PostgreSQL 案例） | 32 | 0 | 0 |
| 其他會使用部署腳本或入口程式的部署、發布、契約測試 | 1902 | 12 | 22 |
| `test_dev_smoke_provisioning.py`、`test_audit_backlog_protection.py` | 417 | 1 | 0 |
| `test_native_matching_case_command_postgresql.py` | 3 | 96（含 94 項準備階段錯誤） | 0 |

失敗都發生在主機負載偏高時：

- 部署類 12 項：11 項是子程序逾時，重跑全部通過。另 1 項（`test_the_stage_passes_on_the_real_api_and_worker_with_external_fetch_retired`）的期限只有 0.05 秒，在未修改的基準上也會失敗；負載下降後，本分支與基準交錯各跑 4 次都通過。
- `test_actual_publisher_process_bootstraps_and_delivers_only_audits`：30 秒逾時，之後本分支與基準各重跑 2 次都通過。
- `test_native_matching_case_command_postgresql.py`：大多是 `NATIVE_…_DEADLINE_EXPIRED` 之類的期限錯誤。抽 5 項在同樣負載下比較，基準 2 通過 3 錯誤，本分支 3 通過 2 錯誤。**這個檔案沒有在本機完整通過，以同版 CI 的結果為準。**
- 22 項略過都在 `test_conditional_oidc_deployment.py`，是原有的條件略過，與本卡無關。

新增測試涵蓋：兩租戶都有管理員、只有一方有、有受邀帳號、完全沒有資料；交易內寫入被 PostgreSQL 拒絕（`ReadOnlySqlTransaction`）；連線失敗、缺表、查詢逾時、等待鎖定逾時、列級安全限制都標為 `unknown`；非 `dev` 環境不連線也不輸出；收據讀回失敗時，部署的成功與回復流程都不變。

## 附錄 A：離線重現腳本

需要 Docker、Python 3.12 與專案相依套件。在 repo 根目錄執行；只能指向可丟棄的 PostgreSQL，腳本會重建 `dev8_main` 與 `dev8_control` 兩個資料庫。

```bash
docker run -d --name dev8-pg -e POSTGRES_HOST_AUTH_METHOD=trust -p 127.0.0.1:33280:5432 postgis/postgis:16-3.5
UV_PYTHON=3.12 uv sync --frozen
W=$(mktemp -d)
sed -n '/^```python$/,/^```$/p' docs/evidence/runtime/ODP-BUSINESS-LIVE-E2E-ACCEPTANCE-001/dev-prerequisites.md | sed '1d;$d' > "$W/repro.py"
# 快取 bytecode，避免每個程序重新編譯套件
env -u PYTHONDONTWRITEBYTECODE PYTHONPYCACHEPREFIX="$W/pyc" .venv/bin/python -W ignore "$W/repro.py" postgresql://postgres@127.0.0.1:33280/postgres
docker rm -f dev8-pg
```

每次執行的帳號與事件 ID 都不同，其餘輸出應相同。

```python
"""SIMULATED offline reproduction. Usage: python repro.py postgresql://...  (disposable server only)"""
import hashlib
import json
import os
import secrets
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID

sys.path.insert(0, os.getcwd())
import psycopg

from shared.infrastructure.persistence.postgresql import PostgresEngine

HOME, SIM = "e34f2117-de4b-478c-82fd-13c4ef428d42", "d4fe5181-da2c-5438-bd12-230036ea6f59"
BASE = sys.argv[1].rsplit("/", 1)[0]
MIGRATIONS = ("000011_identity_schema.sql", "000028_identity_invitation_acceptance_budget.sql")


def fresh_db(name):
    with psycopg.connect(sys.argv[1], autocommit=True) as c:
        c.execute(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")
        c.execute(f"CREATE DATABASE {name}")
    url = f"{BASE}/{name}"
    with psycopg.connect(url, autocommit=True) as c:
        for m in MIGRATIONS:
            c.execute(Path("infra/db/migrations", m).read_text(encoding="utf-8"))
    return url


def q(url, sql, params=()):
    with psycopg.connect(url, autocommit=True) as c:
        return c.execute(sql, params).fetchall()


def snapshot(url):
    """Row count and content digest of every table in identity.* and odp_runtime.*."""
    out = {}
    for (t,) in q(url, "SELECT schemaname || '.' || tablename FROM pg_tables "
                       "WHERE schemaname IN ('identity','odp_runtime') ORDER BY 1"):
        rows = sorted(r[0] for r in q(url, f"SELECT row_to_json(t)::text FROM {t} t"))
        out[t] = (len(rows), hashlib.sha256("\n".join(rows).encode()).hexdigest())
    return out


def bootstrap_cli(url, tenant, username):
    """The formal deployment entry point, in its own process."""
    env = {**os.environ, "ODP_IDENTITY_DATABASE_URL": url,
           "ODP_IDENTITY_BOOTSTRAP_SECRET": "Aa1-" + secrets.token_urlsafe(24),
           "ODP_IDENTITY_BOOTSTRAP_EXPIRES_AT": (datetime.now(UTC) + timedelta(hours=1)).isoformat(),
           "ODP_IDENTITY_BOOTSTRAP_TENANT_ID": tenant, "ODP_IDENTITY_BOOTSTRAP_USERNAME": username,
           "ODP_IDENTITY_BOOTSTRAP_EMAIL": f"{username}@simulated.invalid"}
    p = subprocess.run([sys.executable, "-m", "shared.identity.bootstrap"], env=env, capture_output=True, text=True)
    return p.returncode, json.loads(p.stdout.strip().splitlines()[-1])


def show(label, value):
    print(f"{label}: {json.dumps(value, ensure_ascii=False, sort_keys=True)}")


def by_tenant(url, table):
    rows = dict(q(url, f"SELECT tenant_id::text, count(*) FROM identity.{table} GROUP BY 1"))
    return {"e34f2117": rows.get(HOME, 0), "d4fe5181": rows.get(SIM, 0)}


# --- 1. bootstrap ---------------------------------------------------------
def control_run():
    """Positive control in its own database, independent of the main run."""
    control_url = fresh_db("dev8_control")
    PostgresEngine(control_url, bootstrap=True, validate_schema=False).close()
    return bootstrap_cli(control_url, SIM, "sim-tenant-admin")


def main_run():
    """e34f2117 first, then d4fe5181 against the same database, with a full before/after comparison."""
    PostgresEngine(url, bootstrap=True, validate_schema=False).close()  # creates odp_runtime.*
    first = bootstrap_cli(url, HOME, "sim-home-admin")
    before = snapshot(url)
    second = bootstrap_cli(url, SIM, "sim-tenant-admin")
    after = snapshot(url)
    written = sum(abs(after[t][0] - before[t][0]) for t in after)
    return first, second, [len(after), written, before != after], by_tenant(url, "accounts")


url = fresh_db("dev8_main")
pool = ThreadPoolExecutor(2)
control, main = pool.submit(control_run), pool.submit(main_run)

# Imported while the bootstrap processes run; these modules are slow to load.
from fastapi import FastAPI
from fastapi.testclient import TestClient
from apps.api.app.routes.identity_invitations import create_invitation_acceptance_router
from modules.opsboard.application.identity_user_role_management import IdentityUserRoleManagementService
from apps.api.app.routes.operator_modules.users_roles import create_user_role_sub_router
from apps.api.oday_api.security.dependencies import require_operator_permission
from modules.opsboard.auth import AuthBoundaryConfig, AuthenticationBoundary, SigningKey, encode_compact_jwt
from shared.auth import Action, AuthorizationEngine
from shared.identity import SessionConfig, SessionService, SqlIdentityStore, SqlSessionRepository
from shared.identity.invitation_service import InvitationService
from shared.infrastructure.persistence.audit_log import DurableAuditLog

first, second, compared, accounts = main.result()
show("A1 bootstrap e34f2117 (empty database)", first)
show("A2 bootstrap d4fe5181 (e34f2117 admin active)", second)
show("A2 tables compared / rows written / content changed", compared)
show("A2 accounts per tenant", accounts)
show("A3 control: d4fe5181 on an empty database", control.result())

# --- 2. invitation API, production auth/session/permission stack -----------
engine = PostgresEngine(url, bootstrap=False, validate_schema=False)
audit = DurableAuditLog(engine)
key = SigningKey(kid="offline", algorithm="HS256", secret=secrets.token_bytes(32))
sessions = SessionService(repository=SqlSessionRepository(connection_factory=engine.pooled_connection),
                          config=SessionConfig())
boundary = AuthenticationBoundary(AuthBoundaryConfig(
    local_issuer="urn:offline", local_signing_keys={key.kid: key}, local_audiences=frozenset({"oday-api"}),
    principal_mappings={}, identity_store=SqlIdentityStore(connection_factory=engine.pooled_connection),
    session_service=sessions), audit_log=audit)


def guard(action):
    return require_operator_permission("user", action, engine=AuthorizationEngine(audit_log=audit),
                                       boundary=boundary, session_service=sessions)


app = FastAPI()
app.include_router(create_user_role_sub_router(
    IdentityUserRoleManagementService(engine=engine, audit_log=audit),
    require_view_permission_fn=guard(Action.VIEW), require_manage_permission_fn=guard(Action.UPDATE)),
    prefix="/api/v1/operator")
api = TestClient(app)
accept_app = FastAPI()
accept_app.include_router(create_invitation_acceptance_router(InvitationService(engine=engine, audit_log=audit)),
                          prefix="/api/v1")
accept_api = TestClient(accept_app)
((admin,),) = q(url, "SELECT account_id::text FROM identity.accounts")
# Stands in for the Web password route: the first login must rotate the one-time secret.
q(url, "UPDATE identity.password_credentials SET must_change = false WHERE account_id = %s RETURNING 1", (admin,))
now = int(time.time())
auth = {"authorization": "Bearer " + encode_compact_jwt(
    {"iss": "urn:offline", "sub": admin, "aud": "oday-api", "iat": now, "nbf": now - 5, "exp": now + 3600,
     "sid": str(sessions.create_session(account_id=UUID(admin), provider="local_password").session_id),
     "tenant_id": HOME}, key)}
USERS = "/api/v1/operator/users"


def person(name, roles, **extra):
    return {"username": name, "email": f"{name}@simulated.invalid", "roles": roles, **extra}


def post(label, path, body, headers=auth):
    r = api.post(path, headers=headers, json=body)
    data = r.json()
    show(label, {"status": r.status_code, "error": (data.get("error") or {}).get("code"),
                 "tenant_id": data.get("tenant_id")})
    return data


post("B1 invite naming scope.tenant_id=d4fe5181", f"{USERS}/invite",
     person("sim-cross-ops", ["operations_manager"], scope={"tenant_id": SIM}))
post("B2 admin invitation with tenant_id=d4fe5181 in body", f"{USERS}/invitations",
     {"email": "sim-cross-admin@simulated.invalid", "tenant_id": SIM})
show("B1+B2 invitations per tenant", by_tenant(url, "invitations"))
forged = {**auth, "x-tenant-id": SIM}
ops = post("B3 invite with forged X-Tenant-Id=d4fe5181", f"{USERS}/invite",
           person("sim-ops", ["operations_manager"]), forged)
adm = post("B4 admin invitation with forged X-Tenant-Id=d4fe5181", f"{USERS}/invitations",
           {"email": "sim-admin2@simulated.invalid"}, forged)
for label, issued, name in (("B5 accept B3", ops, "sim-ops"), ("B6 accept B4", adm, "sim-admin2")):
    r = accept_api.post("/api/v1/auth/invitations/accept", json={
        "invitation_id": issued["invitation_id"], "token": issued["token"], "username": name,
        "password": "Bb2-" + secrets.token_urlsafe(24)})
    show(label, {"status": r.status_code, "tenant_id": r.json().get("tenant_id")})
show("B7 accounts per tenant", by_tenant(url, "accounts"))
show("B7 invitations per tenant", by_tenant(url, "invitations"))
show("B7 roles in e34f2117", [list(r) for r in q(url, "SELECT a.username, r.role FROM identity.accounts a "
     "JOIN identity.account_roles r USING (account_id) WHERE a.tenant_id = %s ORDER BY 1", (HOME,))])
show("B8 audit chain ok", audit.verify_chain().ok)
engine.close()
```
