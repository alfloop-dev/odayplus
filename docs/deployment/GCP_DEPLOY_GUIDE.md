# GCP Cloud Run Deployment Reference Guide

This document defines the configuration model, variable scopes, environment protection rules, and credentials required for the automated deployment of ODay Plus API, Web, and background jobs to GCP Cloud Run via the unified Runtime Release GitHub Actions workflow (`.github/workflows/deploy-dev.yml`).

---

## 1. Environment Topology & Protection Matrix

The ODay Plus delivery lifecycle uses three GitHub deployment environments, each with specific protection boundaries:

| Environment | Purpose | Lifecycle | Protection Rule | Required Reviewers |
|---|---|---|---|---|
| `dev` | Continuous integration, contract verification, live E2E | Permanent | None (automated CI/CD deploy on `dev` merge) | N/A |
| `staging` | Ephemeral release rehearsal (migration, E2E, rollback drill) | Per-release ephemeral (auto-cleanup / 24h TTL) | `required_reviewers` | `Alien-alfaloop`, `ajoe734` |
| `production` | Blue-green serving (0% green smoke → 100% traffic switch) | Permanent | `required_reviewers` | `Alien-alfaloop`, `ajoe734` |

### GitHub Environment Reviewer Governance
- **Dev continuous deployment**: successful protected dev push CI dispatches
  `Runtime Release` with `phase=auto`. Build, dev-only admission and the existing
  live deploy/validation run automatically. Dev uses verified exact-SHA CI and
  immutable artifacts instead of a new human lease for each update. This replaces
  the former per-candidate human dev release process; it does not grant staging
  or production authority. See [automatic dev updates](ENVIRONMENTS.md#automatic-dev-updates).
- **Staging & Production Review Rules**: Both environments require explicit review approval by authorized human operators before deployment jobs execute.
- **Audited Reviewers**:
  - `Alien-alfaloop` (ID: `122770408`)
  - `ajoe734` (ID: `169176954`)
- **Self-Review Prevention**: Can be configured per compliance policy. Live audit receipts are preserved in [`docs/evidence/runtime/ODP-GITHUB-GCP-ENV-BOOTSTRAP-001/github-environments-audit.json`](../evidence/runtime/ODP-GITHUB-GCP-ENV-BOOTSTRAP-001/github-environments-audit.json).

---

## 2. Authentication Configuration (WIF Only)

All deployment and build environments strictly require **Workload Identity Federation (WIF)**. Long-lived service account keys (`GCP_SA_KEY`) are prohibited by security policy, and no `GCP_SA_KEY` fallback path exists in `.github/workflows/deploy-dev.yml` or `product_ops/deployment/deploy_cloud_run_waji.sh`.

### Keyless WIF Parameters (GitHub Variables)

| Variable Name | Scope | Description | Canonical Value |
|---|---|---|---|
| `GCP_WORKLOAD_IDENTITY_PROVIDER` | Environment / Repo | Full resource name of the Workload Identity Provider. | `projects/767864276141/locations/global/workloadIdentityPools/github-actions/providers/odayplus` |
| `GCP_SERVICE_ACCOUNT` | Environment / Repo | The deployment service account email to impersonate. | `github-deployer@odayplus-runtime-20260825.iam.gserviceaccount.com` |

### IAM Workload Identity Binding
The deployer service account binds `roles/iam.workloadIdentityUser` to the GitHub repository subject set:
```text
principalSet://iam.googleapis.com/projects/767864276141/locations/global/workloadIdentityPools/github-actions/attribute.repository/alfloop-dev/odayplus
```

---

## 3. Required Environment Variables & Secret References

The deployment pipeline is configured via GitHub Environment Variables and Secret Manager Secret References. If required configurations are missing, the pipeline will fail-closed immediately.

### 3.1 Target GCP Environment Variables

| Variable Name | Scope | Description | Example Value (`dev` / `staging`) |
|---|---|---|---|
| `GCP_PROJECT_ID` | Environment | GCP Project ID where resources are deployed. | `odayplus-runtime-20260825` |
| `GCP_REGION` | Environment | GCP target deployment region. | `asia-east1` |
| `GCP_AR_REPO` | Environment | GCP Artifact Registry Docker repository name. | `oday-plus-dev` |
| `GCP_CLOUD_SQL_INSTANCE` | Environment | Cloud SQL instance connection string. | `odayplus-runtime-20260825:asia-east1:oday-dev-sql` |
| `ODP_CLOUD_RUN_API_SERVICE` | Environment | API Cloud Run service name. | `oday-api` |
| `ODP_CLOUD_RUN_WEB_SERVICE` | Environment | Web Cloud Run service name. | `oday-web` |
| `ODP_CLOUD_RUN_MIGRATION_JOB` | Environment | Migration Cloud Run Job name. | `oday-migration` |
| `ODP_CLOUD_RUN_WORKER_JOB` | Environment | Worker Cloud Run Job name. | `oday-worker` |
| `ODP_CLOUD_RUN_SCHEDULER_JOB` | Environment | Scheduler Cloud Run Job name. | `oday-scheduler` |
| `ODP_FORECAST_ENGINE` | Environment | Time-series forecasting engine. | `statsforecast` |
| `ODP_FORECAST_MODEL` | Environment | Default forecasting model. | `seasonal_naive` |
| `ODP_AUTH_MODE` | Environment | Authoritative authentication mode. Password-first `local` is the default and needs no Google OAuth client; `oidc` additionally requires the OIDC variables below. | *(unset)* / `oidc` |
| `ODP_WEB_BASE_URL` | Environment | Canonical HTTPS web origin backing cookies, CSRF, and redirects. Required in **both** auth modes; the Web runtime fails closed without it in production. | `https://oday-web-dev.example.run.app` |
| `ODP_STAGING_TERRAFORM_STATE_BUCKET` | Environment (`staging`) | Dedicated protected GCS bucket for Terraform remote backend state/lock. Strictly separated from recovery bundle storage. | `odayplus-staging-tfstate-asia-east1` |
| `ODP_STAGING_RECOVERY_BUNDLE_BUCKET` | Environment (`staging`) | Dedicated protected GCS bucket for release recovery bundles (tfvars, inventory, lifecycle markers, output handoff). Strictly separated from Terraform state bucket; missing or identical bucket fails closed. | `odayplus-staging-recovery-asia-east1` |
| `ODP_STAGING_VPC_NETWORK` | Environment (`staging`) | Foundation VPC network name for staging ephemeral resources. | `oday-staging-vpc` |
| `ODP_STAGING_VPC_SUBNETWORK` | Environment (`staging`) | Foundation VPC subnetwork name for staging ephemeral resources. | `oday-staging-subnet` |
| `ODP_STAGING_KMS_KEY_ID` | Environment (`staging`) | Customer Managed Encryption Key (CMEK) resource ID for staging data protection. | `projects/.../locations/asia-east1/keyRings/.../cryptoKeys/...` |
| `ODP_STAGING_DEPLOYER_SERVICE_ACCOUNT` | Environment (`staging`) | Deployer service account email for staging foundation Terraform execution. | `github-deployer@odayplus-runtime-20260825.iam.gserviceaccount.com` |

#### Published data product binding (API, optional)

The API reads the data platform's published EMGI data products from a Cloud
Storage bucket that `deploy_cloud_run_waji.sh` mounts read-only into the API
service. The deployment knows no default location: take all three values from
the data platform's own publication configuration.

| Variable Name | Scope | Description |
|---|---|---|
| `ODAY_PUBLISHED_PRODUCTS_BUCKET` | Environment | Bare name of the bucket the platform publishes to (no `gs://`). |
| `ODAY_PUBLISHED_PRODUCTS_PREFIX` | Environment | Object prefix inside that bucket under which `index/` and `documents/` live, without leading or trailing slash. |
| `ODAY_PUBLISHED_PRODUCTS_ROOT` | Environment | Absolute mount path in the API container. Also the runtime variable the API reads. Not under `/dev`, `/proc`, `/sys`, `/app` or `/cloudsql`. |

- **None set**: nothing is mounted, and market intelligence keeps answering
  `503 MARKET_INTELLIGENCE_PRODUCTION_BINDING_REQUIRED`. Unsetting all three
  after a bound release removes the mount at the next deployment.
- **Some set, or a value unusable**: the preflight fails with
  `config:published_products_binding` and names the variables, before any build
  or Cloud Run change.
- **All set**: after the API candidate is deployed, the
  `published-products-binding` check reads the service back and stops the
  release unless the configured bucket is mounted read-only at exactly the path
  the API was given.

Prerequisites this pipeline does not create or verify: the runtime service
account (`ODP_CLOUD_RUN_RUNTIME_SERVICE_ACCOUNT`) needs
`roles/storage.objectViewer` on the bucket, and the platform must publish under
the ODay tenant ID. Without bucket access Cloud Run cannot mount the volume, so
the API candidate does not start and the release fails.

The mount disables Cloud Storage FUSE metadata caching
(`metadata-cache-ttl-secs=0`), because its 60-second default would delay seeing
a retracted publication. `staging` is created by `staging_lifecycle.py`, not by
this script, and does not mount the store.

#### Authentication mode resolution

`ODP_AUTH_MODE` is the single input that decides whether OIDC is deployed. The
release script, the fail-closed preflight, the Web runtime, and the API's own
auth boundary all read it through the same resolver
(`product_ops/deployment/auth_mode.sh` and its Python half,
`shared/auth/mode.py`), so a revision can never be built with the OIDC client
secret bound but the issuer missing, or the reverse. Resolution order, first
match wins:

1. `ODP_AUTH_MODE` — `local` or `oidc`.
2. `ODP_AUTH_OIDC_ENABLED` — legacy boolean alias, kept so environments that
   only ever set the flag keep deploying unchanged.
3. `ODP_WEB_OIDC_ISSUER` — a configured issuer keeps a pre-contract environment
   on OIDC until it opts into an explicit mode. The API process never receives
   that variable, so its boundary reads `ODP_AUTH_OIDC_ISSUER` as the
   equivalent pre-contract signal.
4. Otherwise `local`.

The API is sent the *resolved* `ODP_AUTH_MODE`, not the raw operator inputs, and
the legacy alias is deliberately not forwarded to it: one authoritative value
cannot arrive split. In `local` mode the boundary discards the OIDC issuer,
audiences, and JWKS URI outright and refuses OIDC-issued tokens with
`issuer_mismatch`, so an environment that switches to password-first stops
trusting OIDC identities even while its previous OIDC variables are still set.
An invalid or self-contradicting mode disables the OIDC provider rather than
guessing at one.

Setting `ODP_AUTH_MODE` and `ODP_AUTH_OIDC_ENABLED` to disagreeing values is a
split configuration and fails the preflight rather than deploying either half.
In `oidc` mode `ODP_WEB_OIDC_ISSUER`, `ODP_WEB_OIDC_CLIENT_ID`, and
`ODP_WEB_OIDC_CLIENT_SECRET_SECRET` must all be present.

Both halves of the resolver read their inputs the same way, because "one
resolver" is otherwise only true on the happy path:

* **Normalisation.** `ODP_AUTH_MODE` and `ODP_AUTH_OIDC_ENABLED` are trimmed and
  lower-cased before they are compared, so `LOCAL`, ` local `, and `local` are
  one input, and `TRUE` is the same flag as `true`.
* **Placeholder values.** A variable whose value is empty or is only a
  placeholder token (`changeme`, `dummy`, `example`, `fixture`, `mock`,
  `placeholder`, `seed`, `todo`, …) counts as unconfigured everywhere. A
  placeholder `ODP_WEB_OIDC_ISSUER` therefore does not switch a pre-contract
  environment to OIDC, and it does not satisfy `oidc` mode either.

`ODP_AUTH_ISSUER`, `ODP_AUTH_AUDIENCES`, and `ODP_AUTH_JWKS_URI` stay required
in **both** modes: they also verify the Cloud Run service-identity token that
the deployment smoke stage mints, so they are not OIDC-only inputs. These are
the **migration aliases**; true runtime env separation is now provided by:

- `ODP_AUTH_SERVICE_ISSUER`, `ODP_AUTH_SERVICE_JWKS_URI`,
  `ODP_AUTH_SERVICE_AUDIENCES` — always injected, carry the Cloud Run
  service-identity provider (typically `https://accounts.google.com`).
- `ODP_AUTH_OIDC_ISSUER`, `ODP_AUTH_OIDC_JWKS_URI`,
  `ODP_AUTH_OIDC_AUDIENCES` — injected only when `auth_mode = "oidc"`;
  empty strings in `local` mode.

The API boundary's `config_from_env` prioritises the separated vars and falls
back to the legacy globals when they are absent, so both pre-contract
(legacy-only) and post-contract (separated) deployments work. The separated
vars prevent the reopen #5 defect where an OIDC token matched the service
path because both shared `ODP_AUTH_ISSUER`.

#### Service identities must be declared in `ODP_AUTH_PRINCIPAL_MAP`

A token that verifies against the service issuer proves *who* the caller is.
It never proves *what* the caller may do. Per the auth contract §4.4 and
ADR-0003, the roles and scope of a service identity come from
`ODP_AUTH_PRINCIPAL_MAP` (bound from `ODP_AUTH_PRINCIPAL_MAP_SECRET`) alone —
the boundary ignores any `roles`, `tenant_id`, or scope claims carried in the
token itself.

The practical consequence for operators: **a service account that is not a key
in `ODP_AUTH_PRINCIPAL_MAP` cannot authenticate at all.** The boundary fails
closed with `unknown_service` (HTTP 401) rather than admitting the caller with
whatever privileges its token asserts. When adding a new service-to-service
caller, or when the deployment smoke stage starts returning 401, add the
service account's `sub` (or its verified `email`) to the principal-map secret
and redeploy.

For a GCP service account the `email` key is normally the one you want. The
smoke token is minted with `gcloud auth print-identity-token
--impersonate-service-account=... --include-email`, and Google puts an opaque
**numeric** unique id in `sub` while the service-account address travels in
`email` with `email_verified: true`. In `oidc` mode the service and OIDC
issuers are both `https://accounts.google.com`, so the boundary first probes
the principal map by `sub`; when that misses it runs the *full* service
verification (signature, issuer, audience, `iat`/`nbf`/`exp`) and only then
looks the caller up by its verified `email`. An unverified `email`, or one
that is not a principal-map key, is never an identity fact: the token falls
through to the OIDC identity-store lookup and is rejected as
`federated_identity_not_linked`.

This gate closes a real bypass. Under the deployed shape both
`ODP_AUTH_ISSUER` and `ODP_AUTH_SERVICE_ISSUER` are
`https://accounts.google.com`, and in `local` mode the OIDC path is off, so any
token signed by a trusted key fell through to the service path. Without the
gate that path read `roles` straight off the token, so an unlinked token
claiming `roles: ["platform_admin"]` and an attacker-chosen `tenant_id` was
authenticated as a platform admin.

### 3.2 Secret Reference Governance (Zero Plaintext Secrets in GitHub)

Secrets are never stored as plaintext strings in GitHub repository settings or workflow files. GitHub Environment Variables hold only the Secret Manager secret name/reference (`<secret-name>:latest`):

| Variable Name | Secret Manager Secret Name | Secret Purpose |
|---|---|---|
| `ODAY_DATABASE_URL_SECRET` | `oday-plus-dev-api-database-url-pg16` | PostgreSQL connection string (`postgresql://...`); bound to API, Web, worker, scheduler, and migration |
| `ODP_AUTH_PRINCIPAL_MAP_SECRET` | `oday-plus-dev-auth-principal-map` | Subject & SA email to RBAC role mappings JSON |
| `ODP_WEB_SESSION_SECRET_SECRET` | `oday-plus-dev-web-session-secret` | Web application session signing key |
| `ODP_IDENTITY_TOKEN_SIGNING_KEY_SECRET` | `oday-plus-dev-identity-token-signing-key` | Shared Web/API local access-token signing key; bind the same pinned version to both services |
| `ODP_WEB_OIDC_CLIENT_SECRET_SECRET` | `oday-plus-dev-web-oidc-client-secret` | Google OAuth Web client secret (**required only in `oidc` mode**; never bound to Cloud Run in `local` mode) |

---

## 4. Fail-Closed Mechanics & Human Authority Prerequisites

### Current Project Baseline (`odayplus-runtime-20260825`)
The active shared non-production runtime project is `odayplus-runtime-20260825`. Legacy projects (`alfaloop-data-project`, `alfaloop-data-project-2`) and their service accounts, Cloud SQL instances, buckets, and OAuth clients are deprecated and must not be used as fallback. If target project resources are missing, deployment aborts immediately.

### Third-Party Provider Gate
Third-party external providers are disabled by default. The active provider list is empty, provider credentials are not provisioned, and default-deny egress is enforced. External provider enablement requires explicit source approval receipts.

### Human Authority Prerequisites for Production
In accordance with Rollout Plan §16, Auto-Workers must **fail-closed** and not invent fictitious or placeholder configurations for production. Live production deployment is blocked until human operators provision:
1. **Dedicated Production GCP Project & Region**: Project creation, billing, and resource naming signoff.
2. **Production WIF & Service Accounts**: Workload Identity Pool provider mapping and production runtime/deployer SAs.
3. **Production Cloud SQL & Secrets**: Dedicated production database instance and populated Secret Manager secrets.
4. **Production Web OAuth Client & Domains**: Google Auth Platform client with production authorized redirect URIs and custom domain URLs (`ODP_PROD_DEPLOY_URL`, `ODP_PROD_API_URL`).
5. **Production Operations Policy**: Watch window duration, SLO error/latency rollback thresholds, and on-call operator assignment.

---

## 5. Deployment Process Details

1. **Build Once (`build` job)**:
   - Container images for API (`infra/docker/api.Dockerfile`), Worker (`infra/docker/worker.Dockerfile`), Scheduler (`infra/docker/scheduler.Dockerfile`), and Web (`infra/docker/web.Dockerfile`) are built for `linux/amd64` using the exact release SHA.
   - Images are pushed to Artifact Registry: `${GCP_REGION}-docker.pkg.dev/${GCP_PROJECT_ID}/${GCP_AR_REPO}/<service>:release-<sha>`
   - The job resolves each pushed tag to its immutable `repo/service@sha256:<64-hex>` reference and publishes the four-reference handoff artifact `runtime-release-images-<sha>`.
   - Images are signed with Cosign and verified against OCI signatures.
   - Secret scan, SAST (Bandit), SBOM generation, and baseline E2E backup/restore proofs run in the build stage.

2. **Deploy-by-Digest (`deploy` job)**:
   - The first environment dispatch leaves `api_image`, `web_image`, `worker_image`, and `scheduler_image` empty so the build job runs. Staging and production dispatches must pass all four exact references from the handoff artifact; supplying only some, a mutable tag, or a different reference is rejected before admission.
   - When the handoff is supplied, the build job is skipped and the deploy job passes those exact digest references to Cloud Run. The deploy script rejects tags in this mode and never rebuilds.
   - For `dev`: Deploys API/Web services, Migration/Worker/Scheduler jobs, updates scheduler triggers, and runs live E2E acceptance gate.
   - For `staging`: 透過 `product_ops/deployment/staging_lifecycle.py create` 建立短生命週期 release-scoped 隔離資源（DB、Bucket、Tenant、Service Accounts、Cloud Run Services/Jobs、Paused 排程），並將 Terraform output handoff 作為唯一 runtime authority；`staging_lifecycle.py verify` 執行 9 階段完整演練（Migration compatibility, snapshot materialization, authenticated smoke, worker idempotency, scheduler one-shot, backup/restore drill, real rollback target switch/health/restore, controlled-VPC public-egress deny probe, external providers disabled），五個 Cloud Run release resources 均以 `ALL_TRAFFIC` 經受控 VPC，並以 live readback 證明 public canary 被拒絕。成功 closeout 後由同一 workflow 的獨立 `environment: staging` closeout job 先讀取並驗證 production watch receipt（同 candidate/manifest/release），再以 staging WIF 精確 cleanup；失敗時僅在 create state、ownership inventory 與 lifecycle marker 可讀時執行 `staging_lifecycle.py hold`，依 TTL（24h）保留供除錯。
   - For `production`: `deploy_cloud_run_waji.sh` deploys tagged green revisions, runs candidate smoke and one-shot Jobs, then promotes API/Web through `cloud_run_release_traffic.sh`. The manual `bluegreen_release.py` CLI calls that same mutation owner. Scheduler targets use release-scoped `jobs/{job}:run` URIs and separate immutable worker/scheduler images, with `{}` bodies. Triggers stay PAUSED until the live gate and same-release Jobs receipts pass fresh Job/execution/trigger readback; previous PAUSED triggers stay paused. A new trigger defaults to PAUSED (`ODP_NEW_SCHEDULER_STATE=ENABLED` explicitly enables first-create scheduling after those gates). Production captures portable traffic, Scheduler settings/state and old immutable Job bindings before mutation; manual rollback restores those snapshots.

3. **Automated Smoke Checks & Receipts**:
   - Verify API authenticated health checks with release-scoped least-privilege identity.
   - Verify Web operator console loads and authentication flows succeed.
   - Redacted JSON validation receipts are published as workflow artifacts (`runtime-release-${environment}-validation`).

### 5.1 Migration 前的排程暫停與舊執行等待（`dev`、`production`）

`deploy_cloud_run_waji.sh` 在既有環境依下列順序執行，避免舊版 scheduler／worker 在 migration 期間讀寫資料庫：

1. 記錄 API／Web 流量與兩個 Cloud Scheduler 觸發器的快照（目標、設定、`ENABLED`／`PAUSED` 狀態），並啟用失敗還原。
2. 部署 migration candidate Job（只建立，不執行）。
3. 暫停 scheduler 與 worker 觸發器，讀回 `PAUSED` 才繼續。
4. 從快照取得觸發器原本指向的 Job，等待其執行中的 execution 結束。須連續兩次（間隔 30 秒）都查無執行中的 execution，以涵蓋暫停前一刻才觸發的執行。
5. 執行 migration 與相容性檢查，接著部署 API、scheduler、worker candidate，執行 egress probe 與 one-shot Jobs。
6. 發布驗證全部通過後，觸發器改指新 Job，並回到原本的 `ENABLED` 或 `PAUSED` 狀態。

首次部署沒有觸發器，第 3、4 步直接通過。

- **等待上限 3900 秒**：一次 execution 最長為 `task-timeout ×（1 + max-retries）`。worker Job 是 900 秒 × 4 = 3600 秒，scheduler Job 是 600 秒，兩者同時等待，取較長者再加 300 秒容器啟動時間。調整 Job 的 timeout 或重試次數時，必須同步調整 `OLD_EXECUTION_WAIT_SECONDS`。
- **逾時或查詢失敗**：不執行 migration，以非零狀態結束，並依快照還原觸發器。流程不會取消執行中的 execution，也不要求工作佇列為空。
- **暫停後任一步驟失敗**：依快照還原觸發器的目標與狀態；原本就是 `PAUSED` 的觸發器不會被啟用。

**對操作的影響**

- 觸發器的暫停期間涵蓋舊執行等待、migration、candidate 部署與驗證，比先前更長。這段期間不會有定時的排程與 worker 執行，工作會留在佇列中，待新版觸發器恢復後處理。有長時間執行的舊 worker 時，單是等待就可能超過一小時。
- 舊版 API 在切換流量前仍持續服務，**仍可能送入新工作**。暫停觸發器只會停止定時執行，不會停止入列，因此 migration 仍必須與舊版 API 相容，由相容性檢查把關。
- **暫停期間取消 workflow 會自動還原觸發器**，但這次發版不會完成，處理方式見下方「取消或中斷後的還原」。
- GitHub 部署 job 沒有另設時限，適用預設的 360 分鐘，足以容納上述等待。`provision_dev_smoke.py` 的前景 rollout 上限則是 7200 秒，若舊執行等到接近上限，剩餘時間可能不足；請先確認沒有長時間執行的舊 worker 再啟動。

**取消或中斷後的還原**

GitHub 取消時只對步驟最外層的 shell 送 SIGINT，7.5 秒後送 SIGTERM，再過 2.5 秒強制終止；底下的部署腳本可能只還原到一半，也可能仍在執行。取消後的收尾步驟合計最多 5 分鐘。因此還原分兩層，共用同一套還原函式：

1. 部署腳本收到 SIGINT／SIGTERM 時，以 130／143 結束，並執行與一般失敗相同的還原（API／Web 流量、觸發器、首次部署清理）。
2. `Restore Cloud Scheduler triggers after an interrupted release` 步驟在部署步驟失敗或取消後執行。它先停止仍在執行的部署腳本，再依同一次執行的紀錄補完觸發器還原。已提交或已還原的發版不會再變更，重複執行結果相同。

紀錄放在 runner 暫存目錄（`ODP_SCHEDULER_RECOVERY_DIR`），內容是觸發器快照、migration Job 名稱、部署腳本的程序識別與目前階段；不含憑證，也不會上傳為 artifact。

還原前若 migration 已開始但未確認完成，會先查它的 execution。**仍在執行或查不到狀態時，觸發器維持 `PAUSED`，步驟以失敗結束**，並列出需人工處理的觸發器。這時請依序處理：

1. 確認 migration Job 的 execution 已結束。
2. 依該次執行開始前的狀態還原觸發器的目標與狀態；原本是 `PAUSED` 的不要啟用。該步驟的 log 會印出每個觸發器原本的狀態與目標；runner 上的紀錄會隨 job 結束刪除。production 另有 `production-bluegreen-prerelease-state-*` artifact 保存完整快照。
3. 還原後才可再次發版。否則下一次發版會把 `PAUSED` 記錄成原始狀態，成功後也不會啟用觸發器。

收尾步驟只處理觸發器。部署腳本若遭強制終止而未完成自己的還原，請另外確認 API／Web 流量。runner 本身失聯時兩層都不會執行，也需依上述步驟人工處理。

在 GitHub 以外執行腳本時沒有收尾步驟，紀錄會寫入腳本輸出的暫存目錄，觸發器未還原時會保留。以相同環境變數執行下列命令即可補完：

```bash
source product_ops/deployment/cloud_run_release_traffic.sh
finalize_release_scheduler_triggers <紀錄目錄>
```

Staging 的 Terraform state 與 recovery bundle 必須使用嚴格隔離的受保護 GCS bucket：
- **Terraform state backend**：必須使用專屬受保護 GCS bucket（`ODP_STAGING_TERRAFORM_STATE_BUCKET`），prefix 固定包含完整 release id（`oday-plus/ephemeral-staging/<release_id>`）；state 內含 generated credentials，僅供 Terraform state/lock 使用，禁止寫入 recovery sidecar 或其他非 state 物件。
- **Recovery Bundle 儲存**：`create` 產生的 tfvars/inventory/lifecycle sidecar 與 output handoff 必須寫入獨立受治理的受保護非 state GCS bucket（`ODP_STAGING_RECOVERY_BUNDLE_BUCKET`），路徑為 `gs://${ODP_STAGING_RECOVERY_BUNDLE_BUCKET}/oday-plus/ephemeral-staging/<release_id>/bundle`，供 failure hold、orphan recovery 及 production closeout 使用。若未設定或與 state bucket 相同時一律 fail-closed，嚴禁混用或 fallback 至 state/snapshot/model/lease bucket。

Staging 驗證成功後不立即 cleanup；必須先驗證 production watch-window durable closeout receipt，再由同一 lifecycle cleanup 以 exact release labels 執行銷毀。

---

## 6. Audit & Evidence Receipts

Live configuration readbacks and proof artifacts for environment bootstrap are preserved under [`docs/evidence/runtime/ODP-GITHUB-GCP-ENV-BOOTSTRAP-001/`](../evidence/runtime/ODP-GITHUB-GCP-ENV-BOOTSTRAP-001/):
- `github-environments-audit.json`: Environment protection rules and reviewer user IDs.
- `github-variables-audit.json`: Redacted audit of environment variables across `dev`, `staging`, and `production`.
- `gcp-wif-iam-audit.json`: GCP WIF provider, IAM policy, and Secret Manager references.
- `production-authority-prerequisites.json`: Human authority blocking condition checklist.
