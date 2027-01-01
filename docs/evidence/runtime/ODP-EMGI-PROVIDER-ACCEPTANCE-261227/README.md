# W08 / W32 消費端離線補件

Task: `ODP-EMGI-PROVIDER-ACCEPTANCE-261227` · Owner：Antigravity（初版實作由 bounded helper Pi 執行；本輪依獨立審查意見補件並合入 `origin/dev` 由 Antigravity 執行）· 獨立審查：Claude（待覆審）。

## 結論與證據界線

- 本次只交付**消費端離線工程驗證**；`sources_enabled=false`、`live_acceptance_passed=false`。
- 沒有開通來源、讀取真實憑證、查詢真實地圖／供應商、收費、部署或業務 UAT，也不關閉原議題。
- DPF #95 是來源就緒盤點，不是可匯入 ODay 的實際 publication/trace bundle。沒有同一個真實 snapshot 的兩端執行收據；**不可宣告已完成跨主機驗收**。
- Supervisor 於 `2026-12-26T22:11:36Z` 的 canonical 卡片紀錄（`event_id: 22a9b64ff9ef4d9ca8fb1bec16af2d27`，Codex）另有一筆 DPF `#95`（`bfe3736fdcc0a9e5ad31d6262d9f56e01f9342a7`）對 ODay `#2185`（`6141dc09a9b758f7840e0c635aa567a7a59ed7d6`）的同 snapshot 離線跨庫讀回佐證（32 組，詳見下方「離線驗收對照」），屬**合成資料、同機、離線、非 LIVE**；不代表真實跨主機或三類來源已通過。
- 新回歸串起同一個**合成** snapshot 的發布帳本、缺件就緒狀態、撤回及重啟讀回。它不是 DPF 實際資料，也不是同一真實來源從 Collector 到畫面的端到端證明。
- 不修改 runtime、來源決定、部署候選 #2180、既有 PR、治理設定或驗收看板；只改測試及此 evidence 目錄。

## 版本與原始收據

| 端點 | 已合併版本 | 覆核 head |
| --- | --- | --- |
| ODay Plus #2185 | `6141dc09a9b758f7840e0c635aa567a7a59ed7d6` | `48970a84236aba990485ee463dc2079ae5fa9500` |
| DPF #95 | `bfe3736fdcc0a9e5ad31d6262d9f56e01f9342a7` | `2b4eee1882495fd68c5b0355afbe05c1cb4e8df2` |

`upstream-readback.json` 記錄釘選 DPF merge 的單檔讀回命令、原始 bytes 的 SHA-256、大小、16 個來源、3 類來源、7 個跨主機條件及 8 個准入項。它是原有收據的摘錄，不是第二個 registry／看板。原檔：

`alfloop-dev/oday-data-platform@bfe3736fdcc0a9e5ad31d6262d9f56e01f9342a7:docs/evidence/runtime/DPF-EMGI-CROSS-HOST-READINESS-261227/cross-host-readiness-audit.json`

SHA-256：`628654d5656fd97e5baa11dcf87aed0c51024c884b7abd07367c2f938a43952b`。
原 audit 的 `base_sha=7cfa9ce2d4e38ec9f69651d0da92185ce8526da4` 是 producer 評估基準，**不是** #95 merge SHA。不得混用。

#1418 issue 本文 JSON code block（含結尾換行）的 SHA-256 重新讀回為
`2119dc6f74335d3a1884e0a0dfda6db61171df0542c46371c1719c26204d83c7`，與 DPF 引用相同。
既有 `ALLOW_WITH_OBLIGATIONS` 決定沿用，不重問已核准的相同來源／用途；本文 hash 相同不代表已查清撤銷留言或已滿足義務，正向准入仍由既有 authority 重驗。

## 實際接線及停用語義

已沿 `origin/dev` 的入口／呼叫者／owner 核對：

1. `apps/api/oday_api/main.py` 在未注入 facade／repository 時，從 `PublishedProductStoreTransport.from_environment()` 接 `MarketDataFacade` → `DataPlatformClient`；production 無 binding 時保留明確 unavailable，不建立空資料冒充成功。`ODAY_MARKET_DATA_DOCUMENTS_PATH` 的既有顯式檔案注入是另一種 composition，不能拿它證明 published ledger 已掛載。
2. `PublishedProductStoreTransport` 每讀重新載入帳本及驗證 bytes，僅服務 active 版本，租戶／period／hash 檢查留在原 owner。`MarketDataFacade` 保留當前使用者授權及 envelope tenant 檢查；`MarketIntelligenceService.compare_candidates` 將未發布候選列為 unavailable，而不是補零或跨期替代。
3. Operator 既有 `approved_geocode_provider` → persistence factory → `NativeIntakeGeoOwner.admitted_provider` → 原 `PrimaryGeocodeProvider`；`search_geocode` 在鎖外呼叫 adapter，再由 `NetworkListingService` 保存已發給該 tenant/address 的結果。`adopt_geocode` 從該保存結果讀信心、精度及行政區，不能信任瀏覽器改寫的信心值。沒有另建 matcher、來源 registry 或保存流程。
4. Intake 的 canonical case、identity execution、migration／cutover 均未更動；責任仍沿 migration runbook 現行責任表。

**重要：撤權不等於已發布產品立即消失。** DPF merge 的 `docs/runbooks/emgi-collector-handoff.md` 與 `tests/collector/test_publication.py::test_existing_product_readback_covers_job_snapshot_retention_version_and_withdraw_states` 明定：

| 狀態 | DPF 新發布／read／trace | ODay 直接讀已發布帳本 |
| --- | --- | --- |
| active publication | 依當前 authority 決定 | 讀 active 版本，仍須產品授權 |
| source off／approval revoked，尚未 withdraw | 拒絕（如 `sources_off`、`approval_revoked`） | **仍能讀舊 active 版本**，不表示來源仍獲准或可新增抓取 |
| `withdraw(job_id, suspended/retracted)` | unavailable | 下一次讀即 not found；compare 為 unavailable；保留原 bytes，不復活舊版 |

這是兩階段契約，不是已證實的消費端撤權漏洞。若業務要求撤權即不可讀，由 DPF Publication／Platform owner 經既有 `withdraw` 接回，不在 ODay 加靜默 fallback 或第二套來源判斷。實機撤權到 withdraw 的傳播／時效及其他衍生產品撤回仍待原 owner 驗證。

## 離線驗收對照（不是 LIVE 收據）

下列測試名稱均在 task brief 指定 selection 內；完整結果見 `verification-receipt.json`、`pytest.log`。

| 路徑／情境 | 既有測試或本次必要串接 | 證據性質／限制 |
| --- | --- | --- |
| 同發布版本／snapshot/hash，重啟讀回 | `test_published_store_reads_back_same_release_after_restart` | 本機合成帳本與 bytes；非另一主機 |
| 同 snapshot 缺來源 → 就緒缺件 → withdraw → unavailable | **新增** `test_same_snapshot_gap_readiness_becomes_unavailable_after_withdraw`（suspended / retracted） | 同一常駐 facade/service 與新 instance 都驗證；文件 metadata snapshot 與帳本相同、source support 保留、缺 rent 不排名、撤回不刪 bytes；非 producer publish/trace |
| 帳本撤回、其他 tenant、錯 period、hash 損壞、store 不可達 | `test_published_store_rejects_withdrawn_or_expired_versions`、`test_published_store_rejects_wrong_tenant`、`test_published_store_does_not_answer_another_period`、`test_published_store_rejects_corrupted_bytes`、`test_published_store_unreachable_is_a_transport_failure` | 沿原 transport/client/facade；沒有真實掛載或網路 |
| 已發布 domain unavailable 不能冒充低價排名 | `test_round16_withheld_rent_is_never_ranked_even_if_marked_available` | 合成 domain gap；不是實際租金／刊登樣本 |
| provider fixture 不可當產品座標，撤權／timeout／auth 拒絕 | `test_approved_geocode_provider_refuses_without_live_source`、`test_live_mount_records_failed_and_refused_searches` | 原 Operator HTTP composition + mock client；測試名稱 live mount 不等於部署 LIVE |
| 低信心映射及人工覆核、拒絕 browser spoof、重啟後保存 | `test_low_confidence_live_geocoder_response_preserves_admin_match_and_precision`、`test_live_mount_low_confidence_adapter_enforces_server_quality_and_review_after_restart` | 合成 provider 回應；無現場勘驗或真人簽核 |
| #1418 新增／變更地址計費限制 | `test_search_billing_guard_compares_canonical_saved_address`、`test_search_route_ignores_caller_change_kind_and_previous_address` | 依 tenant 已保存地址判斷；mock call count 證明沒有額外呼叫，不是實際帳單／配額證據 |

只增加既有 store → facade → readiness 的跨層、同 instance 撤回測試；不重寫已有 geocode／HTTP／billing 測項。不從單元通過推論實際地圖、真實資料正確或完整 Market Intelligence HTTP/E2E 通過。

### Supervisor `22:11:36Z` 跨庫離線讀回補證（合成、同機、非 LIVE）

依據本卡 `ai-status.json` `note_history` 紀錄（`2026-12-26T22:11:36Z`、`event_id: 22a9b64ff9ef4d9ca8fb1bec16af2d27`、Codex）：

- **兩端版本**：DPF `#95` merge `bfe3736fdcc0a9e5ad31d6262d9f56e01f9342a7`（`tests/collector/test_publication.py` 的 `PublicationHarness`，經 `intake → publish → trace`）對 ODay `#2185` merge `6141dc09a9b758f7840e0c635aa567a7a59ed7d6`（`PublishedProductStoreTransport → DataPlatformClient → MarketDataFacade.get_site_market_context`）。
- **執行方式**：兩個獨立 Python 解譯器在同一主機載入，使用同一筆**合成** TDX 停車資料；每次把 DPF 實際產出的 `published_products` 原樣搬入另一暫存路徑，再由新 ODay 程序讀回。
- **覆蓋與結果**：4 種停用方式 × `suspended`/`retracted` × 4 階段 = **32 組讀回**（同期另一合成租戶 32 次皆空）。
  - 發布後：8/8 snapshot、版本與文件 SHA 相同。
  - 停用後、`withdraw` 前：8/8 DPF 已拒，ODay 仍可讀，符合 `emgi-collector-handoff.md` 的兩階段契約。
  - `withdraw`（首次改 3 版，再呼叫改 0 版）撤下後及重開來源後：16/16 ODay 皆查無資料，保留文件位元組，v2 撤回不復活 v1。
- **紀錄的重現命令**：`python3 -B /home/lupin/.codex-bjoe/Documents/Codex/2026-12-27/new-chat/verification/publication-bridge.py "$HOME/oday-data-platform" "$HOME/odayplus"`。
- **證據界線**：**合成資料（僅 TDX 停車）、同機、離線、非 LIVE**；重現腳本位於 repo 外主機路徑（非本 repo CI 測試）；不可取代異機跨主機部署、真實外部採集／三類來源實測或 UI/UAT 驗收。

## #132–136 與 #1418：替代、可複驗及實際缺件

2026-12-26 以 GitHub issue 單張讀回，六張皆 OPEN。本卡不修改／關閉它們，也不取代 Product Validation 與 Release authority 的核准。

**原 `#132` 外部證據 handback 工具已退役（經 `origin/dev` 查證）**：

- `docs/evidence/EXTERNAL_PROOF_HANDBACK_TEMPLATE.json`、`docs/evidence/EXTERNAL_PROOF_HANDBACK_STATUS_BOARD.json`、`docs/evidence/EXTERNAL_PROOF_FLEET_PICKUP_BOARD.md`（以及 `EXTERNAL_PROOF_HANDBACK_EXAMPLE.json`、`PRODUCT_EXTERNAL_PROOF_CLOSEOUT_QUEUE.json`）已於 `2026-08-25` 由 `b11618d3d4`（`ODP-DEPLOY-DEAD-CODE-REMOVAL-001`）刪除。
- `scripts/e2e/` 下的 skeleton 與 external-proof readiness 檢查腳本已於 `175f91f960`（`refactor: isolate end-to-end release gates`）移走，目前 `origin/dev` 的 `scripts/e2e/` 與 `delivery_toolchain/e2e/` 皆無該組工具。
- **不要重建外部證據看板或 handback 模板系統。**

**現行可執行的交件方式（取代已退役 handback 工具）**：

- 由負責角色將遮蔽後收據（`#132` 僅含 secret 名稱、owner、輪替週期與 startup validation 遮蔽輸出，嚴禁含值；`#133`–`#136` 綁定實際核准部署的 `release_sha`、命令與輸出 SHA-256 digest、時間戳記及 owner 簽核）放入 `docs/evidence/runtime/<TASK-ID>/`。
- 經現行 per-task 分支／PR 流程（`delivery_toolchain/git/task_start.sh` → `worker_commit.py` → `task_finalize.sh`）送審與合併。
- 將已合併 PR 與 `docs/evidence/runtime/<TASK-ID>/` 證據路徑回貼至對應 GitHub issue（`#132`–`#136`）並更新 canonical 看板（`ai-status.json`，經 `scripts/ai-status.sh`），由 **Product Validation** 與 **Release authority** 覆核。

| 原議題 | 已替代／可離線複驗 | 尚缺的實際證據 | 可執行接回點與責任角色 |
| --- | --- | --- | --- |
| #132 `ODP-EXT-PROD-001` production credentials | DPF 資料產品 facade 不再需要 ODay raw-fetch 憑證；原生 geocode 仍有自己的准入邊界。missing／revoked／expired fail-closed 可用既有測試複驗。**不代表整張被替代。** | 環境特定 secret 名稱清單（不含值）、owner／rotation、startup validation 的遮蔽收據；DPF 每 run credential projection／egress／預算仍缺。 | 原 `#132` handback 模板／看板已退役；改採上方現行交件方式（`docs/evidence/runtime/<TASK-ID>/` PR + 回貼 `#132` + `ai-status.json`）。Platform/Ops + Security 提供遮蔽憑證與 startup 收據；DPF `external/policy/activation.py` / `ADM-CREDS-01` 接 producer；ODay `NativeIntakeGeoOwner.admitted_provider` 與 `apps/api/oday_api/main.py` composition 接 geocoder；staging release-SHA 驗證沿 `.github/workflows/deploy-dev.yml` + `delivery_toolchain/e2e/check_remote_staging_proof.py`（`GET /platform/version`）。Product Validation 覆核；本卡不取得憑證。 |
| #133 `ODP-EXT-PROD-002` listing/license | #1418 已核准 LISTINGS（含無供應合約風險），不再請使用者為相同用途補簽供應合約。#2025/#2031/#2185 的產品讀取接線取代 ODay 自行抓 raw 的那部分；授權／lineage 軟體回歸可複驗。 | producer audit：LISTINGS `normalizer_unwired`；591 尚未准入、商用店面 channel／分頁與異動規則仍缺。無真實 raw/canonical snapshot、freshness SLA、出口限制／watermark 收據。既有授權不是現成資料。 | Data Partnerships／Legal／Source Owner 沿 #133、`ADM-SOURCES-GAP-01` 確認具體 channel 與原條件落實；DPF normalizer／Publication owner 沿 `external/collector/intake/normalize.py`，Platform owner 交原始 bundle 後 ODay facade owner 讀回，並以現行交件方式回貼 `#133`。勿另建 scraper／registry。 |
| #134 `ODP-EXT-PROD-003` geocoder | #2185 adapter HTTP mount、provider observed time／request ID、低信心持久保存及 auth/timeout/rate-limit 既有回歸可複驗。 | 真實 production geocoder 的遮蔽 request/response ID、觀測時間及 confidence mapping、低信心實例；實際供應商與 TGOS 核准來源對應／條款及配額未由合成 `geocode.primary_api` label 證實。 | Platform/Ops 在核准環境蒐集遮蔽收據，使用現有 Operator search/adopt 與 adapter，依現行交件方式回貼 `#134`；Product Validation 對照原 issue 要求。不得用本次合成座標代替。 |
| #135 `ODP-MAP-STAGE-001` tile endpoint | 本卡沒有 tiles renderer／browser 變更，也**沒有執行** map tests。舊本機 MapLibre/deck proof 僅是工程證據。 | **缺建置／部署端環境變數注入**（`.github/` 含 `deploy-dev.yml`、`infra/` 含 `infra/docker/web.Dockerfile`、`delivery_toolchain/` 皆查無 `NEXT_PUBLIC_ODP_MAP_TILE_URL`、`NEXT_PUBLIC_ODP_GEOCODER_URL`、`NEXT_PUBLIC_ODP_MAP_ATTRIBUTION`、`NEXT_PUBLIC_ODP_MAP_TERMS_URL` 注入）與**缺可執行的 staging 地圖 smoke**；另缺 staging tile URL、可見 attribution/terms、遠端 tile outage 下 list/ranking/detail 可用的 smoke、與實際部署 `release_sha` 綁定。 | **既有引用已失效**：原 `tests/e2e/e2e-map-live-boundary.spec.ts` 已於 `2026-07-26` 由 `ded04ac495` 刪除；`docs/evidence/REMOTE_STAGING_PROOF_RUNBOOK.md` 全文僅涵蓋 `ODP-PV-STAGE-001/002`（`deploy-dev.yml` + `check_remote_staging_proof.py` + `GET /platform/version`），無 tile／map geocoder 步驟；舊紀錄 `ODP-P10-DEV-LANDING-FIX-001` 指名的 `tests/e2e/operator-network-listings.spec.ts` 仍在但查無 `tile`／`geocoder`／`attribution`／`terms` 檢查，不可直接換名。現行前端入口：`apps/web/features/operator/network/HeatZoneMap.tsx` → `readMapBoundaryConfig`（production mode 僅讀上述 4 個 env var）。交 Supervisor 接既有 owner 或開單一修正：(1) **Platform/Ops + Deploy owner** 在 `infra/docker/web.Dockerfile` 與 `.github/workflows/deploy-dev.yml` 補建置期變數注入（由 staging 環境設定提供，不硬寫秘密／端點）並於獲准部署後蒐集綁定 `release_sha` 的遮蔽收據；(2) **Web/Map E2E owner（Frontend/QA）** 在既有 harness（`tests/e2e/live/business-ui.live.ts` / `tests/e2e/live/playwright.live.config.ts` 或 `tests/e2e/operator-network-listings.spec.ts`）補可執行的 staging 地圖 smoke（含 live tiles、可見 attribution/terms、tile outage fallback），並視需要更新 `docs/evidence/REMOTE_STAGING_PROOF_RUNBOOK.md` / `delivery_toolchain/e2e/check_remote_staging_proof.py`；(3) **Product Validation** 依現行交件方式覆核回貼至 `#135`。本卡不自行補 browser 測試或改部署。 |
| #136 `ODP-MAP-STAGE-002` staging geocoder | Network backend unavailable／低信心與 restart 流程可複驗；**不能替代**瀏覽器遠端 map geocoder smoke。 | 與 `#135` 相同，**缺建置／部署端 `NEXT_PUBLIC_ODP_GEOCODER_URL` 等 4 個變數注入**與**缺可執行的 staging 地圖／map geocoder smoke**；另缺 staging geocoder URL、outage fallback、可見 attribution/terms，以及實際部署 `release_sha` 的 browser 證據。 | 同 `#135`，原 `tests/e2e/e2e-map-live-boundary.spec.ts` 已由 `ded04ac495` 刪除且 `REMOTE_STAGING_PROOF_RUNBOOK.md` 無 map geocoder 步驟。現行前端入口：`apps/web/features/operator/network/HeatZoneMap.tsx` → `readMapBoundaryConfig` 與 `apps/web/features/operator/network/geocoder/geocoderClient.ts` → `resolveGeocoderUrl`（未設定、`mock://` 或已退役 `provider-gateway` 時 fail-closed）。交 Supervisor 接既有 owner 或開單一修正，由 **Platform/Ops + Deploy owner** 注入變數並部署、**Web/Map E2E owner（Frontend/QA）** 在既有 E2E harness 補可執行的 map geocoder smoke（含 outage fallback 與 attribution/terms）並更新 runbook/checker、**Product Validation** 依現行交件方式覆核回貼至 `#136`。本卡不執行外連或改部署。 |
| #1418 `HUMAN-OSS-LEGAL-APPROVAL-001` | 本文收據 hash 與 producer 一致；16 來源同一 `ALLOW_WITH_OBLIGATIONS` 決定沿用，review `2027-10-06`、expiry `2028-10-06`。TGOS 僅新增／變更地址；GOOGLE_PLACES 禁 raw/cache、限逐點且須帳單預算；FOURSQUARE 僅開放資料集，不含付費 API。 | DPF 16/16 仍 `BLOCKED_OBLIGATIONS`；出處／NOTICE、share-alike、欄位分類遮蔽、配額、短效憑證／egress、host/storage/registry、實際資料及 UAT 尚未證實。不以 audit 的 `PENDING_AUTHORIZATION` 字樣重問已給的同範圍來源同意。 | 原 Source Owners／Legal／Data Governance + DPF activation owner 沿 `ADM-OBLIGATIONS-01` 落實條件；Platform owners 沿其餘 ADM 項補具體准入證據；變更來源／條款／用途時才回原核准流程。最終由具名真人 UAT/GO。 |

原 #132–136 引用的歷史 PR #82 SHA 不是本次 release authority，且舊 external-proof handback 模板／看板／腳本已退役（`b11618d3d4`、`175f91f960`）；本卡記下歷史要求但不改卡、不重建看板、不把 #82 proof 移植到 #2185。之後的實機交件須依上方現行方式（`docs/evidence/runtime/<TASK-ID>/` PR + 回貼原 issue + `ai-status.json`），由 Product Validation 與 Release authority 綁定**實際核准部署版本** `release_sha`，不能由 AI 用本次離線 head 代簽。

## 跨主機接回（沿原卡，不重開平行工作）

`upstream-readback.json` 保留 DPF 的七項需求、八個 ADM 接回點及原角色。下一步依序由原 owner 提供：

1. DPF／Platform：獨立 host、cloud retention/product store generation、EMGI registry authority；保持 source off，先完成 `ADM-HOST/STORAGE/OBLIGATIONS/NORMALIZER` 等既有缺件。TDX parking 是現有唯一離線可發布 lane，**不是**三類來源皆已可用。CWA 行政區欄位不合、RIS 對帳、parking `transit_stops_count=0` 非觀測零、`would_drop_sources` 多來源合併限制全部仍在，交 DPF 原 owner，不在本卡修正。
2. DPF Publication owner：提供一份經原程序產生的 publication receipt + ledger + document/manifest bytes + snapshot/hash/version/tenant/period + trace 到 source/job/lease/raw/canonical/retention generation 的 bundle。此次 audit 沒有該 bundle，故沒有可引用的真實 snapshot ID；不得補造。
3. ODay／Platform：在獲准環境使用既有 `ODAY_PUBLISHED_PRODUCTS_ROOT` 掛載及 pinned client/facade，以審計身分讀同 snapshot，保存 API／畫面及 tenant／period／readiness；執行 source off／revoked（尚可讀）→ 原 `withdraw`（不可讀）的跨主機演練，涵蓋既有衍生產品責任。
4. Platform/Ops + Deploy owner、Web/Map E2E owner（Frontend/QA）與 Product Validation：交 Supervisor 接既有 owner 或開單一修正，補齊 `infra/docker/web.Dockerfile`／`.github/workflows/deploy-dev.yml` 的 4 個 `NEXT_PUBLIC_ODP_MAP_*`／`NEXT_PUBLIC_ODP_GEOCODER_URL` 變數注入與可執行的 staging 地圖／map geocoder smoke（覆蓋 `HeatZoneMap.tsx` 與 `geocoderClient.ts`），經現行 `docs/evidence/runtime/<TASK-ID>/` PR + 回貼 `#134`–`#136` + `ai-status.json` 流程回交實機證據（原 `e2e-map-live-boundary.spec.ts` 與 `#132` handback 工具皆已退役）；具名人類完成三類來源 UAT/GO。此前七個 LIVE gates 仍全為 false。

上述是待補收據，不是授權本 worker 執行外連、啟用、發布或部署。離線新增測試未發現須在本卡改 runtime 的反例；producer 已知缺口維持原 DPF 責任。

## 驗證與審查收據

指定命令：

```bash
uv run --frozen pytest -q tests/integration/test_market_data_facade.py tests/integration/test_live_geocode_provider_adapter.py tests/unit/test_network_listing_geocode_adoption.py
```

測試 head：`149a076475962f3b42569d886d83ead24ed8b56e`。最後一輪原 child `wait` 收據為 **exit 0 / passed，414.455 秒**（2026-12-26T22:30:12Z–22:37:07Z）；log 完成到 `[100%]`。只出現 Starlette/httpx deprecation warning，未據此擴增依賴或改 runtime。

| 次數 | 命令／環境差異 | 原結果與重試理由 | 收據 |
| --- | --- | --- | --- |
| 1 | 上述原命令，uv 自選 cp314 | exit 2，`pgserver` 鎖定 wheel 僅支援 cp312；pytest 未啟動 | `python314-bootstrap-receipt.json` / `python314-bootstrap.log` |
| 2 | 同命令／selection，`UV_PYTHON=3.12`（沿 origin/dev CI） | 600 秒 runner timeout，**interrupted，不是通過**；uv 結束後殘留的本 task pytest 已確認身分並 SIGTERM 清理。保留 timeout 當下及清理後 log digest | `timeout-receipt.json` / `pytest-timeout.log` |
| 3 | 同 head／命令／selection，仍用 cp312，runner 上限改 1800 秒 | 同步等待原 child 完成，exit 0；不靠 grep 摘要判定，不擴大 selection | `verification-receipt.json` / `pytest.log` |

`verification-receipt.json` 綁定實際測試 head、完整命令／selection、環境差異、明確重試理由、開始／結束／duration、原 child exit code 及 log digest。最後提交僅補本目錄證據，三個測試及 runtime 相對測試 head 未變；不為統計 test count 重跑。無額外 broader suite／build／browser／live smoke 執行。獨立審查與最終 approved head 由 canonical task / PR review 記錄，本文件不預填核准。

**本輪補件與基底整合**：本輪合入 `origin/dev`（`0d737a2b7736e4e7506a3420e7e971cdac879d35`），僅更新本 `README.md` 以回應獨立審查退回意見（必修 1、必修 2 及 `22:11:36Z` 跨庫離線佐證引用）；三個測試檔與 runtime 相對 `149a076475962f3b42569d886d83ead24ed8b56e` 均未更動，上方收據與 log 維持不變。`task_finalize.sh` 另於 `.orchestrator/evidence/`（gitignored）驗證綁定最終 HEAD SHA 的 canonical `delivery_toolchain/git/task_verification.py` 收據。合併仍須遵守任務摘要條件：**非證據變更在 `#2180` staging 部署啟動後再合併**。
