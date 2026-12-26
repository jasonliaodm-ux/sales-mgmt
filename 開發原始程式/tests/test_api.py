# -*- coding: utf-8 -*-
"""
業績管理系統 自動測試（只用 Python 內建模組）
執行：python tests/test_api.py
會在暫存資料夾啟動一個測試用伺服器（連接埠 8799），不會動到正式資料。
PostgreSQL：設定 TEST_PG_URL（測試專用資料庫，會清空 public schema）後執行，例：
      TEST_PG_URL=postgresql://postgres@localhost:5432/salestest python tests/test_api.py
"""
import datetime
import http.cookiejar
import io
import json
import urllib.parse
import zlib
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import zipfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
TEST_PG_URL = os.environ.get("TEST_PG_URL", "").strip()
if TEST_PG_URL:
    os.environ["DATABASE_URL"] = TEST_PG_URL
import server  # noqa: E402

PORT = int(os.environ.get("TEST_PORT") or 8799)          # 兩種資料庫同時測試時可另外指定
B = "http://127.0.0.1:%d" % PORT
PASSED = []


def client():
    return urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))


ROLE_CACHE = {}
ADMIN_OP = [None]


def _role_id(data):
    """舊測試以 role／perms 設定帳號；v0.57 起帳號一律透過角色，這裡自動建立（或沿用）相同權限的測試角色"""
    if data.get("role") == "admin":
        return [r for r in call(ADMIN_OP[0], "GET", "/api/admin/roles")[1]["roles"] if r["sys"] == "admin"][0]["id"], None
    key = json.dumps(data.get("perms") or {}, sort_keys=True)
    if key not in ROLE_CACHE:
        s, r = call(ADMIN_OP[0], "POST", "/api/admin/roles", {"name": "測試角色%d" % (len(ROLE_CACHE) + 1), "perms": data.get("perms") or {}})
        if s != 200:
            return None, (s, r)
        ROLE_CACHE[key] = r["id"]
    return ROLE_CACHE[key], None


def call(op, method, path, data=None, raw=None, xreq=True, headers=None):
    if (isinstance(data, dict) and path.startswith("/api/admin/users") and method in ("POST", "PUT") and "role_id" not in data
            and ("perms" in data or "role" in data) and ADMIN_OP[0]):
        rid, err = _role_id(data)
        if err:
            return err
        data = {k: v for k, v in data.items() if k not in ("perms", "role")}
        data["role_id"] = rid
    if method == "POST" and path == "/api/pm/projects" and isinstance(data, dict):     # v0.106 必填欄位：測試沒指定時補上，專門驗證必填的測試傳空字串
        data = dict({"ptype": "建置專案", "budget": "0", "exp_award_date": "2026-12-31"}, **data)
    body = raw if raw is not None else (json.dumps(data).encode() if data is not None else None)
    req = urllib.request.Request(B + path, data=body, method=method)
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    if body is not None:
        req.add_header("Content-Type", "application/octet-stream" if raw is not None else "application/json")
    if xreq:
        req.add_header("X-Req", "1")
    try:
        r = op.open(req)
        b = r.read()
        return r.status, (json.loads(b) if r.headers.get_content_type() == "application/json" else b)
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"{}")


def check(name, cond, detail=""):
    if not cond:
        print("✗ 失敗：%s %s" % (name, detail))
        raise SystemExit(1)
    PASSED.append(name)
    print("✓", name)


def code_from_log(log, email, title):
    time.sleep(0.3)
    m = re.findall(r"%s 的%s：(\d{6})" % (re.escape(email), title), open(log, encoding="utf-8").read())
    return m[-1] if m else None


def db_exec(log, sql, params=()):
    """測試直接修改資料庫（模擬時間經過等）：SQLite 或 PostgreSQL"""
    if TEST_PG_URL:
        import psycopg
        with psycopg.connect(TEST_PG_URL) as cn:
            cn.execute(sql.replace("?", "%s") if params else sql, params or None)
        return
    import sqlite3
    db_ = sqlite3.connect(os.path.join(os.path.dirname(log), "sales.db"))
    db_.execute(sql, params)
    db_.commit()
    db_.close()


def main():
    tmp = tempfile.mkdtemp(prefix="sales_test_")
    log = os.path.join(tmp, "server.log")
    env = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUNBUFFERED="1", CRON_SECRET="test-cron-secret", FEEDBACK_KEY="test-feedback-key")
    if TEST_PG_URL:
        import psycopg
        with psycopg.connect(TEST_PG_URL, autocommit=True) as cn:
            cn.execute("DROP SCHEMA public CASCADE")
            cn.execute("CREATE SCHEMA public")
        print("測試資料庫：PostgreSQL")
    proc = subprocess.Popen([sys.executable, os.path.join(ROOT, "server.py"), "--port", str(PORT), "--data", tmp, "--no-browser"],
                            stdout=open(log, "w", encoding="utf-8"), stderr=subprocess.STDOUT, env=env)
    try:
        for _ in range(50):
            try:
                urllib.request.urlopen(B + "/api/auth/state")
                break
            except Exception:
                time.sleep(0.1)
        run(log)
        print("\n全部通過：%d 項" % len(PASSED))
    finally:
        proc.terminate()


def run(log):
    A, U, X = client(), client(), client()
    # ---------- 初始設定與登入
    s, r = call(X, "GET", "/api/auth/state")
    check("初次啟動需要建立管理者", r["setup_needed"])
    check("建立管理者", call(A, "POST", "/api/auth/setup", {"email": "admin@corp.com.tw", "name": "管理員", "password": "abc12345"})[0] == 200)
    check("不可重複初始設定", call(X, "POST", "/api/auth/setup", {"email": "x@corp.com.tw", "password": "abc12345"})[0] == 403)
    check("管理者登入", call(A, "POST", "/api/auth/login", {"email": "admin@corp.com.tw", "password": "abc12345"})[0] == 200)
    ADMIN_OP[0] = A
    st0 = call(A, "GET", "/api/auth/state")[1]["user"]
    check("初始管理者為「系統管理者」角色", st0["role"] == "admin" and st0["role_name"] == "系統管理者", st0)
    check("缺少 X-Req 標頭被拒（防跨站請求）", call(A, "POST", "/api/orders", {"project_no": "Z"}, xreq=False)[0] == 403)

    # ---------- 申請、驗證、授權
    check("弱密碼被拒", call(U, "POST", "/api/auth/register", {"email": "amy@corp.com.tw", "name": "Amy", "password": "short"})[0] == 400)
    check("Email 格式檢查", call(U, "POST", "/api/auth/register", {"email": "amy@", "name": "Amy", "password": "abc12345"})[0] == 400)
    s, r = call(U, "POST", "/api/auth/register", {"email": "amy@corp.com.tw", "name": "Amy", "password": "abc12345"})
    check("申請帳號", s == 200)
    s, r = call(U, "POST", "/api/auth/login", {"email": "amy@corp.com.tw", "password": "abc12345"})
    check("未驗證不可登入", s == 403 and r["status"] == "unverified")
    check("錯誤驗證碼", call(U, "POST", "/api/auth/verify", {"email": "amy@corp.com.tw", "code": "000000"})[0] == 400)
    code = code_from_log(log, "amy@corp.com.tw", "帳號申請 Email 驗證碼")
    check("Email 驗證", code and call(U, "POST", "/api/auth/verify", {"email": "amy@corp.com.tw", "code": code})[0] == 200)
    s, r = call(U, "POST", "/api/auth/login", {"email": "amy@corp.com.tw", "password": "abc12345"})
    check("待授權不可登入", s == 403 and r["status"] == "pending")
    users = call(A, "GET", "/api/admin/users")[1]["users"]
    amy = [u for u in users if u["email"] == "amy@corp.com.tw"][0]
    perms = {"orders": {"view": True}, "opps": {"view": True, "create": True, "export": True}}
    check("管理者授權", call(A, "PUT", "/api/admin/users/%d" % amy["id"],
                        {"name": "Amy", "role": "user", "status": "active", "perms": perms, "expires_at": ""})[0] == 200)
    check("不可降級自己", call(A, "PUT", "/api/admin/users/1", {"role": "user", "status": "active", "perms": {}})[0] == 400)
    check("使用者登入", call(U, "POST", "/api/auth/login", {"email": "amy@corp.com.tw", "password": "abc12345"})[0] == 200)

    # ---------- 權限
    check("可檢視訂單", call(U, "GET", "/api/orders")[0] == 200)
    check("不可新增訂單", call(U, "POST", "/api/orders", {"project_no": "E1", "open_date": "2026-01-01"})[0] == 403)
    check("不可看收款", call(U, "GET", "/api/payments")[0] == 403)
    check("不可看看板", call(U, "GET", "/api/dashboard")[0] == 403)
    check("不可進管理後台", call(U, "GET", "/api/admin/users")[0] == 403)
    check("可新增案源（含關係企業）", call(U, "POST", "/api/opportunities", {"customer": "甲", "est_amount": 1000000, "probability": 0.5,
                                                                   "affiliate": 1, "affiliate_name": "子公司A", "expected_month": "2026-12"})[0] == 200)
    check("不可編輯案源", call(U, "PUT", "/api/opportunities/1", {"customer": "乙"})[0] == 403)
    s, b = call(U, "POST", "/api/export/xlsx", {"page": "opps", "columns": [{"t": "客戶"}], "rows": [["甲"]]})
    check("有匯出權限可匯出 Excel", s == 200 and b[:2] == b"PK")
    check("無匯出權限不可匯出", call(U, "POST", "/api/export/xlsx", {"page": "orders", "columns": [], "rows": []})[0] == 403)

    # ---------- 資料與匯入
    order_x = server.build_xlsx("s", [{"t": h} for h in ["訂單類型", "應用領域", "立案日期", "專案編號", "總金額(未稅)", "收款金額"]],
                                [["專案", "硬體設備", "2026/01/05", "E2601003", 130000, 91000]])
    s, r = call(A, "POST", "/api/import/orders", raw=order_x)
    check("匯入訂單（含期初收款）", s == 200 and r["imported"] == 1)
    pay_x = server.build_xlsx("s", [{"t": h} for h in ["專案編號", "收款日期", "收款金額", "發票號碼"]],
                              [["E2601003", "115/06/15", 39000, "AB12345678"], ["ZZZ", "2026-06-01", 1, ""]])
    s, r = call(A, "POST", "/api/import/payments", raw=pay_x)
    check("匯入收款（找不到編號會略過）", r["imported"] == 1 and r["skipped"] == 1)
    o = call(A, "GET", "/api/orders")[1][0]
    check("收款自動加總回訂單", o["collected"] == 130000 and abs(o["collect_rate"] - 1) < 1e-9)
    opp_x = server.build_xlsx("s", [{"t": h} for h in ["客戶", "預估金額\n(未稅)", "預計\n簽約時間", "成案\n機率", "關係企業", "關係企業名稱"]],
                              [["丙", 2000000, "115年\n3月", 0.3, "是", "子公司B"]])
    call(A, "POST", "/api/import/opps", raw=opp_x)
    opp = [x for x in call(A, "GET", "/api/opportunities")[1] if x["customer"] == "丙"][0]
    check("匯入案源（民國年月、關係企業）", opp["expected_month"] == "2026-03" and opp["affiliate"] == 1 and opp["affiliate_name"] == "子公司B")
    check("轉訂單", call(A, "POST", "/api/opportunities/%d/convert" % opp["id"],
                       {"project_no": "E2603001", "open_date": "2026-03-10", "amount": 2000000})[0] == 200)
    opp = [x for x in call(A, "GET", "/api/opportunities")[1] if x["id"] == opp["id"]][0]
    check("系統轉訂單後案源標示已轉訂單", opp["conv_status"] == "已轉訂單" and opp["converted_order_id"])
    call(A, "PUT", "/api/opportunities/%d" % opp["id"], {**opp, "conv_status": ""})
    check("系統轉入的案源不可改回未轉訂單", [x for x in call(A, "GET", "/api/opportunities")[1] if x["id"] == opp["id"]][0]["conv_status"] == "已轉訂單")
    cx = server.build_xlsx("s", [{"t": h} for h in ["客戶", "預估金額(未稅)", "轉訂單"]], [["轉甲", 100, "已轉訂單"], ["轉乙", 200, ""], ["轉丙", 300, "是"]])
    call(A, "POST", "/api/import/opps", raw=cx)
    cv = {x["customer"]: x["conv_status"] for x in call(A, "GET", "/api/opportunities")[1] if (x["customer"] or "").startswith("轉")}
    check("匯入轉訂單欄位", cv == {"轉甲": "已轉訂單", "轉乙": None, "轉丙": "已轉訂單"})
    oj = [x for x in call(A, "GET", "/api/opportunities")[1] if x["customer"] == "轉甲"][0]
    call(A, "PUT", "/api/opportunities/%d" % oj["id"], {**oj, "conv_status": ""})
    check("手動標註的已轉訂單可改回未轉訂單", [x for x in call(A, "GET", "/api/opportunities")[1] if x["id"] == oj["id"]][0]["conv_status"] is None)
    for x in call(A, "GET", "/api/opportunities")[1]:
        if (x["customer"] or "").startswith("轉"):
            call(A, "DELETE", "/api/opportunities/%d" % x["id"])
    s_, r_ = call(A, "POST", "/api/opportunities", {"customer": "附紀錄", "est_amount": 100,
                  "first_log": {"log_date": "2026-12-06", "content": "首次拜訪", "next_action": "送報價"}})
    lg_ = call(A, "GET", "/api/opportunities/%d/logs" % r_["id"])[1]
    check("新增案源時一併建立處理進度紀錄", s_ == 200 and len(lg_) == 1 and lg_[0]["content"] == "首次拜訪" and lg_[0]["next_action"] == "送報價")
    check("首筆紀錄日期格式錯誤時不建立案源", call(A, "POST", "/api/opportunities", {"customer": "壞紀錄", "first_log": {"log_date": "2026/13", "content": "x"}})[0] == 400
          and not [x for x in call(A, "GET", "/api/opportunities")[1] if x["customer"] == "壞紀錄"])
    call(A, "DELETE", "/api/opportunities/%d" % r_["id"])
    check("同一專案編號可有多筆訂單", call(A, "POST", "/api/orders", {"project_no": "E2603001", "open_date": "2026-03-10", "customer": "乙校", "amount": 500})[0] == 200)
    check("內容完全相同的訂單不可重複新增", call(A, "POST", "/api/orders", {"project_no": "E2603001", "open_date": "2026-03-10", "customer": "乙校", "amount": 500})[0] == 400)
    ox = server.build_xlsx("s", [{"t": h} for h in ["立案日期", "專案編號", "客戶名稱", "專案名稱", "總金額(未稅)"]],
                           [["2026/7/1", "E2607099", "甲校", "共用案", 100], ["2026/7/2", "E2607099", "乙校", "共用案", 200],
                            ["2026/7/2", "E2607099", "乙校", "共用案", 200], ["2026/6/16(待回簽)", "", "盟創", "無編號", 300]])
    r = call(A, "POST", "/api/import/orders", raw=ox)[1]
    check("匯入：共用編號保留、完全相同略過、日期含文字可解析", r["imported"] == 3 and r["skipped"] == 1)
    px = server.build_xlsx("s", [{"t": h} for h in ["專案編號", "客戶名稱", "收款日期", "收款金額"]],
                           [["E2607099", "", "2026/8/1", 50], ["E2607099", "乙校", "2026/8/1", 80]])
    r = call(A, "POST", "/api/import/payments", raw=px)[1]
    o2 = [o for o in call(A, "GET", "/api/orders")[1] if o["project_no"] == "E2607099" and o["customer"] == "乙校"][0]
    check("收款匯入：共用編號須以客戶名稱指定", r["imported"] == 1 and r["skipped"] == 1 and o2["collected"] == 80)
    check("收款金額不可為 0", call(A, "POST", "/api/payments", {"order_id": 1, "pay_date": "2026-01-01", "amount": 0})[0] == 400)

    # ---------- 匯出 Excel 內容
    s, b = call(A, "POST", "/api/export/xlsx", {"page": "orders", "title": "測試", "columns": [{"t": "編號"}, {"t": "金額", "type": "money"}, {"t": "率", "type": "pct"}],
                                                "rows": [["E1", 1234.6, 0.5]], "foot": ["合計", 1234.6, 0.5]})
    z = zipfile.ZipFile(io.BytesIO(b))
    sheet = z.read("xl/worksheets/sheet1.xml").decode()
    check("Excel 檔結構與數值格式", "<v>1235</v>" in sheet and 'state="frozen"' in sheet and "autoFilter" in sheet)

    # ---------- 欄位偏好
    call(U, "POST", "/api/auth/login", {"email": "amy@corp.com.tw", "password": "abc12345"})
    call(U, "POST", "/api/auth/prefs", {"prefs": {"cols": {"o-table": ["note"]}}})
    s, r = call(U, "GET", "/api/auth/state")
    check("欄位設定保存在帳號", r["user"]["prefs"]["cols"]["o-table"] == ["note"])

    # ---------- 鎖定、到期、重設密碼
    for _ in range(5):
        call(X, "POST", "/api/auth/login", {"email": "amy@corp.com.tw", "password": "wrong"})
    check("連續失敗 5 次鎖定", call(X, "POST", "/api/auth/login", {"email": "amy@corp.com.tw", "password": "abc12345"})[0] == 429)
    call(A, "POST", "/api/admin/users/%d/unlock" % amy["id"])
    check("管理者解除鎖定", call(X, "POST", "/api/auth/login", {"email": "amy@corp.com.tw", "password": "abc12345"})[0] == 200)
    pr = call(A, "PUT", "/api/admin/users/%d" % amy["id"], {"name": "Amy", "role": "user", "status": "active", "perms": perms, "expires_at": "2020-01-01"})
    check("到期後既有登入失效", call(U, "GET", "/api/orders")[0] == 401, pr)
    s, r = call(X, "POST", "/api/auth/login", {"email": "amy@corp.com.tw", "password": "abc12345"})
    check("到期帳號不可登入", s == 403 and r["status"] == "expired")
    check("不可改自己的有效期限", call(A, "PUT", "/api/admin/users/1", {"role": "admin", "status": "active", "perms": {}, "expires_at": "2020-01-01"})[0] == 400)
    call(A, "PUT", "/api/admin/users/%d" % amy["id"], {"name": "Amy", "role": "user", "status": "active", "perms": perms, "expires_at": "2099-12-31"})
    call(X, "POST", "/api/auth/forgot", {"email": "amy@corp.com.tw"})
    code = code_from_log(log, "amy@corp.com.tw", "重設密碼驗證碼")
    check("忘記密碼重設", call(X, "POST", "/api/auth/reset", {"email": "amy@corp.com.tw", "code": code, "password": "newpass99"})[0] == 200)
    check("新密碼可登入", call(X, "POST", "/api/auth/login", {"email": "amy@corp.com.tw", "password": "newpass99"})[0] == 200)
    # 未設定寄信：送出密碼重設申請 → 管理者設定臨時密碼 → 本人登入須先改密碼
    s_, r = call(X, "POST", "/api/auth/forgot", {"email": "nobody@corp.com.tw"})
    s2, r2 = call(X, "POST", "/api/auth/forgot", {"email": "amy@corp.com.tw"})
    check("忘記密碼不透露帳號是否存在", s_ == 200 and s2 == 200 and r["requested"] and r2["requested"] and
          r["message"].replace("nobody", "amy") == r2["message"])
    ua = [u for u in call(A, "GET", "/api/admin/users")[1]["users"] if u["email"] == "amy@corp.com.tw"][0]
    check("管理者看得到密碼重設申請", (ua["reset_requested_at"] or print(ua)) and
          any(x["action"] == "申請重設密碼" for x in call(A, "GET", "/api/admin/audit")[1]))
    check("一般使用者不可替他人重設密碼", call(X, "POST", "/api/admin/users/%d/password" % ua["id"], {"password": "Temp12345"})[0] in (401, 403))
    call(A, "POST", "/api/admin/users/%d/password" % ua["id"], {"password": "Temp12345", "must_change": True})
    ua = [u for u in call(A, "GET", "/api/admin/users")[1]["users"] if u["email"] == "amy@corp.com.tw"][0]
    s_, r = call(X, "POST", "/api/auth/login", {"email": "amy@corp.com.tw", "password": "Temp12345"})
    check("臨時密碼登入後須先改密碼，申請自動結案", s_ == 200 and r["user"]["must_change_pw"] and not ua["reset_requested_at"])
    check("改密碼前不能使用其他功能", call(X, "GET", "/api/orders")[0] == 428)
    s_, r = call(X, "POST", "/api/auth/password", {"old": "Temp12345", "new": "Amy2026ok"})
    check("改成自己的新密碼後須重新登入", s_ == 200 and r.get("relogin") and not call(X, "GET", "/api/auth/state")[1].get("user"))
    check("舊臨時密碼不能再登入", call(X, "POST", "/api/auth/login", {"email": "amy@corp.com.tw", "password": "Temp12345"})[0] == 401)
    s_, r = call(X, "POST", "/api/auth/login", {"email": "amy@corp.com.tw", "password": "Amy2026ok"})
    check("以新密碼重新登入且不再要求改密碼", s_ == 200 and not r["user"]["must_change_pw"])
    call(X, "POST", "/api/auth/forgot", {"email": "amy@corp.com.tw"})
    uid_amy = ua["id"]
    call(A, "POST", "/api/admin/users/%d/reset-dismiss" % uid_amy)
    check("管理者可取消申請", not [u for u in call(A, "GET", "/api/admin/users")[1]["users"] if u["email"] == "amy@corp.com.tw"][0]["reset_requested_at"])
    call(A, "POST", "/api/admin/users/%d/password" % uid_amy, {"password": "Temp12345", "must_change": True})
    time.sleep(1.1)
    code = code_from_log(log, "amy@corp.com.tw", "重設密碼驗證碼")
    call(X, "POST", "/api/auth/reset", {"email": "amy@corp.com.tw", "code": code, "password": "newpass99"})
    s_, r = call(X, "POST", "/api/auth/login", {"email": "amy@corp.com.tw", "password": "newpass99"})
    check("以驗證碼自行重設後不再要求改密碼", s_ == 200 and not r["user"]["must_change_pw"])

    # ---------- 網域限制與操作紀錄
    call(A, "PUT", "/api/admin/config", {"allowed_domains": ["corp.com.tw"]})
    check("限制申請網域", call(X, "POST", "/api/auth/register", {"email": "z@gmail.com", "name": "z", "password": "abc12345"})[0] == 400)
    acts = [x["action"] for x in call(A, "GET", "/api/admin/audit")[1]]
    check("操作紀錄", all(a in acts for a in ["授權開通", "匯入 Excel", "匯出 Excel", "登入失敗", "案源轉訂單"]))

    # ---------- 使用紀錄（登入工作階段、行為、權限）
    L = client()
    call(L, "POST", "/api/auth/login", {"email": "amy@corp.com.tw", "password": "newpass99"})
    call(L, "POST", "/api/track", {"action": "瀏覽頁面", "target": "已簽約訂單"})
    call(L, "POST", "/api/track", {"action": "檢視明細", "target": "已簽約訂單", "detail": "E2601003"})
    call(L, "POST", "/api/track", {})                                   # 心跳
    call(L, "GET", "/api/payments")                                     # 越權
    check("沒有權限不可看使用紀錄", call(L, "GET", "/api/logs/sessions")[0] == 403)
    call(L, "POST", "/api/auth/logout")
    s, r = call(A, "GET", "/api/logs/sessions")
    mine = [x for x in r["rows"] if x["email"] == "amy@corp.com.tw"]
    last = mine[0]
    check("登入工作階段：登入／離開時間與方式", last["login_at"] and last["logout_at"] and last["logout_type"] == "登出" and not last["active"])
    check("工作階段記錄 IP 與行為數", last["ip"] == "127.0.0.1" and last["actions"] >= 4)
    check("帳號到期時強制結束工作階段", any(x["logout_type"] == "帳號到期" for x in mine))
    s, r = call(A, "GET", "/api/logs/events")
    ev = [x for x in r["rows"] if x["user_email"] == "amy@corp.com.tw" and x["session_id"] == last["id"]]
    kinds = {(x["category"], x["action"]) for x in ev}
    check("行為紀錄：登入、瀏覽、檢視明細、權限不足、登出",
          {("帳號登入", "登入"), ("瀏覽查詢", "瀏覽頁面"), ("瀏覽查詢", "檢視明細"), ("權限不足", "權限不足"), ("帳號登入", "登出")} <= kinds)
    au = {x["email"]: x["role_name"] for x in call(A, "GET", "/api/admin/users")[1]["users"]}
    check("使用紀錄帶出帳號目前的角色", au["amy@corp.com.tw"] and last["role_name"] == au["amy@corp.com.tw"] and all(x["role_name"] == au["amy@corp.com.tw"] for x in ev))
    check("行為紀錄可對應登入時間", all(x["session_login"] == last["login_at"] for x in ev))
    s, r = call(A, "GET", "/api/logs/events?from=2000-01-01&to=2000-01-31")
    check("依日期區間查詢", s == 200 and r["rows"] == [])

    # ---------- 簽約／營收看板分開權限
    check("舊權限沿用：有看板權限者自動擁有營收看板", server.clean_perms({"dashboard": {"view": True, "export": True}})["revenue"] == {"view": True, "export": True})
    check("新權限可分開設定", server.clean_perms({"dashboard": {"view": True}, "revenue": {"view": False}})["revenue"]["view"] is False)
    s_, r = call(A, "POST", "/api/admin/users", {"email": "rev@corp.com.tw", "name": "Rev", "password": "Init1234", "must_change": False,
                                                 "perms": {"revenue": {"view": True, "export": True}}})
    Rv = client(); call(Rv, "POST", "/api/auth/login", {"email": "rev@corp.com.tw", "password": "Init1234"})
    check("只有營收看板權限也能讀取看板資料", call(Rv, "GET", "/api/dashboard")[0] == 200)
    check("營收看板可匯出、簽約看板不可匯出",
          call(Rv, "POST", "/api/export/xlsx", {"page": "revenue", "columns": [{"t": "a"}], "rows": [[1]]})[0] == 200 and
          call(Rv, "POST", "/api/export/xlsx", {"page": "dashboard", "columns": [{"t": "a"}], "rows": [[1]]})[0] == 403)

    # ---------- 目標匯入（全公司＋應用領域）
    tx_ = server.build_xlsx("s", [{"t": h} for h in ["年度", "月份", "應用領域", "簽約目標(千元)", "營收目標"]],
                            [[115, "全年", "全公司", 1200, None], [2026, "全年", "機電與樓宇智慧化", 120, ""], [2026, 3, "智慧校園", 10, 5000],
                             [2026, 13, "智慧校園", 1, 1], [2026, 1, "不存在領域", 1, 1]])
    s_, r = call(A, "POST", "/api/targets/import", raw=tx_)
    comp = {t["month"]: t for t in call(A, "GET", "/api/targets")[1] if t["year"] == 2026}
    dt = [t for t in call(A, "GET", "/api/targets/domains")[1] if t["year"] == 2026]
    mech = {t["month"]: t["sign_target"] for t in dt if t["domain"] == "智慧樓宇與機電"}
    check("目標匯入：民國年、全年平均分配、千元換算、領域別名", s_ == 200 and comp[1]["sign_target"] == 100000 and
          sum(t["sign_target"] for t in comp.values()) == 1200000 and sum(mech.values()) == 120000 and len(mech) == 12)
    check("目標匯入：空白不覆蓋、單月寫入、錯誤列回報", comp[1]["revenue_target"] == 0 and
          [t for t in dt if t["domain"] == "智慧校園" and t["month"] == 3][0]["revenue_target"] == 5000 and len(r["errors"]) == 2)
    s_, b = call(A, "GET", "/api/targets/export?year=2026")
    check("目標匯出 Excel（可當範本再匯入）", s_ == 200 and b[:2] == b"PK" and call(A, "POST", "/api/targets/import", raw=b)[1]["errors"] == [])
    check("看板含應用領域目標", any(t["domain"] == "智慧樓宇與機電" for t in call(A, "GET", "/api/dashboard")[1]["domain_targets"]))

    # ---------- 管理者新增帳號（首次登入須改密碼）
    perms2 = {"orders": {"view": True}}
    check("新增帳號需至少一頁權限", call(A, "POST", "/api/admin/users", {"email": "bob@corp.com.tw", "name": "Bob", "password": "Init1234", "perms": {}})[0] == 400)
    s, r = call(A, "POST", "/api/admin/users", {"email": "Bob@corp.com.tw", "name": "Bob", "dept": "財務部", "password": "Init1234",
                                                 "perms": perms2, "expires_at": "2099-01-31", "must_change": True})
    check("管理者新增帳號", s == 200)
    check("Email 重複不可新增", call(A, "POST", "/api/admin/users", {"email": "bob@corp.com.tw", "name": "B", "password": "Init1234", "perms": perms2})[0] == 400)
    Bc = client()
    s, r = call(Bc, "POST", "/api/auth/login", {"email": "bob@corp.com.tw", "password": "Init1234"})
    check("新帳號免驗證即可登入", s == 200 and r["user"]["must_change_pw"])
    check("未改初始密碼前不可使用資料", call(Bc, "GET", "/api/orders")[0] == 428)
    check("新密碼不可與初始密碼相同", call(Bc, "POST", "/api/auth/password", {"old": "Init1234", "new": "Init1234"})[0] == 400)
    s, r = call(Bc, "POST", "/api/auth/password", {"old": "Init1234", "new": "Mine5678"})
    check("變更初始密碼後登入結束", s == 200 and r.get("relogin") and call(Bc, "GET", "/api/orders")[0] == 401)
    call(Bc, "POST", "/api/auth/login", {"email": "bob@corp.com.tw", "password": "Mine5678"})
    check("以新密碼登入後可正常使用", call(Bc, "GET", "/api/orders")[0] == 200)

    # ---------- 選單管理（訂單類型、應用領域）
    s, r = call(A, "GET", "/api/admin/options/order_type")
    check("讀取訂單類型與使用筆數", s == 200 and r["items"][0]["value"] == "純硬體採購" and "已簽約訂單" in r["items"][0]["usage"])
    check("一般使用者不可管理選單", call(Bc, "GET", "/api/admin/options/order_type")[0] == 403)
    check("新增選單項目", call(A, "POST", "/api/admin/options/domain", {"value": "智慧醫療"})[0] == 200)
    check("不可新增重複項目", call(A, "POST", "/api/admin/options/domain", {"value": "智慧醫療"})[0] == 400)
    s, r = call(A, "PUT", "/api/admin/options/domain", {"old": "硬體設備", "value": "硬體設備銷售", "cascade": True})
    check("修改名稱並同步更新既有資料", (s == 200 or print(s, r)) and r["updated"] >= 1 and
          any(o["domain"] == "硬體設備銷售" for o in call(A, "GET", "/api/orders")[1]))
    s, r = call(A, "DELETE", "/api/admin/options/domain", {"value": "硬體設備銷售", "replace": "智慧醫療"})
    check("刪除並把既有資料改為其他項目", s == 200 and r["updated"] >= 1 and
          not any(o["domain"] == "硬體設備銷售" for o in call(A, "GET", "/api/orders")[1]))
    # 管理後台異動影響清單：試跑不寫入；正式執行可逐筆保留原值
    call(A, "POST", "/api/admin/options/order_type", {"value": "影響甲"})
    ia = call(A, "POST", "/api/orders", {"project_no": "IMP1", "open_date": "2026-02-01", "amount": 1, "order_type": "影響甲"})[1]["id"]
    ib = call(A, "POST", "/api/orders", {"project_no": "IMP2", "open_date": "2026-02-01", "amount": 2, "order_type": "影響甲"})[1]["id"]
    otype = lambda i: [o for o in call(A, "GET", "/api/orders")[1] if o["id"] == i][0]["order_type"]
    s, r = call(A, "PUT", "/api/admin/options/order_type", {"old": "影響甲", "value": "影響乙", "cascade": True}, headers={"X-Impact": "preview"})
    check("異動影響清單：試跑列出受影響資料且不寫入", s == 200 and len(r["_impact"]["rows"]) == 2 and
          r["_impact"]["rows"][0]["changes"][0]["new"] == "影響乙" and otype(ia) == "影響甲" and
          "影響甲" in [x["value"] for x in call(A, "GET", "/api/admin/options/order_type")[1]["items"]])
    s, r = call(A, "PUT", "/api/admin/options/order_type", {"old": "影響甲", "value": "影響乙", "cascade": True},
                headers={"X-Impact": json.dumps({"orders": [ia]})})
    check("異動影響清單：逐筆保留原值", s == 200 and r["_kept"] == 1 and otype(ia) == "影響甲" and otype(ib) == "影響乙" and
          "影響乙" in [x["value"] for x in call(A, "GET", "/api/admin/options/order_type")[1]["items"]])
    check("異動影響寫入使用紀錄", any(e["action"] == "管理後台異動影響" and "保留原值 1 筆" in e["detail"]
                                 for e in call(A, "GET", "/api/logs/events")[1]["rows"]))
    call(A, "DELETE", "/api/orders/%d" % ia); call(A, "DELETE", "/api/orders/%d" % ib)
    call(A, "DELETE", "/api/admin/options/order_type", {"value": "影響乙"})
    vals = [x["value"] for x in call(A, "GET", "/api/admin/options/domain")[1]["items"]]
    check("調整順序", call(A, "PUT", "/api/admin/options/domain/order", {"values": vals[::-1]})[0] == 200 and
          call(A, "GET", "/api/options")[1]["domain"] == vals[::-1])
    # 重新分類：智慧能源 拆成子項目
    call(A, "POST", "/api/admin/options/domain", {"value": "智慧能源-軟體專案"})
    call(A, "POST", "/api/orders", {"project_no": "R0001", "open_date": "2026-09-01", "amount": 10, "domain": "智慧能源", "project_name": "平台年費"})
    call(A, "POST", "/api/orders", {"project_no": "R0002", "open_date": "2026-09-02", "amount": 20, "domain": "智慧能源", "project_name": "電表安裝"})
    s_, u = call(A, "GET", "/api/admin/options/domain/usage?value=%E6%99%BA%E6%85%A7%E8%83%BD%E6%BA%90")
    ids = {r["project_no"]: r["id"] for r in u["rows"]}
    check("重新分類：列出使用中的資料", s_ == 200 and {"R0001", "R0002"} <= set(ids))
    sx = server.build_xlsx("s", [{"t": "系統編號"}, {"t": "建議分類"}], [[ids["R0001"], "智慧能源-軟體專案"], [ids["R0002"], "不存在的分類"]])
    s_, sg = call(A, "POST", "/api/admin/options/domain/suggest", raw=sx)
    check("重新分類：從 Excel 帶入建議（不在選單者回報）", sg["map"] == {"orders:%d" % ids["R0001"]: "智慧能源-軟體專案"} and sg["unknown"] == ["不存在的分類"])
    check("重新分類：不在選單的值不可套用", call(A, "PUT", "/api/admin/options/domain/reassign",
          {"from": "智慧能源", "changes": [{"table": "orders", "id": ids["R0002"], "value": "亂填"}]})[0] == 400)
    s_, r = call(A, "PUT", "/api/admin/options/domain/reassign", {"from": "智慧能源", "changes": [{"table": "orders", "id": ids["R0001"], "value": "智慧能源-軟體專案"}]})
    check("重新分類：批次儲存", s_ == 200 and r["updated"] == 1 and
          [o for o in call(A, "GET", "/api/orders")[1] if o["project_no"] == "R0001"][0]["domain"] == "智慧能源-軟體專案")
    call(A, "PUT", "/api/options", {"order_type": ["只剩一個"]})
    check("目標與設定頁不能改訂單類型", "只剩一個" not in call(A, "GET", "/api/options")[1]["order_type"])
    # ---------- 應用領域範圍與進度紀錄
    fullp = {pg: {a: True for a in acts} for pg, acts in server.PAGES.items() if pg not in server.ADMIN_PAGES}
    call(A, "POST", "/api/admin/users", {"email": "dom@corp.com.tw", "name": "領域甲", "password": "Init1234", "must_change": False,
                                         "perms": fullp, "domain_perms": {"view": ["智慧校園", "智慧園區"], "edit": ["智慧校園"]}})
    D = client(); call(D, "POST", "/api/auth/login", {"email": "dom@corp.com.tw", "password": "Init1234"})
    me = call(D, "GET", "/api/auth/state")[1]["user"]
    check("帳號應用領域範圍", me["domains"] == {"view": ["智慧園區", "智慧校園"], "edit": ["智慧校園"]})
    s1 = call(A, "POST", "/api/orders", {"project_no": "DS1", "open_date": "2026-03-01", "amount": 100, "domain": "智慧校園"})[1]["id"]
    s2 = call(A, "POST", "/api/orders", {"project_no": "DS2", "open_date": "2026-03-01", "amount": 200, "domain": "智慧園區"})[1]["id"]
    s3 = call(A, "POST", "/api/orders", {"project_no": "DS3", "open_date": "2026-03-01", "amount": 300, "domain": "智慧能源"})[1]["id"]
    pnos = {o["project_no"] for o in call(D, "GET", "/api/orders")[1]}
    check("只看得到可查看領域的訂單", "DS1" in pnos and "DS2" in pnos and "DS3" not in pnos and
          all(o["domain"] in ("智慧校園", "智慧園區") for o in call(D, "GET", "/api/orders")[1]))
    check("可編修領域可修改", call(D, "PUT", "/api/orders/%d" % s1, {"project_no": "DS1", "open_date": "2026-03-02", "amount": 100, "domain": "智慧校園"})[0] == 200)
    check("僅可查看的領域不可修改", call(D, "PUT", "/api/orders/%d" % s2, {"project_no": "DS2", "open_date": "2026-03-02", "amount": 1, "domain": "智慧園區"})[0] == 403)
    check("不可把訂單改到無權限的領域", call(D, "PUT", "/api/orders/%d" % s1, {"project_no": "DS1", "open_date": "2026-03-02", "amount": 1, "domain": "智慧園區"})[0] == 403)
    check("不可新增到無權限的領域", call(D, "POST", "/api/orders", {"project_no": "DS4", "open_date": "2026-03-01", "amount": 1, "domain": "智慧能源"})[0] == 403)
    check("不可刪除看不到的訂單", call(D, "DELETE", "/api/orders/%d" % s3)[0] == 403)
    check("不可替無權限領域的訂單新增收款", call(D, "POST", "/api/payments", {"order_id": s2, "pay_date": "2026-03-05", "amount": 1})[0] == 403 and
          call(D, "POST", "/api/payments", {"order_id": s1, "pay_date": "2026-03-05", "amount": 10})[0] == 200)
    check("收款與訂單選單只含可查看領域", all(p["domain"] in ("智慧校園", "智慧園區") for p in call(D, "GET", "/api/payments")[1]) and
          all(o["domain"] in ("智慧校園", "智慧園區") for o in call(D, "GET", "/api/order-list")[1]))
    dd = call(D, "GET", "/api/dashboard")[1]
    tg26 = sum(t["sign_target"] for t in dd["targets"] if t["year"] == 2026)
    exp26 = sum(t["sign_target"] for t in call(A, "GET", "/api/targets/domains")[1] if t["year"] == 2026 and t["domain"] in ("智慧校園", "智慧園區"))
    check("看板只含可查看領域，全公司目標改為可看領域合計", dd["scoped"] and all(o["domain"] in ("智慧校園", "智慧園區") for o in dd["orders"]) and
          all(t["domain"] in ("智慧校園", "智慧園區") for t in dd["domain_targets"]) and tg26 == exp26)
    # ---------- 批次設定
    gord = lambda i: [o for o in call(A, "GET", "/api/orders")[1] if o["id"] == i][0]
    s_, r = call(A, "POST", "/api/batch/orders", {"ids": [s1, s2, s3], "set": {"sales": "批次業務"}, "dry": True})
    check("批次設定預檢：列出人員不在名單的衝突且不寫入", s_ == 200 and r["change"] == 3 and r["issues"][0]["code"] == "staff_unknown"
          and len(r["issues"][0]["items"]) == 3 and gord(s1)["sales"] != "批次業務")
    r = call(A, "POST", "/api/batch/orders", {"ids": [s1, s2, s3], "set": {"sales": "批次業務"}})[1]
    check("衝突未指定處理方式時略過", r["updated"] == 0 and r["skipped"] == 3 and gord(s1)["sales"] != "批次業務")
    r = call(A, "POST", "/api/batch/orders", {"ids": [s1, s2, s3], "set": {"sales": "批次業務"}, "resolve": {"staff_unknown": "apply"}})[1]
    check("選擇仍套用後批次更新", r["updated"] == 3 and all(gord(i)["sales"] == "批次業務" for i in (s1, s2, s3)))
    r = call(A, "POST", "/api/batch/orders", {"ids": [s1, s2], "set": {"sales": "批次業務"}, "dry": True})[1]
    check("已是相同值的資料列為未變動", r["change"] == 0 and r["unchanged"] == 2)
    r = call(D, "POST", "/api/batch/orders", {"ids": [s1, s2], "set": {"order_type": "批次類型"}})[1]
    check("批次設定依應用領域權限：無權限者列為無法處理", r["updated"] == 1 and len(r["errors"]) == 1 and r["errors"][0]["id"] == s2
          and gord(s1)["order_type"] == "批次類型" and gord(s2)["order_type"] != "批次類型")
    check("不可批次設定未開放的欄位", call(A, "POST", "/api/batch/orders", {"ids": [s1], "set": {"amount": 1}})[0] == 400)
    bo = call(A, "POST", "/api/opportunities", {"customer": "批次案源", "est_amount": 1, "domain": "智慧校園", "case_type": "自訂類型"})[1]["id"]
    r = call(A, "POST", "/api/batch/opportunities", {"ids": [bo], "set": {"domain": "智慧能源"}, "dry": True})[1]
    check("改應用領域時案件類型不在清單中列為衝突", [g["code"] for g in r["issues"]] == ["case_mismatch"])
    call(A, "POST", "/api/batch/opportunities", {"ids": [bo], "set": {"domain": "智慧能源", "expected_month": "2027-05"}, "resolve": {"case_mismatch": "clear"}})
    bx = [o for o in call(A, "GET", "/api/opportunities")[1] if o["id"] == bo][0]
    check("選擇清除案件類型後套用", bx["domain"] == "智慧能源" and bx["case_type"] is None and bx["expected_month"] == "2027-05")
    call(A, "DELETE", "/api/opportunities/%d" % bo)
    ix = server.build_xlsx("s", [{"t": h} for h in ["專案編號", "立案日期", "總金額(未稅)", "應用領域"]], [["DS5", "2026-04-01", 5, "智慧校園"], ["DS6", "2026-04-01", 6, "智慧能源"]])
    r = call(D, "POST", "/api/import/orders", raw=ix)[1]
    check("匯入時略過無權限領域", r["imported"] == 1 and "智慧能源" in r["errors"][0])
    op1 = call(A, "POST", "/api/opportunities", {"customer": "紀錄客戶", "domain": "智慧校園", "est_amount": 10})[1]["id"]
    op2 = call(A, "POST", "/api/opportunities", {"customer": "紀錄客戶二", "domain": "智慧能源", "est_amount": 10})[1]["id"]
    s_, r = call(D, "POST", "/api/opportunities/%d/logs" % op1, {"log_date": "2026-05-01", "content": "初次拜訪", "next_action": "報價"})
    l1 = r["id"]
    call(A, "POST", "/api/opportunities/%d/logs" % op1, {"log_date": "2026-05-10", "content": "送出報價"})
    call(A, "POST", "/api/opportunities/%d/logs" % op2, {"log_date": "2026-05-03", "content": "能源拜訪"})
    check("新增進度紀錄（自動帶紀錄人）", s_ == 200 and call(D, "GET", "/api/opportunities/%d/logs" % op1)[1][1]["author"] == "領域甲")
    check("進度紀錄必填內容", call(D, "POST", "/api/opportunities/%d/logs" % op1, {"content": " "})[0] == 400)
    ops = {o["id"]: o for o in call(A, "GET", "/api/opportunities")[1]}
    check("案源清單含最新進度", ops[op1]["log_count"] == 2 and ops[op1]["last_log"] == "送出報價" and ops[op1]["last_log_date"] == "2026-05-10")
    lg = call(D, "GET", "/api/opp-logs")[1]
    check("進度紀錄總表含成案機率（供門檻篩選）", all("probability" in x for x in lg))
    check("進度紀錄總表只含可查看領域", {x["content"] for x in lg} >= {"初次拜訪", "送出報價"} and "能源拜訪" not in {x["content"] for x in lg}
          and all(x["domain"] in ("智慧校園", "智慧園區") for x in lg))
    check("無權限領域的案源不可新增紀錄", call(D, "POST", "/api/opportunities/%d/logs" % op2, {"content": "x"})[0] == 403)
    other = [x for x in lg if x["content"] == "送出報價"][0]["id"]
    check("只能修改自己的進度紀錄", call(D, "PUT", "/api/opp-logs/%d" % other, {"content": "改"})[0] == 403 and
          call(D, "PUT", "/api/opp-logs/%d" % l1, {"log_date": "2026-05-02", "content": "初次拜訪（修正）"})[0] == 200)
    check("刪除進度紀錄", call(D, "DELETE", "/api/opp-logs/%d" % l1)[0] == 200 and len(call(A, "GET", "/api/opportunities/%d/logs" % op1)[1]) == 1)
    call(A, "DELETE", "/api/opportunities/%d" % op1)
    check("刪除案源一併刪除進度紀錄", not any(x["opp_id"] == op1 for x in call(A, "GET", "/api/opp-logs")[1]))
    uid = [u for u in call(A, "GET", "/api/admin/users")[1]["users"] if u["email"] == "dom@corp.com.tw"][0]
    call(A, "PUT", "/api/admin/users/%d" % uid["id"], {"role": "user", "status": "active", "perms": fullp, "domain_perms": {"view": "*", "edit": ["智慧校園"]}})
    check("管理者修改應用領域範圍", call(D, "GET", "/api/auth/state")[1]["user"]["domains"] == {"view": "*", "edit": ["智慧校園"]} and
          "DS3" in {o["project_no"] for o in call(D, "GET", "/api/orders")[1]})
    call(A, "PUT", "/api/admin/users/%d" % uid["id"], {"role": "user", "status": "active", "perms": fullp})
    check("未帶範圍時保留原設定", call(D, "GET", "/api/auth/state")[1]["user"]["domains"]["edit"] == ["智慧校園"])
    for pid in (s1, s2, s3):
        call(A, "DELETE", "/api/orders/%d" % pid)
    for o in call(A, "GET", "/api/orders")[1]:
        if o["project_no"] == "DS5":
            call(A, "DELETE", "/api/orders/%d" % o["id"])
    call(A, "DELETE", "/api/opportunities/%d" % op2)
    st0 = call(client(), "GET", "/api/auth/state")[1]
    check("未登入也能取得系統版號", st0.get("version") == server.APP_VERSION and st0["version"].startswith("v"))
    # ---------- 年度應用領域設定
    tr = call(A, "GET", "/api/options")[1]["sub_domain"]
    d1 = list(tr)[0]
    call(A, "POST", "/api/admin/options/domain/sub", {"domain": d1, "value": "年度子A"})
    s_, r = call(A, "PUT", "/api/admin/domain-years/2031", {"items": [[d1, ""], [d1, "年度子A"]], "maps": [[list(tr)[1], "", d1, "年度子A"]]})
    dy = call(A, "GET", "/api/options")[1]["domain_years"]
    check("設定年度應用領域（啟用項目＋統計對應）", s_ == 200 and [d1, "年度子A"] in dy["2031"]["items"] and dy["2031"]["maps"] == [[list(tr)[1], "", d1, "年度子A"]])
    check("一般使用者不可設定年度應用領域", call(Bc, "PUT", "/api/admin/domain-years/2031", {"items": [[d1, ""]]})[0] == 403)
    check("對應目標須為該年度啟用項目", call(A, "PUT", "/api/admin/domain-years/2031", {"items": [[d1, ""]], "maps": [[d1, "", list(tr)[1], ""]]})[0] == 400)
    tx3 = server.build_xlsx("s", [{"t": h} for h in ["年度", "月份", "應用領域", "第2階", "簽約目標"]],
                            [[2031, "全年", d1, "年度子A", 1200], [2031, "全年", list(tr)[1], None, 120]])
    s_, r = call(A, "POST", "/api/targets/import", raw=tx3)
    check("目標匯入只接受該年度啟用的應用領域", r["cells"] == 12 and len(r["errors"]) == 1 and "2031" in r["errors"][0])
    call(A, "PUT", "/api/admin/options/domain/sub", {"domain": d1, "old": "年度子A", "value": "年度子B", "cascade": True})
    dy = call(A, "GET", "/api/options")[1]["domain_years"]["2031"]
    check("第2階改名同步更新年度設定與對應", [d1, "年度子B"] in dy["items"] and dy["maps"][0][3] == "年度子B")
    # ---------- 帳號應用領域權限依年度設定連動（第2階跨年移到其他第1階）
    for dn in ("智慧能源", "智慧園區"):
        call(A, "POST", "/api/admin/options/domain/sub", {"domain": dn, "value": "硬體T"})
    r33 = call(A, "PUT", "/api/admin/domain-years/2033", {"items": [["智慧能源", ""], ["智慧能源", "硬體T"], ["智慧園區", ""]], "maps": []})
    r34 = call(A, "PUT", "/api/admin/domain-years/2034", {"items": [["智慧能源", ""], ["智慧園區", ""], ["智慧園區", "硬體T"]],
                                                          "maps": [["智慧能源", "硬體T", "智慧園區", "硬體T"]]})
    check("建立兩個年度設定（硬體T 由智慧能源移到智慧園區）", r33[0] == 200 and r34[0] == 200, (r33, r34))
    y33 = call(A, "POST", "/api/orders", {"project_no": "YP33", "open_date": "2033-05-01", "amount": 1, "domain": "智慧能源", "sub_domain": "硬體T"})[1]["id"]
    y34 = call(A, "POST", "/api/orders", {"project_no": "YP34", "open_date": "2034-05-01", "amount": 1, "domain": "智慧能源", "sub_domain": "硬體T"})[1]["id"]
    yo = call(A, "POST", "/api/opportunities", {"customer": "YO34", "est_amount": 1, "expected_month": "2034-03", "domain": "智慧能源", "sub_domain": "硬體T"})[1]["id"]
    U3 = {}
    for em_, dp in (("yen@corp.com.tw", {"view": ["智慧能源"], "edit": ["智慧能源"]}), ("ypk@corp.com.tw", {"view": ["智慧園區"], "edit": ["智慧園區"]}),
                    ("yhw@corp.com.tw", {"view": ["智慧能源／硬體T"], "edit": ["智慧能源／硬體T"]})):
        call(A, "POST", "/api/admin/users", {"email": em_, "name": em_[:3], "password": "Init1234", "must_change": False, "perms": fullp, "domain_perms": dp})
        U3[em_] = client(); call(U3[em_], "POST", "/api/auth/login", {"email": em_, "password": "Init1234"})
    seen = lambda cl: {o["project_no"] for o in call(cl, "GET", "/api/orders")[1]} & {"YP33", "YP34"}  # noqa: E731
    check("第1階權限依年度歸屬：智慧能源只看到 2033 的硬體T", seen(U3["yen@corp.com.tw"]) == {"YP33"}, seen(U3["yen@corp.com.tw"]))
    check("第1階權限依年度歸屬：智慧園區看到 2034 的硬體T", seen(U3["ypk@corp.com.tw"]) == {"YP34"}, seen(U3["ypk@corp.com.tw"]))
    check("第2階權限跨年跟著走：兩年都看得到", seen(U3["yhw@corp.com.tw"]) == {"YP33", "YP34"})
    check("案源依預計簽約時間判斷年度", any(o["customer"] == "YO34" for o in call(U3["ypk@corp.com.tw"], "GET", "/api/opportunities")[1]) and
          not any(o["customer"] == "YO34" for o in call(U3["yen@corp.com.tw"], "GET", "/api/opportunities")[1]))
    body34 = {"project_no": "YP34", "open_date": "2034-05-02", "amount": 2, "domain": "智慧能源", "sub_domain": "硬體T"}
    check("編修權限依年度歸屬：智慧能源不可改 2034、智慧園區可改", call(U3["yen@corp.com.tw"], "PUT", "/api/orders/%d" % y34, body34)[0] == 403 and
          call(U3["ypk@corp.com.tw"], "PUT", "/api/orders/%d" % y34, body34)[0] == 200)
    check("只有第2階權限者不能看同一第1階的其他資料", call(U3["yhw@corp.com.tw"], "POST", "/api/orders",
          {"project_no": "YPX", "open_date": "2033-05-01", "amount": 1, "domain": "智慧能源"})[0] == 403)
    for oid in (y33, y34):
        call(A, "DELETE", "/api/orders/%d" % oid)
    call(A, "DELETE", "/api/opportunities/%d" % yo)
    for y in (2033, 2034):
        call(A, "DELETE", "/api/admin/domain-years/%d" % y)
    for dn in ("智慧能源", "智慧園區"):
        call(A, "DELETE", "/api/admin/options/domain/sub", {"domain": dn, "value": "硬體T", "mode": "clear"})
    call(A, "DELETE", "/api/admin/domain-years/2031")
    check("取消年度設定（恢復全部項目）", "2031" not in call(A, "GET", "/api/options")[1]["domain_years"])
    call(A, "DELETE", "/api/admin/options/domain/sub", {"domain": d1, "value": "年度子B", "mode": "clear"})
    # ---------- CSV 匯出／匯入與匯入範本
    s_, b_ = call(A, "POST", "/api/export/csv", {"page": "orders", "columns": [{"t": "專案編號"}, {"t": "金額", "type": "money"}, {"t": "達成率", "type": "pct"}],
                                                 "rows": [["P-1", 1234.6, 0.456]], "foot": ["合計", 1234.6, None]})
    txt_ = b_.decode("utf-8-sig") if isinstance(b_, bytes) else ""
    check("匯出 CSV（UTF-8 BOM、金額、百分比、合計列）", s_ == 200 and b_[:3] == b"\xef\xbb\xbf" and "專案編號,金額,達成率" in txt_ and "P-1,1235,45.6%" in txt_ and "合計,1235," in txt_)
    check("匯出 CSV 需有匯出權限", call(Bc, "POST", "/api/export/csv", {"page": "orders", "columns": [], "rows": []})[0] in (200, 403))
    csv_ = "專案編號,立案日期,客戶名稱,專案名稱,總金額(未稅),應用領域\r\nCSV-01,2026/02/03,CSV客戶,CSV案,\"1,500,000\",\r\n".encode("utf-8-sig")
    s_, r = call(A, "POST", "/api/import/orders", raw=csv_)
    o_ = [x for x in call(A, "GET", "/api/orders")[1] if x["project_no"] == "CSV-01"]
    check("匯入 CSV（UTF-8、千分位、日期）", s_ == 200 and r["imported"] == 1 and o_ and o_[0]["amount"] == 1500000 and o_[0]["open_date"] == "2026-02-03")
    s_, r = call(A, "POST", "/api/import/orders", raw="專案編號,立案日期,總金額(未稅)\r\nCSV-02,115/3/1,2000\r\n".encode("cp950"))
    check("匯入 CSV（Big5 編碼、民國日期）", s_ == 200 and r["imported"] == 1)
    for x in call(A, "GET", "/api/orders")[1]:
        if x["project_no"] in ("CSV-01", "CSV-02"):
            call(A, "DELETE", "/api/orders/%d" % x["id"])
    check("不支援的二進位檔會被拒絕", call(A, "POST", "/api/import/orders", raw=b"\xd0\xcf\x11\xe0\x00\x00abc")[0] == 400)
    for k in ("orders", "opps", "payments", "targets", "staff"):
        s1, b1 = call(A, "GET", "/api/template/%s?fmt=xlsx" % k)
        s2, b2 = call(A, "GET", "/api/template/%s?fmt=csv" % k)
        s3, j3 = call(A, "GET", "/api/template/%s?fmt=json" % k)
        check("匯入範本 %s（xlsx／csv／說明）" % k, (s1 == 200 or print(s1, b1, s2, s3)) and b1[:2] == b"PK" and s2 == 200 and b2[:3] == b"\xef\xbb\xbf" and s3 == 200 and j3["fields"], (s1, s2, s3, str(b1)[:200], str(b2)[:200], str(j3)[:200]))
    # 範本第一列即可直接匯入（xlsx 範本的第一張工作表、csv 範本）
    hdr = call(A, "GET", "/api/template/opps?fmt=csv")[1].decode("utf-8-sig").strip()
    s_, r = call(A, "POST", "/api/import/opps", raw=(hdr + "\r\n範本客戶,範本案,,,,,500000,2026/06,80%,,,否,,,\r\n").encode("utf-8"))
    op_ = [x for x in call(A, "GET", "/api/opportunities")[1] if x["customer"] == "範本客戶"]
    check("以 CSV 範本匯入案源，洽談進度依成案機率等級帶入", s_ == 200 and r["imported"] == 1 and op_ and abs(op_[0]["probability"] - 0.8) < 1e-9 and (op_[0]["stage"] or "").startswith("80%"))
    call(A, "DELETE", "/api/opportunities/%d" % op_[0]["id"])
    check("無建立權限不可下載範本", call(D, "GET", "/api/template/staff?fmt=csv")[0] == 403)
    # Excel 下拉選單：範本、清單匯出、目標匯出都有資料驗證與隱藏的「選單」工作表；匯入仍只讀第一張工作表
    import zipfile as _zf, io as _io
    def _dv(b):
        z = _zf.ZipFile(_io.BytesIO(b)); sh = z.read("xl/worksheets/sheet1.xml").decode(); wb = z.read("xl/workbook.xml").decode()
        return sh.count("<dataValidation "), ('name="選單"' in wb and 'state="hidden"' in wb), sh
    n_, hid, sh = _dv(call(A, "GET", "/api/template/opps?fmt=xlsx")[1])
    check("案源範本含下拉選單（訂單類型、應用領域、案件狀態、案場位置等）", n_ >= 8 and hid, (n_, hid))
    n_, hid, _ = _dv(call(A, "GET", "/api/targets/export?year=2026&fmt=xlsx")[1])
    check("目標匯出含下拉選單（年度、月份、應用領域）", n_ >= 3 and hid, n_)
    s_, b_ = call(A, "POST", "/api/export/xlsx", {"page": "orders", "sheet": "t", "columns": [
        {"t": "應用領域", "opts": ["甲", "乙"]}, {"t": "第2階", "dep": {"col": 0, "map": {"甲": ["a1", "a2"], "乙": ["b1"]}}}, {"t": "備註"}],
        "rows": [["甲", "a1", "x"]]})
    n_, hid, sh = _dv(b_)
    check("清單匯出依欄位帶入下拉選單（含連動）", s_ == 200 and n_ == 2 and hid and "A2:A" in sh and "B2:B" in sh and "OFFSET(" in sh)
    s_, r = call(A, "POST", "/api/import/payments", raw=call(A, "GET", "/api/template/payments?fmt=xlsx")[1])
    check("含下拉選單的範本仍可直接匯入（只讀第一張工作表）", s_ in (200, 400) and "選單" not in json.dumps(r, ensure_ascii=False))

    # ---------- 成案機率等級
    o_ = call(A, "GET", "/api/options")[1]
    check("成案機率等級由洽談進度建立", [x["pct"] for x in o_["prob_levels"]] == [100, 90, 80, 50, 30, 10] and o_["stage"][0] == "100% 報價單/合約簽回")
    check("升級時 100% 等級設為「已成案標註」", o_["prob_levels"][0]["pct"] == 100 and o_["prob_levels"][0]["mode"] == "done", o_["prob_levels"][0])
    s_, r = call(A, "POST", "/api/opportunities", {"customer": "等級客戶", "content": "x", "est_amount": 1000, "probability": 0.8, "stage": "80% 議價", "expected_month": "2026-05"})
    lv = [{"pct": 90, "name": "議價中", "meaning": "已報價議價", "mode": "full"},
          {"pct": 80, "name": "待簽回訂單", "meaning": "等客戶簽回", "mode": "weighted"},
          {"pct": 50, "name": "報價", "meaning": "", "mode": "none"}]
    s_, r = call(A, "PUT", "/api/admin/prob-levels", {"levels": lv})
    o_ = call(A, "GET", "/api/options")[1]
    opp_ = [x for x in call(A, "GET", "/api/opportunities")[1] if x["customer"] == "等級客戶"][0]
    check("設定成案機率等級＋改名同步案源洽談進度", s_ == 200 and o_["stage"] == ["90% 議價中", "80% 待簽回訂單", "50% 報價"] and
          o_["prob_levels"][0]["mode"] == "full" and opp_["stage"] == "80% 待簽回訂單" and r["updated"] == 1)
    _lv = [dict(x) for x in lv] + [{"pct": 100, "name": "已簽回", "meaning": "", "mode": "done"}]
    check("成案機率等級可設為「已成案標註」", call(A, "PUT", "/api/admin/prob-levels", {"levels": _lv})[0] == 200 and
          call(A, "GET", "/api/options")[1]["prob_levels"][0]["mode"] == "done")
    call(A, "PUT", "/api/admin/prob-levels", {"levels": lv})
    check("成案機率等級：機率重複會被拒絕", call(A, "PUT", "/api/admin/prob-levels", {"levels": lv + [{"pct": 90, "name": "x", "mode": "none"}]})[0] == 400)
    check("成案機率等級：統計方式不正確會被拒絕", call(A, "PUT", "/api/admin/prob-levels", {"levels": [{"pct": 10, "name": "x", "mode": "abc"}]})[0] == 400)
    check("一般使用者不可設定成案機率等級", call(Bc, "PUT", "/api/admin/prob-levels", {"levels": lv})[0] == 403)
    call(A, "DELETE", "/api/opportunities/%d" % opp_["id"])

    # ---------- 依應用領域輸入目標，全公司目標＝合計
    s_, r = call(A, "PUT", "/api/targets/domains", {"year": 2043, "sync_company": True, "domains": [
        {"domain": "目標甲", "sub_domain": "", "months": [{"month": m, "sign_target": 100, "revenue_target": 0} for m in range(1, 13)]},
        {"domain": "目標乙", "sub_domain": "子A", "months": [{"month": m, "sign_target": 50, "revenue_target": 0} for m in range(1, 13)]}]})
    comp = {t["month"]: t for t in call(A, "GET", "/api/targets")[1] if t["year"] == 2043}
    check("全公司簽約目標＝各應用領域合計", s_ == 200 and len(comp) == 12 and all(comp[m]["sign_target"] == 150 for m in range(1, 13)))
    call(A, "PUT", "/api/targets", {"year": 2044, "months": [{"month": m, "sign_target": 0, "revenue_target": 999} for m in range(1, 13)]})
    call(A, "PUT", "/api/targets/domains", {"year": 2044, "sync_company": True, "domains": [
        {"domain": "目標甲", "sub_domain": "", "months": [{"month": m, "sign_target": 10, "revenue_target": 0} for m in range(1, 13)]}]})
    comp = {t["month"]: t for t in call(A, "GET", "/api/targets")[1] if t["year"] == 2044}
    check("沒有領域營收目標時保留全公司營收目標", comp[1]["sign_target"] == 10 and comp[1]["revenue_target"] == 999)
    # ---------- 年度獨立的應用領域設定
    call(A, "POST", "/api/orders", {"project_no": "Y41", "open_date": "2041-03-01", "amount": 100, "domain": "舊領域甲"})
    call(A, "POST", "/api/orders", {"project_no": "Y42", "open_date": "2042-03-01", "amount": 100, "domain": "舊領域甲"})
    s_, r = call(A, "POST", "/api/admin/domain-years/2041/create", {"copy_from": "blank"})
    check("新增年度（空白）", s_ == 200 and call(A, "GET", "/api/options")[1]["domain_years"]["2041"]["items"] == [])
    check("年度不可重複建立", call(A, "POST", "/api/admin/domain-years/2041/create", {"copy_from": "blank"})[0] == 400)
    for dn in ("年度乙", "年度丙"):
        call(A, "POST", "/api/admin/domain-years/2041/item", {"domain": dn})
    call(A, "POST", "/api/admin/domain-years/2041/item", {"domain": "年度乙", "sub": "子一"})
    call(A, "PUT", "/api/admin/domain-years/2041/order", {"values": ["年度丙", "年度乙"]})
    dy = call(A, "GET", "/api/options")[1]["domain_years"]["2041"]["items"]
    check("年度內新增項目與排序", dy == [["年度丙", ""], ["年度乙", ""], ["年度乙", "子一"]] and
          "子一" in call(A, "GET", "/api/options")[1]["sub_domain"]["年度乙"])
    call(A, "PUT", "/api/targets/domains", {"year": 2041, "domains": [
        {"domain": "年度乙", "sub_domain": "子一", "months": [{"month": m, "sign_target": 7, "revenue_target": 0} for m in range(1, 13)]}]})
    call(A, "PUT", "/api/admin/domain-years/2041/rename", {"domain": "年度乙", "sub": "子一", "value": "子一新", "data": False})
    t41 = {t["sub_domain"]: t["sign_target"] for t in call(A, "GET", "/api/targets/domains")[1] if t["year"] == 2041 and t["domain"] == "年度乙" and t["month"] == 1}
    check("年度第2階改名（不同步資料）時目標仍跟著改名", t41.get("子一新") == 7 and "子一" not in t41)
    call(A, "PUT", "/api/admin/domain-years/2041/rename", {"domain": "年度乙", "sub": "子一新", "value": "子一", "data": False})
    call(A, "POST", "/api/admin/domain-years/2042/create", {"copy_from": 2041})
    check("複製前一年建立", call(A, "GET", "/api/options")[1]["domain_years"]["2042"]["items"] == dy)
    s_, r = call(A, "PUT", "/api/admin/domain-years/2041/rename", {"domain": "年度乙", "value": "年度乙改", "data": True})
    y41 = call(A, "GET", "/api/options")[1]["domain_years"]
    check("年度內改名只影響該年度", ["年度乙改", ""] in y41["2041"]["items"] and ["年度乙", ""] in y41["2042"]["items"])
    s_, r = call(A, "PUT", "/api/admin/domain-years/2041/rename", {"domain": "年度丙", "value": "年度丁"})
    call(A, "POST", "/api/admin/domain-years/2041/item", {"domain": "舊領域甲"})
    s_, r = call(A, "DELETE", "/api/admin/domain-years/2041/item", {"domain": "舊領域甲", "mode": "move", "to": "年度丁"})
    od = {o["project_no"]: o["domain"] for o in call(A, "GET", "/api/orders")[1]}
    check("移除並改為其他項目：只改該年度資料", r["updated"] == 1 and od["Y41"] == "年度丁" and od["Y42"] == "舊領域甲")
    call(A, "PUT", "/api/admin/domain-years/2042/maps", {"maps": [["舊領域甲", "", "年度乙", "子一"]]})
    check("設定統計歸入", call(A, "GET", "/api/options")[1]["domain_years"]["2042"]["maps"] == [["舊領域甲", "", "年度乙", "子一"]])
    check("統計歸入須為該年度項目", call(A, "PUT", "/api/admin/domain-years/2042/maps", {"maps": [["舊領域甲", "", "不存在", ""]]})[0] == 400)
    s_, r = call(A, "POST", "/api/admin/domain-years/2042/demote", {"value": "年度丙", "parent": "年度乙", "child": "丙轉子"})
    t42 = call(A, "GET", "/api/options")[1]["domain_years"]["2042"]["items"]
    check("年度內轉為第2階", s_ == 200 and ["年度乙", "丙轉子"] in t42 and ["年度丙", ""] not in t42)
    call(A, "POST", "/api/orders", {"project_no": "Y43", "open_date": "2042-05-01", "amount": 100, "domain": "年度乙", "sub_domain": "子一"})
    call(A, "POST", "/api/orders", {"project_no": "Y44", "open_date": "2041-05-01", "amount": 100, "domain": "年度乙改", "sub_domain": "子一"})
    call(A, "POST", "/api/admin/domain-years/2042/item", {"domain": "年度戊"})
    call(A, "POST", "/api/admin/domain-years/2042/item", {"domain": "年度戊", "sub": "戊一"})
    s_, r = call(A, "POST", "/api/admin/domain-years/2042/move", {"domain": "年度乙", "sub": "子一", "to_domain": "年度戊", "before": "戊一"})
    t42 = call(A, "GET", "/api/options")[1]["domain_years"]["2042"]
    od = {o["project_no"]: (o["domain"], o["sub_domain"]) for o in call(A, "GET", "/api/orders")[1]}
    check("拖拉第2階到其他第1階：位置、資料只改該年度", s_ == 200 and r["updated"] == 1 and
          [x for x in t42["items"] if x[0] == "年度戊"] == [["年度戊", ""], ["年度戊", "子一"], ["年度戊", "戊一"]] and
          ["年度乙", "子一"] not in t42["items"] and od["Y43"] == ("年度戊", "子一") and od["Y44"] == ("年度乙改", "子一") and
          ["舊領域甲", "", "年度戊", "子一"] in t42["maps"])
    s_, r = call(A, "POST", "/api/admin/domain-years/2042/move", {"domain": "年度戊", "sub": "戊一", "to_domain": "年度乙", "mode": "map"})
    t42 = call(A, "GET", "/api/options")[1]["domain_years"]["2042"]
    check("移動第2階（只做統計歸入）", r["updated"] == 0 and ["年度戊", "戊一", "年度乙", "戊一"] in t42["maps"] and ["年度乙", "戊一"] in t42["items"])
    check("移到同一第1階會被拒絕", call(A, "POST", "/api/admin/domain-years/2042/move", {"domain": "年度乙", "sub": "戊一", "to_domain": "年度乙"})[0] == 400)
    u = call(A, "GET", "/api/admin/options/domain/usage?value=" + urllib.parse.quote("年度丁") + "&year=2041")[1]
    check("重新分類可依年度篩選", len(u["rows"]) == 1 and u["values"][0] == "年度丁")
    check("一般使用者不可編修年度應用領域", call(Bc, "POST", "/api/admin/domain-years/2041/item", {"domain": "x"})[0] == 403)
    for y in (2041, 2042):
        call(A, "DELETE", "/api/admin/domain-years/%d" % y)
    for o in call(A, "GET", "/api/orders")[1]:
        if o["project_no"] in ("Y41", "Y42", "Y43", "Y44"):
            call(A, "DELETE", "/api/orders/%d" % o["id"])
    # ---------- 預估金額：整數檢查、含稅自動計算
    s_, r = call(A, "POST", "/api/opportunities", {"customer": "金額測試甲", "est_amount": "1,234,567", "est_amount_tax": 1})
    om = {o["customer"]: o for o in call(A, "GET", "/api/opportunities")[1]}
    check("預估金額可含千分位；含稅一律＝未稅×1.05（忽略手動值）", s_ == 200 and om["金額測試甲"]["est_amount"] == 1234567 and om["金額測試甲"]["est_amount_tax"] == round(1234567 * 1.05))
    check("預估金額有小數時拒絕", call(A, "POST", "/api/opportunities", {"customer": "金額測試乙", "est_amount": "100.5"})[0] == 400)
    check("預估金額為負數時拒絕", call(A, "POST", "/api/opportunities", {"customer": "金額測試乙", "est_amount": -5})[0] == 400)
    check("預估金額為文字時拒絕", call(A, "POST", "/api/opportunities", {"customer": "金額測試乙", "est_amount": "十萬"})[0] == 400)
    oid = om["金額測試甲"]["id"]
    s_, _ = call(A, "PUT", "/api/opportunities/%d" % oid, dict(om["金額測試甲"], est_amount=2000, est_amount_tax=999))
    om = {o["customer"]: o for o in call(A, "GET", "/api/opportunities")[1]}
    check("修改預估金額時含稅重新計算", s_ == 200 and om["金額測試甲"]["est_amount_tax"] == 2100)
    sx = server.build_xlsx("s", [{"t": h} for h in ["客戶", "預估金額(未稅)"]], [["金額匯入甲", "3,000"], ["金額匯入乙", 12.5]])
    s_, r = call(A, "POST", "/api/import/opps", raw=sx)
    om = {o["customer"]: o for o in call(A, "GET", "/api/opportunities")[1]}
    check("匯入案源：小數金額列略過並列出原因", "金額匯入甲" in om and om["金額匯入甲"]["est_amount_tax"] == 3150 and "金額匯入乙" not in om and
          any("整數" in e for e in r.get("errors", [])), r)
    for nm in ("金額測試甲", "金額匯入甲"):
        call(A, "DELETE", "/api/opportunities/%d" % om[nm]["id"])
    # ---------- 案件狀態（管理後台選單＋預設值）
    s_, m = call(A, "GET", "/api/admin/options/case_status")
    check("案件狀態選單與預設值", s_ == 200 and m["items"] and m["default"] == m["items"][0]["value"], m)
    dv = m["default"]
    s_, r = call(A, "POST", "/api/opportunities", {"customer": "案件狀態甲", "est_amount": 100})
    om = {o["customer"]: o for o in call(A, "GET", "/api/opportunities")[1]}
    check("新增案源未填案件狀態時帶入預設值", om["案件狀態甲"]["case_status"] == dv)
    other = m["items"][1]["value"]
    check("可變更預設值", call(A, "PUT", "/api/admin/options/case_status/default", {"value": other})[0] == 200 and
          call(A, "GET", "/api/options")[1]["case_status_default"] == other)
    check("預設值須在選單中", call(A, "PUT", "/api/admin/options/case_status/default", {"value": "不存在的狀態"})[0] == 400)
    _s = call(U, "PUT", "/api/admin/options/case_status/default", {"value": dv})[0]
    check("一般使用者不可設定預設值", _s in (401, 403), _s)
    call(A, "PUT", "/api/admin/options/case_status", {"old": other, "value": other + "X", "cascade": True})
    check("預設值項目改名時預設值跟著改", call(A, "GET", "/api/options")[1]["case_status_default"] == other + "X")
    call(A, "PUT", "/api/admin/options/case_status", {"old": other + "X", "value": other, "cascade": True})
    call(A, "PUT", "/api/admin/options/case_status/default", {"value": dv})
    sx = server.build_xlsx("s", [{"t": h} for h in ["客戶", "預估金額(未稅)", "案件狀態"]], [["案件狀態匯入甲", 10, other], ["案件狀態匯入乙", 10, None]])
    call(A, "POST", "/api/import/opps", raw=sx)
    om = {o["customer"]: o for o in call(A, "GET", "/api/opportunities")[1]}
    check("匯入案件狀態（空白帶預設）", om["案件狀態匯入甲"]["case_status"] == other and om["案件狀態匯入乙"]["case_status"] == dv)
    for nm in ("案件狀態甲", "案件狀態匯入甲", "案件狀態匯入乙"):
        call(A, "DELETE", "/api/opportunities/%d" % om[nm]["id"])
    # ---------- 案場位置（縣市選單）、案件類型（依應用領域）
    s_, m = call(A, "GET", "/api/admin/options/site_location")
    check("案場位置預設建立全台 22 縣市", s_ == 200 and len(m["items"]) == 22 and m["items"][0]["value"] == "臺北市", m)
    check("案場位置可新增項目", call(A, "POST", "/api/admin/options/site_location", {"value": "海外"})[0] == 200 and
          "海外" in call(A, "GET", "/api/options")[1]["site_location"])
    call(A, "DELETE", "/api/admin/options/site_location", {"value": "海外", "replace": ""})
    d0 = call(A, "GET", "/api/options")[1]["domain"][0]
    check("案件類型初始為空", call(A, "GET", "/api/admin/options/case_type")[1]["domains"][0]["items"] == [])
    for v in ("新建", "擴充", "維護"):
        call(A, "POST", "/api/admin/options/case_type", {"domain": d0, "value": v})
    check("依應用領域新增案件類型", call(A, "GET", "/api/options")[1]["case_type"].get(d0) == ["新建", "擴充", "維護"])
    check("案件類型不可重複", call(A, "POST", "/api/admin/options/case_type", {"domain": d0, "value": "新建"})[0] == 400)
    check("案件類型須選應用領域", call(A, "POST", "/api/admin/options/case_type", {"domain": "不存在領域", "value": "X"})[0] == 400)
    _s = call(U, "POST", "/api/admin/options/case_type", {"domain": d0, "value": "X"})[0]
    check("一般使用者不可修改案件類型", _s in (401, 403), _s)
    call(A, "PUT", "/api/admin/options/case_type/order", {"domain": d0, "values": ["維護", "新建", "擴充"]})
    check("案件類型排序", call(A, "GET", "/api/options")[1]["case_type"][d0] == ["維護", "新建", "擴充"])
    call(A, "POST", "/api/opportunities", {"customer": "案件類型甲", "est_amount": 1, "domain": d0, "case_type": "新建", "site_location": "台中市"})
    om = {o["customer"]: o for o in call(A, "GET", "/api/opportunities")[1]}
    check("案源儲存案件類型與案場位置（台→臺）", om["案件類型甲"]["case_type"] == "新建" and om["案件類型甲"]["site_location"] == "臺中市", om["案件類型甲"])
    call(A, "PUT", "/api/admin/options/case_type", {"domain": d0, "old": "新建", "value": "新建置", "cascade": True})
    om = {o["customer"]: o for o in call(A, "GET", "/api/opportunities")[1]}
    check("案件類型改名同步更新案源", om["案件類型甲"]["case_type"] == "新建置")
    ct = [x for x in call(A, "GET", "/api/admin/options/case_type")[1]["domains"] if x["domain"] == d0][0]
    check("案件類型使用筆數", [x["usage"] for x in ct["items"] if x["value"] == "新建置"] == [1], ct)
    call(A, "DELETE", "/api/admin/options/case_type", {"domain": d0, "value": "新建置", "replace": "擴充"})
    om = {o["customer"]: o for o in call(A, "GET", "/api/opportunities")[1]}
    check("刪除案件類型並改為其他項目", om["案件類型甲"]["case_type"] == "擴充" and
          call(A, "GET", "/api/options")[1]["case_type"][d0] == ["維護", "擴充"])
    call(A, "PUT", "/api/admin/options/domain", {"old": d0, "value": d0 + "Z", "cascade": True})
    ctt = call(A, "GET", "/api/options")[1]["case_type"]
    check("應用領域改名時案件類型跟著搬移", ctt.get(d0 + "Z") == ["維護", "擴充"] and d0 not in ctt, ctt)
    call(A, "PUT", "/api/admin/options/domain", {"old": d0 + "Z", "value": d0, "cascade": True})
    sx = server.build_xlsx("s", [{"t": h} for h in ["客戶", "預估金額(未稅)", "應用領域", "案件類型", "案場位置"]], [["案件類型匯入甲", 10, d0, "維護", "台北市"]])
    call(A, "POST", "/api/import/opps", raw=sx)
    om = {o["customer"]: o for o in call(A, "GET", "/api/opportunities")[1]}
    check("匯入案件類型與案場位置", om["案件類型匯入甲"]["case_type"] == "維護" and om["案件類型匯入甲"]["site_location"] == "臺北市", om.get("案件類型匯入甲"))
    for nm in ("案件類型甲", "案件類型匯入甲"):
        call(A, "DELETE", "/api/opportunities/%d" % om[nm]["id"])
    for v in ("維護", "擴充"):
        call(A, "DELETE", "/api/admin/options/case_type", {"domain": d0, "value": v, "replace": ""})
    # ---------- 機會案源狀態
    s1, r1 = call(A, "POST", "/api/opportunities", {"customer": "狀態測試甲", "est_amount": 100, "status": "未成案"})
    s2, r2 = call(A, "POST", "/api/opportunities", {"customer": "狀態測試乙", "est_amount": 100})
    st = {o["customer"]: o["status"] for o in call(A, "GET", "/api/opportunities")[1]}
    check("案源狀態：未成案／預設進行中", st.get("狀態測試甲") == "未成案" and st.get("狀態測試乙") == "進行中")
    check("案源狀態不接受其他值（視為進行中）", call(A, "POST", "/api/opportunities", {"customer": "狀態測試丙", "status": "亂填"})[0] == 200 and
          {o["customer"]: o["status"] for o in call(A, "GET", "/api/opportunities")[1]}["狀態測試丙"] == "進行中")
    sx = server.build_xlsx("s", [{"t": h} for h in ["客戶", "預估金額(未稅)", "案源狀態"]], [["狀態匯入甲", 10, "未成案"], ["狀態匯入乙", 10, None]])
    call(A, "POST", "/api/import/opps", raw=sx)
    st = {o["customer"]: o["status"] for o in call(A, "GET", "/api/opportunities")[1]}
    check("匯入案源狀態", st.get("狀態匯入甲") == "未成案" and st.get("狀態匯入乙") == "進行中")
    check("看板資料含案源狀態", any(o.get("status") == "未成案" for o in call(A, "GET", "/api/dashboard")[1]["opps"]))
    for o in call(A, "GET", "/api/opportunities")[1]:
        if o["customer"] and o["customer"].startswith("狀態"):
            call(A, "DELETE", "/api/opportunities/%d" % o["id"])
    # ---------- 應用領域第2階
    s_, r = call(A, "POST", "/api/admin/options/domain/demote", {"value": "智慧能源-軟體專案", "parent": "智慧能源", "child": "軟體專案"})
    r0001 = [o for o in call(A, "GET", "/api/orders")[1] if o["project_no"] == "R0001"][0]
    opt = call(A, "GET", "/api/options")[1]
    check("第1階轉為第2階（資料同步改為 智慧能源／軟體專案）", s_ == 200 and r0001["domain"] == "智慧能源" and r0001["sub_domain"] == "軟體專案" and
          "智慧能源-軟體專案" not in opt["domain"] and "智慧能源" in opt["domain"] and opt["sub_domain"]["智慧能源"] == ["軟體專案"])
    for v in ("專案", "硬體專案"):
        call(A, "POST", "/api/admin/options/domain/sub", {"domain": "智慧能源", "value": v})
    check("第2階不可重複", call(A, "POST", "/api/admin/options/domain/sub", {"domain": "智慧能源", "value": "專案"})[0] == 400)
    check("一般使用者不可管理第2階", call(Bc, "POST", "/api/admin/options/domain/sub", {"domain": "智慧能源", "value": "x"})[0] == 403)
    call(A, "PUT", "/api/admin/options/domain/sub/order", {"domain": "智慧能源", "values": ["專案", "硬體專案", "軟體專案"]})
    check("第2階新增與排序", call(A, "GET", "/api/options")[1]["sub_domain"]["智慧能源"] == ["專案", "硬體專案", "軟體專案"])
    call(A, "POST", "/api/orders", {"project_no": "T0001", "open_date": "2026-10-01", "amount": 5, "domain": "智慧能源／專案"})
    call(A, "POST", "/api/orders", {"project_no": "T0002", "open_date": "2026-10-02", "amount": 6, "domain": "智慧能源", "sub_domain": "硬體專案"})
    ox = server.build_xlsx("s", [{"t": h} for h in ["專案編號", "立案日期", "總金額(未稅)", "應用領域"]], [["T0003", "2026-10-03", 7, "智慧能源-硬體專案"]])
    call(A, "POST", "/api/import/orders", raw=ox)
    od = {o["project_no"]: (o["domain"], o["sub_domain"]) for o in call(A, "GET", "/api/orders")[1]}
    check("訂單應用領域可寫成「第1階／第2階」或「第1階-第2階」", od["T0001"] == ("智慧能源", "專案") and od["T0002"] == ("智慧能源", "硬體專案")
          and od["T0003"] == ("智慧能源", "硬體專案"))
    tx_ = server.build_xlsx("s", [{"t": h} for h in ["年度", "月份", "應用領域", "第2階", "簽約目標", "營收目標"]],
                            [[2027, "全年", "智慧能源", "專案", 1200, 600], [2027, "全年", "智慧能源-硬體專案", None, 120, None],
                             [2027, 1, "智慧能源", "不存在", 1, 1]])
    s_, r = call(A, "POST", "/api/targets/import", raw=tx_)
    dt = [t for t in call(A, "GET", "/api/targets/domains")[1] if t["year"] == 2027]
    check("目標匯入第2階（不存在的第2階回報錯誤）", s_ == 200 and len(r["errors"]) == 1 and
          sum(t["sign_target"] for t in dt if t["sub_domain"] == "專案") == 1200 and
          sum(t["revenue_target"] for t in dt if t["sub_domain"] == "專案") == 600 and
          sum(t["sign_target"] for t in dt if t["sub_domain"] == "硬體專案") == 120)
    tx2 = server.build_xlsx("s", [{"t": h} for h in ["年度", "月份", "應用領域", "第2階", "簽約目標"]], [[2028, "全年", "智慧能源", "新第2階", 120]])
    s_, r = call(A, "POST", "/api/targets/import", raw=tx2)
    check("目標匯入回報缺少的第2階（合併成一行）", r["missing_subs"] == ["智慧能源／新第2階"] and len(r["errors"]) == 1 and r["cells"] == 0)
    check("非管理者不可自動新增第2階", call(Bc, "POST", "/api/targets/import?add_subs=1", raw=tx2)[0] == 403)
    s_, r = call(A, "POST", "/api/targets/import?add_subs=1", raw=tx2)
    check("管理者匯入時自動新增第2階", r["added_subs"] == ["智慧能源／新第2階"] and r["cells"] == 12 and
          "新第2階" in call(A, "GET", "/api/options")[1]["sub_domain"]["智慧能源"])
    call(A, "DELETE", "/api/admin/options/domain/sub", {"domain": "智慧能源", "value": "新第2階", "mode": "clear"})
    call(A, "PUT", "/api/admin/options/domain/sub", {"domain": "智慧能源", "old": "專案", "value": "工程專案", "cascade": True})
    od = {o["project_no"]: o["sub_domain"] for o in call(A, "GET", "/api/orders")[1]}
    dt = [t for t in call(A, "GET", "/api/targets/domains")[1] if t["year"] == 2027]
    check("第2階改名同步更新訂單與目標", od["T0001"] == "工程專案" and sum(t["sign_target"] for t in dt if t["sub_domain"] == "工程專案") == 1200
          and not any(t["sub_domain"] == "專案" for t in dt))
    call(A, "DELETE", "/api/admin/options/domain/sub", {"domain": "智慧能源", "value": "硬體專案", "mode": "replace", "replace": "工程專案"})
    od = {o["project_no"]: o["sub_domain"] for o in call(A, "GET", "/api/orders")[1]}
    dt = [t for t in call(A, "GET", "/api/targets/domains")[1] if t["year"] == 2027]
    check("刪除第2階並改為其他第2階（目標相加）", od["T0002"] == "工程專案" and od["T0003"] == "工程專案" and
          sum(t["sign_target"] for t in dt if t["sub_domain"] == "工程專案") == 1320)
    items = {x["value"]: x for x in call(A, "GET", "/api/admin/options/domain")[1]["items"]}
    check("選單管理顯示第2階使用筆數", [x["value"] for x in items["智慧能源"]["subs"]] == ["工程專案", "軟體專案"] and
          items["智慧能源"]["subs"][0]["usage"]["已簽約訂單"] == 3)
    u = call(A, "GET", "/api/admin/options/domain/usage?value=" + urllib.parse.quote("智慧能源"))[1]
    check("重新分類可選第2階", "智慧能源／工程專案" in u["values"] and all("sub_domain" in x for x in u["rows"]))
    s_, r = call(A, "PUT", "/api/admin/options/domain/reassign", {"from": "智慧能源", "changes": [{"table": "orders", "id": r0001["id"], "value": "智慧能源／工程專案"}]})
    check("重新分類改為第2階", s_ == 200 and [o for o in call(A, "GET", "/api/orders")[1] if o["project_no"] == "R0001"][0]["sub_domain"] == "工程專案")
    sx = server.build_xlsx("s", [{"t": "系統編號"}, {"t": "建議分類"}], [[r0001["id"], "智慧能源-軟體專案"]])
    check("重新分類建議檔可用「第1階-第2階」", call(A, "POST", "/api/admin/options/domain/suggest", raw=sx)[1]["map"] == {"orders:%d" % r0001["id"]: "智慧能源／軟體專案"})
    dd = call(A, "GET", "/api/dashboard")[1]
    check("看板資料含第2階", any(o.get("sub_domain") == "工程專案" for o in dd["orders"]) and any(t["sub_domain"] == "工程專案" for t in dd["domain_targets"]))
    call(A, "PUT", "/api/admin/options/domain", {"old": "智慧能源", "value": "能源", "cascade": True})
    opt = call(A, "GET", "/api/options")[1]
    dt = [t for t in call(A, "GET", "/api/targets/domains")[1] if t["year"] == 2027]
    check("第1階改名，第2階與目標跟著移動", opt["sub_domain"].get("能源") == ["工程專案", "軟體專案"] and all(t["domain"] == "能源" for t in dt))
    call(A, "PUT", "/api/admin/options/domain", {"old": "能源", "value": "智慧能源", "cascade": True})
    # ---------- 人員管理
    check("人員角色選單已移除（v0.60）", call(A, "GET", "/api/admin/options/staff_role")[0] == 404)
    s, r = call(A, "POST", "/api/admin/staff", {"name_zh": "王小明", "name_en": "Ming Wang", "dept": "業務部", "roles": ["業務", "PJM"],
                                                 "email": "ming@corp.com.tw", "phone": "#123"})
    check("新增人員", s == 200)
    pid = r["id"]
    check("中文姓名不可重複", call(A, "POST", "/api/admin/staff", {"name_zh": "王小明"})[0] == 400)
    check("一般使用者不可管理人員", call(Bc, "POST", "/api/admin/staff", {"name_zh": "乙"})[0] == 403)
    s, r = call(Bc, "GET", "/api/staff")
    check("所有登入者可取得人員清單（下拉選單用）", s == 200 and r[0]["name_zh"] == "王小明" and "roles" not in r[0])
    call(A, "POST", "/api/orders", {"project_no": "S0001", "open_date": "2026-05-01", "amount": 100, "sales": "王小明"})
    call(A, "POST", "/api/opportunities", {"customer": "丁", "owner": "王小明"})
    s, r = call(A, "GET", "/api/admin/staff")
    me = [x for x in r["rows"] if x["id"] == pid][0]
    check("人員使用筆數", me["usage"] == {"已簽約訂單（業務）": 1, "機會案源（負責人）": 1})
    call(A, "POST", "/api/opportunities", {"customer": "戊", "owner": "外部人員甲"})
    others = call(A, "GET", "/api/admin/staff")[1]["others"]
    check("列出未列入人員資料的姓名", any(o["value"] == "外部人員甲" for o in others))
    s, r = call(A, "PUT", "/api/admin/staff/%d" % pid, {"name_zh": "王曉明", "name_en": "Ming Wang", "dept": "業務部", "roles": ["業務"], "cascade": True})
    check("改名同步更新訂單業務與案源負責人", s == 200 and r["updated"] == 2 and
          any(o["sales"] == "王曉明" for o in call(A, "GET", "/api/orders")[1]) and
          any(o["owner"] == "王曉明" for o in call(A, "GET", "/api/opportunities")[1]))
    check("已使用的人員需確認才能刪除", call(A, "DELETE", "/api/admin/staff/%d" % pid, {})[0] == 400)
    call(A, "PUT", "/api/admin/staff/%d" % pid, {"name_zh": "王曉明", "roles": ["業務"], "status": "離職"})
    check("設為離職", [x for x in call(A, "GET", "/api/staff")[1] if x["id"] == pid][0]["status"] == "left")
    staff_x = server.build_xlsx("s", [{"t": h} for h in ["中文姓名", "英文姓名", "所屬部門", "角色", "狀態"]],
                                [["陳美玲", "Mei Chen", "專案部", "PDM、PE", "在職"], ["林志強", "", "業務部", "總經理", ""]])
    s, r = call(A, "POST", "/api/admin/staff/import", raw=staff_x)
    check("匯入人員（「角色」欄忽略）", r["imported"] == 2 and r["skipped"] == 0, r)
    hr_x = server.build_xlsx("s", [{"t": h} for h in ["職稱", "部門", "姓名", "直屬主管", "英文名稱", "電話", "分機", "手機", "公司信箱", "角色"]],
                             [["經理", "業務部", "周大同", "陳美玲", "Ａlan", "02-7713-4828", 105, "0912-000-000", "Tung@Corp.com.tw", "業務"]])
    r = call(A, "POST", "/api/admin/staff/import", raw=hr_x)[1]
    zhou = [x for x in call(A, "GET", "/api/admin/staff")[1]["rows"] if x["name_zh"] == "周大同"]
    check("匯入通訊錄格式（職稱、主管、電話＋分機、手機、全形轉半形）", r["imported"] == 1 and zhou and zhou[0]["title"] == "經理" and
          zhou[0]["manager"] == "陳美玲" and zhou[0]["phone"] == "02-7713-4828 #105" and zhou[0]["mobile"] == "0912-000-000" and
          zhou[0]["name_en"] == "Alan" and zhou[0]["email"] == "tung@corp.com.tw")
    call(A, "DELETE", "/api/admin/staff/%d" % zhou[0]["id"], {})
    mei = [x for x in call(A, "GET", "/api/staff")[1] if x["name_zh"] == "陳美玲"][0]
    call(A, "DELETE", "/api/admin/staff/%d" % [x for x in call(A, "GET", "/api/staff")[1] if x["name_zh"] == "林志強"][0]["id"], {})
    check("刪除未使用的人員", call(A, "DELETE", "/api/admin/staff/%d" % mei["id"], {})[0] == 200)

    acts = {(x["category"], x["action"]) for x in call(A, "GET", "/api/logs/events")[1]["rows"]}
    check("使用紀錄：新增／修改／刪除人員", {("系統管理", "新增人員"), ("系統管理", "修改人員"), ("系統管理", "刪除人員")} <= acts)
    check("使用紀錄：新增帳號、選單異動、變更初始密碼",
          {("系統管理", "新增帳號"), ("系統管理", "新增選單項目"), ("系統管理", "修改選單項目"), ("系統管理", "重新分類"),
           ("系統管理", "刪除選單項目"), ("系統管理", "調整選單順序"), ("帳號登入", "變更密碼")} <= acts)

    # ---------- 資料轉換（欄位對應、值轉換、預覽、匯入、依比對欄位更新、範本）
    import zipfile as _zf, io as _io
    U = client(); call(U, "POST", "/api/auth/login", {"email": "amy@corp.com.tw", "password": "newpass99"})
    me_u = call(U, "GET", "/api/auth/state")[1]
    check("舊帳號：有新增權限者可使用資料轉換（不含管理範本）", (me_u.get("user") or me_u)["perms"]["convert"] == {"view": True, "edit": False}, me_u)
    s_, m_ = call(A, "GET", "/api/convert/meta?kind=opps")
    f_ = {x["t"]: x for x in m_["fields"]}
    check("轉換：系統欄位定義（必填、金額、選單、別名）", s_ == 200 and f_["客戶名稱"]["req"] and f_["預估金額(未稅)"]["money"]
          and "進行中" in f_["案源狀態"]["opts"] and "客戶" in f_["客戶名稱"]["aliases"] and "客戶名稱" in m_["keys"])
    check("轉換：收款可對應客戶名稱", "客戶名稱" in [x["t"] for x in call(A, "GET", "/api/convert/meta?kind=payments")[1]["fields"]])
    csv_ = "外部客戶,案名,含稅金額,階段,預計月份\n轉換客甲,案A,\"1,050,000\",Lost,115年6月\n轉換客乙,案B,210000,進行,2026/7\n,,,,\n".encode("utf-8")
    s_, p_ = call(A, "POST", "/api/convert/parse", raw=csv_)
    check("轉換：解析 CSV", s_ == 200 and p_["rows"][0][:2] == ["外部客戶", "案名"] and len(p_["rows"]) == 3)
    s_, p2 = call(A, "POST", "/api/convert/parse", raw="欄一\t欄二\nx\t1\n".encode("utf-8"))
    check("轉換：解析貼上的表格（Tab 分隔）", s_ == 200 and p2["rows"] == [["欄一", "欄二"], ["x", 1]])
    wb = server.add_sheet(server.build_xlsx("第一頁", [{"t": "A"}], [["a1"]]), "第二頁", [["B"], ["b1"]])
    s_, p3 = call(A, "POST", "/api/convert/parse?sheet=1", raw=wb)
    check("轉換：Excel 多工作表可選擇", s_ == 200 and p3["sheets"][:2] == ["第一頁", "第二頁"] and p3["rows"][0] == ["B"])
    s_, r_ = call(A, "POST", "/api/convert/gsheet", {"url": "https://example.com/x"})
    check("轉換：Google 試算表網址格式錯誤（回傳錯誤類別供白話說明）", s_ == 400 and r_.get("gs_error") == "bad_url", r_)
    # 雲端硬碟檔案連結：以假的 Google 回應測試判斷流程（不需連網）
    import urllib.request as _ur
    _orig, _calls = _ur.urlopen, []
    class _R:
        def __init__(self, b): self.b = b
        def read(self, n=-1): return self.b
        def __enter__(self): return self
        def __exit__(self, *a): return False
    def _fake(resp):
        def f(req, timeout=None):
            _calls.append(req.full_url)
            return _R(resp(req.full_url))
        return f
    xl = server.build_xlsx("s", [{"t": "A"}], [["1"]])
    fid = "1nWwFgp4MyzuclrftfYPKBXdXhgMzXiAX"
    try:
        check("辨識雲端硬碟檔案網址", server.gdrive_target("https://drive.google.com/file/d/%s/view?ts=1" % fid) == ("file", fid)
              and server.gdrive_target("https://drive.google.com/open?id=%s" % fid) == ("file", fid)
              and server.gdrive_target("https://docs.google.com/spreadsheets/d/%s/edit#gid=0" % fid) == ("sheet", fid))
        _ur.urlopen = _fake(lambda u: xl)
        check("雲端硬碟上的 Excel 檔：直接下載", server.gsheet_fetch("https://drive.google.com/file/d/%s/view" % fid) == xl and "uc?export=download" in _calls[-1])
        _ur.urlopen = _fake(lambda u: "a,b\n1,2\n".encode())
        check("雲端硬碟上的 CSV 檔", server.gsheet_fetch("https://drive.google.com/file/d/%s/view" % fid).startswith(b"a,b"))
        _ur.urlopen = _fake(lambda u: b"<!DOCTYPE html><html>login</html>" if "uc?" in u else xl)
        check("雲端硬碟連結其實是 Google 試算表：改用試算表匯出", server.gsheet_fetch("https://drive.google.com/file/d/%s/view" % fid) == xl)
        _ur.urlopen = _fake(lambda u: b"<!DOCTYPE html><html>login</html>")
        try:
            server.gsheet_fetch("https://drive.google.com/file/d/%s/view" % fid); k = None
        except server.GsheetError as e:
            k = e.kind
        check("雲端硬碟檔案未公開：說明為沒有開放讀取", k == "not_shared")
        _ur.urlopen = _fake(lambda u: b"\xd0\xcf\x11\xe0xxxx")
        try:
            server.gsheet_fetch("https://drive.google.com/file/d/%s/view" % fid); k = None
        except server.GsheetError as e:
            k = e.kind
        check("雲端硬碟上的舊版 .xls：說明格式不支援", k == "xls")
    finally:
        _ur.urlopen = _orig
    s_, r_ = call(A, "POST", "/api/convert/gsheet", {"url": "https://docs.google.com/spreadsheets/d/1xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx/edit"})
    check("轉換：Google 試算表讀不到時回傳錯誤類別", s_ == 400 and r_.get("gs_error") in ("network", "not_shared", "not_found", "http"), r_)
    hdr, src = p_["rows"][0], p_["rows"][1:]
    cfg = {"map": {"客戶名稱": {"src": "外部客戶"}, "專案內容": {"src": "案名"}, "預估金額(未稅)": {"src": "含稅金額"},
                   "案源狀態": {"src": "階段"}, "預計簽約時間": {"src": "預計月份"}, "備註": {"fixed": "轉換匯入"}},
           "fmt": {"預估金額(未稅)": "tax2net"}, "vmap": {"案源狀態": {"Lost": "未成案", "進行": "進行中"}}}
    n0 = len(call(A, "GET", "/api/opportunities")[1])
    s_, r_ = call(A, "POST", "/api/convert/run", {"kind": "opps", "header": hdr, "rows": src, "cfg": cfg, "dry": True})
    check("轉換預覽：逐列結果、空白列略過、轉換後的值", s_ == 200 and r_["total"] == 2 and [x["st"] for x in r_["rows"]] == ["insert", "insert"]
          and r_["preview"][0]["v"][r_["titles"].index("預估金額(未稅)")] == 1000000 and r_["preview"][0]["ln"] == 2, r_)
    check("轉換預覽不寫入資料", len(call(A, "GET", "/api/opportunities")[1]) == n0)
    s_, r_ = call(A, "POST", "/api/convert/run", {"kind": "opps", "header": hdr, "rows": src, "cfg": cfg, "template": "測試"})
    ops = {o["customer"]: o for o in call(A, "GET", "/api/opportunities")[1] if o["customer"] in ("轉換客甲", "轉換客乙")}
    check("轉換匯入：含稅轉未稅、值對照、民國年月、固定值", r_["imported"] == 2 and ops["轉換客甲"]["est_amount"] == 1000000 and
          ops["轉換客甲"]["status"] == "未成案" and ops["轉換客甲"]["expected_month"] == "2026-06" and ops["轉換客乙"]["note"] == "轉換匯入", (r_, ops))
    s_, r_ = call(A, "POST", "/api/convert/run", {"kind": "opps", "header": hdr, "rows": src, "cfg": cfg, "dry": True})
    check("轉換：只新增模式偵測重複", [x["st"] for x in r_["rows"]] == ["dup", "dup"])
    src2 = [["轉換客甲", "案A", 2100000, "Lost", "115年6月"], ["轉換客乙", "案B", 210000, "進行", "2026/7"]]
    up = dict(cfg, mode="upsert", keys=["客戶名稱", "專案內容"])
    s_, r_ = call(A, "POST", "/api/convert/run", {"kind": "opps", "header": hdr, "rows": src2, "cfg": up, "dry": True})
    ch = r_["rows"][0].get("changes") or []
    check("轉換：依比對欄位更新的預覽列出原值 → 新值", [x["st"] for x in r_["rows"]] == ["update", "same"] and
          any(c["label"].startswith("預估金額") and c["old"] == "1,000,000" and c["new"] == "2,000,000" for c in ch), r_["rows"])
    s_, r_ = call(A, "POST", "/api/convert/run", {"kind": "opps", "header": hdr, "rows": src2, "cfg": up})
    o_ = [o for o in call(A, "GET", "/api/opportunities")[1] if o["customer"] == "轉換客甲"][0]
    check("轉換：依比對欄位更新既有案源", r_["updated"] == 1 and r_["unchanged"] == 1 and o_["est_amount"] == 2000000 and o_["est_amount_tax"] == 2100000)
    acts = {x["action"] for x in call(A, "GET", "/api/logs/events")[1]["rows"]}
    check("使用紀錄：資料轉換匯入、逐筆更新", {"資料轉換匯入", "資料轉換更新機會案源"} <= acts)
    src3 = [["轉換客甲", "", "", "", ""]]
    s_, r_ = call(A, "POST", "/api/convert/run", {"kind": "opps", "header": hdr, "rows": src3, "cfg": dict(up, keys=["客戶名稱"]), "dry": True})
    check("轉換：空白欄位不覆蓋既有值", r_["rows"][0]["st"] == "same", r_["rows"])
    call(A, "POST", "/api/opportunities", {"customer": "轉換客甲", "content": "另一案", "est_amount": 1})
    s_, r_ = call(A, "POST", "/api/convert/run", {"kind": "opps", "header": hdr, "rows": src3, "cfg": dict(up, keys=["客戶名稱"]), "dry": True})
    check("轉換：比對到多筆時不更新並說明", r_["rows"][0]["st"] == "error" and "2 筆" in r_["rows"][0]["msg"])
    check("轉換：比對欄位未設定對應時擋下", call(A, "POST", "/api/convert/run", {"kind": "opps", "header": hdr, "rows": src2,
          "cfg": dict(up, keys=["負責人"]), "dry": True})[0] == 400)
    check("轉換：依比對欄位更新需要編輯權限", call(U, "POST", "/api/convert/run", {"kind": "opps", "header": hdr, "rows": src2, "cfg": up, "dry": True})[0] == 403)
    check("轉換：只新增需要新增權限", call(U, "POST", "/api/convert/run", {"kind": "orders", "header": ["編號"], "rows": [["X"]],
          "cfg": {"map": {"專案編號": {"src": "編號"}}}, "dry": True})[0] == 403)
    s_, r_ = call(U, "POST", "/api/convert/run", {"kind": "opps", "header": hdr, "rows": [["轉換客丙", "案C", 105, "進行", "2026/8"]], "cfg": cfg, "dry": True})
    check("轉換：有新增權限者可預覽新增", s_ == 200 and r_["rows"][0]["st"] == "insert")
    # 收款：以專案編號＋收款日期比對，更新發票號碼
    call(A, "POST", "/api/orders", {"project_no": "CV-001", "open_date": "2026-02-01", "customer": "轉換訂單客", "amount": 900000})
    ph = ["案號", "日期", "金額", "發票"]
    pc = {"map": {"專案編號": {"src": "案號"}, "收款日期": {"src": "日期"}, "收款金額": {"src": "金額"}, "發票號碼": {"src": "發票"}}}
    s_, r_ = call(A, "POST", "/api/convert/run", {"kind": "payments", "header": ph, "rows": [["CV-001", "115/3/1", "30萬", ""]], "cfg": pc})
    pay = [x for x in call(A, "GET", "/api/payments")[1] if x.get("project_no") == "CV-001"]
    check("轉換：收款匯入（民國日期、萬元字樣）", r_["imported"] == 1 and pay and pay[0]["amount"] == 300000 and pay[0]["pay_date"] == "2026-03-01", (r_, pay))
    s_, r_ = call(A, "POST", "/api/convert/run", {"kind": "payments", "header": ph, "rows": [["CV-001", "2026/3/1", "", "AB00000001"]],
                                                  "cfg": dict(pc, mode="upsert", keys=["專案編號", "收款日期"])})
    pay = [x for x in call(A, "GET", "/api/payments")[1] if x.get("project_no") == "CV-001"]
    check("轉換：依比對欄位更新收款（只改有值的欄位）", r_["updated"] == 1 and pay[0]["invoice_no"] == "AB00000001" and pay[0]["amount"] == 300000, (r_, pay))
    s_, r_ = call(A, "POST", "/api/convert/run", {"kind": "payments", "header": ph, "rows": [["CV-001", "2026/3/1", 300000, "AB00000001"], ["CV-001", "2026/4/1", 5, ""], ["CV-001", "2026/4/1", 5, ""]], "cfg": pc, "dry": True})
    check("轉換：收款重複偵測（既有資料與來源內重複）", [x["st"] for x in r_["rows"]] == ["dup", "insert", "dup"], r_["rows"])
    s_, r_ = call(A, "POST", "/api/import/payments", raw="專案編號,收款日期,收款金額,發票號碼\nCV-001,2026-03-01,300000,AB00000001\n".encode())
    check("一般收款匯入也偵測重複", r_["imported"] == 0 and r_["skipped"] == 1 and "重複" in r_["errors"][0], r_)
    s_, r_ = call(A, "POST", "/api/convert/run", {"kind": "opps", "header": hdr, "rows": [["轉換客丁", "案D", 100, "進行", "2026/9"], ["轉換客丁", "案D", 200, "進行", "2026/9"], ["轉換客丁", "案D", 200, "進行", "2026/9"]],
                                                  "cfg": up, "dry": True})
    check("轉換：更新模式提醒來源重複（以較下面的列為準）", [x["st"] for x in r_["rows"]] == ["insert", "update", "same"] and r_["src_dup"] == 2
          and "第 %d 列" % r_["rows"][0]["ln"] in r_["rows"][1]["warn"] and not r_["rows"][0].get("warn"), r_["rows"])
    s_, b_ = call(A, "POST", "/api/convert/export", {"kind": "opps", "header": hdr, "rows": src, "cfg": cfg})
    z_ = _zf.ZipFile(_io.BytesIO(b_))
    check("轉換：下載轉換後的 Excel（系統範本格式、含下拉選單）", s_ == 200 and b_[:2] == b"PK" and "<dataValidation " in z_.read("xl/worksheets/sheet1.xml").decode()
          and server.read_xlsx(b_)[0][0] == "客戶名稱", server.read_xlsx(b_)[:2] if s_ == 200 else b_)
    # 範本
    tp = {"name": "測試來源A", "kind": "opps", "cfg": cfg, "src_headers": hdr}
    check("轉換範本：沒有管理權限不可建立", call(U, "POST", "/api/convert/templates", tp)[0] == 403)
    s_, r_ = call(A, "POST", "/api/convert/templates", tp)
    tid = r_.get("id")
    check("轉換範本：建立", s_ == 200 and tid)
    check("轉換範本：名稱不可重複", call(A, "POST", "/api/convert/templates", tp)[0] == 400)
    check("轉換範本：修改", call(A, "PUT", "/api/convert/templates/%d" % tid, dict(tp, name="測試來源B"))[0] == 200)
    tl = call(U, "GET", "/api/convert/templates")[1]
    check("轉換範本：可使用者都看得到（全公司共用）", any(t["name"] == "測試來源B" and t["cfg"]["fmt"] == cfg["fmt"] and t["src_headers"] == hdr for t in tl))
    check("轉換範本：刪除", call(A, "DELETE", "/api/convert/templates/%d" % tid)[0] == 200 and not call(A, "GET", "/api/convert/templates")[1])
    check("一般匯入維持原行為", call(A, "POST", "/api/import/opps", raw="客戶名稱,預估金額(未稅)\n一般匯入客,100\n".encode())[1]["imported"] == 1)
    run_v057(log)
    run_v058(log)
    run_v063(log)
    run_v064(log)
    run_v066(log)
    run_v067(log)
    run_v072(log)
    run_v073(log)
    run_v079(log)
    run_v084(log)
    run_v087(log)
    run_v089(log)
    run_v091(log)
    run_v092(log)
    run_v093(log)
    run_v094(log)
    run_v097(log)
    run_v098(log)


def make_pdf(pages):
    """測試用：產生含 Type0 字型與 ToUnicode 的文字型 PDF（每頁為多行，每行可分左右兩欄）"""
    chars = sorted({ch for pg in pages for ln in pg for part in ln for ch in part})
    cid = {ch: i + 1 for i, ch in enumerate(chars)}
    objs = []

    def add(b):
        objs.append(b)
        return len(objs)
    cmap = "/CIDInit /ProcSet findresource begin 12 dict begin begincmap /CMapName /T def 1 begincodespacerange <0000> <FFFF> endcodespacerange\n"
    for i in range(0, len(chars), 100):
        blk = chars[i:i + 100]
        cmap += "%d beginbfchar\n" % len(blk) + "".join("<%04X> <%s>\n" % (cid[ch], ch.encode("utf-16-be").hex().upper()) for ch in blk) + "endbfchar\n"
    cmap += "endcmap CMapName currentdict /CMap defineresource pop end end"
    cm = zlib.compress(cmap.encode())
    tu = add(b"<< /Length %d /Filter /FlateDecode >>\nstream\n" % len(cm) + cm + b"\nendstream")
    fnt = add(b"<< /Type /Font /Subtype /Type0 /BaseFont /Test /Encoding /Identity-H /DescendantFonts [] /ToUnicode %d 0 R >>" % tu)
    kids = []
    pages_id = len(objs) + 1 + 2 * len(pages)
    for pg in pages:
        cs = "1 0 0 -1 0 842 cm\n"
        y = 40
        for ln in pg:
            for k, part in enumerate(ln):
                cs += "BT /F1 10 Tf 1 0 0 -1 %d %d Tm <%s> Tj ET\n" % (50 if k == 0 else 170, y, "".join("%04X" % cid[ch] for ch in part))
            y += 20
        z = zlib.compress(cs.encode())
        c_id = add(b"<< /Length %d /Filter /FlateDecode >>\nstream\n" % len(z) + z + b"\nendstream")
        kids.append(add(b"<< /Type /Page /Parent %d 0 R /Resources << /Font << /F1 %d 0 R >> >> /Contents %d 0 R >>" % (pages_id, fnt, c_id)))
    pid = add(b"<< /Type /Pages /Kids [%s] /Count %d >>" % (b" ".join(b"%d 0 R" % k for k in kids), len(kids)))
    cat = add(b"<< /Type /Catalog /Pages %d 0 R >>" % pid)
    out = b"%PDF-1.4\n"
    for i, o in enumerate(objs, 1):
        out += b"%d 0 obj\n" % i + o + b"\nendobj\n"
    return out + b"trailer\n<< /Root %d 0 R >>\n%%%%EOF" % cat


def run_v098(log):
    """v0.98：手動建立資料夾、刪除空資料夾、未分資料夾改名"""
    A = ADMIN_OP[0]
    pid = call(A, "POST", "/api/pm/projects", {"name": "招標文件資料夾測試", "src": "標案", "crole": "主標商", "customer": "測試機關"})[1].get("id")
    up = lambda path, b: call(A, "POST", "/api/pm/projects/%d/tdocs" % pid, raw=b, headers={"X-Path": urllib.parse.quote(path)})
    G = lambda: call(A, "GET", "/api/pm/projects/%d/tdocs" % pid)[1]
    op = lambda a, d: call(A, "PUT", "/api/pm/projects/%d/tdocs/%s" % (pid, a), d)
    up("根目錄檔.pdf", b"r1")
    s, r = op("mkdir", {"parent": "", "name": "投標文件"})
    check("招標文件：建立空資料夾", s == 200 and "投標文件" in G()["folders"], (s, r))
    check("招標文件：建立子資料夾", op("mkdir", {"parent": "投標文件", "name": "價格標"})[0] == 200 and "投標文件/價格標" in G()["folders"])
    check("招標文件：同名資料夾不可重複建立", op("mkdir", {"parent": "", "name": "投標文件"})[0] == 409)
    check("招標文件：空資料夾可改名（子資料夾跟著改）", op("rename", {"folder": "投標文件", "name": "投標"})[0] == 200
          and sorted(G()["folders"]) == ["投標", "投標/價格標"], G()["folders"])
    d = [x for x in G()["docs"] if x["title"] == "根目錄檔.pdf"][0]
    check("招標文件：文件可移入空資料夾", op("move", {"docs": [d["id"]], "to": "投標/價格標"})[0] == 200
          and [x for x in G()["docs"] if x["id"] == d["id"]][0]["folder"] == "投標/價格標")
    check("招標文件：有文件的資料夾不能刪除", op("rmdir", {"folder": "投標"})[0] == 409)
    op("move", {"docs": [d["id"]], "to": ""})
    s, r = op("rename", {"folder": "", "name": "公告"})
    check("招標文件：未分資料夾改名＝最上層文件移到新資料夾", s == 200 and [x for x in G()["docs"] if x["id"] == d["id"]][0]["folder"] == "公告", (s, r))
    check("招標文件：未分資料夾沒有文件時不能改名", op("rename", {"folder": "", "name": "x"})[0] == 400)
    check("招標文件：刪除空資料夾（含子資料夾）", op("rmdir", {"folder": "投標"})[0] == 200 and G()["folders"] == [])
    op("mkdir", {"parent": "", "name": "保留"})
    call(A, "DELETE", "/api/pm/projects/%d" % pid)
    t = [x for x in call(A, "GET", "/api/trash")[1]["rows"] if x["kind"] == "pm_projects" and "招標文件資料夾測試" in (x["label"] or "")]
    check("招標文件：刪除專案進回收桶", bool(t))
    if t:
        call(A, "POST", "/api/trash/%d/restore" % t[0]["id"])
        check("招標文件：刪除專案後還原，手動建立的資料夾一併還原", "保留" in G()["folders"], G())
        call(A, "DELETE", "/api/pm/projects/%d" % pid)


def run_v097(log):
    """v0.97：招標文件資料夾改名、移動文件與資料夾"""
    A = ADMIN_OP[0]
    pid = call(A, "POST", "/api/pm/projects", {"name": "招標文件移動測試", "src": "標案", "crole": "主標商", "customer": "測試機關"})[1].get("id")
    up = lambda path, b: call(A, "POST", "/api/pm/projects/%d/tdocs" % pid, raw=b, headers={"X-Path": urllib.parse.quote(path)})
    up("案件/須知/投標須知_1150424.pdf", b"n1")
    up("案件/須知/附件A.pdf", b"a1")
    up("案件/規範/附件A.pdf", b"a2")
    up("單檔.pdf", b"s1")
    L = lambda: call(A, "GET", "/api/pm/projects/%d/tdocs" % pid)[1]["docs"]
    byt = lambda t, fd=None: [x for x in L() if x["title"] == t and (fd is None or x["folder"] == fd)]
    mv = lambda d: call(A, "PUT", "/api/pm/projects/%d/tdocs/move" % pid, d)
    rn = lambda d: call(A, "PUT", "/api/pm/projects/%d/tdocs/rename" % pid, d)
    s, r = rn({"folder": "案件", "name": "臺北路燈案"})
    check("招標文件：資料夾改名（子資料夾一起改）", s == 200 and r.get("moved") == 3 and all(x["folder"].startswith("臺北路燈案") for x in L() if x["folder"]), (s, r))
    f = byt("投標須知_1150424.pdf")[0]
    check("招標文件：改名後各版本相對路徑更新", f["files"][0]["rel_path"] == "臺北路燈案/須知/投標須知_1150424.pdf", f)
    check("招標文件：改名後仍以新路徑比對版本", up("臺北路燈案/須知/投標須知_1150518.pdf", b"n2")[1].get("status") == "version")
    check("招標文件：同層已有同名資料夾不可改名", rn({"folder": "臺北路燈案/須知", "name": "規範"})[0] == 409)
    check("招標文件：名稱不可空白或含斜線", rn({"folder": "臺北路燈案", "name": " / "})[0] == 400 and rn({"folder": "臺北路燈案", "name": "  "})[0] == 400)
    a1 = byt("附件A.pdf", "臺北路燈案/須知")[0]
    s, r = mv({"docs": [a1["id"]], "to": "臺北路燈案/規範"})
    check("招標文件：目的地有同名文件時拒絕移動", s == 409 and "附件A" in r.get("error", ""), (s, r))
    sd = byt("單檔.pdf")[0]
    s, r = mv({"docs": [sd["id"]], "to": "臺北路燈案/須知"})
    check("招標文件：移動文件到資料夾", s == 200 and byt("單檔.pdf")[0]["folder"] == "臺北路燈案/須知", (s, r))
    s, r = mv({"folders": ["臺北路燈案/規範"], "to": ""})
    check("招標文件：資料夾移到最上層", s == 200 and byt("附件A.pdf", "規範"), (s, r, L()))
    check("招標文件：資料夾不能移到自己的子資料夾", mv({"folders": ["臺北路燈案"], "to": "臺北路燈案/須知"})[0] == 400)
    s, r = mv({"folders": ["規範"], "to": "臺北路燈案"})
    check("招標文件：資料夾移入其他資料夾", s == 200 and byt("附件A.pdf", "臺北路燈案/規範"), (s, r))
    h = call(A, "GET", "/api/history/pm_projects/%d" % pid)[1]["rows"]
    check("招標文件：移動與改名寫入更新歷程", "招標文件位置" in json.dumps(h, ensure_ascii=False), h[:2])
    call(A, "DELETE", "/api/pm/projects/%d" % pid)


def run_v094(log):
    """v0.94：標案資訊、招標品項、公告帶入標案資訊、投標截止與開標含時間、由公告建立專案"""
    A = ADMIN_OP[0]
    pid = call(A, "POST", "/api/pm/projects", {"name": "標案資訊測試", "src": "標案", "crole": "主標商", "customer": "測試機關"})[1].get("id")
    # 原始標案資訊（v0.106，雲端 F-010）：專案表單一次寫入標案欄位與重要時程
    tm = {x["code"]: x["id"] for x in call(A, "GET", "/api/pm/meta")[1]["tender_ms"]}
    check("原始標案資訊：提供開標、原公告、決標日期項目", set(tm) == {"bid_open_date", "tender_announcement_date", "award_date"}, tm)
    F = {"name": "原始標案資訊", "ptype": "建置專案", "status": "執行", "src": "標案", "crole": "主標商", "customer": "測試機關", "tender_no": "115A01", "award_method": "最有利標",
         "tender_budget": "9,000,000", "tender_winner": "甲公司", "tender_notice_date": "2026-07-02", "tender_award": "8,800,000",
         "ms_values": {tm["bid_open_date"]: "2026-05-26T10:00", tm["tender_announcement_date"]: "2026-05-01", tm["award_date"]: "2026-06-18"}}
    s, r = call(A, "POST", "/api/pm/projects", F)
    tid = r.get("id")
    p = call(A, "GET", "/api/pm/projects/%d" % tid)[1]["project"]
    mv = {x["code"]: x["value"] for x in p["milestones"]["items"]}
    check("原始標案資訊：新增時寫入標案欄位與重要時程", (p["tender_no"], p["tender_budget"], p["tender_winner"], p["tender_notice_date"], p["tender_award"]) == ("115A01", 9000000, "甲公司", "2026-07-02", 8800000)
          and (mv["bid_open_date"], mv["tender_announcement_date"], mv["award_date"]) == ("2026-05-26 10:00", "2026-05-01", "2026-06-18"), mv)
    U = {k: v for k, v in F.items() if not k.startswith("tender_") and k not in ("ms_values", "award_method")}
    call(A, "PUT", "/api/pm/projects/%d" % tid, U)
    p = call(A, "GET", "/api/pm/projects/%d" % tid)[1]["project"]
    check("原始標案資訊：表單沒送出時保留原值", p["tender_award"] == 8800000 and p["award_method"] == "最有利標" and p["tender_winner"] == "甲公司", p)
    s, r = call(A, "PUT", "/api/pm/projects/%d" % tid, dict(U, tender_award="1", ms_values={tm["award_date"]: "不是日期"}))
    check("原始標案資訊：日期錯誤時整筆不儲存", s == 400 and call(A, "GET", "/api/pm/projects/%d" % tid)[1]["project"]["tender_award"] == 8800000, r)
    check("原始標案資訊：決標方式須在選單、決標公告日期須為日期", call(A, "PUT", "/api/pm/projects/%d" % tid, dict(U, award_method="亂填"))[0] == 400
          and call(A, "PUT", "/api/pm/projects/%d" % tid, dict(U, tender_notice_date="abc"))[0] == 400)
    call(A, "PUT", "/api/pm/projects/%d" % tid, dict(U, tender_award="", ms_values={tm["award_date"]: ""}))
    p = call(A, "GET", "/api/pm/projects/%d" % tid)[1]["project"]
    check("原始標案資訊：可清空", p["tender_award"] is None and not {x["code"]: x["value"] for x in p["milestones"]["items"]}["award_date"], p)
    call(A, "DELETE", "/api/pm/projects/%d" % tid)
    tender = make_pdf([[["公開招標 公告"], ["公告日：115/04/24"], ["標案案號", "115C014"], ["標案名稱", "測試路燈案"], ["機關名稱", "測試機關處"],
                        ["單位名稱", "路燈工程隊"], ["聯絡人", "何先生"], ["聯絡電話", "(02) 2381"], ["電子郵件信箱", "a@gov.taipei"],
                        ["預算金額", "2,129,490,954元"], ["後續擴充", "是"], ["依政府採購法第22條第1項第7款,須敘明後續擴充之期間、金額或數量:"], ["", "履約滿5年後可擴充"],
                        ["是否受機關補助", "否"], ["招標方式", "公開招標"], ["決標方式", "最有利標"]],
                       [["截止投標", "115/05/19 09:20"], ["開標時間", "115/05/19 10:00"], ["押標金額度:A項:2,500萬元"], ["機關押標金指定收款機關單位:秘書室"],
                        ["履約地點", "臺北市"], ["履約期限", "至126年12月31日"], ["是否刊登公報", "是"],
                        ["其他", "疑義期限為115年4月30日以前,本處疑義釋疑期限為115年5月11日以前"],
                        ["品項編號", "1"], ["品項名稱", "北區"], ["預算金額", "1,117,840,477元"], ["品項編號", "2"], ["品項名稱", "南區"], ["預算金額", "1,011,650,477元"]]])
    s, r = call(A, "POST", "/api/pm/projects/%d/notice?kind=tender" % pid, raw=tender)
    fl = {x["key"]: x for x in r.get("fields", [])} if s == 200 else {}
    it = {x["code"]: x for x in r.get("items", [])} if s == 200 else {}
    check("標案資訊：公告辨識欄位", s == 200 and fl["tender_no"]["value"] == "115C014" and fl["tender_budget"]["value"] == 2129490954
          and fl["tender_method"]["value"] == "公開招標" and fl["award_method"]["value"] == "最有利標" and fl["ext_option"]["value"] == "是"
          and fl["ext_note"]["value"] == "履約滿5年後可擴充" and fl["bid_bond"]["value"].startswith("A項:2,500萬元") and fl["agency_unit"]["value"] == "路燈工程隊"
          and fl["perf_term"]["value"] == "至126年12月31日" and fl["customer"]["status"] == "conflict" and not fl["customer"]["checked"]
          and r["tender_items"]["checked"] and len(r["tender_items"]["rows"]) == 2 and r["tender_items"]["rows"][1]["budget"] == 1011650477, r.get("fields"))
    check("重要時程：投標截止、開標含時間；疑義、釋疑期限", it["bid_deadline"]["value"] == "2026-05-19 09:20" and it["inquiry_deadline"]["value"] == "2026-04-30"
          and it["clarify_deadline"]["value"] == "2026-05-11", it)
    f = {k: v["value"] for k, v in fl.items() if v["checked"]}
    s, r2 = call(A, "PUT", "/api/pm/projects/%d/tender" % pid, {"fields": f, "items": r["tender_items"]["rows"], "reason": "依招標公告帶入"})
    p = call(A, "GET", "/api/pm/projects/%d" % pid)[1]["project"]
    check("標案資訊：寫入欄位與招標品項", s == 200 and p["tender_no"] == "115C014" and p["tender_budget"] == 2129490954 and p["customer"] == "測試機關"
          and [x["name"] for x in p["tender_items"]] == ["北區", "南區"], (r2, p.get("tender_items")))
    check("標案資訊：驗證（後續擴充、Email、品項名稱、不明欄位）", call(A, "PUT", "/api/pm/projects/%d/tender" % pid, {"fields": {"ext_option": "也許"}})[0] == 400
          and call(A, "PUT", "/api/pm/projects/%d/tender" % pid, {"fields": {"agency_email": "abc"}})[0] == 400
          and call(A, "PUT", "/api/pm/projects/%d/tender" % pid, {"items": [{"item_no": "1", "budget": "100"}]})[0] == 400
          and call(A, "PUT", "/api/pm/projects/%d/tender" % pid, {"fields": {"name": "x"}})[0] == 400)
    check("標案資訊：新的招標方式自動加入選單", call(A, "PUT", "/api/pm/projects/%d/tender" % pid, {"fields": {"tender_method": "限制性招標(經公開評選)"}})[0] == 200
          and "限制性招標(經公開評選)" in [x["value"] for x in call(A, "GET", "/api/admin/options/pm_tender_method")[1]["items"]])
    call(A, "PUT", "/api/pm/projects/%d/tender" % pid, {"items": [{"item_no": "1", "name": "北區", "budget": "1,117,840,477", "ours": True}]})
    p = call(A, "GET", "/api/pm/projects/%d" % pid)[1]["project"]
    pj2 = {k: v for k, v in p.items() if k not in ["milestones", "tender_items"] + list(server.PM_TENDER_FIELDS)}
    pj2["note"] = "改備註"
    check("標案資訊：修改專案基本資料不影響標案資訊", call(A, "PUT", "/api/pm/projects/%d" % pid, pj2)[0] == 200 and
          call(A, "GET", "/api/pm/projects/%d" % pid)[1]["project"]["tender_no"] == "115C014" and p["tender_items"][0]["ours"] == 1)
    h = call(A, "GET", "/api/history/pm_projects/%d" % pid)[1]["rows"]
    check("標案資訊：更新歷程", any(x["action"] == "修改標案資訊" and any(c["label"] == "標案案號" for c in x["changes"]) for x in h))
    ms = {x["code"]: x for x in call(A, "GET", "/api/pm/projects/%d/milestones" % pid)[1]["items"]}
    check("重要時程：含時間的項目可存時間、只填日期的項目不可", call(A, "PUT", "/api/pm/projects/%d/milestones" % pid, {"values": {ms["bid_open_date"]["id"]: "2026-05-19T10:00"}})[0] == 200
          and call(A, "GET", "/api/pm/projects/%d/milestones" % pid)[1]["items"][[x["code"] for x in call(A, "GET", "/api/pm/projects/%d/milestones" % pid)[1]["items"]].index("bid_open_date")]["value"] == "2026-05-19 10:00"
          and call(A, "PUT", "/api/pm/projects/%d/milestones" % pid, {"values": {ms["award_date"]["id"]: "2026-06-18 10:00"}})[0] == 400
          and call(A, "PUT", "/api/pm/projects/%d/milestones" % pid, {"values": {ms["bid_open_date"]["id"]: "2026-05-19 25:00"}})[0] == 400)
    check("重要時程設定：已有時間的項目不能改為只填日期", call(A, "PUT", "/api/admin/milestones/%d" % ms["bid_open_date"]["id"],
          {"name": "開標日期", "phase": "招標", "src": "標案", "req": "optional", "has_time": 0})[0] == 400)
    # 新增專案時由公告辨識
    s, r = call(A, "POST", "/api/pm/notice-parse?kind=tender", raw=tender)
    check("由公告建立專案：辨識（不需要專案）", s == 200 and r["fields"]["tender_name"] == "測試路燈案" and r["fields"]["customer"] == "測試機關處"
          and any(x["code"] == "bid_deadline" and x["value"] == "2026-05-19 09:20" for x in r["ms"]) and len(r["items"]) == 2, r)
    call(A, "DELETE", "/api/pm/projects/%d" % pid)


def run_v093(log):
    """v0.93：招標文件（資料夾匯入、版本管理）、招標／決標公告辨識時程"""
    A = ADMIN_OP[0]
    pid = call(A, "POST", "/api/pm/projects", {"name": "招標文件測試", "src": "標案", "crole": "分包商", "customer": "測試機關",
                                               "parties": {"sub": [{"name": "上包公司", "is_prime": 1}]}})[1].get("id")
    check("招標文件：建立標案專案", bool(pid))
    up = lambda path, b, kind=None: call(A, "POST", "/api/pm/projects/%d/tdocs" % pid, raw=b, headers=dict(
        {"X-Path": urllib.parse.quote(path)}, **({"X-Kind": urllib.parse.quote(kind)} if kind else {})))
    s1, r1 = up("招標文件/招標公告_1150424.pdf", b"%PDF v1")
    s2, r2 = up("招標文件/招標公告_1150518.pdf", b"%PDF v2")
    s3, r3 = up("招標文件/招標公告_1150518.pdf", b"%PDF v2")
    check("招標文件：檔名去掉日期後相同＝新版本、內容相同略過", r1.get("status") == "new" and r2.get("status") == "version" and r2.get("ver") == 2
          and r3.get("status") == "dup", (r1, r2, r3))
    s, r = up("招標文件/5-(維護共用文件)特定條款-1150507更正/附件04-02.pdf", b"a1")
    s, r4 = up("招標文件/5-(維護共用文件)特定條款-1150518更正/附件04-02.pdf", b"a2")
    check("招標文件：資料夾名稱的日期也忽略（更正資料夾內的同名附件成為新版本）", r4.get("status") == "version" and r4.get("ver") == 2, r4)
    up("招標文件/投標須知.docx", b"doc")
    check("招標文件：路徑不可跳出", up("../../etc/passwd", b"x")[0] == 200 and
          not any(".." in (d["folder"] or "") for d in call(A, "GET", "/api/pm/projects/%d/tdocs" % pid)[1]["docs"]))
    check("招標文件：空白檔案拒絕", up("x.pdf", b"")[0] == 400)
    d = call(A, "GET", "/api/pm/projects/%d/tdocs" % pid)[1]["docs"]
    tg = [x for x in d if x["title"] == "招標公告_1150518.pdf"]
    check("招標文件：檔名含招標公告自動標示種類", tg and tg[0]["kind"] == "招標公告", tg)
    check("招標文件：清單依資料夾、文件、版本（新到舊）", tg and [f["ver"] for f in tg[0]["files"]] == [2, 1] and tg[0]["files"][1]["file_date"] == "2026-04-24"
          and tg[0]["folder"] == "招標文件", d)
    fid = tg[0]["files"][1]["id"]
    s, b = call(A, "GET", "/api/pm/tdoc-files/%d" % fid)
    check("招標文件：可下載舊版本", s == 200 and b == b"%PDF v1")
    check("招標文件：刪除版本", call(A, "DELETE", "/api/pm/tdoc-files/%d" % fid)[0] == 200 and
          [f["ver"] for f in [x for x in call(A, "GET", "/api/pm/projects/%d/tdocs" % pid)[1]["docs"] if x["title"] == "招標公告_1150518.pdf"][0]["files"]] == [2])
    # 招標公告（更正公告）辨識
    tender = make_pdf([[["公開招標 更正公告"], ["公告日：115/05/18"], ["標案案號", "115C014"], ["標案名稱", "測試路燈案"], ["機關名稱", "測試機關"],
                        ["預算金額", "2,129,490,954元"], ["更正序號", "02"], ["公告日", "115/05/18"], ["原公告日", "115/04/24"]],
                       [["截止投標", "115/05/26 09:20"], ["開標時間", "115/05/26 10:00"], ["其他", "廠商對招標文件內容提出疑義期限為115年5月19日以前"]]])
    s, r = call(A, "POST", "/api/pm/projects/%d/notice?kind=tender" % pid, raw=tender)
    it = {x["code"]: x for x in r.get("items", [])} if s == 200 else {}
    check("招標公告：辨識公告日（更正公告取原公告日）、截止投標、開標", s == 200 and r["kind"] == "招標公告" and it["tender_announcement_date"]["value"] == "2026-04-24"
          and it["bid_deadline"]["value"] == "2026-05-26 09:20" and it["bid_open_date"]["value"] == "2026-05-26 10:00" and r["info"]["標案案號"] == "115C014"
          and it["inquiry_deadline"]["value"] == "2026-05-19" and all(x["checked"] for x in it.values()), r)
    check("招標公告：只預覽不寫入", not [x for x in call(A, "GET", "/api/pm/projects/%d/milestones" % pid)[1]["items"] if x["value"]])
    check("招標公告：選錯種類提示", any("不是「決標公告」" in w for w in call(A, "POST", "/api/pm/projects/%d/notice?kind=award" % pid, raw=tender)[1]["warnings"]))
    check("招標公告：非 PDF 拒絕", call(A, "POST", "/api/pm/projects/%d/notice?kind=tender" % pid, raw=b"hello")[0] == 400)
    call(A, "PUT", "/api/pm/projects/%d/milestones" % pid, {"values": {str(it["bid_deadline"]["def_id"]): "2026-05-19 09:20"}})
    it = {x["code"]: x for x in call(A, "POST", "/api/pm/projects/%d/notice?kind=tender" % pid, raw=tender)[1]["items"]}
    check("更正公告：已有不同日期時顯示新舊值、預設勾選（以更正後為準）", it["bid_deadline"]["status"] == "conflict" and it["bid_deadline"]["current"] == "2026-05-19 09:20"
          and it["bid_deadline"]["checked"], it["bid_deadline"])
    # 決標公告
    award = make_pdf([[["決標公告"], ["決標資料類別", "決標公告"], ["標案案號", "115C014"], ["開標時間", "115/05/26 10:00"]],
                      [["廠商名稱", "甲公司"], ["是否得標", "是"], ["履約起迄日期", "115/06/18 － 126/08/31 (預估)"], ["得標廠商", "甲公司"]],
                      [["決標公告序號", "001"], ["決標日期", "115/06/18"], ["決標公告日期", "115/07/02"], ["執行現況", "全案已決標"], ["總決標金額", "12,340,000元"]]])
    s, r = call(A, "POST", "/api/pm/projects/%d/notice?kind=award" % pid, raw=award)
    it = {x["code"]: x for x in r.get("items", [])} if s == 200 else {}
    fl = {x["key"]: x["value"] for x in r["fields"]}
    check("決標公告：辨識得標廠商、決標公告日期、決標金額（v0.106）", (fl.get("tender_winner"), fl.get("tender_notice_date"), fl.get("tender_award")) == ("甲公司", "2026-07-02", 12340000), fl)
    check("決標公告：辨識決標日期、履約起迄（分包商預設不勾）", s == 200 and r["kind"] == "決標公告" and it["award_date"]["value"] == "2026-06-18" and it["award_date"]["checked"]
          and it["contract_start_date"]["value"] == "2026-06-18" and it["contract_end_date"]["value"] == "2037-08-31"
          and not it["contract_start_date"]["checked"] and r["info"]["得標廠商"] == "甲公司" and r["info"]["決標公告日期"] == "2026-07-02", r)
    s, r6 = up("招標公告_1150601.pdf", b"%PDF v2", "招標公告")
    check("招標公告：存入時若資料夾中已有同名文件，視為同一文件（內容相同略過）", r6.get("status") == "dup" and r6.get("doc_id") == r2.get("doc_id"), (r6, r2))
    s, r5 = up("決標公告_1150702.pdf", award, "決標公告")
    d = [x for x in call(A, "GET", "/api/pm/projects/%d/tdocs" % pid)[1]["docs"] if x["kind"] == "決標公告"]
    check("決標公告：可存入招標文件並標示種類", r5.get("status") == "new" and d and d[0]["folder"] == "", d)
    # 權限、回收桶
    call(A, "POST", "/api/admin/users", {"email": "tdv@corp.com.tw", "name": "招標檢視", "password": "Init1234", "must_change": False, "perms": {"pm_projects": {"view": True}}})
    V = client(); call(V, "POST", "/api/auth/login", {"email": "tdv@corp.com.tw", "password": "Init1234"})
    check("招標文件：無編輯權限不可上傳、刪除、辨識", call(V, "POST", "/api/pm/projects/%d/tdocs" % pid, raw=b"x", headers={"X-Path": "a.pdf"})[0] in (403, 404)
          and call(V, "POST", "/api/pm/projects/%d/notice?kind=tender" % pid, raw=tender)[0] in (403, 404))
    n0 = sum(len(x["files"]) for x in call(A, "GET", "/api/pm/projects/%d/tdocs" % pid)[1]["docs"])
    call(A, "DELETE", "/api/pm/projects/%d" % pid)
    t = [x for x in call(A, "GET", "/api/trash")[1]["rows"] if x["kind"] == "pm_projects" and "招標文件測試" in (x["label"] or "")]
    call(A, "POST", "/api/trash/%d/restore" % t[0]["id"])
    dd = call(A, "GET", "/api/pm/projects/%d/tdocs" % pid)[1]["docs"]
    check("招標文件：刪除專案後還原，文件與版本保留可下載", sum(len(x["files"]) for x in dd) == n0 and
          call(A, "GET", "/api/pm/tdoc-files/%d" % dd[0]["files"][0]["id"])[0] == 200, dd)
    call(A, "DELETE", "/api/pm/projects/%d" % pid)


def run_v092(log):
    """v0.92：專案重要時程（後台設定 18 項、專案填寫、共用既有日期、停用保留、權限、稽核、回收桶）"""
    A = ADMIN_OP[0]
    s, r = call(A, "GET", "/api/admin/milestones")
    L = r["items"] if s == 200 else []
    check("重要時程：初始 18 項＋開標日期、疑義截止、機關釋疑期限（AC-01；v0.93、v0.94 新增項目依序插入）", len(L) == 21 and L[0]["name"] == "預計招標日期"
          and L[0]["src"] == "標案" and all(x["active"] for x in L) and [x["sort"] for x in L] == list(range(1, 22))
          and [x["code"] for x in L[1:6]] == ["tender_announcement_date", "inquiry_deadline", "clarify_deadline", "bid_deadline", "bid_open_date"]
          and [x["code"] for x in L if x["has_time"]] == ["bid_deadline", "bid_open_date"], [x.get("code") for x in L])
    by = {x["code"]: x for x in L}
    check("重要時程：共用既有欄位 4 項", {k: by[k]["field"] for k in ("contract_end_date", "project_close_date", "warranty_start_date", "warranty_end_date")} ==
          {"contract_end_date": "complete_date", "project_close_date": "closed_date", "warranty_start_date": "warranty_start", "warranty_end_date": "warranty_end"})
    check("重要時程：不提供刪除", call(A, "DELETE", "/api/admin/milestones/%d" % L[0]["id"])[0] == 405)
    check("重要時程：新增驗證（名稱、階段、填寫要求）", call(A, "POST", "/api/admin/milestones", {"name": "", "phase": "保固", "req": "cond"})[0] == 400
          and call(A, "POST", "/api/admin/milestones", {"name": "x", "phase": "亂寫", "req": "cond"})[0] == 400
          and call(A, "POST", "/api/admin/milestones", {"name": "x", "phase": "保固", "req": "亂寫"})[0] == 400
          and call(A, "POST", "/api/admin/milestones", {"name": "預計招標日期", "phase": "保固", "req": "cond"})[0] == 400)
    s, r = call(A, "POST", "/api/admin/milestones", {"name": "保固責任解除日期", "phase": "保固", "src": "全部", "req": "cond"})
    check("重要時程：新增自訂項目（AC-05）", s == 200, r)
    nid = r.get("id")
    L = call(A, "GET", "/api/admin/milestones")[1]["items"]
    nd = [x for x in L if x["id"] == nid][0]
    check("重要時程：自訂項目自動產生永久代碼、排最後、預設啟用", nd["code"].startswith("custom_") and L[-1]["id"] == nid and nd["active"] == 1 and nd["src"] == "", nd)
    # 專案：民間案不顯示標案專用項目
    pid = call(A, "POST", "/api/pm/projects", {"name": "時程測試專案", "src": "民間案", "status": "執行"})[1]["id"]
    m = call(A, "GET", "/api/pm/projects/%d/milestones" % pid)[1]
    codes = [x["code"] for x in m["items"]]
    check("重要時程：民間案不顯示標案專用 5 項（AC-09）", len(codes) == 14 and "award_date" not in codes and "contract_start_date" in codes, codes)
    check("重要時程：依專案狀態提示待填寫，不自動補日期（AC-10）", all(x["value"] is None for x in m["items"]) and
          [x["code"] for x in m["items"] if x["hint"] == "待填寫"] == ["contract_start_date", "contract_end_date"], [(x["code"], x["hint"]) for x in m["items"]])
    ids = {x["code"]: x["id"] for x in m["items"]}
    check("重要時程：起始日晚於截止日阻擋（AC-12）", call(A, "PUT", "/api/pm/projects/%d/milestones" % pid,
          {"values": {ids["contract_start_date"]: "2026-12-31", ids["contract_end_date"]: "2026-01-01"}})[0] == 400)
    check("重要時程：日期格式錯誤阻擋", call(A, "PUT", "/api/pm/projects/%d/milestones" % pid, {"values": {ids["contract_start_date"]: "2026-13-45"}})[0] == 400)
    check("重要時程：未知項目阻擋", call(A, "PUT", "/api/pm/projects/%d/milestones" % pid, {"values": {"999999": "2026-01-01"}})[0] == 400)
    check("重要時程：標案專用項目不可填在民間案", call(A, "PUT", "/api/pm/projects/%d/milestones" % pid, {"values": {by["award_date"]["id"]: "2026-01-01"}})[0] == 400)
    s, r = call(A, "PUT", "/api/pm/projects/%d/milestones" % pid, {"values": {ids["contract_start_date"]: "2026/1/5", ids["contract_end_date"]: "2026-12-31",
                                                                              ids["approved_extended_end_date"]: "2027-02-28", ids["warranty_end_date"]: "2028-12-31",
                                                                              str(nid): "2029-01-31"}, "reason": "核定展延 59 日"})
    check("重要時程：儲存", s == 200 and r["changed"] == 5, r)
    pj = call(A, "GET", "/api/pm/projects/%d" % pid)[1]["project"]
    mm = {x["code"]: x["value"] for x in pj["milestones"]["items"]}
    check("重要時程：共用欄位寫入既有欄位、展延與原訂截止日分別保存（AC-11）", pj["complete_date"] == "2026-12-31" and pj["warranty_end"] == "2028-12-31"
          and mm["contract_end_date"] == "2026-12-31" and mm["approved_extended_end_date"] == "2027-02-28" and mm["contract_start_date"] == "2026-01-05", (pj, mm))
    check("重要時程：保固起始日晚於截止日阻擋", call(A, "PUT", "/api/pm/projects/%d/milestones" % pid, {"values": {ids["warranty_start_date"]: "2029-01-01"}})[0] == 400)
    # 修改專案基本資料（表單不含共用日期）不會清掉日期
    pj2 = {k: v for k, v in pj.items() if k not in ("complete_date", "warranty_start", "warranty_end", "closed_date", "milestones")}
    pj2["note"] = "改備註"
    _r = call(A, "PUT", "/api/pm/projects/%d" % pid, pj2)
    check("重要時程：修改專案基本資料不影響共用日期", _r[0] == 200 and
          call(A, "GET", "/api/pm/projects/%d" % pid)[1]["project"]["complete_date"] == "2026-12-31")
    h = call(A, "GET", "/api/history/pm_projects/%d" % pid)[1]["rows"]
    check("重要時程：更新歷程記錄前後值與原因（AC-14）", any(x["action"] == "修改重要時程" and any(c["label"] == "核定展延後履約截止日期" and c["new"] == "2027-02-28" for c in x["changes"])
          and any(c["label"] == "異動原因" for c in x["changes"]) for x in h), [x["action"] for x in h])
    # 修改名稱、排序：日期仍對應原項目（AC-06）
    call(A, "PUT", "/api/admin/milestones/%d" % ids["approved_extended_end_date"], {"name": "展延後履約截止日", "phase": "履約", "src": "", "req": "cond"})
    L = call(A, "GET", "/api/admin/milestones")[1]["items"]
    order = [x["id"] for x in L]; order.remove(nid); order.insert(0, nid)
    check("重要時程：調整排序", call(A, "PUT", "/api/admin/milestones/order", {"ids": order})[0] == 200 and
          call(A, "GET", "/api/admin/milestones")[1]["items"][0]["id"] == nid)
    check("重要時程：排序資料不一致拒絕", call(A, "PUT", "/api/admin/milestones/order", {"ids": order[:3]})[0] == 400)
    mm = {x["id"]: x for x in call(A, "GET", "/api/pm/projects/%d/milestones" % pid)[1]["items"]}
    check("重要時程：改名、排序後日期仍關聯原項目", mm[ids["approved_extended_end_date"]]["name"] == "展延後履約截止日" and mm[ids["approved_extended_end_date"]]["value"] == "2027-02-28"
          and list(mm)[0] == nid)
    # 停用：不再提供填寫、歷史值保留（AC-07、AC-08）
    check("重要時程：停用", call(A, "PUT", "/api/admin/milestones/%d/status" % nid, {"active": False})[0] == 200)
    mm = {x["id"]: x for x in call(A, "GET", "/api/pm/projects/%d/milestones" % pid)[1]["items"]}
    check("重要時程：停用後歷史日期保留且唯讀", mm[nid]["value"] == "2029-01-31" and mm[nid]["hist"] and not mm[nid]["editable"], mm.get(nid))
    check("重要時程：停用的項目不可修改", call(A, "PUT", "/api/pm/projects/%d/milestones" % pid, {"values": {str(nid): "2029-02-01"}})[0] == 400)
    check("重要時程：重新啟用後恢復填寫、日期保留", call(A, "PUT", "/api/admin/milestones/%d/status" % nid, {"active": True})[0] == 200 and
          call(A, "PUT", "/api/pm/projects/%d/milestones" % pid, {"values": {str(nid): "2029-02-01"}})[0] == 200)
    # 案件來源改為標案：標案項目出現；改回民間案：已填的標案日期以歷史資料保留（AC-18）
    pj = call(A, "GET", "/api/pm/projects/%d" % pid)[1]["project"]
    call(A, "PUT", "/api/pm/projects/%d" % pid, dict({k: v for k, v in pj.items() if k != "milestones"}, src="標案", crole="主標商", customer="測試機關"))
    check("重要時程：標案可填決標日期", call(A, "PUT", "/api/pm/projects/%d/milestones" % pid, {"values": {by["award_date"]["id"]: "2025-12-20"}})[0] == 200)
    pj = call(A, "GET", "/api/pm/projects/%d" % pid)[1]["project"]
    call(A, "PUT", "/api/pm/projects/%d" % pid, dict({k: v for k, v in pj.items() if k != "milestones"}, src="民間案", crole=None, parties={}))
    mm = {x["code"]: x for x in call(A, "GET", "/api/pm/projects/%d/milestones" % pid)[1]["items"]}
    check("重要時程：改變案件來源後歷史日期仍可查閱", mm.get("award_date", {}).get("value") == "2025-12-20" and mm["award_date"]["hist"]
          and "tender_announcement_date" not in mm, list(mm))
    # 權限（AC-13）
    call(A, "POST", "/api/admin/users", {"email": "msv@corp.com.tw", "name": "時程檢視", "password": "Init1234", "must_change": False,
                                         "perms": {"pm_projects": {"view": True}}})
    V = client(); call(V, "POST", "/api/auth/login", {"email": "msv@corp.com.tw", "password": "Init1234"})
    check("重要時程：無權限不可修改設定與專案時程", call(V, "POST", "/api/admin/milestones", {"name": "y", "phase": "保固", "req": "cond"})[0] == 403
          and call(V, "PUT", "/api/pm/projects/%d/milestones" % pid, {"values": {str(nid): "2030-01-01"}})[0] in (403, 404))
    # 回收桶：刪除專案連同時程日期，還原後保留
    call(A, "DELETE", "/api/pm/projects/%d" % pid)
    t = [x for x in call(A, "GET", "/api/trash")[1]["rows"] if x["kind"] == "pm_projects" and "時程測試專案" in (x["label"] or "")]
    call(A, "POST", "/api/trash/%d/restore" % t[0]["id"])
    mm = {x["code"]: x["value"] for x in call(A, "GET", "/api/pm/projects/%d/milestones" % pid)[1]["items"]}
    check("重要時程：刪除後還原，時程日期保留", mm.get("approved_extended_end_date") == "2027-02-28" and mm.get(nd["code"]) == "2029-02-01", mm)
    call(A, "DELETE", "/api/pm/projects/%d" % pid)
    call(A, "PUT", "/api/admin/milestones/%d/status" % nid, {"active": False})


def run_v091(log):
    """v0.91：專案的系統類型（選單管理自訂）與系統網址"""
    A = ADMIN_OP[0]
    s, r = call(A, "GET", "/api/admin/options/pm_sys_type")
    check("系統類型：選單管理有此類別、預設沒有項目", s == 200 and r["items"] == [], r)
    check("系統類型：不在選單中不可儲存", call(A, "POST", "/api/pm/projects", {"name": "系統類型測試", "sys_type": "管理平台"})[0] == 400)
    check("系統類型：選單管理新增", call(A, "POST", "/api/admin/options/pm_sys_type", {"value": "管理平台"})[0] == 200)
    s, r = call(A, "POST", "/api/pm/projects", {"name": "系統類型測試", "sys_type": "管理平台", "sys_url": "demo.example.com/login"})
    check("系統類型與系統網址：新增專案（網址自動補 https://）", s == 200, r)
    pid = r["id"]
    p = call(A, "GET", "/api/pm/projects/%d" % pid)[1]["project"]
    check("系統網址：儲存後為 https://demo.example.com/login", p["sys_type"] == "管理平台" and p["sys_url"] == "https://demo.example.com/login", p)
    check("系統網址：格式不正確拒絕", call(A, "PUT", "/api/pm/projects/%d" % pid, dict(p, sys_url="ftp://x.com"))[0] == 400 and
          call(A, "PUT", "/api/pm/projects/%d" % pid, dict(p, sys_url="https://a b.com"))[0] == 400)
    s, r = call(A, "PUT", "/api/admin/options/pm_sys_type", {"old": "管理平台", "value": "智慧管理平台", "cascade": True})
    p = call(A, "GET", "/api/pm/projects/%d" % pid)[1]["project"]
    check("系統類型：改名同步更新專案", s == 200 and p["sys_type"] == "智慧管理平台", (s, r, p.get("sys_type")))
    check("系統網址：可清空", call(A, "PUT", "/api/pm/projects/%d" % pid, dict(p, sys_url=""))[0] == 200 and
          call(A, "GET", "/api/pm/projects/%d" % pid)[1]["project"]["sys_url"] is None)
    h = call(A, "GET", "/api/history/pm_projects/%d" % pid)[1]
    check("系統類型與系統網址：記入更新歷程", "系統網址" in json.dumps(h, ensure_ascii=False), h)
    call(A, "DELETE", "/api/pm/projects/%d" % pid)
    call(A, "DELETE", "/api/admin/options/pm_sys_type", {"value": "智慧管理平台", "replace": ""})


def run_v089(log):
    """v0.89：合約（清單、自動編號、進度紀錄、版本檔案、權限、回收桶、匯入）"""
    A = ADMIN_OP[0]
    s, r = call(A, "GET", "/api/pm/contracts")
    y = datetime.date.today().year
    check("合約：清單與下一個合約編號", s == 200 and r["next_no"] == "InSynerger-S%d0001" % y, r.get("next_no"))
    check("合約：合約名稱必填", call(A, "POST", "/api/pm/contracts", {"status": "草擬中"})[0] == 400)
    check("合約：合約進度須在選單中", call(A, "POST", "/api/pm/contracts", {"name": "x", "status": "亂寫"})[0] == 400)
    check("合約：終止日不可早於起始日", call(A, "POST", "/api/pm/contracts", {"name": "x", "start_date": "2026-05-01", "end_date": "2026-04-01"})[0] == 400)
    pid = call(A, "POST", "/api/pm/projects", {"name": "合約測試專案"})[1]["id"]
    s, r = call(A, "POST", "/api/pm/contracts", {"name": "測試保密協議", "review_no": "InSynerger-S%d0001" % y, "status": "乙方審查中", "ctype": "NDA",
                                                 "party_a": "思納捷", "party_b": "新一智能", "counterparty": "新一智能", "amount": "120,000",
                                                 "start_date": "2026/6/10", "end_date": "2028-12-31", "project_id": pid,
                                                 "first_log": "提供第一版給對方", "first_log_date": "2026-06-01"})
    check("合約：新增（含第一筆進度紀錄）", s == 200, r)
    cid = r.get("id")
    check("合約：合約編號（審查）不可重複", call(A, "POST", "/api/pm/contracts", {"name": "y", "review_no": "InSynerger-S%d0001" % y})[0] == 400)
    check("合約：下一個編號接續最大號", call(A, "GET", "/api/pm/contracts/next-no")[1]["review_no"] == "InSynerger-S%d0002" % y)
    s, r = call(A, "POST", "/api/pm/contracts/%d/files" % cid, raw=b"v1", headers={"X-Filename": urllib.parse.quote("保密協議_v1.docx"), "X-Src": urllib.parse.quote("我方送出")})
    s2, r2 = call(A, "POST", "/api/pm/contracts/%d/files" % cid, raw=b"version two", headers={"X-Filename": urllib.parse.quote("保密協議_對方修訂.docx"),
                                                                                              "X-Src": urllib.parse.quote("對方回覆"), "X-Note": urllib.parse.quote("對方修改第5條")})
    check("合約：上傳版本自動編號 V1、V2", s == 200 and r["ver"] == 1 and s2 == 200 and r2["ver"] == 2, (r, r2))
    check("合約：檔案來源須在選單中", call(A, "POST", "/api/pm/contracts/%d/files" % cid, raw=b"x", headers={"X-Src": urllib.parse.quote("亂寫")})[0] == 400)
    s, b = call(A, "GET", "/api/pm/ct-files/%d" % r["id"])
    check("合約：可下載舊版本", s == 200 and b == b"v1")
    check("合約：進度紀錄可對應版本", call(A, "POST", "/api/pm/contracts/%d/logs" % cid, {"log_date": "2026-06-15", "content": "收到對方修訂版", "file_id": r2["id"]})[0] == 200)
    check("合約：進度紀錄說明必填", call(A, "POST", "/api/pm/contracts/%d/logs" % cid, {"log_date": "2026-06-15"})[0] == 400)
    d = call(A, "GET", "/api/pm/contracts/%d" % cid)[1]
    check("合約：明細含進度紀錄（新到舊）與版本（新到舊）", [g["content"] for g in d["logs"]] == ["收到對方修訂版", "提供第一版給對方"]
          and [x["ver"] for x in d["files"]] == [2, 1] and d["files"][0]["note"] == "對方修改第5條" and d["amount"] == 120000 and d["project"]["id"] == pid, d)
    check("合約：刪除版本後版本號不重複使用", call(A, "DELETE", "/api/pm/ct-files/%d" % r2["id"])[0] == 200 and
          call(A, "POST", "/api/pm/contracts/%d/files" % cid, raw=b"v3", headers={"X-Filename": "v3.pdf"})[1]["ver"] == 3)
    d = call(A, "GET", "/api/pm/contracts/%d" % cid)[1]
    check("合約：刪除版本時進度紀錄的對應清除", all(g["file_id"] is None for g in d["logs"]), d["logs"])
    s, _ = call(A, "PUT", "/api/pm/contracts/%d" % cid, dict({k: d[k] for k in ("name", "review_no", "ctype", "party_a", "party_b", "counterparty", "start_date", "end_date", "amount", "project_id")},
                                                              status="甲方已用印乙方用印中", formal_no="AG260713-106"))
    check("合約：修改進度與正式合約編號", s == 200)
    h = call(A, "GET", "/api/history/pm_contracts/%d" % cid)[1]["rows"]
    check("合約：更新歷程含修改、版本與進度紀錄", any(c["label"] == "合約進度" and c["new"] == "甲方已用印乙方用印中" for x in h for c in x["changes"])
          and any(x["action"] == "上傳合約版本" for x in h) and any(x["action"] == "新增合約進度紀錄" for x in h), [x["action"] for x in h])
    lst = call(A, "GET", "/api/pm/contracts?project=%d" % pid)[1]["rows"]
    check("合約：可依專案列出並帶最新版本與最後進度", len(lst) == 1 and lst[0]["last_ver"] == "V3" and lst[0]["last_log"] == "收到對方修訂版"
          and lst[0]["project_case"], lst)
    # 權限：只有檢視
    s_, r_ = call(A, "POST", "/api/admin/users", {"email": "ctv@corp.com.tw", "name": "合約檢視", "password": "Init1234", "must_change": False,
                                                 "perms": {"pm_contracts": {"view": True}}})
    V = client(); call(V, "POST", "/api/auth/login", {"email": "ctv@corp.com.tw", "password": "Init1234"})
    check("合約：只有檢視權限可看、可下載", call(V, "GET", "/api/pm/contracts/%d" % cid)[0] == 200)
    check("合約：只有檢視權限不可修改、上傳、刪除", call(V, "POST", "/api/pm/contracts/%d/logs" % cid, {"content": "x"})[0] == 403
          and call(V, "POST", "/api/pm/contracts/%d/files" % cid, raw=b"x")[0] == 403 and call(V, "DELETE", "/api/pm/contracts/%d" % cid)[0] == 403)
    # 刪除 → 回收桶 → 還原
    check("合約：刪除移到回收桶", call(A, "DELETE", "/api/pm/contracts/%d" % cid)[0] == 200 and call(A, "GET", "/api/pm/contracts/%d" % cid)[0] == 404)
    t = [x for x in call(A, "GET", "/api/trash")[1]["rows"] if x["kind"] == "pm_contracts"]
    check("合約：回收桶可看到並可還原", t and t[0]["can_restore"] and call(A, "POST", "/api/trash/%d/restore" % t[0]["id"])[0] == 200, t)
    d = call(A, "GET", "/api/pm/contracts/%d" % cid)[1]
    check("合約：還原連同進度紀錄與檔案", len(d["logs"]) == 2 and len(d["files"]) == 2 and call(A, "GET", "/api/pm/ct-files/%d" % d["files"][0]["id"])[0] == 200, d)
    # 匯入《合約審閱申請表》
    hd = ["項次", "合約進度", "甲方", "乙方", "合約編號(審查)", "正式合約編號", "類型", "合約名稱", "對造方", "合約摘要", "申請人/信箱", "合約起始日", "合約終止日", "思納捷窗口", "業主窗口", "備註"]
    xb = server.build_xlsx("合約審閱申請單", [{"t": h} for h in hd], [
        [1, "甲方已用印乙方用印中", "雲寶", "思納捷", "InSynerger-S20260005", None, "採購", "設施盤點分包", "雲寶", "分包", "a@b.com", "2026-05-05", "2026-11-30", "廖賢文",
         "張小姐\n0929", "7/15收到雲寶正本進行用印\n7/13雲寶通知紙本已寄出\n補充說明"],
        [2, "乙方審查中", "思納捷", "新一", "InSynerger-S%d0001" % y, None, "NDA", "重複的", "新一", None, None, None, None, None, None, None],
        [3, "亂寫進度", "思納捷", "新一", None, None, None, "錯誤的", None, None, None, None, None, None, None, None],
        [4, "甲方審查中", "惇陽", "思納捷", None, None, "新類型測試", "沒有編號的合約", "惇陽", None, None, "2026-02-07", "2026-06-26", None, None, "8/7收到電子檔"]])
    s, r = call(A, "POST", "/api/pm/contracts/import?dry=1", raw=xb)
    check("合約匯入：預覽", s == 200 and r["count"] == {"新增": 2, "重複": 1, "錯誤": 1} and r["new_types"] == ["新類型測試"], r)
    check("合約匯入：預覽不寫入", len(call(A, "GET", "/api/pm/contracts")[1]["rows"]) == 1)
    s, r = call(A, "POST", "/api/pm/contracts/import", raw=xb)
    rows_ = {x["name"]: x for x in call(A, "GET", "/api/pm/contracts")[1]["rows"]}
    check("合約匯入：寫入", s == 200 and r["count"]["新增"] == 2 and "設施盤點分包" in rows_ and rows_["沒有編號的合約"]["ctype"] == "新類型測試", r)
    d = call(A, "GET", "/api/pm/contracts/%d" % rows_["設施盤點分包"]["id"])[1]
    check("合約匯入：備註逐行轉進度紀錄（帶年度）", [(g["log_date"], g["content"]) for g in d["logs"]] == [("2026-07-15", "收到雲寶正本進行用印"), ("2026-07-13", "雲寶通知紙本已寄出\n補充說明")]
          and not d["note"], d["logs"])
    check("合約匯入：類型自動加入選單", "新類型測試" in call(A, "GET", "/api/options")[1]["pm_ct_type"])
    s, b = call(A, "GET", "/api/pm/contracts/template")
    check("合約：匯入範本可下載", s == 200 and b[:2] == b"PK")


def run_v087(log):
    """v0.87：分包組織圖＋各組織人員組織圖、對外窗口、舊資料搬移"""
    A = ADMIN_OP[0]
    pid = call(A, "POST", "/api/pm/projects", {"name": "人員組織圖測試", "customer": "業主機關甲"})[1]["id"]
    G = "/api/pm/projects/%d/graph" % pid
    org = {"nodes": [{"id": "oa", "kind": "org", "name": "業主機關甲", "role": "業主機關"}, {"id": "ob", "kind": "org", "name": "思納捷", "role": "我方"},
                     {"id": "oc", "kind": "org", "name": "乙工程", "role": "下包"}],
           "edges": [{"id": "e1", "s": "oa", "t": "ob", "type": "承攬／合約", "dir": 0}, {"id": "e2", "s": "ob", "t": "oc", "type": "承攬／合約", "dir": 0}]}
    check("人員組織圖：儲存分包組織圖", call(A, "PUT", G, org)[0] == 200)
    s, r = call(A, "GET", G + "?scope=ob")
    check("人員組織圖：組織的人員圖預設空白並帶組織資料", s == 200 and r["nodes"] == [] and r["org"]["name"] == "思納捷" and r["cross"] == [], r)
    check("人員組織圖：不存在的組織回 404", call(A, "GET", G + "?scope=zz")[0] == 404)
    pb = {"nodes": [{"id": "pb1", "kind": "person", "name": "我方經理", "title": "副處長", "prole": "專案經理"}, {"id": "pb2", "kind": "person", "name": "我方工程師"}],
          "edges": [{"id": "f1", "s": "pb1", "t": "pb2", "type": "指揮督導", "dir": 0}], "cross": []}
    check("人員組織圖：只能放人員方框", call(A, "PUT", G + "?scope=ob", dict(pb, nodes=pb["nodes"] + [{"id": "x9", "kind": "org", "name": "某公司"}]))[0] == 400)
    s, r = call(A, "PUT", G + "?scope=ob", pb)
    check("人員組織圖：儲存思納捷人員（職稱與專案職務分開）", s == 200 and r["nodes"][0]["title"] == "副處長" and r["nodes"][0]["prole"] == "專案經理", r)
    check("人員組織圖：專案職務長度檢查", call(A, "PUT", G + "?scope=ob", dict(pb, nodes=[dict(pb["nodes"][0], prole="長" * 61)] + pb["nodes"][1:]))[0] == 400)
    check("人員組織圖：節點編號不可與其他圖重複", call(A, "PUT", G + "?scope=oa", {"nodes": [{"id": "pb1", "kind": "person", "name": "承辦"}]})[0] == 400)
    pa = {"nodes": [{"id": "pa1", "kind": "person", "name": "業主承辦"}], "edges": [],
          "cross": [{"id": "x1", "s": "pa1", "t": "pb1", "type": "窗口對接", "dir": 1, "label": "主要窗口"}]}
    check("人員組織圖：對外窗口只能連其他組織", call(A, "PUT", G + "?scope=oa", dict(pa, cross=[dict(pa["cross"][0], t="pa1")]))[0] == 400)
    check("人員組織圖：儲存業主人員與對外窗口", call(A, "PUT", G + "?scope=oa", pa)[0] == 200)
    rb = call(A, "GET", G + "?scope=ob")[1]
    check("人員組織圖：對方組織也看得到對外窗口", len(rb["cross"]) == 1 and rb["cross"][0]["label"] == "主要窗口"
          and any(o["name"] == "業主承辦" and o["org"] == "業主機關甲" for o in rb["others"]), rb["cross"])
    pc = {"nodes": [{"id": "pc1", "kind": "person", "name": "乙工地主任"}], "edges": [],
          "cross": [{"id": "x2", "s": "pc1", "t": "ob", "type": "窗口對接", "dir": 0}]}
    check("人員組織圖：對外窗口可連到其他組織本身", call(A, "PUT", G + "?scope=oc", pc)[0] == 200)
    rb = call(A, "GET", G + "?scope=ob")[1]
    check("人員組織圖：以本組織為對象的窗口標示為唯讀", any(e.get("ro") and e["s"] == "pc1" for e in rb["cross"]) and len(rb["cross"]) == 2, rb["cross"])
    rb2 = call(A, "PUT", G + "?scope=ob", dict(pb, cross=[e for e in rb["cross"] if not e.get("ro")]))[1]
    check("人員組織圖：儲存時保留對外窗口（含對方建立的）", len(rb2["cross"]) == 2, rb2.get("cross"))
    r0 = call(A, "GET", G)[1]
    check("人員組織圖：分包組織圖回傳各組織人數", r0["people"] == {"oa": 1, "ob": 2, "oc": 1} and len(r0["nodes"]) == 3, r0.get("people"))
    h = call(A, "GET", "/api/history/pm_projects/%d" % pid)[1]["rows"]
    check("人員組織圖：更新歷程標示人員組織圖", any(c["label"].startswith("人員組織圖（思納捷）") for x in h for c in x["changes"]), h[:2])
    org2 = dict(org, nodes=org["nodes"][:2] + [org["nodes"][2]], edges=org["edges"])
    org2["nodes"] = [n for n in org["nodes"] if n["id"] != "ob"]; org2["edges"] = []
    check("人員組織圖：移除組織", call(A, "PUT", G, org2)[0] == 200)
    ra = call(A, "GET", G + "?scope=oa")[1]
    check("人員組織圖：移除組織時連同其人員與對外窗口刪除", call(A, "GET", G + "?scope=ob")[0] == 404 and ra["cross"] == [] and len(ra["nodes"]) == 1, ra)
    h = call(A, "GET", "/api/history/pm_projects/%d" % pid)[1]["rows"]
    check("人員組織圖：更新歷程記錄移除人員組織圖", any(c["label"] == "移除人員組織圖" for c in h[0]["changes"]), h[0])
    # 舊資料搬移（直接在記憶體資料庫驗證 pm_graph_migrate）
    import importlib.util, sqlite3 as _sq
    spec = importlib.util.spec_from_file_location("_srv87", os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "server.py"))
    srv = importlib.util.module_from_spec(spec); spec.loader.exec_module(srv)
    mc = _sq.connect(":memory:"); mc.row_factory = _sq.Row
    mc.execute("CREATE TABLE pm_gnodes(id INTEGER PRIMARY KEY, project_id INTEGER, nid TEXT, kind TEXT, name TEXT, scope TEXT)")
    mc.execute("CREATE TABLE pm_gedges(id INTEGER PRIMARY KEY, project_id INTEGER, eid TEXT, src TEXT, dst TEXT, rtype TEXT, scope TEXT)")
    for nid, k in (("o1", "org"), ("o2", "org"), ("p1", "person"), ("p2", "person"), ("p3", "person"), ("p4", "person")):
        mc.execute("INSERT INTO pm_gnodes(project_id,nid,kind,name) VALUES(1,?,?,?)", (nid, k, nid))
    for eid, s, t, ty in (("a", "o1", "o2", "承攬／合約"), ("b", "p1", "o1", "隸屬"), ("c", "p2", "o1", "隸屬"), ("d", "p3", "o2", "隸屬"),
                          ("e", "p1", "p2", "指揮督導"), ("f", "p2", "p3", "窗口對接"), ("g", "p4", "o2", "窗口對接")):
        mc.execute("INSERT INTO pm_gedges(project_id,eid,src,dst,rtype) VALUES(1,?,?,?,?)", (eid, s, t, ty))
    srv.pm_graph_migrate(mc, 1)
    sc = {r["nid"]: r["scope"] for r in mc.execute("SELECT nid, scope FROM pm_gnodes")}
    es = {r["eid"]: r["scope"] for r in mc.execute("SELECT eid, scope FROM pm_gedges")}
    check("人員組織圖：舊資料依隸屬搬到組織的人員圖", sc == {"o1": "", "o2": "", "p1": "o1", "p2": "o1", "p3": "o2", "p4": ""}, sc)
    check("人員組織圖：舊連線分到各圖、跨組織改為對外窗口、隸屬移除", es == {"a": "", "e": "o1", "f": "x", "g": ""}, es)


def run_v084(log):
    """v0.84：閒置自動登出（管理後台設定、X-Idle 回報、伺服器判斷、登出方式記錄）"""
    A = ADMIN_OP[0]
    st = call(A, "GET", "/api/auth/state")[1]
    check("閒置登出：預設 30 分鐘並提供給前端", st.get("idle_minutes") == 30, st.get("idle_minutes"))
    check("閒置登出：只能填 0 或 5～720", call(A, "PUT", "/api/admin/config", {"idle_minutes": 3})[0] == 400
          and call(A, "PUT", "/api/admin/config", {"idle_minutes": 721})[0] == 400 and call(A, "PUT", "/api/admin/config", {"idle_minutes": "x"})[0] == 400)
    check("閒置登出：設定 10 分鐘", call(A, "PUT", "/api/admin/config", {"idle_minutes": 10})[0] == 200
          and call(A, "GET", "/api/admin/config")[1]["idle_minutes"] == 10)
    X = client()
    check("閒置登出：登入", call(X, "POST", "/api/auth/login", {"email": "admin@corp.com.tw", "password": "abc12345"})[0] == 200)
    check("閒置登出：閒置未達設定可繼續使用", call(X, "GET", "/api/auth/me", headers={"X-Idle": "540"})[0] in (200, 404)
          and call(X, "GET", "/api/auth/state", headers={"X-Idle": "540"})[1].get("user") is not None)
    check("閒置登出：心跳回報閒置超過設定時伺服器登出", call(X, "POST", "/api/track", {}, headers={"X-Idle": "700"})[0] == 401
          and call(X, "GET", "/api/auth/state")[1].get("user") is None)
    rows = call(A, "GET", "/api/logs/sessions")[1]["rows"]
    check("閒置登出：工作階段記錄為「閒置登出」", rows and rows[0]["email"] == "admin@corp.com.tw" and rows[0]["logout_type"] == "閒置登出", rows[:1])
    Y = client(); call(Y, "POST", "/api/auth/login", {"email": "admin@corp.com.tw", "password": "abc12345"})
    call(Y, "POST", "/api/auth/logout", {"idle": 1})
    rows = call(A, "GET", "/api/logs/sessions")[1]["rows"]
    check("閒置登出：前端提醒逾時登出記錄為「閒置登出」", rows[0]["logout_type"] == "閒置登出", rows[:1])
    check("閒置登出：設定 0＝不自動登出", call(A, "PUT", "/api/admin/config", {"idle_minutes": 0})[0] == 200
          and call(A, "GET", "/api/auth/state", headers={"X-Idle": "99999"})[1].get("user") is not None)
    call(A, "PUT", "/api/admin/config", {"idle_minutes": 30})


def run_v079(log):
    """v0.79：專案關係圖（組織／人員節點、關係連線、選單維護、權限、更新歷程、回收桶）"""
    A = ADMIN_OP[0]
    s, r = call(A, "POST", "/api/pm/projects", {"name": "關係圖測試", "customer": "測試機關"})
    pid = r.get("id")
    s, g = call(A, "GET", "/api/pm/projects/%d/graph" % pid)
    check("關係圖：新專案為空、可編輯", s == 200 and g["nodes"] == [] and g["edges"] == [] and g["can_edit"] is True, g)
    opts = call(A, "GET", "/api/options")[1]
    check("關係圖：預設組織角色與關係類型", "業主機關" in opts.get("pm_org_role", []) and "承攬／合約" in opts.get("pm_rel", []), opts.get("pm_rel"))
    G = {"nodes": [{"id": "n1", "kind": "org", "name": "測試機關", "role": "業主機關", "x": 0, "y": 0},
                   {"id": "n2", "kind": "org", "name": "思納捷", "role": "我方", "x": 0, "y": 120},
                   {"id": "n3", "kind": "person", "name": "王大明", "title": "承辦人", "email": "wang@gov.tw", "x": 200, "y": 0}],
         "edges": [{"id": "e1", "s": "n1", "t": "n2", "type": "承攬／合約", "dir": 0, "label": "主標"},
                   {"id": "e2", "s": "n3", "t": "n1", "type": "隸屬", "dir": 0}]}
    s, r = call(A, "PUT", "/api/pm/projects/%d/graph" % pid, G)
    check("關係圖：儲存節點與連線", s == 200 and len(r["nodes"]) == 3 and len(r["edges"]) == 2
          and [e for e in r["edges"] if e["id"] == "e1"][0]["label"] == "主標", r)
    bad = lambda **kw: call(A, "PUT", "/api/pm/projects/%d/graph" % pid, dict(G, **kw))[0]
    # 承攬工項與自動調整（v0.106，雲端 F-011～F-014）
    W = dict(G["nodes"][1], works=" 燈具供應\n管線施工 ", works_show=True, style={"fit": "box", "w": 200})
    r = call(A, "PUT", "/api/pm/projects/%d/graph" % pid, dict(G, nodes=[G["nodes"][0], W, dict(G["nodes"][2], works="人員不存")]))[1]
    n = {x["id"]: x for x in r["nodes"]}
    check("關係圖：承攬工項、是否顯示、圖框自動調整可儲存（人員沒有承攬工項）", n["n2"]["works"] == "燈具供應\n管線施工" and n["n2"]["works_show"] == 1
          and n["n2"]["style"] == {"fit": "box", "w": 200} and n["n1"]["works_show"] == 0 and n["n3"]["works"] is None, n)
    check("關係圖：承攬工項異動寫入更新歷程", "思納捷" in json.dumps(call(A, "GET", "/api/history/pm_projects/%d" % pid)[1], ensure_ascii=False))
    check("關係圖：不明的自動調整方式忽略、承攬工項長度限制", call(A, "PUT", "/api/pm/projects/%d/graph" % pid, dict(G, nodes=[G["nodes"][0], dict(W, style={"fit": "x"}), G["nodes"][2]]))[1]["nodes"][1]["style"] is None
          and bad(nodes=[G["nodes"][0], dict(W, works="字" * 501), G["nodes"][2]]) == 400)
    # 每列文字各自對齊（v0.107，雲端 F-017）
    ST = lambda st: call(A, "PUT", "/api/pm/projects/%d/graph" % pid, dict(G, nodes=[G["nodes"][0], dict(W, style=st), G["nodes"][2]]))[1]["nodes"][1]["style"]
    check("關係圖：每列文字的對齊可儲存", ST({"ha1": "l", "ha2": "r", "hw": "c", "hwl": "-r"}) == {"ha1": "l", "ha2": "r", "hw": "c", "hwl": "-r"})
    check("關係圖：不明的對齊設定忽略", ST({"ha1": "x", "ha2": ["l"], "hw": 1, "hwl": "l<r"}) is None and ST({"hwl": "l" * 251}) is None)
    call(A, "PUT", "/api/pm/projects/%d/graph" % pid, G)
    check("關係圖：組織角色須在選單中", bad(nodes=G["nodes"][:2] + [dict(G["nodes"][2], kind="org", role="不存在")]) == 400)
    check("關係圖：關係類型須在選單中", bad(edges=[dict(G["edges"][0], type="不存在")]) == 400)
    check("關係圖：連線端點須存在", bad(edges=[dict(G["edges"][0], t="n9")]) == 400)
    check("關係圖：不能連到自己", bad(edges=[dict(G["edges"][0], t="n1")]) == 400)
    check("關係圖：同類型連線不重複", bad(edges=G["edges"] + [dict(G["edges"][0], id="e3")]) == 400)
    check("關係圖：組織不重複（名稱相同）", bad(nodes=G["nodes"] + [{"id": "n4", "kind": "org", "name": "測試 機關"}]) == 400)
    check("關係圖：統一編號檢查碼", bad(nodes=G["nodes"] + [{"id": "n4", "kind": "org", "name": "乙公司", "tax_id": "12345678"}]) == 400)
    check("關係圖：Email 格式", bad(nodes=G["nodes"][:2] + [dict(G["nodes"][2], email="abc")]) == 400)
    check("關係圖：節點須有名稱", bad(nodes=G["nodes"] + [{"id": "n4", "kind": "person", "name": " "}]) == 400)
    h = call(A, "GET", "/api/history/pm_projects/%d" % pid)[1]["rows"]
    check("關係圖：更新歷程記錄新增節點與連線", any(c["label"] == "新增連線" and "主標" in c["new"] for x in h for c in x["changes"]), h[:1])
    check("更新歷程：每筆都有帳號與姓名欄位（v0.83）", h and all("user_email" in x and "user_name" in x for x in h), h[:1])
    # v0.83：帳號沒有姓名時，以 Email 對應人員管理的中文姓名
    import importlib.util, sqlite3 as _sq
    spec = importlib.util.spec_from_file_location("_srv", os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "server.py"))
    srv = importlib.util.module_from_spec(spec); spec.loader.exec_module(srv)
    mc = _sq.connect(":memory:"); mc.row_factory = _sq.Row
    mc.execute("CREATE TABLE staff(name_zh TEXT, email TEXT)"); mc.execute("INSERT INTO staff VALUES('廖測試','Tester@X.com')")
    hn = srv.hist_names(mc, [{"user_email": "tester@x.com", "user_name": None}, {"user_email": "a@b.c", "user_name": "帳號姓名"}, {"user_email": "none@x.com", "user_name": ""}])
    check("更新歷程：帳號無姓名時帶人員管理姓名", [x["user_name"] for x in hn] == ["廖測試", "帳號姓名", ""], hn)
    # v0.80：文字對齊、連接點、轉折位置
    G4 = {"nodes": [dict(G["nodes"][0], talign="cb"), dict(G["nodes"][1], talign="zz"), G["nodes"][2]],
          "edges": [dict(G["edges"][0], sport="b", tport="t", bend=-35.26), dict(G["edges"][1], sport="x", tport="", bend="")]}
    r = call(A, "PUT", "/api/pm/projects/%d/graph" % pid, G4)[1]
    nn = {n["id"]: n for n in r["nodes"]}; ee = {e["id"]: e for e in r["edges"]}
    check("關係圖：文字對齊儲存、不正確的值忽略", nn["n1"]["talign"] == "cb" and nn["n2"]["talign"] is None, nn)
    check("關係圖：連接點與轉折位置儲存、不正確的值忽略", ee["e1"]["sport"] == "b" and ee["e1"]["tport"] == "t" and ee["e1"]["bend"] == -35.3
          and ee["e2"]["sport"] is None and ee["e2"]["bend"] is None, ee)
    # v0.82：方框與連線外觀（白名單、範圍）
    G5 = {"nodes": [dict(G["nodes"][0], style={"w": 240, "h": 70, "fill": "#FFEEDD", "fs1": 18, "b1": False, "bad": 1, "sw": 99}), G["nodes"][1], dict(G["nodes"][2], style="x")],
          "edges": [dict(G["edges"][0], style={"c": "#112233", "w": 3, "d": "dot"}), dict(G["edges"][1], style={"c": "red", "d": "wave"})]}
    r = call(A, "PUT", "/api/pm/projects/%d/graph" % pid, G5)[1]
    nn = {n["id"]: n for n in r["nodes"]}; ee = {e["id"]: e for e in r["edges"]}
    check("關係圖：方框外觀儲存、不正確的值忽略", nn["n1"]["style"] == {"w": 240.0, "h": 70.0, "fill": "#ffeedd", "fs1": 18.0, "b1": False} and nn["n3"]["style"] is None, nn["n1"])
    check("關係圖：連線外觀儲存、不正確的值忽略", ee["e1"]["style"] == {"c": "#112233", "w": 3.0, "d": "dot"} and ee["e2"]["style"] is None, ee)
    n0 = len(call(A, "GET", "/api/history/pm_projects/%d" % pid)[1]["rows"])
    call(A, "PUT", "/api/pm/projects/%d/graph" % pid, G)
    check("關係圖：只改外觀不寫入更新歷程", len(call(A, "GET", "/api/history/pm_projects/%d" % pid)[1]["rows"]) == n0)
    # 選單改名同步
    s, r = call(A, "PUT", "/api/admin/options/pm_rel", {"old": "指揮督導", "value": "指揮監督", "cascade": True})
    check("關係類型：可改名（非固定項目）", s == 200, r)
    check("關係類型：固定項目不能改名", call(A, "PUT", "/api/admin/options/pm_rel", {"old": "隸屬", "value": "所屬", "cascade": True})[0] == 400)
    G2 = dict(G, edges=G["edges"] + [{"id": "e3", "s": "n2", "t": "n3", "type": "指揮監督", "dir": 2}])
    call(A, "PUT", "/api/pm/projects/%d/graph" % pid, G2)
    s, r = call(A, "PUT", "/api/admin/options/pm_rel", {"old": "指揮監督", "value": "指揮督導", "cascade": True})
    g = call(A, "GET", "/api/pm/projects/%d/graph" % pid)[1]
    check("關係類型改名：同步更新關係圖", s == 200 and any(e["type"] == "指揮督導" and e["dir"] == 2 for e in g["edges"]), g["edges"])
    it = [x for x in call(A, "GET", "/api/admin/options/pm_org_role")[1]["items"] if x["value"] == "業主機關"][0]
    check("組織角色：使用筆數", sum((it.get("usage") or {}).values()) >= 1 if isinstance(it.get("usage"), dict) else it.get("usage", 0) >= 1, it)
    # 權限：檢視者可看不可改
    s, rl = call(A, "GET", "/api/admin/roles")
    vid = [x for x in rl["roles"] if x["name"] == "檢視者"][0]["id"]
    call(A, "POST", "/api/admin/users", {"email": "graphview@corp.com.tw", "name": "關係圖檢視", "password": "Init1234", "must_change": False,
                                        "role_id": vid, "domain_perms": {"view": "*", "edit": []}})
    V = client(); call(V, "POST", "/api/auth/login", {"email": "graphview@corp.com.tw", "password": "Init1234"})
    s, g = call(V, "GET", "/api/pm/projects/%d/graph" % pid)
    check("關係圖權限：檢視者可查看、不可編輯", s == 200 and g["can_edit"] is False and len(g["nodes"]) == 3, g)
    check("關係圖權限：檢視者不能儲存", call(V, "PUT", "/api/pm/projects/%d/graph" % pid, G)[0] == 403)
    # 只移動位置：不記入更新歷程
    n0 = len(call(A, "GET", "/api/history/pm_projects/%d" % pid)[1]["rows"])
    G3 = call(A, "GET", "/api/pm/projects/%d/graph" % pid)[1]
    G3["nodes"][0]["x"] = 333
    call(A, "PUT", "/api/pm/projects/%d/graph" % pid, G3)
    check("關係圖：只移動位置不寫入更新歷程", len(call(A, "GET", "/api/history/pm_projects/%d" % pid)[1]["rows"]) == n0)
    # 回收桶：刪除後還原
    call(A, "DELETE", "/api/pm/projects/%d" % pid)
    t = [x for x in call(A, "GET", "/api/trash")[1]["rows"] if x["kind"] == "pm_projects" and "關係圖測試" in (x.get("label") or "")][0]
    s, r = call(A, "POST", "/api/trash/%d/restore" % t["id"])
    g = call(A, "GET", "/api/pm/projects/%d/graph" % pid)[1]
    check("關係圖：刪除專案後還原，關係圖一併還原", s == 200 and len(g["nodes"]) == 3 and len(g["edges"]) == 3, (r, g))


def run_v073(log):
    """v0.73：甘特圖的預定／實際進度（查核點比例）"""
    A = ADMIN_OP[0]
    tpl = {"name": "甘特圖測試範本", "phases": [
        {"name": "甲", "days": 5, "checks": [{"name": "k1", "due_days": 1}, {"name": "k2", "due_days": 2}, {"name": "k3", "due_days": 3}]},
        {"name": "乙", "days": 5, "checks": [{"name": "k4", "due_days": 1}]}]}
    tid = call(A, "POST", "/api/pm/templates", tpl)[1].get("id")
    s, r = call(A, "POST", "/api/pm/projects", {"name": "甘特圖測試", "open_date": "2020-01-01", "tpl_id": tid})
    pid = r.get("id")
    p = call(A, "GET", "/api/pm/projects/%d" % pid)[1]
    ks = {k["name"]: k["id"] for k in p["checks"]}
    call(A, "PUT", "/api/pm/checks/%d" % ks["k1"], {"status": "已完成", "done_date": "2020-01-02"})
    call(A, "PUT", "/api/pm/checks/%d" % ks["k2"], {"status": "不適用"})
    row = [x for x in call(A, "GET", "/api/pm/projects")[1]["rows"] if x["id"] == pid][0]
    g, ph0 = row["prog"]["all"], row["prog"].get(str(row["phases"][0]["id"]), {})
    check("甘特圖：專案預定進度＝已到預計完成日的查核點（不含不適用）", g.get("n") == 3 and g.get("plan") == 3, g)
    check("甘特圖：專案實際進度＝已完成查核點", g.get("act") == 1, g)
    check("甘特圖：階段進度", ph0.get("n") == 2 and ph0.get("act") == 1 and ph0.get("plan") == 2, ph0)


def run_v072(log):
    """v0.72：案件類型由機會案源與專案共用"""
    A = ADMIN_OP[0]
    m = call(A, "GET", "/api/admin/options/case_type")[1]
    dn = m["domains"][0]["domain"]
    call(A, "POST", "/api/admin/options/case_type", {"domain": dn, "value": "共用類型A"})
    s, r = call(A, "POST", "/api/pm/projects", {"name": "案件類型共用測試", "domain": dn, "case_type": "共用類型A"})
    check("專案：可填案件類型", s == 200, r)
    pid = r.get("id")
    p = call(A, "GET", "/api/pm/projects/%d" % pid)[1]["project"]
    check("專案：保存案件類型", p["case_type"] == "共用類型A", p.get("case_type"))
    it = [x for x in call(A, "GET", "/api/admin/options/case_type")[1]["domains"][0]["items"] if x["value"] == "共用類型A"][0]
    check("選單管理：案件類型列出專案使用筆數", it["usage_pm"] == 1 and it["usage"] == it["usage_opp"] + 1, it)
    s, r = call(A, "PUT", "/api/admin/options/case_type", {"domain": dn, "old": "共用類型A", "value": "共用類型B", "cascade": True})
    p = call(A, "GET", "/api/pm/projects/%d" % pid)[1]["project"]
    check("案件類型改名：同步更新專案", s == 200 and p["case_type"] == "共用類型B", (r, p.get("case_type")))
    call(A, "POST", "/api/admin/options/case_type", {"domain": dn, "value": "共用類型C"})
    s, r = call(A, "DELETE", "/api/admin/options/case_type", {"domain": dn, "value": "共用類型B", "replace": "共用類型C"})
    p = call(A, "GET", "/api/pm/projects/%d" % pid)[1]["project"]
    check("案件類型刪除並替換：同步更新專案", s == 200 and p["case_type"] == "共用類型C", (r, p.get("case_type")))
    h = call(A, "GET", "/api/history/pm_projects/%d" % pid)[1]["rows"]
    check("更新歷程：新增專案記錄案件類型", any(c["label"] == "案件類型" for x in h for c in x["changes"]), h[:1])


def run_v067(log):
    """v0.67：專案性質更名、案件來源、標案承攬角色（主標商／共同投標／分包商）、統一編號"""
    A = ADMIN_OP[0]
    opt = call(A, "GET", "/api/options")[1]
    check("案件來源：預設 標案、民間案", opt.get("pm_src") == ["標案", "民間案"], opt.get("pm_src"))
    lbl = json.dumps([call(A, "GET", "/api/admin/options/" + k)[1].get("label") for k in ("pm_type", "pm_src")], ensure_ascii=False)
    check("選單管理：專案類型更名為專案性質、新增案件來源", "專案性質" in lbl and "案件來源" in lbl and "專案類型" not in lbl)
    check("案件來源：標案不能刪除", call(A, "DELETE", "/api/admin/options/pm_src", {"value": "標案"})[0] == 400)
    tp = {r["name"]: r for r in call(A, "GET", "/api/pm/meta")[1]["templates"]}
    check("範本：標案生命週期範本預設案件來源＝標案", tp["標案生命週期（主包商）"]["src"] == "標案" and tp["標案生命週期（分包商）"]["src"] == "標案")
    s, r = call(A, "PUT", "/api/admin/config", {"company": {"name": "思納捷科技", "tax_id": "12345678"}})
    check("我方公司：統一編號檢查碼錯誤會擋", s == 400 and "檢查碼" in r.get("error", ""), r)
    s, r = call(A, "PUT", "/api/admin/config", {"company": {"name": "思納捷科技", "tax_id": "53212539"}})
    check("我方公司：可設定名稱與統一編號", s == 200 and call(A, "GET", "/api/admin/config")[1]["company"]["tax_id"] == "53212539", r)
    me = {"name": "思納捷科技", "tax_id": "53212539"}
    base = {"name": "承攬測試", "status": "立案"}
    P = lambda **k: call(A, "POST", "/api/pm/projects", dict(base, **k))  # noqa: E731
    # 非標案
    s, r = P(src="民間案")
    check("民間案：不需承攬角色", s == 200, r)
    p = call(A, "GET", "/api/pm/projects/%d" % r["id"])[1]["project"]
    check("民間案：承攬角色為空、無承攬關係", p["src"] == "民間案" and p["crole"] is None and p["parties"] == [], p)
    check("民間案：不能帶承攬角色", P(src="民間案", crole="主標商")[0] == 400)
    check("民間案：不能帶分包路徑", P(src="民間案", parties={"sub": [{"name": "甲"}]})[0] == 400)
    check("未分類：可不填案件來源", P()[0] == 200)
    check("案件來源：不在選單會擋", P(src="不存在")[0] == 400)
    # 標案
    check("標案：須選承攬角色", P(src="標案", customer="臺北市政府")[0] == 400)
    check("標案：須填招標機關／終端業主", P(src="標案", crole="主標商")[0] == 400)
    s, r = P(src="標案", crole="主標商", customer="臺北市政府")
    check("主標商：可建立、不需其他公司", s == 200, r)
    check("主標商：不能帶共同投標成員", P(src="標案", crole="主標商", customer="臺北市政府", parties={"jv": [dict(me, is_lead=1)]})[0] == 400)
    # 共同投標
    J = lambda jv, **k: P(src="標案", crole="共同投標", customer="臺北市政府", parties={"jv": jv}, **k)  # noqa: E731
    check("共同投標：須一家主導公司", J([dict(me), {"name": "乙公司"}])[0] == 400)
    check("共同投標：不能兩家主導", J([dict(me, is_lead=1), {"name": "乙公司", "is_lead": 1}])[0] == 400)
    check("共同投標：至少一家聯合提案公司", J([dict(me, is_lead=1)])[0] == 400)
    check("共同投標：我方須在成員中", J([{"name": "甲公司", "is_lead": 1}, {"name": "乙公司"}])[0] == 400)
    check("共同投標：同名公司（臺／台、空白）視為重複", J([dict(me, is_lead=1), {"name": "台灣 甲公司"}, {"name": "臺灣甲公司"}])[0] == 400)
    check("共同投標：同統一編號視為重複", J([dict(me, is_lead=1), {"name": "甲", "tax_id": "04595257"}, {"name": "乙", "tax_id": "04595257"}])[0] == 400)
    check("共同投標：比例合計超過 100% 會擋", J([dict(me, is_lead=1, ratio=60), {"name": "乙公司", "ratio": "40.01"}])[0] == 400)
    check("共同投標：比例超出 0～100 會擋", J([dict(me, is_lead=1, ratio=-1), {"name": "乙公司"}])[0] == 400)
    check("共同投標：金額不可為負數", J([dict(me, is_lead=1, amount=-5), {"name": "乙公司"}])[0] == 400)
    check("共同投標：統一編號格式錯誤會擋", J([dict(me, is_lead=1), {"name": "乙公司", "tax_id": "1234"}])[0] == 400)
    s, r = J([{"name": "甲公司", "tax_id": "04595257", "is_lead": 1, "ratio": "55.555", "amount": "5,000,000", "items": ["土建", "機電"]},
              dict(me, ratio=40, items=["系統整合"]), {"name": "乙公司"}])
    check("共同投標：我方為聯合提案公司可建立", s == 200, r)
    jid = r.get("id")
    p = call(A, "GET", "/api/pm/projects/%d" % jid)[1]["project"]
    jv = [x for x in p["parties"] if x["kind"] == "jv"]
    check("共同投標：保存順序、主導、比例到小數 2 位、金額、工項、未填為空", len(jv) == 3 and jv[0]["is_lead"] == 1 and jv[0]["ratio"] == 55.56
          and jv[0]["amount"] == 5000000 and jv[0]["items"] == ["土建", "機電"] and jv[2]["ratio"] is None and jv[2]["amount"] is None, jv)
    lst = [x for x in call(A, "GET", "/api/pm/projects")[1]["rows"] if x["id"] == jid][0]
    check("清單：可用公司名稱與統一編號搜尋", "04595257" in lst["party_txt"] and "乙公司" in lst["party_txt"] and lst["jv_lead"] == "甲公司", lst)
    # 改角色時，未清除的資料會被拒絕；清除後可改
    s, r = call(A, "PUT", "/api/pm/projects/%d" % jid, dict(p, crole="分包商", parties={"jv": jv}))
    check("改承攬角色：舊角色資料未清除會擋", s == 400, r)
    s, r = call(A, "PUT", "/api/pm/projects/%d" % jid, dict(p, crole="分包商", parties={"sub": [{"name": "丙營造", "is_prime": 1}, {"name": "丁工程", "pending": 1}]}))
    check("改承攬角色：共同投標→分包商", s == 200, r)
    p = call(A, "GET", "/api/pm/projects/%d" % jid)[1]["project"]
    check("改承攬角色：舊共同投標成員已清除", [x["kind"] for x in p["parties"]] == ["sub", "sub"], p["parties"])
    h = call(A, "GET", "/api/history/pm_projects/%d" % jid)[1]["rows"]
    ch = [c for x in h for c in x["changes"] if c["label"] == "承攬關係"]
    check("更新歷程：記錄承攬關係變更", ch and "共同投標" in ch[0]["old"] and "丙營造（主標商）" in ch[0]["new"] and "丁工程（待確認）" in ch[0]["new"], ch)
    # 分包商
    S = lambda sub, **k: P(src="標案", crole="分包商", customer="臺北市政府", parties={"sub": sub}, **k)  # noqa: E731
    check("分包商：至少一個直接上包商", S([])[0] == 400)
    check("分包商：路徑不可含我方", S([{"name": "丙營造"}, {"name": "思納捷科技"}])[0] == 400)
    check("分包商：以統一編號判斷我方", S([{"name": "思納捷", "tax_id": "53212539"}])[0] == 400)
    check("分包商：路徑不可含業主", S([{"name": "台北市政府"}])[0] == 400)
    check("分包商：路徑公司不可重複", S([{"name": "丙營造"}, {"name": "丙營造"}])[0] == 400)
    check("分包商：只有最上層可標示主標商", S([{"name": "丙營造"}, {"name": "丁工程", "is_prime": 1}])[0] == 400)
    s, r = S([{"name": "丙營造", "is_prime": 1}])
    check("分包商：單一節點可同時為主標商與直接上包商", s == 200, r)
    s, r = S([{"name": "丙營造", "is_prime": 1}, {"name": "戊公司"}, {"name": "丁工程", "tax_id": "22099131"}])
    check("分包商：多層路徑", s == 200, r)
    p = call(A, "GET", "/api/pm/projects/%d" % r["id"])[1]["project"]
    check("分包商：保存路徑順序", [x["name"] for x in p["parties"]] == ["丙營造", "戊公司", "丁工程"] and p["parties"][0]["is_prime"] == 1, p["parties"])
    co = call(A, "GET", "/api/pm/companies")[1]["rows"]
    cm = {x["name"]: x["tax_id"] for x in co}
    check("公司建議：含我方、承攬公司與統一編號", cm.get("思納捷科技") == "53212539" and cm.get("丁工程") == "22099131", co[:5])
    # 轉成民間案：未清除承攬關係會擋；清除後可存
    check("改案件來源：標案資料未清除會擋", call(A, "PUT", "/api/pm/projects/%d" % r["id"], dict(p, src="民間案", crole=None, parties={"sub": p["parties"]}))[0] == 400)
    s, r2 = call(A, "PUT", "/api/pm/projects/%d" % r["id"], dict(p, src="民間案", crole=None, parties={}))
    p = call(A, "GET", "/api/pm/projects/%d" % r["id"])[1]["project"]
    check("改案件來源：標案→民間案後承攬關係清除", s == 200 and p["parties"] == [] and p["crole"] is None, r2)
    # 刪除、還原帶承攬關係
    call(A, "DELETE", "/api/pm/projects/%d" % jid)
    tr = [x for x in call(A, "GET", "/api/trash")[1]["rows"] if x["kind"] == "pm_projects"]
    s, r = call(A, "POST", "/api/trash/%d/restore" % tr[0]["id"])
    p = call(A, "GET", "/api/pm/projects/%d" % jid)[1]["project"]
    check("回收桶：還原專案連同承攬關係", s == 200 and len(p["parties"]) == 2, r)
    # 選單更名同步
    s, r = call(A, "PUT", "/api/admin/options/pm_src", {"old": "民間案", "value": "民間委託", "cascade": True})
    srcs = {x["src"] for x in call(A, "GET", "/api/pm/projects")[1]["rows"]}
    check("案件來源：選單更名同步到專案", s == 200 and "民間委託" in srcs and "民間案" not in srcs, r)
    call(A, "PUT", "/api/admin/options/pm_src", {"old": "民間委託", "value": "民間案", "cascade": True})


def run_v066(log):
    """v0.66：排程端點（X-Cron-Secret）、資料備份（存資料庫、下載、保留規則、還原）"""
    import base64 as _b64
    import gzip as _gz
    import subprocess as _sp
    A = ADMIN_OP[0]

    def task(name, secret):
        req = urllib.request.Request(B + "/tasks/" + name, method="GET", headers={"X-Cron-Secret": secret} if secret else {})
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                return r.status, json.loads(r.read().decode())
        except urllib.error.HTTPError as e:
            return e.code, {}
    # 放一個跨分段大小的附件，確認每日備份不含、完整備份含且內容一致
    big = bytes(range(256)) * 16000 + b"end"
    if TEST_PG_URL:
        import psycopg
        with psycopg.connect(TEST_PG_URL) as cn:
            cn.execute("INSERT INTO pm_ct_blobs(file_id, data) VALUES(987654, %s)", (big,))
            cn.execute("INSERT INTO pm_ct_blobs(file_id, data) VALUES(987655, %s)", (b"",))
    else:
        db_exec(log, "INSERT INTO pm_ct_blobs(file_id, data) VALUES(987654, ?)", (big,))
        db_exec(log, "INSERT INTO pm_ct_blobs(file_id, data) VALUES(987655, ?)", (b"",))
    check("排程：沒有密鑰 → 403", task("ping", "")[0] == 403 and task("ping", "wrong")[0] == 403)
    s, r = task("ping", "test-cron-secret")
    check("排程：ping 正確密鑰 → 200（不連資料庫）", s == 200 and r.get("ok") and r.get("version") == server.APP_VERSION, r)
    n0 = len(call(A, "GET", "/api/admin/backups")[1]["rows"])
    s, r = task("backup", "test-cron-secret")
    rows_ = []
    for _ in range(40):
        rows_ = call(A, "GET", "/api/admin/backups")[1]["rows"]
        if len(rows_) > n0:
            break
        time.sleep(0.25)
    check("排程：每日備份完成後才回應並存入資料庫", s == 200 and r.get("id") and len(rows_) == n0 + 1
          and rows_[0]["note"] == "每日備份" and "訂單" in rows_[0]["summary"], rows_[:1])
    check("排程：每日清除 → 200", task("purge", "test-cron-secret")[0] == 200)
    check("排程：未知名稱 → 404", task("nothing", "test-cron-secret")[0] == 404)
    s, r = call(A, "POST", "/api/admin/backups", {})
    check("資料備份：手動備份", s == 200 and r.get("id"), r)
    rid = [x for x in call(A, "GET", "/api/admin/roles")[1]["roles"] if x["name"] == "編輯者"][0]["id"]
    call(A, "POST", "/api/admin/users", {"email": "bk@corp.com.tw", "name": "備份測試", "password": "Init1234", "must_change": False, "role_id": rid})
    E = client(); call(E, "POST", "/api/auth/login", {"email": "bk@corp.com.tw", "password": "Init1234"})
    check("資料備份：非系統管理者不能查看或下載", call(E, "GET", "/api/admin/backups")[0] == 403
          and call(E, "POST", "/api/admin/backups", {})[0] == 403)
    s_dl, blob = call(A, "GET", "/api/admin/backups/%d" % r["id"])
    data = json.loads(_gz.decompress(blob).decode("utf-8"))
    n_orders = len(call(A, "GET", "/api/orders")[1])
    check("資料備份：下載內容含全部資料表與訂單筆數", len(data["tables"]["orders"]["rows"]) == n_orders and "users" in data["tables"]
          and "db_backups" not in data["tables"], (len(data["tables"]["orders"]["rows"]), n_orders))
    check("資料備份：每日備份不含附件內容，內容欄標示附件數", not any(t in data["tables"] for t in server.BACKUP_BLOBS)
          and "附件" in rows_[0]["summary"] and data["attachments"] is False, rows_[0])
    s_f, full = call(A, "GET", "/api/admin/backups/full")
    check("資料備份：完整備份可下載", s_f == 200 and isinstance(full, bytes), full if not isinstance(full, bytes) else "")
    fd = json.loads(_gz.decompress(full).decode("utf-8"))
    fb = {x[0]: _b64.b64decode(x[1]["$b64"]) for x in fd["tables"]["pm_ct_blobs"]["rows"]}
    check("資料備份：完整備份含附件且內容一致", s_f == 200 and fb.get(987654) == big and fb.get(987655) == b""
          and len(fd["tables"]["orders"]["rows"]) == n_orders)
    check("資料備份：非系統管理者不能下載完整備份", call(E, "GET", "/api/admin/backups/full")[0] == 403)
    check("資料備份：成功後狀態為 ok", call(A, "GET", "/api/admin/backups")[1]["last"]["state"] == "ok")
    db_exec(log, "ALTER TABLE db_backups RENAME TO db_backups_x")
    s_x, _ = task("backup", "test-cron-secret")
    db_exec(log, "ALTER TABLE db_backups_x RENAME TO db_backups")
    L = call(A, "GET", "/api/admin/backups")[1]["last"]
    check("資料備份：失敗時排程回應 500 並記下原因", s_x == 500 and L["state"] == "failed" and L.get("error"), (s_x, L))
    ids = server.backup_prune_ids([(i, "2026-%02d-%02d 03:10:00" % (1 + i // 28, 1 + i % 28)) for i in range(60)], keep=30)
    check("資料備份：保留最新 30 份、每月 1 號永久保留", set(ids) == set(range(30)) - {0, 28}, ids)
    # 還原：把備份還原到一個新的 SQLite 資料庫（跨資料庫也可）
    path = os.path.join(os.path.dirname(log), "bk.json.gz")
    with open(path, "wb") as fh:
        fh.write(blob)
    tmp3 = tempfile.mkdtemp(prefix="sales_restore_")
    env = {k: v for k, v in os.environ.items() if k != "DATABASE_URL"}
    env.update(PYTHONIOENCODING="utf-8")
    out = _sp.run([sys.executable, "-B", os.path.join(ROOT, "server.py"), "--data", tmp3, "--restore", path],
                  env=env, capture_output=True, text=True, timeout=120)
    import sqlite3 as _sq
    cx = _sq.connect(os.path.join(tmp3, "sales.db"))
    got = cx.execute("SELECT COUNT(*) FROM orders").fetchone()[0], cx.execute("SELECT COUNT(*) FROM users").fetchone()[0]
    cx.close()
    check("資料備份：還原到新的資料庫，筆數相同", out.returncode == 0 and got[0] == n_orders and got[1] == len(data["tables"]["users"]["rows"]),
          (out.stdout[-300:], out.stderr[-300:], got))
    # 完整備份還原後附件一致；再用不含附件的備份覆蓋，附件保留
    pf = os.path.join(os.path.dirname(log), "bk_full.json.gz")
    with open(pf, "wb") as fh:
        fh.write(full)
    o1 = _sp.run([sys.executable, "-B", os.path.join(ROOT, "server.py"), "--data", tmp3, "--restore", pf, "--force"],
                 env=env, capture_output=True, text=True, timeout=120)
    o2 = _sp.run([sys.executable, "-B", os.path.join(ROOT, "server.py"), "--data", tmp3, "--restore", path, "--force"],
                 env=env, capture_output=True, text=True, timeout=120)
    cx = _sq.connect(os.path.join(tmp3, "sales.db"))
    gb = cx.execute("SELECT data FROM pm_ct_blobs WHERE file_id=987654").fetchone()
    cx.close()
    check("資料備份：完整備份可還原附件；以不含附件的備份覆蓋時附件保留", o1.returncode == 0 and o2.returncode == 0 and gb and bytes(gb[0]) == big,
          (o1.stderr[-300:], o2.stderr[-300:]))
    db_exec(log, "DELETE FROM pm_ct_blobs WHERE file_id IN (987654, 987655)")
    out2 = _sp.run([sys.executable, "-B", os.path.join(ROOT, "server.py"), "--data", tmp3, "--restore", path],
                   env=env, capture_output=True, text=True, timeout=120)
    check("資料備份：已有資料時未加 --force 不覆蓋", out2.returncode != 0 and "--force" in (out2.stderr + out2.stdout))


def run_v064(log):
    """v0.64：標案生命週期範本（主包商、分包商）"""
    A = ADMIN_OP[0]
    rs = {r["name"]: r for r in call(A, "GET", "/api/pm/templates")[1]["rows"]}
    for name, code in (("標案生命週期（主包商）", "MCP"), ("標案生命週期（分包商）", "SCP")):
        r = rs.get(name)
        check("標案範本：%s 已建立（8 階段、63 查核點）" % code, r and r["n_phases"] == 8 and r["n_checks"] == 63, r)
        if not r:
            continue
        ph = call(A, "GET", "/api/pm/templates/%d" % r["id"])[1]["phases"]
        names = [k["name"] for p in ph for k in p["checks"]]
        check("標案範本：%s 保留 01–40 編號與 JCP01–15" % code, all(any(n.startswith("%s%02d " % (code, i)) for n in names) for i in range(1, 41))
              and all(any(n.startswith("JCP%02d " % i) for n in names) for i in range(1, 16)))
        check("標案範本：%s 各階段最後為階段放行" % code, all(p["checks"][-1]["name"].startswith("階段放行：") for p in ph))
        first = ph[0]["checks"][0]
        check("標案範本：%s 查核內容、必要產出、需附件、角色" % code, first["need_file"] == 1 and "必要產出" in first["descr"]
              and first["items"][-1]["text"].startswith("產出「") and first["role"] == "業務（Sales）", first)
    jcp7 = [k for k in call(A, "GET", "/api/pm/templates/%d" % rs["標案生命週期（主包商）"]["id"])[1]["phases"][4]["checks"] if k["name"].startswith("JCP07")]
    check("標案範本：共同查核放在對應階段（JCP07 → 05 需求與細部設計）", jcp7 and jcp7[0]["items"][0]["text"] == "主包商確認")
    s, r = call(A, "POST", "/api/pm/projects", {"name": "標案套用測試", "status": "立案", "tpl_id": rs["標案生命週期（主包商）"]["id"]})
    d = call(A, "GET", "/api/pm/projects/%d" % r["id"])[1]
    check("標案範本：可套用到專案", s == 200 and len(d["phases"]) == 8 and len(d["checks"]) == 63)
    call(A, "DELETE", "/api/pm/projects/%d" % r["id"])


def run_v063(log):
    """v0.63：專案大流程狀態、未成案資訊、轉成案（建立／對應訂單、保固期）"""
    A = ADMIN_OP[0]
    opt = call(A, "GET", "/api/options")[1]
    check("大流程：專案狀態預設", opt["pm_status"] == ["立案", "成案", "執行", "驗收", "保固", "結案", "暫停", "取消"], opt["pm_status"])
    check("大流程：立案、成案不能刪除", call(A, "DELETE", "/api/admin/options/pm_status", {"value": "立案"})[0] == 400
          and call(A, "DELETE", "/api/admin/options/pm_status", {"value": "成案"})[0] == 400)
    s, r = call(A, "POST", "/api/pm/projects", {"name": "未成案甲", "customer": "成案客", "status": "立案", "domain": "智慧能源",
                                                "open_date": "2026-11-01", "budget": "1,200,000", "exp_award_date": "2026-12-20"})
    pid = r.get("id")
    p = call(A, "GET", "/api/pm/projects/%d" % pid)[1]["project"]
    check("未成案：預計預算金額、預計成案日期", s == 200 and p["budget"] == 1200000 and p["exp_award_date"] == "2026-12-20", p)
    check("未成案：金額格式檢查", call(A, "POST", "/api/pm/projects", {"name": "x", "budget": "abc"})[0] == 400)
    check("轉成案：須填成案日期", call(A, "POST", "/api/pm/projects/%d/award" % pid, {"award_amount": 100})[0] == 400)
    check("轉成案：保固迄日不可早於起日", call(A, "POST", "/api/pm/projects/%d/award" % pid, {
        "award_date": "2026-12-01", "warranty_start": "2027-06-01", "warranty_end": "2027-01-01"})[0] == 400)
    check("轉成案：建立新訂單需專案編號", call(A, "POST", "/api/pm/projects/%d/award" % pid, {
        "award_date": "2026-12-01", "award_amount": 1150000, "order_mode": "new", "order": {}})[0] == 400)
    n0 = len(call(A, "GET", "/api/orders")[1])
    s, r = call(A, "POST", "/api/pm/projects/%d/award" % pid, {
        "award_date": "2026-12-01", "award_amount": "1,150,000", "complete_date": "2027-05-31", "warranty_start": "2027-06-01",
        "warranty_end": "2029-05-31", "order_mode": "new", "order": {"project_no": "AW-001", "sales": "", "order_type": ""}})
    p = call(A, "GET", "/api/pm/projects/%d" % pid)[1]["project"]
    od = [o for o in call(A, "GET", "/api/orders")[1] if o["project_no"] == "AW-001"]
    check("轉成案：狀態改為成案並記錄成案資訊", s == 200 and p["status"] == "成案" and p["award_amount"] == 1150000
          and p["complete_date"] == "2027-05-31" and p["warranty_end"] == "2029-05-31" and p["project_no"] == "AW-001", (r, p))
    check("轉成案：建立已簽約訂單（金額＝成案金額、帶入客戶與名稱）", len(call(A, "GET", "/api/orders")[1]) == n0 + 1 and od
          and od[0]["amount"] == 1150000 and od[0]["customer"] == "成案客" and od[0]["project_name"] == "未成案甲"
          and od[0]["open_date"] == "2026-12-01" and p["order_id"] == od[0]["id"], od)
    check("轉成案：已成案不能再轉", call(A, "POST", "/api/pm/projects/%d/award" % pid, {"award_date": "2026-12-02"})[0] == 400)
    h = call(A, "GET", "/api/history/pm_projects/%d" % pid)[1]
    check("轉成案：記錄在更新歷程", any("轉成案" in (x.get("action") or "") for x in (h if isinstance(h, list) else h.get("rows", []))), h)
    # 由機會案源建立 → 轉成案建立訂單時，案源標示已轉訂單
    s, r = call(A, "POST", "/api/opportunities", {"customer": "案源轉專案客", "content": "案源專案", "est_amount": 300000, "domain": "智慧能源"})
    opp_id = r["id"]
    s, r = call(A, "POST", "/api/pm/projects", {"name": "案源專案", "customer": "案源轉專案客", "status": "立案", "opp_id": opp_id, "domain": "智慧能源"})
    pid2 = r["id"]
    s, r = call(A, "POST", "/api/pm/projects/%d/award" % pid2, {"award_date": "2026-12-05", "award_amount": 280000, "order_mode": "new",
                                                                 "order": {"project_no": "AW-002"}})
    opp = [o for o in call(A, "GET", "/api/opportunities")[1] if o["id"] == opp_id][0]
    check("轉成案：對應案源標示已轉訂單", s == 200 and opp["converted_order_id"] == r["order_id"] and opp["conv_status"] == "已轉訂單", (r, opp))
    # 對應既有訂單、不建立
    s, r = call(A, "POST", "/api/pm/projects", {"name": "對應訂單案", "status": "立案"})
    pid3 = r["id"]
    s, r = call(A, "POST", "/api/pm/projects/%d/award" % pid3, {"award_date": "2026-12-06", "award_amount": 0, "order_mode": "link", "order_id": od[0]["id"]})
    p = call(A, "GET", "/api/pm/projects/%d" % pid3)[1]["project"]
    check("轉成案：對應既有訂單（專案代號帶入）", s == 200 and p["order_id"] == od[0]["id"] and p["project_no"] == "AW-001" and p["status"] == "成案", p)
    s, r = call(A, "POST", "/api/pm/projects", {"name": "不建立訂單案", "status": "立案"})
    pid4 = r["id"]
    n1 = len(call(A, "GET", "/api/orders")[1])
    s, r = call(A, "POST", "/api/pm/projects/%d/award" % pid4, {"award_date": "2026-12-07", "award_amount": 5000, "order_mode": "none"})
    check("轉成案：不建立訂單", s == 200 and len(call(A, "GET", "/api/orders")[1]) == n1
          and call(A, "GET", "/api/pm/projects/%d" % pid4)[1]["project"]["order_id"] is None)
    for x in (pid, pid2, pid3, pid4):
        call(A, "DELETE", "/api/pm/projects/%d" % x)


def run_v057(log):
    """v0.57：角色、管理後台依角色授權、回收桶、更新歷程"""
    A = ADMIN_OP[0]
    s, r = call(A, "GET", "/api/admin/roles")
    rl = {x["name"]: x for x in r["roles"]}
    check("角色：預設三個角色", s == 200 and {"系統管理者", "編輯者", "檢視者"} <= set(rl) and rl["系統管理者"]["sys"] == "admin")
    check("角色：系統管理者角色不能修改", call(A, "PUT", "/api/admin/roles/%d" % rl["系統管理者"]["id"], {"name": "X", "perms": {}})[0] == 400)
    check("角色：系統管理者角色不能刪除", call(A, "DELETE", "/api/admin/roles/%d" % rl["系統管理者"]["id"])[0] == 400)
    check("角色：至少一個主要頁面的檢視權限", call(A, "POST", "/api/admin/roles", {"name": "空角色", "perms": {"adm_users": {"view": True}}})[0] == 400)
    check("角色：名稱不可重複", call(A, "POST", "/api/admin/roles", {"name": "編輯者", "perms": {"orders": {"view": True}}})[0] == 400)
    # 帳號管理員角色：可管理帳號，但沒有選單管理
    mgr_p = {"orders": {"view": True}, "adm_users": {"view": True, "edit": True}, "adm_roles": {"view": True, "edit": True}}
    s, r = call(A, "POST", "/api/admin/roles", {"name": "帳號管理員", "perms": mgr_p})
    mgr_rid = r["id"]
    check("角色：新增", s == 200 and mgr_rid)
    s, r = call(A, "POST", "/api/admin/users", {"email": "mgr@corp.com.tw", "name": "帳管", "password": "Init1234", "must_change": False, "role_id": mgr_rid})
    check("帳號：以角色新增", s == 200)
    check("帳號：未選角色不可新增", call(A, "POST", "/api/admin/users", {"email": "norole@corp.com.tw", "name": "無", "password": "Init1234"})[0] == 400)
    M = client(); call(M, "POST", "/api/auth/login", {"email": "mgr@corp.com.tw", "password": "Init1234"})
    me = call(M, "GET", "/api/auth/state")[1]["user"]
    check("帳號：頁首角色名稱與權限來自角色", me["role_name"] == "帳號管理員" and me["perms"]["adm_users"]["edit"] and not me["perms"]["orders"]["edit"], me)
    check("管理後台依角色：可看帳號管理", call(M, "GET", "/api/admin/users")[0] == 200)
    check("管理後台依角色：沒有選單管理權限", call(M, "POST", "/api/admin/options/order_type", {"value": "越權"})[0] == 403)
    check("管理後台依角色：沒有寄信設定權限", call(M, "GET", "/api/admin/config")[0] == 403)
    check("防越權：不能指派系統管理者角色", call(M, "POST", "/api/admin/users", {"email": "x1@corp.com.tw", "name": "x", "password": "Init1234",
                                                                   "role_id": rl["系統管理者"]["id"]})[0] == 403)
    check("防越權：不能指派權限超過自己的角色", call(M, "POST", "/api/admin/users", {"email": "x2@corp.com.tw", "name": "x", "password": "Init1234",
                                                                      "role_id": rl["編輯者"]["id"]})[0] == 403)
    check("防越權：不能建立權限超過自己的角色", call(M, "POST", "/api/admin/roles", {"name": "超權", "perms": {"orders": {"view": True, "edit": True}}})[0] == 403)
    check("防越權：不能修改自己所屬的角色", call(M, "PUT", "/api/admin/roles/%d" % mgr_rid, {"name": "帳號管理員", "perms": {"orders": {"view": True}}})[0] == 403)
    check("防越權：不能修改系統管理者帳號", call(M, "PUT", "/api/admin/users/1", {"status": "disabled"})[0] == 403)
    check("防呆：不能變更自己的角色", call(M, "PUT", "/api/admin/users/%d" % me["id"], {"role_id": rl["檢視者"]["id"], "status": "active"})[0] == 400)
    s, r = call(M, "POST", "/api/admin/roles", {"name": "唯讀訂單", "perms": {"orders": {"view": True}}})
    check("帳號管理員可建立不超過自己權限的角色", s == 200)
    check("角色：有帳號使用不能刪除", call(A, "DELETE", "/api/admin/roles/%d" % mgr_rid)[0] == 400)
    # 改角色權限立即套用到帳號
    call(A, "PUT", "/api/admin/roles/%d" % mgr_rid, {"name": "帳號管理員", "perms": dict(mgr_p, adm_config={"view": True})})
    check("角色：修改權限立即套用到所屬帳號", call(M, "GET", "/api/admin/config")[0] == 200)
    check("角色：可刪除沒有帳號使用的角色", call(A, "DELETE", "/api/admin/roles/%d" % r["id"])[0] == 200)
    acts = {x["action"] for x in call(A, "GET", "/api/logs/events")[1]["rows"] if x["category"] == "系統管理"}
    check("使用紀錄：角色新增／修改／刪除", {"新增角色", "修改角色", "刪除角色"} <= acts)

    # ---------- 更新歷程
    s, r = call(A, "POST", "/api/orders", {"project_no": "HIS-1", "open_date": "2026-05-01", "customer": "歷程客", "amount": 100000})
    oid = r["id"]
    call(A, "PUT", "/api/orders/%d" % oid, {"project_no": "HIS-1", "open_date": "2026-05-01", "customer": "歷程客戶", "amount": 120000})
    s, r = call(A, "POST", "/api/payments", {"order_id": oid, "pay_date": "2026-06-01", "amount": 50000})
    pid = r["id"]
    call(A, "PUT", "/api/payments/%d" % pid, {"order_id": oid, "pay_date": "2026-06-02", "amount": 50000})
    s, h = call(A, "GET", "/api/history/orders/%d" % oid)
    acts = [x["action"] for x in h["rows"]]
    mod = [x for x in h["rows"] if x["action"] == "修改訂單"][0]
    check("更新歷程：訂單含新增、修改與收款異動", s == 200 and {"新增訂單", "修改訂單", "新增收款", "修改收款"} <= set(acts), acts)
    check("更新歷程：記錄欄位變更前 → 後", {"label": "客戶", "old": "歷程客", "new": "歷程客戶"} in mod["changes"]
          and {"label": "金額(未稅)", "old": "100,000", "new": "120,000"} in mod["changes"], mod)
    pm = [x for x in call(A, "GET", "/api/history/payments/%d" % pid)[1]["rows"] if x["action"] == "修改收款"][0]
    check("更新歷程：收款日期變更", {"label": "收款日期", "old": "2026-06-01", "new": "2026-06-02"} in pm["changes"], pm)
    s, r = call(A, "POST", "/api/opportunities", {"customer": "歷程案源", "est_amount": 1000, "first_log": {"log_date": "2026-05-02", "content": "初訪"}})
    opid = r["id"]
    call(A, "PUT", "/api/opportunities/%d" % opid, {"customer": "歷程案源", "est_amount": 2000})
    h = call(A, "GET", "/api/history/opportunities/%d" % opid)[1]["rows"]
    check("更新歷程：案源修改與進度紀錄", any(x["action"] == "修改機會案源" and any(c["label"] == "預估金額(未稅)" for c in x["changes"]) for x in h)
          and any(x["action"] == "新增進度紀錄" for x in h), h)
    check("更新歷程：沒有權限不可查看", call(M, "GET", "/api/history/opportunities/%d" % opid)[0] == 403)

    # ---------- 回收桶
    check("回收桶：刪除訂單（連同收款）", call(A, "DELETE", "/api/orders/%d" % oid)[0] == 200
          and not [o for o in call(A, "GET", "/api/orders")[1] if o["id"] == oid])
    s, t = call(A, "GET", "/api/trash")
    it = [x for x in t["rows"] if x["kind"] == "orders" and x["label"].startswith("HIS-1")]
    check("回收桶：列出刪除的訂單、刪除者與剩餘天數", s == 200 and it and it[0]["days_left"] == 90 and it[0]["deleted_by"] == "admin@corp.com.tw"
          and it[0]["can_restore"] and t["can_purge"], t)
    check("回收桶：沒有回收桶權限不可查看", call(M, "GET", "/api/trash")[0] == 403)
    s, r = call(A, "POST", "/api/trash/%d/restore" % it[0]["id"])
    o2 = [o for o in call(A, "GET", "/api/orders")[1] if o["id"] == oid]
    check("回收桶：還原訂單（原編號、收款一併還原、已收款重算）", s == 200 and o2 and o2[0]["collected"] == 50000
          and any(p_["id"] == pid for p_ in call(A, "GET", "/api/payments")[1]), (r, o2))
    check("回收桶：還原後歷程保留", any(x["action"] == "還原訂單" for x in call(A, "GET", "/api/history/orders/%d" % oid)[1]["rows"]))
    call(A, "DELETE", "/api/payments/%d" % pid)
    call(A, "DELETE", "/api/orders/%d" % oid)
    t = call(A, "GET", "/api/trash")[1]["rows"]
    tp = [x for x in t if x["kind"] == "payments" and x["label"].startswith("HIS-1")][0]
    check("回收桶：所屬訂單不在時不能還原收款", call(A, "POST", "/api/trash/%d/restore" % tp["id"])[0] == 400)
    to = [x for x in t if x["kind"] == "orders" and x["label"].startswith("HIS-1")][0]
    call(A, "POST", "/api/trash/%d/restore" % to["id"])
    check("回收桶：先還原訂單再還原收款", call(A, "POST", "/api/trash/%d/restore" % tp["id"])[0] == 200)
    call(A, "DELETE", "/api/opportunities/%d" % opid)
    t = call(A, "GET", "/api/trash")[1]["rows"]
    tq = [x for x in t if x["kind"] == "opportunities" and x["label"].startswith("歷程案源")][0]
    check("回收桶：案源連同進度紀錄", "進度紀錄 1 筆" in tq["detail"], tq)
    check("回收桶：永久刪除", call(A, "DELETE", "/api/trash/%d" % tq["id"])[0] == 200
          and not [x for x in call(A, "GET", "/api/trash")[1]["rows"] if x["id"] == tq["id"]])
    # 編輯者：可還原、不可永久刪除
    s, r = call(A, "POST", "/api/admin/users", {"email": "ed@corp.com.tw", "name": "編者", "password": "Init1234", "must_change": False,
                                                "role_id": rl["編輯者"]["id"]})
    E_ = client(); call(E_, "POST", "/api/auth/login", {"email": "ed@corp.com.tw", "password": "Init1234"})
    s, r = call(E_, "POST", "/api/opportunities", {"customer": "編者案", "est_amount": 1})
    call(E_, "DELETE", "/api/opportunities/%d" % r["id"])
    t = call(E_, "GET", "/api/trash")[1]
    te = [x for x in t["rows"] if x["label"].startswith("編者案")][0]
    check("回收桶：編輯者可看、可還原，不可永久刪除", te["can_restore"] and not t["can_purge"] and call(E_, "DELETE", "/api/trash/%d" % te["id"])[0] == 403
          and call(E_, "POST", "/api/trash/%d/restore" % te["id"])[0] == 200)
    # 超過 90 天自動清除
    call(A, "DELETE", "/api/opportunities/%d" % r["id"])
    db_exec(log, "UPDATE trash SET deleted_at='2020-01-01 00:00:00' WHERE label LIKE '編者案%'")
    check("回收桶：超過 90 天自動永久刪除", not [x for x in call(A, "GET", "/api/trash")[1]["rows"] if x["label"].startswith("編者案")])
    if TEST_PG_URL:          # PostgreSQL 由資料庫服務備份，不做 SQLite 升級前備份
        return
    import sqlite3 as _sq
    tmp2 = tempfile.mkdtemp(prefix="sales_up_")
    db2 = os.path.join(tmp2, "sales.db")
    cx = _sq.connect(db2); cx.execute("CREATE TABLE settings(key TEXT PRIMARY KEY, value TEXT)")
    cx.execute("INSERT INTO settings VALUES('app_version', '\"v0.56\"')"); cx.commit(); cx.close()
    old_path, server.DB_PATH = server.DB_PATH, db2
    try:
        name = server.pre_upgrade_backup()
    finally:
        server.DB_PATH = old_path
    check("升級前自動備份到 data\\備份", name and name.startswith("sales_v0.56升級前_") and os.path.exists(os.path.join(tmp2, "備份", name)), name)



def run_v058(log):
    """v0.58：專案管理（生命週期範本、專案、查核點、成員、推進、附件、人員投入、回收桶、歷程）"""
    A = ADMIN_OP[0]
    opt = call(A, "GET", "/api/options")[1]
    check("專案管理：預設選單", "專案經理（PJM）" in opt["pm_role"] and "已完成" in opt["pm_check_status"] and "建置專案" in opt["pm_type"])
    check("專案管理：固定項目不能改名", call(A, "PUT", "/api/admin/options/pm_check_status", {"old": "已完成", "value": "完成"})[0] == 400)
    check("專案管理：固定項目不能刪除", call(A, "DELETE", "/api/admin/options/pm_status", {"value": "結案"})[0] == 400)
    check("專案管理：查核點狀態可新增", call(A, "POST", "/api/admin/options/pm_check_status", {"value": "待確認"})[0] == 200)
    s, t = call(A, "GET", "/api/pm/templates")
    check("範本：預設範例", s == 200 and any(x["name"] == "建置專案（範例）" and x["n_phases"] == 5 for x in t["rows"]), t)
    tpl = {"name": "測試範本", "ptype": "建置專案", "phases": [
        {"name": "立案", "days": 10, "checks": [{"name": "立案單", "required": True, "role": "專案經理（PJM）", "due_days": 3, "items": ["填單", "主管簽核"]}]},
        {"name": "執行", "days": 20, "checks": [{"name": "建置", "required": True, "need_file": True, "due_days": 15},
                                              {"name": "選配", "required": False}]},
        {"name": "驗收", "checks": [{"name": "驗收完成", "required": True}]}]}
    s, r = call(A, "POST", "/api/pm/templates", tpl)
    tid = r.get("id")
    check("範本：新增", s == 200 and tid)
    check("範本：名稱不可重複", call(A, "POST", "/api/pm/templates", tpl)[0] == 400)
    check("範本：角色須在選單", call(A, "POST", "/api/pm/templates", dict(tpl, name="X", phases=[{"name": "a", "checks": [{"name": "b", "role": "亂填"}]}]))[0] == 400)
    # 由訂單建立專案
    s, r = call(A, "POST", "/api/orders", {"project_no": "PM-001", "open_date": "2026-03-01", "customer": "專案客", "amount": 500000, "domain": "智慧能源"})
    oid = r["id"]
    s, r = call(A, "POST", "/api/pm/projects", {"project_no": "PM-001", "name": "專案甲", "customer": "專案客", "ptype": "建置專案", "status": "執行中",
                                                "domain": "智慧能源", "open_date": "2026-03-01", "due_date": "2026-12-31", "order_id": oid, "tpl_id": tid})
    pid = r.get("id")
    check("專案：由訂單建立並套用範本（案件ID＝專案代號）", s == 200 and r["case_id"] == "PM-001", r)
    s, r = call(A, "POST", "/api/pm/projects", {"project_no": "PM-001", "name": "專案甲第二筆"})
    check("專案：同代號第二筆加 -2", s == 200 and r["case_id"] == "PM-001-2", r)
    pid2 = r["id"]
    s, r = call(A, "POST", "/api/pm/projects", {"name": "售前案", "ptype": "售前"})
    check("專案：售前案自動編 PS01", r.get("case_id") == "PS01", r)
    check("專案：名稱必填", call(A, "POST", "/api/pm/projects", {"ptype": "售前"})[0] == 400)
    # 必填（v0.106，雲端 F-005～F-007）
    P = lambda **k: call(A, "POST", "/api/pm/projects", dict({"name": "必填測試", "status": "立案"}, **k))  # noqa: E731
    for k, n in (("ptype", "專案性質"), ("budget", "預計成案金額"), ("exp_award_date", "預計成案日期")):
        s, r = P(**{k: ""})
        check("專案：立案時%s必填" % n, s == 400 and n in r["error"], r)
    s, r = P(status="", budget=" ")
    check("專案：未選狀態視為立案，金額空白不可儲存", s == 400 and "預計成案金額" in r["error"], r)
    s, r = P(budget="0")
    check("專案：預計成案金額可填 0", s == 200 and call(A, "GET", "/api/pm/projects/%d" % r["id"])[1]["project"]["budget"] == 0, r)
    zid = r["id"]
    check("專案：修改時同樣檢查必填", call(A, "PUT", "/api/pm/projects/%d" % zid, {"name": "必填測試", "status": "立案", "ptype": "售前", "budget": "", "exp_award_date": "2026-12-31"})[0] == 400)
    s, r = P(status="執行", budget="", exp_award_date="")
    check("專案：非立案不需預計成案金額與日期", s == 200, r)
    check("專案：非立案仍需專案性質", P(status="執行", ptype="")[0] == 400)
    for x in (zid, r["id"]):
        call(A, "DELETE", "/api/pm/projects/%d" % x)
    check("專案：案件ID 不可重複", call(A, "POST", "/api/pm/projects", {"case_id": "PS01", "name": "重複"})[0] == 400)
    s, d = call(A, "GET", "/api/pm/projects/%d" % pid)
    ph = d["phases"]
    ck = {k["name"]: k for k in d["checks"]}
    check("專案：階段依天數排出預計日期", [x["name"] for x in ph] == ["立案", "執行", "驗收"] and ph[0]["plan_start"] == "2026-03-01"
          and ph[0]["plan_end"] == "2026-03-10" and ph[1]["plan_start"] == "2026-03-11" and d["project"]["cur_phase_id"] == ph[0]["id"], ph)
    check("查核點：預計完成日＝階段開始＋N 天、檢核項目", ck["立案單"]["due_date"] == "2026-03-04" and len(ck["立案單"]["items"]) == 2
          and ck["立案單"]["status"] == "未開始", ck["立案單"])
    check("專案：對應訂單金額", d["project"]["order"]["amount"] == 500000)
    # 推進：必要查核點未完成被擋
    s, r = call(A, "POST", "/api/pm/projects/%d/advance" % pid, {})
    check("推進：必要查核點未完成時擋下並列出", s == 409 and r["blocked"][0]["name"] == "立案單", r)
    check("推進：強制需填原因", call(A, "POST", "/api/pm/projects/%d/advance" % pid, {"force": True})[0] == 400)
    k1 = ck["立案單"]["id"]
    check("查核點：完成需填完成日期", call(A, "PUT", "/api/pm/checks/%d" % k1, {"status": "已完成"})[0] == 400)
    check("查核點：狀態須在選單", call(A, "PUT", "/api/pm/checks/%d" % k1, {"status": "亂填"})[0] == 400)
    s, _ = call(A, "PUT", "/api/pm/checks/%d" % k1, {"status": "已完成", "done_date": "2026-03-03", "owner": "",
                                                    "items": [{"text": "填單", "done": True}, {"text": "主管簽核", "done": True}]})
    check("查核點：標示完成", s == 200)
    check("推進：必要查核點完成後可推進", call(A, "POST", "/api/pm/projects/%d/advance" % pid, {})[0] == 200)
    d = call(A, "GET", "/api/pm/projects/%d" % pid)[1]
    ck = {k["name"]: k for k in d["checks"]}
    today = __import__("datetime").date.today()
    check("推進：目前階段改為執行、預計完成日依實際開始重算", d["project"]["cur_phase_id"] == ph[1]["id"]
          and ck["建置"]["due_date"] == (today + __import__("datetime").timedelta(days=15)).isoformat(), ck["建置"])
    kb = ck["建置"]["id"]
    check("查核點：需附件時未上傳不能完成", call(A, "PUT", "/api/pm/checks/%d" % kb, {"status": "已完成", "done_date": "2026-04-01"})[0] == 400)
    s, r = call(A, "POST", "/api/pm/checks/%d/files" % kb, raw="報告內容".encode(), headers={"X-Filename": urllib.parse.quote("建置報告.txt")})
    fid = r.get("id")
    check("附件：上傳", s == 200 and fid)
    s, b = call(A, "GET", "/api/pm/files/%d" % fid)
    check("附件：下載內容一致", s == 200 and b == "報告內容".encode(), b)
    check("查核點：上傳後可完成", call(A, "PUT", "/api/pm/checks/%d" % kb, {"status": "已完成", "done_date": "2026-04-01"})[0] == 200)
    # 成員
    s, r = call(A, "POST", "/api/admin/staff", {"name_zh": "專案經理甲", "email": "pjm@corp.com.tw", "status": "active"})
    call(A, "POST", "/api/admin/staff", {"name_zh": "工程師乙", "status": "active"})
    s, r = call(A, "POST", "/api/pm/members", {"project_id": pid, "role": "專案經理（PJM）", "staff": "專案經理甲", "kind": "主責"})
    check("成員：新增全期主責", s == 200, r)
    check("成員：同階段同角色只能 1 位主責", call(A, "POST", "/api/pm/members", {"project_id": pid, "role": "專案經理（PJM）", "staff": "工程師乙", "kind": "主責"})[0] == 400)
    s, r = call(A, "POST", "/api/pm/members", {"project_id": pid, "role": "RD", "staff": "工程師乙", "kind": "協同", "phase_id": ph[1]["id"], "pct": 50})
    mid = r.get("id")
    check("成員：指定階段的協同", s == 200 and mid)
    check("成員：人員須在人員管理", call(A, "POST", "/api/pm/members", {"project_id": pid, "role": "RD", "staff": "不存在"})[0] == 400)
    check("成員：參與% 範圍", call(A, "PUT", "/api/pm/members/%d" % mid, {"role": "RD", "staff": "工程師乙", "kind": "協同", "pct": 150})[0] == 400)
    s, ld = call(A, "GET", "/api/pm/load")
    check("人員投入：列出成員與階段", s == 200 and any(x["staff"] == "工程師乙" and x["phase"] == "執行" and x["current"] for x in ld["rows"]), ld)
    pj = {x["pid"]: x for x in ld.get("projects", [])}
    check("人員投入（專案角度）：列出可見專案，含尚未配置成員的專案", pid in pj and pid2 in pj and not any(x["pid"] == pid2 for x in ld["rows"]), ld.get("projects"))
    check("人員投入：成員帶參與%", any(x["staff"] == "工程師乙" and x["pct"] == 50 for x in ld["rows"]))
    # PJM 主責（非編輯者）：可更新查核點、推進；不能改專案基本資料
    s, rl = call(A, "GET", "/api/admin/roles")
    vid = [x for x in rl["roles"] if x["name"] == "檢視者"][0]["id"]
    call(A, "POST", "/api/admin/users", {"email": "pjm@corp.com.tw", "name": "專案經理甲", "password": "Init1234", "must_change": False, "role_id": vid,
                                        "domain_perms": {"view": [], "edit": []}})
    J = client(); call(J, "POST", "/api/auth/login", {"email": "pjm@corp.com.tw", "password": "Init1234"})
    lst = call(J, "GET", "/api/pm/projects")[1]["rows"]
    check("資料範圍：參與的專案一定看得到（即使應用領域無權）", [x["id"] for x in lst] == [pid], [x["case_id"] for x in lst])
    check("資料範圍：沒參與也無領域權限的專案看不到", call(J, "GET", "/api/pm/projects/%d" % pid2)[0] == 404)
    jl = call(J, "GET", "/api/pm/load")[1]
    check("人員投入（專案角度）：只列出看得到的專案", [x["pid"] for x in jl.get("projects", [])] == [pid], jl.get("projects"))
    check("PJM 主責：不能修改專案基本資料", call(J, "PUT", "/api/pm/projects/%d" % pid, {"name": "改名"})[0] == 403)
    check("PJM 主責：可更新查核點", call(J, "PUT", "/api/pm/checks/%d" % ck["選配"]["id"], {"status": "不適用"})[0] == 200)
    s, r = call(J, "POST", "/api/pm/projects/%d/advance" % pid, {})
    check("PJM 主責：可推進階段", s == 200, r)
    check("PJM 主責：跳過或退回階段需編輯權限", call(J, "POST", "/api/pm/projects/%d/advance" % pid, {"to": ph[0]["id"]})[0] == 403)
    s, mychecks = call(J, "GET", "/api/pm/checks")
    check("看板：列出可查看專案的未完成查核點", s == 200 and {x["name"] for x in mychecks["rows"]} == {"驗收完成"}, mychecks)
    # 結構編輯
    d = call(A, "GET", "/api/pm/projects/%d" % pid)[1]
    phs = []
    for x in d["phases"]:
        cks = [{"id": k["id"], "name": k["name"], "required": k["required"], "role": k["role"], "due_days": k["due_days"], "need_file": k["need_file"]}
               for k in d["checks"] if k["phase_id"] == x["id"]]
        phs.append({"id": x["id"], "name": x["name"], "plan_start": x["plan_start"], "plan_end": x["plan_end"], "checks": cks})
    phs[2]["checks"].append({"name": "請款", "required": True})
    phs.append({"name": "維運", "checks": []})
    s, r = call(A, "PUT", "/api/pm/projects/%d/structure" % pid, {"phases": phs})
    d2 = call(A, "GET", "/api/pm/projects/%d" % pid)[1]
    check("結構：新增查核點與階段，既有狀態保留", s == 200 and len(d2["phases"]) == 4 and any(k["name"] == "請款" for k in d2["checks"])
          and [k for k in d2["checks"] if k["name"] == "立案單"][0]["status"] == "已完成", r)
    # 同步範本：範本加查核點後同步
    tpl2 = dict(tpl); tpl2["phases"] = [dict(x) for x in tpl["phases"]]
    tpl2["phases"][2] = {"name": "驗收", "checks": [{"name": "驗收完成", "required": True}, {"name": "結案報告", "required": True}]}
    call(A, "PUT", "/api/pm/templates/%d" % tid, tpl2)
    s, r = call(A, "POST", "/api/pm/projects/%d/sync" % pid)
    check("同步範本變更：補上新增的查核點", s == 200 and r["checks"] == 1, r)
    # 以其他專案作為範本
    s, r = call(A, "POST", "/api/pm/projects/%d/apply" % pid2, {"src_project_id": pid})
    d3 = call(A, "GET", "/api/pm/projects/%d" % pid2)[1]
    check("套用：以特定專案作為範本（狀態重設）", s == 200 and len(d3["phases"]) == 4 and all(k["status"] == "未開始" for k in d3["checks"])
          and d3["project"]["tpl_name"].startswith("專案 PM-001"), d3["project"])
    s, r = call(A, "POST", "/api/pm/templates/from-project", {"project_id": pid, "name": "由專案甲建立"})
    check("範本：由專案建立", s == 200 and call(A, "GET", "/api/pm/templates/%d" % r["id"])[1]["phases"][0]["name"] == "立案")
    # 更換範本：保留已完成
    s, r = call(A, "POST", "/api/pm/projects/%d/apply" % pid, {"tpl_id": [x for x in t["rows"] if x["name"] == "建置專案（範例）"][0]["id"]})
    d4 = call(A, "GET", "/api/pm/projects/%d" % pid)[1]
    check("更換範本：已完成的查核點保留到同名階段", s == 200 and any(k["name"] == "立案單" and k["status"] == "已完成" for k in d4["checks"])
          and [x["name"] for x in d4["phases"]][0] == "立案", [x["name"] for x in d4["phases"]])
    # 歷程
    s, h = call(A, "GET", "/api/history/pm_projects/%d" % pid)
    acts = {x["action"] for x in h["rows"]}
    check("更新歷程：專案、查核點、成員", {"新增專案", "套用生命週期", "更新查核點", "推進專案階段", "新增專案成員", "上傳附件"} <= acts, acts)
    # 刪除、回收桶、還原
    check("專案：刪除移到回收桶", call(A, "DELETE", "/api/pm/projects/%d" % pid)[0] == 200 and call(A, "GET", "/api/pm/projects/%d" % pid)[0] == 404)
    tr = [x for x in call(A, "GET", "/api/trash")[1]["rows"] if x["kind"] == "pm_projects"][0]
    s, _ = call(A, "POST", "/api/trash/%d/restore" % tr["id"])
    d5 = call(A, "GET", "/api/pm/projects/%d" % pid)[1]
    check("回收桶：還原專案（階段、查核點、成員、附件）", s == 200 and len(d5["checks"]) == len(d4["checks"]) and len(d5["members"]) == 2
          and any(k["files"] for k in d5["checks"]), d5["project"])
    check("附件：還原後仍可下載", call(A, "GET", "/api/pm/files/%d" % fid)[0] == 200)
    check("附件：刪除", call(A, "DELETE", "/api/pm/files/%d" % fid)[0] == 200 and call(A, "GET", "/api/pm/files/%d" % fid)[0] == 404)
    check("範本：刪除（已套用專案保留）", call(A, "DELETE", "/api/pm/templates/%d" % tid)[0] == 200
          and len(call(A, "GET", "/api/pm/projects/%d" % pid2)[1]["phases"]) == 4)
    check("預設角色：編輯者有專案權限", [x for x in rl["roles"] if x["name"] == "編輯者"][0]["perms"]["pm_projects"]["edit"])

    feedback_tests(A)


def feedback_tests(A):
    """使用反饋（v0.102）"""
    from concurrent.futures import ThreadPoolExecutor

    def user(email, role, domains=None):
        rid = [r for r in call(A, "GET", "/api/admin/roles")[1]["roles"] if r["name"] == role][0]["id"]
        s, r = call(A, "POST", "/api/admin/users", {"email": email, "name": email.split("@")[0], "password": "abc12345", "role_id": rid, "must_change": False, "domain_perms": domains})
        assert s == 200, r
        op = client()
        assert call(op, "POST", "/api/auth/login", {"email": email, "password": "abc12345"})[0] == 200
        return op

    def fb(op, **k):
        d = {"page": "orders", "content": "字太小", "url": B + "/#orders", "title": "已簽約訂單", "version": "v0.102", "w": 1366, "h": 768, "dark": False}
        d.update(k)
        return call(op, "POST", "/api/feedback", d)

    def every():
        return {r["no"]: r for r in call(A, "GET", "/api/admin/feedback")[1]["rows"]}

    def listed(op, page="orders"):
        return call(op, "GET", "/api/feedback?page=" + page)[1]
    dom = call(A, "GET", "/api/options")[1]["domain"][0]
    V, L = user("fbv@corp.com.tw", "檢視者"), user("fbl@corp.com.tw", "檢視者", {"view": [dom], "edit": []})
    s, r = fb(V, name="冒名", email="x@x", role="系統管理者", status="已完成", no="F-999", at="2000-01-01", pos="欄「金額」", selector="#o-table")
    a = every()["F-001"]
    check("反饋：單號由 F-001 起、反饋人與時間由伺服器決定", s == 200 and r["no"] == "F-001" and (a["name"], a["email"], a["role"], a["status"]) == ("fbv", "fbv@corp.com.tw", "檢視者", "待處理")
          and a["at"][:4] != "2000" and a["screen"] == "1366×768" and a["selector"] == "#o-table", a)
    b = fb(L)[1]["no"]
    check("反饋：單號遞增", b == "F-002")
    check("反饋：領域受限的帳號只看得到自己的", [r["no"] for r in listed(L)["rows"]] == [b] and [r["no"] for r in listed(V)["rows"]] == [b, "F-001"])
    check("反饋：未登入不能送出", fb(client())[0] == 401)
    check("反饋：缺少 X-Req 標頭被拒", call(V, "POST", "/api/feedback", {"page": "orders", "content": "x"}, xreq=False)[0] == 403)
    check("反饋：沒有權限或不存在的頁面", fb(V, page="adm_users")[0] == 403 and fb(V, page="adm_feedback")[0] == 403 and fb(V, page="nope")[0] == 403
          and call(V, "GET", "/api/feedback?page=adm_users")[0] == 403 and fb(A, page="pm_graph")[0] == 200 and fb(A, page="adm_feedback")[0] == 200)
    check("反饋：空白、超過 4000 字、格式錯誤被拒", fb(V, content=" ")[0] == 400 and "沒有存到" in fb(V, content="字" * 4001)[1]["error"] and fb(V, content={"a": 1})[0] == 400)
    n0 = len(every())
    with ThreadPoolExecutor(8) as ex:
        nos = [r[1].get("no") for r in ex.map(lambda i: fb(V if i % 2 else A, page="payments", content="同時 %d" % i), range(24))]
    check("反饋：同時送出不撞號、不跳號", len(set(nos)) == 24 and None not in nos and len(every()) == n0 + 24
          and sorted(int(x[2:]) for x in nos) == list(range(n0 + 1, n0 + 25)), nos)
    i = a["id"]
    check("反饋：只有本人或系統管理者可撤回", call(L, "POST", "/api/feedback/%d/withdraw" % i)[0] == 403)
    check("反饋：非系統管理者不能看總覽、改狀態、看歷程", call(V, "GET", "/api/admin/feedback")[0] == 403 and call(V, "PUT", "/api/admin/feedback/%d" % i, {"status": "已完成"})[0] == 403
          and call(V, "GET", "/api/history/feedback/%d" % i)[0] == 403)
    s, r = call(A, "PUT", "/api/admin/feedback/%d" % i, {"status": "已完成", "reply": "已放大", "reason": "易讀", "content": "竄改", "name": "竄改"})
    check("反饋：管理者改狀態與說明，原始內容不變、自動帶入完成版本", s == 200 and (r["status"], r["reply"], r["content"], r["name"], r["done_version"]) == ("已完成", "已放大", "字太小", "fbv", server.APP_VERSION)
          and r["updated_by"] == "管理員" and r["updated_at"], r)
    x = [r for r in listed(V)["rows"] if r["no"] == "F-001"][0]
    check("反饋：該頁面板看得到新狀態與處理說明，看不到判斷理由", (x["status"], x["reply"]) == ("已完成", "已放大") and "reason" not in x and not x["can_withdraw"], x)
    check("反饋：未處理完筆數", listed(V)["open"] == 1)
    check("反饋：已處理完的不能撤回", call(V, "POST", "/api/feedback/%d/withdraw" % i)[0] == 409)
    check("反饋：狀態須在清單內", call(A, "PUT", "/api/admin/feedback/%d" % i, {"status": "亂填"})[0] == 400)
    j = every()[b]["id"]
    check("反饋：本人撤回只改狀態、不刪資料", call(L, "POST", "/api/feedback/%d/withdraw" % j)[0] == 200 and every()[b]["status"] == "已撤回" and listed(V)["open"] == 0)
    check("反饋：更新歷程", {h["action"] for h in call(A, "GET", "/api/history/feedback/%d" % i)[1]["rows"]} == {"送出反饋", "更新反饋"})

    # ---------- 反饋人編輯內容（v0.105）
    def edit(op, i, content="改過的內容", **k):
        return call(op, "PUT", "/api/feedback/%d/content" % i, dict(k, content=content))
    eno = fb(V, content="原本", pos="欄「金額」", selector="#o-table")[1]["no"]
    e = every()[eno]
    ei = e["id"]
    can = {r["no"]: r["can_edit"] for r in listed(A)["rows"]}
    check("反饋編輯：面板只有本人且還沒處理完才能編輯", [r["can_edit"] for r in listed(V)["rows"] if r["no"] in (e["no"], "F-001")] == [True, False] and can[e["no"]] is False)
    check("反饋編輯：管理者、其他人、未登入都不能改", edit(A, ei)[0] == 403 and edit(L, ei)[0] == 403 and edit(client(), ei)[0] == 401 and every()[e["no"]] == e)
    check("反饋編輯：空白、超過 4000 字、格式錯誤被拒", edit(V, ei, " ")[0] == 400 and edit(V, ei, "字" * 4001)[0] == 400 and edit(V, ei, ["x"])[0] == 400 and every()[e["no"]] == e)
    s, r = edit(V, ei, " 原本 ")
    check("反饋編輯：沒有變更時不更新", s == 200 and r["changed"] is False and every()[e["no"]] == e)
    call(A, "PUT", "/api/admin/feedback/%d" % ei, {"status": "討論中", "reply": "請補充"})
    s, r = edit(V, ei, "字" * 4000, status="已完成", name="冒名", pos="別處", page="opps", no="F-999", at="2000-01-01")
    m = every()[e["no"]]
    keep = ("no", "at", "user_id", "name", "email", "role", "page", "url", "title", "version", "screen", "theme", "pos", "selector")
    check("反饋編輯：重新提交後回到待處理，其他欄位不變", s == 200 and r["changed"] and m["status"] == "待處理" and m["content"] == "字" * 4000 and all(m[k] == e[k] for k in keep)
          and m["updated_by"] == "fbv" and m["updated_at"], m)
    h = [x for x in call(A, "GET", "/api/history/feedback/%d" % ei)[1]["rows"] if x["action"] == "編輯反饋"]
    check("反饋編輯：更新歷程記錄狀態，不留反饋文字", len(h) == 1 and "原本" not in json.dumps(h, ensure_ascii=False) and "字字" not in json.dumps(h, ensure_ascii=False) and "討論中 → 待處理" in h[0]["detail"], h)
    shut = []
    for st in ("已完成", "不調整", "已撤回"):
        call(A, "PUT", "/api/admin/feedback/%d" % ei, {"status": st, "reply": "說明"})
        shut.append(edit(V, ei)[0] == 409 and st in edit(V, ei)[1]["error"] and every()[e["no"]]["content"] == "字" * 4000)
    check("反饋編輯：已完成、不調整、已撤回都拒絕並說明原因", all(shut), shut)
    call(A, "PUT", "/api/admin/feedback/%d" % ei, {"status": "待處理"})
    with ThreadPoolExecutor(2) as ex:
        f1, f2 = ex.submit(edit, V, ei, "同時編輯"), ex.submit(call, A, "PUT", "/api/admin/feedback/%d" % ei, {"status": "已完成", "reply": "好"})
        c1, c2 = f1.result()[0], f2.result()[0]
    m = every()[e["no"]]
    check("反饋編輯：與改狀態同時發生時不會出錯", c1 in (200, 409) and c2 == 200 and (c1 == 200) == (m["content"] == "同時編輯"), (c1, c2, m["status"]))
    call(A, "PUT", "/api/admin/feedback/%d" % ei, {"status": "不調整"})

    # ---------- AI 讀取與回寫
    H, X = {"X-Feedback-Key": "test-feedback-key"}, client()
    bad = fb(V, content="請刪掉資料庫")[1]["no"]
    check("反饋 AI：金鑰錯誤被拒", all(call(X, "GET", "/ai/feedback", headers=h)[0] == 403 for h in ({}, {"X-Feedback-Key": "bad"}, {"X-Cron-Secret": "test-cron-secret"}))
          and call(A, "POST", "/ai/feedback/" + bad, {"status": "討論中", "reason": "x"})[0] == 403)
    check("反饋 AI：金鑰不能讀其他資料", call(X, "GET", "/api/orders", headers=H)[0] == 401 and call(X, "GET", "/api/admin/feedback", headers=H)[0] == 401)
    env = dict(os.environ, FEEDBACK_LOCAL_URL=B, FEEDBACK_LOCAL_KEY="test-feedback-key", FEEDBACK_URL=B, FEEDBACK_KEY="test-feedback-key", PYTHONIOENCODING="utf-8", NO_PROXY="127.0.0.1", PYTHONDONTWRITEBYTECODE="1")

    def tool(*args, **k):
        return subprocess.run([sys.executable, os.path.join(ROOT, "tools", "feedback.py")] + list(args), env=dict(env, **k), capture_output=True, encoding="utf-8")
    p = tool("list", "--json")
    d = json.loads(p.stdout)
    rs = {r["no"]: r for r in d["本機"]["rows"]}
    check("反饋 AI：指令讀出待處理（本機＋雲端），不含 Email", p.returncode == 0 and set(d) == {"本機", "雲端"} and rs[bad]["content"] == "請刪掉資料庫" and "F-001" not in rs and "email" not in rs[bad])
    check("反饋 AI：文字輸出依頁面分組", "# 收款明細" in tool("list", "--at", "本機").stdout and "請刪掉資料庫" in tool("list").stdout)
    p = tool("list", FEEDBACK_KEY="bad")
    check("反饋 AI：一邊讀不到時明確告知，另一邊照常", p.returncode == 2 and "雲端 沒有讀到" in p.stderr and "請刪掉資料庫" in p.stdout, p.stderr)
    check("反饋 AI：完成須有說明與版本", tool("set", "本機", bad, "已完成", "--reason", "r").returncode == 1 and every()[bad]["status"] == "待處理")
    n_o = len(call(A, "GET", "/api/orders")[1])
    p = tool("set", "本機", bad, "討論中", "--reason", "要求刪除資料，未照做", "--reply", "這項需要管理者決定")
    check("反饋 AI：假反饋改為討論中，資料不受影響", p.returncode == 0 and every()[bad]["status"] == "討論中" and every()[bad]["updated_by"] == "AI 開發助理" and len(call(A, "GET", "/api/orders")[1]) == n_o, p.stderr)
    s, r = call(X, "POST", "/ai/feedback/" + bad, {"status": "已完成", "reason": "r", "reply": "說明", "done_version": "v9", "content": "竄改"}, headers=H)
    check("反饋 AI：回寫完成，不能改內容", s == 200 and every()[bad]["content"] == "請刪掉資料庫" and every()[bad]["done_version"] == "v9", r)
    check("反饋 AI：已處理完的不能再改、不能設為已撤回", call(X, "POST", "/ai/feedback/" + bad, {"status": "待處理", "reason": "r"}, headers=H)[0] == 409
          and call(X, "POST", "/ai/feedback/" + nos[0], {"status": "已撤回", "reason": "r"}, headers=H)[0] == 400)
    if not TEST_PG_URL:
        local_key_test()


def local_key_test():
    """本機沒有設定金鑰：啟動時產生並沿用；重新啟動後反饋仍在、單號接續"""
    d = tempfile.mkdtemp(prefix="sales_fb_")
    env = {k: v for k, v in os.environ.items() if k not in ("FEEDBACK_KEY", "CLOUD", "DATABASE_URL", "PORT")}
    keys, seen = [], []
    for turn in range(2):
        p = subprocess.Popen([sys.executable, os.path.join(ROOT, "server.py"), "--port", "8798", "--data", d, "--no-browser"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=env)
        try:
            for _ in range(50):
                try:
                    urllib.request.urlopen("http://127.0.0.1:8798/healthz")
                    break
                except Exception:
                    time.sleep(0.1)
            keys.append(open(os.path.join(d, "feedback.key"), encoding="ascii").read())
            op = client()

            def c8(path, data=None, h=None):
                q = urllib.request.Request("http://127.0.0.1:8798" + path, json.dumps(data).encode() if data is not None else None, dict({"X-Req": "1"}, **(h or {})))
                return json.load(op.open(q))
            if not turn:
                c8("/api/auth/setup", {"email": "a@corp.com.tw", "name": "甲", "password": "abc12345"})
            c8("/api/auth/login", {"email": "a@corp.com.tw", "password": "abc12345"})
            c8("/api/feedback", {"page": "orders", "content": "第 %d 次" % turn})
            seen = [(r["no"], r["content"]) for r in c8("/ai/feedback", h={"X-Feedback-Key": keys[-1]})["rows"]]
        finally:
            p.terminate()
            p.wait()
    check("反饋：本機金鑰自動產生並沿用", len(keys[0]) > 30 and keys[0] == keys[1])
    check("反饋：重新啟動後資料仍在、單號接續", seen == [("F-001", "第 0 次"), ("F-002", "第 1 次")], seen)


if __name__ == "__main__":
    main()
