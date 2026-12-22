# ODP Requirement Dispositions & Governance Policy

- Status: Active Governance Standard & Registry
- Date: 2026-09-03
- Authority: Architecture Board / Platform Governance
- Enforcement: `delivery_toolchain/governance/check_requirement_members.py`
- Manifest: `delivery_toolchain/governance/set_valued_requirements.json`

---

## 1. 核心原則與治理目的

在軟體系統演進過程中，規格與實作常因時序、資料依賴或業務邊界產生落差。過往的失效模式顯示：
1. **缺席冒充完成**：將未實作的 MUST 需求僅以文字備註 `decided-not-doing`，在未經權限核准下實質改寫規格。
2. **AI 自簽豁免**：AI 代理人在開發或修復過程中自行決定放棄需求並登記豁免，使架構債務無聲累積。
3. **無期限的永久債務**：豁免與風險接受未設有效期限（Expiry），一經登記便永久脫離稽核視線。
4. **裝飾性限制與假精度**：在缺乏資料量測支撐的前提下實作複雜限制（例如無每期產能資料的時序限制，或充滿高度不確定性係數的配對稀釋優化）。

本政策確立機器可讀的 **Requirement Disposition Gate**，擴充既有 `set_valued_requirements.json`，將每一個集合型需求成員納入可驗證的生命週期治理，杜絕未經授權的規格縮水與虛假合規。

---

## 2. 五階段 Disposition 生命週期

每個需求成員的狀態處置必須嚴格遵循五個具名狀態：

```mermaid
stateDiagram-v2
    [*] --> OPEN: 需求識別 / 缺口登錄
    OPEN --> BLOCKED_BY_EVIDENCE: 等待資料源 / 環境證據
    OPEN --> DECIDED: 正式裁決 (Waiver / Amendment)
    OPEN --> IMPLEMENTATION_READY: 驗收標準與 Owner 就緒

    BLOCKED_BY_EVIDENCE --> OPEN: 證據已取得或解除阻塞
    BLOCKED_BY_EVIDENCE --> DECIDED: 經評估決定豁免/修訂
    BLOCKED_BY_EVIDENCE --> IMPLEMENTATION_READY: 證據齊備進入實作排程

    DECIDED --> IMPLEMENTATION_READY: 觸發重啟條件 (Reopen Trigger)
    DECIDED --> OPEN: 豁免過期或政策重評

    IMPLEMENTATION_READY --> VERIFIED: 程式實作完成且通過測試
    IMPLEMENTATION_READY --> BLOCKED_BY_EVIDENCE: 實作中遭遇證據阻塞
    IMPLEMENTATION_READY --> OPEN: 排程重排或需求變更

    VERIFIED --> OPEN: 驗證回歸或新版本重啟
    VERIFIED --> BLOCKED_BY_EVIDENCE: 生產路徑證據失效
```

### 狀態定義

| 狀態 | 英文標識 | 意義與進入條件 | 退出條件 / 必須欄位 |
|---|---|---|---|
| **待裁決** | `OPEN` | 需求缺口已識別，尚在調查或討論中，尚未做成正式裁決。 | 需具備 `rationale`/`note` 及 `assigned_to` 或 `next_review_date`。 |
| **證據阻塞** | `BLOCKED_BY_EVIDENCE` | 缺乏特定資料源、環境存取或執行期證據，無法判定可行性或進行實作；亦為「已移交人類治理、尚未裁決」之缺口的正確狀態。 | 必須具名 `evidence_needed`、`evidence_owner` 與 `next_review_date`；若宣稱已移交，必須具備可解析之 `formal_handback_ref`（見 §3.7）。**不得**要求其補 `decider`／`expiry`——無人裁決者不得被逼著簽署。 |
| **已裁決** | `DECIDED` | 經有權限之人類負責人做成正式裁決（需求修訂 Amendment 或具期限 Waiver）。 | 必須具備 7 大法定欄位：`formal_decision_ref`、`decider`（非 AI）、`decision_date`（不得為未來日期）、`scope`、`risk_owner`、`expiry`（未過期）、`reopen_trigger`。 |
| **實作就緒** | `IMPLEMENTATION_READY` | 需求與驗收標準已鎖定，已指派實作 Owner，排入具體交付批次。 | 必須具備 `assigned_to`、`target_phase` 或 `acceptance_criteria`。 |
| **已驗證** | `VERIFIED` | 程式碼已實作於代碼庫中，符號可解析，且通過 CI 自動化測試驗證。 | `status` 必須為 `satisfied` 且 `evidence` 參照真實存在的 Python 符號。 |

---

## 3. 嚴格治理守則（Hard Governance Gates）

### 3.1 索引與裁決嚴格區分（Absent is an Index, not a Decision）
- `status: "absent"` 僅表示該成員在目前的代碼庫中尚未有程式碼符號滿足，純屬技術現況索引。
- `absent` **絕對不得冒充裁決**。任何標記為 `absent` 的項目，其 `disposition.state` 不得為 `VERIFIED`。
- 在 `note` 中自行填寫 `DECIDED ...` 而未提供合規結構化 `disposition` 物件者，CI 檢查視為違規並直接中斷。
- **本條自 `ODP-MERGE-QUEUE-DISPOSITION-AUDIT-001` 起才真正被執行。** 此前它只是政策文字：`check_requirement_members.py` 僅審查自願宣告 `state: DECIDED` 的成員，note 內的裁決宣稱無人比對。現由 `find_nonimplementation_claim()` 比對成員 `note` 與 `disposition.rationale`，命中不實作裁決語（`DECIDED <日期>`、`not pursued`、`decided not to implement`、`已裁決不做`、`決定不實作`…）而狀態非 `DECIDED` 者一律拒絕。
- 偵測樣式刻意收窄：**描述缺席的句子必須繼續通過**（例如 `It is not a release mode, so a release cannot be gated on a backtest result.`）。若讓描述性語句命中，每個誠實登記的缺口都會被逼去申請它並不具備的豁免，反而製造假裁決。

### 3.2 嚴禁 AI 自簽豁免（Prohibition of AI Self-Signed Waivers）
- AI 代理人（包含但不限於 `Antigravity*`, `Claude*`, `Gemini*`, `Codex*`, `Copilot*` 等）**不得**作為 `decider` 簽署任何 Waiver、Risk Acceptance 或 Requirement Amendment。
- 裁決者必須為具名的人類治理角色（如 `Human/Ops`, `Architecture Board`, `Platform Governance Lead`, `Product Lead`, `Security Officer`, `Risk Committee` 等）。
- 檢驗工具 `check_requirement_members.py` 會自動以模式匹配拒絕任何 AI 簽署的裁決。

### 3.3 豁免有效期限與持續驗證（Expiry Gate）
- 任何 `DECIDED` 豁免或風險接受必須包含明確的 `expiry`（ISO 日期格式 `YYYY-MM-DD`）。
- CI 執行時會比對當前日期；一旦豁免超過有效期限，CI 立即報紅中斷，強制團隊重新檢視該項架構債務或推進實作。

### 3.4 明確的重啟條件與風險擁有者（Reopen Trigger & Risk Owner）
- 每個 Waiver 必須定義客觀、可觀測的 `reopen_trigger`（例如「當某資料源上線且覆蓋率超過 80% 時」、「當規劃週期需要每期排程時」）。
- 每個 Waiver 必須指派明確的 `risk_owner`，確保殘餘風險有人負責。

### 3.5 法定欄位在何處出現，即在何處受審（No Waiver Parking）
- 法定欄位構成一份豁免，**與它掛在哪個 `state` 底下無關**。成員只要帶有其中任一法定欄位，就必須帶齊全部七項，並通過 reference 可解析、`decider` 非 AI、`expiry` 未過期的完整檢驗。
- 此條修補的實際缺口：`ODP-FR-NET-002 / DILUTION` 為 `status: satisfied` + `disposition.state: VERIFIED`，其 note 裁定完整 pairwise 形式不實作，並帶有 `decider`、`expiry: 2027-09-01` 與 `reopen_trigger`——但在本條生效前，**這些欄位沒有任何一項被驗證過**，其有效期限會在 2027-09-01 靜默失效而 CI 全綠。
- 部分滿足的成員仍可合法在 `VERIFIED` 下承載其未實作部分的豁免；差別在於該豁免現在會如同 `DECIDED` 一樣到期、一樣拒絕 AI 簽署。
- **例外：`reopen_trigger` 不是裁決訊號。** 七項法定欄位中有六項描述「已經做成的裁決」——誰裁、何時裁、範圍、風險擁有者、何時失效、記錄在哪——沒有裁決就寫不出來，因此它們出現即代表有裁決。`reopen_trigger` 描述的是「未來哪個觀測會改變答案」，而移交（handback）需要它的理由與豁免完全相同。觸發集合因此定義為 `WAIVER_SIGNAL_FIELDS`（法定七項扣除 `reopen_trigger`）。
- 此例外的實際成因：`ODP-FR-SITE-001` 的 `BRAND_TRANSFER` 與 `FORMAT_CONVERSION` 是本政策所鼓勵的誠實形狀（`BLOCKED_BY_EVIDENCE` + 未簽署移交單），各自寫明「哪一份資料合約到位就解除阻塞」。把該欄位讀成裁決訊號，會使這兩筆被判為「缺 `decider` 與 `expiry` 的半份豁免」，而唯一的通過方式是把那兩個欄位編出來——正是 §3.2 禁止的 AI 自簽。**閘不得把誠實的缺口逼成假裁決。**
- 只要另有任一項真正的裁決訊號欄位（例如 `decider`）出現在非 `DECIDED` 狀態上，仍須補齊全部七項；`DECIDED` 亦仍須含 `reopen_trigger`。

### 3.6 裁決必須有日期（Decision Date）
- `decision_date`（ISO `YYYY-MM-DD`）為第七項法定欄位，且不得晚於檢查當日。
- 沒有日期的裁決無法計齡、無法排序、無法追溯到做成它的那場會議；`expiry` 只說何時失效，不說它從哪一天起算。

### 3.7 移交必須有可開啟的封包（Handback Must Point At Something）

- 移交（handback）是 AI 面對不得自簽之 MUST 缺口的**唯一合法出口**：缺口原封不動退回人類治理，不製造任何簽署。正因如此，它是 §3.1 的「已裁決不做」被堵死之後，下一個最值得偽造的句子——而且更廉價：一句「已提報 Human/Ops」就能讓成員無限期停在 `BLOCKED_BY_EVIDENCE`，而沒有任何人被記錄為收件者。
- 因此：成員的 `note` 或 `disposition.rationale` 宣稱已移交（`handback ... submitted`、`handed back to`、`HB-XXX-NNN` 封包編號、`已移交`、`移交單`、`已提報`）者，必須具備 `formal_handback_ref`，且該 reference 需通過與 `formal_decision_ref` 相同的可解析檢驗（庫內文件路徑、URL 或 PR/RFC 編號）。由 `find_handback_claim()` 比對。
- 偵測樣式同樣刻意收窄：**描述「尚未做、還欠什麼」的句子必須繼續通過**（例如 `Awaiting Batch 0 data source audit before scheduling solver integration or formal waiver.`）。若讓意向句命中，每個誠實登記的阻塞都會被逼去編一份它並不具備的移交單，與 §3.5 例外要避免的是同一個錯誤。

---

## 4. 正式需求裁決與豁免登錄表（Formal Dispositions Registry）

本節記錄各集合型 MUST 需求成員的正式處置與裁決依據：

### 4.1 `ODP-FR-NET-002`：NetPlan 硬限制

#### 成員：`SEQUENCING`（時序硬限制）
- **處置狀態**：`DECIDED`（正式 Waiver / 技術決策）
- **Formal Decision Ref**: `docs/governance/ODP_REQUIREMENT_DISPOSITIONS.md#odp-fr-net-002-sequencing`
- **裁決者 (Decider)**: `Human/Ops (Architecture Board)`
- **裁決日期 (Decision Date)**: `2026-09-02`
- **適用範圍 (Scope)**: NetPlan 展店求解器最佳化模型與時序排程邊界
- **風險擁有者 (Risk Owner)**: `Platform Architecture Lead`
- **有效期限 (Expiry)**: `2027-09-01`
- **重啟條件 (Reopen Trigger)**: 當業務規劃週期明確需要每期時序排程，且來源系統具備 per-period 施工與人力產能資料時。
- **裁決理由 (Rationale)**:
  時序限制需要 per-period 資源上限與行動先後順序資料。目前施工與人力容量僅以單一總量提供給求解器。在沒有真實數據餵入的情況下建立時序約束，將形成「裝飾性限制」。未建模的時序風險目前已由求解器在每次執行時明確於 `unmodelled_constraint_classes` 回報 `ConstraintClass.SEQUENCING`，避免操作者誤判。

#### 成員：`DILUTION`（稀釋硬限制）
- **處置狀態**：`VERIFIED`（實作 count-cap，並正式修訂 pairwise 形式）
- **Formal Decision Ref**: `docs/governance/ODP_REQUIREMENT_DISPOSITIONS.md#odp-fr-net-002-dilution`
- **裁決者 (Decider)**: `Human/Ops (Architecture Board)`
- **裁決日期 (Decision Date)**: `2026-09-02`
- **適用範圍 (Scope)**: NetPlan 展店求解器商圈稀釋效應模型
- **風險擁有者 (Risk Owner)**: `Optimization & Modeling Lead`
- **有效期限 (Expiry)**: `2027-09-01`
- **重啟條件 (Reopen Trigger)**: 當門市間配對稀釋係數之估計不確定性大幅降低，足以支撐高階線性化最佳化時。
- **裁決理由 (Rationale)**:
  現行採用商圈內開店數上限（`max_open_per_dilution_zone`）作為稀釋約束。完整的門市配對稀釋形式需引入 $O(n^2)$ 輔助變數，且配對稀釋係數本身帶有實質不確定性，對其過度優化屬於製造假精度。投資於 `ODP-FR-HZ-004` 熱區吸收率的真實量測是更優路徑。

#### 成員：`LEASE`（租約條件限制）
- **處置狀態**：`BLOCKED_BY_EVIDENCE`（`status: satisfied`；B 階段實作已於 PR #1804 合併，只在 `SIMULATED` 試點資料上驗證；等待 H05 真實租約資料與具名人類簽核）
- **實作證據 (Evidence)**: `solver/netplan/lease.py::LeaseAdmissibilityChecker`（PR #1804，merge `5849860379fd9bca97018bdf8a8f5c0aaadc56e5`，`ODP-NET002-LEASE-IMPLEMENTATION-001`）：`StoreLeaseContract`／`CandidateSiteLeaseTerms` 契約、缺值以 `UNMEASURED` fail closed（實測 0 仍可行）、`core.store_leases`（Alembic `0032`）與 durable repository，以及 MIP 與 production CP-SAT 兩個求解器一致的租約准入防線。只有 `NetPlanConstraints.enforce_lease_admissibility` 開啟時 `ConstraintClass.LEASE` 才移入 `modelled_constraint_classes`；預設關閉時仍列於 `unmodelled_constraint_classes`。solve metadata 以 `data_provenance` 區分 `SIMULATED_ONLY` 與 `AUTHORITATIVE`。
- **實作交付文件 (Implementation Evidence Ref)**: [`docs/evidence/human-decisions/ODP-NET002-LEASE-IMPLEMENTATION-001/README.md`](../evidence/human-decisions/ODP-NET002-LEASE-IMPLEMENTATION-001/README.md)（模擬資料集 `pilot_simulated_leases.json` 與 `SIMULATED_ASSUMPTIONS.md`）
- **2026-12-09 清冊寫回**: 依負責人 2026-12-01 決定以明確標示 `SIMULATED` 的輸入推進，實作已合併，故本成員以程式而言改為 `satisfied`。端到端驗證只跑在模擬試點資料；真實 H05 租約資料未提供、未做 live 資料庫或 production 驗證、具名人類簽核（Product Owner、ML Risk、Store Ops、Real Estate Finance、業務驗收）都不存在，因此維持 `BLOCKED_BY_EVIDENCE`，不得標為 `VERIFIED`。
- **Formal Handback Ref**: `docs/evidence/ODP_NET002_LEASE_DISPOSITION_2026-09-03.md#2-人類授權移交單human-authority-handback-package`
- **Evidence Request Ref**: `docs/evidence/ODP_NET002_LEASE_DATA_READINESS_2026-09-03.md#六決策記錄與重啟觸發條件-disposition--reopen-triggers`
- **Handback Package ID**: `HB-NET002-LEASE-001`
- **2026-09-08 人工決策更新 (Decision D18)**:
  使用者確認選擇「選項 A：實作／補齊租約契約」，不刪除需求、不建立 Waiver。
- **A 階段交付成果 (Stage 32A)**:
  `ODP-NET002-LEASE-CONTRACT-PREP-001` (PR [#1256](https://github.com/alfloop-dev/odayplus/pull/1256)，Approved HEAD `d70563166e344e2d560ea7cac2eb236ddd118892`，已合併入 `dev`)，交付目錄：[`docs/evidence/human-decisions/ODP-NET002-LEASE-CONTRACT-PREP-001/`](../evidence/human-decisions/ODP-NET002-LEASE-CONTRACT-PREP-001/)。
  包含 `lease-contract-draft.json`、`field-dictionary.md`、`solver-acceptance-matrix.md`、`human-input-request-H05.md` 與 `implementation-handoff.md`。
- **待確認證據 (Evidence Needed / H05 請求)**: 門市租約合約主檔（`core.store_leases` 或 CLM 系統，含 `lease_expiry_date`、解約金公式與續約權）及具備生產新鮮度保證與簽約截止日之候選新址 Feed 生產者；之後以非模擬（`AUTHORITATIVE`）租約資料載入 `core.store_leases`，在兩個求解器開啟 `enforce_lease_admissibility` 執行並讀回，並取得上述具名人類簽核。
- **證據／風險負責人 (Evidence & Risk Owner)**: `Store Operations Lead / Real Estate Finance Lead / Data Platform Lead`
- **下次檢視日期 (Next Review Date)**: `2026-10-01`
- **B 階段實作任務 (Stage 32B)**: `ODP-NET002-LEASE-IMPLEMENTATION-001`，已於 PR #1804 以模擬資料交付並合併（先前本節記載其為 `blocked` 待 H05，已過時）。
- **重啟條件 (Reopen Trigger)**:
  1. 企業建立或導入門市租約合約主檔 (`core.store_leases`)，提供每家門市之 `lease_expiry_date`、解約違約金公式與續約狀態。
  2. 建立具備生產新鮮度保證之候選新址 Feed 生產者（如完成 `listing.partner_feed` 簽約配置），並擴展資料模型納入簽約截止日 (`signing_deadline`) 與免租裝潢期。
  3. 財務與法務部門建立門市提前解約違約金與 MOVE 雙側檔期重疊試算服務 (`LeaseAdmissibilityChecker`) 並通過生產驗證。
- **裁決理由 (Rationale)**:
  Batch 0 查證確認生產系統無門市合約檔（`core.stores` 無 lease 到期日、解約金、續約權），候選新址雖有 `expansion.listings` Schema 定義，但外部來源受策略與安全閘門限制僅能人工單筆進件，`partner_feed` 未簽約配置，無任何自動化生產管線與新鮮度保證，且簽約截止日與租期條件完全缺失。
  若在無資料情況下強行實作限制，只能依賴常數或將 `None` 當作 `0.0`，將製造裝飾性限制並導致誤將關店視為零成本之重大決策風險。因此維持 `ConstraintClass.LEASE` 於 `unmodelled_constraint_classes`，以誠實宣告替代虛構限制，向 `Human/Ops` 與 `Architecture Board` 提交移交單 `HB-NET002-LEASE-001`，並依 D18 完成 A 階段契約與驗收矩陣準備。

---

### 4.2 `ODP-FR-SITE-001`：SiteScore 需求因子

#### 成員：`BRAND_TRANSFER`（品牌移轉）
- **處置狀態**：`BLOCKED_BY_EVIDENCE`（`status: satisfied`；B 階段實作已於 PR #1802 合併，只在 `SIMULATED` 資料上驗證；等待 H03 真實跨品牌資料與具名人類簽核）
- **實作證據 (Evidence)**: `modules/sitescore/application/brand_transfer.py::BrandTransferFeatureResolver`（PR #1802，merge `f3366948d2d998090700bf666d9ba4297961824d`，`ODP-BRAND-TRANSFER-IMPLEMENTATION-001`）：`core.brand_transfer_observations`（Alembic `0030`）、`BrandTransferObservation` 契約與 freshness／樣本／品牌分類閘、`BrandTransferIngestionService`，並接進 SiteScore 報表、scoring worker 與 intake score 路徑。觀測缺失、過期或品牌綁定不明時 fail closed，不回退 `0.15`／`1.0`；`brand_transfer_view.sql` 仍未接線。
- **實作交付文件 (Implementation Evidence Ref)**: [`docs/evidence/human-decisions/ODP-BRAND-TRANSFER-IMPLEMENTATION-001/README.md`](../evidence/human-decisions/ODP-BRAND-TRANSFER-IMPLEMENTATION-001/README.md)（模擬資料集 `simulated_brand_transfer_observations.json` 與 `SIMULATED_ASSUMPTIONS.md`）
- **2026-12-09 清冊寫回**: 依負責人 2026-12-01 決定以明確標示 `SIMULATED` 的輸入推進，實作已合併，故本成員以程式而言改為 `satisfied`。端到端驗證只跑在 `data_origin=simulated` 的資料；真實 H03 資料未提供、外部來源未啟用、live／production 能力未驗證、具名人類簽核（Product Owner、ML Risk、Commercial Strategy 來源 owner、業務驗收）都不存在，因此維持 `BLOCKED_BY_EVIDENCE`，不得標為 `VERIFIED`。
- **Formal Handback Ref**: `docs/evidence/ODP_SITE001_COMPONENT_DISPOSITIONS_2026-09-03.md#2-member-1brand-transfer既有品牌客群移轉處置`
- **Evidence Request Ref**: `docs/evidence/ODP_SITE001_DATA_READINESS_2026-09-03.md#34-待查證需求單evidence-request`（`ER-SITE001-BRAND-TRANSFER-001`）
- **Handback Package ID**: `HB-SITE001-BRAND-TRANSFER-001`
- **2026-09-08 人工決策更新 (Decision D16)**:
  使用者確認選擇「選項 A：實作／補齊真實資料與契約」，不刪除需求、不建立 Waiver。
- **A 階段交付成果 (Stage 30A)**:
  `ODP-BRAND-TRANSFER-CONTRACT-PREP-001` (PR [#1254](https://github.com/alfloop-dev/odayplus/pull/1254)，Approved HEAD `961225f63afc462cd55e474eda7fc4b0e300faa9`，已合併入 `dev`)，交付目錄：[`docs/evidence/human-decisions/ODP-BRAND-TRANSFER-CONTRACT-PREP-001/`](../evidence/human-decisions/ODP-BRAND-TRANSFER-CONTRACT-PREP-001/)。
  包含 `contract-draft.json`、`field-dictionary.md`、`source-consumer-map.json`、`human-input-request-H03.md` 與 `implementation-handoff.md`。
- **待確認證據 (Evidence Needed / H03 請求)**: 外部會員跨店消費數據/市調發票面板數據接入協議、資料綱要與特徵提取規格；之後以真實 `data_origin=measured` 觀測經 `BrandTransferIngestionService` 匯入並讀回 SiteScore 結果，並取得上述具名人類簽核。
- **證據／風險負責人 (Evidence & Risk Owner)**: `Market Intelligence Lead / Commercial Strategy Lead`
- **下次檢視日期 (Next Review Date)**: `2026-10-01`
- **B 階段實作任務 (Stage 30B)**: `ODP-BRAND-TRANSFER-IMPLEMENTATION-001`，已於 PR #1802 以模擬資料交付並合併（先前本節記載其為 `blocked` 待 H03，已過時）。
- **重啟條件 (Reopen Trigger)**: 外部消費者面板數據源或跨品牌 POS 會員數據庫正式簽約並接入 raw data platform，具備可驗證之生產 SLA 與特徵規格。
- **裁決理由 (Rationale)**:
  Repo 內僅有 `core.brands` 靜態代碼主檔；`brand_transfer_view.sql` 僅為基於笛卡兒積的 mock 視圖（`transfer_ratio = 0.15`），無真實生產者與消費路徑。為避免注入裝飾性固定常數與偽造假精度，拒絕將合成視圖接進生產評分模型。已建立人類授權移交單提報至 `Human/Ops`、`Architecture Board` 與 `Commercial Strategy Lead`，並依 D16 完成 A 階段契約草案與資料字典準備。

#### 成員：`FORMAT_CONVERSION`（店型轉換）
- **處置狀態**：`BLOCKED_BY_EVIDENCE`（`status: satisfied`；B 階段實作已於 PR #1803 合併，只在 `SIMULATED` 資料上驗證；等待 H04 真實轉型事件、財務定義與具名人類簽核）
- **實作證據 (Evidence)**: `modules/site_economics/domain/simulator.py::SiteEconomicsSimulator.simulate_conversion`（PR #1803，merge `db39f9a8768b4b6126bcbfedcfe79d578bda7c67`，`ODP-FORMAT-CONVERSION-IMPLEMENTATION-001`）：`FormatConversionEvent` 契約、`core.store_format_conversions`（Alembic `0031`）與 `SqlFormatConversionRepository`、`FormatConversionService`，以及 Brownfield 模擬（停業損失、淨資本支出、轉型專用 ramp curve；缺值標為未量化，不補 0）。
- **實作交付文件 (Implementation Evidence Ref)**: [`docs/evidence/human-decisions/ODP-FORMAT-CONVERSION-IMPLEMENTATION-001/README.md`](../evidence/human-decisions/ODP-FORMAT-CONVERSION-IMPLEMENTATION-001/README.md)（模擬資料集 `simulated-conversion-events.json` 與 `SIMULATED_ASSUMPTIONS.md`）
- **2026-12-09 清冊寫回**: 依負責人 2026-12-01 決定以明確標示 `SIMULATED` 的輸入推進，實作已合併，故本成員以程式而言改為 `satisfied`。端到端驗證只跑在模擬資料；真實 H04 轉型事件與財務參數未提供、未做 live PostgreSQL 或 production 驗證、具名人類簽核（Product Owner、ML Risk、Store Operations Lead、Finance／Real Estate Lead、業務驗收）都不存在，因此維持 `BLOCKED_BY_EVIDENCE`，不得標為 `VERIFIED`。
- **Formal Handback Ref**: `docs/evidence/ODP_SITE001_COMPONENT_DISPOSITIONS_2026-09-03.md#3-member-2format-conversion店型轉換業務事件處置`
- **Evidence Request Ref**: `docs/evidence/ODP_SITE001_DATA_READINESS_2026-09-03.md#44-待查證需求單evidence-request`（`ER-SITE001-FORMAT-CONVERSION-001`）
- **Handback Package ID**: `HB-SITE001-FORMAT-CONVERSION-001`
- **2026-09-08 人工決策更新 (Decision D17)**:
  使用者確認選擇「選項 A：實作／補齊真實資料與流程」，不刪除需求、不建立 Waiver。
- **A 階段交付成果 (Stage 31A)**:
  `ODP-FORMAT-CONVERSION-CONTRACT-PREP-001` (PR [#1252](https://github.com/alfloop-dev/odayplus/pull/1252)，Approved HEAD `a64b26c4b11a8cc8d3170eda9dd9e970ff4538d3`，已合併入 `dev`)，交付目錄：[`docs/evidence/human-decisions/ODP-FORMAT-CONVERSION-CONTRACT-PREP-001/`](../evidence/human-decisions/ODP-FORMAT-CONVERSION-CONTRACT-PREP-001/)。
  包含 `event-contract-draft.json`、`field-dictionary.md`、`source-consumer-map.json`、`human-input-request-H04.md` 與 `implementation-handoff.md`。
- **待確認證據 (Evidence Needed / H04 請求)**: 門市營運端之既有店型改裝轉型（Brownfield Conversion）標準作業手冊（Playbook）、停業期營收折損與改裝財務模型參數；之後以真實轉型事件經 `FormatConversionService` 匯入，以核准參數讀回 `simulate_conversion` 結果，並取得上述具名人類簽核。
- **證據／風險負責人 (Evidence & Risk Owner)**: `Retail Operations Lead / Site Economics Lead`
- **下次檢視日期 (Next Review Date)**: `2026-10-01`
- **B 階段實作任務 (Stage 31B)**: `ODP-FORMAT-CONVERSION-IMPLEMENTATION-001`，已於 PR #1803 以模擬資料交付並合併（先前本節記載其為 `blocked` 待 H04，已過時）。
- **重啟條件 (Reopen Trigger)**: 門市營運端正式核准 Brownfield 店型改裝轉型作業規範與改裝成本/停業損失排程，且資料庫完成 `core.store_format_conversions` 轉型履歷表之 schema migration。
- **裁決理由 (Rationale)**:
  PostgreSQL（`000001`）與 SQLite（`000004`）Schema 僅存靜態 `store_format_code`，無改裝轉型歷程表；`TargetFormatRegistry` 僅依坪數推薦新設店型（選型非轉型）；`simulator.py` 僅模擬 Greenfield 新店經濟效益，無 Brownfield 停業損失與設備殘值折抵邏輯。已明確排除房源流轉與證據等級遷移註記等非店型語境假陽性。已建立人類授權移交單提報至 `Human/Ops`、`Architecture Board` 與 `Retail Operations Lead`，並依 D17 完成 A 階段事件契約與來源地圖準備。

---

### 4.3 `ODP-FR-LH-003`：LearningHub 發布模式

#### 成員：`BACKTEST`（回測發布閘）
- **處置狀態**：`VERIFIED`
- **Formal Decision Ref**: `docs/governance/ODP_REQUIREMENT_DISPOSITIONS.md#odp-fr-lh-003-backtest`
- **負責人 (Assigned To)**: `ML Platform Lead`
- **理由 (Rationale)**: `BacktestReceipt` 已作為版本化 release admission gate 接入 LearningHub 發布流程（FULL 與 CANARY），綁定 model version、dataset snapshot、code version (git SHA) 與 DecisionPolicy 閾值。


---

### 4.4 `ODP-FR-INTV-006`：介入處置生命週期

#### 成員：`ADJUST`（調整中途狀態）
- **處置狀態**：`VERIFIED`（`status: satisfied`；stop-plus-recreate 與 durable lineage 已實作；原先待查的營運實務已由具名權責人確認）。本次對帳於 2026-10-15 記錄 `BLOCKED_BY_EVIDENCE → IMPLEMENTATION_READY → VERIFIED`，未回填一個不存在的 2026-10-09 registry 轉移。
- **已取得的營運實務確認**：[issue #1446](https://github.com/alfloop-dev/odayplus/issues/1446)，由蔡尚志（GitHub `ajoe734`，`github:169176954`）以 Operations Lead / Product Lead 身分於 2026-10-09 確認：全部門市、全部介入類型採「停止原介入、另開新介入並記錄兩者關聯」，不採原地直接修改。收據複審日為 2027-10-09。
- **可追溯收據**：`c0c8c8226acaab3cbe8bb76e79f01e5e6694abb3:docs/evidence/human-decisions/HUMAN-ODP-OPEN-REQUIREMENT-DISPOSITIONS-001/requirement-disposition-approval-receipt.json`；SHA-256 `cecb881659ba0f3542a99af63fcce48317cdbabe4756cc9109b6349b2c4e5be0`，與 #1446 內嵌 JSON 相同。該收據自身不更改任何需求狀態；本節與 manifest 是經工程證據對帳的後續變更。
- **實作證據 (Evidence)**:
  - `modules/intervention/application/workflow.py::InterventionWorkflow.adjust_case`
  - `modules/intervention/infrastructure/repositories.py::InMemoryInterventionRepository`
  - `shared/infrastructure/persistence/repositories.py::DurableInterventionRepository`
  - `infra/db/migrations/000004_durable_product_domain.sql`
  - `infra/db/migrations/000025_intervention_adjust_lineage.sql`
  - `infra/db/migrations/versions/0019_intervention_adjust_lineage.py`（實際執行 lineage SQL 的 Alembic revision）
- **驗證證據 (Verification Evidence)**:
  - `tests/integration/test_intervention_workflow.py`（涵蓋 production-entry API、storage CAS、concurrent barrier、SQLite commit failure rollback、pre-upgrade relational backfill、explicit rollback plan consistency）
  - `tests/integration/test_official_real_estate_postgresql.py`（涵蓋 PostgreSQL 雙引擎受控交錯、API 409 STALE_UPDATE_CONFLICT、雙向 lineage 一致性與 audit 斷言）
  - `tests/governance/test_remediation_truth_reconciliation.py`（引用原始收據 bytes/hash，拒絕失去確認來源、倒退為未確認或跳過合法狀態轉移）；當前變更仍須通過 CI，不以歷史執行替代新 commit 的結果。
- **理由 (Rationale)**: `adjust_case` 停止前置介入並建立 replacement，透過原子寫入與 CAS 保留雙向 predecessor_id／replacement_id 及 adjustment_json，保存原參數、理由、actor、policy version 與 rollback plan；與 #1446 確認的實務一致。後端 lineage 與 API 可查得關聯的工程驗證，不宣稱操作者介面或真實業務 UAT 已驗收。
- **原缺口與關閉依據**：2026-10-09 確認出現前，Item 16（「先問實務：現在要調整的介入人是怎麼做的」）及 Remediation Plan 第 247 行（「若是『停掉再開一個』，可能只需要把兩者關聯記下來」）仍缺權責人、日期、適用範圍與可追溯來源。#1446 已逐項提供，實作亦保存兩案關聯；舊 note、Evidence Needed、Evidence Owner、Next Review Date 與 rationale 完整保留於 manifest 歷史，不再當成現況。`VERIFIED` 依 §2 僅表示該成員已實作、符號可解析並受 CI 驗證。
- **為何不是其他狀態**：原 `BLOCKED_BY_EVIDENCE` 索取的營運確認已存在；這是實務確認與實作對帳，並非不實作裁決或需求豁免，因此不採 `DECIDED`，也不新增法定裁決欄位。
- **獨立驗收邊界**：九道 human release authority、`canonical_live_runtime_register_recorded: false`、真實業務 UAT、資料／模型與 staging 准入均各自維持原狀；本成員的工程驗證不構成發布授權。AVM `DEPRECIATION` 亦仍為 `BLOCKED_BY_EVIDENCE`，其 production 技術條件不因這份共用收據而消失。
---

### 4.5 `ODP-FR-SHARED-001`：工作狀態回報

#### 成員：`PARTIAL`（部分成功狀態）
- **處置狀態**：`BLOCKED_BY_EVIDENCE`（`status: absent`；2026-12-01 修訂後 durable `batch-listing-intake` worker 改採單一交易全有或全無原子執行，現行預設 worker registry 無寫入新 `JobStatus.PARTIAL` 之生產者；歷史 `PARTIAL` 收據與資料唯讀保留，仍待部署前排空認可、線上環境證據與 H06 人類治理確認）
- **Formal Handback Ref**: `docs/evidence/ODP_JOB_PARTIAL_DISPOSITION_2026-09-03.md#3-人類授權移交單human-authority-handback-package`
- **Evidence Request Ref**: `docs/evidence/ODP_JOB_PARTIAL_PRODUCER_EVIDENCE_2026-09-03.md`
- **Handback Package ID**: `HB-SHARED001-PARTIAL-001`
- **2026-12-01 修訂與適用路徑 (`ODP-SHARED001-DURABLE-ATOMIC-261201`)**:
  - **Durable 批次 Worker 路徑（All-or-Nothing 原子執行）**：`/api/v1/jobs` → `build_default_registry()` → `apps/worker/oday_worker/handlers.py::handle_batch_listing_intake` → `modules/opsboard/application/network_listings.py::NetworkListingService.record_batch_assisted_entry`，於單一 SQL 交易單元（`engine.transaction()`）內執行。全成功時，所有業務 rows、既有稽核（`intake["auditEvents"]` 及 `durable_audit_events`／transactional WORM delivery）與終態 `SUCCEEDED` 一起 commit；任何項目錯誤、timeout、取消、lease 過期、fence 或 version loss 均觸發 outer transaction rollback，該嘗試的新業務寫入全數回滾，不於 outer transaction 內吞下失敗並 commit。
  - **既有重試、取消與交付語意**：沿用原 `ODayWorker` retry owner（暫態失敗進入 `QUEUED` + `JobDeliveryState.RETRYING` 整批安全重試；永久失敗或重試耗盡進入 `FAILED` + `JobDeliveryState.DEAD_LETTER`）；公開回執不冒稱未落庫列成功（`succeeded_count == 0`、`result_ref == None`）；`POST /api/v1/jobs/{job_id}/retries` 維持原授權、租戶與逐項範圍驗證，不接受未授權項。
  - **同步批次 API 路徑（維持 Per-Item 結果）**：`POST /api/v1/intake-batches`（HTTP 207 `BatchIntakeReceipt`）與 `POST /api/v1/intake-batches/xlsx/commit`（`XlsxCommitReceipt`）維持原逐筆接受／拒絕語意，非 durable queue job。
  - **歷史資料與切換前排空處置**：既有 `PARTIAL` 收據維持可讀回（`GET /api/v1/jobs/{job_id}`、`TenantScopedJobReceiptStore.get_durable_receipt`），已完成業務資料不改寫、不刪除；切換前已開始（帶舊版非 atomic checkpoint）或可能已逐列落地的工作由 `handle_batch_listing_intake` 與 `POST /api/v1/jobs/{job_id}/retries` 拒走舊 writer 並以 `LEGACY_PRE_CUTOVER_BATCH_DRAIN_REQUIRED`／`LEGACY_PARTIAL_DRAIN_REQUIRED` 阻擋重做，並透過既有已授權之租戶範圍介面（`GET /api/v1/jobs/{job_id}`、`TenantScopedJobReceiptStore.get_durable_receipt` 與 `GET /api/v1/audit/events` 之 `batch.legacy_cutover.drain_required` 稽核事件）供排空對帳。**正式部署前仍須人工核可排空證據**。
- **當前實際證據（僅屬機器／自動化測試，非 Production 驗證）**:
  - `tests/reliability/test_durable_partial_batch.py`（SQLite 與 in-memory：全成功原子提交、SQL heartbeat 鎖序交錯不互鎖、混合批次全批回滾與同步 HTTP 207／XLSX 逐項結果對照、timeout／取消／fence／version loss 回滾、整批暫態重試與授權／遮罩、歷史 `PARTIAL` 唯讀與切換前排空阻擋；in-memory 無 SQL 交易時，回滾只移除該嘗試自建之 intake 列，完成稽核與 `SUCCEEDED` 終態在同一 queue commit section 及同一程序內 `InMemoryAuditLog.commit_section` 內寫入（其他執行緒含 API 稽核寫入須等待；租約真實到期或終態未落地時移除未提交完成稽核且不寫入 WORM；已設定 WORM sink 寫入失敗時，沿原 sink 既有精確讀回／恢復區分三態：確認已寫入（local `lookup_audit_event` 吻合或 GCS conditional write 412 精確讀回）維持同一 `event_id`／序列／hash 並於 WORM I/O 後重驗有效租約才提交終態；確認未寫入回滾未提交終態、該 job 收件與未提交完成稽核後交由原 retry 流程重跑；未能判定不冒充成功亦不當成明確未寫，保留同一稽核尾端識別與待提交狀態，重試耗盡寫入如實 `FAILED` 回執經公開授權 `POST /api/v1/jobs/{id}/retries` 與原 worker 恢復，取消工作亦由原取消／queue／worker 邊界對帳而不遺失已寫 WORM 證據），兩個 `ODayWorker` 共用同一 bundle 之跨租戶交錯取消不回滾他租戶已完成資料、不留下被取消工作的成功稽核且稽核鏈完整）
  - `tests/integration/test_assisted_listing_postgresql_runtime.py`（實際隔離 PostgreSQL：跨連線不可見未提交寫入、SQL heartbeat 鎖序交錯、併發取消／fence／version loss 回滾、全成功重啟讀回與混合批次對照）
  - `tests/governance/test_job_partial_disposition.py`、`tests/governance/test_remediation_truth_reconciliation.py`、`delivery_toolchain/governance/check_requirement_members.py`
  - **邊界聲明**：上述皆為可重建合成資料上的離線 SQLite 與隔離 PostgreSQL 自動化測試，**不構成** live production 驗證、production 排空認可、或人類對 `ODP-FR-SHARED-001` 的治理簽核。
- **歷史紀錄（保留）**:
  - **2026-09-08 人工決策 (Decision D19)**：使用者確認選擇「選項 A：實作 partial／receipt／retry」，不刪除需求、不建立 Waiver。
  - **Stage 33A (`ODP-DURABLE-PARTIAL-CONTRACT-PREP-001`)**：PR [#1257](https://github.com/alfloop-dev/odayplus/pull/1257)（Approved HEAD `57019d8d94ab1df9111046061b4be04190dce7bf`），交付目錄 [`docs/evidence/human-decisions/ODP-DURABLE-PARTIAL-CONTRACT-PREP-001/`](../evidence/human-decisions/ODP-DURABLE-PARTIAL-CONTRACT-PREP-001/)。
  - **前置佇列修復 (`ODP-JOB-DELIVERY-STATE-CLEAR-001`)**：PR #1280，修復 `PARTIAL`/`CANCELLED` 終態清除 `delivery_state` 之寫入語意。
  - **歷史實作 PR #1285 (`ODP-DURABLE-PARTIAL-IMPL-001`)**：合併 commit `b19513a1419497dce2ddd5054df5bbe0bd732a69`（merge `91dd050ad`），曾於 `handle_batch_listing_intake` 實作三階段逐項 checkpoint 與 `JobStatus.PARTIAL` 寫入；該逐項寫入器已於 2026-12-01 由 `ODP-SHARED001-DURABLE-ATOMIC-261201` 取代為單一交易原子執行。
  - **歷史對帳 PR #1302 (`ODP-JOB-PARTIAL-PRODUCER-RECONCILIATION-001`)**：merge `84a024c34`，記錄 PR #1285 交付之 repo producer 並維持 `BLOCKED_BY_EVIDENCE`（見 [`docs/evidence/human-decisions/ODP-JOB-PARTIAL-PRODUCER-RECONCILIATION-001/README.md`](../evidence/human-decisions/ODP-JOB-PARTIAL-PRODUCER-RECONCILIATION-001/README.md)）。
- **待確認證據 (Evidence Needed / H06 請求)**: (1) 切換前實際線上 `batch-listing-intake` 佇列之排空認可證據；(2) live production queue／scheduler／worker receipt inventory 與 queue policy 實證；(3) 具名人類治理裁決：確認是否另有業務長任務需寫入 `JobStatus.PARTIAL`（見 `human-input-request-H06.md` 第 1、4 節），或另由具名人類治理角色簽署正式修訂／豁免。
- **證據／風險負責人 (Evidence & Risk Owner)**: `Platform Infrastructure Lead`
- **下次檢視日期 (Next Review Date)**: `2026-10-01`
- **重啟條件 (Reopen Trigger)**: (1) 線上執行期隊列／worker 審計日誌在認可切換後實際出現合法回報 `JobStatus.PARTIAL` 之 durable job；或 (2) Product Lead、Architecture Board 或 Human/Ops 依 `human-input-request-H06.md` 正式核定需採 `PARTIAL` 之 durable 業務任務範圍（或簽署正式人類治理裁決），並完成線上排空與 queue policy 核准。
- **裁決理由 (Rationale)**:
  `JobStatus` 詞彙與 `JobDeliveryState` 交付狀態維持型別分離，歷史 `PARTIAL` 收據維持可讀回且不篡改既有資料。2026-12-01 修訂後，`batch-listing-intake` durable worker 採單一 SQL 交易全有或全無原子執行，不再寫入新的 `JobStatus.PARTIAL`；同步 `POST /api/v1/intake-batches`（HTTP 207）與 `POST /api/v1/intake-batches/xlsx/commit` 保留逐筆部分成功語意但非 durable queue job。依 §3.2 嚴禁 AI 自簽豁免或將自動化測試冒充 production 驗證，因此 `ODP-FR-SHARED-001 / PARTIAL` 在 manifest 誠實回復為 `status: "absent"`，並維持 `BLOCKED_BY_EVIDENCE`（`HB-SHARED001-PARTIAL-001`）。

---

### 4.6 `ODP-FR-LH-005`：模型漂移監控

#### 成員：`PREDICTION_DRIFT`（預測分布漂移）
- **處置狀態**：`BLOCKED_BY_EVIDENCE`（`status: satisfied`；程式已交付，缺 production 實測收據）
- **實作證據 (Evidence)**: `modules/learninghub/application/release.py::LearningHubService.monitor_prediction_drift`
  （PR #1154，merge `0cbc5330f6a076344d2dff32370dedae5b82da4a`，`ODP-LH-PREDICTION-DRIFT-001`）；由
  `modules/learninghub/workers/release_worker.py` 呼叫，執行 `EvidentlyDriftMonitor.run_prediction`。
- **證據負責人 (Evidence Owner)**: `ML Monitoring Lead`
- **下次檢視日期 (Next Review Date)**: `2026-10-17`
- **欠缺證據 (Evidence Needed)**: 對實際 PRODUCTION alias 模型版本、真實 reference／current 預測 snapshot、受治理 DecisionPolicy 執行 `monitor_prediction_drift` 的 production 收據，並自 production repository 讀回 `MonitoringEvaluation`。
- **理由 (Rationale)**: 程式、worker 接線與離線測試已存在，故成員以程式而言 `satisfied`；但從未對真實 production 模型執行（真實 Forecast 模型／歷史交接本身仍缺，見 `ODP-MODEL-ARTIFACT-HISTORY-RECOVERY-001`），因此運行驗收不得升為 `VERIFIED`。
- **歷史 (History)**: 2026-09-03 登錄為 `absent`／`IMPLEMENTATION_READY`（`ML Monitoring Lead`，`Batch 4a (ODP Remediation Plan)`：「Evidently 預測分布漂移監控已完成技術規格設計，排入 Batch 4a 實作」）。2026-10-03 由 `ODP-REMEDIATION-TRUTH-RECONCILIATION-001` 依已合併實作更正，證據見 [`docs/evidence/completion/ODP-REMEDIATION-TRUTH-RECONCILIATION-001/README.md`](../evidence/completion/ODP-REMEDIATION-TRUTH-RECONCILIATION-001/README.md)。

---

### 4.7 `ODP-FR-INT-001`：整合層攝取模式

#### 成員：`BATCH`（批次快照與增量）
- **處置狀態**：`VERIFIED`
- **實作證據 (Evidence)**: `apps/data_platform/source.py::MongoSource`
- **理由 (Rationale)**: 支援 `SNAPSHOT_SOURCE_KINDS` 全量快照分頁讀取及 `_window_query` 水位線時間窗增量讀取，生產路徑已驗證。

#### 成員：`API`（外部 API 介接）
- **處置狀態**：`VERIFIED`
- **實作證據 (Evidence)**: `modules/external_data/connectors/provider_registry.py::PROVIDER_REGISTRY`
- **理由 (Rationale)**: 外部資料提供者註冊表支援商用 POI、地理編碼等多來源 API 介接。

#### 成員：`FILE`（檔案與 Feed 匯入）
- **處置狀態**：`VERIFIED`
- **實作證據 (Evidence)**: `modules/external_data/application/xlsx_import.py::XlsxCommitReceipt`
- **理由 (Rationale)**: 具備治理化 XLSX 試算表解析、預覽驗證與冪等提交，另支援 feed 與 public_dataset。

#### 成員：`EVENT`（事件串流）
- **處置狀態**：`BLOCKED_BY_EVIDENCE`（`status: satisfied`；scoped 程式已交付，缺 lifecycle 欄位與 live 實測）
- **實作證據 (Evidence)**: `apps/data_platform/definitions.py::scoped_cdc_device_log_sensor`（PR #1340，merge `dc0eb370b29e50f2fc916e008bdab3d08e0a3ddc`，`ODP-CDC-SCOPED-ADAPTER-IMPLEMENTATION-001`）。依 H07 第 5 項，`device_log` change stream（`core.machine_status_events` 的來源，即宣告 `integration_mode: event_stream` 的 `machine_status_event` 契約）由 Dagster 常駐 sensor 經 `ScopedCdcAdapter` 消費，依裁決不引入 Broker。
- **負責人 (Assigned To)**: `Platform Infrastructure Lead`
- **證據負責人 (Evidence Owner)**: `Platform Infrastructure Lead / Data Platform Lead`
- **下次檢視日期 (Next Review Date)**: `2026-10-17`
- **仍屬剩餘範圍 (Remaining Scope)**:
  1. sensor 預設 `STOPPED`，從未對 `fongniao_prod` 啟動；
  2. `core.machine_status_events` 沒有記錄生命週期欄位，`device_log` 退場只留稽核墓碑而保留原列——由 `ODP-CDC-MACHINE-EVENT-LIFECYCLE-001` 負責；
  3. 批次水位線路徑仍是 fallback；replica set、oplog 窗與 sub-10s 延遲未實測。
- **理由 (Rationale)**: 「全樹無 Stream Consumer」對程式已不成立，故以程式而言 `satisfied`；但未曾 live 執行且機台事件生命週期仍缺，不得升為 `VERIFIED`。H07 已定案，不再要求重答。
- **歷史 (History)**: 2026-09-03 登錄為 `absent`／`OPEN`（「`machine_status_event` 契約宣告 event_stream，但生產以 `SourceKind.DEVICE_LOG` 批次水位線落地；全樹無事件 Broker／Stream Consumer」）。2026-10-03 更正。

#### 成員：`CDC`（異動資料擷取）
- **處置狀態**：`DECIDED`（具名限期 Waiver；`status: satisfied`；scoped adapter 已交付，live CDC 未驗證）
- **實作證據 (Evidence)**: `apps/data_platform/cdc.py::ScopedCdcAdapter`（PR #1340，merge `dc0eb370b29e50f2fc916e008bdab3d08e0a3ddc`）：僅 `orders` 與 `device_log` 啟用 change stream（`SCOPED_CDC_POLICIES`，其餘 13 集合維持批次）、resume token checkpoint 與 snapshot recovery、adapter 內遮罩、軟刪除與稽核墓碑、GDPR 清除、`cdc_staging_events`／`cdc_checkpoints` 控制表，以 `STOPPED` sensor 接線。
- **Formal Decision Ref**: `docs/evidence/ODP_INT001_CDC_DISPOSITION_2026-09-03.md#int001-cdc-waiver-2026-12-01`
- **權威紀錄 (Decision Record)**: Pantheon canonical task `HUMAN-ODP-OPEN-REQUIREMENT-DISPOSITIONS-001`（已封存 `done`，`superseded_by` `ODP-STRUCTURAL-REMEDIATION-CLOSEOUT-001`），activity event `2026-12-01T06:32:26Z` 第 (5) 項
- **裁決者 (Decider)**: `蔡尚志 (負責人 / Owner)`
- **裁決日期 (Decision Date)**: `2026-12-01`
- **適用範圍 (Scope)**: 僅 `ODP-FR-INT-001::CDC` 的 live CDC 驗證；所有來源皆為日批次期間豁免。已合併程式維持原狀、sensor 維持 `STOPPED`；不涵蓋 `EVENT` 或其他成員，不啟動 sensor、不改憑證／基礎設施／資料，不宣稱 live CDC 已驗證。
- **風險擁有者 (Risk Owner)**: `蔡尚志 (負責人 / Owner)`
- **有效期限 (Expiry)**: `2027-03-01`（2027-03-02 起 checker 拒絕，須回 `OPEN` 重新處置）
- **重啟條件 (Reopen Trigger)**: 任一來源需要日內（sub-daily）新鮮度、取得真實 live CDC 證據，或負責人修訂裁決。
- **重啟實時主張仍需之證據 (Evidence Needed)**: 上游 replica set／oplog 窗讀回（`rs.status()` 或 `db.getReplicationInfo()`）、`odp_cdc_reader` 角色讀回、控制表 DDL 經 install 路徑於真實 PostgreSQL 執行、啟動 scoped sensor 後 `orders`／`device_log` 端到端延遲對 sub-10s 目標之實測。豁免不取代此清單；任何 `VERIFIED` 主張仍須全數具備。
- **理由 (Rationale)**: 負責人 2026-12-01 裁決：來源皆為日批次，在有來源需要日內新鮮度之前 CDC 不適用，故以具期限豁免記錄。scoped adapter 以程式而言仍 `satisfied`，但無 live 收據，不得升為 `VERIFIED`。
- **歷史 (History，保留)**:
  - 2026-09-08 人工決策 D20：使用者確認選擇「選項 A：實作／補齊 CDC 適用性與契約」，不刪除需求、不建立 Waiver。
  - A 階段交付成果 (Stage 34A)：`ODP-CDC-SOURCE-CONTRACT-PREP-001` (PR [#1258](https://github.com/alfloop-dev/odayplus/pull/1258)，Approved HEAD `ec3a218805ff1ccbd176262c3c76d70a62034eac`，已合併入 `dev`)，交付目錄：[`docs/evidence/human-decisions/ODP-CDC-SOURCE-CONTRACT-PREP-001/`](../evidence/human-decisions/ODP-CDC-SOURCE-CONTRACT-PREP-001/)，包含 `source-applicability-matrix.json`、`event-contract-draft.json`、`human-input-request-H07.md` 與 `implementation-handoff.md`。
  - 獨立跟進任務：`ODP-DATA-PLANE-DELETE-PROPAGATION-001`、`ODP-SCHEMA-STORE-OPENING-AUTHORITY-001`、`ODP-DATA-CATALOG-METADATA-ALIGNMENT-001`。
  - 2026-09-03 查證結論：依 `docs/evidence/ODP_INT001_CDC_SOURCE_EVIDENCE_2026-09-03.md` 與 `docs/evidence/ODP_INT001_CDC_DISPOSITION_2026-09-03.md`，全樹 15 個內部集合中僅 `orders` 與 `device_log` 具近即時 CDC 串流價值，外部來源均為快照。
  - 2026-09-13 H07 裁決；Stage 34B `ODP-CDC-SCOPED-ADAPTER-IMPLEMENTATION-001` 於 PR #1340 合併（先前本節記載其為 `blocked` 待 H07，已過時）。
  - 2026-10-03 由 `ODP-REMEDIATION-TRUTH-RECONCILIATION-001` 自 `absent`／`OPEN` 更正。
  - 2026-10-03 至 2026-12-01 之 `BLOCKED_BY_EVIDENCE` 處置（逐字保留）：
    - **處置狀態**：`BLOCKED_BY_EVIDENCE`（`status: satisfied`；scoped adapter 已交付，缺 live 實測）
    - **實作證據 (Evidence)**: `apps/data_platform/cdc.py::ScopedCdcAdapter`（PR #1340，merge `dc0eb370b29e50f2fc916e008bdab3d08e0a3ddc`）：僅 `orders` 與 `device_log` 啟用 change stream（`SCOPED_CDC_POLICIES`，其餘 13 集合維持批次）、resume token checkpoint 與 snapshot recovery、adapter 內遮罩、軟刪除與稽核墓碑、GDPR 清除、`cdc_staging_events`／`cdc_checkpoints` 控制表，以 `STOPPED` sensor 接線。
    - **負責人 (Assigned To)**: `Data Platform Lead`
    - **證據負責人 (Evidence Owner)**: `Data Platform Lead`
    - **下次檢視日期 (Next Review Date)**: `2026-10-17`
    - **欠缺證據 (Evidence Needed)**: 上游 replica set／oplog 窗讀回（`rs.status()` 或 `db.getReplicationInfo()`）、`odp_cdc_reader` 角色讀回、控制表 DDL 經 install 路徑於真實 PostgreSQL 執行、啟動 scoped sensor 後 `orders`／`device_log` 端到端延遲對 sub-10s 目標之實測。
    - **正式移交文件 (Formal Handback Ref)**: `docs/evidence/ODP_INT001_CDC_DISPOSITION_2026-09-03.md`
    - **理由 (Rationale)**: scoped adapter 不等於全面 CDC live 驗證；模組本身聲明不證明任何 live 叢集事實。H07（2026-09-13）已定案，不再要求重答。
  - 2026-12-01 負責人蔡尚志具名限期豁免：`BLOCKED_BY_EVIDENCE` → `DECIDED`，由 `ODP-INT001-CDC-WAIVER-261201` 寫回本清冊；見 `docs/evidence/ODP_INT001_CDC_DISPOSITION_2026-09-03.md` §7。

### 4.8 `ODP-FR-FCT-004`：ForecastOps 預測特徵與根因契約

#### 成員：`ROOT_CAUSE_CANDIDATE`（根因候選）
- **處置狀態**：`IMPLEMENTATION_READY`（`status: absent`；前一狀態 `DECIDED`）。2026-12-21 負責人核准 W15 Stage C，符合下方 2026-12-09 裁決的重啟條件。
- **更新紀錄**: `docs/plans/ODP_OPEN_DECISIONS_2026-09-03.md#fct004-root-cause-stage-c-2026-12-21`
- **指派 (Assigned To)**: `ForecastOps / 營運分析`（`ODP-FORECAST-ROOT-CAUSE-STAGE-C-261221`，W15）；**目標階段**：ODay Plus 12/20 Backlog Track C。
- **工程處置 (Stage C)**: 單一版本化規則 `forecast-root-cause-traceable-evidence`／`stage-c-v1` 在讀取時判定十一類原因（`supported`／`contradicted`／`unknown`），只用已記錄、同租戶、預測起點以前的 Forecast facts、W28 四維告警與原始事件、門市開幕日及介入執行紀錄。Store Ops 事件證據路由以既有 `ScopedDiagnosticEvidenceReader` 判定，畫面顯示每類的來源 id／版本／時間、計算、理由與限制。不保存判定，不另建根因 repository 或影子評估器，也不宣稱因果效果或準確度。Seasonality 與 Competitor 沒有已准入的來源，維持 `unknown`。
- **仍保留**: `WorkOrder.root_cause`、`maintenance_work_order_event.root_cause`、`core.work_orders.root_cause` 與 `RootCauseEvidenceCardContract.causeCandidate`（含 `evidenceStrength`、`dataConfidence`）維持 `RESERVED (unproduced)`。
- **驗收條件**: 每類原因至少有支持、反例與缺資料情境；模擬停機與促銷可追到具體事件與時間；缺資料維持 `unknown`，同版本重跑可重現；過期、未來與外租戶訊號不成為證據；UI 顯示依據與限制。成員待獨立審查與合併驗證後才可改為 `satisfied`。

以下為 2026-12-09 裁決原文（保留於機器清單 history）：

- **2026-12-09 處置狀態**：`DECIDED`（正式 Requirement Amendment；`status: absent`；`root_cause` 維持 `RESERVED (unproduced)`，不接假生產者）
- **Formal Decision Ref**: `docs/plans/ODP_OPEN_DECISIONS_2026-09-03.md#fct004-root-cause-amendment-2026-12-09`
- **權威紀錄 (Decision Record)**: Pantheon canonical task `ODP-STRUCTURAL-REMEDIATION-CLOSEOUT-001`，activity note `2026-12-09T12:25:46Z` 第 (1) 項（coordinator 記錄的負責人裁決）；由 `ODP-STRUCTURAL-REGISTRY-WRITEBACK-261209` 寫回本清冊。
- **裁決者 (Decider)**: `蔡尚志 (負責人 / Owner)`
- **裁決日期 (Decision Date)**: `2026-12-09`
- **適用範圍 (Scope)**: 僅 `ODP-FR-FCT-004::ROOT_CAUSE_CANDIDATE`：本成員修訂為保留、無生產者的欄位。既有 `RESERVED (unproduced)` 契約維持原狀，只承載人工／現場維修註記；不接任何自動化或 Heuristic 生產者。不涵蓋 `TRAJECTORY_CLASS`、`TURNING_POINT_PROBABILITY`、`ANOMALY_EVIDENCE`，不宣稱根因推導已存在。
- **風險擁有者 (Risk Owner)**: `蔡尚志 (負責人 / Owner)`
- **有效期限 (Expiry)**: `2027-12-09`（2027-12-10 起 checker 拒絕，須回 `OPEN` 重新處置）
- **重啟條件 (Reopen Trigger)**: 真實根因候選能力經核准，且具名推導方法、輸入資料與驗收證據（保留契約記載的落點為 `ForecastOps / Platform Ops`、`Wave 5+`），或負責人修訂裁決。
- **寫回揭露 (Writeback Disclosure)**: 負責人裁決紀錄載明的是結果（保留欄位、正式 amendment、不接假生產者）與日期；範圍、風險擁有者、有效期限與重啟條件未在紀錄中載明，由本寫回依最窄解讀填入以供 checker 稽核，送審時請負責人確認。
- **工程處置 (Engineering Disposition)**:
  全樹追溯證實目前代碼庫中沒有自動化根因推導生產者。保留相容的
  `WorkOrder.root_cause`、`maintenance_work_order_event.root_cause`、`core.work_orders.root_cause` 與 `RootCauseEvidenceCardContract.causeCandidate`，並在各契約明確標示為 `RESERVED (unproduced)`；不得製造裝飾性 Heuristic 假生產者。
- **理由 (Rationale)**: 根因推導是一整個功能，不是一個欄位。接上 Heuristic 生產者會讓 schema 宣稱系統沒有的能力；維持保留欄位並登錄正式 amendment，才能讓缺口明確可見。
- **歷史 (History，保留)**:
  - 2026-09-03 `ODP-FCT-ROOT-CAUSE-CONTRACT-001` 登錄為 `absent`／`IMPLEMENTATION_READY`（`ForecastOps / Platform Ops`，`Wave 5+`）。當時 `ODP_OPEN_DECISIONS_2026-09-03.md` §8 仍為 `OPEN`；該紀錄是工程實作準備，不是代替人類治理角色建立 Waiver 或 Requirement Amendment。
  - 2026-12-09 同一次負責人檢視先將本成員重新開啟（`OPEN`），隨即裁定 `DECIDED`；中間沒有另外的 `OPEN` 期間。狀態機不允許 `IMPLEMENTATION_READY` 直接轉 `DECIDED`，故 history 記錄這一步。
  - 2026-12-21 負責人核准 W15 Stage C 範圍與接線，符合重啟條件；`DECIDED` → `IMPLEMENTATION_READY`（狀態機允許），2026-12-09 裁決欄位移入 history。
- **回歸測試**: `tests/contract/test_root_cause_contract_disposition.py`、`tests/governance/test_remediation_truth_reconciliation.py`。

---

### 4.9 `ODP-FR-AVM-001`：AVM 估值組成

#### 成員：`DEPRECIATION`（資產折舊）
- **處置狀態**：`BLOCKED_BY_EVIDENCE`（`status: satisfied`；程式已交付，Finance 已附條件核准，待 runtime 綁定與正式執行讀回）
- **實作證據 (Evidence)**: `modules/avm/domain/valuation.py::calculate_depreciation`，於 `modules/avm/application/production.py::AVMProductionExecutor` 套用（PR #1295，merge `898c192d59b0e39d51844b8596d952104771b6d8`，`ODP-AVM-DEPRECIATION-INTEGRATION-001`）。`modules/avm/tests/test_avm_depreciation_contract.py` 的八條 `xfail(strict=True)` 標記已因實作通過而移除。
- **契約文件 (Contract Ref)**: [`docs/design/ODP_AVM_DEPRECIATION_CONTRACT_2026-09-03.md`](../design/ODP_AVM_DEPRECIATION_CONTRACT_2026-09-03.md)
- **處置證據 (Evidence Ref)**: [`docs/evidence/ODP_AVM001_DEPRECIATION_DISPOSITION_2026-09-04.md`](../evidence/ODP_AVM001_DEPRECIATION_DISPOSITION_2026-09-04.md)（2026-09-04 契約處置，歷史）；2026-10-03 更正見 [`docs/evidence/completion/ODP-REMEDIATION-TRUTH-RECONCILIATION-001/README.md`](../evidence/completion/ODP-REMEDIATION-TRUTH-RECONCILIATION-001/README.md)。
- **已取得的人類核准**：[負責人本人發布的 #1446](https://github.com/alfloop-dev/odayplus/issues/1446) 保存 `HUMAN-ODP-OPEN-REQUIREMENT-DISPOSITIONS-001/adjust-and-avm-finance-20261009`。2026-10-09 由蔡尚志（GitHub `ajoe734`，id `169176954`）以 Finance Owner、Product Owner、ML Risk Owner 身分附條件核准 AVM production 估值 cutover；複審日為 2027-10-09。R-4 門檻已記錄：asset lens 相對 v0 變動超過 15% 且無資料面解釋者占 cohort 超過 5%；任一張 `depreciation_applied=true` 卡的 evidence 鍵位不全；P10–P90 coverage 較 v0 下降超過 5 個百分點。回滾採 R-1 v0 pin，並記錄 decider、時間、理由與預計期限。該核准明文保留技術閘，且不改本條需求狀態、registry 或任何 gate。
- **證據負責人 (Evidence Owner)**: `Finance Analytics Lead / AVM Domain Lead`
- **下次檢視日期 (Next Review Date)**: `2026-10-17`
- **欠缺證據 (Evidence Needed)**: 將既有 Finance 核准正確綁定為 active depreciation policy 的 `DepreciationCutoverEvidence`（包含核准人／時間、`thresholds_reference`、既定 R-4 門檻與 policy version），模型 registry／promotion／rollback target 讀回及 production 准入，並取得 production AVM 以 `depreciation_applied=true` 執行後的讀回。核准人姓名及財務門檻已有來源；本紀錄未證實 runtime 綁定或正式執行已完成。
- **為何不是其他狀態**:
  - 不是 `VERIFIED`：production v1 啟用路徑仍要求 policy-bound Finance cutover evidence；既有人類附條件核准不取代 runtime 綁定、模型准入或正式執行讀回。
  - 不是 `absent`／`IMPLEMENTATION_READY`：實作已合併，契約規格已通過，欠的不再是工。
  - 保留 `BLOCKED_BY_EVIDENCE`：本條追蹤尚未證實的 production 啟用證據；人類核准由 #1446 獨立保存，不自動轉成本條的 runtime 驗收結果。
- **仍屬人類治理、本次不代簽**:
  1. 契約 R-4 的三個回滾門檻已有財務 owner 的附條件核准；部署／執行仍須將既定內容綁定至 active policy，**綁定未完成不得 cutover**。門檻或折舊參數變更需重新核准；
  2. `ODP-FR-AVM-001` 的來源 bytes 已定位於 `oday_plus_batch_02_sa_documents.zip` 內 `ODP-SA-06_FUNCTIONAL_REQUIREMENTS_SPECIFICATION.md` 第 104 行（version `0.1.0`，sha256 `43dad7bf171a5e80511a01fd289bf2132c060e08c27799dcd8f91f86fb2073ec`），但該文件為 `draft-for-review`，authority 批准仍為 `BLOCKED_BY_EVIDENCE`，見 [`ODP_SPEC_SOURCE_PROVENANCE_2026-09-03.md`](../evidence/ODP_SPEC_SOURCE_PROVENANCE_2026-09-03.md)。
- **歷史 (History)**: 2026-09-04 登錄為 `absent`／`IMPLEMENTATION_READY`（`AVM Domain Lead / Finance Analytics Lead`，`Batch 1 (ODP Remediation Plan) — AVM 估值`；驗收標準為上述八條 strict xfail 規格）。當時判定 AVM 折舊與 `site_economics` 稅盾折舊不是同一概念，採 AVM-specific model，此判定不變。
- **回歸測試**: `tests/governance/test_avm001_disposition.py`、`tests/governance/test_remediation_truth_reconciliation.py`（含負向測試：改回 `absent`、冒充 `VERIFIED`、AI 簽署的 `DECIDED`、移除 `disposition` 區塊均須被拒絕）。

---

## 5. 自動化檢驗與 CI 整合

所有登錄於 `delivery_toolchain/governance/set_valued_requirements.json` 的需求成員均由 `delivery_toolchain/governance/check_requirement_members.py` 於 CI 流程中機械式驗證：

```bash
uv run python delivery_toolchain/governance/check_requirement_members.py
```

測試驗證命令：
```bash
uv run pytest delivery_toolchain/governance/test_check_requirement_members.py
```
