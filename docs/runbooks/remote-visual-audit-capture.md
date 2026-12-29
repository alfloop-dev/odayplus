# 遠端視覺稽核擷取工具操作手冊

本工具（`delivery_toolchain/e2e/capture_visual_audit.mjs`）用於登入目標營運後台、擷取必要路由與寬度的截圖，並產生可直接交給 `delivery_toolchain/e2e/build_visual_approval_receipt.py` 消費的原始稽核 JSON（預設檔名 `staging-business-visual-audit.json`）。

- 關聯任務：`DEV-FIX-3F344776F177BD21`（工具開發與本機虛構資料驗證）、`DEV-FIX-DAF532629D6188AB`（CI `visual-audit-capture` 分組接線）、`DEV-FIX-8D6A3B5A1BF34458`（手冊測試指令與 CI 分組說明同步）、`DEV-FIX-EE3D05FD80DCDF99`（staging 公開網域登入驗證回歸與正式視覺收證入口／版本／環境獨占／未驗證部署證據界線補齊）
- 接回主卡：`ODP-P10-REMOTE-VISUAL-APPROVAL-001`（PR `#2037` 不動；Staging 實際重拍、版本讀回、可讀 intake 案件確認、VDC-005 與正式視覺結論仍屬原卡）
- 路由與寬度單一來源：直接自 `delivery_toolchain/e2e/check_product_grade_ci_gates.py` 讀取 `REQUIRED_VISUAL_ROUTES`、`REQUIRED_VISUAL_VIEWPORTS` 與 `DATA_DEPENDENT_VISUAL_ROUTES`，不另存第二份清單。

## 前置需求

- Node.js >= 20、既有 `@playwright/test` 與 Chromium 瀏覽器
- Python 3（讀取 `check_product_grade_ci_gates.py` 契約常數與執行收據腳本）
- 安裝方式（沿用既有 bootstrap，不新增套件）：

```bash
make product-e2e-bootstrap
# 或依 CI visual-audit-capture 分組安裝依賴與 Chromium（含系統相依庫）：
uv sync && npm ci && npx playwright install --with-deps chromium
uv run python delivery_toolchain/e2e/check_chromium_prerequisites.py
```

## 環境變數

| 變數名稱 | 必填 | 說明 |
| --- | --- | --- |
| `ODP_VISUAL_AUDIT_USERNAME` | 是 | 透過 `/login` 正式表單登入的帳號；禁止經命令列參數傳入 |
| `ODP_VISUAL_AUDIT_PASSWORD` | 是 | 透過 `/login` 正式表單登入的密碼；禁止經命令列參數傳入 |

安全規則：

- 帳號密碼不會寫入 stdout、stderr、錯誤訊息、原始稽核 JSON（含遞迴遮蔽 `release_identity.body` 等 JSON 回應內容）或收據 JSON。
- 工具明確拒絕 `--username`、`--password`、`--user`、`--pass`、`--roles`、`--role` 等命令列參數，也不接受含內嵌帳密的 `--base-url`。
- 只讀防護會在送出 `/login` 表單**前**即啟用，僅放行一次同源 `POST /login` 與所有 `GET`、`HEAD`、`OPTIONS` 請求；登入落地頁載入或後續畫面擷取期間若出現任何非 `GET`／`HEAD`／`OPTIONS` 寫入請求，會立即攔截（不送達伺服器）並失敗退出（exit `3`，不寫入檔案）。注意：此防護**不**攔截 `GET` 請求（包含 `GET /auth/logout`）。
- 角色一律取自登入後的伺服器回應 `GET /api/v1/auth/principal`；`/login` 登入表單完成後會先導向並載入預設落地頁（例如 `/operator`），一旦讀回角色含 `platform_admin`，工具立即拒絕（exit `4`），不再探測後續端點、不擷取任何視覺路由、不產生稽核 JSON 與截圖。
- 可讀 intake 案件探索會直接查詢唯讀清單端點（`GET /api/v1/intakes?page_size=25` 與 `GET /api/v1/canonical-intakes?page_size=25`），不再只依賴 `<a href>`；若清單讀取失敗則明確失敗退出（exit `3`），絕不記為空清單或誤發 N/A 豁免。探索結果會保留案件來源：正式（`canonical`）案件以 `/intake/<id>?intakeKind=canonical` 擷取，舊版（`operator`）案件維持 `/intake/<id>`；兩者同時存在時優先選取正式案件，且 DOM 補充來源不得將正式案件降級加回無參數 `/intake/<id>` 連結。
- 每個畫面皆以兩階段導覽（先等待 `domcontentloaded` 取得文件回應，逾時或無回應即明確失敗退出，避免沿用前一頁內容），並核對最終網址仍屬預期 origin 與路由；若 session 失效被導回 `/login` 立即失敗退出（exit `3`）。
- 發生橫向溢出時，全頁截圖會裁切至 viewport 寬度（確保 PNG 寬度與 viewport 一致），同時完整保留 `scroll_width`、`overflow_px` 與 `has_horizontal_overflow: true`，以便 `build_visual_approval_receipt.py` 產生 `automated_rejected` 收據。

## 執行指令

`--base-url`、`--expected-sha` 與 `--output-dir` 皆為必填，**不設預設遠端網址或預設版本 SHA**。

```bash
# 登入資料必須已由既有安全機制注入子程序環境；此處不設定、不覆蓋、不回顯。
export EXPECTED_SHA="<40碼小寫commit-sha>" &&
export BASE_URL="https://console-staging.oday-plus.com.tw" &&

# 0. 擷取前必做：先確認環境獨占、公開 Web 與 API 僅服務單一核准候選（無混合版本／分流流量），
#    且帳號全可讀範圍均為虛構資料，再以同源 Web session 唯讀 GET /api/v1/platform/release-identity，
#    核對 API/Web 實際執行版本（原則同 core-ops.md §2.3 路徑 A）。
#    步驟 0 與步驟 1（Chromium）分屬不同 Web session；若有混合版本流量，步驟 0 可能通過而步驟 1 讀回漂移或未知。
#    --expected-sha 只是候選輸入；capture_visual_audit.mjs 在版本不符或未知時仍會繼續探索與截圖，
#    僅由步驟 2 build_visual_approval_receipt.py 事後寫入 automated_rejected 並退出 1（該次產物一律不得採信）。
#    變數設定及三個步驟全以 && 串接：前一步明確成功（exit 0）才執行下一步。
#    請整段一起執行，不要拆開貼上；既有變數唯讀導致設定失敗時不得沿用舊值。
#    本步驟會多建立一個 session，僅接受唯一符合正式 Web 契約的 __Host-oday_web_session 且必須確認撤銷成功；
#    憑證與 cookie 只留在記憶體，不跟隨任何導向。
uv run python - <<'PY' &&
import datetime, email.utils, json, os, re, sys, unicodedata, urllib.error, urllib.request

base = os.environ.get("BASE_URL", "")
expected = os.environ.get("EXPECTED_SHA", "")
username = os.environ.get("ODP_VISUAL_AUDIT_USERNAME", "")
password = os.environ.get("ODP_VISUAL_AUDIT_PASSWORD", "")
# localAuth.ts 對輸入做 NFKC + ECMAScript trim，identityStore.ts 以 lower(username) 查找。
# 不使用 Python 預設 strip（其空白範圍較廣）或 casefold（會擴大大小寫等價範圍）。
trim_chars = "\u0009\u000a\u000b\u000c\u000d\u0020\u00a0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a\u2028\u2029\u202f\u205f\u3000\ufeff"
lookup_username = unicodedata.normalize("NFKC", username).strip(trim_chars).lower()
# 與 staging_lifecycle.py 的 STAGING_WEB_PUBLIC_ORIGIN 精確相同；不接受埠、路徑或其他 URL 部分。
if not (base == "https://console-staging.oday-plus.com.tw" and lookup_username and password):
    sys.exit("STOP: input=missing_or_invalid")
if not re.fullmatch(r"[0-9a-f]{40}", expected):
    sys.exit("STOP: expected_sha=invalid")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


# 不使用 CookieJar：避免自動接受不符作用域或缺少屬性的 Cookie，也不允許後續 Set-Cookie 替換身分。
opener = urllib.request.build_opener(_NoRedirect)
SESSION_COOKIE_NAME = "__Host-oday_web_session"


def extract_web_session_cookie(set_cookies):
    """核對 apps/web/src/lib/auth/session.ts 與 Chromium __Host- 規則，回傳 (cookie_header, saw_any, state)。"""
    matches = []
    for raw_header in set_cookies:
        name_part = raw_header.split(";", 1)[0]
        if "=" not in name_part:
            continue
        name, _value = name_part.split("=", 1)
        if name.strip() == SESSION_COOKIE_NAME:
            matches.append(raw_header)
    if not matches:
        return "", False, "missing"
    if len(matches) > 1:
        return "", True, "duplicate"

    parts = [segment.strip() for segment in matches[0].split(";")]
    value = parts[0].split("=", 1)[1].strip()
    if not value or any(ord(ch) <= 0x20 or ord(ch) == 0x7F or ch in ";," for ch in value):
        return "", True, "invalid"

    flags = set()
    attrs = {}
    for attr in parts[1:]:
        if not attr:
            return "", True, "invalid"
        if "=" in attr:
            key, attr_val = attr.split("=", 1)
            key = key.strip().lower()
            attr_val = attr_val.strip()
            if not key or key in attrs or key in flags:
                return "", True, "invalid"
            attrs[key] = attr_val
        else:
            key = attr.lower()
            if key in flags or key in attrs:
                return "", True, "invalid"
            flags.add(key)

    # 正式 Web Cookie 契約：host-only（無 Domain）、Secure、HttpOnly、Path=/、SameSite=Lax、未過期。
    if "domain" in attrs or "domain" in flags:
        return "", True, "invalid"
    if "secure" not in flags or "httponly" not in flags:
        return "", True, "invalid"
    if attrs.get("path") != "/":
        return "", True, "invalid"
    if attrs.get("samesite", "").lower() != "lax":
        return "", True, "invalid"
    if "max-age" in attrs:
        if not re.fullmatch(r"[0-9]+", attrs["max-age"]) or int(attrs["max-age"]) <= 0:
            return "", True, "invalid"
    if "expires" in attrs:
        try:
            expires_at = email.utils.parsedate_to_datetime(attrs["expires"])
        except Exception:
            return "", True, "invalid"
        if expires_at is None:
            return "", True, "invalid"
        if expires_at.tzinfo is None:
            expires_at = expires_at.replace(tzinfo=datetime.timezone.utc)
        if expires_at <= datetime.datetime.now(datetime.timezone.utc):
            return "", True, "invalid"
    return f"{SESSION_COOKIE_NAME}={value}", True, "ok"


def req(method, path, body=None, **headers):
    """回傳 (status, JSON 物件或 None, Set-Cookie 清單)。連線或讀取失敗的 status 為 0；例外與回應內容一律不輸出。"""
    headers = {"Accept": "application/json", "Origin": base, **headers}
    if held_cookie:
        # 登入後只重放當次簽發的 Web session；忽略後續 Set-Cookie，絕不換身分。
        headers["Cookie"] = held_cookie
    data = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    try:
        request = urllib.request.Request(f"{base}{path}", data=data, headers=headers, method=method)
        try:
            response = opener.open(request, timeout=30)
        except urllib.error.HTTPError as exc:
            response = exc
        with response:
            status, raw = response.status, response.read()
            set_cookies = response.headers.get_all("Set-Cookie") or []
    except Exception:
        return 0, None, []
    try:
        payload = json.loads(raw)
    except Exception:
        payload = None
    return status, payload if isinstance(payload, dict) else None, set_cookies


def classify(payload, field):
    value = payload.get(field) if payload else None
    if not isinstance(value, str) or not value:
        return "missing"
    return "match" if value == expected else "mismatch"


def session_subject(payload):
    # /login 的 subject 是 username；/auth/session 的 subject 才是權威 accountId，兩者不可混比。
    value = payload.get("subject") if payload else None
    return value if isinstance(value, str) and value.strip() else None


login_status, identity_status, identity, held_cookie = 0, 0, None, ""
login_ok, session_status, subject = False, 0, None
cookie_state = "missing"
revocation = "unconfirmed"
try:
    login_status, login, login_set_cookies = req("POST", "/login", {"username": username, "password": password})
    # 僅接受唯一符合正式 Web 契約的 __Host-oday_web_session；不符範圍、缺屬性或重複值一律停止。
    held_cookie, saw_session_cookie, cookie_state = extract_web_session_cookie(login_set_cookies)
    if not saw_session_cookie and 400 <= login_status < 500:
        revocation = "not_needed"
    # /login 回傳資料庫中的 username，不一定與輸入逐字相同。
    # 只將回傳值轉小寫與查找輸入比對，不對存放名稱再做 NFKC 或 trim（正式查找也不做）。
    login_username = session_subject(login)
    login_ok = (login_status == 200 and bool(login) and login.get("ok") is True
                and login_username is not None and login_username.lower() == lookup_username)
    if login_ok and held_cookie:
        session_status, session, _ = req("GET", "/auth/session")
        subject = session_subject(session) if session_status == 200 else None
        if subject:
            identity_status, identity, _ = req("GET", "/api/v1/platform/release-identity")
finally:
    # 有合格的正式 session cookie 就嘗試清理，即使登入、session 或版本核對已失敗。
    # 401 也可能是儲存庫故障或原本無效：必須先確認同一 accountId 仍有效，再登出及重放。
    if held_cookie:
        before_status, before, _ = req("GET", "/auth/session")
        same_subject = subject is not None and before_status == 200 and session_subject(before) == subject
        logout_status, logout, _ = req("POST", "/auth/logout")
        replay_status, _, _ = req("GET", "/auth/session")
        if same_subject and logout_status == 200 and logout and logout.get("ok") is True and replay_status == 401:
            revocation = "confirmed"
        else:
            revocation = f"unconfirmed(before={before_status},logout={logout_status},replay={replay_status})"

if cookie_state in ("invalid", "duplicate"):
    sys.exit(f"STOP: cookie={cookie_state}(status={login_status}) session_revocation={revocation}")
if not login_ok or not held_cookie:
    sys.exit(f"STOP: login=failed(status={login_status}) session_revocation={revocation}")
if subject is None:
    sys.exit(f"STOP: session=invalid(status={session_status}) session_revocation={revocation}")
api, web = classify(identity, "release_sha"), classify(identity, "web_release_sha")
summary = f"release_identity(status={identity_status}) api={api} web={web} session_revocation={revocation}"
if identity_status != 200 or (api, web) != ("match", "match") or revocation != "confirmed":
    sys.exit(f"STOP: {summary}")
print(f"OK: {summary}")
PY

# 1. 步驟 0 成功後才擷取原始稽核 JSON 與全寬度截圖（Staging 一律使用受治理公開 Web 入口）
node delivery_toolchain/e2e/capture_visual_audit.mjs \
  --base-url "${BASE_URL}" \
  --expected-sha "${EXPECTED_SHA}" \
  --output-dir "<輸出目錄>" \
  --environment "staging" &&

# 2. 擷取成功後才不經人工修改，直接交給既有收據腳本產生 tier1 收據
uv run python delivery_toolchain/e2e/build_visual_approval_receipt.py \
  --audit "<輸出目錄>/staging-business-visual-audit.json" \
  --output "<輸出目錄>/tier1-visual-approval-receipt.json"
```

失敗即停與輸出規則：

- 帳號密碼只由既有安全機制注入環境，不得在命令區塊內 export 佔位帳密、用文字替換注入，或啟用 shell trace。任一登入變數缺值或空值時，步驟 0 會在任何 HTTP 請求前停止，且保留已注入的原值。
- `EXPECTED_SHA`、`BASE_URL` 的設定也必須成功；任一設定失敗（包含既有同名唯讀變數）時，預檢、擷取及收據均不執行。預檢在任何 HTTP 前精確核對 `BASE_URL == https://console-staging.oday-plus.com.tw`；拒絕其他 HTTPS 主機、直接服務網址、顯式埠（含 `:443`）、尾斜線或其他路徑、查詢、片段及使用者資訊，不清理或猜測修正輸入。
- 登入仍原樣傳送安全注入的帳密，名稱比對才沿正式契約對輸入做 NFKC、ECMAScript 首尾空白移除與小寫查找；`/login` 的存放名稱只轉小寫，不額外正規化或移除空白，不採用 casefold。真正不同名稱仍停止並嘗試清理；名稱比對不取代後續權威 accountId 與固定 cookie 的核對。
- 步驟 0 不使用 `CookieJar`，改直接解析 `POST /login` 的原始 `Set-Cookie` 標頭並核對正式 Web Cookie 契約（`apps/web/src/lib/auth/session.ts:395-400` 與 Chromium `__Host-` 規則）：必須恰有一筆同名 `__Host-oday_web_session`（忽略其他無關 Cookie 名稱，但重複的 `__Host-oday_web_session` 標頭無論同值、異值或混含不合格標頭一律拒絕），且值非空無空白／控制字元／`;`／`,`、無重複屬性或旗標、host-only（不得含 `Domain`）、具備獨立旗標 `Secure` 與 `HttpOnly`、精確 `Path=/`、`SameSite=Lax`，且若有 `Max-Age` 須為正整數、若有 `Expires` 須為未來時間。缺屬性、不符範圍或重複值會在任何 `/auth/session` 或 `/api/v1/platform/release-identity` 請求前立即停止（`cookie=invalid` 或 `cookie=duplicate`，且 `session_revocation=unconfirmed`，即使回應為 4xx 亦同）。通過後先以 `/auth/session` 的 HTTP `200` 與非空 accountId 確認有效，再讀版本；登出前再核對同一 accountId。版本讀回、登出前核對、登出及撤銷後讀回均固定重放同一 cookie，不採用其他 cookie 或中途 Set-Cookie。無有效 session、身分變動、登出空操作或任何無法確認的結果均不得視為撤銷成功。
- 步驟 0 只要有一項不成立（輸入缺漏、Cookie 契約不符或重複、登入失敗、session 無效或身分變動、HTTP 非 `200`、讀取失敗、版本缺失、任一側不符、session 撤銷未確認）就以非 `0` 結束，擷取與收據都不會執行；步驟 1 失敗時不產生收據。整段的退出碼就是首個失敗步驟的退出碼。
- 步驟 0 只輸出 HTTP 狀態（`0` 代表連線或讀取失敗）與 `cookie=invalid`／`cookie=duplicate`／`match`／`mismatch`／`missing`／`confirmed`／`unconfirmed`／`not_needed`（登入回 4xx 且未出現任何 `__Host-oday_web_session` 標頭）分類，不回顯伺服器回傳的版本值、回應內容、例外訊息、帳號、密碼或 cookie。需要實際版本值時，依 [core-ops.md](core-ops.md) §2.3 路徑 A 在瀏覽器讀回，不要改成把回應印出來。
- 出現 `session_revocation=unconfirmed` 時（例如登出回 `503`、Cookie 契約不符／重複，或登入連線中斷而不知道 session 是否已建立），即使版本相符也必須停止並回報，不得自行重跑步驟 0 直到通過；該 session 會依伺服器閒置 `30` 分鐘、最長 `8` 小時的限制失效。
- 步驟 1 的擷取工具另以正式表單建立自己的 session，與步驟 0 分屬不同 session。擷取工具在結束時**未主動呼叫登出流程**，因此該 session 不會主動撤銷，同樣依上述伺服器時限失效，步驟 0 的撤銷結果亦不涵蓋此 session。準確界線：擷取工具的只讀防護會攔截 `POST /auth/logout` 等非 `GET`／`HEAD`／`OPTIONS` 請求，但**放行所有 `GET` 請求**；而 `apps/web/src/app/auth/logout/route.ts:127-128` 同時接受 `GET` 與 `POST`（帶 session cookie 時仍執行同源 `Origin`／`Referer` CSRF 檢查），因此不得將只讀防護誤述為「不允許任何登出請求」。
- 若步驟 0 預檢通過後，步驟 1 的 Chromium session 讀回的 `release_identity` 發生版本漂移（API 或 Web 與 `expected_sha` 不符）、HTTP 非 `200` 或欄位缺失／未知（例如入口存在混合版本流量），既有 `capture_visual_audit.mjs`（`948-973`、`1237-1253`）**仍會繼續探索 intake 並寫出截圖與原始稽核 JSON（exit `0`）**，由步驟 2 `build_visual_approval_receipt.py`（`277-281`、`349-366`）事後寫入 `automated_rejected` 收據並以 exit `1` 失敗退出。**該次產出的任何截圖、原始稽核 JSON 與收據一律不可採信，不得提交或據以重試至偶然通過。**

`capture_visual_audit.mjs` 可選參數：

- `--audit-file <name>`：預設 `staging-business-visual-audit.json`（僅接受單純檔名，不得含路徑分隔符號）。
- `--environment <label>`：記錄於 `environment` 欄位，預設 `unspecified`（本機驗證須標示為 `local-synthetic`）。
- `--timeout-ms <int>`：預設 `30000`。
- `--settle-ms <int>`：畫面載入後額外等待毫秒數，預設 `300`。
- `--print-contract`：只輸出從 `check_product_grade_ci_gates.py` 載入的路由與寬度契約 JSON，不啟動瀏覽器。

`build_visual_approval_receipt.py` 可選參數：

- `--screenshot-dir <dir>`：截圖目錄，預設為 `--audit` 所在目錄。

退出碼：

- `0`：成功寫入原始稽核 JSON 與截圖
- `2`：參數、環境變數或契約讀取錯誤（不寫入檔案）
- `3`：登入失敗、主體驗證失敗或擷取過程異常（清除部分截圖且不寫入稽核 JSON）
- `4`：登入帳號具 `platform_admin` 角色，已拒絕執行（不寫入檔案）

## 輸出位置與欄位契約

輸出位於 `--output-dir`：

- `<output-dir>/staging-business-visual-audit.json`：原始稽核紀錄
- `<output-dir>/<route_key>_<width>px.png`：各路由在 `390`、`1024`、`1440` 寬度下的全頁截圖（PNG 寬度與 viewport 一致；若偵測到可讀 `/intake/<id>` 案件會補拍 3 張，共 21 張；否則為 18 張）

主要欄位：

- `expected_release_sha`：命令列傳入的 40 碼目標 SHA
- `release_identity`：對 `GET /api/v1/platform/release-identity` 的實際 `status`、`body`（已遞迴執行憑證遮蔽）、`duration_ms` 及可選 `correlation_id`
- `vdc.vdc_005_version_check`：僅在 `release_identity.status == 200` 且欄位為 40 碼 hex 時填入 `api_release_sha` / `web_release_sha`，否則保持 `null`（絕不以 `expected_release_sha` 代填）
- `business_account`：`ok`、伺服器回傳的 `username`（取自 `account_id`，若與環境變數憑證重疊則改為 SHA-256 摘要）與 `roles`
- `bootstrap_check`：`GET /api/v1/operator/bootstrap` 的實際 `status`、`duration_ms` 與可選 `correlation_id`
- `production_fixture_count` / `fixture_marker_hits` / `fixture_scan`：實際掃描 API JSON 與頁面 DOM 的結果並保留命中內容；若未執行任何掃描則 `production_fixture_count` 為 `null`（絕不預設填 `0`）
- `discovered_intake_case`：`links`（含來源對應查詢字串，正式案件為 `/intake/<id>?intakeKind=canonical`）、`cases`（各筆 `case_id`、`source`、`route_path`、`link`、`discovered_via`）、`selected_case_id`、`selected_source`（`canonical` / `operator` / `null`）、`selected_route_path`、`scanned_routes`、`sources`（記錄各唯讀清單端點的 `source`、狀態、耗時與筆數）
- `slots`：每個畫面的 `route_key`、`route_path`、`width_px`、`png_width`、`file_name`、`sha256`、`final_url`、`scroll_width`、`inner_width`、`overflow_px`、`has_horizontal_overflow`、`console_errors`、`http_errors`（含 `method`、`path`、`url`、`status` 與 4xx/5xx 回應攜帶的 `correlation_id`，供追查如 `network_scoring_unavailable` 之伺服器日誌）

## 正式入口、候選版本、環境獨占與未驗證部署之證據界線

- **正式公開 Web 入口與 API 入口界線**：Staging 正式視覺收證（`capture_visual_audit.mjs --base-url`）與 `live_e2e_gate` 的 Web 登入／密碼流程（`web_url`）一律使用受治理的公開 Web 網域 `https://console-staging.oday-plus.com.tw`（`STAGING_WEB_PUBLIC_ORIGIN`）；`live_e2e_gate` 的正式 API 請求（`api_url`）仍使用私有 Cloud Run API 端點 `staging_api_uri`（攜帶 `X-Serverless-Authorization`）。**不得**以直接 Cloud Run Web 服務網址（`staging_web_uri`，`https://stg-*.a.run.app`）代替公開 Web 入口或作為 fallback，也不得混用 Web 與 API 入口。直接服務回 `307` 不代表公開網域的登入導向與落地頁面正常，也不得將直接服務網址傳給正式視覺收證。
- **候選版本與同版對照（含單一候選服務前提與不同 session 界線）**：正式收證前必須先確認公開 Web 入口（`https://console-staging.oday-plus.com.tw`）與後端 API **僅服務當次核准候選單一版本（100% 流量，無混合版本／canary／分流）**，再完成上述「步驟 0」的同源唯讀 `GET /api/v1/platform/release-identity` 核對，確認 HTTP `200`、`release_sha`（API）與 `web_release_sha`（Web）皆等於當次核准候選的 40 碼小寫 SHA，且步驟 0 自建的 session 已確認撤銷；版本未知、HTTP 非 `200`、讀取失敗、任一側不符、Cookie 契約不符／重複或撤銷未確認時立即停止，**不得**繼續執行 `capture_visual_audit.mjs`。由於步驟 0 與步驟 1（Chromium）使用**不同 Web session**，若公開入口仍存在混合版本流量，步驟 0 可能讀到核准候選而步驟 1 讀回版本漂移、非 `200` 或未知；既有 `capture_visual_audit.mjs` 仍會探索可讀案件並寫出截圖與稽核 JSON，僅由 `build_visual_approval_receipt.py` 事後寫入 `automated_rejected` 收據並退出 `1`。**只要當次步驟 1 讀回不符或未知，該次所有截圖、原始稽核 JSON 與收據一律不得採信或提交。**正式收證結果亦須同時滿足 `release_identity.status == 200`、`api_release_sha == web_release_sha == expected_release_sha` 及 `production_fixture_count == 0`。`DEV-FIX-EE3D05FD80DCDF99` 同版查證基準：最初對照 `origin/dev`（`df3b4c1f793daf566d8ef57a86f08b9eced39587`）與 R6 發布分支 `a2406047910ea94f8b9ba32d33dcbdf895c7b9b2`（候選 `d00527660d7ad229597396ea8b34fb2b12fb578a`），`product_ops/deployment/staging_lifecycle.py`、`delivery_toolchain/e2e/check_live_e2e_gate.py`、`delivery_toolchain/e2e/capture_visual_audit.mjs`、`delivery_toolchain/e2e/build_visual_approval_receipt.py` 與本手冊皆無程式碼差異；併入 `origin/dev` `68d7134da1fe`（含 PR `#2262`）後，僅 `check_live_e2e_gate.py` 有 worker backlog drain 調整，Web 登入驗證（`_check_web_login`、`UrllibHttpClient`）與其餘三個正式入口皆無差異。
- **F11 Package 10 逐區差異對照基準**：完成版本核對與擷取後，視覺比對須對照既有 [package10-region-diff.md](../evidence/completion/ODP-P10-REMOTE-VISUAL-APPROVAL-001/package10-region-diff.md)（repo 路徑 `docs/evidence/completion/ODP-P10-REMOTE-VISUAL-APPROVAL-001/package10-region-diff.md`），按**同路由**（7 條 `REQUIRED_VISUAL_ROUTES`）與**同寬度**（`390`、`1024`、`1440`）逐區對照；若擷取來自未驗證環境，該差異表對照結果仍僅屬準備性觀測草稿，**不得**代替原卡 `ODP-P10-REMOTE-VISUAL-APPROVAL-001` 的正式 `F11` 視覺核准、`VDC-005` 或 staging admission 通過證據。
- **環境獨占、單一候選服務、可讀資料範圍與安全執行前提**：遠端收證（含保留期內的準備性觀測）前必須同時確認：
  1. **環境獨占與單一候選服務**：目標環境沒有其他收證、部署、流量切換或資料異動，由單一收證者獨占執行，且公開 Web 入口與 API 僅服務核准候選單一版本（無混合版本流量）；
  2. **可讀範圍全為虛構資料**：僅使用既有受控非管理員（非 `platform_admin`）帳號並透過 `ODP_VISUAL_AUDIT_USERNAME`、`ODP_VISUAL_AUDIT_PASSWORD` 安全注入，且須事前確認該帳號的**全部可讀範圍僅含虛構／合成測試資料**。因 `capture_visual_audit.mjs` 會查詢唯讀 intake 清單端點（探索可讀案件）並寫出整頁 PNG 截圖，僅「禁止寫入真實資料」與「禁止提交含個資截圖」**不足以**滿足資料限制；
  3. **禁止事項**：禁止取出憑證、禁止寫入真實資料、禁止提交含個資或憑證之截圖。
  無法同時核對身分、環境獨占、虛構可讀資料範圍或服務版本時，**立即停止遠端收證**，只交付離線同版回歸與缺件清單。
- **未驗證部署之證據界線**：任一驗證階段失敗（例如 R6 run `52387924212` 於 `api_web_authenticated_smoke` 與 `web_custom_domain` 預檢通過後，在 `live_e2e_gate` 的 `auth:web_operator_requires_login` 收到 `/operator` `502`），整筆部署狀態維持 `verification_failed`，release 不得記為 `staging-verified`；後續人工重測回 `307` 或直接服務回 `307` 皆**不能**改寫失敗判決，亦不得為此新增重試、替代入口或放寬發布條件。保留期內於未驗證環境所作之截圖與差異比對僅屬準備性觀測草稿，**不得**代替原卡 `ODP-P10-REMOTE-VISUAL-APPROVAL-001` 正式重拍、**不得**更新 tier、**不得**充當 `F11`、`VDC-005` 或 staging admission 通過證據、**不得**重用已消耗租約或代行部署。

## 測試與 CI 實跑責任

```bash
# 安裝依賴、本機設定與 Chromium（與 .github/workflows/ci.yml 的 visual-audit-capture 分組一致）
uv sync
npm ci
make bootstrap
npx playwright install --with-deps chromium

# 執行完整擷取測試（含單元測試與真實 Chromium 本機虛構 127.0.0.1 服務測試，共 30 項案例）
uv run pytest -m "not requires_live_env" tests/e2e/test_visual_audit_capture.py
```

CI 工作與執行規則（以 `.github/workflows/ci.yml` 與 `tests/e2e/test_visual_audit_capture.py` 現行實作為準）：

- **負責 CI 分組**：`tests/e2e/test_visual_audit_capture.py` 由 `orchestrator-shard` 的 **`visual-audit-capture`** 分組（`orchestrator-shard (visual-audit-capture)`）實跑，結果由必要檢查 **`orchestrator`** 彙總回報。
- **Chromium 安裝與指令**：`orchestrator-shard` 執行 `uv sync`、`npm ci`、`make bootstrap`，並僅在 `matrix.shard == 'visual-audit-capture'` 時執行 `npx playwright install --with-deps chromium`，隨後以 `uv run pytest -m "not requires_live_env" tests/e2e/test_visual_audit_capture.py` 執行整份測試檔。
- **單一執行歸屬與 marker 規則**：本測試檔所有瀏覽器案例皆只連線本機臨時虛構服務（`127.0.0.1:0`），無需外部環境，因此不標記 `requires_live_env`（避免被 shard 的 `not requires_live_env` filter 排除）。`product-lint-unit` 透過 `--ignore=tests/e2e/test_visual_audit_capture.py` 排除該檔，確保 CI 只在 `orchestrator-shard (visual-audit-capture)` 執行一次。
- **缺少 Chromium 時本機與 CI 的行為差異**：
  - **本機與 CI 共通**：凡依賴 `require_chromium` fixture 的瀏覽器測試皆會先呼叫 `delivery_toolchain/e2e/check_chromium_prerequisites.py`；缺少 Node、`@playwright/test`、Chromium 或系統相依函式庫時，一律以 `pytest.fail` **直接失敗（fail-closed）**，絕不以 `pytest.skip` 略過。
  - **CI（`GITHUB_ACTIONS=true`）**：額外啟用 `_EveryCaseRan` 守衛（於 `pytest_generate_tests` 註冊），追蹤收集到的全數案例與 `require_chromium` 瀏覽器案例；若有任何案例被略過（skipped）、被篩選排除（deselected，例如誤加 `-k`/`-m`）、未通過，或未收集到任何瀏覽器案例，`pytest_sessionfinish` 會輸出 `::error::visual audit capture cases did not all run: ...` 並強制判敗（exit code 非 0），防止失去 Chromium 安裝步驟或篩選異常時誤呈綠燈。
  - **本機（非 `GITHUB_ACTIONS=true`）**：缺少 Chromium 時瀏覽器案例仍會因 `require_chromium` 的 `pytest.fail` 直接失敗；但 `_EveryCaseRan` 整檔完整性守衛保持關閉，因此開發者除錯時仍可用 `-k` 選跑單一案例（例如 `uv run pytest -v -k <關鍵字> tests/e2e/test_visual_audit_capture.py`），不會因未選取其餘案例而被迫失敗。
- **既有 CI 實跑基準**：CI run `51746872684` 的 job `159971236182`（`orchestrator-shard (visual-audit-capture)`）結果為 **30 通過、0 略過**（全數僅驗證本機虛構服務下的工具行為，不代表 `F11`、`VDC-005` 或任何 `tier0`／`tier1`／`tier2` 環境通過）。

## 不可代替的人工判讀

本工具與收據腳本僅完成自動化擷取與契約檢核，**不可**代替以下項目：

1. 視覺美感、版面階層、字體排版、對比與繁中語意完整性的人工審閱
2. 真實業務資料正確性與跨角色權限體驗確認
3. `tier2` 正式環境 GO/NO-GO 人工簽核
4. `ODP-P10-REMOTE-VISUAL-APPROVAL-001` 的實際 Staging 重拍、版本讀回、可讀 intake 案件確認、VDC-005 與 `F11` 正式視覺結論

## 接回 `ODP-P10-REMOTE-VISUAL-APPROVAL-001`

`DEV-FIX-8D6A3B5A1BF34458` 與 `DEV-FIX-EE3D05FD80DCDF99` 合併後，在 `ODP-P10-REMOTE-VISUAL-APPROVAL-001`（`F11`）與 `ODP-STAGING-ADMISSION-P10-20261226`（staging admission）記錄：

- 各自 PR 編號
- 核准 head SHA
- 合併至 `dev` 的 SHA
- 上述「執行指令」及「正式入口、候選版本、環境獨占與未驗證部署之證據界線」供含修正的 Staging 版本重拍使用

`ODP-P10-REMOTE-VISUAL-APPROVAL-001` 維持 `blocked`，PR `#2037` 不動；Staging 實際重拍、版本讀回、可讀 intake 案件確認、VDC-005 與 `F11` 正式視覺結論仍屬原卡。
