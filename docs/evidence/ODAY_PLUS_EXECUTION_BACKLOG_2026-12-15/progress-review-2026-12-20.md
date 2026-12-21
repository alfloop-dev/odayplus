# ODay Plus：進度報告與修正交辦文件

日期：**2026-12-20，Asia/Taipei**。

產品固定基準：[dev ee8c9d1bd7ce](https://github.com/alfloop-dev/odayplus/tree/ee8c9d1bd7cea3350153d0996cc42dd15fe42986)。資料平台固定基準：[dev e6a4c59ec83d](https://github.com/alfloop-dev/oday-data-platform/tree/e6a4c59ec83d6bf840a4021768b8d27d29ae814d)。

本文件把前次報告與要修正的內容交付開發單位，並定向核對12/16之後的合併、候選PR、資料／模型讀回與驗收政策。完整範圍沿用[36張工作卡](README.md)及[work-items.json](work-items.json)；各卡標明最後查核日期。本輪不是重跑全部產品測試或遠端驗收，沒有修改原生任務登記或啟用來源。

**既定需求：營業資料先採SIMULATED；外部資料實際取得，放在另一處的獨立Collector主機執行。** 真實營運準確率校準另列W26，不作本階段工程完成的前置。

## 1. 目前判斷與已完成變動

**主要工程持續整合，資料與驗收已有新證據；完整第一版仍待外部資料鏈、模型成熟資料、產品接線、六旅程及正式發布收尾。** 相較12/16固定基準，GitHub compare為120 commits、108個異動檔案；這是版本差異，不是完成率。來源：[版本比較](https://github.com/alfloop-dev/odayplus/compare/72da41adccb63f44180f220e9f519ad96d844784...ee8c9d1bd7cea3350153d0996cc42dd15fe42986)。

| 原項目 | 12/20可認列成果 | 仍須分開驗收 |
|---|---|---|
| W27 清理／報告 | #1963於12/17 20:06台北合併dev，merge87d08723；原36卡、12/16報告與清理均已入主開發分支 | 現用Intake／舊job退役仍屬W23／W24；本輪沒有再刪同一批程式 |
| W18 NetPlan | #1931於12/20 10:32合併dev，多期CP-SAT與共用揭露簽章已有實作 | 指定環境API／worker、方案／核准／畫面同筆讀回；舊queue失敗只保留為歷史 |
| W21 邀請驗證 | #1982及#1985已合併，caller可明示角色與scope | 真正角色登入、PriceOps audit reason、Growth與治理匯出及六旅程完整收據 |
| W03 開店資料 | 12/20 run50615566198實際MODE=apply，processed／updated均360，開店日期及lineage讀回通過 | 360家開店資料不等於360家合格訓練樣本 |
| W03／W20 inventory | #1995已合併，同view/version可列總分母、FALSE／NULL資格及缺標籤計數 | 需要在含此修正的指定版本重新讀回實際分母與排除原因 |
| W20 模型狀態 | 已有Dev遠端state／health，Forecast可用且durable／MLflow aliases一致 | 這批run實際ACTION=state；SiteScore／HeatZone／AVM aliases均None、資料未成熟，並未完成全模型訓練 |
| W22 F11 | #1433於12/20記錄非管理員Staging實測及18／21張畫面 | 尚有Intake、頁籤內容、同版身分讀回及適用Tier收據，不能直接認列通過 |
| 分級驗收 | #2001已合併Tier0／1／2政策及部分檢查流程 | shadow與Intake flag的兩個共用入口仍與政策不一致，詳見§3 |

來源：[#1963](https://github.com/alfloop-dev/odayplus/pull/1963)、[#1931](https://github.com/alfloop-dev/odayplus/pull/1931)、[#1982](https://github.com/alfloop-dev/odayplus/pull/1982)、[#1985](https://github.com/alfloop-dev/odayplus/pull/1985)、[#1995](https://github.com/alfloop-dev/odayplus/pull/1995)、[開店資料apply](https://github.com/alfloop-dev/odayplus/actions/runs/50615566198/job/156181455238)、[模型health](https://github.com/alfloop-dev/odayplus/actions/runs/50617366007/job/156187076919)、[F11 #1433](https://github.com/alfloop-dev/odayplus/issues/1433)、[#2001](https://github.com/alfloop-dev/odayplus/pull/2001)。

舊#1899已合併，但目標是seed-dev-data-backfill，不能當成已進dev。#1993相關簽章成果已由整合候選帶入，其PR metadata changed_files=0，不把同一改動計成第二套新功能。來源：[#1899](https://github.com/alfloop-dev/odayplus/pull/1899)、[#1993](https://github.com/alfloop-dev/odayplus/pull/1993)。

## 2. 優先修正工作：接原PR與原入口

以下編號沿既有W卡；沒有新增第二套任務台帳。已有候選時直接回原PR修復。共用檔案由原owner序列整合；下表的路徑是定位依據，不是擴張其他任務的寫入範圍。

### 2.1 W21：六旅程的audit、Growth與治理匯出

**現況：** 七角色共用驗證已合併。#1996有獨立exporter與canonical audit export的runner候選；#1998有Growth／PriceOps角色傳遞修正，均尚未合併。已有局部遠端重現，完整六旅程通過仍未取得本輪可認列收據。

**工作內容：**

1. 在apps/api/app/routes/priceops.py的現有_transition_plan／audit入口，把simulate／optimize／activate／approve真正理由寫入同一事件，與plan history、action、correlation及idempotency對帳。固定dev仍只在submitted取status_history.reason。
2. 接#1998，將已驗證activeRoleId沿OperatorConsole→Growth／PriceOps讀寫傳遞；不得藉修前端而放寬後端role或tenant scope。
3. 接#1996的治理驗收：使用同租戶已完成SiteScore decision、可追溯來源版本及合法獨立auditor／compliance_officer；跨租戶負向案例須有已存在的控制decision。
4. #1996的/audit/evidence/export與#1999的治理介面，應對上同一GeneralSiteScoreExportFactory與retained export；逐筆核對decision、version、export、audit與delivery狀態。
5. 準備同版API／Web、模擬資料與角色後，逐條跑Operations、Growth、Expansion、Governance、Franchise、Intake，保存寫入ID、GET、audit、worker終態、重試、runner hash與receipt seal。Intake可先用已准入物件或授權人工進件，Collector不是六旅程模擬驗收的前置。

**完成條件：** 六條逐一有當次操作與持久讀回；治理有當次decision及當次export；角色與匯出批准分工符合原規則；缺前置明列blocked。SIMULATED與LIVE模式的exporter准入必須說清楚，不用更改資料標籤或放寬provenance取得通過。

來源：[W21](README.md#w21)、[#1996](https://github.com/alfloop-dev/odayplus/pull/1996)、[#1998](https://github.com/alfloop-dev/odayplus/pull/1998)、[現用PriceOps](https://github.com/alfloop-dev/odayplus/blob/ee8c9d1bd7cea3350153d0996cc42dd15fe42986/apps/api/app/routes/priceops.py#L1691-L1717)。

### 2.2 W25：SSR與BFF服務身分一致

**現況：** #1998原PR已報告Dev上/franchisee SSR403、同使用者BFF200的重現，候選沿既有resolveGoogleMetadataIdentityToken補服務身分；仍未合併。這已超過前次僅靜態差異的證據層級，但不是修正後遠端驗收。

**工作內容：** 原PR完成必要CI與審查；在同一候選核對Franchisee與Market Intelligence兩個實際SSR caller，以及BFF session／cookie行為。指定private API環境用同一使用者讀取，保存SHA、scope與結果。缺audience或服務身分時保持unavailable；token留伺服器端，登出換帳與並行request不可混用。

**完成條件：** 兩個SSR caller與BFF的授權範圍、資料與錯誤行為一致，修正後部署版有收據。沿原client／resolver，避免再增加身分client。來源：[W25](README.md#w25)、[#1998](https://github.com/alfloop-dev/odayplus/pull/1998)。

### 2.3 W29：治理匯出先完成支援範圍，再補完整報告

**現況：** #1999把治理介面接回既有受治理留存服務，支援有完整來源的SiteScore JSON decision_log／audit。候選仍open；本輪讀取時unit(0)、unit(1)、API contract及product gate失敗，尚未讀首錯log判根因。

**工作內容：** 原owner先修實際CI首錯，保留單一GeneralSiteScoreExportFactory／retention／audit流程。與#1996對齊export、decision、版本及delivery讀回；來源不足或不支援的格式明確拒絕。完整Forecast／選址／AVM報告、PDF／CSV與AVM原始附件仍沿W29原範圍交付。

**完成條件：** 重啟後本次匯出、history、snapshot及audit可對帳；重送不重複保存；未送達不標成已收到或可下載。SiteScore JSON這個切片完成，不能直接把整張W29結案。來源：[W29](README.md#w29)、[#1999](https://github.com/alfloop-dev/odayplus/pull/1999)、[該候選CI](https://github.com/alfloop-dev/odayplus/actions/runs/50634331022)。

### 2.4 W03／W14／W20：模型資料成熟、品質與真正訓練

| 修正切片 | 工作內容 | 完成條件 |
|---|---|---|
| W03 合格分母 | 用含#1995的指定版本讀同view/version的total、eligible、FALSE、NULL、eligible-unlabeled與train/validation/test；只補仍不足的原資料 | 開店日期、可訓練樣本與模型訓練分母各自可追溯，不能互相替代 |
| W14 90日成熟 | 沿opening_outcome與既有receipt verifier補店齡／完整觀測窗核對 | 不足90天或日期矛盾不列成熟；有效零收入與M6/M12原規則保持 |
| W20 品質傳遞 | 沿ModelSpec／model-ready→release snapshot帶入已量測品質；缺測保持unknown | 缺值及低品質不因mapping預設1.0變高品質 |
| W20 驗證綁定 | 原LearningHub register／release owner核對ModelVersion、ModelCard、ValidationRun之model/version/snapshot | 錯模型或版本在寫入／發布前拒絕，原GET及runtime核對保持 |
| W20 訓練與推論 | 按實際成熟分母接原train、artifact、registry、inference、restart及rollback | 每模型有真正執行收據；state／health不得算train |
| W20 歷史狀態對帳 | 原registry/release owner核對Forecast歷史COMPENSATION_FAILED與現在有效aliases | 有處理理由與狀態，不為清理報告直接改alias或刪收據 |

模擬比較維持**3大27kg＋3中17kg**；baseline／enhance採同一cohort及適用的同時間／地理切分，保留各模型分母與區間。真實暖機曲線與營運準確率留W26。

本次遠端state使用產品1e1a353a，早於#1995及目前ee8c9d1。Forecast的Dev durable／MLflow champion與production均指dev-forecast-20261115-2，shadow均為dev-forecast-20261115-1；**這裡production是Dev模型登錄中的alias／stage名稱，不是正式環境部署**。SiteScore／HeatZone／AVM查詢aliases均None，health為DATA_CONTRACT_NOT_MATURE。四個名稱含train的成功run實際ACTION=state，不能認列四模型訓練成功。

來源：[W03](README.md#w03)、[W14](README.md#w14)、[W20](README.md#w20)、[Forecast state](https://github.com/alfloop-dev/odayplus/actions/runs/50617162498/job/156186445525)、[health](https://github.com/alfloop-dev/odayplus/actions/runs/50617366007/job/156187076919)。

### 2.5 W22：F11、窄版與既有管理能力

#1433原issue已記錄非平台管理員帳號邀請／接受、首次改密碼、bootstrap來源與零fixture核對，完成6路由×390／1024／1440的18張畫面。本輪未直接檢視全部PNG；仍未有完整通過結論。

接原owner完成：radar／listings同像素的路由／內容對照、release-identity cold-start504後同版讀回、#1997窄版導覽與搜尋焦點的合併後複驗；Intake與截圖數按§3適用Tier處理。#1997實際CSS修改為apps/web/src/app/operator/operator-layout.css，以diff為準。

治理、使用者／角色、flag、模型發布、通知與附件原驗收保留；inbox不等於外部投遞成功，附件仍須binary、hash、權限、大小及到期拒絕。來源：[W22](README.md#w22)、[#1433](https://github.com/alfloop-dev/odayplus/issues/1433)、[#1997](https://github.com/alfloop-dev/odayplus/pull/1997)。

## 3. 新驗收政策的適用方式與兩個落地缺口

以[#2001已合併政策](https://github.com/alfloop-dev/odayplus/blob/ee8c9d1bd7cea3350153d0996cc42dd15fe42986/docs/evidence/runtime/ODP-CORE-OPS-PROD-READINESS-PACK-001/tiered-acceptance-policy.md)及[UAT §6](https://github.com/alfloop-dev/odayplus/blob/ee8c9d1bd7cea3350153d0996cc42dd15fe42986/docs/evidence/runtime/ODP-CORE-OPS-PROD-READINESS-PACK-001/uat-plan.md)為準：

| 層級 | 適用與交件 |
|---|---|
| Tier0 Dev／PR | 一般開發以現行CI與自動gate；高風險信任邊界仍依獨立審查與branch protection |
| Tier1 Dev／Staging技術驗收 | 原owner明標後，由AI執行真實多角色登入、負向權限、API/DB讀回、瀏覽器截圖，交機器可驗證收據；不要求Human/Ops逐項簽核 |
| Tier2 Production | 正式cutover、GO、CANARY/FULL、憑證等仍具名批准；未明標層級的舊任務預設Tier2 |

Tier1 F11須automated_approved、真實非platform_admin業務帳號、Web/API/expected相同40碼SHA、零fixture／console errors／overflow、截圖hash／解碼／像素驗證。僅無資料的/intake/:intakeId可附reason列na_routes；核心18槽不可省略。Tier2仍21/21、approved、無na_routes。收據不能自行降低呼叫端指定的tier。

**目前兩個政策宣稱尚未落到現用入口：**

1. **W20／W03：shadow自動驗證角色。** 政策宣稱shadow可用automated-validation-gate，但models/model_ready/contracts.py仍只接受model-review-board／model-risk-owner後才辨識release_type。沿原require_approval_document核對並完成政策落地或修正宣稱；保留模型、版本、時間、身分綁定及CANARY/FULL獨立批准。不得另建驗證器。來源：[現用contract](https://github.com/alfloop-dev/odayplus/blob/ee8c9d1bd7cea3350153d0996cc42dd15fe42986/models/model_ready/contracts.py#L469-L530)。
2. **W22／W23：Intake flag環境分級。** 政策宣稱runtime_env及tier1_non_production稽核，但現用DurableFeatureFlagRegistry沒有這兩項，啟用assisted_intake_v1_read仍無條件走require_intake_flag_activation。沿原flag／Intake governance owner落地，保留雙管理員核准、tenant scope、configuration_version、稽核與Production門檻；未接線flag全環境仍拒絕。來源：[現用flag owner](https://github.com/alfloop-dev/odayplus/blob/ee8c9d1bd7cea3350153d0996cc42dd15fe42986/shared/infrastructure/persistence/feature_flags.py#L173-L193)。

#2001的10個異動檔案未包含這兩檔，故不能把政策表的全部七層都算已實作。SIMULATED/LIVE與Tier是不同維度；此文件不變更原任務Tier、來源准入、角色、憑證或Production授權。

## 4. 仍沿原工作卡執行的完整功能缺口

下列沿12/16完整盤點及其驗收要求保留；本輪沒有取得新的完成收據，也沒有把它們全部重新執行。DPF dev仍為相同e6a4c59，資料平台的原程式基準未前進。

| 工作卡 | 要交付的內容 | 驗收重點 |
|---|---|---|
| W04／05／06／07／08／09／32 | 獨立Collector主機、可驗證pull bundle、既有retention／normalizer接入、五種資料產品持久發布、真實transport與16來源補齊 | 跨主機採集→保存→發布→ODay讀回同版；保留EMGI唯一排程、來源核准與原四卡owned_paths |
| W28 | 營收、費用單位量、客服主題、設備停機四個業務維度 | 同批模擬資料可重算；單位／分母／窗／門檻明確；unknown、重放、恢復及處置生命週期一致 |
| W11／12／13 | 地址採用座標、Listing來源照片／歷程、SiteScore v3／可行性／財務接既有決策入口 | 同一候選保存與刷新讀回，已規劃必要服務完成接線 |
| W15／16／19 | 根因Stage C、情境化相似／對照店、Growth與AdLift報表映射 | 事件與來源可追溯；前趨勢／placebo；同action/campaign/report/job讀回 |
| W01／17／18 | 同批模擬資料、財務假設、多期決策跨模組串接 | 資料／模型／假設／核准／UI版本一致，保留各自正確財務語意 |
| W23／24／33／34 | 現用入口遷移、舊job終態、Network共用上下文、canonical freshness | backfill／對帳／shadow／canary／rollback／切換證據齊備才退役；不新增前端私有新鮮度判定 |
| W29／30／31 | 完整報告與原始附件、客服／設備事件到結果、轉折機率語意 | 原始檔與同版輸出、命令結果／逾時回填、heuristic與真正機率分清 |
| W26 | 後續真實營運校準 | 明列真資料與成效門檻，與本階段SIMULATED工程分開 |

詳細路徑、原負責模組、驗證入口及全部原驗收見[README](README.md)與[JSON](work-items.json)。原16來源與5能力子項完整保留。

## 5. Dev、Production與main的剩餘工作

以下發布狀態截至原讀取 **12/20 23:21台北**；後續選候選須重新讀當下結果。

| 項目 | 已讀狀態 | 判讀 |
|---|---|---|
| 最新dev ee8c9d1 CI | 50642004213 success | 七類產品lanes依scope skipped；不是本SHA重跑全部產品測試 |
| 最近完整產品CI | 4981eec7／50632601016 success | 實際產品lanes全通過 |
| 最近成功Dev部署 | 4981eec7／50637131272，22:57成功 | 實際deploy job成功；dev-admin不含完整業務驗收 |
| 最新dev部署 | ee8c9d1／50642603815，23:21仍in_progress | 不先記成功，不要求文件交付等待它完成 |
| 最新可查Production成功證據 | 23959badb6e5／47809053296，core-ops | GitHub收據；本輪未探測GCP runtime |
| main／promotion | main574dde52；50642610650失敗 | 舊f2a97 staging候選與新版本、E2E收據不符；main尚未對齊 |

來源：[最新CI](https://github.com/alfloop-dev/odayplus/actions/runs/50642004213)、[完整產品CI](https://github.com/alfloop-dev/odayplus/actions/runs/50632601016)、[成功Dev部署](https://github.com/alfloop-dev/odayplus/actions/runs/50637131272)、[最新Dev部署](https://github.com/alfloop-dev/odayplus/actions/runs/50642603815)、[Production收據](https://github.com/alfloop-dev/odayplus/actions/runs/47809053296)、[promotion失敗](https://github.com/alfloop-dev/odayplus/actions/runs/50642610650/job/156265958522)。

W35繼續由原release owner選實際部署完成的候選，記錄candidate C、dispatch_ref、evidence E及C→E僅允許evidence變更；沿原流程做migration、backup／restore、rollback、正式GO及WATCH_PASSED。Tier1自動技術驗收不取消Runtime Release准入或Production GO。

W36按Production closeout的不可變SHA／digest、GO／watch收據對齊main；dev前進不自動推main。祖先rollback無法同時滿足main=runtime與fast-forward only，例外政策未定案前停止自動promotion、保留差異並禁止force push。dev上的workflow修改也須等實際default branch載入並讀回workflow SHA，才算啟用。詳細見[W35](README.md#w35)、[W36](README.md#w36)。

## 6. 單一入口、廢碼與交件順序

原#1963已合併，原18個程式／測試檔、淨減1774行是12/15清理交付統計；本輪保留原日期及測試收據，沒有重新計為新刪碼。仍有caller的Intake、frozen producer及舊job終態需按W23／W24切換證據處理。

共用責任保留：角色／scope沿invitation_provenance與原identity owner；SSR沿原API client及token resolver；兩個治理匯出入口接同一factory／retention；模型沿原training／registry／approval；Collector沿EMGI與既有parser／product owner。新增修正不得擴成第二套驗證、保存、排程、狀態或管理入口。

**建議交付順序：**

1. 原候選#1996–#1999修CI與接線；PriceOps audit reason、成熟度／品質／validation修補可由原owner平行處理，共享檔案序列整合。
2. 外部Collector及資料發布獨立推進；模型用新inventory對帳實際不足，接真正訓練與推論。
3. 補齊四維、找點／評分、報表、客服設備結果；按明標Tier完成同版業務與視覺收據。
4. 原Release/Ops完成新候選正式准入、發布、觀察期與main一致性。

每份交件必填：原W卡／canonical task／PR、實際入口與變更路徑、產品／資料／模型版本、適用Tier與資料來源、實際命令／exit／結果、持久讀回ID及audit、未完成與依賴、現行CI／必要審查、回滾與退役條件。不得用工作流名稱、測試總數或文件存在替代實際成果。

## 7. 本輪驗證與證據

本輪核對GitHub PR、固定源碼、compare清單及既有Actions／Issue紀錄，沒有新產品測試、資料寫入、模型訓練、瀏覽器業務操作或部署。文件檢查範圍為36卡與JSON同步、原驗收保留、16來源／5能力、依賴、更新狀態與限定修改範圍。

- [本輪來源快照](verification/progress-snapshot-2026-12-20.json)
- [文件檢查紀錄](verification/progress-document-checks-2026-12-20.json)
- [原12/16完整盤點](progress-review-2026-12-16.md)

原PR／Issue的遠端紀錄按原作者證據認列；本輪沒有重新下載全部截圖或代替正式驗收。來源狀態可能繼續變動，實作與發布時依當下精確版本重新核對。
