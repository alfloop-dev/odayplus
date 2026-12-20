# 12/16 進度文件交叉核對與處理紀錄

日期：2026-12-16，Asia/Taipei。

## 性質與範圍

本輪由整合者及三個平行查核代理檢視固定程式基準、既有交付、Actions 證據與工作卡。這是文件交叉核對，**不是正式 reviewer 指派、canonical task-review-gate、部署准入、使用者驗收或 GO**。沒有新增派工或修改任務登記。

產品基準為 odayplus dev `72da41adccb63f44180f220e9f519ad96d844784`；外部資料平台為 `e6a4c59ec83d6bf840a4021768b8d27d29ae814d`。原 PR #1963 文件頭為 `053298ba016ec3f4a84f00023357e1ea3d468b01`。主要交付見 [進度報告](../progress-review-2026-12-16.md)、[36 張工作卡](../README.md)、[JSON](../work-items.json)。

| 查核線 | 獨立核對範圍 | 最後確認 |
|---|---|---|
| 產品 | W01–03、W13–22、W28–31，共 17 卡；另核對全 36 卡原驗收保留與主要欄位同步 | 原驗收保留；下列 DOC-02A～E 及 W18 去重已定向讀回確認 |
| 外部資料／入口 | W04–12、W23–25、W32–34，共 15 卡；16 來源、四張 Collector scope、九功能接線矩陣 | 原 handoff、16 來源及 canonical 範圍保留；R1／R2 已定向讀回確認 |
| 發布 | W35／W36、CI、Dev／production／main、#1963 舊頭與新提交界線 | RD-01～03 已定向讀回確認 |
| 整合者 | W26／W27、共用依賴、NetPlan queue 首錯、清理差異、README／JSON 與報告同步 | 文件檢查與 patch apply --check 結果另附，不把文件檢查算成產品執行 |

## 意見與實際修正

| 意見 | 問題 | 已完成處理 |
|---|---|---|
| DOC-01 | 首版進度摘要取代原 acceptance，遺失部分交付條件 | 全 36 卡改為保留原 acceptance，再追加新缺口驗收；原結案狀態不因保留條件而重開 |
| DOC-02A | W14 少了設備與可比性假設 | 補 3 大 27kg＋3 中 17kg、同 cohort 的 baseline/enhance 與區間；真實校準仍留 W26 |
| DOC-02B | W20 未明列相同時間／地理切分 | Forecast／SiteScore／HeatZone／AVM 分別列適用指標、分母、不足與 split 版本；比較使用相同 split |
| DOC-02C | W21 角色邊界與收據資訊不完整 | 補正確角色匯出／核准、不放寬角色或自我核准、runner hash／receipt seal |
| DOC-02D | W22 viewport、附件規則不夠具體 | 補 390／1024／1440、原 binary／hash／權限、大小限制與到期拒絕；capability 子項同步 |
| DOC-02E | W16 原 placebo 要求遺漏 | 沿原 matcher 補回平衡、有效控制數、前趨勢與 placebo；保留禁止未來 outcome 反選控制店 |
| W18 編輯 | 首錯診斷／重驗步驟重複 | 合併為原 owner 的同一候選修復、相關回歸、獨審與 merge queue；不另建 solver |
| RD-01 | W35 artifact candidate 與證據提交被混為同 SHA | 補 candidate C、dispatch_ref、evidence E、C→E 僅允許 evidence 變更；dev 前進後重選候選與准入 |
| RD-02 | W36 祖先 rollback 無法同時滿足 main=runtime 與 fast-forward only | 限定正常向前發布；祖先回滾政策交原 owner，未定案前 fail closed、保存差異、禁止 force push，卡片不結案 |
| RD-03 | dev 修改 workflow 不代表 default branch 已啟用 | 區分準備、首次對齊與實際生效，驗收讀回 Actions 載入的 workflow SHA |
| R1 | W34 目錄引用用了 blob | 改 tree，補實際 freshness helper 與 canonical router |
| R2 | W11／W09／W24 卡內缺直接程式來源 | 補 FindAreasPanel／geocoderClient、DataPlatform client／API composition、worker handler，README 同步 |
| Collector 範圍 | 重用入口與可寫範圍容易混淆 | 四張卡 owned_paths 精確採原 catalog；既有 parser／retention／publisher 明列唯讀重用，改動回原 owner |
| 舊接線矩陣 | PriceOps／LearningHub 被描述成沒有後端 | 按 dev 實際 caller 改寫；AdLift 報表映射未證明的部分接回 W19，沒有稱本輪跑過 E2E |

各線已讀回自身提出的修正；上述文件意見沒有未處理項。這不表示原產品工作卡完成，產品與發布缺口仍按各卡列示。

## 核對版本及最後編輯

三線定向讀回的共同版本：

- README SHA-256：`9cbdccefd276092e581745d2861d0f312819f46db394dc0f4750192be1d85254`。
- work-items.json SHA-256：`0995595ad4f80fa2ba6ba20fe3ac4e077b39cf79f19111c82673efd12772388f`。
- progress-review-2026-12-16.md SHA-256：`3cfa53cd7882d26ec5f9d04eccf45a1109b023c8a65fb9a4762b41ebd3a50265`。

定向讀回後，整合者只將 README 的證據層級物件改成中文欄位文字，並把首段「本次刪碼」改為「12/15 原候選刪碼」以免混淆；沒有改工作卡條件。最終文件 hashes 及結構檢查見 [progress-document-checks-2026-12-16.json](progress-document-checks-2026-12-16.json)。此處不把先前讀取 hashes 冒稱成最後編輯後的獨立簽核。

## 實際驗證界線

- 36 張卡、原驗收保留、README／JSON 同步、優先級、依賴、16 來源、5 能力、Collector 範圍與程式引用路徑均有輕量檢查。
- 原清理 full-index diff 雜湊維持相同；對 dev 72da41 的 patch apply --check 為 exit 0，沒有實際套用至 dev。
- 沒有重跑產品測試、瀏覽器操作、六旅程、模型訓練、來源採集或部署。原 184 前端／181 後端測試保留原日期及環境，不能算本輪重跑。
- PR #1963 仍需原任務正式審查與必要 gates。舊頭 053298 的 CI 成功不代替新文件提交的 CI。
