# ODP-RELEASE-BUILD-PHASE-BOOTSTRAP-001：build-once 與 admission 順序修正

## 結論

`Runtime Release` 的 `admission` 原本是 `build` 的上游。admission 驗證的是
Supervisor 簽發、綁定 `manifest_digest` 的 lease；而 manifest 裡的
`components[*].image`、`sbom_refs`、`signature_refs` 全部只有 build 完成後才
存在。於是形成一個閉環：

- 要 build，必須先通過 admission；
- 要通過 admission，必須先有一份 `release_status: ready` 的 manifest；
- 要有那份 manifest，必須先 build。

這不是設定沒補齊，而是**順序本身讓 release 永遠出不來**。
`docs/evidence/gates/RELEASE_MANIFEST.json` 目前停在 `blocked`，三個 P0
blocker（`ODP-RELEASE-MANIFEST-COSIGN-001`、`ODP-RELEASE-MANIFEST-SBOM-001`、
`ODP-RELEASE-MANIFEST-WORKFLOW-001`）記錄的就是這個閉環的三個症狀：沒有簽章
artifact、沒有 SBOM artifact、沒有對應 candidate SHA 的 workflow run。

本次修正**只改順序與綁定，不新增第二套 deployment/gate workflow**。

## 修正後的單一管線

```text
release_phase  ──►  build  ──►  admission  ──►  deploy
（fail closed）    （不需 lease）  （只授權 deploy）  （不重新 build）
```

| Job | 授權來源 | 產出 | 不做的事 |
|---|---|---|---|
| `release_phase` | 無（純前置檢查） | 中文 fail-closed 收據 | 不接觸雲端憑證 |
| `build` | OIDC/WIF + exact release SHA | immutable image digest、Cosign 簽章、SBOM attestation、candidate manifest | 不需要也不接受 lease |
| `admission` | 簽章 Supervisor lease（`--action deploy`）+ staged gate registry | admission 收據 | 不 build、不簽發 lease |
| `deploy` | admission 通過 | Cloud Run deploy-by-digest 收據 | 不 build |

### 為什麼 build 階段不能要 lease

lease 綁定 `manifest_digest`。build 是**產生**那份 manifest 的唯一環節。任何
「build 前先驗 lease」的設計都等於要求 artifact 在被建立之前先證明自己存在。
因此 `check_release_phase.py` 在 build 階段收到 lease 時會直接拒絕——不是忽略，
是拒絕；否則這個循環依賴會以「向下相容」的形式回來。

### build 階段綁定 `<environment>-build`，不是 `<environment>`

本節取代前一版「build 階段刻意不綁 environment」的說法。那個說法在
GitHub 的變數解析規則下是錯的，而且錯得沒有聲音。

`odayplus` 的 **repository 層級 Actions variables 是空的**（0 筆）。
`GCP_PROJECT_ID`、`GCP_AR_REPO`、`GCP_WORKLOAD_IDENTITY_PROVIDER` 這些值全部只
存在於 `dev` / `staging` / `production` 三個 environment 之下。GitHub 只有在
job 帶了 `environment:` 綁定時才注入 `vars.*`；**沒有綁定時 `vars.X` 不會報錯，
而是展開成空字串**。前一版的後果是：

| 症狀 | 前一版的實際行為 |
|---|---|
| `release_phase` 由 `vars.GCP_WORKLOAD_IDENTITY_PROVIDER != ''` 推導 `HAS_WIF` | 恆為 `false`，於是**每一次** dispatch（含 build）都被判「缺少 OIDC」而拒絕 |
| `build` 由 `vars.GCP_REGION`/`GCP_PROJECT_ID`/`GCP_AR_REPO` 組 `REPO_PATH` | 組出 `-docker.pkg.dev//`，image reference 沒有 registry 也沒有專案 |
| `admission` / `deploy` 有綁定 | 這兩個 job 本來就正確，問題只在 build 側 |

但 build **不能**直接綁到部署用的那個 environment：

```text
staging     protection_rules: [required_reviewers]
production  protection_rules: [required_reviewers]
dev         protection_rules: []
```

綁上去等於要求人類先核准一次「部署」才能開始 build——而 build 正是產生那份
lease 與核准所要驗證的 manifest 的環節。那是同一個循環依賴，只是從 lease 換成
approval 重新進來一次；而且一次 production release 會變成三次核准。

因此兩種授權各自綁自己的 environment：

| Job | GitHub environment | 有部署核准 | 為什麼 |
|---|---|---|---|
| `release_phase` | 不綁定 | — | 純輸入驗證，不該花掉一次 reviewer 注意力 |
| `build` | `<environment>-build` | 否 | 同一組變數，沒有 `required_reviewers` |
| `admission` | `<environment>` | 是 | 部署授權 |
| `deploy` | `<environment>` | 是 | 部署授權 |

`EPHEMERAL_STAGING_PRODUCTION_ROLLOUT_PLAN` §6.2 要求 GitHub environment
approval 與 Supervisor lease 並存且互不取代——這個切法保住了那個要求，因為
兩者都仍然、且只在 deploy 階段生效。

build 階段受到的約束仍然是：只能以 exact release SHA 建置、只能發布 immutable
且已簽章的 artifact、且**拒絕移動已存在的 release tag**（tag 集合不完整時直接
失敗，不重建也不覆蓋）。

### `release_phase` 為什麼完全不再讀 `vars.*`

未綁定的 job 讀 `vars.*` 得到的是「綁定的狀態」，不是「設定的狀態」——不管設定
對不對，答案都一樣。所以那一關不是變嚴，是**失去鑑別力**：它對每一次 dispatch
都給同一個否定答案。修正方式不是把 `release_phase` 也綁上去（那會把部署核准
排到輸入驗證前面），而是把這個判斷搬到真的綁了 environment 的 job 裡：
`delivery_toolchain/release/check_release_environment.py`。

`check_release_phase.py` 因此移除了 `--oidc-configured` 旗標。
`tests/release/test_release_phase_precheck.py::
test_the_input_gate_never_judges_environment_scoped_configuration` 會讀該模組的
原始碼，確保這個判斷不會被加回去。

### 執行期的 fail-closed 行為

`check_release_environment.py` 在每個綁定 job 的最前面執行，晚於 checkout、
早於任何雲端認證。它只看變數在不在（值從 process environment 讀，不進 argv；
收據只記 present/absent），缺少時以中文收據拒絕並指名該補哪個 environment。

這一點很重要：**GitHub 會為被引用但不存在的 environment 自動建立一個空的**，
不會報錯。所以「`dev-build` 還沒佈建」和「`dev-build` 已綁好」在 YAML 上長得
一模一樣，直到有人讀一個變數為止。收據直接指名 `dev-build`，避免操作者跑去看
有變數的 `dev`。

綁定本身無法在執行期自證（GitHub 沒有暴露 job 綁到哪個 environment 的
context），所以那一半由 `tests/ops/test_deploy_workflow_contract.py` 對 YAML
靜態把關；執行期這一關證明的是綁定失敗之後的結果。兩者合起來才是完整的閘。

### ⚠️ 尚待佈建：三個 `-build` environment

本次修正**沒有**建立這些 GitHub environment（那是 repository 設定變更，不在
task 的檔案範圍內）。在它們被建立並填入變數之前，build 階段會 fail closed 並
輸出上述中文收據——這是預期行為，不是回歸。

需要建立的 environment 與變數（值直接沿用同名 environment 的現值）：

| Environment | 需要的變數 |
|---|---|
| `dev-build` | `GCP_WORKLOAD_IDENTITY_PROVIDER`、`GCP_SERVICE_ACCOUNT`、`GCP_PROJECT_ID`、`GCP_REGION`、`GCP_AR_REPO`、`ODP_CLOUD_RUN_API_SERVICE`、`ODP_CLOUD_RUN_WEB_SERVICE`、`ODP_CLOUD_RUN_WORKER_JOB`、`ODP_CLOUD_RUN_SCHEDULER_JOB` |
| `staging-build` | 同上，取自 `staging` |
| `production-build` | 同上，取自 `production` |

三個 `-build` environment 都**不得**設定 `required_reviewers`；設了就等於把
部署核准搬回 build 階段，本節開頭那個循環依賴會直接回來。

變數不能改放 repository 層級：`production` 用的是不同的 GCP 專案與 repository
（`odayplus-prod-20260826` / `oday-plus`，dev 與 staging 是
`odayplus-runtime-20260825` / `oday-plus-dev`），repo 層級只能有一組值。

## 兩次 dispatch 的實際操作順序

1. **build dispatch**：`phase=build`、`release_sha=<candidate>`、四個
   `*_image` 留空、`release_lease` 留空。產出 artifact
   `runtime-release-images-<sha>` 與 `runtime-release-manifest-<sha>`。
2. Supervisor 讀取與該環境 `dispatch_ref` 解析後 commit 綁定的 manifest，由正常派工迴圈
   （`release_lease_integration`）或 `.orchestrator/release_lease.py issue` 簽發綁定該
   `manifest_digest` **與完整派送來源**的 lease。兩個入口共用同一套 canonical 任務狀態
   （`ai-status.json` 的 `release_lease_request` 具名核准與單次 nonce）、歷史與
   `retired_state_uris` 逐庫對帳、寫入前重驗與可信設定（`release_lease_issuer`）。
   實際使用的 repository、ref 與紀錄庫一律取自設定，commit 取自設定的遠端在該 ref 上的
   現值，registry 與 manifest 亦從該精確 commit 的 Git tree 讀取（不讀工作區可變檔案）：

   ```bash
   PANTHEON_STATUS_ROOT=<canonical status root> \
   ODP_RELEASE_LEASE_PUBLIC_KEY=<與 hosted admission 一致的核准 Ed25519 公鑰 PEM> \
   python3 .orchestrator/release_lease.py issue \
     --task-id <TASK-ID> --environment staging \
     --github-repository <owner/repository> \
     --dispatch-ref <該環境設定的 ref> \
     --dispatch-ref-sha <核准的 40 碼 commit> \
     --state-dir gs://<該環境的 bucket>/<prefix> \
     --private-key-file <與設定 signer 相同的離線金鑰> --output <lease.json>
   ```

   **乾淨程序前置**：人工 `issue` 與 Supervisor **雙方**都要求獨立提供的驗證公鑰
   （`ODP_RELEASE_LEASE_PUBLIC_KEY`，內容須與 hosted admission 使用的
   `vars.ODP_RELEASE_LEASE_PUBLIC_KEY` 一致）；**嚴禁**由此次簽署私鑰自行推導驗證公鑰。
   人工入口預設與 Supervisor 同樣使用可信設定的 `secret_reference`。若提供
   `--private-key-file` 或 `ODP_RELEASE_LEASE_PRIVATE_KEY`，仍須能讀取該設定 signer，
   並在開啟紀錄庫、預留 canonical 核准前核對其身分、離線私鑰及獨立驗證公鑰一致；
   操作員自備的兩把相符金鑰不能代替設定 signer，Secret Manager 不可用也不降級為離線簽發。
   設定 signer 的公鑰僅作身分比對，不取代獨立驗證公鑰。未提供離線私鑰的原租約恢復
   不要求重新載入 signer 或重新簽署。
   建議兩入口均明示 `PANTHEON_STATUS_ROOT`；未宣告根目錄時，兩者沿用程式 checkout 的
   `.orchestrator/config.json`，不從 `--config` 或 `paths.status_file` 推測可信看板。明示的
   `ORCH_STATUS_ROOT`／`PANTHEON_STATUS_ROOT` 必須是有效絕對目錄且互相一致；兩個 config
   環境變數與 Supervisor 的 `--config` 均須指向該根的 canonical config，不得互相覆蓋衝突。
   啟用 issuer 的 Supervisor 在輸出供 worker 繼承的設定之前，先用原始程序宣告核對；拒絕時
   不取得 singleton lock、不寫兩邊看板或活動紀錄。issuer 設定拒絕的診斷只寫程序 log，
   不使用被拒設定的活動路徑（含輪替）。未啟用 issuer 的一般 Supervisor 啟動保留既有行為。
   缺少 `ODP_RELEASE_LEASE_PUBLIC_KEY`、設定與磁碟 canonical config／`config.local.json`
   overlay 漂移、或公鑰與簽署私鑰不符，均拒絕簽發並保證零新增耐久租約。
   兩入口的任務、核准身分、blocker、依賴及封存依賴預讀均使用同份可信設定的
   `schema.tasks_path`／`schema.task_id_field`；自訂欄位不回落至同名的 `tasks`／`id`
   副本。封存檔仍遵循既有固定 `task_id`／`task.id` envelope 與 correction 契約，
   不用目前 live schema 重新解釋歷史封存身分。

   這四個來源參數只用來核對，不會被採用；`issue` 也不接受 `--status`、`--registry`、
   `--manifest`、`--archive-dir` 或 `--release-sha`。以下兩類拒絕都保證**零新增耐久租約與零派送**：

   - **開啟紀錄庫、載入私鑰、寫入與派送之前拒絕**：缺件、格式不符、可信看板根目錄或設定檔衝突
     （例如 `ORCH_STATUS_ROOT`／`PANTHEON_STATUS_ROOT` 不一致、`ORCH_CONFIG_PATH` 偏離 canonical
     root、或 `paths.status_file`／`paths.activity_log` 指向他處）、缺少獨立驗證公鑰、設定未啟用或
     沒有該環境、核准缺失／過期／撤銷／nonce 已使用、可辨識歷史損毀、repository／ref／紀錄庫與
     設定不同、遠端現值不是核准的 commit（立即停止讀取該 commit 證據）、該 commit 不是 candidate 的
     evidence-only descendant（忽略本機 `git replace`），或該 commit 的 registry／manifest 與核准不符。
   - **開啟可信紀錄庫對帳或驗證簽署金鑰身分後拒絕**：退役庫狀態確認（仍有效、已消耗、跨環境、
     無法驗證、原庫歸屬缺失／`null`、找不到原紀錄）或簽署私鑰與獨立驗證公鑰不符時，須開啟可信庫
     （含 `retired_state_uris`）唯讀查證，並允許在看板保留 canonical `blocked` 拒絕收據，但絕不寫入
     任何新增耐久租約或觸發派送。

   寫入前會再查一次遠端、證據、簽章與 canonical 核准。registry 判斷的是實際簽署的
   `--dispatch-ref-sha`。成功簽發後先寫回 canonical `issued`／`dispatch: pending` checkpoint。
   若提交後的耐久查詢暫時失敗，保留原 checkpoint；兩入口重試只重新驗證原租約，不載入
   簽署金鑰、不重新簽發。交付前必須以同一 canonical CAS 取得唯一交付權（既有
   `dispatch_unknown`／`not_confirmed`），之後才交還人工 bearer 或呼叫自動派送。
   人工交付完成記為 `issued`／`accepted`，自動成功則為 `dispatched`；已取得交付權卻
   中斷或未收到回覆時保留不可重試的未知狀態，需人工對帳，不得自動再次交付。
   沒有明示 pending 的舊 `issued` 收據仍不可重試。撤回、期限與身分拒絕保留原有關卡。
   repository 依 GitHub 規則不分大小寫；ref 與 SHA 必須完全相同。
3. **deploy dispatch**：`phase=deploy`、四個 `*_image` 填入 handoff 的
   immutable reference、`release_lease` 帶入簽章文件。`build` job 依 `if`
   被 skip；`admission` 由受信任的 `github.repository`、`github.ref_name`
   與 `github.sha` 搭配 `--require-dispatch-binding` 交由
   `check_runtime_admission.py` 驗證 lease 的完整來源綁定並比對 component
   （workflow 不提供任何未簽署的來源覆寫 input；來源 ref 移動即使仍為
   evidence-only descendant 也會在消耗前拒絕），通過後 `deploy` 以 digest 部署。

### 來源綁定與多環境隔離：切換、撤銷與回復

簽發端（Supervisor 與 `issue`）只有一份；驗證端**每個派送 ref 各有一份**，因為
`admission` 執行的是該 ref 自己的 `deploy-dev.yml`，並 checkout `github.sha`。兩端版本
不同時不會誤放行，但也不能部署：

| 簽發端 | 該 ref 的驗證端 | 結果 |
|---|---|---|
| 新 | 新 | 正常，精確 SHA 且只消耗一次 |
| 新 | 舊 | 拒絕：舊驗證端不認得新增的簽署欄位，簽章驗證不過，lease 不消耗 |
| 舊 | 新 | 拒絕：lease 沒有來源綁定，不消耗 |

因此**不可以先單獨升級簽發端，也不可以先單獨升級某個 ref**。切換必須在下述暫停窗口內完成。

#### 1. 開始暫停窗口

必須**先凍結新請求、在原設定排清在途工作，最後才停用並重查**（全部成立才可以往下做）：

1. **凍結新增請求與舊入口**（此時**維持原設定與 `enabled: true`**）：停止建立新的
   `release_lease_request`，並**明確凍結舊版人工 `release_lease.py issue` 與手動
   `Runtime Release` `phase=deploy` dispatch**。**注意**：`enabled: false` 只會停用 Supervisor
   與升級後的新版 `release_lease.py issue`；**切換前的舊版（`origin/dev`）
   `.orchestrator/release_lease.py issue` 不會讀取 `enabled`**，切換前的舊 ref 也仍保留
   舊驗證端，因此不得把 `enabled: false` 當作舊 CLI 已停用。
2. **在原設定下排清在途工作**：讓任何既有的 `release_lease_issuance.state == issuing` 預留先用
   原設定（`enabled: true`）跑到結束——提前切到 `enabled: false` 或修改設定會連恢復都不執行，
   讓預留卡住並原樣保留。同時等待所有執行中或排隊中的 `Runtime Release` deploy run 結束，並確認
   每個使用中的紀錄庫裡尚未消耗的 lease 都已過期或已撤銷（見第 5 節）。
3. **停用並重查**：在確認在途排清後，才以一次正常載入套用 `release_lease_issuer.enabled: false`，
   並**重新核對一次**：無 `issuing` 預留、無執行中或排隊中的 deploy run、無仍有效未消耗的 lease。
   重查全數通過後才可執行切換或回復。

#### 2. 逐一核對每個啟用 ref 的版本

切換前先**逐一記錄簽發端與每個啟用 `dispatch_ref` 當下的實際 40 碼 commit SHA**，作為後續
完整回復的固定基準（不得依賴合併後會持續前進的 `origin/dev`）。

對每個環境設定的 `dispatch_ref` 各做一次，任何一個不符就不啟用該環境。解析規則與
`resolve_ref_sha` 一致，直接查可信 repository（不是本地 `origin`），同時查分支、輕量 tag
與 annotated tag 的 peeled target（`^{}`），且全程加 `--no-replace-objects` 讀取原始 Git 物件：

```bash
git --no-replace-objects ls-remote https://github.com/<owner/repository>.git \
  "refs/heads/<ref>" "refs/tags/<ref>" "refs/tags/<ref>^{}"
git --no-replace-objects fetch --no-tags --no-write-fetch-head \
  https://github.com/<owner/repository>.git <該 SHA>
git --no-replace-objects grep -n -e '--require-dispatch-binding' <該 SHA> -- .github/workflows/deploy-dev.yml
git --no-replace-objects grep -n -e 'def canonical_repository' <該 SHA> -- delivery_toolchain/release/release_lease.py
git --no-replace-objects show <該 SHA>:docs/evidence/gates/RELEASE_GATE_REGISTRY.json
git --no-replace-objects show <該 SHA>:docs/evidence/gates/RELEASE_MANIFEST.json
```

- 只有 `refs/heads/<ref>` 時取該 branch SHA；只有 tag 時取 `refs/tags/<ref>^{}`（annotated
  tag peeled commit）或 `refs/tags/<ref>`（lightweight tag）。
- 若 `refs/heads/<ref>` 與 tag（peeled 後）同時存在且指向不同 commit，屬同名歧義，**一律拒絕**，
  必須先消除歧義才可簽發。
- 兩個 `git grep` 都要有結果，且 `<該 SHA>` 內的 `RELEASE_GATE_REGISTRY.json` 與
  `RELEASE_MANIFEST.json` 必須與該環境要核准的 candidate／digest 一致；`<該 SHA>` 就是之後
  要核准的 `--dispatch-ref-sha`。

**舊 candidate 不能靠移動 ref 取得新驗證端。** 驗證端不是 evidence 路徑，把 ref 移到含
新驗證端的 commit 會被祖先檢查拒絕（`intervening commits touch non-evidence paths`）。
舊 candidate 必須：

1. 從已含新驗證端的 commit 產生新的 candidate SHA；
2. 重跑 `phase=build`，得到新的 image digest 與 `manifest_digest`；
3. 在新 candidate 的 evidence-only descendant 重新登錄 registry 與 manifest 綁定；
4. 取得新的 Human/Ops 核准（新的 `approval_id` 與 nonce）。舊核准綁定舊 candidate 與
   舊 digest，不可沿用。GitHub environment 的 `required_reviewers` 照常核准。

#### 3. 同步每個環境的紀錄庫

| 環境 | Supervisor 設定 | 該 GitHub environment 的變數 |
|---|---|---|
| dev | `environments.dev.state_uri` | `ODP_RELEASE_LEASE_STATE_URI` |
| staging | `environments.staging.state_uri` | `ODP_RELEASE_LEASE_STATE_URI`，以及 `ODP_PRODUCTION_RELEASE_LEASE_STATE_URI` |
| production | `environments.production.state_uri` | `ODP_RELEASE_LEASE_STATE_URI` |

- 同一列兩邊必須是同一個 `gs://bucket/prefix`，否則 lease 在消耗端找不到而被拒絕。
- 任兩個明確映射的環境不得共用紀錄庫；斜線、query 與 fragment 的別名也算同一個。
  省略 `environments` 時，所有環境維持使用單值 `state_uri`／`dispatch_ref`。
- staging 的 `ODP_PRODUCTION_RELEASE_LEASE_STATE_URI` 必須等於 production environment 的
  `ODP_RELEASE_LEASE_STATE_URI`。它是 staging 首次發行時讀取 production lineage 的唯一來源，
  不是 staging 自己的紀錄庫。
- **production 保留原本的紀錄庫。** production 的首次發行檢查只讀自己現在的紀錄庫；換成空的
  prefix 會讓已消耗的發行看起來從未發生。`retired_state_uris` 只供簽發端讀取，不會補上這段
  lineage。確實要搬移時，須另案核准完整歷史（含已消耗紀錄）的受控遷移，不在本流程內。

#### 4. 換過紀錄庫的環境：登記原紀錄庫

lease id 只在簽發它的紀錄庫裡有意義；在新庫查不到不代表沒用過，複製過去的紀錄也不算證明。
環境換庫時（單值轉映射，或移除映射退回單值），把它用過的紀錄庫登記在可信設定：

```json
"release_lease_issuer": {
  "environments": {
    "dev": {"state_uri": "gs://<新 bucket>/<prefix>", "dispatch_ref": "dev"}
  },
  "retired_state_uris": {"dev": ["gs://<原 bucket>/<prefix>"]}
}
```

- 原庫只讀不寫，且每個退役庫各自獨立完成對帳後才彙整（不受清單順序影響）；另一退役庫中的
  副本**不能**核銷原庫遺失或未確認的紀錄。原 lease **已撤銷**，或**確定過期且未消耗**，
  且原簽署的 `target_environment` 與新請求相同，同一張卡才可以用新的 Human/Ops 核准重新辦理；
  新 lease 只寫入現在的紀錄庫。
- 下列情況維持拒絕：原 lease 仍有效、已消耗、紀錄遺失或不一致、原庫讀不到、沒有登記原庫，
  以及紀錄屬於另一個環境（即使原卡收據已遺失，只要簽署紀錄的 `target_environment` 不符
  即拒絕）。已消耗的卡請另開新卡，不要改寫歷史。
- 同一個紀錄庫可以登記給多個環境，也可以仍是另一個環境現用的紀錄庫（單值時期本來就是共用）。
  把目前使用的紀錄庫一併列入沒有影響，所以來回切換時清單可以保持不變。
- Supervisor 的身分必須能讀取清單上的紀錄庫；移除登記後，歷史在那裡的卡會再度被拒絕。
- 本流程不搬移任何既有紀錄。

#### 5. 撤銷原紀錄庫中的 lease

`--state-dir` 沒有預設值，必須寫出**簽發當時**的紀錄庫。它記錄在卡片
`release_lease_issuance`（或 history）的 `state_uri`；不要改填新庫。

```bash
python3 .orchestrator/release_lease.py show <lease_id> \
  --state-dir gs://<原 bucket>/<prefix>
python3 .orchestrator/release_lease.py revoke <lease_id> \
  --reason "<原因>" --state-dir gs://<原 bucket>/<prefix>
```

已消耗的 lease 不能撤銷。舊版未綁定來源的 lease 只能過期或撤銷後重簽；**嚴禁**移除
`--require-dispatch-binding` 或以其他方式降級放行。缺少 `github_repository` 或
`dispatch_ref_sha` 的舊版 `issuing` 預留會原樣保留並拒絕，不推測來源，也不重簽。

#### 6. 結束暫停窗口

第 1 至 4 節都核對完成後，以一次正常載入套用新設定並設回 `enabled: true`。設定只在載入時
讀取；之後切換環境不需要再改設定或重啟。先完成一個環境的部署並讀回 `consumed`，再開放其他環境。

#### 7. 回復條件

回復同樣要先完成第 1 節的暫停窗口。

- **只退回單值設定**：移除 `environments`，確認單值 `state_uri`／`dispatch_ref` 有效，並在
  `retired_state_uris` 登記各環境映射期間用過的紀錄庫。單值對所有環境生效，所以只有 GitHub
  變數等於該單值的環境可以部署；其餘環境先同步 `ODP_RELEASE_LEASE_STATE_URI`，或不要送出請求。
  production 與 staging 的 `ODP_PRODUCTION_RELEASE_LEASE_STATE_URI` 仍須指向保有 production
  lineage 的原紀錄庫，不可隨單值改動。**staging lineage 限制**：若單值回復讓 staging 的
  `ODP_RELEASE_LEASE_STATE_URI` 與 `ODP_PRODUCTION_RELEASE_LEASE_STATE_URI` 指向同一個紀錄庫，
  `check_runtime_admission.py` 會因同庫 lineage 檢查而刻意拒絕 staging 首次發行
  （`--lineage-state-uri names the staging lease store itself`）；此時必須維持暫停 staging
  首次發行，嚴禁移除 `--lineage-state-uri` 或清除 production lineage。
- **完整退回切換前的版本**：簽發端與**每一個**啟用 ref 的驗證端必須一起退回第 2 節切換前
  所記錄的**實際 40 碼 SHA**（不得只寫成合併後會前進的 `origin/dev`），且沒有在途預留與未消耗
  的新版 lease。舊版設定檢查不認得 `environments` 與 `retired_state_uris`，兩者都要移除。
  **不相容歷史與停發範圍**：切換前（記錄之原 SHA）的驗證器不含
  `github_repository`／`dispatch_ref`／`dispatch_ref_sha`，無法驗證新版簽署租約的簽章——
  即使該新版租約已經撤銷或過期，在舊版對帳中仍會因簽章無法驗證而被拒絕。原紀錄與 production
  lineage 必須完整保留，不得刪除或改寫；以下範圍一律維持暫停：所有在現用庫或退役庫留有新版
  簽署紀錄的卡片、所有尚有未消耗新版租約的環境、以及所有尚未完成退回＋重建＋重新核准的 ref。
  驗證端退回會改變非 evidence 路徑，同樣需要第 2 節的新 candidate、重新 build 與重新核准。
- 不得只回復單側，也不得只移除 `--require-dispatch-binding`。

Human/Ops 單次 nonce 核准、GitHub environment `required_reviewers`、staged gate registry、
manifest 與 component digest 綁定、`concurrency` 與耐久 CAS 單次消耗在切換與回復期間全部不變。

## 可重跑性：為什麼 manifest 不含時間與 run id

lease 綁定 `manifest_digest`。如果重跑 build 階段會產生不同的 digest，已簽發的
lease 就會在重跑後靜默失效——那不是「比較嚴格」，那是把可重跑性換成了不可預期
的失敗。因此 `build_release_handoff.py` 產出的 manifest 只由「release SHA 指向的
tree」與「registry 中既有的 immutable digest」決定：

| 欄位 | 值的來源 | 為什麼不用別的 |
|---|---|---|
| `release_id` | `odp-<release_sha[:12]>` | 日期序號會隨執行日改變 |
| `created_at` | release SHA 的 committer date | 現在時間每次都不同 |
| `created_by_workflow` | workflow 定義在該 SHA 的位置 | run id 屬於收據，不屬於不可變身分 |
| `components[*]` | build 產出或 registry 既有 digest | tag 可被移動 |

同一個 SHA 第二次跑 build 時，四個 image tag 已存在，流程改為**只驗證、不重簽
也不重新 attest**：重新 attest 會產生新的 attestation digest，連帶改掉
`manifest_digest`。`tests/release/test_build_release_handoff.py::
test_rebuilding_the_same_release_reproduces_the_same_manifest_digest` 是這條
性質的回歸測試。

## 供應鏈參照現在指向真的 artifact

Cosign 會把簽章與 CycloneDX SBOM attestation 以 OCI artifact 形式推到 image
digest 旁（`<repo>:sha256-<hex>.sig` / `.att`）。build 階段把這兩個 tag 再解析
回它們各自的 `@sha256:` digest 才寫進 manifest：

- 解析不到就直接讓 build 失敗，而不是產生一份「宣稱有、拿不出來」的 manifest；
- `build_release_handoff.py` 另外要求 `sbom_refs` / `signature_refs` 必須是
  immutable `@sha256:` reference，本地檔案路徑會被拒絕。

這是針對 `ODP-RELEASE-MANIFEST-COSIGN-001` 與 `ODP-RELEASE-MANIFEST-SBOM-001`
的機制面修正。

**操作上的後果**：本次修正之前推上去的 `release-<sha>` tag 沒有 SBOM
attestation。對那些 SHA 重跑 build 階段時，`.att` 解析不到會讓 build 失敗，
而不是產生一份缺少 SBOM 參照的 manifest。要取得完整 handoff 必須用新的
candidate SHA 重新 build——這是刻意的：補 attest 到既有 tag 上會改掉
`manifest_digest`，等於偽造一份「當初就有」的供應鏈證據。

## lease 授權的是 artifact，不是「任意 digest」

deploy 階段的 image reference 來自 workflow input。若 lease 只證明「這個 release
可以部署到 dev」，任何有 dispatch 權限的人都能填入別的 digest。因此
`check_runtime_admission.py` 新增 `--component-image`，把 handoff 的四個
reference 逐一比對 `manifest.components`，不符即拒絕且**不消耗 lease**
（`tests/release/test_runtime_admission.py::
test_a_substituted_digest_is_refused_and_the_lease_survives`）。

## 本目錄的證據

| 檔案 | 內容 |
|---|---|
| `phase-precheck-receipts.json` | 八個情境逐字執行 `check_release_phase.py` 的 argv、exit code、stdout/stderr 與收據 |
| `environment-binding-receipts.json` | 六個情境逐字執行 `check_release_environment.py`，含「未綁定 job 看到的空字串」與「未佈建 environment」 |
| `github-environment-inventory.md` | `gh api` 唯讀盤點：repo 層級 0 筆變數、三個 environment 的核准規則與變數所在層級 |
| `verification-transcript.txt` | 測試與 lint 的逐字輸出與 exit code |

acceptance 要求的三種缺口，各自的逐字證據：

| 缺口 | 情境 | EXIT |
|---|---|---|
| 缺少 artifact | `deploy-phase-without-handoff-is-refused` | 1 |
| 缺少 lease | `deploy-phase-without-lease-is-refused` | 1 |
| 缺少 OIDC | `unbound-build-job-sees-every-variable-empty-and-is-refused` | 1 |

順序性證明：build 無 lease 放行（EXIT=0）、build 帶 lease 拒絕（EXIT=1）、
可變 tag 拒絕（EXIT=1）、分支名稱不是 exact SHA（EXIT=1）；以及 handoff 與
lease 齊備時放行（EXIT=0）。

環境綁定證明：未綁定 job 每個變數都是空字串而被拒（EXIT=1）、只缺兩個變數
仍然被拒且逐一指名（EXIT=1）、`github_environment` 為空即拒（EXIT=1）、
變數齊備時放行且收據不含任何變數值（EXIT=0）。另有兩個 scope 界線證明：
admission 缺共用 lease 狀態即拒、`ODP_CLOUD_RUN_MIGRATION_JOB` 只在 deploy
scope 被要求（build 從不執行 migration job，在 build 要求它會是一道假閘）。

`the-input-gate-no-longer-accepts-an-oidc-verdict` 的 EXIT=2 是 argparse 的
「未知旗標」——舊的 `--oidc-configured` 已無法傳入，這個誤判在介面層就被封死。

## ODP-RELEASE-DISPATCH-ISOLATION-261230：v53 分片診斷（尚未通過）

本輪僅做隔離回歸，不啟用設定、簽發現場租約、部署或重啟。比對版本固定為
`origin/dev` 的 `217a34e073255506252db3f4b9fb00be922f6bf3` 與送審前候選
`36a5c7c4a0787faf3f3466e68df18927b89931f6`；正常合併檢查為 already up to date，
沒有重設既有成果。完整候選的 20 個變更檔均在 canonical `owned_paths` 內。

- 原收據：`41f9e438` 的本機原 runner 為 `-15`／1000.227 秒、無完整 JUnit，結果不明。
- 候選 CI `53297383614/1` 已終止；`orchestrator-other` job `165055417665`
  第 19 步因 15 分鐘 job 上限取消，聚合 `orchestrator` 隨之失敗。該 job 等待約
  158 秒，啟動至測試前約 115 秒，測試步驟實跑約 798 秒。最後的 96% 不能定位卡住的節點；
  產品與 E2E 檢查成功也不能替代這個必要分片。
- 本機兩份固定版本各自從乾淨 detached worktree、獨立空 HOME、空 `ORCH_CONFIG_PATH`
  啟動，先 `uv sync --locked`、`make bootstrap`，使用相同 Python 環境及 byte-identical
  `uv.lock`（SHA256 `24a949b8cfd957651e9eb2ea0d36f786f911ec31e2f9329c5c36eb16ff23dd6c`）。
  選案完全沿 `ci.yml` 的 `orchestrator-other` 與 `not requires_live_env`，未略過案例。
  額外僅有觀測 plugin、每測試 60 秒堆疊及 JUnit／耗時輸出；每個測試程序上限 900 秒，
  不調高 CI 上限。這不是 Ubuntu hosted runner 的完全複本，不能把本機堆疊當作遠端根因。
- 基準首次量測收集 7124 節點，初始化 102.656 秒，完成 1115 節點後在既有
  `test_github_bus.py::MergeGroupReconciliationTests::test_merged_recovery_owner_return_refuses_everything_else`
  尚未結束時達上限；原 runner `wait()` 收到 uv exit 143、915.123 秒（含有界收尾），
  無 JUnit。尚未進入 release 三檔，既不能認列成功，也不能計算未執行檔案的耗時。
  這只證明此本機基準亦超時，不證明遠端原因或候選無退步。

完整逐節點起訖、收集清單、逐檔耗時及原退出收據存於
`/home/lupin/odayplus/.orchestrator/worker-runtime/scratch/pi-20270102T131153Z-ac52f75a/`：
`measure.py`、`shard_probe.py`、`summarize.py`、`base-full/`、`candidate-full/`。
兩版完整分片的原 parent 收據已完成（`full-comparison-receipt.json`）：

| 完整分片 | 收集 | 完成節點 | 初始化秒 | 原 uv exit | 秒（含有界收尾） | JUnit |
| --- | ---: | ---: | ---: | ---: | ---: | --- |
| 基準 `217a34e073` | 7124 | 1115 | 102.656 | 143 | 915.123 | 未產生 |
| 候選 `36a5c7c4` | 7550 | 956 | 18.965 | 143 | 915.181 | 未產生 |

候選停在既有 `test_finalize_repeat_wake.py::test_interrupted_run_keeps_its_existing_retry[failed]`，
同樣尚未進入 release 三檔。兩次都達 900 秒測試程序上限，沒有成功或完整 JUnit；
不得用已完成節點數冒充全組結果，也不能比較兩版未執行部分的順序影響。初始冷／熱載入及
主機負載不同，單次時間差不是因果證明。堆疊觀測分別涉及 Git／GitHub subprocess 等待與
boot recovery 計算；不是前輪本機 github_bus 堆疊的重現，也沒有定位遠端 96% 的節點。

逐檔資料在兩版的 `file-times.tsv`／`summary.json`，以下均僅加總**已完成節點**：

| 檔案 | 基準秒 | 候選秒 |
| --- | ---: | ---: |
| test_dispatch_engine.py | 305.245 | 422.976 |
| test_dispatch_progress.py | 116.405 | 133.650 |
| test_finalize_repeat_wake.py（候選未完） | 52.991 | 96.471 |
| test_github_bus.py（基準未完／候選未進入） | 74.087 | 未執行 |

完整收集差集為候選新增 426、移除 0：integration 新增 336、issuer 新增 45、
`test_release_lease.py` 的共用欄位參數新增 45（`collection-delta.json`）。
完成全分片量測後才另開獨立單檔程序，每次最多兩個（基準／候選各一），使用同一已安裝依賴：

| 單檔 | 基準 | 候選 `36a5c7c4` |
| --- | --- | --- |
| integration | 1570 節點，565.557 秒，exit 0，有 JUnit | 1906 選案／1656 完成，915.093 秒，達上限 exit 143，無 JUnit |
| issuer | 56 節點，10.574 秒，exit 0，有 JUnit | 101 節點，104.450 秒，exit 0，有 JUnit |

integration 中兩版同名的 1570 個已完成節點分別用 528.987／662.811 秒；候選另完成
86 個新增節點、219.433 秒，尚有 250 個新增節點沒有完成收據。這組數據並未排除候選成本，
也不能宣稱基準超時便與本卡無關。原始逐節點比較在 `integration-node-comparison.json`。

### 已接回的測試初始化修正（不是逾時解決證明）

44 個同庫別名、非法 URI、無 prefix 與不同 prefix 設定案例原本一律建立
`two_environments` 的完整多提交 Git／remote／store fixture，即使其斷言只應走設定拒絕。
改沿既有 `harness`、`default_entry` 與正式 `process_release_lease_issuance`，拒絕案例要求
store 開啟即失敗，Secret／dispatch 呼叫清單保持空，保留看板、活動、工作目錄、設定及
工作區證據不變斷言；不同合法 prefix 正例及全部參數、節點名稱均保留。
需要固定提交或真實 ref 交錯的案例仍使用原 `two_environments`，沒有 mock 掉那些來源檢查。

修後乾淨程序 `uri-fast/`：44 passed、0 skipped、exit 0、24.09 秒（含收集），有 JUnit；
Ruff／diff check 通過。可與舊單檔實際完成的 41 個同名節點對照：節點時間由
115.022 秒降至 3.843 秒（不含收集；負載不同，非保證加速比）。其餘三個舊節點無完成時間，
不補造數字。修後另以乾淨程序 `new-priority/` 回驗 38 passed、0 skipped、exit 0、
59.97 秒，有 JUnit：包括 issued CAS 後才故障、雙入口重疊恢復原租約一次、撤回／拒絕零新增、
反向正常 writer CAS、最後授權與 create 共鎖、原始啟動宣告、環境交錯與映射正例。
這只是移除已量到的昂貴初始化及指定回歸，尚未以新候選重跑完整正式分片。

`followup.py` 的兩版 reconciliation、相鄰 `test_release_lease.py`／
`test_role_provider_policy.py` 及候選 dispatch-progress 原 parent 收據仍待確認；
它們使用的是**修前**固定候選 `36a5c7c4`，不能當作上述修正後版本的完整回歸。
完整流程尚未到達這些檔案，跨檔順序與環境還原比較仍未完成。

交回共用 CI owner 的單一分配建議（未實作、未證明足夠）：把既有
`test_dispatch_engine.py`、`test_github_bus.py` 及 release 的 integration／issuer／
reconciliation 五檔各給一個互斥分片，原 residual 排除這五檔；必要檢查名稱、15 分鐘上限、
marker 與選案聯集不變，由原 union/no-duplicate 契約驗證。剩餘分片包含
worktree-authority，沒有其本輪完成耗時，不能因 96% 就推定需修改該檔。
`ODP-CI-FULL-AFTER-REVIEW-261227` 仍唯一寫入 `ci.yml` 及分片契約，#2259 唯一處理
bus／transport 配對測試。本卡不提高 timeout、不略過、不另建 CI 判定。
正式分片與同版必要 CI 尚未通過，因此此處不是送審、核准或完成證明。

## 這次**沒有**證明的事

以下需要真實雲端執行，本 task 不宣稱已完成，也沒有產生任何部署收據：

1. 沒有實際跑過 `Runtime Release` 的 build 階段，因此沒有真實的 image digest、
   Cosign 簽章或 SBOM attestation 被推送。`docs/evidence/gates/RELEASE_MANIFEST.json`
   仍維持 `blocked`，本 task 沒有改寫它——沒有實際 build 就把它改成 `ready`
   會是憑空放行。
2. `ODP-RELEASE-MANIFEST-WORKFLOW-001`（缺少對應 candidate SHA 的 workflow run）
   要等第一次真正的 build dispatch 才會關閉。
3. 未驗證 `cosign attest` 在此 Artifact Registry 的實際權限；缺權限時 build 會
   fail closed，不會產生半套 handoff。
4. GitHub `staging` / `production` environment 的 vars、secrets 與 required
   reviewers 仍屬 `ODP-GITHUB-GCP-ENV-BOOTSTRAP-001` 的範圍。
5. `dev-build` / `staging-build` / `production-build` 三個 environment 尚未
   建立。本 task 只改 repository 內的檔案，沒有變更 GitHub repository 設定。
   在它們被佈建之前，build 階段會 fail closed（見上節）；那是設計行為，
   但也代表**第一次真實 build dispatch 必須等佈建完成**。

## 已知未關閉的接點：`release_sha` 與 `candidate_sha` 的分離

deploy dispatch 的 `release_sha` 是 workflow checkout 的 commit，admission 由此
讀取 `docs/evidence/gates/RELEASE_MANIFEST.json`。但那份 manifest 記錄的是
**build 當下**的 candidate SHA——manifest 內含由該 commit 建出的 image digest，
所以它不可能被 commit 在那個 commit 上。因此 deploy 階段的 `release_sha` 必然是
candidate 的後代（evidence-only commit），這正是
`check_release_gate_registry.check_candidate_ancestry` 既有設計所允許的形狀。

尚未處理的是：`deploy` job 目前把 `ODAY_RELEASE_SHA` 設成 `inputs.release_sha`，
也就是 evidence commit，而不是 image 實際建出的 candidate SHA。兩者在
`deploy_cloud_run_waji.sh` 的 `--expected-sha` 與 Cloud Run label 上會出現語意
落差。

本 task 刻意不動它，理由是它需要新增一個獨立的 `candidate_sha` input 並重新定義
`check_runtime_admission.py --sha` 的語意，屬於
`ODP-RUNTIME-RELEASE-SINGLE-PATH-001`（唯一管線整合）的介面決策，不應由
build/admission 順序修正順手改掉。這裡明確記錄，避免它在第一次真實 deploy
dispatch 時才被發現。

## 相關檔案

- `.github/workflows/deploy-dev.yml`
- `delivery_toolchain/release/check_release_phase.py`
- `delivery_toolchain/release/check_release_environment.py`
- `delivery_toolchain/release/build_release_handoff.py`
- `delivery_toolchain/release/check_runtime_admission.py`
- `delivery_toolchain/release/release_manifest.py`
- `tests/ops/test_deploy_workflow_contract.py`
- `tests/release/test_release_phase_precheck.py`
- `tests/release/test_release_environment_precheck.py`
- `tests/release/test_build_release_handoff.py`
- `tests/release/test_runtime_admission.py`
