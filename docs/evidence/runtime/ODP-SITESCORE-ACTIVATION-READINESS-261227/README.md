# SiteScore 啟用條件核對與交接

- 任務：`ODP-SITESCORE-ACTIVATION-READINESS-261227`，接手 `ODP-BUSINESS-LIVE-E2E-ACCEPTANCE-001` 的 `dev-prerequisites.md` §4.5、§6.1
- 作者 Claude，獨立審查 Codex；核對時間 2026-12-26，程式基準 `6141dc09a9`
- 性質：離線核對與交接。測試全用合成資料。本卡沒有登入環境、查詢資料庫、簽核、啟用模型或建立決策

## 1. 結論

**SiteScore 維持停用，governance 仍未完成。** 兩個啟用條件都沒有證據：

1. 沒有現行的合格標記數。唯一的收據是 2026-07-25 的 0 筆，資料時點過舊，當時的判定規則也已改過。
2. 沒有獨立標記主管的核准，也沒有指名由誰核准。

另有一件事需要負責人決定：Dev 只有模擬資料，而啟用條件要求真實標記（第 5 節）。

## 2. 實證核對

### 2.1 已驗

| 項目 | 結果 | 依據 |
| --- | --- | --- |
| Dev 目前停用 SiteScore | `available=false`、`governedDisabled=true`、`DATA_CONTRACT_NOT_MATURE` | Deploy Dev run `52002455963`，部署 `d31407a43f`，產物 `17935023507` 的 `cloud-run-smoke.json` |
| Dev 回報的標記數來源 | 0／0，`observedAt` 2026-07-25T15:20:00Z，`inventoryVersion` `pg16-production-model-inventory-2026-07-25-v1` | 同上。這是程式內附收據的內容，不是這次部署的讀數 |
| 兩租戶已完成的 SiteScore 決策 | `d4fe5181` 0、`e34f2117` 0（`counted`） | 同產物的 `acceptance-prerequisite-counts.json`，2026-12-26T20:48:58Z，SHA-256 `a850af2423e312cc162cd2e26c4ced8380a00b6c9d65588ad701c0a28703d6d4`，已下載重算相符 |
| 門檻 | 200 | `production_contracts.py` 與 `MODEL_SPECS["sitescore"].minimum_rows` 一致 |

### 2.2 缺件

| 需要的證據 | 現況 |
| --- | --- |
| PG16 `model_ready.candidate_site_view` 現行合格標記數 ≥ 200 | **缺**，現值未知，不是 0 |
| 同一次讀數的 view 版本、安裝檔 SHA-256 與資料時點 | **缺** |
| 標記是真實資料的證明 | **缺** |
| 具名的標記主管及其核准 | **缺**。既有交接包只寫 `Human/Ops`，`evidence_owner` 為 `UNVERIFIED` |
| 已登錄並通過驗證的 SiteScore 候選模型 | **沒有找到證據**；由 `ODP-PRODUCTION-MODEL-REGISTRY-001` 負責，目前 `todo` |
| 模型放行核准與回退版本 | **缺** |
| 兩租戶各一筆正式決策 | **缺**（0／0） |

### 2.3 不可沿用

| 項目 | 原因 |
| --- | --- |
| 2026-07-25 的 0 筆 | 之後 `candidate_site_view` 的 SQL 改過日結來源與資料可用時間的判定，版本名稱卻仍是 `candidate-site-view-v2`。它不能代表現況，也不能證明現在仍是 0 |
| ForecastOps 的 1,303 筆、交易或訂單筆數 | 不是 SiteScore 標記 |
| 兩租戶決策數 0／0 | 計算的是業務決策，不是標記 |
| `sitescore_gate2_receipt.json` 的 0 筆 | 原因是 `NO_SOURCE_INVENTORY`，表示沒有讀到來源 |
| Dev 模擬資料、本卡的合成測試 | 負責人 2026-12-01 的決定只允許用於 DEV 候選 |

## 3. 判讀收據時要注意

以下是現行程式的行為。本卡以測試或程式核對確認，沒有修改產品程式。

| 行為 | 影響 |
| --- | --- |
| 收據的 `eligible_count` 只看 view 的合格旗標；`observed_count` 才是合格且有標記的筆數 | 兩者都要 ≥ 200，不能只看 `eligible_count` |
| view 版本不符時不會查資料列，但仍可產生收據：記下實際版本，筆數寫 0 | 先核對 `view_version`；不符時的 0 是「沒有計算」 |
| 載入時不檢查收據的時間，也不比對預期版本 | 過期與不同版本須由審查者看 `observed_at`、`view_version` 判定 |
| `auto_seeded` 不是 `false` 就拒絕載入；但產生器一律寫 `false`，也沒有資料來源欄位 | **自行標明為合成的收據會被擋下；從資料庫讀到的模擬資料不會被辨識。** 真實性必須由標記主管確認 |
| 收據達到 200 甚至 10,000 筆，SiteScore 仍停用 | 解除停用一定要另做經審查的程式變更 |
| `promote` 只檢查模型放行核准，不檢查標記主管核准，也不因候選標為 `SIMULATED` 而拒絕 | 兩份核准要由審查者分別核對；標記核准目前沒有機器可讀的格式或檢查 |
| 模型放行核准沒有到期欄位或時效檢查 | 審查者須核對 `approved_at` 與模型版本 |

測試在 `tests/models/test_model_ready_receipt.py`：

| 情境 | 結果 |
| --- | --- |
| 199 筆 | 未達門檻，不可訓練 |
| 200 筆 | 達到筆數門檻；收據仍不會啟用 SiteScore |
| 旗標合格 200、實際有標記 199 | 未達門檻 |
| 200 筆，但品質只量到 199 筆或完全未量 | 不可訓練 |
| 200 筆，但沒有核准、未決、自己核准、版本不符、角色不符或缺回退版本 | 拒絕放行 |
| 標明為合成的 200 筆收據 | 拒絕載入 |
| 收據檔、SiteScore 項目或必要欄位缺失 | 拒絕 |
| 舊時點、版本名稱含 `SIMULATED` 的收據 | 可以載入，但仍停用，且時點與名稱保留在證據中 |
| 不同 view 版本 | 不查資料列，照實記下該版本，筆數為 0 |

## 4. 接回順序

各步沿用既有入口，不新增審批機制。前一步沒有證據就不做下一步。

| 步驟 | 負責角色 | 要求 | 完成證據 |
| --- | --- | --- | --- |
| 1. 指名標記主管 | 專案負責人 | 不可是標記提供者、模型訓練者或放行申請人 | 具名紀錄 |
| 2. 讀回標記數 | 有資料庫讀取授權的操作人 | 執行下方兩個唯讀指令 | 新收據與 inventory 輸出，並附 view 安裝檔 SHA-256 |
| 3. 標記核准 | 步驟 1 的標記主管 | 依 `docs/evidence/models/sitescore/human-data-gate/intake_packet.md` 核對真實性、90 日成熟度、來源與時點 | 綁定步驟 2 收據雜湊的具名核准 |
| 4. 訓練與登錄 | `ODP-PRODUCTION-MODEL-REGISTRY-001` | 既有 `train`，`--data-origin` 照實填寫 | 模型版本、資料雜湊、指標與模型卡 |
| 5. 模型放行核准 | `model-review-board` 或 `model-risk-owner`，不可是申請人 | 具名核准須綁定模型版本。首次只能進 `SHADOW`；執行環境只使用 production 別名，所以之後還要一份 `FULL` 核准，並附已核准的回退版本 | 核准檔與放行紀錄 |
| 6. 解除停用 | `sitescore-platform-team`，另由獨立審查者審查 | 更新內附收據、`production_contracts.py`、`check_live_e2e_gate.py` 的 `GOVERNED_DISABLED_SERVICES` 及相關測試 | 已合併的 PR |
| 7. 部署後驗證 | 部署負責人 | SiteScore 顯示 `available=true` 且綁定步驟 5 的版本；`governedDisabled=false`；live gate 通過 | 同一 SHA 的部署產物 |
| 8. 兩租戶各一筆決策 | 各租戶的業務人員 | 見下方 | 計數收據兩租戶都 ≥ 1 |
| 9. 回到原卡 | `ODP-BUSINESS-LIVE-E2E-ACCEPTANCE-001` | 填入兩個決策 ID，執行 governance | 原卡的驗收收據 |

**步驟 2 的指令**（只列出，本卡沒有執行）：

```bash
python -m product_ops.modeling.release inventory --model sitescore
python -m product_ops.modeling.model_ready_receipt generate \
  --inventory-version <新的唯一版本> --output <新檔案>
```

- 一定要指定 `--output`。預設路徑已有 7 月的收據，產生器會拒絕覆寫。
- 收據沒有資料期間、品質筆數與安裝檔 SHA-256。前兩項看 inventory 輸出；最後一項在 `model_ready.view_contracts.installer_sha256`，須另外讀取。

**步驟 6、7 的先後：** live gate 不允許停用中的服務有 production 別名，而解除停用後沒有別名也會失敗。模型別名與解除停用的版本要安排在同一次上線。

**步驟 8 的要求：**

- 在 `d4fe5181` 與 `e34f2117` 各走一次正式流程：評分、`POST /decisions` 送審、`POST /decisions/{id}/decision` 決定。
- 送審人與決定人必須不同。`expansion_user` 可送審；`site_reviewer` 或 `executive` 可決定。
- `APPROVED` 或 `REJECTED` 都算完成。核准還需要開啟 `high_risk.sitescore.approve`；它預設關閉，須雙人核准。
- 決策 ID 填入原卡的 `records.evidence_decision_id`（主租戶）與 `foreign.evidence_decision_id`（另一租戶）。
- 不可直接寫入資料庫湊數。

## 5. 交回 Supervisor

| 事項 | 需要誰 |
| --- | --- |
| 指名 SiteScore 標記主管（步驟 1） | 專案負責人 |
| 決定 governance 要等真實標記，還是另行核准以模擬資料在 Dev 啟用 SiteScore。現行條件不允許後者 | 專案負責人 |
| 指派有授權的人執行步驟 2 | Supervisor |
| 另開工程卡：讓收據記錄資料來源與安裝檔 SHA-256，並讓 `promote` 檢查標記核准。這不在本卡範圍，也不是步驟 1、2 的前提 | Supervisor |

其他五組流程不依賴 SiteScore 決策，不受本卡影響。
