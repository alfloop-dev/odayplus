# 六組 live E2E 的 Dev 前置盤點（SIMULATED）

- 任務：`ODP-BUSINESS-LIVE-E2E-ACCEPTANCE-001-DEV-8`，接回 `ODP-BUSINESS-LIVE-E2E-ACCEPTANCE-001`
- 作者 Claude2；獨立審查 Antigravity2
- 盤點時間：2026-12-24T22:46Z 至 23:10Z；程式基準 `585c8443b6936abc038e7ea49baf6b36d8e655c9`
- 性質：**SIMULATED**。這是前置盤點與離線重現，不是驗收收據。六組流程都沒有執行，本文不代表任何一組通過。

## 1. 結論

目前還不能開始六組 SIMULATED 實跑。

| 前置 | 狀態 | 說明 |
| --- | --- | --- |
| Dev release 含 `585c8443` | **缺少** | Dev 現行版本是 `1ac29400`，比它舊 |
| `e34f2117` 有啟用中的 `platform_admin` | **齊備** | 22:16Z 部署後檢查實際登入並讀回 |
| `d4fe5181` 有啟用中的 `platform_admin` | **未知** | 找不到任何建立紀錄，也沒有可用的讀取途徑 |
| 六組流程的虛構帳號 | **缺少** | 已知 10 個帳號都是直接寫入身分表；是否另有受邀帳號未知 |
| 兩租戶各一筆已完成的 SiteScore 決策 | **未知** | 兩邊都沒有讀取途徑；Dev 的 SiteScore 模型目前停用 |
| AdLift、NetPlan 模型版本 | **未知** | 部署的程式碼版本相符，但沒有讀到 Dev 的實際執行結果 |

最關鍵的缺口是 `d4fe5181` 的管理員。若確實沒有，現有的正式途徑都建立不了（第 3 節已重現），需要第 6 節的小幅修正，並由負責人先同意修改契約。

## 2. 兩個管理員環境變數各屬哪個租戶

以下行號皆為 `delivery_toolchain/e2e/live_business_journeys.py` 在基準 SHA 的內容。

| 變數 | 必須屬於 | 依據 |
| --- | --- | --- |
| `ODP_DEV_ADMIN_USERNAME` | `d4fe5181-da2c-5438-bd12-230036ea6f59` | 變數定義 186；非 foreign 時預期租戶是 `scope.tenant_id`（6866），登入後的租戶必須相等（6902）；SIMULATED 的 `scope.tenant_id` 只能是 `SIMULATED_TENANT_ID`（183、12247） |
| `ODP_DEV_FOREIGN_ADMIN_USERNAME` | scope 的 `foreign_tenant_id` | 變數定義 189；預期租戶 6866；必須是不同於主租戶的 UUID（5978）。程式沒有寫死是哪一個，沿用既有紀錄時就是 `e34f2117-de4b-478c-82fd-13c4ef428d42` |

兩者都必須具有 `platform_admin`（6904），而且不能是流程中的任何業務帳號（6905）。

**同名變數有衝突。** 部署流程也使用 `ODP_DEV_ADMIN_USERNAME`（`.github/workflows/deploy-dev.yml:2345`），而現行部署收據顯示它綁定的是 `e34f2117` 的管理員。直接沿用會在 6902 的租戶檢查被擋下。實跑時應只在該次執行的環境內把它設為 `d4fe5181` 的管理員，不要更改 GitHub 上供部署使用的設定。

任務提到的兩份 2026-10 文件只當線索。上述 `e34f2117` 的現況來自 2026-12-24 的部署收據。

## 3. 離線重現（SIMULATED，隔離 PostgreSQL）

腳本在附錄 A。它執行正式入口 `python -m shared.identity.bootstrap`，再透過正式的邀請與接受路由操作，使用正式的登入、session 與權限檢查。唯一的替代是以一條 SQL 清除首位管理員的「首次登入須改密碼」標記，代替 Web 改密碼頁。相關的 `bootstrap.py`、`invitation_service.py`、`users_roles.py` 與 Dev 現行版本 `1ac29400` 逐位元相同。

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
| S7 | 歷史收據：PR #1891 固定提交 `65db5e74` 的 `sim-six-journeys-receipt.json` | 2026-12-09 |

查詢方式：`gh run download 51671565672 -n <artifact>`、`gh run view <run> --log`、`gh run list --workflow deploy-dev.yml`、`git show`、`curl`。S1 至 S3 是那次部署自行產生的紀錄，不是本卡登入 Dev 取得；之後若有變動，這些資料不會反映。S6、S7 只能說明當時的情況。

### 4.2 Release identity

| 項目 | API | Web |
| --- | --- | --- |
| SHA | `1ac2940012129b63860e75887887815a1c7e539d`；API 自行回報，部署後檢查再次確認（S1） | 流量 100% 在 `oday-web-1ac294001212-r51671565672-a1`（S3）；Web 自行回報的 SHA **未知** |
| Profile | `dev-admin`，`valid=true`（S1） | 部署設定為 `dev-admin`（S2）；Web 自行回報的值 **未知** |
| Manifest digest | 部署值如下；API 自行回報的值 **未知** | 部署值如下；Web 自行回報的值 **未知** |

- 部署的 manifest digest：`sha256:4f77e6d6a920dd1e7b4710a3349bca84e076449d426f13ef13028313fddc87b2`。我以 `compute_manifest_digest` 對 S2 重算，結果相同。
- 標為未知的欄位要由 `/api/v1/platform/release-identity` 讀回，該路徑未登入時回 401（S4）。
- **不包含 `585c8443`**：`git merge-base --is-ancestor 585c8443… 1ac29400…` 結束碼 1，反向為 0。`585c8443` 在 22:33Z 併入，晚於這次部署；到 22:57Z 沒有新的部署執行（S5）。

### 4.3 管理員

| 租戶 | 狀態 | 依據 |
| --- | --- | --- |
| `e34f2117` | **齊備**（截至 22:16Z） | 部署後檢查以密碼登入，讀回該租戶帳號，角色為 `auditor`、`platform_admin`；使用者清單 7 筆，身分稽核 25 筆，其中 bootstrap 事件 1 筆（S1）。其餘 6 個帳號的角色與狀態未知 |
| `d4fe5181` | **未知** | 沒有該租戶的管理員登入可用。S6 建立的 10 個帳號都沒有 `platform_admin`。正式途徑也無法在這個資料庫為它建立首位管理員（第 3 節），所以很可能沒有，但這是推論，不是讀回結果 |

### 4.4 虛構帳號

除 governance 的 `foreign_exporter` 屬於另一租戶外，其餘都必須在 `d4fe5181`，並有正式邀請與本人接受的稽核紀錄。同一流程內的帳號不可重複。

| 流程 | 位置與所需角色（程式行號） | 狀態 |
| --- | --- | --- |
| operations | primary：`operations_manager`；denied：`regional_supervisor`／`franchisee`／`pricing_manager`（970） | **缺少** |
| growth | primary：`pricing_manager`；marketer：`marketing_manager`；denied：`marketing_manager`／`operations_manager`（1032） | **缺少** |
| expansion | primary、approver：兩位不同的 `executive`；denied：`marketing_manager`／`pricing_manager`（1161） | **缺少** |
| governance | primary：`operations_manager`／`executive`；exporter：`auditor`／`compliance_officer`；denied：`expansion_user`／`marketing_manager`（1394） | **缺少** |
| governance | foreign_exporter：另一租戶的 `auditor`／`compliance_officer`（1397） | **未知** |
| franchise | primary：`franchisee`；denied：`operations_manager`（1552） | **缺少** |
| intake | primary：`site_reviewer`；denied：`pricing_manager`／`franchisee`（1619） | **缺少** |

「缺少」是指已知帳號都不合格。Dev 是否另有經邀請建立的帳號，因為讀不到使用者與稽核清單，仍屬**未知**。

已知帳號不合格的理由：S6 的記錄列出 `d4fe5181` 的 10 個帳號，由腳本直接寫入 `identity.accounts`，沒有邀請事件：

`sim-ops-mgr`、`sim-pricing-mgr`、`sim-expansion-user`、`sim-site-reviewer`、`sim-exec-approver`、`sim-franchisee-s1`、`sim-viewer-denied`、`sim-pricing-approver`、`sim-auditor`、`sim-exec-approver-2`

帳號 ID 也能佐證。該腳本以固定規則產生 ID，S7 中 7 個帳號的 ID 與規則算出的完全相同；正式邀請產生的則是隨機 ID。這補上了先前 `SIMULATED_ASSUMPTIONS.md` 列為未知的帳號來源。

後續邀請要注意：

- 這 10 個使用者名稱不能重用。邀請時只要同租戶已有相同名稱或信箱，不論狀態都會被拒（`shared/identity/invitation_service.py:246-251`）。
- `sim-auditor` 還缺 `site_reviewer` 角色，且權限等級是 `CONFIDENTIAL`；匯出帳號需要 `HIGHLY_RESTRICTED`。

### 4.5 SiteScore 決策與模型版本

| 項目 | 狀態 | 依據 |
| --- | --- | --- |
| `d4fe5181` 已完成的 SiteScore 決策 | **未知** | 需要該租戶具 `sitescore:VIEW` 的登入 |
| `e34f2117` 已完成的 SiteScore 決策 | **未知** | 同上 |
| SiteScore 模型 | **缺少** | `available=False`，原因 `DATA_CONTRACT_NOT_MATURE`，且沒有 production 版本（S1）。推論：若沒有既存決策，現況無法用正式評分產生新的一筆 |
| AdLift `adlift-statsmodels-matched-did-v2`、特徵 `matched-control-view-v1` | 讀回 **未知** | 兩個值是程式常數，Dev 現行版本的 `modules/adlift/domain/incrementality.py:18-19` 相符；沒有讀到 Dev 的 AdLift 報告 |
| NetPlan `netplan-ortools-cp-sat-v3` | 讀回 **未知** | 程式常數，Dev 現行版本的 `modules/netplan/application/production.py:177` 相符；沒有讀到 Dev 的求解結果 |

S7 記錄 2026-12-09 的 AdLift 工作成功但報告回 404，NetPlan 求解回 500。兩者都沒有留下版本值，也不能代表現況。

scope 需要的其他紀錄（例如 issue、plan、scenario、intake 的 ID）不在本卡範圍，未查證。

## 5. 缺少的存取

本卡沒有登入 Dev，也沒有使用資料庫連線。執行主機上雖有設定好的 gcloud 登入，但那是個人帳號，沒有紀錄授權本卡使用，因此沒有用它讀取 Dev。

| 缺少的存取 | 影響的欄位 |
| --- | --- |
| `d4fe5181` 管理員的唯讀登入（使用者清單、身分稽核） | 該租戶的管理員、帳號、邀請紀錄 |
| `e34f2117` 管理員的唯讀登入 | 其餘帳號的角色、`foreign_exporter` |
| 任一有效的 Dev Web 登入 | API 與 Web 自行回報的 SHA、profile、digest |
| 兩租戶各一個具 `sitescore:VIEW` 的帳號 | 已完成的 SiteScore 決策 |
| `d4fe5181` 可讀 AdLift 與 NetPlan 結果的帳號 | 實際執行的模型版本 |

若 `d4fe5181` 確實沒有管理員，第一項無法靠登入確認。可由資料庫負責人在既有授權內執行下列唯讀查詢，只回傳數量：

```sql
SELECT a.tenant_id, a.status, count(*)
FROM identity.accounts a JOIN identity.account_roles r USING (account_id)
WHERE r.role = 'platform_admin'
  AND a.tenant_id IN ('d4fe5181-da2c-5438-bd12-230036ea6f59', 'e34f2117-de4b-478c-82fd-13c4ef428d42')
GROUP BY 1, 2;
```

## 6. 下一步與最小修正方案

### 6.1 順序

1. 等 Dev 部署到包含 `585c8443` 的版本，並讀回兩端的 SHA、profile、digest。
2. 以第 5 節的查詢確認 `d4fe5181` 是否有管理員。
3. 若沒有，由負責人決定是否採用 6.2，因為它需要修改契約。若有，跳過 6.2。
4. 兩租戶的管理員各自邀請本租戶的帳號，由帳號本人接受並完成首次改密碼。使用新的使用者名稱。
5. 確認兩租戶各有一筆已完成的 SiteScore 決策。若沒有，須先處理 SiteScore 模型停用的問題；不得直接寫入決策資料。
6. 設定第 2 節的環境變數後，由原卡安排六組實跑。

### 6.2 方案：部署期的「租戶首位管理員」模式（只在確認沒有管理員時採用）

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

## 7. 本卡沒有做的事

沒有執行六組流程、建立 Dev 帳號、寫入 Dev、部署或觸發 workflow，也沒有修改產品程式。對 Dev 只送出 S4 的未登入讀取。第 6 節只是方案，尚未實作。六組實跑、收據獨審與具名業務驗收仍屬原卡。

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
