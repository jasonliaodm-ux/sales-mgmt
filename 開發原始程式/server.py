# -*- coding: utf-8 -*-
"""
業績管理系統 - 伺服器
本機：只使用 Python 內建模組（http.server + sqlite3 + smtplib），不需另外安裝套件。
雲端：設定環境變數 DATABASE_URL 改用 PostgreSQL（需 psycopg，見 requirements.txt 與 雲端部署說明.md）。
啟動：python server.py          （預設 http://127.0.0.1:8765，只有本機可連）
      python server.py --lan    （開放同網段其他電腦連線）
其他參數：--port 8765（連接埠）、--data <資料夾>（資料庫位置）、--no-browser（不自動開啟瀏覽器）
"""
import decimal
import collections
import csv
import datetime
import gzip
import base64
import hashlib
import hmac
import io
import json
import os
import re
import secrets
import shutil
import smtplib
import sqlite3
import ssl
import sys
import tempfile
import threading
import time
import unicodedata
import zlib
import webbrowser
import zipfile
import xml.etree.ElementTree as ET
from contextlib import contextmanager
from email.message import EmailMessage
from email.utils import formataddr
from http.cookies import SimpleCookie
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from urllib.parse import urlparse, parse_qs, quote, unquote
import mimetypes

# 系統版號（唯一來源：登入頁與各頁面標題列都從這裡讀取）。v0.x＝測試階段，正式上線後改為 v1.0
APP_VERSION = "v0.107"
APP_STAGE = "測試版"

BASE = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(BASE, "data", "sales.db")
STATIC = os.path.join(BASE, "static")
PORT = 8765
SESSION_HOURS = 12
IDLE_DEFAULT = 30                 # 閒置自動登出（分鐘）預設值；0＝不自動登出（v0.84）
IDLE_GRACE = 90                   # 伺服器端判斷閒置的寬限秒數（前端提醒 5 秒＋網路延遲）
CODE_MINUTES = 30
MAX_FAIL = 5
LOCK_MINUTES = 15

DEFAULT_OPTIONS = {
    "order_type": ["純硬體採購", "標案", "專案", "計畫", "POC建置案", "持續性收入"],
    "domain": ["智慧校園", "智慧能源", "智慧園區", "智慧樓宇與機電", "科專與平台應用", "硬體設備"],
    "stage": ["10% 洽談中", "30% 需求討論", "50% 報價", "80% 議價", "90% 合約", "100% 報價單/合約簽回"],
    "lead_unit": ["遠傳", "思納捷"],
    "affiliate": [],
    "sales": [],
    "case_status": ["新案源", "持續追蹤", "等待客戶回覆", "暫緩"],
    "pm_role": ["業務（Sales）", "售前（Pre-sales）", "產品經理（PDM）", "專案經理（PJM）", "專案執行", "RD PM", "RD", "維運（PE）", "專案助理"],
    "pm_type": ["建置專案", "維運專案", "售前", "產品開發", "內部/行政"],
    "pm_src": ["標案", "民間案"],
    "pm_sys_type": [],                       # v0.91：系統類型，由使用者在選單管理自行定義
    "pm_tender_method": ["公開招標", "選擇性招標", "限制性招標", "公開取得報價單或企劃書", "其他"],      # v0.94
    "pm_award_method": ["最低標", "最有利標", "準用最有利標", "取最有利標精神", "其他"],
    "pm_status": ["立案", "成案", "執行", "驗收", "保固", "結案", "暫停", "取消"],
    "pm_check_status": ["未開始", "進行中", "已完成", "不適用"],
    "pm_org_role": ["業主機關", "上包", "我方", "平行包", "下包", "監造／顧問", "其他"],
    "pm_rel": ["隸屬", "承攬／合約", "平行協作", "指揮督導", "窗口對接"],
    "pm_ct_status": ["草擬中", "甲方審查中", "乙方審查中", "甲方用印中", "乙方用印中", "甲方已用印乙方用印中", "乙方已用印甲方用印中",
                     "雙方已用印（完成）", "已終止／取消"],
    "pm_ct_type": ["採購", "NDA", "合作協議書", "財物採購契約", "專業服務委託", "委託服務", "其他"],
    "pm_ct_src": ["我方送出", "對方回覆", "法務意見", "用印掃描檔", "其他"],
    "site_location": ["臺北市", "新北市", "基隆市", "桃園市", "新竹市", "新竹縣", "苗栗縣", "臺中市", "彰化縣", "南投縣", "雲林縣",
                      "嘉義市", "嘉義縣", "臺南市", "高雄市", "屏東縣", "宜蘭縣", "花蓮縣", "臺東縣", "澎湖縣", "金門縣", "連江縣"],
}
CASE_STATUS_DEFAULT = "新案源"      # 首次建立時的預設值；之後由管理後台「選單管理 → 案件狀態」設定
SALES_ROLES = ["業務", "售前業務"]

REQ = threading.local()      # 每個請求的使用者工作階段、IP、瀏覽器（供操作紀錄使用）
ACTIVE_MINUTES = 5           # 超過 5 分鐘沒有活動（心跳），視為已離開

# 頁面與可設定的功能
PAGES = {
    "dashboard": ["view", "export"],
    "revenue": ["view", "export"],
    "orders": ["view", "create", "edit", "delete", "export"],
    "payments": ["view", "create", "edit", "delete", "export"],
    "opps": ["view", "create", "edit", "delete", "export"],
    "settings": ["view", "edit"],
    "logs": ["view", "export"],
    "convert": ["view", "edit"],          # 資料轉換：view＝使用轉換匯入、edit＝建立／修改轉換範本
    # 專案管理（v0.58）
    "pm_dash": ["view"],                       # 專案總覽
    "pm_projects": ["view", "create", "edit", "delete", "export"],
    "pm_gantt": ["view", "export"],            # 專案期程、甘特圖（v0.73 甘特圖頁共用此權限）
    "pm_load": ["view", "export"],             # 人員投入分析
    "pm_templates": ["view", "edit"],          # 生命週期範本
    "pm_contracts": ["view", "create", "edit", "delete", "export"],   # 合約（v0.89）
    "trash": ["view", "edit"],            # 回收桶：view＝查看（還原需該資料頁的「刪除」權限）、edit＝永久刪除
    # 管理後台各頁（依角色逐項授權）
    "adm_users": ["view", "edit"],
    "adm_roles": ["view", "edit"],
    "adm_staff": ["view", "edit"],
    "adm_options": ["view", "edit"],
    "adm_prob": ["view", "edit"],
    "adm_config": ["view", "edit"],
}
ADMIN_PAGES = ("adm_users", "adm_roles", "adm_staff", "adm_options", "adm_prob", "adm_config")
# /api/admin/<資源> → 所屬管理頁面（GET 需「檢視」、其他需「編輯」）
ADMIN_RES = {"users": "adm_users", "roles": "adm_roles", "staff": "adm_staff", "options": "adm_options",
             "domain-years": "adm_options", "milestones": "adm_options", "prob-levels": "adm_prob", "config": "adm_config"}
ROLE_ADMIN, ROLE_EDITOR, ROLE_VIEWER = "系統管理者", "編輯者", "檢視者"
TRASH_DAYS = 90                         # 回收桶保留天數，到期自動永久刪除

PAGE_NAMES = {"dashboard": "簽約達成率", "revenue": "營收達成率", "orders": "已簽約訂單", "payments": "收款明細",
              "opps": "機會案源", "settings": "目標與設定", "logs": "使用紀錄", "convert": "資料轉換", "admin": "管理後台",
              "pm_dash": "專案總覽", "pm_projects": "專案", "pm_gantt": "專案期程／甘特圖", "pm_load": "人員投入", "pm_templates": "生命週期範本",
              "pm_contracts": "合約", "trash": "回收桶", "adm_users": "帳號管理", "adm_roles": "角色管理", "adm_staff": "人員管理",
              "adm_options": "選單管理", "adm_prob": "成案機率等級", "adm_config": "系統設定"}
ACT_NAMES = {"view": "檢視", "create": "新增", "edit": "編輯", "delete": "刪除", "export": "匯出"}

ORDER_FIELDS = ["order_type", "domain", "sub_domain", "open_date", "project_no", "customer", "project_name",
                "amount", "collect_rate", "collected", "sales", "note"]
EDIT_FIELDS = ["order_type", "domain", "sub_domain", "open_date", "project_no", "customer", "project_name", "amount", "sales", "note"]
OPP_FIELDS = ["order_type", "domain", "sub_domain", "owner", "customer", "content", "est_amount", "est_amount_tax",
              "expected_month", "probability", "stage", "status", "status_note", "lead_unit", "affiliate", "affiliate_name", "note", "case_status", "site_location", "case_type", "conv_status"]
PAY_FIELDS = ["order_id", "pay_date", "amount", "invoice_no", "note"]
EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}$")


class ApiError(Exception):
    def __init__(self, msg, code=400, commit=False):
        super().__init__(msg)
        self.code = code
        self.commit = commit      # True：回傳錯誤但仍保留已寫入的紀錄（如登入失敗次數）


# ================================================================ DB
# 資料庫：預設 SQLite（本機）；設定環境變數 DATABASE_URL 時改用 PostgreSQL（雲端，例：Neon）。
# 程式其他部分一律寫 SQLite 語法，PostgreSQL 由下方轉接層自動轉換（參數 ?、INSERT OR IGNORE/REPLACE、
# 自動編號、PRAGMA table_info、建表型別）。PostgreSQL 需要 psycopg（requirements.txt），本機 SQLite 不需要。
DATABASE_URL = os.environ.get("DATABASE_URL", "").strip()
PG = bool(DATABASE_URL)
CLOUD = os.environ.get("CLOUD", "") == "1"          # 雲端主機（Render）：停用網頁初始設定、以環境變數建立第一位管理者、信任代理伺服器標頭
_pg_pool, _pg_lock = [], threading.Lock()
_pg_born = {}          # 連線建立時間：超過 PG_RECYCLE 秒換新連線（雲端資料庫暫停後舊連線會失效）
PG_RECYCLE = 280
_pg_meta = {}          # 表名 → {"cols": [...], "pk": [...]}


class PGRow(tuple):
    """與 sqlite3.Row 相同用法：r[0]、r["欄名"]、dict(r)、r.keys()"""
    __slots__ = ()
    _names = ()

    def __getitem__(self, k):
        if isinstance(k, str):
            return tuple.__getitem__(self, self._names.index(k))
        return tuple.__getitem__(self, k)

    def keys(self):
        return list(self._names)


def _pg_row_factory(cursor):
    names = tuple(d.name for d in (cursor.description or ()))
    cls = type("R", (PGRow,), {"__slots__": (), "_names": names})
    return lambda values: cls(values)


def _pg_split(script):
    """以分號切開 SQL（略過引號內的分號）"""
    out, buf, q = [], [], None
    for ch in script:
        if q:
            if ch == q:
                q = None
        elif ch in ("'", '"'):
            q = ch
        elif ch == ";":
            s = "".join(buf).strip()
            if s:
                out.append(s)
            buf = []
            continue
        buf.append(ch)
    s = "".join(buf).strip()
    if s:
        out.append(s)
    return out


def _pg_params(sql):
    """? → %s；字面 % → %%（引號內的 ? 不轉）"""
    out, q = [], None
    for ch in sql:
        if q:
            if ch == q:
                q = None
            out.append("%%" if ch == "%" else ch)
            continue
        if ch in ("'", '"'):
            q = ch
            out.append(ch)
        elif ch == "?":
            out.append("%s")
        elif ch == "%":
            out.append("%%")
        else:
            out.append(ch)
    return "".join(out)


def _pg_ddl(sql):
    s = re.sub(r"\bINTEGER\s+PRIMARY\s+KEY\s+AUTOINCREMENT\b", "BIGSERIAL PRIMARY KEY", sql, flags=re.I)
    s = re.sub(r"\bid\s+INTEGER\s+PRIMARY\s+KEY\b", "id BIGSERIAL PRIMARY KEY", s, flags=re.I)
    s = re.sub(r"\bREAL\b", "DOUBLE PRECISION", s, flags=re.I)
    s = re.sub(r"\bBLOB\b", "BYTEA", s, flags=re.I)
    return s


class PGCursor:
    def __init__(self, cur=None, rows=None, lastrowid=None):
        self._cur, self._rows, self.lastrowid = cur, rows, lastrowid
        self.rowcount = cur.rowcount if cur is not None else (len(rows) if rows is not None else 0)

    def fetchone(self):
        if self._rows is not None:
            return self._rows.pop(0) if self._rows else None
        return self._cur.fetchone() if self._cur is not None and self._cur.description else None

    def fetchall(self):
        if self._rows is not None:
            r, self._rows = self._rows, []
            return r
        return self._cur.fetchall() if self._cur is not None and self._cur.description else []

    def __iter__(self):
        return iter(self.fetchall())


class PGConn:
    """把 SQLite 寫法的 SQL 轉成 PostgreSQL 後執行；介面與 sqlite3.Connection 相同的部分：execute、executescript、commit、rollback"""

    def __init__(self, raw):
        self.raw = raw

    # ---------- 資料表結構（快取）
    def meta(self, table):
        t = table.lower()
        if t not in _pg_meta:
            cur = self.raw.cursor()
            cur.execute("SELECT column_name FROM information_schema.columns WHERE table_schema=current_schema() AND table_name=%s ORDER BY ordinal_position", (t,))
            cols = [r[0] for r in cur.fetchall()]
            cur.execute("""SELECT a.attname FROM pg_index i JOIN pg_attribute a ON a.attrelid=i.indrelid AND a.attnum=ANY(i.indkey)
                           WHERE i.indrelid=to_regclass(%s) AND i.indisprimary ORDER BY array_position(i.indkey, a.attnum)""", (t,))
            pk = [r[0] for r in cur.fetchall()]
            if not cols:
                return {"cols": [], "pk": []}
            _pg_meta[t] = {"cols": cols, "pk": pk}
        return _pg_meta[t]

    def execute(self, sql, params=()):
        s = sql.strip()
        up = s[:40].upper()
        if up.startswith("PRAGMA"):
            m = re.match(r"PRAGMA\s+table_info\((\w+)\)", s, re.I)
            if not m:
                return PGCursor(rows=[])
            cols = self.meta(m.group(1))["cols"]
            cls = type("R", (PGRow,), {"__slots__": (), "_names": ("cid", "name")})
            return PGCursor(rows=[cls((i, n)) for i, n in enumerate(cols)])
        if up.startswith(("CREATE", "ALTER", "DROP")):
            _pg_meta.clear()
            cur = self.raw.cursor()
            cur.execute(_pg_params(_pg_ddl(s)), tuple(params) or None)
            return PGCursor(cur)
        tail, table, explicit_id = "", None, False
        m = re.match(r"INSERT\s+(OR\s+(IGNORE|REPLACE)\s+)?INTO\s+(\w+)\s*(\(([^)]*)\))?", s, re.I)
        if m:
            table = m.group(3)
            md = self.meta(table)
            cols = [x.strip() for x in m.group(5).split(",")] if m.group(4) else md["cols"]
            explicit_id = "id" in [x.lower() for x in cols] and "id" in md["cols"]
            kind = (m.group(2) or "").upper()
            s = re.sub(r"^INSERT\s+OR\s+(IGNORE|REPLACE)\s+INTO", "INSERT INTO", s, flags=re.I)
            if kind == "IGNORE":
                tail = " ON CONFLICT DO NOTHING"
            elif kind == "REPLACE":
                pk = md["pk"]
                upd = [x for x in cols if x not in pk]
                tail = " ON CONFLICT (%s) DO %s" % (",".join(pk), "UPDATE SET " + ",".join("%s=EXCLUDED.%s" % (x, x) for x in upd) if upd else "NOTHING")
            if "id" in md["cols"] and not re.search(r"\bRETURNING\b", s, re.I):
                tail += " RETURNING id"
        cur = self.raw.cursor()
        cur.execute(_pg_params(s + tail), tuple(params) if params else None)
        lastrowid = None
        if table and tail.endswith("RETURNING id"):
            r = cur.fetchone()
            lastrowid = r[0] if r else None
            if explicit_id:          # 指定編號寫入（如回收桶還原）後，自動編號接續最大值
                self.raw.cursor().execute("SELECT setval(pg_get_serial_sequence(%s,'id'), GREATEST((SELECT MAX(id) FROM " + table + "), 1))", (table,))
            pc = PGCursor(cur)
            pc._rows, pc.lastrowid = [], lastrowid
            return pc
        return PGCursor(cur)

    def executescript(self, script):
        for st in _pg_split(script):
            self.execute(st)

    def create_function(self, *a, **k):
        raise RuntimeError("PostgreSQL 不支援自訂函式")

    def commit(self):
        self.raw.commit()

    def rollback(self):
        self.raw.rollback()


def _pg_new():
    import psycopg
    from psycopg.adapt import Dumper, Loader

    class _Lit(Dumper):          # 數字、布林以字面值傳入，由 PostgreSQL 依欄位型別轉換（與 SQLite 寬鬆型別相近）
        oid = 0

        def dump(self, obj):
            return str(int(obj) if isinstance(obj, bool) else obj).encode()

        def quote(self, obj):
            return b"'" + self.dump(obj) + b"'"

    class _Num(Loader):          # NUMERIC（SUM 的結果）→ int／float
        def load(self, data):
            s = bytes(data).decode()
            f = float(s)
            return int(f) if f.is_integer() and "e" not in s.lower() and abs(f) < 2 ** 53 else f

    raw = psycopg.connect(DATABASE_URL, cursor_factory=psycopg.ClientCursor, row_factory=_pg_row_factory, connect_timeout=15)
    for t in (int, float, bool):
        raw.adapters.register_dumper(t, _Lit)
    raw.adapters.register_loader("numeric", _Num)
    raw.execute("SET TIME ZONE 'Asia/Taipei'")
    raw.commit()
    _pg_born[id(raw)] = time.time()
    return raw


def _pg_reaper():
    """背景：關閉閒置超過 60 秒的連線，讓雲端資料庫（Neon）可以自動暫停、不耗用運算額度"""
    while True:
        time.sleep(30)
        with _pg_lock:
            keep, old = [], []
            for raw, t in _pg_pool:
                (old if time.time() - t > 60 else keep).append((raw, t))
            _pg_pool[:] = keep
        for raw, _ in old:
            try:
                raw.close()
            except Exception:
                pass


def _pg_get():
    if not getattr(_pg_get, "started", False):
        _pg_get.started = True
        threading.Thread(target=_pg_reaper, daemon=True).start()
    with _pg_lock:
        while _pg_pool:
            raw, t = _pg_pool.pop()
            if raw.closed or time.time() - _pg_born.get(id(raw), 0) > PG_RECYCLE:
                try:
                    raw.close()
                except Exception:
                    pass
                continue
            if time.time() - t > 60:            # 閒置較久的連線先確認仍可用（雲端資料庫會關閉閒置連線）
                try:
                    raw.execute("SELECT 1")
                    raw.rollback()
                except Exception:
                    try:
                        raw.close()
                    except Exception:
                        pass
                    continue
            return raw
    return _pg_new()


def _pg_put(raw):
    try:
        if raw.closed or raw.info.transaction_status != 0:
            raw.close()
            return
    except Exception:
        return
    with _pg_lock:
        if len(_pg_pool) < 5:
            _pg_pool.append((raw, time.time()))
            return
    raw.close()


@contextmanager
def tx():
    if PG:
        raw = _pg_get()
        conn = PGConn(raw)
        try:
            yield conn
            conn.commit()
        except ApiError as e:
            conn.commit() if e.commit else conn.rollback()
            raise
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
            raise
        finally:
            _pg_put(raw)
        return
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    try:
        yield conn
        conn.commit()
    except ApiError as e:
        conn.commit() if e.commit else conn.rollback()
        raise
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def now():
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def rows(cur):
    return [dict(r) for r in cur.fetchall()]


def pre_upgrade_backup():
    """版號與資料庫記錄的版號不同時（升級），先以 SQLite backup API 備份到 data/備份，再進行結構變更"""
    if PG:          # PostgreSQL（雲端）：由資料庫服務的時間點還原與分支備份負責
        return None
    if not os.path.exists(DB_PATH) or os.path.getsize(DB_PATH) == 0:
        return None
    src = sqlite3.connect(DB_PATH, timeout=10)
    try:
        try:
            r = src.execute("SELECT value FROM settings WHERE key='app_version'").fetchone()
        except sqlite3.Error:
            return None                                   # 尚未建立資料表的新資料庫
        old = json.loads(r[0]) if r else "v0.56 以前"
        if old == APP_VERSION:
            return None
        folder = os.path.join(os.path.dirname(DB_PATH), "備份")
        os.makedirs(folder, exist_ok=True)
        name = "sales_%s升級前_%s.db" % (re.sub(r"[^\w.]+", "", str(old)) or "舊版", datetime.datetime.now().strftime("%Y%m%d_%H%M%S"))
        dst = sqlite3.connect(os.path.join(folder, name))
        with dst:
            src.backup(dst)
        dst.close()
        print("升級前已備份資料庫：data\\備份\\%s" % name)
        return name
    finally:
        src.close()


def init_db():
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    pre_upgrade_backup()
    with tx() as c:
        c.executescript("""
        CREATE TABLE IF NOT EXISTS orders(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            order_type TEXT, domain TEXT, open_date TEXT, project_no TEXT,
            customer TEXT, project_name TEXT, amount REAL DEFAULT 0,
            collect_rate REAL, collected REAL DEFAULT 0, sales TEXT, note TEXT,
            source_opp_id INTEGER, created_at TEXT, updated_at TEXT);
        CREATE TABLE IF NOT EXISTS opportunities(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            order_type TEXT, domain TEXT, owner TEXT, customer TEXT, content TEXT,
            est_amount REAL DEFAULT 0, est_amount_tax REAL, expected_month TEXT,
            probability REAL, stage TEXT, status_note TEXT, lead_unit TEXT, note TEXT,
            converted_order_id INTEGER, created_at TEXT, updated_at TEXT);
        CREATE TABLE IF NOT EXISTS targets(
            year INTEGER, month INTEGER, sign_target REAL DEFAULT 0, revenue_target REAL DEFAULT 0,
            PRIMARY KEY(year, month));
        CREATE TABLE IF NOT EXISTS domain_targets(
            year INTEGER, domain TEXT, sub_domain TEXT NOT NULL DEFAULT '', month INTEGER,
            sign_target REAL DEFAULT 0, revenue_target REAL DEFAULT 0,
            PRIMARY KEY(year, domain, sub_domain, month));
        CREATE TABLE IF NOT EXISTS domain_year_items(
            year INTEGER, domain TEXT, sub TEXT NOT NULL DEFAULT '', sort INTEGER DEFAULT 0, PRIMARY KEY(year, domain, sub));
        CREATE TABLE IF NOT EXISTS domain_year_meta(year INTEGER PRIMARY KEY, created_at TEXT, created_from TEXT);
        CREATE TABLE IF NOT EXISTS prob_levels(pct INTEGER PRIMARY KEY, name TEXT NOT NULL, meaning TEXT, mode TEXT NOT NULL DEFAULT 'weighted');
        CREATE TABLE IF NOT EXISTS domain_year_map(
            year INTEGER, from_domain TEXT, from_sub TEXT NOT NULL DEFAULT '', to_domain TEXT, to_sub TEXT NOT NULL DEFAULT '',
            PRIMARY KEY(year, from_domain, from_sub));
        CREATE TABLE IF NOT EXISTS case_types(
            domain TEXT, value TEXT, sort INTEGER, PRIMARY KEY(domain, value));
        CREATE TABLE IF NOT EXISTS domain_subs(
            domain TEXT, value TEXT, sort INTEGER, PRIMARY KEY(domain, value));
        CREATE TABLE IF NOT EXISTS options(
            category TEXT, value TEXT, sort INTEGER, PRIMARY KEY(category, value));
        CREATE TABLE IF NOT EXISTS payments(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            order_id INTEGER NOT NULL REFERENCES orders(id) ON DELETE CASCADE,
            pay_date TEXT NOT NULL, amount REAL NOT NULL DEFAULT 0,
            invoice_no TEXT, note TEXT, created_at TEXT, updated_at TEXT);
        CREATE INDEX IF NOT EXISTS ix_pay_order ON payments(order_id);
        CREATE TABLE IF NOT EXISTS users(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            email TEXT UNIQUE NOT NULL, name TEXT, dept TEXT, pw_hash TEXT NOT NULL,
            role TEXT NOT NULL DEFAULT 'user',
            status TEXT NOT NULL DEFAULT 'unverified',
            perms TEXT NOT NULL DEFAULT '{}',
            created_at TEXT, verified_at TEXT, approved_at TEXT, approved_by TEXT,
            last_login TEXT, failed INTEGER DEFAULT 0, locked_until TEXT);
        CREATE TABLE IF NOT EXISTS codes(
            email TEXT, purpose TEXT, code_hash TEXT, expires TEXT, sent_at TEXT, tries INTEGER DEFAULT 0,
            PRIMARY KEY(email, purpose));
        CREATE TABLE IF NOT EXISTS sessions(
            token TEXT PRIMARY KEY, user_id INTEGER, expires TEXT);
        CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT);
        CREATE TABLE IF NOT EXISTS audit(
            id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT, user_email TEXT,
            action TEXT, target TEXT, detail TEXT);
        CREATE TABLE IF NOT EXISTS staff(
            id INTEGER PRIMARY KEY AUTOINCREMENT, name_zh TEXT NOT NULL UNIQUE, name_en TEXT, dept TEXT,
            roles TEXT DEFAULT '[]', email TEXT, phone TEXT, status TEXT DEFAULT 'active', note TEXT,
            title TEXT, manager TEXT, mobile TEXT,
            created_at TEXT, updated_at TEXT);
        CREATE TABLE IF NOT EXISTS session_log(
            id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER, email TEXT,
            login_at TEXT, last_seen TEXT, logout_at TEXT, logout_type TEXT,
            ip TEXT, ua TEXT, actions INTEGER DEFAULT 0);
        CREATE INDEX IF NOT EXISTS ix_slog_login ON session_log(login_at);
        CREATE INDEX IF NOT EXISTS ix_audit_at ON audit(at);
        """)
        acols = [r["name"] for r in c.execute("PRAGMA table_info(audit)")]
        for col, typ in (("session_id", "INTEGER"), ("ip", "TEXT"), ("category", "TEXT")):
            if col not in acols:
                c.execute("ALTER TABLE audit ADD COLUMN %s %s" % (col, typ))
        for r in c.execute("SELECT id, action FROM audit WHERE category IS NULL").fetchall():
            c.execute("UPDATE audit SET category=? WHERE id=?", (category(r["action"]), r["id"]))
        if "log_id" not in [r["name"] for r in c.execute("PRAGMA table_info(sessions)")]:
            c.execute("ALTER TABLE sessions ADD COLUMN log_id INTEGER")
        if "last_act" not in [r["name"] for r in c.execute("PRAGMA table_info(sessions)")]:
            c.execute("ALTER TABLE sessions ADD COLUMN last_act TEXT")      # v0.84：最後一次使用者操作時間
        # 舊版資料庫補欄位
        cols = [r["name"] for r in c.execute("PRAGMA table_info(opportunities)")]
        if "affiliate" not in cols:
            c.execute("ALTER TABLE opportunities ADD COLUMN affiliate INTEGER DEFAULT 0")
        if "affiliate_name" not in cols:
            c.execute("ALTER TABLE opportunities ADD COLUMN affiliate_name TEXT")
        if "case_status" not in cols:
            c.execute("ALTER TABLE opportunities ADD COLUMN case_status TEXT")
        for col in ("site_location", "case_type"):
            if col not in cols:
                c.execute("ALTER TABLE opportunities ADD COLUMN %s TEXT" % col)
        if "conv_status" not in cols:        # 轉訂單：「已轉訂單」＝已是已簽約訂單，不計入已簽約／預計簽約／洽談中
            c.execute("ALTER TABLE opportunities ADD COLUMN conv_status TEXT")
            c.execute("UPDATE opportunities SET conv_status='已轉訂單' WHERE converted_order_id IS NOT NULL")
        if "sort" not in [r["name"] for r in c.execute("PRAGMA table_info(domain_year_items)")]:
            c.execute("ALTER TABLE domain_year_items ADD COLUMN sort INTEGER DEFAULT 0")
            # 既有年度設定沿用選單管理的順序
            c.execute("""UPDATE domain_year_items SET sort = COALESCE(CASE WHEN sub='' THEN
                (SELECT sort FROM options o WHERE o.category='domain' AND o.value=domain_year_items.domain) ELSE
                (SELECT sort FROM domain_subs s WHERE s.domain=domain_year_items.domain AND s.value=domain_year_items.sub) END, 0)""")
        c.execute("INSERT OR IGNORE INTO domain_year_meta(year, created_at, created_from) SELECT DISTINCT year, ?, '' FROM domain_year_items", (now(),))
        if not c.execute("SELECT 1 FROM prob_levels").fetchone():
            # 成案機率等級：由既有「洽談進度」選項（例：80% 議價）建立；預設全部以加權方式納入預計成案（與舊版相同）
            vals = [r[0] for r in c.execute("SELECT value FROM options WHERE category='stage' ORDER BY sort")] or DEFAULT_OPTIONS["stage"]
            for v in vals:
                m = re.match(r"^\s*(\d{1,3})\s*%\s*(.*)$", v or "")
                if m and 0 <= int(m.group(1)) <= 100:
                    c.execute("INSERT OR IGNORE INTO prob_levels VALUES(?,?,?,?)", (int(m.group(1)), m.group(2).strip() or "%s%%" % m.group(1), "", "weighted"))
        # v0.25：成案機率 100% 的等級改為「已成案標註」（只在案源標註、不計入簽約統計，實際成案另建已簽約訂單）；只在升級時執行一次
        if get_setting(c, "lv_done_init") is None:
            c.execute("UPDATE prob_levels SET mode='done' WHERE pct=100")
            set_setting(c, "lv_done_init", 1)
        if "reset_requested_at" not in [r["name"] for r in c.execute("PRAGMA table_info(users)")]:
            c.execute("ALTER TABLE users ADD COLUMN reset_requested_at TEXT")
        if "domain_perms" not in [r["name"] for r in c.execute("PRAGMA table_info(users)")]:
            c.execute("ALTER TABLE users ADD COLUMN domain_perms TEXT")
        c.execute("""CREATE TABLE IF NOT EXISTS conv_templates(
            id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT, kind TEXT, cfg TEXT, src_headers TEXT,
            created_by TEXT, updated_by TEXT, created_at TEXT, updated_at TEXT)""")
        c.execute("""CREATE TABLE IF NOT EXISTS opp_logs(
            id INTEGER PRIMARY KEY AUTOINCREMENT, opp_id INTEGER, log_date TEXT, content TEXT, next_action TEXT,
            author TEXT, author_email TEXT, created_at TEXT, updated_at TEXT)""")
        c.execute("CREATE INDEX IF NOT EXISTS ix_opp_logs_opp ON opp_logs(opp_id)")
        if "status" not in [r["name"] for r in c.execute("PRAGMA table_info(opportunities)")]:
            c.execute("ALTER TABLE opportunities ADD COLUMN status TEXT DEFAULT '進行中'")
        # 應用領域第2階
        for t in ("orders", "opportunities"):
            if "sub_domain" not in [r["name"] for r in c.execute("PRAGMA table_info(%s)" % t)]:
                c.execute("ALTER TABLE %s ADD COLUMN sub_domain TEXT" % t)
        if "sub_domain" not in [r["name"] for r in c.execute("PRAGMA table_info(domain_targets)")]:
            c.execute("ALTER TABLE domain_targets RENAME TO domain_targets_old")
            c.execute("""CREATE TABLE domain_targets(year INTEGER, domain TEXT, sub_domain TEXT NOT NULL DEFAULT '', month INTEGER,
                         sign_target REAL DEFAULT 0, revenue_target REAL DEFAULT 0, PRIMARY KEY(year, domain, sub_domain, month))""")
            c.execute("""INSERT INTO domain_targets(year, domain, sub_domain, month, sign_target, revenue_target)
                         SELECT year, domain, '', month, sign_target, revenue_target FROM domain_targets_old""")
            c.execute("DROP TABLE domain_targets_old")
        ucols = [r["name"] for r in c.execute("PRAGMA table_info(users)")]
        if "expires_at" not in ucols:
            c.execute("ALTER TABLE users ADD COLUMN expires_at TEXT")
        if "prefs" not in ucols:
            c.execute("ALTER TABLE users ADD COLUMN prefs TEXT DEFAULT '{}'")
        if "must_change_pw" not in ucols:
            c.execute("ALTER TABLE users ADD COLUMN must_change_pw INTEGER DEFAULT 0")
        if "created_by" not in ucols:
            c.execute("ALTER TABLE users ADD COLUMN created_by TEXT")
        # v0.57：角色（帳號一律透過角色取得權限）
        c.execute("""CREATE TABLE IF NOT EXISTS roles(
            id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT UNIQUE NOT NULL, sys TEXT, perms TEXT NOT NULL DEFAULT '{}',
            note TEXT, sort INTEGER DEFAULT 0, created_at TEXT, updated_at TEXT)""")
        if "role_id" not in ucols:
            c.execute("ALTER TABLE users ADD COLUMN role_id INTEGER")
        if get_setting(c, "roles_init") is None:
            roles_init(c)
        role_sync(c)
        # v0.57：回收桶、更新歷程
        c.execute("""CREATE TABLE IF NOT EXISTS trash(
            id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT, rid INTEGER, label TEXT, detail TEXT, data TEXT,
            domain TEXT, sub_domain TEXT, ydate TEXT, deleted_by TEXT, deleted_at TEXT)""")
        acols2 = [r["name"] for r in c.execute("PRAGMA table_info(audit)")]
        for col, typ in (("rec_kind", "TEXT"), ("rec_id", "INTEGER"), ("rec_parent", "INTEGER"), ("changes", "TEXT")):
            if col not in acols2:
                c.execute("ALTER TABLE audit ADD COLUMN %s %s" % (col, typ))
        c.execute("CREATE INDEX IF NOT EXISTS ix_audit_rec ON audit(rec_kind, rec_id)")
        c.execute("CREATE INDEX IF NOT EXISTS ix_audit_par ON audit(rec_kind, rec_parent)")
        trash_purge(c)
        pm_tables(c)
        fb_tables(c)
        for cat, vals in DEFAULT_OPTIONS.items():
            if not c.execute("SELECT 1 FROM options WHERE category=?", (cat,)).fetchone():
                for i, v in enumerate(vals):
                    c.execute("INSERT INTO options VALUES(?,?,?)", (cat, v, i))
        scols = [r["name"] for r in c.execute("PRAGMA table_info(staff)")]
        for col in ("title", "manager", "mobile"):
            if col not in scols:
                c.execute("ALTER TABLE staff ADD COLUMN %s TEXT" % col)
        # 舊版「業務／負責人」選單轉為人員資料
        if not c.execute("SELECT 1 FROM staff").fetchone():
            for r in c.execute("SELECT value FROM options WHERE category='sales' ORDER BY sort").fetchall():
                c.execute("INSERT OR IGNORE INTO staff(name_zh,roles,status,created_at,updated_at) VALUES(?,?,'active',?,?)",
                          (r["value"], json.dumps(["業務"], ensure_ascii=False), now(), now()))
        # 舊資料：訂單上已有收款金額但沒有收款明細者，建立期初收款
        for r in c.execute("""SELECT id, open_date, collected FROM orders o WHERE collected > 0
                              AND NOT EXISTS (SELECT 1 FROM payments p WHERE p.order_id = o.id)""").fetchall():
            c.execute("INSERT INTO payments(order_id,pay_date,amount,note,created_at,updated_at) VALUES(?,?,?,?,?,?)",
                      (r["id"], r["open_date"], r["collected"], "期初收款（系統轉入，日期為立案日期，請修正）", now(), now()))
        end_sessions(c, "逾時", expired_only=True)
        set_setting(c, "app_version", APP_VERSION)


def case_status_default(c):
    """案件狀態預設值：管理後台設定的值；若該值已不在選單中則為空白。"""
    v = get_setting(c, "case_status_default", CASE_STATUS_DEFAULT)
    vals = [r[0] for r in c.execute("SELECT value FROM options WHERE category='case_status'")]
    return v if v in vals else ""


def case_type_tree(c):
    """案件類型（依第1階應用領域）：{應用領域: [案件類型,...]}"""
    out = {}
    for r in c.execute("SELECT domain, value FROM case_types ORDER BY domain, sort"):
        out.setdefault(r["domain"], []).append(r["value"])
    return out


def case_types_save(c, dn, lst):
    c.execute("DELETE FROM case_types WHERE domain=?", (dn,))
    for i, x in enumerate(lst):
        c.execute("INSERT INTO case_types VALUES(?,?,?)", (dn, x, i))


def case_types_move(c, old, new):
    """應用領域改名／併入其他領域：案件類型清單合併到新領域"""
    t = case_type_tree(c)
    if old == new or old not in t:
        return
    merged = t.get(new, []) + [x for x in t[old] if x not in t.get(new, [])]
    c.execute("DELETE FROM case_types WHERE domain=?", (old,))
    case_types_save(c, new, merged)


def site_norm(v):
    """案場位置：「台」統一為「臺」（台北市→臺北市）"""
    return v.replace("台", "臺") if v else v


def get_setting(c, key, default=None):
    r = c.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return json.loads(r["value"]) if r else default


def set_setting(c, key, value):
    c.execute("INSERT OR REPLACE INTO settings VALUES(?,?)", (key, json.dumps(value, ensure_ascii=False)))


ACCOUNT_ACTS = {"登入", "登出", "登入失敗", "變更密碼", "重設密碼", "申請重設密碼", "申請帳號", "完成 Email 驗證", "初始設定", "閒置自動登出"}
ADMIN_ACTS = {"新增人員", "修改人員", "刪除人員", "設定帳號", "授權開通", "刪除帳號", "重設他人密碼", "取消密碼重設申請", "解除鎖定", "修改寄信設定", "修改允許申請網域", "修改閒置自動登出",
              "新增帳號", "新增選單項目", "修改選單項目", "新增重要時程設定", "修改重要時程設定", "啟用重要時程設定", "停用重要時程設定", "調整重要時程排序", "刪除選單項目", "調整選單順序", "重新分類", "轉為第2階", "設定預設值", "設定年度應用領域", "取消年度應用領域設定", "建立年度應用領域", "移動第2階", "設定成案機率等級",
              "更新反饋", "新增角色", "修改角色", "刪除角色", "新增生命週期範本", "修改生命週期範本", "刪除生命週期範本"}
# 由管理後台「選單管理」維護的選單：類別 → (名稱, 使用此欄位的資料表欄位)
ADMIN_OPTIONS = {"order_type": ("訂單類型", [("orders", "order_type", "已簽約訂單"), ("opportunities", "order_type", "機會案源")]),
                 "domain": ("應用領域", [("orders", "domain", "已簽約訂單"), ("opportunities", "domain", "機會案源")]),
                 "case_status": ("案件狀態", [("opportunities", "case_status", "機會案源")]),
                 "site_location": ("案場位置", [("opportunities", "site_location", "機會案源")]),
                 "pm_role": ("專案角色", [("pm_members", "role", "專案成員"), ("pm_checks", "role", "專案查核點"), ("pm_tpl_checks", "role", "範本查核點")]),
                 "pm_type": ("專案性質", [("pm_projects", "ptype", "專案"), ("pm_templates", "ptype", "生命週期範本")]),
                 "pm_src": ("案件來源", [("pm_projects", "src", "專案"), ("pm_templates", "src", "生命週期範本"), ("pm_ms_defs", "src", "重要時程設定")]),
                 "pm_sys_type": ("系統類型", [("pm_projects", "sys_type", "專案")]),
                 "pm_tender_method": ("招標方式", [("pm_projects", "tender_method", "專案")]),
                 "pm_award_method": ("決標方式", [("pm_projects", "award_method", "專案")]),
                 "pm_status": ("專案狀態", [("pm_projects", "status", "專案")]),
                 "pm_check_status": ("查核點狀態", [("pm_checks", "status", "專案查核點")]),
                 "pm_org_role": ("組織角色（專案關係圖）", [("pm_gnodes", "role", "關係圖組織")]),
                 "pm_rel": ("關係類型（專案關係圖）", [("pm_gedges", "rtype", "關係圖連線")]),
                 "pm_ct_status": ("合約進度", [("pm_contracts", "status", "合約")]),
                 "pm_ct_type": ("合約類型", [("pm_contracts", "ctype", "合約")]),
                 "pm_ct_src": ("合約檔案來源", [("pm_ct_files", "src", "合約檔案")])}
# 系統固定使用、不可改名或刪除的選單項目
OPT_FIXED = {"pm_check_status": ("未開始", "已完成", "不適用"), "pm_status": ("立案", "成案", "結案", "暫停", "取消"), "pm_src": ("標案",),
             "pm_org_role": ("業主機關", "上包", "我方", "平行包", "下包"), "pm_rel": ("隸屬", "承攬／合約"),
             "pm_ct_status": ("雙方已用印（完成）", "已終止／取消")}
JSON_COLS = {("staff", "roles")}       # 以 JSON 陣列儲存多個值的欄位


def opt_usage(c, uses, v):
    out = {}
    for t, col, name in uses:
        if (t, col) in JSON_COLS:
            out[name] = sum(1 for r in c.execute("SELECT %s FROM %s" % (col, t)) if v in json.loads(r[0] or "[]"))
        else:
            out[name] = c.execute("SELECT COUNT(*) FROM %s WHERE %s=?" % (t, col), (v,)).fetchone()[0]
    return out


def opt_distinct(c, uses):
    vals = set()
    for t, col, _ in uses:
        if (t, col) in JSON_COLS:
            for r in c.execute("SELECT %s FROM %s" % (col, t)):
                vals |= set(json.loads(r[0] or "[]"))
        else:
            vals |= {r[0] for r in c.execute("SELECT DISTINCT %s FROM %s WHERE %s IS NOT NULL AND %s<>''" % (col, t, col, col))}
    return vals


def opt_replace(c, uses, old, new):
    """把資料中的 old 改成 new，回傳異動筆數"""
    n = 0
    for t, col, _ in uses:
        if (t, col) in JSON_COLS:
            for r in c.execute("SELECT id, %s FROM %s" % (col, t)).fetchall():
                lst = json.loads(r[1] or "[]")
                if old in lst:
                    lst = [x for x in lst if x != old] if new is None else [new if x == old else x for x in lst]
                    lst = [x for i, x in enumerate(lst) if x not in lst[:i]]
                    c.execute("UPDATE %s SET %s=? WHERE id=?" % (t, col), (json.dumps(lst, ensure_ascii=False), r[0]))
                    n += 1
        else:
            n += c.execute("UPDATE %s SET %s=? WHERE %s=?" % (t, col, col), (new, old)).rowcount
    return n


SUB_SEP = "／"            # 「第1階／第2階」組合寫法
SUB_TABLES = (("orders", "已簽約訂單"), ("opportunities", "機會案源"))


def domain_tree(c):
    """{第1階: [第2階,...]}，依選單順序"""
    out = {r["value"]: [] for r in c.execute("SELECT value FROM options WHERE category='domain' ORDER BY sort")}
    for r in c.execute("SELECT domain, value FROM domain_subs ORDER BY domain, sort"):
        if r["domain"] in out:
            out[r["domain"]].append(r["value"])
    return out


PROB_MODES = {"weighted": "加權（金額×成案機率）", "full": "全額（金額 100%）", "none": "不納入", "done": "已成案標註（不計入統計）"}


def prob_levels(c):
    return rows(c.execute("SELECT pct, name, COALESCE(meaning,'') AS meaning, mode FROM prob_levels ORDER BY pct DESC"))


def level_of(c, prob):
    """案源成案機率（0～1）所屬等級：機率不超過案源機率的最高等級，低於最低等級時為最低等級"""
    L = prob_levels(c)
    if not L or prob is None:
        return None
    p = round(prob * 100)
    return next((x for x in L if x["pct"] <= p), L[-1])


def level_label(x):
    return "%d%% %s" % (x["pct"], x["name"])


def year_has(c, y):
    return bool(y) and c.execute("SELECT 1 FROM domain_year_meta WHERE year=?", (y,)).fetchone() is not None


def year_tree_cfg(c, y):
    """該年度自己的應用領域樹（依年度排序）：{第1階: [第2階,...]}"""
    rows = c.execute("SELECT domain, sub, sort FROM domain_year_items WHERE year=?", (y,)).fetchall()
    lv1 = sorted([r for r in rows if not r["sub"]], key=lambda r: (r["sort"] or 0, r["domain"]))
    out = {r["domain"]: [] for r in lv1}
    for r in sorted([r for r in rows if r["sub"]], key=lambda r: (r["sort"] or 0, r["sub"])):
        if r["domain"] in out:
            out[r["domain"]].append(r["sub"])
    return out


def domain_years(c):
    """{年度: {"items": [[第1階, 第2階或""], ...（依年度排序）], "maps": [[原第1階, 原第2階, 歸入第1階, 歸入第2階], ...]}}"""
    out = {}
    for r in c.execute("SELECT year FROM domain_year_meta ORDER BY year"):
        t = year_tree_cfg(c, r["year"])
        out[r["year"]] = {"items": [x for d, subs in t.items() for x in [[d, ""]] + [[d, sv] for sv in subs]], "maps": []}
    for r in c.execute("SELECT * FROM domain_year_map ORDER BY year, from_domain, from_sub"):
        if r["year"] in out:
            out[r["year"]]["maps"].append([r["from_domain"], r["from_sub"], r["to_domain"], r["to_sub"]])
    return out


def domain_tree_year(c, year):
    """該年度的應用領域樹；沒有年度設定時＝選單管理的全部項目"""
    return year_tree_cfg(c, year) if year_has(c, year) else domain_tree(c)


def ensure_master(c, d, s=None):
    """年度設定用到的名稱，一併放進選單管理的總表（資料值的總表）"""
    if not c.execute("SELECT 1 FROM options WHERE category='domain' AND value=?", (d,)).fetchone():
        n = c.execute("SELECT COALESCE(MAX(sort),-1)+1 FROM options WHERE category='domain'").fetchone()[0]
        c.execute("INSERT INTO options VALUES('domain',?,?)", (d, n))
    if s and not c.execute("SELECT 1 FROM domain_subs WHERE domain=? AND value=?", (d, s)).fetchone():
        n = c.execute("SELECT COALESCE(MAX(sort),-1)+1 FROM domain_subs WHERE domain=?", (d,)).fetchone()[0]
        c.execute("INSERT INTO domain_subs VALUES(?,?,?)", (d, s, n))


def gc_master(c, d, s=None):
    """總表中已無任何年度、資料、目標使用的名稱自動移除（沒有年度設定的年度仍以總表為準，所以只在全部年度都已設定時才清）"""
    if s:
        used = c.execute("SELECT 1 FROM domain_year_items WHERE domain=? AND sub=?", (d, s)).fetchone() or any(
            c.execute("SELECT 1 FROM %s WHERE domain=? AND sub_domain=?" % t, (d, s)).fetchone() for t, _ in SUB_TABLES) or \
            c.execute("SELECT 1 FROM domain_targets WHERE domain=? AND sub_domain=?", (d, s)).fetchone()
        if not used:
            c.execute("DELETE FROM domain_subs WHERE domain=? AND value=?", (d, s))
        return
    used = c.execute("SELECT 1 FROM domain_year_items WHERE domain=?", (d,)).fetchone() or any(
        c.execute("SELECT 1 FROM %s WHERE domain=?" % t, (d,)).fetchone() for t, _ in SUB_TABLES) or \
        c.execute("SELECT 1 FROM domain_targets WHERE domain=?", (d,)).fetchone()
    if not used:
        c.execute("DELETE FROM options WHERE category='domain' AND value=?", (d,))
        c.execute("DELETE FROM domain_subs WHERE domain=?", (d,))


YEAR_DATE_COL = {"orders": "open_date", "opportunities": "expected_month"}


def year_data_move(c, y, od, osub, nd, nsub):
    """只改 y 年度的資料（訂單依立案日期、案源依預計簽約時間）與 y 年度目標：(od, osub) → (nd, nsub)。
    osub 為 None＝該第1階全部；nsub 為 None＝保留原第2階。回傳更新筆數"""
    n = 0
    for t, col in YEAR_DATE_COL.items():
        where, args = "domain=? AND substr(%s,1,4)=?" % col, [od, str(y)]
        if osub is not None:
            where += " AND COALESCE(sub_domain,'')=?"
            args.append(osub or "")
        if nsub is None:
            n += c.execute("UPDATE %s SET domain=? WHERE %s" % (t, where), [nd] + args).rowcount
        else:
            n += c.execute("UPDATE %s SET domain=?, sub_domain=? WHERE %s" % (t, where), [nd, nsub or None] + args).rowcount
    move_targets(c, od, osub, nd, nsub, year=y)
    return n


def year_count(c, y, d, s=None):
    return sum(c.execute("SELECT COUNT(*) FROM %s WHERE domain=? AND substr(%s,1,4)=?%s" % (
        t, col, "" if s is None else " AND COALESCE(sub_domain,'')=?"), [d, str(y)] + ([] if s is None else [s or ""])).fetchone()[0]
        for t, col in YEAR_DATE_COL.items())


def year_rewrite(c, f_item, f_from=None, f_to=None):
    """選單管理改名／合併／刪除時，同步更新各年度設定。f(第1階, 第2階) → (新第1階, 新第2階) 或 None（移除）"""
    f_from = f_from or f_item
    f_to = f_to or f_item
    items = [(r["year"], r["domain"], r["sub"], r["sort"]) for r in c.execute("SELECT * FROM domain_year_items")]
    maps = [(r["year"], r["from_domain"], r["from_sub"], r["to_domain"], r["to_sub"]) for r in c.execute("SELECT * FROM domain_year_map")]
    c.execute("DELETE FROM domain_year_items")
    c.execute("DELETE FROM domain_year_map")
    for y, d, sv, so in items:
        n = f_item(d, sv)
        if n:
            c.execute("INSERT OR IGNORE INTO domain_year_items VALUES(?,?,?,?)", (y, n[0], n[1] or "", so or 0))
            if n[1]:
                c.execute("INSERT OR IGNORE INTO domain_year_items VALUES(?,?,'',?)", (y, n[0], 999))
    for y, fd, fs, td, ts in maps:
        a, b = f_from(fd, fs), f_to(td, ts)
        if a and b and (a[0], a[1] or "") != (b[0], b[1] or ""):
            c.execute("INSERT OR IGNORE INTO domain_year_map VALUES(?,?,?,?,?)", (y, a[0], a[1] or "", b[0], b[1] or ""))


def split_dom(c, dom, sub=None):
    """應用領域可寫成「智慧能源／專案」「智慧能源-專案」，拆成 (第1階, 第2階)"""
    dom, sub = txt(dom), txt(sub)
    if not dom:
        return dom, sub
    if SUB_SEP in dom:
        a, b = dom.split(SUB_SEP, 1)
        return a.strip(), sub or txt(b)
    tree = domain_tree(c)
    if dom in tree or sub:
        return dom, sub
    for sep in ("-", "－", "/", "_"):
        if sep in dom:
            a, b = (x.strip() for x in dom.split(sep, 1))
            if a in tree and b in tree[a]:
                return a, b
    return dom, sub


def fix_dom(c, o):
    o["domain"], o["sub_domain"] = split_dom(c, o.get("domain"), o.get("sub_domain"))
    return o


def sub_usage(c, dom, sv):
    return {name: c.execute("SELECT COUNT(*) FROM %s WHERE domain=? AND COALESCE(sub_domain,'')=?" % t, (dom, sv or "")).fetchone()[0]
            for t, name in SUB_TABLES}


def move_targets(c, od, osub, nd, nsub, year=None):
    """把應用領域目標從 (od, osub) 移到 (nd, nsub)，同一格已有目標時相加；osub/nsub 為 None 表示全部第2階／保留原第2階"""
    q = "SELECT * FROM domain_targets WHERE domain=?" + ("" if osub is None else " AND sub_domain=?") + ("" if year is None else " AND year=?")
    args = [od] + ([] if osub is None else [osub or ""]) + ([] if year is None else [year])
    for r in c.execute(q, args).fetchall():
        ns = r["sub_domain"] if nsub is None else (nsub or "")
        if (nd, ns) == (od, r["sub_domain"]):
            continue
        c.execute("DELETE FROM domain_targets WHERE year=? AND domain=? AND sub_domain=? AND month=?",
                  (r["year"], od, r["sub_domain"], r["month"]))
        c.execute("""INSERT INTO domain_targets(year, domain, sub_domain, month, sign_target, revenue_target) VALUES(?,?,?,?,?,?)
                     ON CONFLICT(year, domain, sub_domain, month) DO UPDATE SET
                     sign_target = domain_targets.sign_target + excluded.sign_target, revenue_target = domain_targets.revenue_target + excluded.revenue_target""",
                  (r["year"], nd, ns, r["month"], r["sign_target"] or 0, r["revenue_target"] or 0))


def category(action):
    a = action or ""
    if a in ACCOUNT_ACTS:
        return "帳號登入"
    if a in ADMIN_ACTS:
        return "系統管理"
    if a.startswith("瀏覽") or a in ("檢視明細", "簡報模式"):
        return "瀏覽查詢"
    if "匯入" in a or "匯出" in a:
        return "匯入匯出"
    if a == "權限不足":
        return "權限不足"
    return "資料異動"


def audit(c, user, action, target="", detail="", rec=None, changes=None):
    """rec＝(資料類別, 資料 id, 上層 id)：供資料明細的「更新歷程」使用；changes＝[{label, old, new}]"""
    sid = getattr(REQ, "sid", None)
    rk, ri, rp = (tuple(rec) + (None, None, None))[:3] if rec else (None, None, None)
    c.execute("""INSERT INTO audit(at,user_email,action,target,detail,session_id,ip,category,rec_kind,rec_id,rec_parent,changes)
                 VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
              (now(), user["email"] if user else "", action, target or "", detail or "", sid,
               getattr(REQ, "ip", None), category(action), rk, ri, rp,
               json.dumps(changes, ensure_ascii=False) if changes else None))
    if sid:
        c.execute("UPDATE session_log SET actions=actions+1, last_seen=? WHERE id=?", (now(), sid))


def end_sessions(c, reason, user_id=None, token=None, expired_only=False):
    """結束登入工作階段並寫入離開時間；逾時者以最後活動時間為離開時間"""
    if token:
        where, args = "token=?", (token,)
    elif user_id:
        where, args = "user_id=?", (user_id,)
    elif expired_only:
        where, args = "expires<?", (now(),)
    else:
        return
    if expired_only:
        c.execute("""UPDATE session_log SET logout_at=COALESCE(last_seen, login_at), logout_type=?
                     WHERE logout_at IS NULL AND id IN (SELECT log_id FROM sessions WHERE %s)""" % where, (reason,) + args)
    else:
        c.execute("""UPDATE session_log SET logout_at=?, logout_type=?
                     WHERE logout_at IS NULL AND id IN (SELECT log_id FROM sessions WHERE %s)""" % where, (now(), reason) + args)
    c.execute("DELETE FROM sessions WHERE %s" % where, args)


def ua_short(ua):
    ua = ua or ""
    b = next((n for k, n in (("Edg/", "Edge"), ("OPR/", "Opera"), ("Chrome/", "Chrome"), ("Firefox/", "Firefox"),
                             ("Safari/", "Safari")) if k in ua), "其他")
    o = next((n for k, n in (("Windows", "Windows"), ("iPhone", "iPhone"), ("iPad", "iPad"), ("Android", "Android"),
                             ("Mac OS X", "macOS"), ("Linux", "Linux")) if k in ua), "")
    return ("%s／%s" % (b, o)) if o else b


# ================================================================ 密碼與驗證碼
def hash_pw(pw):
    salt = secrets.token_bytes(16)
    h = hashlib.pbkdf2_hmac("sha256", pw.encode(), salt, 200_000)
    return "pbkdf2$%s$%s" % (salt.hex(), h.hex())


def check_pw(pw, stored):
    try:
        _, salt, h = stored.split("$")
        return hmac.compare_digest(hashlib.pbkdf2_hmac("sha256", pw.encode(), bytes.fromhex(salt), 200_000).hex(), h)
    except Exception:
        return False


def check_pw_rule(pw):
    if len(pw or "") < 8 or not re.search(r"[A-Za-z]", pw) or not re.search(r"\d", pw):
        raise ApiError("密碼至少 8 碼，且需同時包含英文字母與數字")


def norm_email(e):
    e = (e or "").strip().lower()
    if not EMAIL_RE.match(e):
        raise ApiError("Email 格式不正確")
    return e


def code_hash(code):
    return hashlib.sha256(code.encode()).hexdigest()


def idle_minutes(c):
    """閒置自動登出分鐘數（管理後台設定；0＝不自動登出）"""
    try:
        v = int(get_setting(c, "idle_minutes", IDLE_DEFAULT))
    except (TypeError, ValueError):
        v = IDLE_DEFAULT
    return max(0, min(v, 720))


def later(minutes=0, hours=0):
    return (datetime.datetime.now() + datetime.timedelta(minutes=minutes, hours=hours)).strftime("%Y-%m-%d %H:%M:%S")


# ================================================================ 寄信
def smtp_conf(c):
    return get_setting(c, "smtp", {}) or {}


def send_mail(conf, to, subject, body):
    """寄信；未設定寄信伺服器時回傳 False（呼叫端改走管理者手動處理）"""
    if not conf.get("host"):
        return False
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = formataddr((conf.get("from_name") or "業績管理系統", conf.get("from_addr") or conf.get("user")))
    msg["To"] = to
    msg.set_content(body)
    port = int(conf.get("port") or 587)
    sec = conf.get("security") or "starttls"
    ctx = ssl.create_default_context()
    if sec == "ssl":
        s = smtplib.SMTP_SSL(conf["host"], port, timeout=20, context=ctx)
    else:
        s = smtplib.SMTP(conf["host"], port, timeout=20)
        if sec == "starttls":
            s.starttls(context=ctx)
    try:
        if conf.get("user"):
            s.login(conf["user"], conf.get("password") or "")
        s.send_message(msg)
    finally:
        s.quit()
    return True


def issue_code(c, email, purpose):
    """產生 6 位數驗證碼並寄出。回傳 (是否寄出, 訊息)"""
    r = c.execute("SELECT sent_at FROM codes WHERE email=? AND purpose=?", (email, purpose)).fetchone()
    if r and r["sent_at"] > (datetime.datetime.now() - datetime.timedelta(seconds=60)).strftime("%Y-%m-%d %H:%M:%S"):
        raise ApiError("驗證碼剛寄出，請 1 分鐘後再試")
    code = "%06d" % secrets.randbelow(1000000)
    c.execute("INSERT OR REPLACE INTO codes VALUES(?,?,?,?,?,0)",
              (email, purpose, code_hash(code), later(minutes=CODE_MINUTES), now()))
    title = {"verify": "帳號申請 Email 驗證碼", "reset": "重設密碼驗證碼"}[purpose]
    body = "您好：\n\n您的%s為：%s\n\n驗證碼 %d 分鐘內有效。若非本人操作，請忽略此信。\n\n業績管理系統" % (
        title, code, CODE_MINUTES)
    conf = smtp_conf(c)
    try:
        sent = send_mail(conf, email, "【業績管理系統】" + title, body)
    except Exception as e:
        print("[寄信失敗] %s：%s" % (email, e))
        return False, "驗證信寄送失敗，請聯絡系統管理者"
    if not sent:
        print("[未設定寄信伺服器] %s 的%s：%s" % (email, title, code))
        return False, "系統尚未設定寄信伺服器，請聯絡系統管理者協助驗證"
    return True, "驗證碼已寄至 %s" % email


def check_code(c, email, purpose, code):
    r = c.execute("SELECT * FROM codes WHERE email=? AND purpose=?", (email, purpose)).fetchone()
    if not r or r["expires"] < now():
        raise ApiError("驗證碼不存在或已過期，請重新寄送")
    if r["tries"] >= 5:
        raise ApiError("驗證碼錯誤次數過多，請重新寄送")
    if not hmac.compare_digest(r["code_hash"], code_hash((code or "").strip())):
        c.execute("UPDATE codes SET tries=tries+1 WHERE email=? AND purpose=?", (email, purpose))
        raise ApiError("驗證碼錯誤", commit=True)
    c.execute("DELETE FROM codes WHERE email=? AND purpose=?", (email, purpose))


def notify_bg(conf, to_list, subject, body):
    def run():
        for to in to_list:
            try:
                send_mail(conf, to, subject, body)
            except Exception as e:
                print("[通知信寄送失敗] %s：%s" % (to, e))
    if conf.get("host") and to_list:
        threading.Thread(target=run, daemon=True).start()


# ================================================================ 權限
def full_perms():
    return {p: {a: True for a in acts} for p, acts in PAGES.items()}


def clean_perms(p):
    out = {}
    p = dict(p or {})
    if "revenue" not in p and "dashboard" in p:     # 舊帳號：營收看板沿用原「看板」權限
        p["revenue"] = p["dashboard"]
    if "convert" not in p:                           # 舊帳號：有任一資料頁「新增」權限者可使用資料轉換（不含管理範本）
        p["convert"] = {"view": any((p.get(k) or {}).get("create") for k in ("orders", "opps", "payments"))}
    for page, acts in PAGES.items():
        src = p.get(page) or {}
        out[page] = {a: bool(src.get(a)) for a in acts}
        if not out[page]["view"]:                     # 沒有檢視權，其他功能一併關閉
            out[page] = {a: False for a in acts}
    return out


def perm_text(perms):
    parts = ["%s（%s）" % (PAGE_NAMES[p], "、".join(ACT_NAMES[a] for a, v in acts.items() if v))
             for p, acts in perms.items() if acts.get("view")]
    return "；".join(parts) or "無任何頁面"


def user_perms(u):
    return full_perms() if u["role"] == "admin" else clean_perms(json.loads(u["perms"] or "{}"))


# ---------- 角色：帳號一律透過角色取得權限；角色權限同步寫入帳號（users.perms／users.role），讀取時不需再查角色
def role_default_perms(kind):
    v = {"view": True}
    if kind == "editor":
        allp = full_perms()
        return {"dashboard": allp["dashboard"], "revenue": allp["revenue"], "orders": allp["orders"],
                "payments": allp["payments"], "opps": allp["opps"], "settings": allp["settings"], "logs": allp["logs"],
                "convert": allp["convert"], "trash": v}
    return {p: v for p in ("dashboard", "revenue", "orders", "payments", "opps", "settings", "logs")}


def roles_init(c):
    """第一次導入角色：系統管理者帳號→「系統管理者」角色；其他已開通帳號→「檢視者」角色（2026-12-11 使用者決定）"""
    for i, (name, sysk, perms, note) in enumerate((
            (ROLE_ADMIN, "admin", full_perms(), "全部權限（含管理後台），不能修改或刪除"),
            (ROLE_EDITOR, "editor", role_default_perms("editor"), "資料維護：訂單、收款、案源、目標、資料轉換"),
            (ROLE_VIEWER, "viewer", role_default_perms("viewer"), "只能檢視"))):
        if not c.execute("SELECT 1 FROM roles WHERE name=?", (name,)).fetchone():
            c.execute("INSERT INTO roles(name, sys, perms, note, sort, created_at, updated_at) VALUES(?,?,?,?,?,?,?)",
                      (name, sysk, json.dumps(clean_perms(perms), ensure_ascii=False), note, i, now(), now()))
    rid = {r["sys"]: r["id"] for r in c.execute("SELECT id, sys FROM roles WHERE sys IS NOT NULL")}
    c.execute("UPDATE users SET role_id=? WHERE role='admin' AND role_id IS NULL", (rid["admin"],))
    c.execute("""UPDATE users SET role_id=? WHERE role<>'admin' AND role_id IS NULL
                 AND status NOT IN ('unverified','pending','rejected')""", (rid["viewer"],))
    set_setting(c, "roles_init", now())


def admin_role_id(c):
    r = c.execute("SELECT id FROM roles WHERE sys='admin'").fetchone()
    return r["id"] if r else None


def role_perms(r):
    return full_perms() if r["sys"] == "admin" else clean_perms(json.loads(r["perms"] or "{}"))


def role_sync(c, role_id=None):
    """把角色權限寫入所屬帳號；未指定角色的帳號（待授權等）沒有任何權限"""
    for r in c.execute("SELECT * FROM roles" + (" WHERE id=?" if role_id else ""), (role_id,) if role_id else ()).fetchall():
        c.execute("UPDATE users SET role=?, perms=? WHERE role_id=?",
                  ("admin" if r["sys"] == "admin" else "user", json.dumps(role_perms(r), ensure_ascii=False), r["id"]))
    if not role_id:
        c.execute("UPDATE users SET role='user', perms='{}' WHERE role_id IS NULL OR role_id NOT IN (SELECT id FROM roles)")


def get_role(c, rid):
    r = c.execute("SELECT * FROM roles WHERE id=?", (rid,)).fetchone() if rid else None
    if not r:
        raise ApiError("請選擇角色")
    return r


def perms_within(p, limit):
    return all(not v or (limit.get(pg) or {}).get(a) for pg, acts in p.items() for a, v in acts.items())


def dom_within(d, lim):
    for k in ("view", "edit"):
        if lim[k] == "*":
            continue
        if d[k] == "*" or not set(d[k]) <= set(lim[k]):
            return False
    return True


def assert_grant(c, actor, role):
    """非系統管理者不能指派系統管理者角色，也不能指派權限超過自己的角色"""
    if actor["role"] == "admin":
        return
    if role["sys"] == "admin":
        raise ApiError("只有系統管理者可以指派「%s」角色" % ROLE_ADMIN, 403)
    if not perms_within(role_perms(role), user_perms(actor)):
        raise ApiError("不能指派權限超過自己的角色", 403)


def approver_emails(c):
    """新申請、密碼重設申請的通知對象：系統管理者與可編輯帳號管理者"""
    out = []
    for r in c.execute("SELECT * FROM users WHERE status='active'").fetchall():
        if r["role"] == "admin" or user_perms(r)["adm_users"]["edit"]:
            out.append(r["email"])
    return out


def role_name(c, u):
    rid = u["role_id"] if "role_id" in u.keys() else None
    r = c.execute("SELECT name FROM roles WHERE id=?", (rid,)).fetchone() if rid else None
    return r["name"] if r else ""


# ---------- 回收桶：刪除的資料先移到回收桶（可還原），TRASH_DAYS 天後自動永久刪除
TRASH_KINDS = {"orders": ("已簽約訂單", "orders"), "payments": ("收款明細", "payments"),
               "opportunities": ("機會案源", "opps"), "opp_logs": ("處理進度紀錄", "opps"), "pm_projects": ("專案", "pm_projects"),
               "pm_contracts": ("合約", "pm_contracts")}
TRASH_NODOM = ("pm_contracts",)        # 不分應用領域的資料（回收桶不檢查應用領域範圍）


def trash_files_cleanup(t, c=None):
    """永久刪除專案時一併刪除附件檔"""
    if t["kind"] == "pm_projects":
        for f in json.loads(t["data"] or "{}").get("files") or []:
            pm_file_remove(f, c)
        for f in json.loads(t["data"] or "{}").get("tdoc_files") or []:
            td_file_remove(f, c)
    if t["kind"] == "pm_contracts":
        for f in json.loads(t["data"] or "{}").get("files") or []:
            ct_file_remove(f, c)


def trash_put(c, user, kind, rid, label, detail, data, dom=None, sub=None, ydate=None):
    c.execute("""INSERT INTO trash(kind, rid, label, detail, data, domain, sub_domain, ydate, deleted_by, deleted_at)
                 VALUES(?,?,?,?,?,?,?,?,?,?)""", (kind, rid, label, detail, json.dumps(data, ensure_ascii=False, default=str),
                                                 dom, sub, ydate, user["email"] if user else "", now()))


def trash_purge(c, user=None):
    cut = (datetime.datetime.now() - datetime.timedelta(days=TRASH_DAYS)).strftime("%Y-%m-%d %H:%M:%S")
    old = c.execute("SELECT id, kind, label, data FROM trash WHERE deleted_at < ?", (cut,)).fetchall()
    for t in old:
        trash_files_cleanup(t, c)
    if old:
        c.execute("DELETE FROM trash WHERE deleted_at < ?", (cut,))
        audit(c, user, "回收桶自動清除", "%d 筆" % len(old), "超過 %d 天：%s" % (
            TRASH_DAYS, "；".join("%s %s" % (TRASH_KINDS.get(r["kind"], (r["kind"],))[0], r["label"] or "") for r in old[:50])))
    return len(old)


# ---------- 資料備份（每日排程或管理後台手動）：全部資料表匯出為 gzip JSON，存在 db_backups
BACKUP_KEEP = 30                        # 保留最近 30 份；每月 1 號的備份永久保留
CRON_SECRET = os.environ.get("CRON_SECRET", "").strip()


def db_tables(c):
    if PG:
        q = "SELECT table_name FROM information_schema.tables WHERE table_schema=current_schema() AND table_type='BASE TABLE' ORDER BY table_name"
    else:
        q = "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
    return [r[0] for r in c.execute(q).fetchall()]


def _bk_enc(v):
    if isinstance(v, (bytes, bytearray, memoryview)):
        return {"$b64": base64.b64encode(bytes(v)).decode()}
    return v


def _bk_dec(v):
    if isinstance(v, dict) and "$b64" in v:
        return base64.b64decode(v["$b64"])
    return v


BACKUP_BLOBS = ("pm_file_blobs", "pm_tdoc_blobs", "pm_ct_blobs")   # 附件內容；每日備份不含，完整備份才含
BACKUP_CHUNK = 3 * 512 * 1024           # 附件分段讀取（3 的倍數，各段 base64 可直接相接）


def backup_write(c, fh, blobs=False):
    """逐筆寫出 gzip JSON 到檔案物件，不把全部資料放進記憶體（雲端主機只有 512 MB）；回傳 (各資料表筆數, 附件數, 附件位元組)。
    blobs=False 時不寫附件內容，也不寫該資料表：還原時沒有列出的資料表不會被清空"""
    counts, n_files, n_bytes = {}, 0, 0
    J = lambda o: json.dumps(o, ensure_ascii=False, default=str)  # noqa: E731
    with gzip.GzipFile(fileobj=fh, mode="wb", compresslevel=6) as gz:
        w = lambda t: gz.write(t.encode("utf-8"))  # noqa: E731
        w('{"app":"業績管理系統","version":%s,"created_at":%s,"db":%s,"attachments":%s,"tables":{'
          % (J(APP_VERSION), J(now()), J("postgresql" if PG else "sqlite"), J(blobs)))
        first = True
        for t in db_tables(c):
            if t == "db_backups":
                continue
            if t in BACKUP_BLOBS:
                metas = [(r[0], r[1] or 0) for r in c.execute("SELECT file_id, LENGTH(data) FROM %s ORDER BY file_id" % t).fetchall()]
                n_files += len(metas)
                n_bytes += sum(m[1] for m in metas)
                counts[t] = len(metas)
                if not blobs:
                    continue
                w('%s%s:{"cols":["file_id","data"],"rows":[' % ("" if first else ",", J(t)))
                for k, (fid, size) in enumerate(metas):
                    w('%s[%d,{"$b64":"' % (",\n" if k else "", fid))
                    for pos in range(1, size + 1, BACKUP_CHUNK):
                        part = c.execute("SELECT SUBSTR(data, %d, %d) FROM %s WHERE file_id=%d" % (pos, BACKUP_CHUNK, t, fid)).fetchone()[0]
                        gz.write(base64.b64encode(bytes(part)))
                    w('"}]')
                w("]}")
                first = False
                continue
            cols = [r["name"] for r in c.execute("PRAGMA table_info(%s)" % t)]
            w('%s%s:{"cols":%s,"rows":[' % ("" if first else ",", J(t), J(cols)))
            n = 0
            for row in c.execute("SELECT %s FROM %s" % (",".join(cols), t)):
                w((",\n" if n else "") + J([_bk_enc(v) for v in row]))
                n += 1
            w("]}")
            counts[t] = n
            first = False
        w("}}")
    return counts, n_files, n_bytes


def backup_prune_ids(rows, keep=BACKUP_KEEP):
    """rows：[(id, created_at)]；回傳要刪除的 id（保留最新 keep 份；每月 1 號建立的永久保留）"""
    rows = sorted(rows, key=lambda r: (r[1] or "", r[0]), reverse=True)
    return [i for n, (i, ts) in enumerate(rows) if n >= keep and (ts or "")[8:10] != "01"]


def backup_summary(counts):
    return "訂單 %d、收款 %d、案源 %d、專案 %d" % tuple(counts.get(t, 0) for t in ("orders", "payments", "opportunities", "pm_projects"))


def backup_status(**kw):
    """記錄最近一次備份的狀態（獨立交易）：程式中途被主機中止時會停在 running，管理後台據此顯示失敗"""
    with tx() as c:
        set_setting(c, "backup_last", kw)


def backup_run(note="每日備份", user=None):
    """備份資料（不含附件內容）存入 db_backups；失敗會留下原因並往外拋"""
    start = now()
    backup_status(state="running", at=start, note=note)
    try:
        with tx() as c:
            buf = io.BytesIO()
            counts, n_files, n_bytes = backup_write(c, buf)
            data = buf.getvalue()
            summary = backup_summary(counts) + ("；附件 %d 個（%.1f MB）未含" % (n_files, n_bytes / 1048576) if n_files else "")
            bid = c.execute("INSERT INTO db_backups(created_at, note, size, summary, data) VALUES(?,?,?,?,?)",
                            (now(), note, len(data), summary, data)).lastrowid
            old = backup_prune_ids([(r[0], r[1]) for r in c.execute("SELECT id, created_at FROM db_backups").fetchall()])
            for i in old:
                c.execute("DELETE FROM db_backups WHERE id=?", (i,))
            audit(c, user, "資料備份", note, "%s；%s KB%s" % (summary, max(1, len(data) // 1024), "；刪除舊備份 %d 份" % len(old) if old else ""))
            set_setting(c, "backup_last", {"state": "ok", "at": now(), "note": note})
            return bid
    except Exception as e:
        try:
            backup_status(state="failed", at=start, note=note, error=str(e)[:300])
        except Exception as e2:
            print("[備份狀態寫入失敗]", repr(e2))
        raise


def backup_restore(path, force=False):
    """由備份檔（.json.gz）還原到目前的資料庫（SQLite 或 PostgreSQL）：python server.py --restore 檔案 [--force]"""
    with open(path, "rb") as fh:
        data = json.loads(gzip.decompress(fh.read()).decode("utf-8"))
    with tx() as c:
        if c.execute("SELECT COUNT(*) FROM orders").fetchone()[0] and not force:
            raise SystemExit("目前資料庫已有訂單資料；確定要以備份覆蓋，請加上 --force")
        have = set(db_tables(c)) - {"db_backups"}
        tabs = sorted((t for t in data["tables"] if t in have), key=lambda t: (t != "orders", t))
        for t in sorted(have, key=lambda t: t != "payments"):          # 先刪子資料（收款）再刪其他
            if t in data["tables"]:
                c.execute("DELETE FROM %s" % t)
        n = 0
        for t in tabs:
            now_cols = {r["name"] for r in c.execute("PRAGMA table_info(%s)" % t)}
            tb = data["tables"][t]
            idx = [i for i, col in enumerate(tb["cols"]) if col in now_cols]
            sql = "INSERT INTO %s(%s) VALUES(%s)" % (t, ",".join(tb["cols"][i] for i in idx), ",".join("?" * len(idx)))
            for r in tb["rows"]:
                c.execute(sql, [_bk_dec(r[i]) for i in idx])
                n += 1
        audit(c, None, "還原備份", os.path.basename(path), "備份時間 %s（%s）；%d 筆" % (data.get("created_at"), data.get("version"), n))
    print("已還原備份：%s（備份時間 %s，共 %d 筆）" % (path, data.get("created_at"), n))


def row_insert(c, table, row):
    cols = [r["name"] for r in c.execute("PRAGMA table_info(%s)" % table)]
    keys = [k for k in cols if k in row]
    c.execute("INSERT INTO %s(%s) VALUES(%s)" % (table, ",".join(keys), ",".join("?" * len(keys))), [row[k] for k in keys])


# ---------- 更新歷程：欄位變更前 → 後
def chg_text(k, v):
    if k in ("amount", "est_amount", "est_amount_tax") and v not in (None, ""):
        return fmt_num(v)
    return batch_val_text(k, v)


def chg_list(fields, before, after):
    out = []
    for k in fields:
        b, a = (before or {}).get(k), (after or {}).get(k)
        if (a if a not in ("",) else None) == (b if b not in ("",) else None):
            continue
        if k in ("amount", "est_amount", "est_amount_tax", "probability") and num(a) == num(b):
            continue
        out.append({"label": CHG_LABELS.get(k, k), "old": chg_text(k, b), "new": chg_text(k, a)})
    return out


def chg_snapshot(fields, row):
    return [{"label": CHG_LABELS.get(k, k), "old": "", "new": chg_text(k, row.get(k))}
            for k in fields if row.get(k) not in (None, "")]


# ---------- 應用領域範圍：{"view": "*" 或 [第1階...], "edit": "*" 或 [...]}；"" 代表「未填應用領域」
ALL_DOMAINS = {"view": "*", "edit": "*"}


def clean_dom_perms(d):
    if not isinstance(d, dict):
        return dict(ALL_DOMAINS)
    def norm(x):
        if x is None or x == "*":
            return "*"
        return sorted({str(i).strip() for i in (x if isinstance(x, (list, tuple)) else [x]) if i is not None})
    v, e = norm(d.get("view", "*")), norm(d.get("edit", "*"))
    if e == "*":
        v = "*"
    elif v != "*":
        v = sorted(set(v) | set(e))                 # 可編修一定可查看
    return {"view": v, "edit": e}


def dom_scope(u):
    if u is None or u["role"] == "admin":
        return dict(ALL_DOMAINS)
    try:
        raw = u["domain_perms"]
    except (IndexError, KeyError):
        raw = None
    try:
        return clean_dom_perms(json.loads(raw)) if raw else dict(ALL_DOMAINS)
    except ValueError:
        return dict(ALL_DOMAINS)


# 權限項目：「第1階」（含其全部第2階）、「第1階／第2階」（只有該第2階）、""（未填應用領域）。
# 每筆資料依所屬年度的應用領域設定（統計歸入、第2階搬移）換算歸屬後再比對：
#   第2階權限跟著第2階走——年度設定把「硬體設備」移到其他第1階時，原本「智慧能源／硬體設備」的權限一併適用。
def year_of(v):
    """資料所屬年度：訂單立案日期、案源預計簽約時間、目標年度；空白時為今年"""
    t = str(v or "")[:4]
    return int(t) if t.isdigit() else datetime.date.today().year


def dom_year_ctx(c):
    """各年度應用領域設定（快取）：year -> (樹 {第1階: [第2階]}, 統計歸入 {(d,s): (d,s)}, 是否有年度設定)"""
    cache = {}

    def get(y):
        if y not in cache:
            if year_has(c, y):
                maps = {(r["from_domain"], r["from_sub"] or ""): (r["to_domain"], r["to_sub"] or "")
                        for r in c.execute("SELECT * FROM domain_year_map WHERE year=?", (y,))}
                cache[y] = (year_tree_cfg(c, y), maps, True)
            else:
                cache[y] = (domain_tree(c), {}, False)
        return cache[y]
    return get


def eff_dom(get, y, d, s):
    """依年度設定換算資料的歸屬 (第1階, 第2階)；與前端 yearMap 相同規則"""
    tree, maps, has = get(y)
    d, s = d or "", s or ""
    if not has:
        return d, s
    m = maps.get((d, s)) or (maps.get((d, "")) if s else None)
    if m:
        d, s = m[0], m[1] or ""
    if s and s not in tree.get(d, []):
        s = ""
    return d, s


def dom_rec_ok(get, lst, d, s, y):
    if lst == "*":
        return True
    D, S = eff_dom(get, y, d, s)
    if D in lst:
        return True
    if S:
        if D + SUB_SEP + S in lst:
            return True
        tree = get(y)[0]
        for e in lst:          # 第2階已移到其他第1階：原本的第2階權限跟著走
            if e.endswith(SUB_SEP + S):
                x = e[:-len(SUB_SEP + S)]
                if x != D and S not in tree.get(x, []):
                    return True
    return False


def dom_ok(scope, kind, dom, c=None, sub=None, y=None):
    s = scope[kind]
    if s == "*":
        return True
    if c is None:
        return (dom or "") in s
    return dom_rec_ok(dom_year_ctx(c), s, dom, sub, year_of(y))


def dom_sql(c, scope, kind="view", dcol="o.domain", scol="o.sub_domain", ycol="o.open_date", src="orders o"):
    """回傳 (SQL 條件, 參數)；全部可看時為 ("1=1", [])。SQLite：以自訂函式依年度設定判斷每筆資料；
    PostgreSQL：先取出 src 資料表中（應用領域、第2階、年度）的所有組合，以 Python 判斷後組成 IN 條件"""
    s = scope[kind]
    if s == "*":
        return "1=1", []
    if not s:
        return "1=0", []
    get, lst = dom_year_ctx(c), set(s)
    if PG:
        ys = "SUBSTR(CAST(%s AS TEXT),1,4)" % ycol
        combos = c.execute("SELECT DISTINCT %s, %s, %s FROM %s" % (dcol, scol, ys, src)).fetchall()
        ok = [chr(31).join((d or "", sb or "", y or "")) for d, sb, y in combos if dom_rec_ok(get, lst, d, sb, year_of(y))]
        if not ok:
            return "1=0", []
        return "(COALESCE(%s,'')||CHR(31)||COALESCE(%s,'')||CHR(31)||COALESCE(%s,'')) IN (%s)" % (dcol, scol, ys, ",".join("?" * len(ok))), ok
    name = "domperm_" + kind
    c.create_function(name, 3, lambda d, sb, y: 1 if dom_rec_ok(get, lst, d, sb, year_of(y)) else 0)
    return "%s(%s,%s,%s)" % (name, dcol, scol, ycol), []


def dom_text(scope):
    def one(x):
        return "全部" if x == "*" else ("、".join(v or "（未填）" for v in x) or "無")
    return "可查看：%s；可編修：%s" % (one(scope["view"]), one(scope["edit"]))


def need_dom(scope, dom, act="edit", c=None, sub=None, y=None):
    if not dom_ok(scope, act, dom, c, sub, y):
        lbl = (dom or "（未填）") + (SUB_SEP + sub if sub else "")
        raise ApiError("您沒有「%s」應用領域的%s權限，請洽系統管理者" % (lbl, "編修" if act == "edit" else "查看"), 403)


def today_str():
    return datetime.date.today().isoformat()


def is_expired(u):
    return bool(u.get("expires_at") if isinstance(u, dict) else u["expires_at"]) and \
        (u["expires_at"] < today_str())


def public_user(u):
    try:
        prefs = json.loads(u["prefs"] or "{}")
    except (ValueError, TypeError, IndexError, KeyError):
        prefs = {}
    try:
        rn = u["role_name"]
    except (IndexError, KeyError):
        rn = ""
    return {"id": u["id"], "email": u["email"], "name": u["name"], "dept": u["dept"], "role": u["role"], "role_name": rn or "", "role_id": u["role_id"],
            "perms": user_perms(u), "domains": dom_scope(u), "prefs": prefs, "expires_at": u["expires_at"],
            "must_change_pw": bool(u["must_change_pw"])}


def clean_expiry(v):
    v = (v or "").strip()
    if not v:
        return None
    if not re.match(r"^\d{4}-\d{2}-\d{2}$", v):
        raise ApiError("有效期限格式錯誤")
    try:
        datetime.date.fromisoformat(v)
    except ValueError:
        raise ApiError("有效期限日期不正確")
    return v


# ================================================================ xlsx 產生（內建模組）
def _xml(v):
    s = str(v)
    s = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", s)
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")


def _col(n):
    s = ""
    n += 1
    while n:
        n, r = divmod(n - 1, 26)
        s = chr(65 + r) + s
    return s


def _width(v):
    return sum(2 if ord(ch) > 0x2E7F else 1 for ch in str(v))


def _dv_items(v):
    out = []
    for x in (v or [])[:3000]:
        if isinstance(x, bool) or x is None or x == "":
            continue
        out.append(x if isinstance(x, (int, float)) else str(x)[:255])
    return list(dict.fromkeys(out))


def xlsx_lists(columns):
    """整理各欄的下拉選單：opts＝固定清單；dep＝依同表另一欄（例：應用領域）連動的清單 {"col": 欄序, "map": {上層: [項目]}}"""
    out = {}
    for i, c in enumerate(columns):
        dep = c.get("dep")
        if isinstance(dep, dict) and isinstance(dep.get("map"), dict):
            m = {str(k)[:255]: _dv_items(v) for k, v in list(dep["map"].items())[:500]}
            m = {k: v for k, v in m.items() if v}
            j = dep.get("col")
            if isinstance(j, int) and 0 <= j < len(columns) and j != i and m:
                out[i] = ("dep", j, m)
                continue
            flat = _dv_items([x for v in m.values() for x in v])     # 沒有上層欄位時，列出全部項目
            if flat:
                out[i] = ("list", flat)
            continue
        items = _dv_items(c.get("opts"))
        if items:
            out[i] = ("list", items)
    return out


def build_xlsx(sheet, columns, data, foot=None, title=None, blank_rows=None):
    """columns: [{t 標題, type: money|pct|int|text, opts: [下拉選單項目], dep: {col, map}}]；data: 每列為值的陣列；foot: 合計列
    有 opts／dep 的欄位會加上 Excel 下拉選單（清單放在隱藏的「選單」工作表；不在清單中的值只提醒、仍可輸入）"""
    # 樣式：0 一般、1 標題列、2 金額、3 百分比、4 合計文字、5 合計金額、6 合計百分比、7 整數、8 合計整數、9 報表標題
    styles = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">
<numFmts count="1"><numFmt numFmtId="164" formatCode="0.0%"/></numFmts>
<fonts count="3"><font><sz val="11"/><name val="Microsoft JhengHei"/><family val="2"/></font>
<font><b/><sz val="11"/><color rgb="FFFFFFFF"/><name val="Microsoft JhengHei"/><family val="2"/></font>
<font><b/><sz val="11"/><name val="Microsoft JhengHei"/><family val="2"/></font></fonts>
<fills count="4"><fill><patternFill patternType="none"/></fill><fill><patternFill patternType="gray125"/></fill>
<fill><patternFill patternType="solid"><fgColor rgb="FF1F4E8C"/><bgColor indexed="64"/></patternFill></fill>
<fill><patternFill patternType="solid"><fgColor rgb="FFF2F4F8"/><bgColor indexed="64"/></patternFill></fill></fills>
<borders count="2"><border><left/><right/><top/><bottom/><diagonal/></border>
<border><left/><right/><top style="thin"><color rgb="FF8A93A5"/></top><bottom/><diagonal/></border></borders>
<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>
<cellXfs count="10">
<xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"><alignment vertical="top" wrapText="1"/></xf>
<xf numFmtId="0" fontId="1" fillId="2" borderId="0" xfId="0" applyFont="1" applyFill="1"><alignment horizontal="center" vertical="center" wrapText="1"/></xf>
<xf numFmtId="3" fontId="0" fillId="0" borderId="0" xfId="0" applyNumberFormat="1"><alignment vertical="top"/></xf>
<xf numFmtId="164" fontId="0" fillId="0" borderId="0" xfId="0" applyNumberFormat="1"><alignment vertical="top"/></xf>
<xf numFmtId="0" fontId="2" fillId="3" borderId="1" xfId="0" applyFont="1" applyFill="1" applyBorder="1"/>
<xf numFmtId="3" fontId="2" fillId="3" borderId="1" xfId="0" applyNumberFormat="1" applyFont="1" applyFill="1" applyBorder="1"/>
<xf numFmtId="164" fontId="2" fillId="3" borderId="1" xfId="0" applyNumberFormat="1" applyFont="1" applyFill="1" applyBorder="1"/>
<xf numFmtId="1" fontId="0" fillId="0" borderId="0" xfId="0" applyNumberFormat="1"><alignment vertical="top"/></xf>
<xf numFmtId="1" fontId="2" fillId="3" borderId="1" xfId="0" applyNumberFormat="1" applyFont="1" applyFill="1" applyBorder="1"/>
<xf numFmtId="0" fontId="2" fillId="0" borderId="0" xfId="0" applyFont="1"/>
</cellXfs>
<cellStyles count="1"><cellStyle name="Normal" xfId="0" builtinId="0"/></cellStyles>
</styleSheet>"""
    ncol = max(1, len(columns))
    widths = [_width(c.get("t", "")) + 2 for c in columns]
    body = []
    r = 0

    def cell(ref, v, typ, is_foot):
        num_style = {"money": (2, 5), "pct": (3, 6), "int": (7, 8)}.get(typ)
        if v is None or v == "":
            return '<c r="%s" s="%d"/>' % (ref, 4 if is_foot else 0) if is_foot else ""
        if num_style and isinstance(v, (int, float)) and not isinstance(v, bool):
            return '<c r="%s" s="%d"><v>%s</v></c>' % (ref, num_style[1 if is_foot else 0], repr(float(v)) if typ == "pct" else (int(round(v)) if typ != "pct" else v))
        return '<c r="%s" t="inlineStr" s="%d"><is><t xml:space="preserve">%s</t></is></c>' % (ref, 4 if is_foot else 0, _xml(v))

    if title:
        r += 1
        body.append('<row r="%d" ht="22" customHeight="1"><c r="A%d" t="inlineStr" s="9"><is><t>%s</t></is></c></row>' % (r, r, _xml(title)))
    r += 1
    head_row = r
    body.append('<row r="%d" ht="22" customHeight="1">%s</row>' % (r, "".join(
        '<c r="%s%d" t="inlineStr" s="1"><is><t>%s</t></is></c>' % (_col(i), r, _xml(c.get("t", ""))) for i, c in enumerate(columns))))
    for row in data:
        r += 1
        cells = []
        for i, c in enumerate(columns):
            v = row[i] if i < len(row) else None
            cells.append(cell("%s%d" % (_col(i), r), v, c.get("type"), False))
            if v not in (None, ""):
                w = _width("{:,.0f}".format(v) if isinstance(v, (int, float)) and c.get("type") == "money" else v)
                widths[i] = max(widths[i], min(w + 2, 60))
        body.append('<row r="%d">%s</row>' % (r, "".join(cells)))
    if foot:
        r += 1
        body.append('<row r="%d">%s</row>' % (r, "".join(
            cell("%s%d" % (_col(i), r), foot[i] if i < len(foot) else None, c.get("type"), True) for i, c in enumerate(columns))))
    last = _col(ncol - 1)
    data_end = r - (1 if foot else 0)
    lists = xlsx_lists(columns)
    dv_xml, list_xml = "", None
    if lists:
        # 下拉選單範圍：資料列；沒有合計列時再往下預留空白列，方便新增資料
        dv_end = data_end if foot else max(data_end, head_row) + (blank_rows if blank_rows is not None else (1000 if not data else 300))
        dv_end = max(dv_end, head_row + 1)
        lcols, lrows, dvs, lc = [], {}, [], 0
        ls = "'選單'!"

        def put(colno, vals, header):
            lrows.setdefault(1, []).append((colno, header))
            for k, v in enumerate(vals):
                lrows.setdefault(k + 2, []).append((colno, v))
        for i, spec in lists.items():
            ref = "%s%d:%s%d" % (_col(i), head_row + 1, _col(i), dv_end)
            hdr = columns[i].get("t", "")
            if spec[0] == "list":
                put(lc, spec[1], hdr)
                f = "%s$%s$2:$%s$%d" % (ls, _col(lc), _col(lc), len(spec[1]) + 1)
                lc += 1
            else:
                _, j, m = spec
                pairs = [(k, v) for k, vs in m.items() for v in vs]
                put(lc, [k for k, _ in pairs], columns[j].get("t", ""))
                put(lc + 1, [v for _, v in pairs], hdr)
                n = len(pairs) + 1
                pa = "%s$%s$2:$%s$%d" % (ls, _col(lc), _col(lc), n)
                pc = "$%s%d" % (_col(j), head_row + 1)
                f = "OFFSET(%s$%s$1,MATCH(%s,%s,0),0,MAX(1,COUNTIF(%s,%s)),1)" % (ls, _col(lc + 1), pc, pa, pa, pc)
                lc += 2
            dvs.append('<dataValidation type="list" errorStyle="warning" allowBlank="1" showInputMessage="1" showErrorMessage="1" '
                       'errorTitle="不在選單中" error="此值不在系統選單中，匯入時可能無法辨識。仍要輸入嗎？" sqref="%s"><formula1>%s</formula1></dataValidation>'
                       % (ref, _xml(f)))
        dv_xml = '<dataValidations count="%d">%s</dataValidations>' % (len(dvs), "".join(dvs))

        def lcell(ref, v):
            if isinstance(v, (int, float)):
                return '<c r="%s"><v>%s</v></c>' % (ref, v)
            return '<c r="%s" t="inlineStr"><is><t xml:space="preserve">%s</t></is></c>' % (ref, _xml(v))
        list_xml = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                    '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData>%s</sheetData></worksheet>') % "".join(
            '<row r="%d">%s</row>' % (rn, "".join(lcell("%s%d" % (_col(cn), rn), v) for cn, v in sorted(cells)))
            for rn, cells in sorted(lrows.items()))
    cols_xml = "".join('<col min="%d" max="%d" width="%d" customWidth="1"/>' % (i + 1, i + 1, max(6, w)) for i, w in enumerate(widths))
    sheet_xml = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                 '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
                 'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
                 '<sheetViews><sheetView workbookViewId="0"><pane ySplit="%d" topLeftCell="A%d" activePane="bottomLeft" state="frozen"/>'
                 '</sheetView></sheetViews><sheetFormatPr defaultRowHeight="16.5"/><cols>%s</cols><sheetData>%s</sheetData>'
                 '%s%s</worksheet>') % (head_row, head_row + 1, cols_xml, "".join(body),
                                      '<autoFilter ref="A%d:%s%d"/>' % (head_row, last, max(data_end, head_row)) if columns else "", dv_xml)
    name = re.sub(r"[\[\]:*?/\\]", "", sheet or "Sheet1")[:31] or "Sheet1"
    files = {
        "[Content_Types].xml": '<?xml version="1.0" encoding="UTF-8" standalone="yes"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
                               '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
                               '<Default Extension="xml" ContentType="application/xml"/>'
                               '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
                               '<Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
                               '<Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/></Types>',
        "_rels/.rels": '<?xml version="1.0" encoding="UTF-8" standalone="yes"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                       '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/></Relationships>',
        "xl/workbook.xml": '<?xml version="1.0" encoding="UTF-8" standalone="yes"?><workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
                           'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><sheets><sheet name="%s" sheetId="1" r:id="rId1"/></sheets>'
                           '<definedNames><definedName name="_xlnm._FilterDatabase" localSheetId="0" hidden="1">\'%s\'!$A$%d:$%s$%d</definedName></definedNames></workbook>'
                           % (_xml(name), _xml(name).replace("'", "''"), head_row, last, max(data_end, head_row)),
        "xl/_rels/workbook.xml.rels": '<?xml version="1.0" encoding="UTF-8" standalone="yes"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                                      '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>'
                                      '<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/></Relationships>',
        "xl/styles.xml": styles,
        "xl/worksheets/sheet1.xml": sheet_xml,
    }
    if list_xml:          # 隱藏的「選單」工作表（放在最後，匯入只讀第一張工作表）
        files["xl/worksheets/sheet9.xml"] = list_xml
        files["[Content_Types].xml"] = files["[Content_Types].xml"].replace("</Types>", '<Override PartName="/xl/worksheets/sheet9.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/></Types>')
        files["xl/_rels/workbook.xml.rels"] = files["xl/_rels/workbook.xml.rels"].replace("</Relationships>", '<Relationship Id="rId8" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet9.xml"/></Relationships>')
        files["xl/workbook.xml"] = files["xl/workbook.xml"].replace("</sheets>", '<sheet name="選單" sheetId="9" state="hidden" r:id="rId8"/></sheets>')
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for k, v in files.items():
            z.writestr(k, v)
    return buf.getvalue()


def build_csv(columns, data, foot=None):
    """CSV 匯出：UTF-8（含 BOM，Excel 直接開啟中文不亂碼）；金額為不含千分位的數字、百分比為「12.3%」"""
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\r\n")
    w.writerow([c.get("t", "") for c in columns])

    def fv(v, typ):
        if v is None:
            return ""
        if typ == "pct" and isinstance(v, (int, float)) and not isinstance(v, bool):
            return "%.1f%%" % (v * 100)
        if typ in ("money", "int") and isinstance(v, float):
            return int(round(v))
        return v
    for row in list(data) + ([foot] if foot else []):
        w.writerow([fv(row[i] if i < len(row) else None, c.get("type")) for i, c in enumerate(columns)])
    return ("\ufeff" + buf.getvalue()).encode("utf-8")


def add_sheet(xlsx, name, rows):
    """在既有的 xlsx 加上一張純文字工作表（範本的「填寫說明」）；第一列套用標題樣式"""
    zin = zipfile.ZipFile(io.BytesIO(xlsx))
    files = {n: zin.read(n) for n in zin.namelist()}
    body = "".join('<row r="%d">%s</row>' % (i + 1, "".join(
        '<c r="%s%d" t="inlineStr" s="%d"><is><t xml:space="preserve">%s</t></is></c>' % (_col(j), i + 1, 1 if i == 0 else 0, _xml(v))
        for j, v in enumerate(r) if v not in (None, ""))) for i, r in enumerate(rows))
    widths = [max([_width(r[j]) for r in rows if j < len(r) and r[j]] + [6]) + 2 for j in range(max(len(r) for r in rows))]
    files["xl/worksheets/sheet2.xml"] = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><cols>%s</cols><sheetData>%s</sheetData></worksheet>' % (
            "".join('<col min="%d" max="%d" width="%d" customWidth="1"/>' % (j + 1, j + 1, min(w, 70)) for j, w in enumerate(widths)), body)).encode("utf-8")
    ct = files["[Content_Types].xml"].decode("utf-8")
    files["[Content_Types].xml"] = ct.replace("</Types>", '<Override PartName="/xl/worksheets/sheet2.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/></Types>').encode("utf-8")
    rl = files["xl/_rels/workbook.xml.rels"].decode("utf-8")
    files["xl/_rels/workbook.xml.rels"] = rl.replace("</Relationships>", '<Relationship Id="rId9" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet2.xml"/></Relationships>').encode("utf-8")
    wb = files["xl/workbook.xml"].decode("utf-8")
    files["xl/workbook.xml"] = wb.replace("</sheets>", '<sheet name="%s" sheetId="2" r:id="rId9"/></sheets>' % _xml(name)).encode("utf-8")
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for k, v in files.items():
            z.writestr(k, v)
    return buf.getvalue()


# 匯入範本：每個欄位（標題, 是否必填, 說明, 範例）；標題與匯入時辨識的欄位名稱一致
TEMPLATES = {
    "orders": ("已簽約訂單", [
        ("專案編號", "必填", "訂單的專案編號；同一編號可有多筆合約", "P2026-001"),
        ("立案日期", "必填", "西元或民國日期皆可，例：2026/3/15、115/3/15", "2026/03/15"),
        ("客戶名稱", "", "", "○○大學"),
        ("專案名稱", "", "", "校園智慧路燈建置"),
        ("訂單類型", "", "需為選單管理中的訂單類型", ""),
        ("應用領域", "", "需為該年度的應用領域；也可寫「應用領域／第2階」", "智慧園區"),
        ("第2階", "", "可省略", "路燈"),
        ("總金額(未稅)", "必填", "數字，可含千分位", "1,200,000"),
        ("業務", "", "人員管理中的姓名", ""),
        ("備註", "", "", "")]),
    "opps": ("機會案源", [
        ("客戶名稱", "必填", "客戶、專案內容、預估金額至少填一項", "○○科技"),
        ("專案內容", "", "", "智慧杆 PoC"),
        ("訂單類型", "", "", ""),
        ("應用領域", "", "需為該年度的應用領域；也可寫「應用領域／第2階」", "智慧園區"),
        ("第2階", "", "可省略", "智慧杆"),
        ("負責人", "", "人員管理中的姓名", ""),
        ("預估金額(未稅)", "", "0 以上的整數，可含千分位，不可有小數", "500,000"),
        ("預計簽約時間", "", "年月，例：2026/06、115/6", "2026/06"),
        ("成案機率", "", "填 0～100 或 80%；系統依「成案機率等級」自動帶入洽談進度", "80%"),
        ("案源狀態", "", "進行中／未成案（空白＝進行中）", "進行中"),
        ("案件狀態", "", "管理後台「選單管理 → 案件狀態」的項目；空白＝預設值", ""),
        ("案件類型", "", "管理後台「選單管理 → 案件類型」中該應用領域的項目", ""),
        ("案場位置", "", "縣市，例：臺北市（「台」會自動轉為「臺」）", "臺北市"),
        ("轉訂單", "", "已轉訂單／空白（已轉訂單＝已是已簽約訂單，不計入已簽約、預計簽約與洽談中）", ""),
        ("主標單位", "", "", ""),
        ("是否為關係企業", "", "是／否", "否"),
        ("關係企業名稱", "", "", ""),
        ("目前狀態內容說明", "", "", ""),
        ("備註", "", "", "")]),
    "payments": ("收款明細", [
        ("專案編號", "必填", "需為已存在的訂單專案編號", "P2026-001"),
        ("收款日期", "必填", "西元或民國日期", "2026/04/30"),
        ("收款金額", "必填", "數字", "600,000"),
        ("發票號碼", "", "", "AB12345678"),
        ("備註", "", "", "")]),
    "targets": ("目標", [
        ("年度", "必填", "西元或民國年", "2027"),
        ("月份", "必填", "1～12，或填「全年」平均分配到 12 個月（尾差放 12 月）", "全年"),
        ("應用領域", "", "空白或「全公司」＝公司總目標；建議填各應用領域，全公司目標會自動加總", "智慧園區"),
        ("第2階", "", "可省略；須已在該年度應用領域設定建立", "路燈"),
        ("簽約目標", "", "元；標題改成「簽約目標(千元)」時自動乘以 1,000；空白＝不變更", "12,000,000"),
        ("營收目標", "", "同上", "6,000,000")]),
    "staff": ("人員資料", [
        ("中文姓名", "必填", "已存在的姓名會更新資料", "王小明"),
        ("英文姓名", "", "", "Ming Wang"),
        ("所屬部門", "", "", "業務處"),
        ("職稱", "", "", "經理"),
        ("直屬主管", "", "", ""),
        ("公司信箱", "", "", "ming@example.com"),
        ("電話", "", "", ""),
        ("手機", "", "", ""),
        ("狀態", "", "在職／離職（空白＝在職）", "在職"),
        ("備註", "", "", "")]),
}


def live_tree(c):
    """下拉選單用的應用領域樹：第2階只列仍在任一年度設定中、或仍有資料使用者（與前端 liveSubs 相同）"""
    tree = domain_tree(c)
    if not c.execute("SELECT 1 FROM domain_year_meta").fetchone():
        return tree
    ok = {(r[0], r[1]) for r in c.execute("SELECT domain, sub FROM domain_year_items WHERE sub<>''")}
    for t, _ in SUB_TABLES:
        ok |= {(r[0], r[1]) for r in c.execute("SELECT DISTINCT domain, sub_domain FROM %s WHERE COALESCE(sub_domain,'')<>''" % t)}
    return {d: [s for s in subs if (d, s) in ok] for d, subs in tree.items()}


def menu_lists(c):
    """匯入範本與目標匯出的下拉選單來源（依欄位標題）"""
    opt = {}
    for r in c.execute("SELECT category, value FROM options ORDER BY category, sort"):
        opt.setdefault(r["category"], []).append(r["value"])
    tree = live_tree(c)
    staff = [r[0] for r in c.execute("SELECT name_zh FROM staff WHERE COALESCE(status,'active')<>'left' ORDER BY id")]
    lv = prob_levels(c)
    sub = {"dep": "應用領域", "map": tree}
    L = {
        "訂單類型": opt.get("order_type"), "應用領域": list(tree), "第2階": sub,
        "業務": staff, "負責人": staff, "直屬主管": staff,
        "成案機率": [x["pct"] for x in lv],
        "案源狀態": ["進行中", "未成案"], "案件狀態": opt.get("case_status"),
        "案件類型": {"dep": "應用領域", "map": case_type_tree(c)},
        "案場位置": opt.get("site_location"), "主標單位": opt.get("lead_unit"),
        "轉訂單": ["未轉訂單", CONV_DONE], "是否為關係企業": ["是", "否"],
        "狀態": ["在職", "離職"],
        "所屬部門": [r[0] for r in c.execute("SELECT DISTINCT dept FROM staff WHERE COALESCE(dept,'')<>'' ORDER BY dept")],
        "專案編號": [r[0] for r in c.execute("SELECT project_no FROM orders WHERE COALESCE(project_no,'')<>'' GROUP BY project_no ORDER BY MAX(open_date) DESC LIMIT 3000")],
        "月份": list(range(1, 13)) + ["全年"],
    }
    return L


def with_lists(cols, L, skip=()):
    """依標題替欄位加上下拉選單（dep 依同表欄位標題找上層欄）"""
    idx = {c["t"]: i for i, c in enumerate(cols)}
    for c in cols:
        v = L.get(c["t"])
        if not v or c["t"] in skip:
            continue
        if isinstance(v, dict):
            c["dep"] = {"col": idx.get(v["dep"], -1), "map": v["map"]}
        else:
            c["opts"] = v
    return cols


def read_table(data):
    """匯入檔：.xlsx 或 .csv（UTF-8／Big5）皆可；回傳與 read_xlsx 相同的列陣列"""
    if not data:
        raise ApiError("檔案是空的")
    if data[:2] == b"PK":
        return read_xlsx(data)
    if b"\x00" in data[:2048]:
        raise ApiError("請上傳 .xlsx 或 .csv 格式的檔案（不支援舊版 .xls）")
    for enc in ("utf-8-sig", "cp950"):
        try:
            text = data.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    else:
        raise ApiError("無法辨識 CSV 編碼，請另存為「CSV UTF-8」或改用 .xlsx")
    sample = text[:4096]
    delim = "\t" if sample.count("\t") > sample.count(",") else ","
    out = []
    for r in csv.reader(io.StringIO(text), delimiter=delim):
        row = []
        for x in r:
            x = x.strip()
            if not x:
                row.append(None)
                continue
            y = x.replace(",", "")
            if re.fullmatch(r"-?\d+(\.\d+)?", y) and not (len(y) > 1 and y[0] == "0" and "." not in y):
                f = float(y)
                row.append(int(f) if f.is_integer() else f)
            else:
                row.append(x)
        if any(v is not None for v in row):
            out.append(row)
    return out


def send_file_bytes(handler, b, fmt):
    handler.send_response(200)
    handler.send_header("Content-Type", "text/csv; charset=utf-8" if fmt == "csv" else "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    handler.send_header("Content-Length", str(len(b)))
    handler.send_header("Cache-Control", "no-store")
    handler.end_headers()
    handler.wfile.write(b)


# ================================================================ 資料清理
def num(v):
    if v is None or v == "":
        return None
    if isinstance(v, (int, float)):
        return float(v)
    s = str(v).replace(",", "").replace("%", "").strip()
    try:
        return float(s)
    except ValueError:
        return None


def txt(v):
    return (str(v).strip() if v is not None else "") or None


def yes(v):
    return 1 if str(v or "").strip().lower() in ("1", "是", "y", "yes", "true", "v", "✓", "有") else 0


def clean_order(d):
    o = {k: d.get(k) for k in ORDER_FIELDS}
    o["amount"] = num(o["amount"]) or 0
    o["collect_rate"] = num(o["collect_rate"])
    o["collected"] = num(o["collected"])
    if o["collect_rate"] is not None and o["collect_rate"] > 1:
        o["collect_rate"] = o["collect_rate"] / 100
    if o["collected"] is None:
        o["collected"] = round(o["amount"] * o["collect_rate"]) if o["collect_rate"] is not None else 0
    for k in ("order_type", "domain", "sub_domain", "open_date", "project_no", "customer", "project_name", "sales", "note"):
        o[k] = txt(o[k])
    return o


def int_amount(v, label):
    """金額須為 0 以上的整數（可含千分位）；空白＝0。"""
    if v is None or v == "":
        return 0
    if isinstance(v, bool):
        raise ApiError("%s 必須是整數數字" % label)
    if isinstance(v, (int, float)):
        f = float(v)
    else:
        s = str(v).replace(",", "").replace("，", "").strip()
        if s == "":
            return 0
        if not re.fullmatch(r"[+-]?\d+(\.\d+)?", s):
            raise ApiError("%s 必須是整數數字（目前為「%s」）" % (label, v))
        f = float(s)
    if f != int(f):
        raise ApiError("%s 必須是整數，不可有小數（目前為 %s）" % (label, v))
    if f < 0:
        raise ApiError("%s 不可為負數" % label)
    return int(f)


def clean_opp(d):
    o = {k: d.get(k) for k in OPP_FIELDS}
    o["est_amount"] = int_amount(o["est_amount"], "預估金額（未稅）")
    o["est_amount_tax"] = round(o["est_amount"] * 1.05)      # 含稅一律由未稅 × 1.05 自動計算，不接受手動輸入
    p = num(o["probability"])
    if p is not None and p > 1:
        p = p / 100
    o["probability"] = p
    o["affiliate"] = 1 if o["affiliate"] in (1, True) else yes(o["affiliate"])
    for k in ("order_type", "domain", "sub_domain", "owner", "customer", "content", "expected_month",
              "stage", "status_note", "lead_unit", "affiliate_name", "note", "case_status", "site_location", "case_type"):
        o[k] = txt(o[k])
    if not o["affiliate"]:
        o["affiliate_name"] = None
    o["status"] = opp_status(o["status"])
    o["site_location"] = site_norm(o["site_location"])
    o["conv_status"] = conv_norm(o.get("conv_status"))
    return o


CONV_DONE = "已轉訂單"


def conv_norm(v):
    """轉訂單：「已轉訂單」或空白（未轉訂單）；匯入可寫 是／已轉／Y"""
    v = txt(v)
    if not v or "未" in v or v in ("否", "N", "n", "0"):
        return None
    return CONV_DONE if ("已轉" in v or v in ("是", "Y", "y", "1", "轉訂單")) else None


def opp_def(c, o):
    """案件狀態空白時帶入管理後台設定的預設值。"""
    if not o.get("case_status"):
        o["case_status"] = case_status_default(c) or None
    return o


OPP_STATUSES = ("進行中", "未成案")


def opp_status(v):
    """案源狀態：進行中／未成案（未成案不列入預計簽約與機會案源金額）"""
    v = txt(v)
    if v and any(k in v for k in ("未成案", "失敗", "流標", "未得標", "取消", "放棄", "lost", "Lost", "LOST")):
        return "未成案"
    return "進行中"


def clean_log(d):
    dt = txt(d.get("log_date")) or today_str()
    if not re.match(r"^\d{4}-\d{2}-\d{2}$", dt):
        raise ApiError("日期格式錯誤")
    content = txt(d.get("content"))
    if not content:
        raise ApiError("請填寫處理進度內容")
    if len(content) > 2000 or len(txt(d.get("next_action")) or "") > 1000:
        raise ApiError("內容過長")
    return {"log_date": dt, "content": content, "next_action": txt(d.get("next_action"))}


def clean_payment(d):
    o = {k: d.get(k) for k in PAY_FIELDS}
    try:
        o["order_id"] = int(o["order_id"])
    except (TypeError, ValueError):
        raise ApiError("請選擇對應的訂單")
    o["amount"] = num(o["amount"])
    if not o["amount"]:
        raise ApiError("收款金額為必填，且不可為 0（折讓、退款可填負數）")
    o["pay_date"] = excel_date(o["pay_date"])
    if not o["pay_date"]:
        raise ApiError("收款日期為必填")
    o["invoice_no"] = txt(o["invoice_no"])
    o["note"] = txt(o["note"])
    return o


def sync_collected(c, order_id=None):
    where, args = ("WHERE id=?", (order_id,)) if order_id else ("", ())
    c.execute("""UPDATE orders SET
        collected = (SELECT COALESCE(SUM(amount),0) FROM payments p WHERE p.order_id = orders.id),
        collect_rate = CASE WHEN amount > 0 THEN
            (SELECT COALESCE(SUM(amount),0) FROM payments p WHERE p.order_id = orders.id) / amount END
        %s""" % where, args)


def check_order(c, o, rid=None):
    if not o["project_no"]:
        raise ApiError("專案編號為必填")
    if not o["open_date"]:
        raise ApiError("立案日期為必填")
    # 同一專案（合約）可有多筆訂單，專案編號允許重複；只擋「內容完全相同」的重複資料
    if same_order(c, o, rid):
        raise ApiError("已有一筆專案編號、客戶、專案名稱、立案日期、金額完全相同的訂單，請確認是否重複輸入")


def same_order(c, o, rid=None):
    return c.execute("""SELECT id FROM orders WHERE COALESCE(project_no,'')=? AND COALESCE(customer,'')=?
                        AND COALESCE(project_name,'')=? AND open_date=? AND amount=? AND id<>?""",
                     (o["project_no"] or "", o["customer"] or "", o["project_name"] or "", o["open_date"],
                      o["amount"] or 0, rid or -1)).fetchone()


def insert(c, table, fields, o, extra=None):
    extra = extra or {}
    keys = fields + list(extra) + ["created_at", "updated_at"]
    vals = [o[k] for k in fields] + list(extra.values()) + [now(), now()]
    return c.execute("INSERT INTO %s(%s) VALUES(%s)" % (table, ",".join(keys), ",".join("?" * len(keys))), vals).lastrowid


def update(c, table, fields, o, rid):
    c.execute("UPDATE %s SET %s, updated_at=? WHERE id=?" % (table, ",".join(k + "=?" for k in fields)),
              [o[k] for k in fields] + [now(), rid])



# ================================================================ 批次設定
BATCH_CFG = {
    "orders": {"table": "orders", "page": "orders", "name": "訂單", "date": "open_date",
               "fields": ["order_type", "domain", "sub_domain", "sales"]},
    "payments": {"table": "payments", "page": "payments", "name": "收款", "date": None,
                 "fields": ["pay_date", "note"]},
    "opportunities": {"table": "opportunities", "page": "opps", "name": "機會案源", "date": "expected_month",
                      "fields": ["order_type", "domain", "sub_domain", "case_type", "site_location", "affiliate", "affiliate_name",
                                 "expected_month", "probability", "status", "conv_status", "case_status", "owner", "lead_unit"]},
}
BATCH_LABELS = {"order_type": "訂單類型", "domain": "應用領域", "sub_domain": "第2階", "sales": "業務", "pay_date": "收款日期",
                "note": "備註", "case_type": "案件類型", "site_location": "案場位置", "affiliate": "關係企業",
                "affiliate_name": "關係企業名稱", "expected_month": "預計簽約時間", "probability": "成案機率", "status": "案源狀態",
                "conv_status": "轉訂單", "case_status": "案件狀態", "owner": "負責人", "lead_unit": "主標單位"}
# 衝突／異常：代碼 → (標題, 說明, 可選處理方式)；未指定處理方式時一律略過
BATCH_ISSUES = {
    "dom_year": ("應用領域不在該年度的設定中", "依資料所屬年度（訂單看立案日期、案源看預計簽約時間），所設定的應用領域不在管理後台該年度的應用領域清單內。",
                 [("apply", "仍套用（統計時列為「未列入年度」）"), ("skip", "略過這些筆")]),
    "sub_mismatch": ("第2階不屬於該應用領域", "這些資料原本（或設定）的第2階，不在新的應用領域（該年度）的第2階清單中。",
                     [("clear", "清除第2階後套用"), ("apply", "仍保留原第2階"), ("skip", "略過這些筆")]),
    "case_mismatch": ("案件類型不屬於該應用領域", "這些資料的案件類型，不在新應用領域的案件類型清單中。",
                      [("clear", "清除案件類型後套用"), ("apply", "仍保留原案件類型"), ("skip", "略過這些筆")]),
    "staff_unknown": ("人員不在人員資料或已離職", "設定的人員不在「人員管理」的在職名單中。",
                      [("apply", "仍套用"), ("skip", "略過這些筆")]),
    "done_level": ("成案機率為「已成案標註」等級", "此等級的案源只做標註、不計入任何統計；實際成案需另建已簽約訂單（批次設定不會自動建立訂單）。",
                   [("apply", "仍套用"), ("skip", "略過這些筆")]),
    "conv_locked": ("由系統轉入訂單的案源不可改為未轉訂單", "這些案源是用「轉為已簽約訂單」建立的訂單，訂單仍存在時固定為已轉訂單。",
                    [("keep", "轉訂單維持「已轉訂單」，其他欄位照常更新"), ("skip", "略過這些筆")]),
    "pay_before_open": ("收款日期早於訂單立案日期", "設定的收款日期早於所屬訂單的立案日期。",
                        [("apply", "仍套用"), ("skip", "略過這些筆")]),
}


def batch_label(res, r):
    if res == "orders":
        return "%s｜%s" % (r["project_no"] or "—", r["customer"] or "")
    if res == "payments":
        return "%s｜%s｜%s" % (r["pay_date"] or "—", r["project_no"] or "—", r["customer"] or "")
    return "%s｜%s" % (r["customer"] or "—", (r["content"] or "")[:30])


def batch_val_text(k, v):
    if v in (None, ""):
        return "（空白）"
    if k == "affiliate":
        return "是" if v else "否"
    if k == "probability":
        return "%d%%" % round(float(v) * 100)
    return str(v)


def batch_run(c, user, scope, res, body, need_page):
    """批次設定：dry=True 只檢查並回傳衝突；否則依 resolve 處理衝突後寫入（同一交易）"""
    cfg = BATCH_CFG.get(res)
    if not cfg:
        raise ApiError("not found", 404)
    need_page(cfg["page"], "edit")
    ids = body.get("ids") or []
    if not isinstance(ids, list) or not ids:
        raise ApiError("請先勾選要批次設定的資料")
    if len(ids) > 5000:
        raise ApiError("一次最多 5,000 筆")
    sv = body.get("set") or {}
    if not isinstance(sv, dict) or not sv:
        raise ApiError("請至少勾選一個要設定的欄位")
    bad = [k for k in sv if k not in cfg["fields"]]
    if bad:
        raise ApiError("不可批次設定的欄位：%s" % "、".join(bad))
    dry, resolve = bool(body.get("dry")), body.get("resolve") or {}
    staff_ok = {r[0] for r in c.execute("SELECT name_zh FROM staff WHERE status!='left'")}
    ct_tree, all_tree = case_type_tree(c), domain_tree(c)
    out = {"total": len(ids), "change": 0, "unchanged": 0, "errors": [], "issues": {}, "updated": 0, "skipped": 0}
    dom_keys = {"domain", "sub_domain", cfg["date"]} & set(sv)
    for rid in ids:
        try:
            rid = int(rid)
        except (TypeError, ValueError):
            continue
        if res == "payments":
            r = c.execute("""SELECT p.*, o.project_no, o.customer, o.domain, o.sub_domain, o.open_date
                             FROM payments p JOIN orders o ON o.id=p.order_id WHERE p.id=?""", (rid,)).fetchone()
        else:
            r = c.execute("SELECT * FROM %s WHERE id=?" % cfg["table"], (rid,)).fetchone()
        if not r:
            out["errors"].append({"id": rid, "label": "#%d" % rid, "msg": "資料已不存在"})
            continue
        r, lbl = dict(r), batch_label(res, r)
        try:
            need_dom(scope, r["domain"], "edit", c, r["sub_domain"], r["open_date"] if res != "opportunities" else r["expected_month"])
            new = dict(r)
            new.update(sv)
            if res == "orders":
                o = fix_dom(c, clean_order(new))
                fields = EDIT_FIELDS
            elif res == "payments":
                o = clean_payment(new)
                fields = PAY_FIELDS
            else:
                o = fix_dom(c, clean_opp(new))
                if "probability" in sv:                       # 洽談進度＝成案機率等級名稱
                    lv = level_of(c, o["probability"]) if o["probability"] is not None else None
                    o["stage"] = level_label(lv) if lv else None
                fields = OPP_FIELDS
        except ApiError as e:
            out["errors"].append({"id": rid, "label": lbl, "msg": e.msg if hasattr(e, "msg") else str(e)})
            continue
        if all((o.get(k) or None) == (r.get(k) or None) for k in fields):
            out["unchanged"] += 1
            continue
        found = []                                            # 本筆的衝突代碼
        if res != "payments" and dom_keys:
            y = year_of(o[cfg["date"]])
            tree = domain_tree_year(c, y)
            if o["domain"] and o["domain"] not in tree:
                found.append(("dom_year", "%s 年度未設定「%s」" % (y, o["domain"])))
            subs = tree.get(o["domain"]) if o["domain"] in tree else all_tree.get(o["domain"], [])
            if o["sub_domain"] and o["sub_domain"] not in (subs or []):
                found.append(("sub_mismatch", "第2階「%s」不在「%s」（%s 年度）底下" % (o["sub_domain"], o["domain"] or "未填", y)))
        if res == "opportunities":
            if ({"domain", "case_type"} & set(sv)) and o["case_type"] and o["case_type"] not in ct_tree.get(o["domain"], []):
                found.append(("case_mismatch", "案件類型「%s」不在「%s」的清單中" % (o["case_type"], o["domain"] or "未填")))
            if "probability" in sv and o["probability"] is not None and not r["converted_order_id"] and o["conv_status"] != CONV_DONE:
                lv = level_of(c, o["probability"])
                if lv and lv["mode"] == "done":
                    found.append(("done_level", "成案機率 %s" % level_label(lv)))
            if "conv_status" in sv and r["converted_order_id"] and o["conv_status"] != CONV_DONE:
                found.append(("conv_locked", "已由系統轉為訂單"))
        for k in ("owner", "sales"):
            if k in sv and o.get(k) and o[k] not in staff_ok:
                found.append(("staff_unknown", "%s「%s」" % (BATCH_LABELS[k], o[k])))
        if res == "payments" and "pay_date" in sv and r["open_date"] and o["pay_date"] and o["pay_date"] < r["open_date"]:
            found.append(("pay_before_open", "收款 %s／立案 %s" % (o["pay_date"], r["open_date"])))
        skip = False
        for code, msg in found:
            g = out["issues"].setdefault(code, {"code": code, "title": BATCH_ISSUES[code][0], "desc": BATCH_ISSUES[code][1],
                                                "options": [{"k": a, "t": t} for a, t in BATCH_ISSUES[code][2]], "items": []})
            g["items"].append({"id": rid, "label": lbl, "msg": msg})
            act = resolve.get(code, "skip")
            if act == "skip" or act not in [a for a, _ in BATCH_ISSUES[code][2]]:
                skip = True
            elif act == "clear":
                o["sub_domain" if code == "sub_mismatch" else "case_type"] = None
            elif act == "keep":
                o["conv_status"] = CONV_DONE
        if res != "payments":
            try:
                need_dom(scope, o["domain"], "edit", c, o["sub_domain"], o[cfg["date"]])
                if res == "orders":
                    check_order(c, o, rid)
            except ApiError as e:
                out["errors"].append({"id": rid, "label": lbl, "msg": e.msg if hasattr(e, "msg") else str(e)})
                continue
        out["change"] += 1
        if dry:
            continue
        if skip:
            out["skipped"] += 1
            continue
        if res == "opportunities" and r["converted_order_id"]:
            o["conv_status"] = CONV_DONE
        update(c, cfg["table"], fields, o, rid)
        out["updated"] += 1
        diff = "；".join("%s：%s → %s" % (BATCH_LABELS.get(k, k), batch_val_text(k, r.get(k)), batch_val_text(k, o.get(k)))
                        for k in fields if (o.get(k) or None) != (r.get(k) or None) and k in BATCH_LABELS)
        audit(c, user, "批次修改" + cfg["name"], lbl, diff,
              rec=(cfg["table"], rid, r.get("order_id") if res == "payments" else None),
              changes=chg_list([k for k in fields if k in BATCH_LABELS], r, o))
    out["issues"] = list(out["issues"].values())
    if not dry:
        audit(c, user, "批次設定", cfg["name"], "設定：%s；勾選 %d 筆，更新 %d 筆，略過 %d 筆，未變動 %d 筆，無法處理 %d 筆" % (
            "、".join("%s＝%s" % (BATCH_LABELS.get(k, k), batch_val_text(k, v)) for k, v in sv.items()),
            out["total"], out["updated"], out["skipped"], out["unchanged"], len(out["errors"])))
    return out


# ================================================================ 管理後台異動影響清單
# 管理後台的設定異動（選單、應用領域年度設定、案件類型、成案機率等級、人員）若會改到既有訂單／案源，
# 前端先以 X-Impact: preview 試跑（同一交易執行後比對差異再還原），列出受影響資料；正式執行時可指定逐筆保留原值。
IMPACT_TABLES = {"orders": "已簽約訂單", "opportunities": "機會案源"}
IMPACT_LABELS = dict(BATCH_LABELS, stage="洽談進度", project_no="專案編號", customer="客戶", project_name="專案名稱",
                     open_date="立案日期", content="專案內容", status_note="目前狀態內容說明")


def impact_snap(c):
    out = {t: {r["id"]: dict(r) for r in c.execute("SELECT * FROM %s" % t)} for t in IMPACT_TABLES}
    out["_targets"] = set(tuple(r) for r in c.execute("SELECT * FROM domain_targets"))
    return out


def impact_label(t, r):
    if t == "orders":
        return "%s｜%s｜%s" % (r.get("project_no") or "—", r.get("customer") or "", r.get("project_name") or "")
    return "%s｜%s" % (r.get("customer") or "—", (r.get("content") or "")[:40])


def impact_diff(before, after):
    rows = []
    for t in IMPACT_TABLES:
        for rid, a in after[t].items():
            b = before[t].get(rid)
            if not b:
                continue
            ch = [{"col": k, "label": IMPACT_LABELS.get(k, k), "old": b[k], "new": a[k]}
                  for k in a if k not in ("updated_at",) and (a[k] or None) != (b.get(k) or None)]
            if ch:
                rows.append({"table": t, "table_name": IMPACT_TABLES[t], "id": rid, "label": impact_label(t, b), "changes": ch})
    tg = len(before["_targets"] - after["_targets"]) + len(after["_targets"] - before["_targets"])
    return rows, tg

# ================================================================ xlsx 讀取（內建模組）
NS = {"m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
RNS = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id"


def col_index(ref):
    n = 0
    for ch in re.match(r"[A-Z]+", ref).group(0):
        n = n * 26 + ord(ch) - 64
    return n - 1


def read_xlsx(data, sheet=0):
    z = zipfile.ZipFile(io.BytesIO(data))
    shared = []
    if "xl/sharedStrings.xml" in z.namelist():
        for si in ET.fromstring(z.read("xl/sharedStrings.xml")).findall("m:si", NS):
            shared.append("".join(t.text or "" for t in si.iter("{%s}t" % NS["m"])))
    shs = ET.fromstring(z.read("xl/workbook.xml")).findall("m:sheets/m:sheet", NS)
    rid = shs[min(max(int(sheet or 0), 0), len(shs) - 1)].get(RNS)
    target = next(r.get("Target") for r in ET.fromstring(z.read("xl/_rels/workbook.xml.rels")) if r.get("Id") == rid)
    path = target.lstrip("/") if target.startswith("/") else "xl/" + target
    out = []
    for row in ET.fromstring(z.read(path)).iter("{%s}row" % NS["m"]):
        vals = {}
        for cell in row.findall("m:c", NS):
            t, v = cell.get("t"), cell.find("m:v", NS)
            if t == "s" and v is not None:
                val = shared[int(v.text)]
            elif t == "inlineStr":
                val = "".join(x.text or "" for x in cell.iter("{%s}t" % NS["m"]))
            elif v is not None:
                val = v.text
                if t not in ("str", "e", "b"):
                    try:
                        f = float(val)
                        val = int(f) if f.is_integer() else f
                    except ValueError:
                        pass
            else:
                val = None
            vals[col_index(cell.get("r"))] = val
        if vals:
            out.append([vals.get(i) for i in range(max(vals) + 1)])
    return out


def excel_date(v):
    if v is None or v == "":
        return None
    if isinstance(v, (int, float)):
        return (datetime.date(1899, 12, 30) + datetime.timedelta(days=int(v))).isoformat()
    s = str(v).strip()
    m = re.match(r"(\d{2,4})[/\-.年](\d{1,2})[/\-.月](\d{1,2})", s)
    if m:
        y = int(m.group(1))
        y = y + 1911 if y < 1911 else y
        return "%04d-%02d-%02d" % (y, int(m.group(2)), int(m.group(3)))
    return s


def to_month(v):
    if v is None or v == "":
        return None
    if isinstance(v, (int, float)) and v > 1000:
        d = datetime.date(1899, 12, 30) + datetime.timedelta(days=int(v))
        return "%04d-%02d" % (d.year, d.month)
    m = re.match(r"(\d{2,4})\D+(\d{1,2})", re.sub(r"\s", "", str(v)))
    if m:
        y = int(m.group(1))
        y = y + 1911 if y < 1911 else y
        return "%04d-%02d" % (y, int(m.group(2)))
    return None


def norm(h):
    return re.sub(r"\s|\(|\)|（|）", "", str(h or ""))


SUB_HEADS = {"第2階": "sub_domain", "應用領域第2階": "sub_domain", "第二階": "sub_domain", "應用領域第二階": "sub_domain",
             "子領域": "sub_domain", "細項": "sub_domain"}
ORDER_MAP = {**SUB_HEADS, "訂單類型": "order_type", "應用領域": "domain", "立案日期": "open_date", "專案編號": "project_no",
             "客戶名稱": "customer", "客戶": "customer", "專案名稱": "project_name", "總金額未稅": "amount",
             "收款達成率": "collect_rate", "收款金額": "collected", "業務": "sales", "備註": "note"}
OPP_MAP = {**SUB_HEADS, "訂單類型": "order_type", "應用領域": "domain", "負責人": "owner", "客戶": "customer",
           "客戶名稱": "customer", "專案內容或名稱": "content", "專案內容": "content", "專案名稱": "content",
           "預估金額未稅": "est_amount", "預估金額含稅": "est_amount_tax", "預計簽約時間": "expected_month",
           "成案機率": "probability", "洽談進度": "stage", "進度比例": "stage_ratio",
           "目前狀態內容說明": "status_note", "主標單位": "lead_unit", "備註": "note",
           "關係企業": "affiliate", "是否為關係企業": "affiliate", "關係企業相關": "affiliate",
           "關係企業名稱": "affiliate_name", "案源狀態": "status", "狀態": "status", "案件狀態": "case_status",
           "案件類型": "case_type", "案場位置": "site_location", "案場縣市": "site_location", "縣市": "site_location",
           "轉訂單": "conv_status", "是否已轉訂單": "conv_status"}
# v0.60 起人員不再設定角色（每個人都可擔任任何角色，實際角色在專案管理的專案成員設定）；staff.roles 欄位保留舊資料、不再讀寫
STAFF_FIELDS = ["name_zh", "name_en", "dept", "title", "manager", "email", "phone", "mobile", "status", "note"]
STAFF_MAP = {"中文姓名": "name_zh", "姓名": "name_zh", "英文姓名": "name_en", "英文名": "name_en", "英文名稱": "name_en",
             "所屬部門": "dept", "部門": "dept", "職稱": "title", "直屬主管": "manager", "主管": "manager",
             "Email": "email", "email": "email", "電子郵件": "email", "公司信箱": "email", "電話": "phone", "電話／分機": "phone",
             "分機": "ext", "手機": "mobile", "狀態": "status", "備註": "note"}
STAFF_USES = [("orders", "sales", "已簽約訂單（業務）"), ("opportunities", "owner", "機會案源（負責人）")]


def staff_text(o):
    return "英文姓名：%s；部門：%s；職稱：%s；直屬主管：%s；狀態：%s" % (
        o["name_en"] or "—", o["dept"] or "—", o["title"] or "—", o["manager"] or "—",
        "離職" if o["status"] == "left" else "在職")


def clean_staff(c, d):
    o = {k: d.get(k) for k in STAFF_FIELDS}
    for k in ("name_zh", "name_en", "dept", "title", "manager", "email", "phone", "mobile", "note"):
        o[k] = txt(o[k])
    if o["name_en"]:
        o["name_en"] = unicodedata.normalize("NFKC", o["name_en"])      # 全形英數轉半形
    if o["email"]:
        o["email"] = o["email"].lower()
    if d.get("ext") not in (None, ""):                                  # 匯入時「電話」＋「分機」合併
        ext = str(d["ext"]).strip().lstrip("#")
        o["phone"] = "%s #%s" % (o["phone"], ext) if o["phone"] else "#" + ext
    if not o["name_zh"] or len(o["name_zh"]) > 30:
        raise ApiError("中文姓名必填，且不超過 30 字")
    st = (o["status"] or "active")
    o["status"] = "left" if st in ("left", "離職", "停用") else "active"
    if o["email"] and not EMAIL_RE.match(o["email"]):
        raise ApiError("Email 格式不正確")
    return o


PAY_MAP = {"客戶名稱": "customer", "客戶": "customer", "專案名稱": "project_name", "專案編號": "project_no", "收款日期": "pay_date", "日期": "pay_date", "收款金額": "amount",
           "金額": "amount", "發票號碼": "invoice_no", "發票": "invoice_no", "備註": "note"}


TARGET_DOMAIN_ALIASES = {"機電與樓宇智慧化": "智慧樓宇與機電", "研發處科專案": "科專與平台應用", "科專": "科專與平台應用"}


def import_targets(c, data, add_subs=False):
    """目標匯入：欄位 年度、月份（1-12 或「全年」）、應用領域（空白或「全公司」＝公司總目標）、第2階（可省略）、簽約目標、營收目標。
    標題含「千元」時自動乘以 1,000；儲存格空白表示不變更；「全年」會平均分配到 12 個月（尾差放 12 月）。"""
    table = read_table(data)
    hdr_row = next((i for i, r in enumerate(table) if any(norm(h) in ("年度", "月份") for h in r)), None)
    if hdr_row is None:
        raise ApiError("找不到標題列（需含「年度」「月份」「應用領域」「簽約目標」「營收目標」）")
    heads = [norm(h) for h in table[hdr_row]]
    idx, scale = {}, {}
    for i, h in enumerate(heads):
        for key, names in (("sub", tuple(SUB_HEADS)), ("year", ("年度", "年")), ("month", ("月份", "月")),
                           ("domain", ("應用領域", "領域")), ("sign", ("簽約目標",)), ("rev", ("營收目標",))):
            if any(h == n or h.startswith(n) for n in names):
                if key not in idx:
                    idx[key] = i
                    scale[key] = 1000 if "千" in h else (10000 if "萬" in h else 1)
                break
    if "year" not in idx or "month" not in idx or not ({"sign", "rev"} & set(idx)):
        raise ApiError("欄位不足：需有「年度」「月份」，以及「簽約目標」或「營收目標」")
    tree = domain_tree(c)
    cells, errors, years, missing, added = 0, [], set(), {}, []
    for ln, r in enumerate(table[hdr_row + 1:], start=hdr_row + 2):
        g = lambda k: r[idx[k]] if k in idx and idx[k] < len(r) else None  # noqa: E731
        if all(g(k) in (None, "") for k in idx):
            continue
        try:
            y = int(num(g("year")))
            y = y + 1911 if y < 1911 else y
        except (TypeError, ValueError):
            errors.append("第 %d 列：年度不正確" % ln)
            continue
        mv = str(g("month") or "").strip().replace("月", "")
        months = list(range(1, 13)) if mv in ("全年", "年度", "") else ([int(num(mv))] if num(mv) and 1 <= num(mv) <= 12 else [])
        if not months:
            errors.append("第 %d 列：月份需為 1～12 或「全年」" % ln)
            continue
        dom = txt(g("domain"))
        dom = TARGET_DOMAIN_ALIASES.get(dom, dom)
        sub = None
        if dom in (None, "全公司", "公司", "合計", "累積金額"):
            dom = None
        else:
            dom, sub = split_dom(c, dom, g("sub"))
            ty = domain_tree_year(c, y)
            if dom in tree and dom not in ty:
                errors.append("第 %d 列：「%s」未列入 %s 年度的應用領域，請先到管理後台 → 選單管理 → 年度應用領域設定啟用" % (ln, dom, y))
                continue
            if dom not in tree:
                errors.append("第 %d 列：應用領域「%s」不在選單中" % (ln, dom))
                continue
            if sub and sub not in tree[dom]:
                if add_subs and SUB_SEP not in sub and len(sub) <= 50:        # 管理者確認後自動新增第2階
                    c.execute("INSERT OR IGNORE INTO domain_subs VALUES(?,?,?)", (dom, sub, len(tree[dom])))
                    tree[dom].append(sub)
                    added.append(dom + SUB_SEP + sub)
                    if year_has(c, y):
                        c.execute("INSERT OR IGNORE INTO domain_year_items VALUES(?,?,?,?)", (y, dom, sub, 999))
                else:
                    missing.setdefault(dom + SUB_SEP + sub, []).append(ln)
                    continue
            elif sub and sub not in ty.get(dom, []):
                errors.append("第 %d 列：「%s%s%s」未列入 %s 年度的應用領域，請先到年度應用領域設定啟用" % (ln, dom, SUB_SEP, sub, y))
                continue
        vals = {}
        for k in ("sign", "rev"):
            v = num(g(k))
            if v is not None:
                total = v * scale.get(k, 1)
                if len(months) == 12:
                    each = round(total / 12)
                    vals[k] = {m: (each if m < 12 else total - each * 11) for m in months}
                else:
                    vals[k] = {months[0]: total}
        for m in months:
            if dom is None:
                c.execute("INSERT OR IGNORE INTO targets(year, month) VALUES(?,?)", (y, m))
                tbl, where, args = "targets", "year=? AND month=?", (y, m)
            else:
                c.execute("INSERT OR IGNORE INTO domain_targets(year, domain, sub_domain, month) VALUES(?,?,?,?)", (y, dom, sub or "", m))
                tbl, where, args = "domain_targets", "year=? AND domain=? AND sub_domain=? AND month=?", (y, dom, sub or "", m)
            for k, col in (("sign", "sign_target"), ("rev", "revenue_target")):
                if k in vals:
                    c.execute("UPDATE %s SET %s=? WHERE %s" % (tbl, col, where), (vals[k][m],) + args)
            cells += 1
        years.add(y)
    for k, lns in missing.items():
        errors.insert(0, "第2階「%s」尚未在選單中建立（第 %s 列，共 %d 列）" % (
            k, "、".join(map(str, lns[:6])) + ("…" if len(lns) > 6 else ""), len(lns)))
    return {"cells": cells, "years": sorted(years), "errors": errors[:15], "missing_subs": list(missing), "added_subs": added}


# ---------- 資料轉換：依比對欄位更新既有資料時可用的比對欄位（範本標題, 欄位）
CONV_KINDS = ("orders", "opps", "payments")
CONV_KEYS = {
    "orders": [("專案編號", "project_no"), ("客戶名稱", "customer"), ("專案名稱", "project_name"), ("立案日期", "open_date")],
    "opps": [("客戶名稱", "customer"), ("專案內容", "content"), ("負責人", "owner"), ("預計簽約時間", "expected_month")],
    "payments": [("專案編號", "project_no"), ("收款日期", "pay_date"), ("收款金額", "amount"), ("發票號碼", "invoice_no")],
}
CONV_LABELS = dict(IMPACT_LABELS, amount="金額", est_amount="預估金額(未稅)", est_amount_tax="預估金額(含稅)", pay_date="收款日期",
                   invoice_no="發票號碼", sales="業務", note="備註", order_type="訂單類型")
CHG_LABELS = dict(CONV_LABELS, amount="金額(未稅)", order_id="所屬訂單", log_date="日期", next_action="下一步",
                  converted_order_id="轉入訂單")
LOG_FIELDS = ["log_date", "content", "next_action"]


def conv_val_text(k, v):
    if k in ("amount", "est_amount", "est_amount_tax") and v not in (None, ""):
        return fmt_num(v)
    return batch_val_text(k, v)


def conv_row_label(kind, o):
    if kind == "orders":
        return "%s｜%s" % (o.get("project_no") or "—", o.get("customer") or "")
    if kind == "payments":
        return "%s｜%s｜%s" % (o.get("project_no") or "—", o.get("pay_date") or "", fmt_num(o.get("amount")))
    return "%s｜%s" % (o.get("customer") or "—", (o.get("content") or "")[:30])


def fmt_num(v):
    try:
        return "{:,.0f}".format(float(v))
    except (TypeError, ValueError):
        return str(v or "")


def conv_match(c, kind, keys, vals):
    """依比對欄位找既有資料，回傳 id 清單；比對欄位全部空白時回傳 None"""
    if not keys or all(vals.get(k) in (None, "") for k in keys):
        return None
    conds, args = [], []
    for k in keys:
        v = vals.get(k)
        if kind == "payments":
            col = "o.project_no" if k == "project_no" else "p." + k
        else:
            col = k
        if k == "amount":
            conds.append("ABS(COALESCE(%s,0) - ?) < 0.5" % col)
            args.append(num(v) or 0)
        else:
            conds.append("COALESCE(%s,'') = ?" % col)
            args.append("" if v is None else str(v))
    if kind == "payments":
        q = "SELECT p.id FROM payments p JOIN orders o ON o.id=p.order_id WHERE " + " AND ".join(conds)
    else:
        q = "SELECT id FROM %s WHERE %s" % ("orders" if kind == "orders" else "opportunities", " AND ".join(conds))
    return [r[0] for r in c.execute(q, args).fetchall()]


def conv_update(c, kind, rid, d, scope, user):
    """以匯入列更新既有資料：只更新有對應且非空白的欄位（空白＝不變更）。回傳 (變更清單, 標籤)"""
    present = {k for k, v in d.items() if v not in (None, "")}
    if kind == "orders":
        r = dict(c.execute("SELECT * FROM orders WHERE id=?", (rid,)).fetchone())
        need_dom(scope, r["domain"], "edit", c, r["sub_domain"], r["open_date"])
        new = dict(r)
        for k in present & set(EDIT_FIELDS):
            new[k] = d[k]
        if "domain" in present and "sub_domain" not in present and split_dom(c, d["domain"])[0] != r["domain"]:
            new["sub_domain"] = None                                    # 換了應用領域、來源沒有第2階：清除舊第2階
        o = fix_dom(c, clean_order(new))
        need_dom(scope, o["domain"], "edit", c, o["sub_domain"], o["open_date"])
        check_order(c, o, rid)
        fields, table = EDIT_FIELDS, "orders"
    elif kind == "payments":
        r = dict(c.execute("""SELECT p.*, o.project_no, o.customer, o.domain, o.sub_domain, o.open_date
                              FROM payments p JOIN orders o ON o.id=p.order_id WHERE p.id=?""", (rid,)).fetchone())
        need_dom(scope, r["domain"], "edit", c, r["sub_domain"], r["open_date"])
        new = dict(r)
        for k in present & {"pay_date", "amount", "invoice_no", "note"}:
            new[k] = d[k]
        o = clean_payment(new)
        o.update({k: r[k] for k in ("project_no", "customer")})
        fields, table = PAY_FIELDS, "payments"
    else:
        r = dict(c.execute("SELECT * FROM opportunities WHERE id=?", (rid,)).fetchone())
        need_dom(scope, r["domain"], "edit", c, r["sub_domain"], r["expected_month"])
        new = dict(r)
        for k in present & (set(OPP_FIELDS) - {"est_amount_tax"}):
            new[k] = d[k]
        if "domain" in present and "sub_domain" not in present and split_dom(c, d["domain"])[0] != r["domain"]:
            new["sub_domain"] = None
        o = fix_dom(c, clean_opp(new))
        if "probability" in present and "stage" not in present:     # 洽談進度＝成案機率等級（與表單、匯入相同）
            lv = level_of(c, o["probability"]) if o["probability"] is not None else None
            o["stage"] = level_label(lv) if lv else o["stage"]
        if r.get("converted_order_id"):                              # 系統轉入訂單的案源固定為已轉訂單
            o["conv_status"] = CONV_DONE
        need_dom(scope, o["domain"], "edit", c, o["sub_domain"], o["expected_month"])
        fields, table = OPP_FIELDS, "opportunities"
    changes = [{"col": k, "label": CONV_LABELS.get(k, k), "old": conv_val_text(k, r.get(k)), "new": conv_val_text(k, o.get(k))}
               for k in fields if k not in ("order_id",) and (o.get(k) or None) != (r.get(k) or None)
               and not (k in ("amount", "est_amount", "est_amount_tax", "probability") and num(o.get(k)) == num(r.get(k)))]
    lbl = conv_row_label(kind, dict(r, **{k: o.get(k) for k in ("pay_date", "amount")}) if kind == "payments" else o)
    if changes:
        update(c, table, fields, o, rid)
        if kind == "orders":
            sync_collected(c, rid)
        elif kind == "payments":
            sync_collected(c, o["order_id"])
        audit(c, user, "資料轉換更新" + {"orders": "訂單", "payments": "收款", "opps": "機會案源"}[kind], lbl,
              "；".join("%s：%s → %s" % (x["label"], x["old"], x["new"]) for x in changes),
              rec=(table, rid, o.get("order_id") if kind == "payments" else None),
              changes=[{"label": x["label"], "old": x["old"], "new": x["new"]} for x in changes])
    return changes, lbl


def same_payment(c, o):
    """收款重複：同一訂單、收款日期、收款金額、發票號碼都相同"""
    return c.execute("""SELECT id FROM payments WHERE order_id=? AND COALESCE(pay_date,'')=? AND ABS(COALESCE(amount,0) - ?) < 0.005
                        AND COALESCE(invoice_no,'')=?""",
                     (o["order_id"], o.get("pay_date") or "", o.get("amount") or 0, o.get("invoice_no") or "")).fetchone()


def same_opp(c, o):
    return c.execute("""SELECT id FROM opportunities WHERE COALESCE(customer,'')=? AND COALESCE(content,'')=?
                        AND COALESCE(est_amount,0)=? AND COALESCE(expected_month,'')=?""",
                     (o["customer"] or "", o["content"] or "", o["est_amount"] or 0, o["expected_month"] or "")).fetchone()


def import_rows(c, kind, data=None, scope=None, table=None, lns=None, upsert=None, user=None, dup_opps=False):
    """匯入訂單／收款／案源／人員。table：已轉好的表（第一列＝範本標題）；upsert：{"keys": [欄位]} 依比對欄位更新既有資料；
    回傳筆數統計、前 15 筆錯誤，以及逐列結果 rows（資料轉換預覽用）"""
    scope = scope or ALL_DOMAINS
    table = table if table is not None else read_table(data)
    out = {"imported": 0, "updated": 0, "unchanged": 0, "skipped": 0, "errors": [], "rows": []}
    if not table:
        return out
    mp = {"orders": ORDER_MAP, "opps": OPP_MAP, "payments": PAY_MAP, "staff": STAFF_MAP}[kind]
    idx = {mp[h]: i for i, h in enumerate(norm(h) for h in table[0]) if h in mp}
    keys = (upsert or {}).get("keys") or []
    errors, detail = out["errors"], out["rows"]
    seen = {}                                            # 更新模式：比對欄位值 → 第一次出現的列號（提醒來源重複）
    for n, r in enumerate(table[1:]):
        ln = lns[n] if lns else n + 2
        d = {k: (r[i] if i < len(r) else None) for k, i in idx.items()}

        def fail(msg, st="error", label=""):
            errors.append(msg)
            detail.append({"ln": ln, "st": st, "msg": msg, "label": label})
            out["skipped"] += 1

        def blank():
            detail.append({"ln": ln, "st": "blank", "msg": "空白列（缺少必要欄位）", "label": ""})
            out["skipped"] += 1

        def upd(rid, lbl):
            try:
                ch, lb = conv_update(c, kind, rid, d, scope, user)
            except ApiError as e:
                return fail("第 %d 列 %s：%s" % (ln, lbl, e), label=lbl)
            if ch:
                out["updated"] += 1
                detail.append({"ln": ln, "st": "update", "label": lb, "changes": ch})
            else:
                out["unchanged"] += 1
                detail.append({"ln": ln, "st": "same", "label": lb, "msg": "與既有資料相同，不需更新"})

        def matched(vals, lbl, name):
            """依比對欄位找既有資料：回傳 (處理完畢?)"""
            if not keys:
                return False
            kv = tuple(str(vals.get(k) if vals.get(k) is not None else "").strip().lower() for k in keys)
            first = seen.setdefault(kv, ln)
            n0 = len(detail)
            m = conv_match(c, kind, keys, vals)
            if m is None:
                fail("第 %d 列 %s：比對欄位（%s）都是空白，無法比對既有資料" % (ln, lbl, "、".join(
                    t for t, k in CONV_KEYS[kind] if k in keys)), label=lbl)
                return True
            if len(m) > 1:
                fail("第 %d 列 %s：依比對欄位找到 %d 筆既有%s，無法判斷要更新哪一筆，請增加比對欄位" % (ln, lbl, len(m), name), label=lbl)
                return True
            if m:
                upd(m[0], lbl)
                if first != ln and len(detail) > n0:
                    detail[-1]["warn"] = "來源重複：比對欄位與第 %d 列相同，以較下面的列為準" % first
                    out["src_dup"] = out.get("src_dup", 0) + 1
                return True
            return False

        if kind == "orders":
            if not d.get("project_no") and not d.get("amount"):
                blank()
                continue
            d["open_date"] = excel_date(d.get("open_date"))
            o = fix_dom(c, clean_order(d))
            lbl = conv_row_label(kind, o)
            if matched(o, lbl, "訂單"):
                continue
            if not dom_ok(scope, "edit", o["domain"], c, o["sub_domain"], o["open_date"]):
                fail("第 %d 列 %s：您沒有「%s」應用領域的編修權限" % (ln, o["project_no"] or "", o["domain"] or "（未填）"), label=lbl)
                continue
            if same_order(c, o):
                fail("第 %d 列 %s %s：與既有訂單完全相同（可能重複匯入）" % (ln, o["project_no"] or "（無編號）", o["customer"] or ""), "dup", lbl)
                continue
            try:
                check_order(c, o)
            except ApiError as e:
                if user is not None:                     # 資料轉換：必填檢查（一般匯入維持原行為）
                    fail("第 %d 列 %s：%s" % (ln, lbl, e), label=lbl)
                    continue
            oid = insert(c, "orders", ORDER_FIELDS, o)
            if o["collected"]:
                c.execute("INSERT INTO payments(order_id,pay_date,amount,note,created_at,updated_at) VALUES(?,?,?,?,?,?)",
                          (oid, o["open_date"], o["collected"], "期初收款（匯入，日期為立案日期，請修正）", now(), now()))
            sync_collected(c, oid)
        elif kind == "staff":
            if not d.get("name_zh"):
                blank()
                continue
            try:
                o = clean_staff(c, d)
            except ApiError as e:
                fail("%s：%s" % (d.get("name_zh"), e))
                continue
            if c.execute("SELECT 1 FROM staff WHERE name_zh=?", (o["name_zh"],)).fetchone():
                fail("%s 已存在" % o["name_zh"], "dup")
                continue
            insert(c, "staff", STAFF_FIELDS, o)
            lbl = o["name_zh"]
        elif kind == "payments":
            if not d.get("project_no") and not d.get("amount"):
                blank()
                continue
            pno = str(d.get("project_no") or "").strip()
            d["pay_date"] = excel_date(d.get("pay_date"))
            lbl = conv_row_label(kind, {"project_no": pno, "pay_date": d["pay_date"], "amount": d.get("amount")})
            if matched({"project_no": pno, "pay_date": d["pay_date"], "amount": d.get("amount"), "invoice_no": txt(d.get("invoice_no"))}, lbl, "收款"):
                continue
            cand = c.execute("SELECT id, customer, project_name, domain, sub_domain, open_date FROM orders WHERE project_no=?", (pno,)).fetchall()
            # 同一專案編號有多筆訂單時，以客戶名稱／專案名稱區分
            for k, col in (("customer", "customer"), ("project_name", "project_name")):
                v = txt(d.get(k))
                if len(cand) > 1 and v:
                    cand = [x for x in cand if (x[col] or "") == v] or cand
            if not cand:
                fail("第 %d 列：找不到專案編號 %s" % (ln, pno), label=lbl)
                continue
            if len(cand) > 1:
                fail("第 %d 列：專案編號 %s 有 %d 筆訂單，請加填「客戶名稱」或「專案名稱」欄位以指定" % (ln, pno, len(cand)), label=lbl)
                continue
            od = cand[0]
            if not dom_ok(scope, "edit", od["domain"], c, od["sub_domain"], od["open_date"]):
                fail("第 %d 列：專案編號 %s 屬於「%s」應用領域，您沒有編修權限" % (ln, pno, od["domain"] or "（未填）"), label=lbl)
                continue
            d["order_id"] = od["id"]
            try:
                o = clean_payment(d)
            except ApiError as e:
                fail("%s：%s" % (d.get("project_no"), e), label=lbl)
                continue
            if same_payment(c, o):
                fail("第 %d 列 %s：與既有收款的專案編號、收款日期、收款金額、發票號碼完全相同（可能重複匯入）" % (ln, lbl), "dup", lbl)
                continue
            insert(c, "payments", PAY_FIELDS, o)
            sync_collected(c, od["id"])
        else:
            if not d.get("customer") and not d.get("content") and not d.get("est_amount"):
                blank()
                continue
            d["expected_month"] = to_month(d.get("expected_month"))
            if not d.get("stage") and d.get("stage_ratio"):
                d["stage"] = d["stage_ratio"]
            try:
                o = clean_opp(dict(d))
            except ApiError as e:
                fail("第 %d 列 %s：%s" % (ln, d.get("customer") or "", e), label=txt(d.get("customer")) or "")
                continue
            o = fix_dom(c, o)
            lbl = conv_row_label(kind, o)
            if matched(o, lbl, "案源"):
                continue
            o = opp_def(c, o)
            if not o.get("stage") and o.get("probability") is not None:      # 洽談進度依成案機率等級自動帶入
                lv = level_of(c, o["probability"])
                if lv:
                    o["stage"] = level_label(lv)
            if not dom_ok(scope, "edit", o["domain"], c, o["sub_domain"], o["expected_month"]):
                fail("第 %d 列 %s：您沒有「%s」應用領域的編修權限" % (ln, o["customer"] or "", o["domain"] or "（未填）"), label=lbl)
                continue
            if dup_opps and same_opp(c, o):
                fail("第 %d 列 %s：與既有案源的客戶、專案內容、預估金額、預計簽約時間完全相同（可能重複匯入）" % (ln, lbl), "dup", lbl)
                continue
            insert(c, "opportunities", OPP_FIELDS, o)
        out["imported"] += 1
        detail.append({"ln": ln, "st": "insert", "label": lbl})
    out["errors"] = errors[:15]
    out["error_count"] = len(errors)
    return out


# ================================================================ 資料轉換（外部清單 → 欄位對應 → 值轉換 → 預覽 → 匯入）
CONV_MONEY = {"總金額(未稅)", "預估金額(未稅)", "收款金額"}
CONV_FMTS = {"none": "原值", "tax2net": "含稅 → 未稅（÷1.05）", "wan": "單位為萬元（×10,000）", "thousand": "單位為千元（×1,000）"}
CONV_BLANK = "__blank__"         # 值對照：改為空白
CONV_MAX_ROWS = 20000


def xlsx_sheets(data):
    z = zipfile.ZipFile(io.BytesIO(data))
    return [s.get("name") for s in ET.fromstring(z.read("xl/workbook.xml")).findall("m:sheets/m:sheet", NS)]


def conv_source(data, sheet=0):
    """解析上傳／貼上／Google 試算表的內容：回傳 {sheets, sheet, rows}"""
    if not data:
        raise ApiError("沒有資料")
    if data[:2] == b"PK":
        try:
            names = xlsx_sheets(data)
        except Exception:
            raise ApiError("無法讀取此 Excel 檔")
        sheet = min(max(int(sheet or 0), 0), len(names) - 1) if names else 0
        rows_ = read_xlsx(data, sheet)
    else:
        names, sheet = ["（單一工作表）"], 0
        rows_ = read_table(data)
    if len(rows_) > CONV_MAX_ROWS + 50:
        raise ApiError("資料超過 %s 列，請分批轉換" % "{:,}".format(CONV_MAX_ROWS))
    width = min(max((len(r) for r in rows_), default=0), 200)
    rows_ = [[(v if not isinstance(v, str) else v.strip()) for v in (r + [None] * width)[:width]] for r in rows_]
    return {"sheets": names, "sheet": sheet, "rows": rows_}


class GsheetError(ApiError):
    """Google 試算表讀取失敗；kind 供前端顯示白話說明：bad_url／not_shared／not_found／network／http／too_big"""
    def __init__(self, kind, msg):
        super().__init__(msg)
        self.kind = kind


def gdrive_target(url):
    """辨識 Google 網址：試算表（docs.google.com/spreadsheets/d/…）或雲端硬碟檔案（drive.google.com/file/d/…、open?id=…）"""
    url = url or ""
    m = re.search(r"/spreadsheets/d/([A-Za-z0-9_\-]{20,})", url)
    if m:
        return "sheet", m.group(1)
    if re.search(r"(drive|docs)\.google\.com", url):
        m = re.search(r"/file/d/([A-Za-z0-9_\-]{20,})", url) or re.search(r"[?&]id=([A-Za-z0-9_\-]{20,})", url)
        if m:
            return "file", m.group(1)
    return None, None


def _gfetch(u):
    import urllib.request
    import urllib.error
    try:
        with urllib.request.urlopen(urllib.request.Request(u, headers={"User-Agent": "Mozilla/5.0"}), timeout=30) as r:
            b = r.read(30 * 1024 * 1024 + 1)
    except urllib.error.HTTPError as e:
        if e.code in (401, 403):
            raise GsheetError("not_shared", "檔案沒有開放讀取（HTTP %d）" % e.code)
        if e.code == 404:
            raise GsheetError("not_found", "找不到檔案（HTTP 404）")
        raise GsheetError("http", "Google 回應錯誤（HTTP %d）" % e.code)
    except Exception as e:
        raise GsheetError("network", "無法連線到 Google（%s）" % e)
    if len(b) > 30 * 1024 * 1024:
        raise GsheetError("too_big", "檔案超過 30MB")
    return b


def _looks_html(b):
    h = b[:600].lstrip().lower()
    return h.startswith(b"<!doctype html") or h.startswith(b"<html") or b"<html" in h


def gsheet_fetch(url):
    """讀取 Google 試算表或雲端硬碟上的 Excel／CSV 檔：需設定為「知道連結的任何人都能檢視」。
    試算表以 xlsx 格式下載（含所有工作表）；雲端硬碟檔案直接下載原檔（.xlsx／.csv）"""
    kind, fid = gdrive_target(url)
    if not kind:
        raise GsheetError("bad_url", "網址不是 Google 試算表或雲端硬碟檔案的網址")
    if kind == "sheet":
        b = _gfetch("https://docs.google.com/spreadsheets/d/%s/export?format=xlsx" % fid)
    else:
        b = _gfetch("https://drive.google.com/uc?export=download&confirm=t&id=%s" % fid)
        if b[:4] == b"\xd0\xcf\x11\xe0":
            raise GsheetError("xls", "雲端硬碟上的檔案是舊版 Excel（.xls）格式")
        if _looks_html(b):                    # 可能是 Google 試算表本身以雲端硬碟連結分享，改用試算表匯出
            try:
                b = _gfetch("https://docs.google.com/spreadsheets/d/%s/export?format=xlsx" % fid)
            except GsheetError as e:
                if e.kind == "network":
                    raise
                raise GsheetError("not_shared", "雲端硬碟檔案沒有開放讀取（回傳登入頁）")
    if b[:2] == b"PK":
        return b
    if _looks_html(b):                        # 未公開的檔案會被導向 Google 登入頁
        raise GsheetError("not_shared", "檔案沒有開放讀取（回傳登入頁）")
    if kind == "file" and b.strip():          # 雲端硬碟上的 CSV／文字檔
        return b
    raise GsheetError("http", "Google 回傳的內容不是試算表")


def conv_fields(kind):
    """資料轉換可對應的系統欄位＝匯入範本欄位（收款另可填客戶名稱／專案名稱，用來區分同一專案編號的多筆訂單）"""
    f = list(TEMPLATES[kind][1])
    if kind == "payments":
        f[1:1] = [("客戶名稱", "", "同一專案編號有多筆訂單時用來指定", ""), ("專案名稱", "", "同上", "")]
    return f


def conv_meta(c, kind):
    """系統欄位定義、比對欄位、別名與下拉選單（供前端設定欄位對應與值對照）"""
    L = menu_lists(c)
    tree = live_tree(c)
    L["應用領域"] = list(tree) + [d + SUB_SEP + s for d, subs in tree.items() for s in subs]
    L["第2階"] = sorted({s for subs in tree.values() for s in subs})
    L["案件類型"] = sorted({x for v in case_type_tree(c).values() for x in v})
    L["成案機率"] = ["%d%%" % x["pct"] for x in prob_levels(c)]
    mp = {"orders": ORDER_MAP, "opps": OPP_MAP, "payments": PAY_MAP}[kind]
    fields = []
    for t, req, desc, ex in conv_fields(kind):
        key = mp.get(norm(t))
        fields.append({"t": t, "req": req == "必填", "desc": desc, "ex": ex, "money": t in CONV_MONEY,
                       "opts": [str(x) for x in (L.get(t) or [])] if isinstance(L.get(t), list) else [],
                       "aliases": sorted({h for h, k in mp.items() if k == key and h != norm(t)})})
    return {"kind": kind, "name": TEMPLATES[kind][0], "fields": fields, "keys": [t for t, _ in CONV_KEYS[kind]], "fmts": CONV_FMTS}


def conv_number(v):
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        return float(v)
    s = re.sub(r"[,，\s元$＄]|NT|ＮＴ", "", str(v or ""))
    mul = 1
    if s.endswith("萬"):
        s, mul = s[:-1], 10000
    try:
        return float(s) * mul
    except ValueError:
        return None


def conv_apply(kind, header, rows_, cfg, first_ln=2):
    """依設定把來源列轉成系統範本格式：回傳 (標題, 轉換後列, 來源列號)"""
    cfg = cfg if isinstance(cfg, dict) else {}
    mp, fmts, vmap = cfg.get("map") or {}, cfg.get("fmt") or {}, cfg.get("vmap") or {}
    hd = [str(h).strip() if h is not None else "" for h in header]
    pos = {}
    for i, h in enumerate(hd):
        pos.setdefault(h, i)
        pos.setdefault("#%d" % (i + 1), i)                      # 沒有標題的欄位以「#欄號」表示
    titles = [t for t, _, _, _ in conv_fields(kind) if isinstance(mp.get(t), dict) and (mp[t].get("src") or mp[t].get("fixed") not in (None, ""))]
    if not titles:
        raise ApiError("請至少設定一個欄位對應")
    out, lns = [], []
    for n, r in enumerate(rows_[:CONV_MAX_ROWS]):
        row = []
        for t in titles:
            m = mp[t]
            if m.get("src"):
                i = pos.get(str(m["src"]).strip())
                v = r[i] if i is not None and i < len(r) else None
            else:
                v = m.get("fixed")
            if isinstance(v, str):
                v = v.strip() or None
            vm = vmap.get(t) or {}
            k = "" if v is None else (str(int(v)) if isinstance(v, float) and v.is_integer() else str(v))
            if k in vm:
                v = None if vm[k] in (CONV_BLANK, "") else vm[k]
            f = fmts.get(t) or "none"
            if t in CONV_MONEY and v not in (None, ""):
                x = conv_number(v)
                if x is not None:
                    x = x / 1.05 if f == "tax2net" else x * 10000 if f == "wan" else x * 1000 if f == "thousand" else x
                    v = int(round(x)) if t != "收款金額" or abs(x - round(x)) < 0.005 else round(x, 2)
            row.append(v)
        if all(v in (None, "") for v in row):
            continue
        out.append(row)
        lns.append(first_ln + n)
    return titles, out, lns


def conv_upsert(cfg, kind):
    if (cfg or {}).get("mode") != "upsert":
        return None
    keys = [k for t, k in CONV_KEYS[kind] if t in ((cfg or {}).get("keys") or [])]
    if not keys:
        raise ApiError("「依比對欄位更新既有資料」至少要勾選一個比對欄位")
    miss = [t for t, k in CONV_KEYS[kind] if k in keys and not isinstance(((cfg.get("map") or {}).get(t)), dict)]
    if miss:
        raise ApiError("比對欄位「%s」沒有設定欄位對應" % "、".join(miss))
    return {"keys": keys}


def conv_tpl_clean(d):
    name = txt(d.get("name"))
    if not name or len(name) > 60:
        raise ApiError("範本名稱必填，且不超過 60 字")
    kind = d.get("kind")
    if kind not in CONV_KINDS:
        raise ApiError("目標資料不正確")
    cfg = d.get("cfg") if isinstance(d.get("cfg"), dict) else {}
    src = d.get("src_headers") if isinstance(d.get("src_headers"), list) else []
    cfg_json = json.dumps(cfg, ensure_ascii=False)
    if len(cfg_json) > 500000:
        raise ApiError("範本內容過大")
    return name, kind, cfg_json, json.dumps([str(x)[:200] for x in src[:300]], ensure_ascii=False)


# ================================================================ 專案管理（v0.58）
# 生命週期範本（階段 → 查核點）、專案、專案階段與查核點、專案成員；與業績管理共用帳號、角色、人員、應用領域、訂單、案源
PM_ACT = "已完成"                   # 查核點狀態：完成（不可改名或刪除）
PM_NA = "不適用"
PM_TODO = "未開始"
PM_CHECK_FIXED = (PM_TODO, PM_ACT, PM_NA)
PM_INACTIVE = ("暫停", "結案", "取消")   # 不列入提醒、人員投入的專案狀態（不可改名或刪除）
PM_ST_OPEN, PM_ST_AWARD = "立案", "成案"    # 大流程：立案（未成案）→ 成案 → 執行 → 驗收 → 保固 → 結案（v0.63）
PM_ST_MAP_V063 = {"售前": "立案", "開發中": "執行", "執行中": "執行", "維運中": "保固", "已結案": "結案"}
PM_KINDS = ("主責", "協同")
PM_FILE_MAX = 20 * 1024 * 1024
PM_PROJ_FIELDS = ["case_id", "project_no", "name", "customer", "ptype", "status", "domain", "sub_domain", "open_date",
                  "due_date", "closed_date", "order_id", "opp_id", "note",
                  "budget", "exp_award_date", "award_date", "award_amount", "complete_date", "warranty_start", "warranty_end",
                  "src", "crole", "case_type", "sys_type", "sys_url"]
# 標案資訊（v0.94）：由「標案資訊」視窗或招標公告匯入更新；專案基本資料表單不送出時保留原值
PM_TENDER_FIELDS = ["tender_no", "tender_name", "tender_method", "award_method", "tender_budget", "ext_option", "ext_note", "bid_bond", "perf_bond",
                    "agency_unit", "agency_contact", "agency_phone", "agency_fax", "agency_email", "perf_place", "perf_term",
                    "tender_winner", "tender_notice_date", "tender_award"]      # v0.106：決標結果
PM_TENDER_MONEY = ("tender_budget", "tender_award")
PM_PROJ_FIELDS = PM_PROJ_FIELDS + PM_TENDER_FIELDS
PM_NEW_COLS = (("budget", "INTEGER"), ("exp_award_date", "TEXT"), ("award_date", "TEXT"), ("award_amount", "INTEGER"),
               ("complete_date", "TEXT"), ("warranty_start", "TEXT"), ("warranty_end", "TEXT"), ("src", "TEXT"), ("crole", "TEXT"), ("case_type", "TEXT"),
               ("sys_type", "TEXT"), ("sys_url", "TEXT"),
               ("tender_no", "TEXT"), ("tender_name", "TEXT"), ("tender_method", "TEXT"), ("award_method", "TEXT"), ("tender_budget", "INTEGER"),
               ("ext_option", "TEXT"), ("ext_note", "TEXT"), ("bid_bond", "TEXT"), ("perf_bond", "TEXT"), ("agency_unit", "TEXT"),
               ("agency_contact", "TEXT"), ("agency_phone", "TEXT"), ("agency_fax", "TEXT"), ("agency_email", "TEXT"),
               ("perf_place", "TEXT"), ("perf_term", "TEXT"),
               ("tender_winner", "TEXT"), ("tender_notice_date", "TEXT"), ("tender_award", "INTEGER"))
PM_TENDER = "標案"                              # 案件來源「標案」才有承攬角色（固定項目）
PM_CROLES = ("主標商", "共同投標", "分包商")
PM_LABELS = {"case_id": "案件ID", "project_no": "專案代號", "name": "專案名稱", "customer": "客戶", "ptype": "專案性質",
             "status": "專案狀態", "domain": "應用領域", "sub_domain": "第2階", "open_date": "立案日期", "due_date": "預計結案",
             "closed_date": "實際結案", "order_id": "對應訂單", "opp_id": "對應案源", "note": "備註",
             "budget": "預計成案金額", "exp_award_date": "預計成案日期", "award_date": "成案日期", "award_amount": "成案金額",
             "complete_date": "合約竣工日", "warranty_start": "保固起日", "warranty_end": "保固迄日",
             "src": "案件來源", "crole": "承攬角色", "case_type": "案件類型", "sys_type": "系統類型", "sys_url": "系統網址",
             "tender_no": "標案案號", "tender_name": "標案名稱", "tender_method": "招標方式", "award_method": "決標方式", "tender_budget": "標案預算金額",
             "ext_option": "後續擴充", "ext_note": "後續擴充說明", "bid_bond": "押標金", "perf_bond": "履約保證金", "agency_unit": "機關單位名稱",
             "agency_contact": "機關聯絡人", "agency_phone": "機關聯絡電話", "agency_fax": "機關傳真", "agency_email": "機關電子郵件",
             "perf_place": "履約地點", "perf_term": "履約期限",
             "tender_winner": "得標廠商", "tender_notice_date": "決標公告日期", "tender_award": "決標金額",
             "owner": "負責人", "due_date_c": "預計完成日", "done_date": "完成日期", "role": "負責角色", "kind": "類型",
             "staff": "人員", "pct": "參與%", "phase": "階段"}
PM_CHECK_EDIT = ["status", "owner", "due_date", "done_date", "note"]


def pm_tables(c):
    c.executescript("""
    CREATE TABLE IF NOT EXISTS pm_templates(id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT UNIQUE NOT NULL, ptype TEXT, note TEXT,
        sort INTEGER DEFAULT 0, created_at TEXT, updated_at TEXT, updated_by TEXT);
    CREATE TABLE IF NOT EXISTS pm_tpl_phases(id INTEGER PRIMARY KEY AUTOINCREMENT, tpl_id INTEGER, name TEXT, days INTEGER, sort INTEGER);
    CREATE TABLE IF NOT EXISTS pm_tpl_checks(id INTEGER PRIMARY KEY AUTOINCREMENT, phase_id INTEGER, name TEXT, descr TEXT, required INTEGER DEFAULT 1,
        items TEXT DEFAULT '[]', role TEXT, due_days INTEGER, need_file INTEGER DEFAULT 0, sort INTEGER);
    CREATE TABLE IF NOT EXISTS pm_projects(id INTEGER PRIMARY KEY AUTOINCREMENT, case_id TEXT UNIQUE NOT NULL, project_no TEXT, name TEXT NOT NULL,
        customer TEXT, ptype TEXT, status TEXT, domain TEXT, sub_domain TEXT, open_date TEXT, due_date TEXT, closed_date TEXT,
        tpl_id INTEGER, tpl_name TEXT, cur_phase_id INTEGER, order_id INTEGER, opp_id INTEGER, note TEXT,
        created_at TEXT, created_by TEXT, updated_at TEXT);
    CREATE TABLE IF NOT EXISTS pm_phases(id INTEGER PRIMARY KEY AUTOINCREMENT, project_id INTEGER, name TEXT, sort INTEGER,
        plan_start TEXT, plan_end TEXT, act_start TEXT, act_end TEXT);
    CREATE TABLE IF NOT EXISTS pm_checks(id INTEGER PRIMARY KEY AUTOINCREMENT, project_id INTEGER, phase_id INTEGER, name TEXT, descr TEXT,
        required INTEGER DEFAULT 1, items TEXT DEFAULT '[]', role TEXT, due_days INTEGER, need_file INTEGER DEFAULT 0, sort INTEGER,
        owner TEXT, due_date TEXT, due_manual INTEGER DEFAULT 0, status TEXT, done_date TEXT, note TEXT, updated_at TEXT, updated_by TEXT);
    CREATE TABLE IF NOT EXISTS pm_members(id INTEGER PRIMARY KEY AUTOINCREMENT, project_id INTEGER, phase_id INTEGER, role TEXT, staff TEXT,
        kind TEXT, pct REAL, note TEXT, created_at TEXT, updated_at TEXT);
    CREATE TABLE IF NOT EXISTS pm_files(id INTEGER PRIMARY KEY AUTOINCREMENT, check_id INTEGER, project_id INTEGER, name TEXT, path TEXT,
        size INTEGER, uploaded_by TEXT, uploaded_at TEXT);
    CREATE INDEX IF NOT EXISTS ix_pm_ph ON pm_phases(project_id);
    CREATE INDEX IF NOT EXISTS ix_pm_ck ON pm_checks(project_id);
    CREATE INDEX IF NOT EXISTS ix_pm_mb ON pm_members(project_id);
    CREATE TABLE IF NOT EXISTS pm_file_blobs(file_id INTEGER PRIMARY KEY, data BLOB);
    CREATE TABLE IF NOT EXISTS pm_parties(id INTEGER PRIMARY KEY AUTOINCREMENT, project_id INTEGER, kind TEXT, seq INTEGER, name TEXT, tax_id TEXT,
        is_lead INTEGER DEFAULT 0, is_prime INTEGER DEFAULT 0, pending INTEGER DEFAULT 0, ratio REAL, amount INTEGER, items TEXT, note TEXT);
    CREATE INDEX IF NOT EXISTS ix_pm_party ON pm_parties(project_id);
    CREATE TABLE IF NOT EXISTS pm_gnodes(id INTEGER PRIMARY KEY AUTOINCREMENT, project_id INTEGER, nid TEXT, kind TEXT, name TEXT, role TEXT,
        tax_id TEXT, title TEXT, phone TEXT, email TEXT, note TEXT, x REAL, y REAL);
    CREATE INDEX IF NOT EXISTS ix_pm_gn ON pm_gnodes(project_id);
    CREATE TABLE IF NOT EXISTS pm_gedges(id INTEGER PRIMARY KEY AUTOINCREMENT, project_id INTEGER, eid TEXT, src TEXT, dst TEXT, rtype TEXT,
        bidir INTEGER DEFAULT 0, label TEXT);
    CREATE INDEX IF NOT EXISTS ix_pm_ge ON pm_gedges(project_id);
    CREATE TABLE IF NOT EXISTS db_backups(id INTEGER PRIMARY KEY AUTOINCREMENT, created_at TEXT, note TEXT, size INTEGER, summary TEXT, data BLOB);
    """)
    if get_setting(c, "pm_init") is None:
        pm_seed(c)
    ct_tables(c)                                       # v0.89：合約
    ms_tables(c)                                       # v0.92：專案重要時程
    td_tables(c)                                       # v0.93：招標文件
    have = [r["name"] for r in c.execute("PRAGMA table_info(pm_projects)")]
    for col, typ in PM_NEW_COLS:
        if col not in have:
            c.execute("ALTER TABLE pm_projects ADD COLUMN %s %s" % (col, typ))
    # v0.80：關係圖文字對齊、連線連接點與轉折位置
    for tbl, cols in (("pm_gnodes", (("talign", "TEXT"), ("style", "TEXT"), ("scope", "TEXT"), ("prole", "TEXT"), ("works", "TEXT"), ("works_show", "INTEGER"))),   # works：v0.106 承攬工項
                      ("pm_gedges", (("sport", "TEXT"), ("tport", "TEXT"), ("bend", "REAL"), ("style", "TEXT"), ("scope", "TEXT")))):
        have = [r["name"] for r in c.execute("PRAGMA table_info(%s)" % tbl)]
        for col, typ in cols:
            if col not in have:
                c.execute("ALTER TABLE %s ADD COLUMN %s %s" % (tbl, col, typ))
    # v0.87：關係圖分為分包組織圖與各組織的人員組織圖（舊資料依「隸屬」搬移）
    for r in c.execute("SELECT DISTINCT project_id FROM pm_gnodes WHERE scope IS NULL").fetchall():
        pm_graph_migrate(c, r["project_id"])
    c.execute("UPDATE pm_gedges SET scope='' WHERE scope IS NULL")
    if get_setting(c, "pm_status_v063") is None:
        pm_status_v063(c)
    if get_setting(c, "pm_tpl_tender") is None:
        pm_seed_tender(c)
    if "src" not in [r["name"] for r in c.execute("PRAGMA table_info(pm_templates)")]:
        c.execute("ALTER TABLE pm_templates ADD COLUMN src TEXT")
    if get_setting(c, "pm_src_v067") is None:          # 標案生命週期範本的預設案件來源＝標案
        c.execute("UPDATE pm_templates SET src=? WHERE name IN ('標案生命週期（主包商）','標案生命週期（分包商）')", (PM_TENDER,))
        set_setting(c, "pm_src_v067", now())


# ---- 標案生命週期範本種子（v0.64；依《標案生命週期查核管理系統 Claude 開發需求書》v1.0 第3～8節）
# 角色代碼：S 業務、P 售前、D PDM、J PJM、X 專案執行、RP RD PM、R RD、E 維運、A 專案助理
TENDER_ROLES = {'S': '業務（Sales）', 'P': '售前（Pre-sales）', 'D': '產品經理（PDM）', 'J': '專案經理（PJM）', 'X': '專案執行', 'RP': 'RD PM', 'R': 'RD', 'E': '維運（PE）', 'A': '專案助理'}
TENDER_STAGES = ['商機開發與評估', '投標／報價準備', '評選與決標', '契約與專案啟動', '需求與細部設計', '開發、採購與工程建置', '測試、交付與驗收', '保固、維運與結案']
TENDER_GATES = {'MCP': ['核准投標', '全案標價及投標文件核准', '最終履約條件確認', '契約及執行基準確立', '需求及設計依約核定', '全案整合品質通過', '機關依契約驗收', '機關契約義務及財務結清'], 'SCP': ['核准承案資源', '報價及技術承諾核准', '最終分包條件確認', '契約或正式書面授權', '需求、介接、設計確認', '工項自主檢測通過', '上游依分包契約驗收', '分包契約義務及財務結清']}
TENDER_GATE_ROLE = 'S S S J J J J J'.split()
# (編號, 查核點, 查核內容, 必要產出, 角色代碼)
TENDER_MCP = [
    ('MCP01', '商機立案', '機關需求、預算、採購方式、招標時程', '商機評估表', 'S'),
    ('MCP02', '全案可行性', '財務、工程、技術、商業模式、時程、場域權責', '可行性評估報告', 'P'),
    ('MCP03', '投標資格', '資格、實績、證照及履約能力', '資格查核表', 'S'),
    ('MCP04', '合作夥伴及分包商', '技術能力、實績、分包合法性、合作意願', '合作廠商評估表', 'S'),
    ('MCP05', '投標決策', '毛利、得標機率、資金、人力及風險', '投標核准表', 'S'),
    ('MCP06', '招標文件', '規格、評選、契約、驗收及更正公告', '招標文件分析表', 'P'),
    ('MCP07', '全案工項及權責', '自行履約、分包工項、介接及權責', 'WBS、權責分工表', 'J'),
    ('MCP08', '分包商報價', '範圍、規格、數量、交期、保固', '分包報價比較表', 'P'),
    ('MCP09', '整體技術方案', '架構、設備、工程、資安、整合', '技術方案', 'P'),
    ('MCP10', '全案成本及標價', '直接間接成本、風險準備、毛利、現金流', '成本分析表', 'S'),
    ('MCP11', '服務建議書', '評選配分、方案一致性、加值承諾', '建議書審查紀錄', 'P'),
    ('MCP12', '投標文件總查核', '資格、用印、押標金（如適用）、價格、送件', '投標總查核表', 'A'),
    ('MCP13', '評選簡報', '評選重點、簡報、分工、答詢授權', '簡報、答詢題庫', 'P'),
    ('MCP14', '評選承諾及協商', '新增承諾、規格調整、成本、責任', '承諾清冊', 'S'),
    ('MCP15', '決標結果', '決標金額、最終條件、毛利差異', '決標差異分析表', 'S'),
    ('MCP16', '機關契約', '範圍、義務、付款、罰則、保固', '機關契約審查表', 'S'),
    ('MCP17', '分包契約', '範圍、價格、交付、驗收、付款、違約', '分包契約審查表', 'J'),
    ('MCP18', '業務至專案移交', '投標承諾、需求、成本、未決事項', '移交清冊', 'S'),
    ('MCP19', '全案執行計畫', '進度、人力、里程碑、品質、風險', '執行計畫書', 'J'),
    ('MCP20', '專案啟動', '啟動會議、履約保證金、保險、提送期限', '啟動會議紀錄', 'J'),
    ('MCP21', '全案需求確認', '機關及使用單位需求、契約符合性', '需求確認書', 'D'),
    ('MCP22', '場域及施工條件', '權責、電力、通訊、許可、既有設施', '場勘報告', 'X'),
    ('MCP23', '跨分包商介接', '系統、設備、資料、網路、電力、責任', '介接規格及權責矩陣', 'RP'),
    ('MCP24', '全案細部設計', '設計成果、相容性、可施工性', '設計審查報告', 'RP'),
    ('MCP25', '設計核定', '機關核定（如適用）、規格定版、採購放行', '核定版設計文件', 'J'),
    ('MCP26', '分包商履約進度', '實際進度、交付、落後風險', '進度報告', 'J'),
    ('MCP27', '設備及材料品質', '規格、數量、出廠及進場檢驗', '檢驗紀錄', 'X'),
    ('MCP28', '軟體及系統品質', '功能、效能、資安、版本', '品質審查報告', 'RP'),
    ('MCP29', '工程施工品質', '自主檢查、職安、隱蔽工程', '工程查核紀錄', 'X'),
    ('MCP30', '全案成本與變更', '追加減、契約變更、完工成本', '成本及變更管理表', 'J'),
    ('MCP31', '跨系統整合', '跨廠商整合、資料流、整體運作', '整合測試報告', 'RP'),
    ('MCP32', '分包商交付驗收', '分包成果、測試、文件', '分包驗收紀錄', 'J'),
    ('MCP33', '全案系統測試', '端到端、效能、資安、異常復原', '全案測試報告', 'RP'),
    ('MCP34', '使用者測試及教育訓練', 'UAT、操作、訓練及手冊', 'UAT及訓練紀錄', 'D'),
    ('MCP35', '機關驗收前自主查核', '契約、已納入履約義務之承諾、佐證', '自主驗收清冊', 'J'),
    ('MCP36', '機關正式驗收', '初驗、驗收、改善、複驗（依契約）', '機關驗收紀錄', 'J'),
    ('MCP37', '請款及財務', '機關請款、分包付款、成本、毛利', '請付款及財務報告', 'S'),
    ('MCP38', '保固及維運移交', '保固、維運權責、SLA、窗口', '維運移交清冊', 'E'),
    ('MCP39', '維運服務品質', '妥善率、故障處理、成本、分包績效', '維運績效報告', 'E'),
    ('MCP40', '全案最終結案', '契約義務、保證金、帳款、毛利、回饋', '結案報告', 'J'),
]
TENDER_SCP = [
    ('SCP01', '合作商機立案', '原始機關、主包商、規模、合作模式', '商機評估表', 'S'),
    ('SCP02', '主包商合作條件', '信用、履約能力、付款條件、合作紀錄', '合作對象評估表', 'S'),
    ('SCP03', '承攬工項可行性', '產品、研發、工程、維運及技術能力', '工項可行性評估表', 'P'),
    ('SCP04', '承案成本及資源', '預估成本、人力、開發、資金', '初步成本評估表', 'P'),
    ('SCP05', '承案決策', '毛利、承案機率、資源衝突、風險', '承案決策核准表', 'S'),
    ('SCP06', '原始招標文件', '機關需求、規格、驗收、維運', '原始需求分析表', 'P'),
    ('SCP07', '分包範圍', '工項、數量、責任界面、排除事項', '分包範圍確認表', 'S'),
    ('SCP08', '產品及技術方案', '既有產品符合性、客製開發、可行性', '技術方案、規格符合表', 'D'),
    ('SCP09', '原廠及供應商報價', '成本、交期、規格、保固', '原廠報價及比較表', 'P'),
    ('SCP10', '分包成本及報價', '軟硬體、開發、施工、維運、人力、毛利', '成本分析表、報價單', 'S'),
    ('SCP11', '服務建議書內容', '提供主包商的技術內容、承諾', '技術建議書及承諾清冊', 'P'),
    ('SCP12', '報價及投標支援定版', '有效期限、版本、價格、限制', '正式報價及交付紀錄', 'S'),
    ('SCP13', '評選技術支援', '簡報、展示、答詢、人員', '評選支援資料', 'P'),
    ('SCP14', '新增承諾及影響', '新增功能、成本、時程、權責', '承諾差異分析表', 'S'),
    ('SCP15', '得標後分包條件', '金額、工項、交期、合作條件', '最終分包條件確認書', 'S'),
    ('SCP16', '分包契約', '範圍、交付、付款、罰則、保固、智財', '契約審查表', 'S'),
    ('SCP17', '原始與分包契約差異', '主契約要求傳遞、額外責任、風險', '契約差異矩陣', 'J'),
    ('SCP18', '內部專案移交', '報價、技術承諾、成本、交期', '移交清冊', 'S'),
    ('SCP19', '分包工項執行計畫', '人力、研發、採購、施工、成本基準', '執行計畫書', 'J'),
    ('SCP20', '開工及資源投入授權', '契約或書面授權、開工、付款、採購', '啟動核准紀錄', 'J'),
    ('SCP21', '分包需求確認', '功能、規格、交付、驗收標準', '需求規格書', 'D'),
    ('SCP22', '現況及前置條件', '上游提供之電力、網路、場域、設備、資料', '前置條件確認表', 'X'),
    ('SCP23', '介接及責任界面', 'API、協定、資料格式、設備、異常責任', '介接規格確認書', 'RP'),
    ('SCP24', '細部設計及開發工項', '產品、軟體架構、圖說、開發範圍', '細部設計書', 'RP'),
    ('SCP25', '需求與設計定版', '上游確認、機關核定（如適用）、變更基準', '核定版需求及設計', 'D'),
    ('SCP26', '採購及供應商', '價格、交期、品質、保固', '採購及供應商清冊', 'J'),
    ('SCP27', '產品製造及設備品質', '製造、規格、出廠及進料檢驗', '設備檢驗報告', 'X'),
    ('SCP28', '軟體開發品質', '程式碼、版本、單元測試、功能、資安', '開發測試報告', 'R'),
    ('SCP29', '現場安裝及工程品質', '安裝、施工、職安、現場紀錄', '工程自主檢查表', 'X'),
    ('SCP30', '成本及追加減', '額外需求、工時、追加報價、授權', '變更及追加減清冊', 'J'),
    ('SCP31', '分包系統整合', '工項整合、介接、前置條件異常', '整合測試報告', 'RP'),
    ('SCP32', '交付前自主測試', '規格、功能、效能、資安、穩定度', '自主測試報告', 'R'),
    ('SCP33', '交付文件完整性', '手冊、測試、設備清冊、圖說、授權', '交付文件清冊', 'A'),
    ('SCP34', '主包商交付及驗收', '成果、簽收、測試、驗收', '分包驗收紀錄', 'J'),
    ('SCP35', '機關驗收支援', '配合驗收、技術說明', '驗收支援紀錄', 'J'),
    ('SCP36', '驗收缺失及責任歸屬', '自身、上游、其他廠商缺失', '缺失責任及改善清冊', 'J'),
    ('SCP37', '請款及應收帳款', '請款條件、發票、付款期限、帳款', '請款追蹤表', 'S'),
    ('SCP38', '保固及維運移交', '起算日、範圍、責任、成本', '保固維運移交清冊', 'E'),
    ('SCP39', '分包維運品質', 'SLA、故障、責任、工時', '維運績效及成本報告', 'E'),
    ('SCP40', '分包最終結案', '尾款、保證金、保固、毛利、回饋', '結案報告', 'J'),
]
# (編號, 共同查核點, 主包對應, 分包對應, 確認事項, 階段, 角色代碼)
TENDER_JCP = [
    ('JCP01', '合作及分包範圍', 'MCP04、MCP07', 'SCP02、SCP07', '範圍及分工', 2, 'S'),
    ('JCP02', '技術方案', 'MCP09', 'SCP08', '架構及功能', 2, 'P'),
    ('JCP03', '報價及商務條件', 'MCP08、MCP10', 'SCP10、SCP12', '金額、數量、限制；不共享內部毛利', 2, 'S'),
    ('JCP04', '投標及評選承諾', 'MCP11、MCP14', 'SCP11、SCP14', '承諾、追加、責任', 3, 'S'),
    ('JCP05', '分包契約', 'MCP17', 'SCP16、SCP17', '履約、付款、驗收、保固', 4, 'J'),
    ('JCP06', '專案啟動', 'MCP19、MCP20', 'SCP19、SCP20', '里程碑、人力、交期', 4, 'J'),
    ('JCP07', '需求確認', 'MCP21', 'SCP21', '功能及驗收標準', 5, 'D'),
    ('JCP08', '前置條件', 'MCP22', 'SCP22', '場域、電力、網路、資料', 5, 'X'),
    ('JCP09', '介接責任', 'MCP23', 'SCP23', '規格及權責', 5, 'RP'),
    ('JCP10', '細部設計定版', 'MCP24、MCP25', 'SCP24、SCP25', '最終設計、變更基準', 5, 'RP'),
    ('JCP11', '需求變更', 'MCP30', 'SCP30', '追加減、時程、成本', 6, 'J'),
    ('JCP12', '系統整合', 'MCP31', 'SCP31', '整合成果、測試', 6, 'RP'),
    ('JCP13', '分包交付驗收', 'MCP32', 'SCP34', '交付及驗收', 7, 'J'),
    ('JCP14', '驗收缺失責任', 'MCP36', 'SCP36', '責任、改善', 7, 'J'),
    ('JCP15', '保固維運移交', 'MCP38', 'SCP38', '起算、SLA、權責', 8, 'E'),
]
TENDER_SPANS = (5, 7, 3, 5, 5, 6, 6, 3)          # 各階段查核點數（01–05、06–12、13–15、16–20、21–25、26–31、32–37、38–40）
TENDER_SRC = "依《標案生命週期查核管理系統 Claude 開發需求書》v1.0（2026-12-13）第3～8節建立"


def pm_tender_structure(kind, roles):
    """標案生命週期範本結構：8 階段；每階段＝角色查核點（MCP 或 SCP）＋對應共同查核關卡（JCP）＋階段放行"""
    rows = TENDER_MCP if kind == "MCP" else TENDER_SCP
    role = lambda k: TENDER_ROLES[k] if TENDER_ROLES[k] in roles else None  # noqa: E731
    phases, i = [], 0
    for si, (stage, n) in enumerate(zip(TENDER_STAGES, TENDER_SPANS), 1):
        checks = []
        for code, name, content, out, rk in rows[i:i + n]:
            checks.append({"name": "%s %s" % (code, name), "descr": "查核內容：%s。必要產出：%s。" % (content, out),
                           "items": [x for x in content.replace("及", "、").split("、") if x] + ["產出「%s」" % out],
                           "role": role(rk), "required": 1, "need_file": 1})
        i += n
        for code, name, m, sc, conf, st, rk in TENDER_JCP:
            if st == si:
                checks.append({"name": "%s %s（共同查核）" % (code, name),
                               "descr": "主包對應 %s；分包對應 %s。確認事項：%s。雙方須對相同版本確認，記錄代表人、時間、版本、意見及佐證；共同查核不取代各自內部查核。" % (m, sc, conf),
                               "items": ["主包商確認", "分包商確認"] + [x for x in conf.replace("及", "、").split("、") if x],
                               "role": role(rk), "required": 1, "need_file": 1})
        gate = TENDER_GATES[kind][si - 1]
        checks.append({"name": "階段放行：%s" % gate,
                       "descr": "本階段必要查核點完成並經核准後放行（需求書第8節）。投標失敗、未承案、取消、中止或終止時，請將專案狀態改為「取消」並記錄原因與已投入成本。",
                       "items": [], "role": role(TENDER_GATE_ROLE[si - 1]), "required": 1, "need_file": 0})
        phases.append({"name": "%02d %s" % (si, stage), "checks": checks})
    return phases


def pm_seed_tender(c):
    """v0.64：建立「標案生命週期（主包商）」「標案生命週期（分包商）」範本（已存在同名範本則略過）"""
    roles = set(opt_list(c, "pm_role")) or set(TENDER_ROLES.values())
    srt = (c.execute("SELECT MAX(sort) FROM pm_templates").fetchone()[0] or 0) + 1
    for kind, label, who in (("MCP", "標案生命週期（主包商）", "主包商：對機關負全案契約履約、整合、驗收、請款及保固責任"),
                             ("SCP", "標案生命週期（分包商）", "分包商：對上游契約對象負承攬工項、介接、交付、請款及保固責任")):
        if c.execute("SELECT 1 FROM pm_templates WHERE name=?", (label,)).fetchone():
            continue
        note = "%s。%s。查核點保留 %s／JCP 原始編號；持續性查核（MC01–12）不在範本內。" % (who, TENDER_SRC, kind)
        tid = c.execute("INSERT INTO pm_templates(name, ptype, note, sort, created_at, updated_at, updated_by) VALUES(?,?,?,?,?,?,?)",
                        (label, None, note, srt, now(), now(), "系統")).lastrowid
        srt += 1
        for i, ph in enumerate(pm_tender_structure(kind, roles)):
            pid = c.execute("INSERT INTO pm_tpl_phases(tpl_id, name, days, sort) VALUES(?,?,?,?)", (tid, ph["name"], None, i)).lastrowid
            for j, k in enumerate(ph["checks"]):
                c.execute("""INSERT INTO pm_tpl_checks(phase_id, name, descr, required, items, role, due_days, need_file, sort)
                             VALUES(?,?,?,?,?,?,?,?,?)""", (pid, k["name"], k["descr"], k["required"],
                                                            json.dumps(pm_items(k["items"]), ensure_ascii=False), k["role"], None, k["need_file"], j))
    set_setting(c, "pm_tpl_tender", now())


def pm_status_v063(c):
    """v0.63：專案狀態改為大流程（立案、成案、執行、驗收、保固、結案＋暫停、取消），舊狀態依對照改名；自訂狀態保留"""
    for old, new in PM_ST_MAP_V063.items():
        c.execute("UPDATE pm_projects SET status=? WHERE status=?", (new, old))
    cur = opt_list(c, "pm_status")
    if cur:
        std = DEFAULT_OPTIONS["pm_status"]
        extra = [v for v in cur if v not in PM_ST_MAP_V063 and v not in std]
        new = std[:6] + extra + std[6:]
        c.execute("DELETE FROM options WHERE category='pm_status'")
        for i, v in enumerate(new):
            c.execute("INSERT INTO options(category, value, sort) VALUES('pm_status',?,?)", (v, i))
    set_setting(c, "pm_status_v063", now())


def pm_seed(c):
    """第一次啟用專案管理：預設角色加入新頁面權限、建立範例生命週期範本"""
    for r in c.execute("SELECT * FROM roles WHERE sys IN ('editor','viewer')").fetchall():
        p = clean_perms(json.loads(r["perms"] or "{}"))
        v = {"view": True}
        if r["sys"] == "editor":
            allp = full_perms()
            p.update({k: allp[k] for k in ("pm_dash", "pm_projects", "pm_gantt", "pm_load")})
            p["pm_templates"] = v
        else:
            p.update({k: v for k in ("pm_dash", "pm_projects", "pm_gantt", "pm_load", "pm_templates")})
        c.execute("UPDATE roles SET perms=?, updated_at=? WHERE id=?", (json.dumps(clean_perms(p), ensure_ascii=False), now(), r["id"]))
    role_sync(c)
    if not c.execute("SELECT 1 FROM pm_templates").fetchone():
        tid = c.execute("INSERT INTO pm_templates(name, ptype, note, sort, created_at, updated_at, updated_by) VALUES(?,?,?,?,?,?,?)",
                        ("建置專案（範例）", "建置專案", "系統建立的範例，可依實際作業修改或刪除", 0, now(), now(), "系統")).lastrowid
        sample = [("立案", 14, [("專案立案", "專案經理（PJM）", 3), ("成員指派", "專案經理（PJM）", 7)]),
                  ("規劃", 30, [("需求確認", "專案經理（PJM）", 14), ("專案計畫書", "專案經理（PJM）", 30)]),
                  ("執行", 90, [("建置完成", "專案執行", None)]),
                  ("驗收", 30, [("驗收文件送出", "專案經理（PJM）", 7), ("驗收完成", "專案經理（PJM）", 21), ("請款", "業務（Sales）", 30)]),
                  ("維運", 0, [("移交維運", "維運（PE）", 14)])]
        for i, (pn, days, checks) in enumerate(sample):
            pid = c.execute("INSERT INTO pm_tpl_phases(tpl_id, name, days, sort) VALUES(?,?,?,?)", (tid, pn, days or None, i)).lastrowid
            for j, (cn, role, dd) in enumerate(checks):
                c.execute("""INSERT INTO pm_tpl_checks(phase_id, name, required, items, role, due_days, need_file, sort)
                             VALUES(?,?,1,'[]',?,?,0,?)""", (pid, cn, role, dd, j))
    set_setting(c, "pm_init", now())


def pm_add_days(d, n):
    try:
        return (datetime.date.fromisoformat(d) + datetime.timedelta(days=int(n))).isoformat()
    except (TypeError, ValueError):
        return None


def pm_date(v, label):
    v = excel_date(txt(v)) if v not in (None, "") else None
    if v and not re.match(r"^\d{4}-\d{2}-\d{2}$", v):
        raise ApiError("%s 格式不正確（例：2026-12-31）" % label)
    return v


def pm_items(v):
    out = []
    for x in (v if isinstance(v, list) else []):
        if isinstance(x, dict):
            t = txt(x.get("text"))
            if t:
                out.append({"text": t[:200], "done": bool(x.get("done"))})
        elif txt(x):
            out.append({"text": txt(x)[:200], "done": False})
    return out[:50]


def pm_staff_names(c, user):
    """登入帳號對應的人員姓名（依 Email 或姓名比對人員管理）"""
    out = {r["name_zh"] for r in c.execute("SELECT name_zh FROM staff WHERE lower(email)=lower(?) OR name_zh=?",
                                          (user["email"], user["name"] or ""))}
    if user.get("name"):
        out.add(user["name"])
    return out


def pm_lead_roles(c):
    return [v for v in opt_list(c, "pm_role") if "PJM" in v or "專案經理" in v]


def opt_list(c, cat):
    return [r["value"] for r in c.execute("SELECT value FROM options WHERE category=? ORDER BY sort", (cat,))]


def pm_can_see(c, user, scope, p, mine=None):
    if dom_ok(scope, "view", p["domain"], c, p["sub_domain"], p["open_date"]):
        return True
    mine = mine if mine is not None else pm_staff_names(c, user)
    return bool(mine) and bool(c.execute("SELECT 1 FROM pm_members WHERE project_id=? AND staff IN (%s)" % ",".join("?" * len(mine)),
                                         [p["id"]] + list(mine)).fetchone())


def pm_can_edit(c, user, scope, p):
    return bool(user_perms(user)["pm_projects"]["edit"] and dom_ok(scope, "edit", p["domain"], c, p["sub_domain"], p["open_date"]))


def pm_is_lead(c, user, p, mine=None):
    mine = mine if mine is not None else pm_staff_names(c, user)
    leads = pm_lead_roles(c)
    if not mine or not leads:
        return False
    return bool(c.execute("SELECT 1 FROM pm_members WHERE project_id=? AND kind='主責' AND role IN (%s) AND staff IN (%s)" % (
        ",".join("?" * len(leads)), ",".join("?" * len(mine))), [p["id"]] + leads + list(mine)).fetchone())


def pm_label(p):
    return "%s｜%s" % (p["case_id"], p["name"])


def pm_next_case_id(c, project_no=None, ptype=None):
    if project_no:
        base, i = project_no, 1
        cid = base
        while c.execute("SELECT 1 FROM pm_projects WHERE case_id=?", (cid,)).fetchone():
            i += 1
            cid = "%s-%d" % (base, i)
        return cid
    pre = "PS" if (ptype or "").startswith("售前") else "PJ"
    n = 0
    for r in c.execute("SELECT case_id FROM pm_projects WHERE case_id LIKE ?", (pre + "%",)):
        m = re.match(r"^%s(\d+)$" % pre, r["case_id"])
        if m:
            n = max(n, int(m.group(1)))
    return "%s%02d" % (pre, n + 1)


def pm_url(v):
    """系統網址（v0.91）：選填；未寫通訊協定時補 https://；只接受 http／https"""
    v = txt(v)
    if not v:
        return None
    if len(v) > 500:
        raise ApiError("系統網址不超過 500 字")
    if not re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*://", v):
        v = "https://" + v
    if not re.match(r"^https?://[^\s/?#]+\.?[^\s]*$", v, re.I) or re.search(r"\s", v):
        raise ApiError("系統網址格式不正確（例：https://example.com）")
    return v


def pm_required(o):
    """必填（v0.106）：專案性質一律必填；立案（未成案）時另需預計成案金額（可填 0）、預計成案日期"""
    need = ["ptype"] + (["budget", "exp_award_date"] if o["status"] == PM_ST_OPEN else [])
    miss = [PM_LABELS[k] for k in need if o[k] is None]
    if miss:
        raise ApiError("請填寫%s%s" % ("、".join(miss), "（沒有金額請填 0）" if "預計成案金額" in miss else ""))


def pm_clean_project(c, d, old=None):
    o = {k: txt(d.get(k)) for k in PM_PROJ_FIELDS}
    if not o["name"]:
        raise ApiError("請填寫專案名稱")
    for k in ("open_date", "due_date", "closed_date", "exp_award_date", "award_date", "complete_date", "warranty_start", "warranty_end"):
        o[k] = pm_date(d.get(k), PM_LABELS[k])
    if old:                                     # v0.92：與重要時程共用的日期改在重要時程填寫；表單未送出時保留原值
        for k in list(MS_FIELD.values()) + PM_TENDER_FIELDS:
            if k not in d:
                o[k] = old[k]
    if o["open_date"] and o["due_date"] and o["due_date"] < o["open_date"]:
        raise ApiError("預計結案不可早於立案日期")
    if o["warranty_start"] and o["warranty_end"] and o["warranty_end"] < o["warranty_start"]:
        raise ApiError("保固迄日不可早於保固起日")
    for k in ("budget", "award_amount"):
        o[k] = int_amount(d.get(k), PM_LABELS[k] + "（未稅）") if txt(d.get(k)) else None
    for k in PM_TENDER_MONEY:
        if k in d:
            o[k] = int_amount(d.get(k), PM_LABELS[k]) if txt(d.get(k)) else None
    if "tender_notice_date" in d:
        o["tender_notice_date"] = pm_date(d.get("tender_notice_date"), PM_LABELS["tender_notice_date"])
    if o["award_method"] and o["award_method"] != (old["award_method"] if old else None) and o["award_method"] not in opt_list(c, "pm_award_method"):
        raise ApiError("決標方式「%s」不在選單中" % o["award_method"])
    for k in PM_TENDER_FIELDS:
        if k in d and k not in TENDER_LONG and isinstance(o[k], str) and len(o[k]) > 300:
            raise ApiError("「%s」太長" % PM_LABELS[k])
    o["order_id"] = int(d["order_id"]) if str(d.get("order_id") or "").isdigit() else None
    o["opp_id"] = int(d["opp_id"]) if str(d.get("opp_id") or "").isdigit() else None
    if o["order_id"] and not c.execute("SELECT 1 FROM orders WHERE id=?", (o["order_id"],)).fetchone():
        raise ApiError("對應的訂單不存在")
    if o["opp_id"] and not c.execute("SELECT 1 FROM opportunities WHERE id=?", (o["opp_id"],)).fetchone():
        raise ApiError("對應的案源不存在")
    if not o["status"]:
        o["status"] = (opt_list(c, "pm_status") or [""])[0] or None
    pm_required(o)
    if o["sys_type"] and o["sys_type"] != (old["sys_type"] if old else None) and o["sys_type"] not in opt_list(c, "pm_sys_type"):
        raise ApiError("系統類型「%s」不在選單中（請到 管理後台 → 選單管理 新增）" % o["sys_type"])
    o["sys_url"] = pm_url(o["sys_url"])
    if not o["case_id"]:
        o["case_id"] = old["case_id"] if old else pm_next_case_id(c, o["project_no"], o["ptype"])
    if len(o["case_id"]) > 40:
        raise ApiError("案件ID 不超過 40 字")
    if c.execute("SELECT 1 FROM pm_projects WHERE case_id=? AND id<>?", (o["case_id"], old["id"] if old else -1)).fetchone():
        raise ApiError("案件ID「%s」已存在" % o["case_id"])
    o = fix_dom(c, o)
    return o


# ---------- 標案承攬關係（v0.67）：共同投標成員（kind=jv）、分包路徑節點（kind=sub，由終端業主往我方排序，最後一個＝直接上包商）
def my_company(c):
    v = get_setting(c, "my_company", None) or {}
    return {"name": v.get("name") or "思納捷", "tax_id": v.get("tax_id") or ""}


def tax_id_check(v, who=""):
    """統一編號：選填；8 位數字並符合檢查碼（財政部 2023 年起之規則：加權和可被 5 整除；第 7 碼為 7 時加 1 亦可）"""
    v = txt(v)
    if not v:
        return None
    if not re.fullmatch(r"\d{8}", v):
        raise ApiError("%s統一編號須為 8 位數字" % who)
    w = (1, 2, 1, 2, 1, 2, 4, 1)
    tot = sum(sum(divmod(int(d) * k, 10)) for d, k in zip(v, w))
    if tot % 5 and not (v[6] == "7" and (tot + 1) % 5 == 0):
        raise ApiError("%s統一編號「%s」檢查碼不正確" % (who, v))
    return v


def co_key(name):
    return re.sub(r"\s+", "", (name or "")).replace("臺", "台").lower()


def co_same(a, b):
    """同一家公司：統一編號相同，或名稱相同（忽略空白、臺／台、大小寫）"""
    if a.get("tax_id") and b.get("tax_id") and a["tax_id"] == b["tax_id"]:
        return True
    return co_key(a.get("name")) == co_key(b.get("name"))


def pm_clean_parties(c, o, d):
    """依案件來源與承攬角色驗證並回傳要寫入的承攬關係；不適用的資料一律拒絕（不讓隱藏欄位成為有效關係）"""
    srcs = opt_list(c, "pm_src")
    if o["src"] and o["src"] not in srcs:
        raise ApiError("案件來源「%s」不在選單中" % o["src"])
    pt = d.get("parties") if isinstance(d.get("parties"), dict) else {}
    jv = [x for x in (pt.get("jv") or []) if isinstance(x, dict)]
    sub = [x for x in (pt.get("sub") or []) if isinstance(x, dict)]
    if o["src"] != PM_TENDER:
        if o["crole"] or jv or sub:
            raise ApiError("案件來源不是「標案」，不能設定承攬角色、共同投標成員或分包路徑")
        o["crole"] = None
        return []
    if not o["customer"]:
        raise ApiError("標案請填寫招標機關／終端業主")
    if o["crole"] not in PM_CROLES:
        raise ApiError("標案請選擇我方承攬角色（主標商、共同投標、分包商）")
    me = my_company(c)
    out = []

    def base(x, label):
        name = txt(x.get("name"))
        if not name:
            raise ApiError("%s請填寫公司名稱" % label)
        if len(name) > 100:
            raise ApiError("%s公司名稱不超過 100 字" % label)
        return {"name": name, "tax_id": tax_id_check(x.get("tax_id"), "%s「%s」的" % (label, name))}
    if o["crole"] == "主標商":
        if jv or sub:
            raise ApiError("主標商不需設定共同投標成員或分包路徑")
        return []
    if o["crole"] == "共同投標":
        if sub:
            raise ApiError("共同投標不能設定分包路徑")
        leads = [x for x in jv if x.get("is_lead")]
        if len(leads) != 1:
            raise ApiError("共同投標須指定一家（且只能一家）主導公司")
        if len(jv) < 2:
            raise ApiError("共同投標須至少一家聯合提案公司")
        tot = 0.0
        for i, x in enumerate(jv):
            label = "主導公司" if x.get("is_lead") else "聯合提案公司第 %d 家" % i
            r = base(x, label)
            for prev in out:
                if co_same(prev, r):
                    raise ApiError("共同投標成員重複：「%s」" % r["name"])
            ratio = None
            if txt(x.get("ratio")):
                ratio = num(str(x["ratio"]).replace("%", ""))
                if ratio is None or ratio < 0 or ratio > 100:
                    raise ApiError("「%s」的承攬比例須為 0～100%%" % r["name"])
                ratio = float(decimal.Decimal(str(ratio)).quantize(decimal.Decimal("0.01"), rounding=decimal.ROUND_HALF_UP))
                tot += ratio
            amount = int_amount(x.get("amount"), "「%s」的承攬金額（未稅）" % r["name"]) if txt(x.get("amount")) else None
            if amount is not None and amount < 0:
                raise ApiError("「%s」的承攬金額不可為負數" % r["name"])
            items = [txt(t) for t in (x.get("items") or []) if txt(t)]
            if len(items) > 50 or any(len(t) > 100 for t in items):
                raise ApiError("「%s」的負責工項最多 50 筆、每筆 100 字以內" % r["name"])
            r.update(kind="jv", seq=i, is_lead=1 if x.get("is_lead") else 0, is_prime=0, pending=0, ratio=ratio, amount=amount,
                     items=json.dumps(items, ensure_ascii=False), note=txt(x.get("note")))
            out.append(r)
        if round(tot, 2) > 100:
            raise ApiError("承攬比例合計 %s%% 超過 100%%" % ("%g" % round(tot, 2)))
        if not any(co_same(r, me) for r in out):
            raise ApiError("我方（%s）須為主導公司或聯合提案公司其中之一" % me["name"])
        return out
    # 分包商
    if jv:
        raise ApiError("分包商不能設定共同投標成員")
    if not sub:
        raise ApiError("分包商請至少填寫直接上包商")
    owner = {"name": o["customer"], "tax_id": None}
    for i, x in enumerate(sub):
        last = i == len(sub) - 1
        label = "直接上包商" if last else ("主標商" if i == 0 and x.get("is_prime") else "中間承攬商第 %d 層" % (i + 1))
        r = base(x, label)
        if co_same(r, me):
            raise ApiError("分包路徑不可包含我方（%s）" % me["name"])
        if co_same(r, owner):
            raise ApiError("分包路徑不可包含招標機關／終端業主（%s）" % r["name"])
        for prev in out:
            if co_same(prev, r):
                raise ApiError("分包路徑公司重複：「%s」" % r["name"])
        if x.get("is_prime") and i != 0:
            raise ApiError("只有最上層（最接近業主）的公司可以標示為主標商")
        r.update(kind="sub", seq=i, is_lead=0, is_prime=1 if x.get("is_prime") else 0, pending=1 if x.get("pending") else 0,
                 ratio=None, amount=None, items="[]", note=txt(x.get("note")))
        out.append(r)
    return out


def pm_parties_get(c, pid):
    out = rows(c.execute("SELECT * FROM pm_parties WHERE project_id=? ORDER BY kind, seq, id", (pid,)))
    for x in out:
        x["items"] = json.loads(x["items"] or "[]")
    return out


def pm_parties_text(ps):
    """更新歷程用：承攬關係的文字摘要"""
    jv = [x for x in ps if x["kind"] == "jv"]
    sub = [x for x in ps if x["kind"] == "sub"]
    out = []
    if jv:
        out.append("共同投標：" + "；".join("%s%s%s%s%s" % (
            "【主導】" if x["is_lead"] else "", x["name"], "（%s）" % x["tax_id"] if x.get("tax_id") else "",
            " %g%%" % x["ratio"] if x.get("ratio") is not None else "", " %s 元" % fmt_num(x["amount"]) if x.get("amount") is not None else "")
            for x in jv))
    if sub:
        out.append("分包路徑：" + " → ".join("%s%s%s" % (x["name"], "（主標商）" if x["is_prime"] else "", "（待確認）" if x["pending"] else "")
                                             for x in sub) + "（直接上包商）")
    return "；".join(out)


def pm_parties_save(c, pid, ps):
    c.execute("DELETE FROM pm_parties WHERE project_id=?", (pid,))
    cols = ("project_id", "kind", "seq", "name", "tax_id", "is_lead", "is_prime", "pending", "ratio", "amount", "items", "note")
    for r in ps:
        r = dict(r, project_id=pid)
        c.execute("INSERT INTO pm_parties(%s) VALUES(%s)" % (",".join(cols), ",".join("?" * len(cols))), [r.get(k) for k in cols])


# ---------- 專案關係圖（v0.79）：組織／人員節點＋關係連線；整張圖一次儲存
PM_G_KINDS = {"org": "組織", "person": "人員"}
PM_G_DIRS = {0: "單向", 1: "雙向", 2: "無方向"}
PM_G_MAX = (300, 600)


PM_G_CROSS = "x"     # v0.87：跨組織的人員連線（對外窗口）


def pm_graph_migrate(c, pid):
    """v0.87：舊關係圖（scope 為 NULL）拆成分包組織圖與人員組織圖。
    人員有「隸屬」連到組織者搬進該組織的人員組織圖（隸屬連線移除）；同一張圖內的連線跟著搬；
    兩端在不同圖的人員連線改為對外窗口（scope='x'）；沒有隸屬的人員留在分包組織圖。"""
    ns = rows(c.execute("SELECT nid, kind, scope FROM pm_gnodes WHERE project_id=?", (pid,)))
    kind = {n["nid"]: n["kind"] for n in ns}
    sc = {n["nid"]: (n["scope"] or "") for n in ns if n["scope"] is not None}
    es = rows(c.execute("SELECT id, src, dst, rtype FROM pm_gedges WHERE project_id=? AND scope IS NULL ORDER BY id", (pid,)))
    member = {}
    for e in es:
        if e["rtype"] == "隸屬":
            for a, b in ((e["src"], e["dst"]), (e["dst"], e["src"])):
                if kind.get(a) == "person" and kind.get(b) == "org" and a not in member and a not in sc:
                    member[a] = (b, e["id"])
    for n in ns:
        if n["scope"] is None:
            sc[n["nid"]] = member[n["nid"]][0] if n["nid"] in member else ""
            c.execute("UPDATE pm_gnodes SET scope=? WHERE project_id=? AND nid=?", (sc[n["nid"]], pid, n["nid"]))
    drop = {v[1] for v in member.values()}
    for e in es:
        if e["id"] in drop:
            c.execute("DELETE FROM pm_gedges WHERE id=?", (e["id"],))
            continue
        a, b = sc.get(e["src"], ""), sc.get(e["dst"], "")
        s = a if a == b else PM_G_CROSS
        c.execute("UPDATE pm_gedges SET scope=? WHERE id=?", (s, e["id"]))


def pm_graph_rows(c, pid, scope):
    ns = rows(c.execute("""SELECT nid AS id, kind, name, role, tax_id, title, prole, phone, email, note, works, works_show, x, y, talign, style
                           FROM pm_gnodes WHERE project_id=? AND COALESCE(scope,'')=? ORDER BY id""", (pid, scope)))
    es = rows(c.execute("""SELECT eid AS id, src AS s, dst AS t, rtype AS type, bidir AS dir, label, sport, tport, bend, style
                           FROM pm_gedges WHERE project_id=? AND COALESCE(scope,'')=? ORDER BY id""", (pid, scope)))
    for r in ns + es:
        try:
            r["style"] = json.loads(r["style"]) if r.get("style") else None
        except (TypeError, ValueError):
            r["style"] = None
    return ns, es


def pm_graph_get(c, pid, scope=""):
    """scope＝''：分包組織圖（另回各組織的人員數）；scope＝組織節點編號：該組織的人員組織圖（另回對外窗口、可連的對象）"""
    ns, es = pm_graph_rows(c, pid, scope)
    out = {"nodes": ns, "edges": es, "scope": scope}
    allp = rows(c.execute("SELECT nid, kind, name, title, prole, scope FROM pm_gnodes WHERE project_id=?", (pid,)))
    orgs = {n["nid"]: n["name"] for n in allp if n["kind"] == "org" and not n["scope"]}
    if not scope:
        cnt = {}
        for n in allp:
            if n["kind"] == "person" and n["scope"]:
                cnt[n["scope"]] = cnt.get(n["scope"], 0) + 1
        out["people"] = cnt
        return out
    if scope not in orgs:
        raise ApiError("找不到這個組織（可能已從分包組織圖移除）", 404)
    out["org"] = next(dict(n, id=n["id"]) for n in pm_graph_rows(c, pid, "")[0] if n["id"] == scope)
    mine = {n["id"] for n in ns}
    info = {n["nid"]: n for n in allp}
    who = lambda k: info.get(k) or {}
    cross = []
    for e in rows(c.execute("""SELECT eid AS id, src AS s, dst AS t, rtype AS type, bidir AS dir, label FROM pm_gedges
                               WHERE project_id=? AND scope=? ORDER BY id""", (pid, PM_G_CROSS))):
        if e["s"] in mine or e["t"] in mine:
            cross.append(e)
        elif scope in (e["s"], e["t"]):
            cross.append(dict(e, ro=True))              # 對方以「本組織」為對象建立的窗口：只顯示，由對方維護
    out["cross"] = cross
    # 其他組織的人員與組織（對外窗口可連的對象）
    out["others"] = [{"id": n["nid"], "kind": n["kind"], "name": n["name"], "title": n["prole"] or n["title"],
                      "org_id": n["scope"] if n["kind"] == "person" else n["nid"],
                      "org": orgs.get(n["scope"] if n["kind"] == "person" else n["nid"], "未指定組織")}
                     for n in allp if n["nid"] not in mine and n["nid"] != scope and (n["kind"] == "org" or n["scope"])]
    return out


# v0.82：方框與連線的外觀（編輯器工具列設定）；只接受白名單內的鍵與合理範圍，其餘忽略
PM_G_NSTYLE = {"w": (80, 600), "h": (30, 400), "sw": (0, 8), "fs1": (8, 40), "fs2": (8, 40)}
PM_G_NCOLOR = ("fill", "stroke", "c1", "c2")
PM_G_ESTYLE = {"w": (0.5, 10)}
PM_G_FIT = ("box", "text")      # v0.106：box＝圖框依文字調整大小、text＝文字依圖框調整字級
PM_G_HA = ("l", "c", "r")         # v0.107：每列文字的水平對齊（ha1、ha2＝第 1、2 行，hw＝承攬工項；hwl＝承攬工項逐行，「-」＝用 hw）
PM_G_DASH = ("solid", "dash", "dot", "dashdot")


def hist_names(c, out):
    """更新歷程的人員姓名：帳號姓名優先，沒有時以 Email 對應人員管理的中文姓名（v0.83）"""
    ems = {(x.get("user_email") or "").lower() for x in out if not x.get("user_name") and x.get("user_email")}
    st = {}
    if ems:
        for r in c.execute("SELECT name_zh, email FROM staff WHERE email IS NOT NULL AND email<>''"):
            e = (r["email"] or "").strip().lower()
            if e in ems and e not in st:
                st[e] = r["name_zh"]
    for x in out:
        x["user_name"] = x.get("user_name") or st.get((x.get("user_email") or "").lower()) or ""
    return out


def pm_graph_style(v, nums, cols, bools=(), enums=None, pats=None):
    if isinstance(v, str):
        try:
            v = json.loads(v)
        except ValueError:
            return None
    if not isinstance(v, dict):
        return None
    out = {}
    for k, (lo, hi) in nums.items():
        try:
            x = float(v.get(k))
        except (TypeError, ValueError):
            continue
        if x == x and lo <= x <= hi:
            out[k] = round(x, 1)
    for k in cols:
        x = v.get(k)
        if isinstance(x, str) and re.fullmatch(r"#[0-9a-fA-F]{6}", x):
            out[k] = x.lower()
    for k in bools:
        if isinstance(v.get(k), bool):
            out[k] = v[k]
    for k, allow in (enums or {}).items():
        if v.get(k) in allow:
            out[k] = v[k]
    for k, rx in (pats or {}).items():
        if isinstance(v.get(k), str) and re.fullmatch(rx, v[k]):
            out[k] = v[k]
    return json.dumps(out, sort_keys=True) if out else None


def pm_graph_clean(c, d, scope="", pid=None):
    roles, rels = opt_list(c, "pm_org_role"), opt_list(c, "pm_rel")
    nodes = [x for x in (d.get("nodes") or []) if isinstance(x, dict)] if isinstance(d.get("nodes"), list) else []
    edges = [x for x in (d.get("edges") or []) if isinstance(x, dict)] if isinstance(d.get("edges"), list) else []
    if len(nodes) > PM_G_MAX[0] or len(edges) > PM_G_MAX[1]:
        raise ApiError("關係圖最多 %d 個節點、%d 條連線" % PM_G_MAX)

    def cut(v, n, who, label):
        v = txt(v)
        if v and len(v) > n:
            raise ApiError("%s的%s太長（最多 %d 字）" % (who, label, n))
        return v

    def num(v):
        try:
            v = float(v)
        except (TypeError, ValueError):
            return 0.0
        return round(max(-50000.0, min(50000.0, v)), 1) if v == v else 0.0

    out_n, names = [], {}
    for i, n in enumerate(nodes, 1):
        nid = txt(n.get("id"))
        if not nid or not re.fullmatch(r"[A-Za-z0-9_-]{1,24}", nid) or nid in names:
            raise ApiError("第 %d 個節點的編號不正確" % i)
        kind = n.get("kind")
        if kind not in PM_G_KINDS:
            raise ApiError("第 %d 個節點的類型不正確" % i)
        if scope and kind != "person":
            raise ApiError("人員組織圖只能放人員方框")
        name = cut(n.get("name"), 80, "第 %d 個節點" % i, "名稱")
        if not name:
            raise ApiError("第 %d 個%s節點沒有名稱" % (i, PM_G_KINDS[kind]))
        who = "%s「%s」" % (PM_G_KINDS[kind], name)
        o = {"nid": nid, "kind": kind, "name": name, "role": None, "tax_id": None, "title": None, "prole": None, "phone": None, "email": None, "works": None, "works_show": None,
             "note": cut(n.get("note"), 500, who, "備註"), "x": num(n.get("x")), "y": num(n.get("y")),
             "talign": txt(n.get("talign")) if re.fullmatch(r"[lcr][tmb]", txt(n.get("talign")) or "") else None,
             "style": pm_graph_style(n.get("style"), PM_G_NSTYLE, PM_G_NCOLOR, ("b1", "b2"), {"fit": PM_G_FIT, "ha1": PM_G_HA, "ha2": PM_G_HA, "hw": PM_G_HA},
                                    {"hwl": r"[lcr-]{1,250}"})}
        if kind == "org":
            o["role"] = txt(n.get("role"))
            if o["role"] and o["role"] not in roles:
                raise ApiError("%s的組織角色「%s」不在選單中（管理後台 → 選單管理 → 組織角色）" % (who, o["role"]))
            o["tax_id"] = tax_id_check(n.get("tax_id"), who)
            o["works"] = cut(n.get("works"), 500, who, "承攬工項")
            o["works_show"] = 1 if n.get("works_show") in (1, True, "1") else 0
            for x in out_n:
                if x["kind"] == "org" and co_same({"name": x["name"], "tax_id": x["tax_id"]}, {"name": name, "tax_id": o["tax_id"]}):
                    raise ApiError("組織「%s」與「%s」重複（名稱或統一編號相同）" % (name, x["name"]))
        else:
            o["title"] = cut(n.get("title"), 60, who, "職稱")
            o["prole"] = cut(n.get("prole"), 60, who, "專案職務")         # v0.88：在本案擔任的角色（職稱＝公司正式職稱）
            o["phone"] = cut(n.get("phone"), 40, who, "電話")
            o["email"] = cut(n.get("email"), 120, who, "Email")
            if o["email"] and not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", o["email"]):
                raise ApiError("%s的 Email 格式不正確" % who)
        names[nid] = name
        out_n.append(o)
    out_e, eids, seen = [], set(), set()
    for i, e in enumerate(edges, 1):
        eid = txt(e.get("id"))
        if not eid or not re.fullmatch(r"[A-Za-z0-9_-]{1,24}", eid) or eid in eids:
            raise ApiError("第 %d 條連線的編號不正確" % i)
        s, t = txt(e.get("s")), txt(e.get("t"))
        if s not in names or t not in names:
            raise ApiError("第 %d 條連線的端點不存在" % i)
        if s == t:
            raise ApiError("「%s」的連線不能連到自己" % names[s])
        typ = txt(e.get("type"))
        if typ not in rels:
            raise ApiError("「%s」與「%s」的關係類型「%s」不在選單中（管理後台 → 選單管理 → 關係類型）" % (names[s], names[t], typ or "未選"))
        try:
            dr = int(e.get("dir") or 0)
        except (TypeError, ValueError):
            dr = -1
        if dr not in PM_G_DIRS:
            raise ApiError("第 %d 條連線的方向不正確" % i)
        key = (typ,) + ((s, t) if dr == 0 else tuple(sorted((s, t))))
        if key in seen:
            raise ApiError("「%s」與「%s」已有「%s」連線" % (names[s], names[t], typ))
        seen.add(key)
        eids.add(eid)
        port = lambda v: v if v in ("t", "b", "l", "r") else None
        out_e.append({"eid": eid, "src": s, "dst": t, "rtype": typ, "bidir": dr, "sport": port(e.get("sport")), "tport": port(e.get("tport")),
                      "bend": num(e.get("bend")) if e.get("bend") not in (None, "") else None,
                      "style": pm_graph_style(e.get("style"), PM_G_ESTYLE, ("c",), (), {"d": PM_G_DASH}),
                      "label": cut(e.get("label"), 60, "「%s」與「%s」的連線" % (names[s], names[t]), "說明")})
    if pid is not None:
        # 節點編號在整個專案內不可重複（其他圖已用過的編號不可再用）
        used = {r["nid"] for r in c.execute("SELECT nid FROM pm_gnodes WHERE project_id=? AND COALESCE(scope,'')<>?", (pid, scope))}
        if scope:
            used.add(scope)
        for o in out_n:
            if o["nid"] in used:
                raise ApiError("「%s」的節點編號與其他圖重複，請重新整理後再試" % o["name"])
    return out_n, out_e


def pm_graph_cross_clean(c, pid, scope, d, mine):
    """人員組織圖的對外窗口：一端是本組織的人員，另一端是其他組織的人員或組織"""
    rels = opt_list(c, "pm_rel")
    items = d.get("cross") if isinstance(d.get("cross"), list) else []
    other = {r["nid"]: dict(r) for r in c.execute(
        "SELECT nid, kind, name, scope FROM pm_gnodes WHERE project_id=? AND COALESCE(scope,'')<>?", (pid, scope))}
    other = {k: v for k, v in other.items() if k != scope and (v["kind"] == "org" or v["scope"])}
    out, seen, eids = [], set(), set()
    for i, e in enumerate(items, 1):
        if not isinstance(e, dict):
            continue
        s, t = txt(e.get("s")), txt(e.get("t"))
        if s not in mine and t in mine:
            s, t = t, s
        if s not in mine or t not in other:
            raise ApiError("第 %d 個對外窗口的人員不存在（可能已被移除），請重新整理後再試" % i)
        typ = txt(e.get("type"))
        if typ not in rels:
            raise ApiError("對外窗口「%s」的關係類型不在選單中" % mine[s])
        try:
            dr = int(e.get("dir") or 0)
        except (TypeError, ValueError):
            dr = -1
        if dr not in PM_G_DIRS:
            raise ApiError("第 %d 個對外窗口的方向不正確" % i)
        key = (typ, s, t)
        if key in seen:
            raise ApiError("「%s」與「%s」已有「%s」對外窗口" % (mine[s], other[t]["name"], typ))
        seen.add(key)
        eid = txt(e.get("id"))
        if not eid or not re.fullmatch(r"[A-Za-z0-9_-]{1,24}", eid) or eid in eids:
            raise ApiError("第 %d 個對外窗口的編號不正確" % i)
        eids.add(eid)
        lb = txt(e.get("label"))
        if lb and len(lb) > 60:
            raise ApiError("對外窗口的說明太長（最多 60 字）")
        out.append({"eid": eid, "src": s, "dst": t, "rtype": typ, "bidir": dr, "label": lb, "sport": None, "tport": None, "bend": None, "style": None})
    return out


PM_G_NC = ("project_id", "scope", "nid", "kind", "name", "role", "tax_id", "title", "prole", "phone", "email", "note", "works", "works_show", "x", "y", "talign", "style")
PM_G_EC = ("project_id", "scope", "eid", "src", "dst", "rtype", "bidir", "label", "sport", "tport", "bend", "style")


def pm_graph_insert(c, pid, scope, ns, es):
    for r in ns:
        r = dict(r, project_id=pid, scope=scope)
        c.execute("INSERT INTO pm_gnodes(%s) VALUES(%s)" % (",".join(PM_G_NC), ",".join("?" * len(PM_G_NC))), [r.get(k) for k in PM_G_NC])
    for r in es:
        r = dict(r, project_id=pid, scope=r.get("scope", scope))
        c.execute("INSERT INTO pm_gedges(%s) VALUES(%s)" % (",".join(PM_G_EC), ",".join("?" * len(PM_G_EC))), [r.get(k) for k in PM_G_EC])


def pm_graph_save(c, pid, ns, es, scope="", cross=None):
    """只取代這一張圖；分包組織圖移除的組織連同其人員組織圖一併刪除；移除的人員連同對外窗口刪除"""
    old_ids = [r["nid"] for r in c.execute("SELECT nid FROM pm_gnodes WHERE project_id=? AND COALESCE(scope,'')=?", (pid, scope))]
    keep = {n["nid"] for n in ns}
    gone = [x for x in old_ids if x not in keep]
    dropped = 0
    if not scope:
        for oid in gone:
            dropped += c.execute("SELECT COUNT(*) AS n FROM pm_gnodes WHERE project_id=? AND scope=?", (pid, oid)).fetchone()["n"]
            gone += [r["nid"] for r in c.execute("SELECT nid FROM pm_gnodes WHERE project_id=? AND scope=?", (pid, oid))]
            c.execute("DELETE FROM pm_gnodes WHERE project_id=? AND scope=?", (pid, oid))
            c.execute("DELETE FROM pm_gedges WHERE project_id=? AND scope=?", (pid, oid))
    for x in gone:
        c.execute("DELETE FROM pm_gedges WHERE project_id=? AND scope=? AND (src=? OR dst=?)", (pid, PM_G_CROSS, x, x))
    c.execute("DELETE FROM pm_gnodes WHERE project_id=? AND COALESCE(scope,'')=?", (pid, scope))
    c.execute("DELETE FROM pm_gedges WHERE project_id=? AND COALESCE(scope,'')=?", (pid, scope))
    if cross is not None:
        for x in keep:
            c.execute("DELETE FROM pm_gedges WHERE project_id=? AND scope=? AND (src=? OR dst=?)", (pid, PM_G_CROSS, x, x))
        es = es + [dict(e, scope=PM_G_CROSS) for e in cross]
    pm_graph_insert(c, pid, scope, ns, es)
    return dropped


def pm_graph_diff(old, ns, es, names=None):
    """回傳 (內容是否有變, 變更清單)；只移動位置不算內容變更；names：其他圖節點的名稱（對外窗口用）"""
    on = {n["id"]: n for n in old["nodes"]}
    nn = {n["nid"]: n for n in ns}
    names = names or {}
    nm = lambda d, k: (d.get(k) or {}).get("name") or names.get(k) or "?"
    ek = lambda s, t, typ, dr: "%s %s %s（%s）" % (s, {0: "→", 1: "↔", 2: "—"}.get(dr, "→"), t, typ)
    flds = ("kind", "name", "role", "tax_id", "title", "prole", "phone", "email", "note", "works")
    add = [n["name"] for k, n in nn.items() if k not in on]
    rem = [n["name"] for k, n in on.items() if k not in nn]
    mod = [n["name"] for k, n in nn.items() if k in on and any((on[k].get(f) or None) != (n.get(f) or None) for f in flds)]
    oe = {ek(nm(on, e["s"]), nm(on, e["t"]), e["type"], e["dir"]) + ("：" + e["label"] if e.get("label") else "") for e in old["edges"]}
    ne = {ek(nm(nn, e["src"]), nm(nn, e["dst"]), e["rtype"], e["bidir"]) + ("：" + e["label"] if e.get("label") else "") for e in es}
    ch = []
    if add:
        ch.append({"label": "新增節點", "old": "", "new": "、".join(add)})
    if rem:
        ch.append({"label": "移除節點", "old": "、".join(rem), "new": ""})
    if mod:
        ch.append({"label": "修改節點", "old": "", "new": "、".join(mod)})
    if oe - ne:
        ch.append({"label": "移除連線", "old": "；".join(sorted(oe - ne)), "new": ""})
    if ne - oe:
        ch.append({"label": "新增連線", "old": "", "new": "；".join(sorted(ne - oe))})
    return bool(ch), ch


def pm_graph_text(ns, es):
    return "組織 %d、人員 %d、連線 %d" % (sum(1 for n in ns if n["kind"] == "org"), sum(1 for n in ns if n["kind"] == "person"), len(es))


def pm_structure_from_tpl(c, tpl_id):
    t = c.execute("SELECT * FROM pm_templates WHERE id=?", (tpl_id,)).fetchone()
    if not t:
        raise ApiError("找不到生命週期範本")
    phases = []
    for ph in c.execute("SELECT * FROM pm_tpl_phases WHERE tpl_id=? ORDER BY sort, id", (tpl_id,)).fetchall():
        checks = [dict(x, items=json.loads(x["items"] or "[]")) for x in
                  rows(c.execute("SELECT * FROM pm_tpl_checks WHERE phase_id=? ORDER BY sort, id", (ph["id"],)))]
        phases.append({"name": ph["name"], "days": ph["days"], "checks": checks})
    return t, phases


def pm_structure_from_project(c, pid):
    p = c.execute("SELECT * FROM pm_projects WHERE id=?", (pid,)).fetchone()
    if not p:
        raise ApiError("找不到作為範本的專案")
    phases = []
    for ph in c.execute("SELECT * FROM pm_phases WHERE project_id=? ORDER BY sort, id", (pid,)).fetchall():
        days = None
        if ph["plan_start"] and ph["plan_end"]:
            try:
                days = (datetime.date.fromisoformat(ph["plan_end"]) - datetime.date.fromisoformat(ph["plan_start"])).days + 1
            except ValueError:
                days = None
        checks = [{"name": x["name"], "descr": x["descr"], "required": x["required"], "role": x["role"], "due_days": x["due_days"],
                   "need_file": x["need_file"], "items": [{"text": i["text"], "done": False} for i in json.loads(x["items"] or "[]")]}
                  for x in c.execute("SELECT * FROM pm_checks WHERE phase_id=? ORDER BY sort, id", (ph["id"],))]
        phases.append({"name": ph["name"], "days": days, "checks": checks})
    return p, phases


def pm_plan_dates(start, phases):
    """依各階段天數，由開始日依序排出預計起訖日（天數空白者不排）"""
    out, cur = [], start
    for ph in phases:
        d = ph.get("days")
        if cur and d:
            end = pm_add_days(cur, int(d) - 1)
            out.append((cur, end))
            cur = pm_add_days(end, 1)
        else:
            out.append((cur if cur and d else None, None))
    return out


def pm_recalc_due(c, phase_id):
    """查核點預計完成日＝階段開始日（實際開始，否則預計開始）＋ N 天；手動指定者不變"""
    ph = c.execute("SELECT * FROM pm_phases WHERE id=?", (phase_id,)).fetchone()
    base = ph and (ph["act_start"] or ph["plan_start"])
    for k in c.execute("SELECT id, due_days FROM pm_checks WHERE phase_id=? AND due_manual=0 AND due_days IS NOT NULL", (phase_id,)).fetchall():
        c.execute("UPDATE pm_checks SET due_date=? WHERE id=?", (pm_add_days(base, k["due_days"]) if base else None, k["id"]))


def pm_apply(c, user, p, phases, src_label, tpl_id=None):
    """套用範本（或其他專案）：建立專案自己的階段與查核點；已完成、不適用的查核點保留"""
    pid = p["id"]
    old_ph = {r["id"]: r for r in c.execute("SELECT * FROM pm_phases WHERE project_id=?", (pid,)).fetchall()}
    cur_name = old_ph[p["cur_phase_id"]]["name"] if p["cur_phase_id"] in old_ph else None
    keep = c.execute("SELECT * FROM pm_checks WHERE project_id=? AND status IN (?,?)", (pid, PM_ACT, PM_NA)).fetchall()
    drop = [r["id"] for r in c.execute("SELECT id FROM pm_checks WHERE project_id=? AND status NOT IN (?,?)", (pid, PM_ACT, PM_NA)).fetchall()]
    for fid_row in c.execute("SELECT * FROM pm_files WHERE check_id IN (%s)" % ",".join("?" * len(drop)), drop).fetchall() if drop else []:
        pm_file_remove(fid_row, c)
    if drop:
        c.execute("DELETE FROM pm_files WHERE check_id IN (%s)" % ",".join("?" * len(drop)), drop)
        c.execute("DELETE FROM pm_checks WHERE id IN (%s)" % ",".join("?" * len(drop)), drop)
    start = p["open_date"] or datetime.date.today().isoformat()
    plans = pm_plan_dates(start, phases)
    name2new, new_ids = {}, []
    for i, ph in enumerate(phases):
        nid = c.execute("INSERT INTO pm_phases(project_id, name, sort, plan_start, plan_end) VALUES(?,?,?,?,?)",
                        (pid, ph["name"], i, plans[i][0], plans[i][1])).lastrowid
        name2new.setdefault(ph["name"], nid)
        new_ids.append(nid)
        for j, k in enumerate(ph["checks"]):
            c.execute("""INSERT INTO pm_checks(project_id, phase_id, name, descr, required, items, role, due_days, need_file, sort, status)
                         VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                      (pid, nid, k["name"], k.get("descr"), 1 if k.get("required") else 0,
                       json.dumps(pm_items(k.get("items")), ensure_ascii=False), k.get("role"), k.get("due_days"),
                       1 if k.get("need_file") else 0, j, PM_TODO))
    if not new_ids:
        raise ApiError("範本沒有任何階段")
    for k in keep:
        nph = name2new.get(old_ph[k["phase_id"]]["name"] if k["phase_id"] in old_ph else None, new_ids[0])
        c.execute("UPDATE pm_checks SET phase_id=?, sort=1000+sort WHERE id=?", (nph, k["id"]))
    for m in c.execute("SELECT id, phase_id FROM pm_members WHERE project_id=? AND phase_id IS NOT NULL", (pid,)).fetchall():
        c.execute("UPDATE pm_members SET phase_id=? WHERE id=?", (name2new.get(old_ph[m["phase_id"]]["name"]) if m["phase_id"] in old_ph else None, m["id"]))
    if old_ph:
        c.execute("DELETE FROM pm_phases WHERE id IN (%s)" % ",".join("?" * len(old_ph)), list(old_ph))
    cur = name2new.get(cur_name) or new_ids[0]
    c.execute("UPDATE pm_phases SET act_start=COALESCE(act_start, ?) WHERE id=?", (start, cur))
    for nid in new_ids:
        pm_recalc_due(c, nid)
    c.execute("UPDATE pm_projects SET tpl_id=?, tpl_name=?, cur_phase_id=?, updated_at=? WHERE id=?", (tpl_id, src_label, cur, now(), pid))
    audit(c, user, "套用生命週期", pm_label(p), "來源：%s；階段 %d 個；保留已完成／不適用查核點 %d 項" % (src_label, len(phases), len(keep)),
          rec=("pm_projects", pid))


# ================================================================ 合約（v0.89）
# 合約審閱與往來追蹤：獨立於專案（可選填對應專案）；進度紀錄與版本檔案分開；檔案每次上傳自動編 V1、V2…，舊版保留
CT_NO_PREFIX = "InSynerger-S"          # 合約編號（審查）：前綴＋西元年＋4 碼流水號
CT_DONE = ("雙方已用印（完成）", "已終止／取消")     # 視為結案的合約進度（系統固定）
CT_FIELDS = ("review_no", "formal_no", "status", "ctype", "name", "party_a", "party_b", "counterparty", "summary", "applicant",
             "start_date", "end_date", "amount", "our_contact", "client_contact", "project_id", "note")
CT_LABELS = {"review_no": "合約編號（審查）", "formal_no": "正式合約編號", "status": "合約進度", "ctype": "類型", "name": "合約名稱",
             "party_a": "甲方", "party_b": "乙方", "counterparty": "對造方", "summary": "合約摘要", "applicant": "申請人／信箱",
             "start_date": "合約起始日", "end_date": "合約終止日", "amount": "合約金額（未稅）", "our_contact": "我方窗口",
             "client_contact": "對方窗口", "project_id": "對應專案", "note": "備註"}
# 匯入範本欄位（與《合約審閱申請表》相同，另加合約金額、對應專案）
CT_IMPORT = [("status", "合約進度"), ("party_a", "甲方"), ("party_b", "乙方"), ("review_no", "合約編號(審查)"), ("formal_no", "正式合約編號"),
             ("ctype", "類型"), ("name", "合約名稱"), ("counterparty", "對造方"), ("summary", "合約摘要"), ("applicant", "申請人/信箱"),
             ("start_date", "合約起始日"), ("end_date", "合約終止日"), ("our_contact", "思納捷窗口"), ("client_contact", "業主窗口"),
             ("amount", "合約金額(未稅)"), ("project", "對應專案(案件ID)"), ("note", "備註")]
CT_ALIAS = {"我方窗口": "our_contact", "對方窗口": "client_contact", "合約編號（審查）": "review_no", "合約編號": "review_no",
            "正式合約編號": "formal_no", "申請人": "applicant", "合約金額": "amount", "合約金額（未稅）": "amount", "對應專案": "project",
            "案件ID": "project", "合約類型": "ctype", "進度": "status"}


# ---------- 專案重要時程（v0.92，依《專案重要時程設定 需求書》v1.0）
MS_PHASES = ["標前規劃", "招標", "評選決標", "簽約", "履約", "報竣", "驗收", "結案", "保固", "維運"]
MS_GROUPS = [("標前及招標", ["標前規劃", "招標", "評選決標"]), ("契約及履約", ["簽約", "履約"]), ("報竣及驗收", ["報竣", "驗收"]),
             ("結案", ["結案"]), ("保固及維運", ["保固", "維運"])]
MS_REQ = {"optional": "選填", "stage": "階段必填", "cond": "條件式"}
MS_ALL = "全部"                                   # 適用案件來源：空白＝全部
# 與專案既有日期欄位共用（使用者決定 2026-12-19：共用 4 項；決標日期與成案日期分開）
MS_FIELD = {"contract_end_date": "complete_date", "project_close_date": "closed_date",
            "warranty_start_date": "warranty_start", "warranty_end_date": "warranty_end"}
MS_SEED = [("expected_tender_date", "預計招標日期", "標前規劃", "標案", "optional"),
           ("tender_announcement_date", "招標公告日期", "招標", "標案", "stage"),
           ("inquiry_deadline", "疑義截止日期", "招標", "標案", "optional"),        # v0.94：招標公告「疑義期限」
           ("clarify_deadline", "機關釋疑期限", "招標", "標案", "optional"),        # v0.94：招標公告「釋疑期限」
           ("bid_deadline", "投標截止日期", "招標", "標案", "stage"),
           ("bid_open_date", "開標日期", "招標", "標案", "optional"),          # v0.93：招標／決標公告匯入用（使用者決定 2026-12-19）
           ("evaluation_date", "評選日期", "評選決標", "標案", "cond"),
           ("award_date", "決標日期", "評選決標", "標案", "stage"),
           ("contract_sign_date", "契約簽訂日期", "簽約", "", "cond"),
           ("contract_start_date", "契約履約起始日期", "履約", "", "stage"),
           ("contract_end_date", "契約履約截止日期", "履約", "", "stage"),
           ("approved_extended_end_date", "核定展延後履約截止日期", "履約", "", "cond"),
           ("completion_report_date", "實際報竣日期", "報竣", "", "cond"),
           ("expected_acceptance_date", "預計驗收日期", "驗收", "", "optional"),
           ("acceptance_pass_date", "驗收合格日期", "驗收", "", "cond"),
           ("final_payment_received_date", "尾款入帳日期", "結案", "", "cond"),
           ("project_close_date", "專案結案日期", "結案", "", "stage"),
           ("warranty_start_date", "保固起始日期", "保固", "", "cond"),
           ("warranty_end_date", "保固截止日期", "保固", "", "cond"),
           ("maintenance_start_date", "維運起始日期", "維運", "", "cond"),
           ("maintenance_end_date", "維運截止日期", "維運", "", "cond")]
MS_TIME = ("bid_deadline", "bid_open_date")     # v0.94：預設含時間的項目（使用者決定 2026-12-20）
MS_PAIRS = [("tender_announcement_date", "bid_deadline"), ("tender_announcement_date", "inquiry_deadline"), ("inquiry_deadline", "clarify_deadline"), ("contract_start_date", "contract_end_date"),
            ("contract_start_date", "approved_extended_end_date"),
            ("warranty_start_date", "warranty_end_date"), ("maintenance_start_date", "maintenance_end_date")]
# 專案狀態 → 已到達的時程階段（初版只用來提示「待填寫」，不阻擋任何操作；使用者決定 2026-12-19）
MS_REACHED = {"立案": ["標前規劃"], "成案": ["標前規劃", "招標", "評選決標"],
              "執行": ["標前規劃", "招標", "評選決標", "簽約", "履約"],
              "驗收": ["標前規劃", "招標", "評選決標", "簽約", "履約", "報竣", "驗收"],
              "保固": ["標前規劃", "招標", "評選決標", "簽約", "履約", "報竣", "驗收", "保固"],
              "結案": ["標前規劃", "招標", "評選決標", "簽約", "履約", "報竣", "驗收", "結案", "保固"]}


def ms_tables(c):
    c.executescript("""
    CREATE TABLE IF NOT EXISTS pm_ms_defs(id INTEGER PRIMARY KEY AUTOINCREMENT, code TEXT UNIQUE NOT NULL, name TEXT NOT NULL, phase TEXT,
        src TEXT, req TEXT, sort INTEGER DEFAULT 0, active INTEGER DEFAULT 1, field TEXT,
        created_at TEXT, created_by TEXT, updated_at TEXT, updated_by TEXT);
    CREATE TABLE IF NOT EXISTS pm_ms_vals(id INTEGER PRIMARY KEY AUTOINCREMENT, project_id INTEGER NOT NULL, def_id INTEGER NOT NULL, date_value TEXT,
        created_at TEXT, created_by TEXT, updated_at TEXT, updated_by TEXT, UNIQUE(project_id, def_id));
    CREATE INDEX IF NOT EXISTS ix_pm_ms_vals ON pm_ms_vals(project_id);
    CREATE TABLE IF NOT EXISTS pm_tender_items(id INTEGER PRIMARY KEY AUTOINCREMENT, project_id INTEGER NOT NULL, seq INTEGER, item_no TEXT,
        name TEXT, budget INTEGER, ours INTEGER DEFAULT 0, note TEXT);
    CREATE INDEX IF NOT EXISTS ix_pm_tender_items ON pm_tender_items(project_id);
    """)
    if "has_time" not in [r["name"] for r in c.execute("PRAGMA table_info(pm_ms_defs)")]:
        c.execute("ALTER TABLE pm_ms_defs ADD COLUMN has_time INTEGER DEFAULT 0")
        for code in MS_TIME:
            c.execute("UPDATE pm_ms_defs SET has_time=1 WHERE code=?", (code,))
    # 初始 18 項：以永久代碼冪等建立；已存在的代碼不重建、不覆寫管理者的修改
    have = {r["code"]: r["sort"] for r in c.execute("SELECT code, sort FROM pm_ms_defs")}
    prev = 0
    for code, name, phase, src, req in MS_SEED:
        if code in have:
            prev = have[code] or prev
            continue
        # 新增的預設項目排在前一個預設項目之後（之後的項目往後移），不打亂管理者已調整的順序
        c.execute("UPDATE pm_ms_defs SET sort=sort+1 WHERE sort>?", (prev,))
        for k in have:
            if (have[k] or 0) > prev:
                have[k] += 1
        srt = prev + 1
        have[code] = srt
        prev = srt
        c.execute("INSERT INTO pm_ms_defs(code,name,phase,src,req,sort,active,field,has_time,created_at,created_by,updated_at,updated_by) VALUES(?,?,?,?,?,?,1,?,?,?,?,?,?)",
                  (code, name, phase, src, req, srt, MS_FIELD.get(code), 1 if code in MS_TIME else 0, now(), "系統", now(), "系統"))


def ms_defs(c):
    return rows(c.execute("SELECT * FROM pm_ms_defs ORDER BY sort, id"))


def ms_def_show(d):
    return "%s｜%s｜%s｜%s%s" % (d["name"], d.get("phase") or "", d.get("src") or MS_ALL, MS_REQ.get(d.get("req"), d.get("req") or ""),
                              "｜含時間" if d.get("has_time") else "")


def ms_applicable(d, p):
    """啟用中且適用專案的案件來源（未分類＝只適用「全部」）"""
    return bool(d["active"]) and (not d.get("src") or d["src"] == p["src"])


def ms_values(c, p, defs=None):
    defs = defs if defs is not None else ms_defs(c)
    vals = {r["def_id"]: r["date_value"] for r in c.execute("SELECT def_id, date_value FROM pm_ms_vals WHERE project_id=?", (p["id"],))}
    return {d["id"]: (p[d["field"]] if d.get("field") else vals.get(d["id"])) for d in defs}


def ms_project(c, p):
    """專案的重要時程：適用的項目＋曾有值的歷史項目（唯讀）；依生命週期分組"""
    defs = ms_defs(c)
    vals = ms_values(c, p, defs)
    reached = set(MS_REACHED.get(p["status"] or "", []))
    items = []
    for d in defs:
        v, ok = vals.get(d["id"]), ms_applicable(d, p)
        if not ok and not v:
            continue
        hint = ""
        if ok and not v:
            hint = "待填寫" if d["req"] == "stage" and d["phase"] in reached else ("依情境" if d["req"] == "cond" else "")
        items.append({"id": d["id"], "code": d["code"], "name": d["name"], "phase": d["phase"], "src": d.get("src") or "",
                      "req": d["req"], "value": v, "editable": ok, "hist": not ok, "hint": hint, "has_time": d.get("has_time") or 0,
                      "shared": PM_LABELS.get(d["field"]) if d.get("field") else None})
    return {"groups": [{"name": g, "phases": ph} for g, ph in MS_GROUPS], "items": items,
            "todo": sum(1 for x in items if x["hint"] == "待填寫")}


def ms_check_pairs(c, defs, vals):
    by = {d["code"]: d for d in defs}
    for a, b in MS_PAIRS:
        da, db = by.get(a), by.get(b)
        if da and db and vals.get(da["id"]) and vals.get(db["id"]) and vals[da["id"]] > vals[db["id"]]:
            raise ApiError("「%s」不可晚於「%s」" % (da["name"], db["name"]))


def ms_save(c, user, p, d):
    """更新專案重要時程（逐項日期）；停用或不適用的項目不可修改；回傳異動清單"""
    defs = ms_defs(c)
    byid = {x["id"]: x for x in defs}
    cur = ms_values(c, p, defs)
    new = dict(cur)
    inp = d.get("values") if isinstance(d.get("values"), dict) else {}
    for k, v in inp.items():
        if not str(k).isdigit() or int(k) not in byid:
            raise ApiError("時程項目不存在（可能已被調整），請重新整理後再試")
        df = byid[int(k)]
        nv = ms_date(v, df)
        if (nv or None) == (cur.get(df["id"]) or None):
            continue
        if not ms_applicable(df, p):
            raise ApiError("「%s」已停用或不適用此專案，只能查閱不能修改" % df["name"])
        new[df["id"]] = nv
    ms_check_pairs(c, defs, new)
    pw = {"warranty_start": new.get(next((x["id"] for x in defs if x.get("field") == "warranty_start"), -1)),
          "warranty_end": new.get(next((x["id"] for x in defs if x.get("field") == "warranty_end"), -1))}
    if pw["warranty_start"] and pw["warranty_end"] and pw["warranty_end"] < pw["warranty_start"]:
        raise ApiError("保固截止日期不可早於保固起始日期")
    ch = []
    for df in defs:
        a, b = new.get(df["id"]) or None, cur.get(df["id"]) or None
        if a == b:
            continue
        ch.append({"label": df["name"], "old": b or "", "new": a or ""})
        if df.get("field"):
            c.execute("UPDATE pm_projects SET %s=?, updated_at=? WHERE id=?" % df["field"], (a, now(), p["id"]))
        elif a is None:
            c.execute("DELETE FROM pm_ms_vals WHERE project_id=? AND def_id=?", (p["id"], df["id"]))
        elif c.execute("SELECT 1 FROM pm_ms_vals WHERE project_id=? AND def_id=?", (p["id"], df["id"])).fetchone():
            c.execute("UPDATE pm_ms_vals SET date_value=?, updated_at=?, updated_by=? WHERE project_id=? AND def_id=?",
                      (a, now(), user["email"], p["id"], df["id"]))
        else:
            c.execute("INSERT INTO pm_ms_vals(project_id,def_id,date_value,created_at,created_by,updated_at,updated_by) VALUES(?,?,?,?,?,?,?)",
                      (p["id"], df["id"], a, now(), user["email"], now(), user["email"]))
    return ch


def pm_form_ms(c, user, pid, d):
    """專案表單「原始標案資訊」的開標時間、原公告日期、決標日期（v0.106）：寫入重要時程（同一份資料），只處理有送出的項目"""
    if not isinstance(d.get("ms_values"), dict) or not d["ms_values"]:
        return []
    return ms_save(c, user, c.execute("SELECT * FROM pm_projects WHERE id=?", (pid,)).fetchone(), {"values": d["ms_values"]})


def ms_date(v, df):
    """重要時程的值：日期（YYYY-MM-DD）；含時間的項目可為「YYYY-MM-DD HH:MM」（v0.94）"""
    s = txt(v)
    if not s:
        return None
    s = s.replace("T", " ")
    m = re.match(r"^(\S+)\s+(\d{1,2}):(\d{2})(?::\d{2})?$", s)
    d = pm_date(m.group(1) if m else s, df["name"])
    try:
        datetime.date.fromisoformat(d)
    except (ValueError, TypeError):
        raise ApiError("「%s」不是有效的日期：%s" % (df["name"], s))
    if m:
        if not df.get("has_time"):
            raise ApiError("「%s」只能填日期" % df["name"])
        hh, mm = int(m.group(2)), int(m.group(3))
        if hh > 23 or mm > 59:
            raise ApiError("「%s」時間不正確：%s" % (df["name"], s))
        return "%s %02d:%02d" % (d, hh, mm)
    return d


def ms_clean_def(c, d, old=None):
    o = {"name": txt(d.get("name")), "phase": txt(d.get("phase")), "src": txt(d.get("src")) or "", "req": txt(d.get("req")),
         "has_time": 1 if str(d.get("has_time") or "") in ("1", "true", "True") or d.get("has_time") is True else 0}
    if not o["name"]:
        raise ApiError("請填寫時程項目名稱")
    if len(o["name"]) > 40:
        raise ApiError("時程項目名稱不超過 40 字")
    if o["src"] == MS_ALL:
        o["src"] = ""
    if o["phase"] not in MS_PHASES:
        raise ApiError("請選擇生命週期階段")
    if o["src"] and o["src"] not in opt_list(c, "pm_src") and not (old and o["src"] == old.get("src")):
        raise ApiError("案件來源「%s」不在選單中" % o["src"])
    if o["req"] not in MS_REQ:
        raise ApiError("請選擇填寫要求")
    if o["has_time"] and old and old.get("field"):
        raise ApiError("此項目與專案既有日期欄位共用，只能填日期")
    if c.execute("SELECT 1 FROM pm_ms_defs WHERE name=? AND id<>?", (o["name"], old["id"] if old else -1)).fetchone():
        raise ApiError("時程項目「%s」已存在" % o["name"])
    return o


# ---------- 招標文件（v0.93）：資料夾匯入、版本管理；招標／決標公告辨識時程
TD_MAX = 30 * 1024 * 1024
TD_KINDS = ("招標公告", "決標公告")
TD_DATE_TAIL = re.compile(r"[\s_\-－—．.]*[\(（]?(\d{7}|\d{8}|\d{3}[./-]\d{1,2}[./-]\d{1,2}|\d{4}[./-]\d{1,2}[./-]\d{1,2})[\)）]?(更正|修正|版)?$")


def td_tables(c):
    c.executescript("""
    CREATE TABLE IF NOT EXISTS pm_tdocs(id INTEGER PRIMARY KEY AUTOINCREMENT, project_id INTEGER NOT NULL, folder TEXT, doc_key TEXT, title TEXT,
        kind TEXT, ver_seq INTEGER DEFAULT 0, created_at TEXT, created_by TEXT, updated_at TEXT, updated_by TEXT);
    CREATE INDEX IF NOT EXISTS ix_pm_tdocs ON pm_tdocs(project_id);
    CREATE TABLE IF NOT EXISTS pm_tdoc_files(id INTEGER PRIMARY KEY AUTOINCREMENT, doc_id INTEGER NOT NULL, project_id INTEGER NOT NULL, ver INTEGER,
        name TEXT, rel_path TEXT, size INTEGER, sha TEXT, file_date TEXT, path TEXT, uploaded_by TEXT, uploaded_at TEXT);
    CREATE INDEX IF NOT EXISTS ix_pm_tdoc_files ON pm_tdoc_files(doc_id);
    CREATE TABLE IF NOT EXISTS pm_tdoc_blobs(file_id INTEGER PRIMARY KEY, data BLOB);
    CREATE TABLE IF NOT EXISTS pm_tdoc_folders(id INTEGER PRIMARY KEY AUTOINCREMENT, project_id INTEGER NOT NULL, path TEXT NOT NULL, created_at TEXT, created_by TEXT);
    CREATE UNIQUE INDEX IF NOT EXISTS ux_pm_tdoc_folders ON pm_tdoc_folders(project_id, path);
    """)


def td_date_of(s):
    """檔名或資料夾名稱結尾的日期（1150424、20260424、115.04.24…）→ YYYY-MM-DD；沒有回傳 None"""
    m = TD_DATE_TAIL.search(s or "")
    if not m:
        return None
    v = re.sub(r"[./-]", "/", m.group(1))
    try:
        if "/" in v:
            y, mo, d = [int(x) for x in v.split("/")]
        elif len(v) == 7:
            y, mo, d = int(v[:3]), int(v[3:5]), int(v[5:])
        else:
            y, mo, d = int(v[:4]), int(v[4:6]), int(v[6:])
        if y < 1000:
            y += 1911
        return datetime.date(y, mo, d).isoformat()
    except ValueError:
        return None


def td_norm(s):
    """版本比對用：去掉結尾日期（含「更正」等字）、統一全半形與大小寫"""
    s = unicodedata.normalize("NFKC", s or "").strip()
    t = TD_DATE_TAIL.sub("", s).strip(" _-") if td_date_of(s) else s
    return (t or s).lower()


def td_split(rel):
    """相對路徑 → (資料夾, 檔名, 版本比對鍵)；同一資料夾（資料夾名稱也去除日期）且檔名去除日期後相同＝同一文件"""
    parts = [x for x in re.split(r"[\\/]+", rel or "") if x not in ("", ".", "..")]
    if not parts:
        raise ApiError("沒有檔名")
    parts = [re.sub(r'[:*?"<>|\r\n]+', "_", x).strip()[:150] or "_" for x in parts]
    name = parts[-1]
    folder = "/".join(parts[:-1])
    stem, ext = os.path.splitext(name)
    key = "/".join(td_norm(x) for x in parts[:-1]) + "|" + td_norm(stem) + ext.lower()
    return folder, name, key


def td_file_dir(pid):
    return os.path.join(os.path.dirname(DB_PATH), "附件", "招標文件", str(pid))


def td_file_save(c, fid, pid, name, b):
    if PG:
        c.execute("INSERT INTO pm_tdoc_blobs(file_id, data) VALUES(?,?)", (fid, b))
        return "db:%d" % fid
    folder = td_file_dir(pid)
    os.makedirs(folder, exist_ok=True)
    path = os.path.join(folder, "%d_%s" % (fid, name[:150]))
    with open(path, "wb") as fh:
        fh.write(b)
    return path


def td_file_read(c, f):
    if PG:
        r = c.execute("SELECT data FROM pm_tdoc_blobs WHERE file_id=?", (f["id"],)).fetchone()
        if not r:
            raise ApiError("檔案不存在", 404)
        return bytes(r[0])
    try:
        with open(f["path"], "rb") as fh:
            return fh.read()
    except (OSError, TypeError):
        raise ApiError("檔案不存在", 404)


def td_file_remove(f, c=None):
    if PG:
        if c is not None:
            c.execute("DELETE FROM pm_tdoc_blobs WHERE file_id=?", (f["id"],))
        return
    try:
        os.remove(f["path"])
    except (OSError, TypeError):
        pass


def td_list(c, pid):
    docs = rows(c.execute("SELECT * FROM pm_tdocs WHERE project_id=? ORDER BY folder, title", (pid,)))
    fs = collections.defaultdict(list)
    for f in c.execute("""SELECT id, doc_id, ver, name, rel_path, size, file_date, uploaded_by, uploaded_at FROM pm_tdoc_files
                          WHERE project_id=? ORDER BY ver DESC, id DESC""", (pid,)):
        fs[f["doc_id"]].append(dict(f))
    for d in docs:
        d["files"] = fs.get(d["id"], [])
    return [d for d in docs if d["files"]]


def td_add(c, user, p, rel, b, kind=None):
    """新增一個檔案：同一文件且內容相同→略過；同一文件不同內容→新版本；否則新文件"""
    if not b:
        raise ApiError("沒有收到檔案（或檔案是空的）")
    if len(b) > TD_MAX:
        raise ApiError("檔案不可超過 %d MB" % (TD_MAX // 1024 // 1024))
    folder, name, key = td_split(rel)
    sha = hashlib.sha256(b).hexdigest()
    kind = kind or next((k for k in TD_KINDS if k in name), None)        # 檔名含「招標公告」「決標公告」自動標示種類
    doc = c.execute("SELECT * FROM pm_tdocs WHERE project_id=? AND doc_key=?", (p["id"], key)).fetchone()
    if not doc and not folder:
        # 從「匯入招標／決標公告」存入的單一檔案：若其他資料夾已有同名（去日期）文件，成為該文件的新版本
        tail = key.split("|", 1)[1]
        doc = next((r for r in c.execute("SELECT * FROM pm_tdocs WHERE project_id=? ORDER BY updated_at DESC, id DESC", (p["id"],)).fetchall()
                    if (r["doc_key"] or "").split("|", 1)[-1] == tail), None)
        if doc:
            folder = doc["folder"] or ""
    if doc:
        dup = c.execute("SELECT ver FROM pm_tdoc_files WHERE doc_id=? AND sha=?", (doc["id"], sha)).fetchone()
        if dup:
            return {"status": "dup", "doc_id": doc["id"], "ver": dup["ver"], "name": name}
        did = doc["id"]
        ver = max(doc["ver_seq"] or 0, c.execute("SELECT MAX(ver) FROM pm_tdoc_files WHERE doc_id=?", (did,)).fetchone()[0] or 0) + 1
        c.execute("UPDATE pm_tdocs SET title=?, folder=?, ver_seq=?, kind=COALESCE(?, kind), updated_at=?, updated_by=? WHERE id=?",
                  (name, folder, ver, kind, now(), user["email"], did))
        st = "version"
    else:
        ver = 1
        did = c.execute("INSERT INTO pm_tdocs(project_id, folder, doc_key, title, kind, ver_seq, created_at, created_by, updated_at, updated_by) VALUES(?,?,?,?,?,?,?,?,?,?)",
                        (p["id"], folder, key, name, kind, 1, now(), user["email"], now(), user["email"])).lastrowid
        st = "new"
    fid = c.execute("""INSERT INTO pm_tdoc_files(doc_id, project_id, ver, name, rel_path, size, sha, file_date, uploaded_by, uploaded_at)
                       VALUES(?,?,?,?,?,?,?,?,?,?)""", (did, p["id"], ver, name, (folder + "/" if folder else "") + name, len(b), sha,
                                                         td_date_of(os.path.splitext(name)[0]), user["email"], now())).lastrowid
    c.execute("UPDATE pm_tdoc_files SET path=? WHERE id=?", (td_file_save(c, fid, p["id"], name, b), fid))
    return {"status": st, "doc_id": did, "file_id": fid, "ver": ver, "name": name}


def td_seg(x):
    """資料夾名稱（單一層）：去除不可用字元，最多 150 字"""
    x = re.sub(r'[\\/:*?"<>|\r\n]+', "_", unicodedata.normalize("NFC", txt(x) or "")).strip()
    if x in ("", ".", ".."):
        raise ApiError("資料夾名稱不可空白")
    return x[:150]


def td_folder(x):
    """資料夾路徑（多層，以 / 分隔；空白＝未分資料夾）"""
    parts = [y for y in re.split(r"[\\/]+", txt(x) or "") if y.strip() not in ("", ".", "..")]
    return "/".join(td_seg(y) for y in parts)


def td_under(folder, top):
    return folder == top or folder.startswith(top + "/")


def td_all_folders(c, pid):
    """所有資料夾路徑（文件所在的各層＋手動建立的空資料夾，v0.98）"""
    out = set()
    for f in [r["folder"] or "" for r in c.execute("SELECT folder FROM pm_tdocs WHERE project_id=?", (pid,))] + \
             [r["path"] for r in c.execute("SELECT path FROM pm_tdoc_folders WHERE project_id=?", (pid,))]:
        seg = [x for x in f.split("/") if x]
        for i in range(1, len(seg) + 1):
            out.add("/".join(seg[:i]))
    return out


def td_folders_remap(c, pid, old, new):
    """手動建立的資料夾跟著改名或移動"""
    for r in c.execute("SELECT id, path FROM pm_tdoc_folders WHERE project_id=?", (pid,)).fetchall():
        if td_under(r["path"], old):
            np = new + r["path"][len(old):]
            if c.execute("SELECT 1 FROM pm_tdoc_folders WHERE project_id=? AND path=? AND id<>?", (pid, np, r["id"])).fetchone():
                c.execute("DELETE FROM pm_tdoc_folders WHERE id=?", (r["id"],))
            else:
                c.execute("UPDATE pm_tdoc_folders SET path=? WHERE id=?", (np, r["id"]))


def td_mkdir(c, user, p, d):
    """手動建立資料夾（v0.98）：parent 空白＝最上層"""
    parent = td_folder(d.get("parent"))
    if re.search(r"[\\/]", txt(d.get("name")) or ""):
        raise ApiError("資料夾名稱不可含 / 或 \\")
    path = (parent + "/" if parent else "") + td_seg(d.get("name"))
    if path in td_all_folders(c, p["id"]):
        raise ApiError("已有資料夾「%s」" % path, 409)
    c.execute("INSERT INTO pm_tdoc_folders(project_id, path, created_at, created_by) VALUES(?,?,?,?)", (p["id"], path, now(), user["email"]))
    audit(c, user, "新增招標文件資料夾", pm_label(p), path, rec=("pm_projects", p["id"]), changes=[{"label": "招標文件資料夾", "old": "", "new": path}])
    return path


def td_rmdir(c, user, p, d):
    """刪除空資料夾（裡面沒有任何文件，含子資料夾）"""
    fd = td_folder(d.get("folder"))
    if not fd:
        raise ApiError("「未分資料夾」不能刪除")
    if any(td_under(r["folder"] or "", fd) for r in c.execute("SELECT folder FROM pm_tdocs WHERE project_id=?", (p["id"],))):
        raise ApiError("資料夾內還有文件，請先移走或刪除", 409)
    n = 0
    for r in c.execute("SELECT id, path FROM pm_tdoc_folders WHERE project_id=?", (p["id"],)).fetchall():
        if td_under(r["path"], fd):
            c.execute("DELETE FROM pm_tdoc_folders WHERE id=?", (r["id"],))
            n += 1
    if not n:
        raise ApiError("找不到資料夾", 404)
    audit(c, user, "刪除招標文件資料夾", pm_label(p), fd, rec=("pm_projects", p["id"]), changes=[{"label": "招標文件資料夾", "old": fd, "new": ""}])
    return n


def td_relocate(c, user, p, plan, action):
    """plan：{doc_id: 新資料夾}；重算版本比對鍵、各版本的相對路徑；與其他文件同鍵時整批拒絕（v0.97）"""
    docs = {r["id"]: dict(r) for r in c.execute("SELECT * FROM pm_tdocs WHERE project_id=?", (p["id"],))}
    plan = {k: v for k, v in plan.items() if k in docs and (docs[k]["folder"] or "") != v}
    if not plan:
        return 0
    newkey = {}
    for did, nf in plan.items():
        tail = (docs[did]["doc_key"] or "").split("|", 1)[-1]
        newkey[did] = "/".join(td_norm(x) for x in nf.split("/") if x) + "|" + tail
    keep = {d["doc_key"]: d for k, d in docs.items() if k not in plan}
    seen, clash = {}, []
    for did, k in newkey.items():
        o = keep.get(k) or seen.get(k)
        if o:
            clash.append("%s（%s）" % (docs[did]["title"], plan[did] or "未分資料夾"))
        seen[k] = docs[did]
    if clash:
        raise ApiError("目的地已有同名文件（檔名去掉日期後相同），不能移入：" + "、".join(clash[:8]) + ("…等 %d 份" % len(clash) if len(clash) > 8 else "")
                       + "。請先改名或刪除其中一份。", 409)
    ch = []
    for did, nf in plan.items():
        c.execute("UPDATE pm_tdocs SET folder=?, doc_key=?, updated_at=?, updated_by=? WHERE id=?", (nf, newkey[did], now(), user["email"], did))
        for f in c.execute("SELECT id, name FROM pm_tdoc_files WHERE doc_id=?", (did,)).fetchall():
            c.execute("UPDATE pm_tdoc_files SET rel_path=? WHERE id=?", ((nf + "/" if nf else "") + f["name"], f["id"]))
        ch.append({"label": "招標文件位置", "old": "%s/%s" % (docs[did]["folder"] or "（未分資料夾）", docs[did]["title"]),
                   "new": "%s/%s" % (nf or "（未分資料夾）", docs[did]["title"])})
    audit(c, user, action, pm_label(p), "；".join("%s → %s" % (x["old"], x["new"]) for x in ch[:20]) + ("…共 %d 份" % len(ch) if len(ch) > 20 else ""),
          rec=("pm_projects", p["id"]), changes=ch[:50])
    return len(ch)


def td_move(c, user, p, d):
    """移動文件與資料夾到目的資料夾（空白＝未分資料夾）；資料夾連同子資料夾一起移動"""
    to = td_folder(d.get("to"))
    docs = rows(c.execute("SELECT id, folder FROM pm_tdocs WHERE project_id=?", (p["id"],)))
    plan, moves = {}, []
    for fd in d.get("folders") or []:
        fd = td_folder(fd)
        if not fd:
            continue
        if td_under(to, fd):
            raise ApiError("不能把資料夾移到它自己或它的子資料夾內")
        base = to + "/" + fd.split("/")[-1] if to else fd.split("/")[-1]
        if base != fd and base in td_all_folders(c, p["id"]):
            raise ApiError("目的地已有資料夾「%s」" % fd.split("/")[-1], 409)
        moves.append((fd, base))
        for x in docs:
            f = x["folder"] or ""
            if td_under(f, fd):
                plan[x["id"]] = base + f[len(fd):]
    ids = {x["id"] for x in docs}
    for did in d.get("docs") or []:
        try:
            did = int(did)
        except (TypeError, ValueError):
            raise ApiError("文件編號不正確")
        if did not in ids:
            raise ApiError("找不到文件", 404)
        plan.setdefault(did, to)
    n = td_relocate(c, user, p, plan, "移動招標文件")
    for old, new in moves:
        if old != new:
            td_folders_remap(c, p["id"], old, new)
            if not n:
                audit(c, user, "移動招標文件", pm_label(p), "資料夾 %s → %s" % (old, new), rec=("pm_projects", p["id"]),
                      changes=[{"label": "招標文件資料夾", "old": old, "new": new}])
    return n or len(moves)


def td_rename(c, user, p, d):
    """資料夾改名（只改最後一層，子資料夾與文件一併更新）；「未分資料夾」改名＝把最上層的文件移到新資料夾（v0.98）"""
    fd = td_folder(d.get("folder"))
    if re.search(r"[\\/]", txt(d.get("name")) or ""):
        raise ApiError("資料夾名稱不可含 / 或 \\（要移到其他資料夾請用拖拉）")
    name = td_seg(d.get("name"))
    if not fd:
        plan = {r["id"]: name for r in c.execute("SELECT id, folder FROM pm_tdocs WHERE project_id=?", (p["id"],)) if not (r["folder"] or "")}
        if not plan:
            raise ApiError("「未分資料夾」裡沒有文件")
        return td_relocate(c, user, p, plan, "招標文件資料夾改名")
    nf = "/".join(fd.split("/")[:-1] + [name])
    if nf == fd:
        return 0
    allf = td_all_folders(c, p["id"])
    if fd not in allf:
        raise ApiError("找不到資料夾", 404)
    if nf in allf:
        raise ApiError("同一層已有資料夾「%s」" % name, 409)
    plan = {}
    for x in c.execute("SELECT id, folder FROM pm_tdocs WHERE project_id=?", (p["id"],)):
        f = x["folder"] or ""
        if td_under(f, fd):
            plan[x["id"]] = nf + f[len(fd):]
    n = td_relocate(c, user, p, plan, "招標文件資料夾改名")
    td_folders_remap(c, p["id"], fd, nf)
    if not n:
        audit(c, user, "招標文件資料夾改名", pm_label(p), "%s → %s" % (fd, nf), rec=("pm_projects", p["id"]),
              changes=[{"label": "招標文件資料夾", "old": fd, "new": nf}])
    return n or 1


# ---------- PDF 文字擷取（純標準函式庫；支援一般文字型 PDF，例如政府電子採購網「友善列印」另存的 PDF；不支援掃描影像）
PDF_TOK = re.compile(rb'\s*(?:(\[)|(\])|(<<)|(>>)|<([0-9A-Fa-f\s]*)>|\(((?:\\.|[^\\)])*)\)|(/[^\s/\[\]<>()]+)|([-+]?\d*\.?\d+)|([A-Za-z\x27\x22\*]+[0-9]?))', re.S)


def pdf_fragments(data):
    objs = {int(m.group(1)): m.group(2) for m in re.finditer(rb'(\d+)\s+\d+\s+obj(.*?)endobj', data, re.S)}
    if b"/Encrypt" in data[-4000:] or re.search(rb"/Encrypt\s+\d+\s+\d+\s+R", data):
        raise ApiError("這個 PDF 有加密保護，無法讀取文字")

    def stream(o):
        m = re.search(rb'stream\r?\n(.*?)\r?\nendstream', o, re.S)
        if not m:
            return b""
        raw = m.group(1)
        if b"FlateDecode" in o.split(b"stream")[0]:
            try:
                return zlib.decompressobj().decompress(raw)
            except zlib.error:
                return b""
        return raw
    cmaps = {}

    def cmap(fid):
        if fid in cmaps:
            return cmaps[fid]
        o = objs.get(fid, b"")
        m = re.search(rb'/ToUnicode\s+(\d+)\s+\d+\s+R', o)
        mp, two = {}, (b"Identity-H" in o or b"Type0" in o)
        if m:
            s = stream(objs.get(int(m.group(1)), b""))
            for blk in re.findall(rb'beginbfchar(.*?)endbfchar', s, re.S):
                for a, b in re.findall(rb'<([0-9A-Fa-f]+)>\s*<([0-9A-Fa-f]+)>', blk):
                    mp[int(a, 16)] = bytes.fromhex(b.decode()).decode("utf-16-be", "replace")
            for blk in re.findall(rb'beginbfrange(.*?)endbfrange', s, re.S):
                for a, b, cc in re.findall(rb'<([0-9A-Fa-f]+)>\s*<([0-9A-Fa-f]+)>\s*(<[0-9A-Fa-f]+>|\[[^\]]*\])', blk):
                    lo, hi = int(a, 16), int(b, 16)
                    if cc.startswith(b"["):
                        for i, h in enumerate(re.findall(rb'<([0-9A-Fa-f]+)>', cc)):
                            mp[lo + i] = bytes.fromhex(h.decode()).decode("utf-16-be", "replace")
                    else:
                        base = int(cc[1:-1], 16)
                        for i in range(min(hi - lo + 1, 65536)):
                            try:
                                mp[lo + i] = chr(base + i)
                            except ValueError:
                                pass
        cmaps[fid] = (mp, two)
        return cmaps[fid]

    def decode(bs, fid):
        mp, two = cmap(fid)
        if two:
            return "".join(mp.get(int.from_bytes(bs[i:i + 2], "big"), "") for i in range(0, len(bs) - 1, 2))
        return "".join(mp.get(x, chr(x)) for x in bs)

    def unesc(s):
        out, i = bytearray(), 0
        while i < len(s):
            ch = s[i]
            if ch == 0x5c and i + 1 < len(s):
                n = s[i + 1]
                i += 2
                if 48 <= n <= 55:
                    o = n - 48
                    for _ in range(2):
                        if i < len(s) and 48 <= s[i] <= 55:
                            o = o * 8 + s[i] - 48
                            i += 1
                    out.append(o & 255)
                else:
                    out.append({110: 10, 114: 13, 116: 9, 98: 8, 102: 12}.get(n, n))
            else:
                out.append(ch)
                i += 1
        return bytes(out)

    def mul(a, b):
        return [a[0] * b[0] + a[1] * b[2], a[0] * b[1] + a[1] * b[3], a[2] * b[0] + a[3] * b[2], a[2] * b[1] + a[3] * b[3],
                a[4] * b[0] + a[5] * b[2] + b[4], a[4] * b[1] + a[5] * b[3] + b[5]]
    pages = []

    def walk(oid, seen):
        if oid in seen or len(pages) > 300:
            return
        seen.add(oid)
        o = objs.get(oid, b"")
        if re.search(rb'/Type\s*/Pages\b', o):
            m = re.search(rb'/Kids\s*\[(.*?)\]', o, re.S)
            for k in re.findall(rb'(\d+)\s+\d+\s+R', m.group(1) if m else b""):
                walk(int(k), seen)
        elif re.search(rb'/Type\s*/Page\b', o):
            pages.append(oid)
    root = re.search(rb'/Root\s+(\d+)\s+\d+\s+R', data)
    pm = re.search(rb'/Pages\s+(\d+)\s+\d+\s+R', objs.get(int(root.group(1)), b"") if root else b"")
    if pm:
        walk(int(pm.group(1)), set())
    if not pages:
        pages = sorted(k for k, v in objs.items() if re.search(rb'/Type\s*/Page\b', v))
    out = []
    for pno, pid in enumerate(pages, 1):
        po = objs[pid]
        fonts = {}
        fm = re.search(rb'/Font\s*(<<.*?>>|\d+\s+\d+\s+R)', po, re.S)
        if fm:
            fd = fm.group(1)
            if not fd.startswith(b"<<"):
                r = re.match(rb'(\d+)', fd)
                fd = objs.get(int(r.group(1)), b"")
            for n, r in re.findall(rb'/([^\s/]+)\s+(\d+)\s+\d+\s+R', fd):
                fonts[n.decode("latin1")] = int(r)
        cs = re.search(rb'/Contents\s*(\[[^\]]*\]|\d+\s+\d+\s+R)', po)
        content = b""
        if cs:
            for r in re.findall(rb'(\d+)\s+\d+\s+R', cs.group(1)):
                content += stream(objs.get(int(r), b"")) + b"\n"
        ctm, stack, tm, tlm, font, fs, lead, ops = [1, 0, 0, 1, 0, 0], [], [1, 0, 0, 1, 0, 0], [1, 0, 0, 1, 0, 0], None, 1, 0, []
        pos, L, seq = 0, len(content), 0
        while pos < L:
            m = PDF_TOK.match(content, pos)
            if not m:
                pos += 1
                continue
            pos = m.end()
            if m.group(1):
                ops.append("[")
                continue
            if m.group(2):
                arr = []
                while ops and ops[-1] != "[":
                    arr.append(ops.pop())
                if ops:
                    ops.pop()
                ops.append(("ARR", arr[::-1]))
                continue
            if m.group(3) or m.group(4):
                continue
            if m.group(5) is not None:
                h = re.sub(rb'\s', b"", m.group(5))
                ops.append(("S", bytes.fromhex((h + (b"0" if len(h) % 2 else b"")).decode())))
                continue
            if m.group(6) is not None:
                ops.append(("S", unesc(m.group(6))))
                continue
            if m.group(7):
                ops.append(m.group(7).decode("latin1"))
                continue
            if m.group(8):
                ops.append(float(m.group(8)))
                continue
            op, a, ops = m.group(9).decode("latin1"), ops, []
            nums = [x for x in a if isinstance(x, float)]
            if op == "q":
                stack.append(ctm[:])
            elif op == "Q":
                ctm = stack.pop() if stack else ctm
            elif op == "cm" and len(nums) >= 6:
                ctm = mul(nums[-6:], ctm)
            elif op == "BT":
                tm, tlm = [1, 0, 0, 1, 0, 0], [1, 0, 0, 1, 0, 0]
            elif op == "Tf":
                if a and isinstance(a[0], str):
                    font = fonts.get(a[0][1:])
                if nums:
                    fs = nums[-1]
            elif op == "TL" and nums:
                lead = nums[-1]
            elif op == "Tm" and len(nums) >= 6:
                tm, tlm = nums[-6:], nums[-6:]
            elif op in ("Td", "TD") and len(nums) >= 2:
                tlm = mul([1, 0, 0, 1, nums[-2], nums[-1]], tlm)
                tm = tlm[:]
                if op == "TD":
                    lead = -nums[-1]
            elif op == "T*":
                tlm = mul([1, 0, 0, 1, 0, -lead], tlm)
                tm = tlm[:]
            elif op in ("Tj", "TJ", "'", '"'):
                if op in ("'", '"'):
                    tlm = mul([1, 0, 0, 1, 0, -lead], tlm)
                    tm = tlm[:]
                if op == "TJ":
                    arr = [x for x in a if isinstance(x, tuple) and x[0] == "ARR"]
                    t = "".join(decode(x[1], font) for x in (arr[-1][1] if arr else []) if isinstance(x, tuple))
                else:
                    s = [x for x in a if isinstance(x, tuple) and x[0] == "S"]
                    t = decode(s[-1][1], font) if s else ""
                if t:
                    mm = mul([fs, 0, 0, fs, 0, 0], mul(tm, ctm))
                    seq += 1
                    out.append((pno, mm[5], mm[4], seq, t, abs(mm[3]) or abs(mm[0]) or 1))
            elif op == "BI":
                e = content.find(b"EI", pos)
                pos = e + 2 if e > 0 else L
    return out


def pdf_lines(data, tol=3.0):
    """依頁面與高度把文字片段組成行（左右欄之間加空白），回傳文字行清單（NFKC 正規化，修正康熙部首字）"""
    fr = pdf_fragments(data)
    res = []
    for pno in sorted({f[0] for f in fr}):
        ps = sorted([f for f in fr if f[0] == pno], key=lambda f: (-f[1], f[3]))      # 由上而下
        grp = []
        for f in ps:
            if grp and abs(f[1] - grp[0][1]) > tol:
                res.append(grp)
                grp = []
            grp.append(f)
        if grp:
            res.append(grp)
    out = []
    for g in res:
        g = sorted(g, key=lambda f: (round(f[2]), f[3]))      # 同一行依水平位置排序（左欄標題在前、右欄內容在後）
        s, end = "", None
        for f in g:
            if end is not None and f[2] > end + f[5] * 1.5:
                s += " "
            s += f[4]
            w = sum(f[5] * (0.6 if ord(ch) < 0x2e80 else 1.0) for ch in f[4])
            end = max(end or 0, f[2] + w) if end is not None and f[2] <= end + f[5] * 1.5 else f[2] + w
        out.append(unicodedata.normalize("NFKC", s).translate(PDF_RADICALS).strip())
    return [x for x in out if x]


PDF_RADICALS = str.maketrans("⺠⻑⻘⻝⻆⺟⻄⺩⻣⻤⻊⺎⻋⻌⻍⻎⻏⻔⻢⻨⻩⻫⻭⻮⻯⻰⻱", "民長青食角母西王骨鬼足兀車辶辶辶阝門馬黃黍齊鼎鼓鼠鼻齒")  # 部首補充字 → 一般字
ROC_D = r"(\d{2,3})\s*[/.年]\s*(\d{1,2})\s*[/.月]\s*(\d{1,2})\s*日?"


ROC_DT = ROC_D + r"(?:\s*(\d{1,2}):(\d{2}))?"


def roc_dt(m):
    """民國日期（可含時間）→ YYYY-MM-DD 或 YYYY-MM-DD HH:MM"""
    if not m:
        return None
    d = roc_iso(m)
    if d and m.group(4):
        return "%s %02d:%02d" % (d, int(m.group(4)), int(m.group(5)))
    return d


def roc_iso(m, i=1):
    try:
        y = int(m.group(i))
        return datetime.date(y + 1911 if y < 1000 else y, int(m.group(i + 1)), int(m.group(i + 2))).isoformat()
    except (ValueError, TypeError, IndexError):
        return None


def notice_parse(data):
    """政府電子採購網招標公告／更正公告／決標公告（友善列印 PDF）→ 種類、基本資料、時程"""
    lines = pdf_lines(data)
    if not lines:
        raise ApiError("無法從這個 PDF 讀出文字（可能是掃描影像檔），請改用電子採購網「友善列印」另存的 PDF")
    txt_all = "\n".join(lines)

    def find(label, pat=ROC_D):
        for ln in lines:
            m = re.search(label + r"\s*[:：]?\s*" + pat, ln)
            if m:
                return m
        return None

    def val(label):
        for ln in lines:
            m = re.match(r"^\S?" + label + r"\s*[:：]?\s*(.+)$", ln)
            if m:
                return m.group(1).strip()
        return None

    def block(label, stops, skip=None):
        """多行內容：標題那行的內容＋後續各行，遇到下一個標題為止"""
        for k, ln in enumerate(lines):
            m = re.match(r"^\S?" + label + r"\s*[:：]?\s*(.*)$", ln)
            if not m:
                continue
            out = [m.group(1).strip()] if m.group(1).strip() not in ("是", "否") else []
            for nx in lines[k + 1:k + 15]:
                if any(nx.startswith(s) for s in stops) or re.match(r"^\S?(是否|機關|招標|採購)", nx) and len(nx) < 30:
                    break
                if skip and re.match(skip, nx):
                    continue
                if re.match(r"^\d{4}/\d{1,2}/\d{1,2}.*友善列印|^about:blank", nx):
                    continue
                out.append(nx)
            return "".join(out).strip() or None
        return None
    fields, items = {}, []
    kind = "決標公告" if re.search(r"決標資料類別\s*決標公告|^決標公告$|決標公告序號", txt_all, re.M) else (
        "招標公告" if re.search(r"公開招標|限制性招標|選擇性招標|招標公告|更正公告|截止投標", txt_all) else None)
    info = {"標案案號": val("標案案號"), "標案名稱": val("標案名稱"), "機關名稱": val("機關名稱"),
            "預算金額": (re.search(r"預算金額\s*([\d,]+)\s*元", txt_all) or [None, None])[1]}
    dates = {}
    if kind == "招標公告":
        is_fix = bool(re.search(r"更正公告|更正序號", txt_all))
        info["公告類型"] = "更正公告（第 %s 次更正）" % int(val("更正序號")) if is_fix and (val("更正序號") or "").isdigit() else ("更正公告" if is_fix else "招標公告")
        ann, orig = find("(?<!原)公告日"), find("原公告日")
        if ann:
            info["本次公告日"] = roc_iso(ann)
        dates["tender_announcement_date"] = roc_iso(orig) if orig else (roc_iso(ann) if ann else None)
        dates["bid_deadline"] = roc_dt(find("截止投標", ROC_DT))
        dates["bid_open_date"] = roc_dt(find("開標時間", ROC_DT))
        m = re.search(r"疑義期限為\s*" + ROC_D, txt_all)
        if m:
            dates["inquiry_deadline"] = roc_iso(m)
        m = re.search(r"釋疑期限為\s*" + ROC_D, txt_all)
        if m:
            dates["clarify_deadline"] = roc_iso(m)
        # 標案資訊（v0.94）
        fields.update(tender_method=val("招標方式"), award_method=val("決標方式"), perf_place=val("履約地點"),
                      bid_bond=block("押標金額度", ("機關押標金", "須繳納", "是否須繳納", "投標文字", "收受投標")))
        ext = val("後續擴充")
        if ext and ext[:1] in "是否":
            fields["ext_option"] = ext[:1]
            if ext[:1] == "是":
                en = block("後續擴充", ("是否受機關補助", "是否為政策", "本採購是否屬", "招標方式", "採購評選委員"))
                fields["ext_note"] = re.sub(r"^依政府採購法第22條.*?數\s*量\s*[:：]\s*", "", en or "") or None
        fields["perf_term"] = block("履約期限", ("是否刊登公報", "本案採購契約", "是否依據採購法", "契約是否訂有"))
        i = next((k for k, ln in enumerate(lines) if re.match(r"^\[?履約保證金額度\]?\s*[:：]", ln)), None)
        if i is not None:
            out = [re.sub(r"^\[?履約保證金額度\]?\s*[:：]\s*", "", lines[i])]
            for ln in lines[i + 1:i + 12]:
                if ln.startswith("[") or re.match(r"^\S{2,12}\s*[:：]\s*$", ln):
                    break
                out.append(ln)
            fields["perf_bond"] = "".join(out).strip() or None
        cur = None
        for ln in lines:
            m = re.match(r"^\S?品項編號\s*(\S+)$", ln)
            if m:
                cur = {"item_no": m.group(1), "name": None, "budget": None}
                items.append(cur)
                continue
            if cur is None:
                continue
            m = re.match(r"^品項名稱\s*(.+)$", ln)
            if m and not cur["name"]:
                cur["name"] = m.group(1).strip()
                continue
            m = re.match(r"^預算金額\s*([\d,]+)\s*元", ln)
            if m and cur["budget"] is None:
                cur["budget"] = int(m.group(1).replace(",", ""))
    elif kind == "決標公告":
        m = find("決標日期")
        dates["award_date"] = roc_iso(m) if m else None
        m = find("決標公告日期")
        if m:
            info["決標公告日期"] = roc_iso(m)
        dates["bid_open_date"] = roc_dt(find("開標時間", ROC_DT))
        m = re.search(r"履約起迄日期\s*" + ROC_D + r"\s*[－\-~～至]\s*" + ROC_D + r"\s*(\(預估\))?", txt_all)
        if m:
            dates["contract_start_date"], dates["contract_end_date"] = roc_iso(m, 1), roc_iso(m, 4)
            info["履約起迄日期"] = "%s ～ %s%s" % (roc_iso(m, 1), roc_iso(m, 4), "（預估）" if m.group(7) else "")
        wins = []
        for i, ln in enumerate(lines):
            if re.match(r"^得標廠商\s+\S", ln):
                wins.append(re.sub(r"^得標廠商\s+", "", ln))
        if not wins:
            seen = []
            for i, ln in enumerate(lines):
                m2 = re.match(r"^廠商名稱\s+(.+)$", ln)
                if m2:
                    seen.append(m2.group(1))
            info["投標廠商"] = "、".join(seen[:6]) or None
        else:
            info["得標廠商"] = "、".join(dict.fromkeys(wins))
        info["執行現況"] = val("執行現況")
        m = re.search(r"總決標金額\s*([\d,]+)\s*元", txt_all) or re.search(r"決標金額\s*([\d,]+)\s*元", txt_all)
        fields.update(award_method=val("決標方式"), tender_winner=(info.get("得標廠商") or "")[:300] or None, tender_notice_date=info.get("決標公告日期"),
                      tender_award=int(m.group(1).replace(",", "")) if m else None)
    bud = info.get("預算金額")
    fields.update(tender_no=info.get("標案案號"), tender_name=info.get("標案名稱"), customer=info.get("機關名稱"),
                  tender_budget=int(bud.replace(",", "")) if bud else None, agency_unit=val("單位名稱"), agency_contact=val("聯絡人"),
                  agency_phone=val("聯絡電話"), agency_fax=val("傳真號碼"), agency_email=val("電子郵件信箱"))
    return {"kind": kind, "info": {k: v for k, v in info.items() if v}, "dates": {k: v for k, v in dates.items() if v},
            "fields": {k: v for k, v in fields.items() if v not in (None, "")}, "items": [x for x in items if x["name"] or x["budget"]]}


TENDER_LBL = dict({"customer": "招標機關／終端業主"}, **{k: PM_LABELS[k] for k in PM_TENDER_FIELDS})
TENDER_MS = ("bid_open_date", "tender_announcement_date", "award_date")      # v0.106：「原始標案資訊」區與重要時程共用的日期
TENDER_LONG = ("ext_note", "bid_bond", "perf_bond", "perf_term")


def tender_items(c, pid):
    return rows(c.execute("SELECT id, seq, item_no, name, budget, ours, note FROM pm_tender_items WHERE project_id=? ORDER BY seq, id", (pid,)))


def tender_items_text(L):
    return "；".join("%s %s%s%s" % (x.get("item_no") or "", x.get("name") or "", "（%s 元）" % "{:,}".format(x["budget"]) if x.get("budget") is not None else "",
                                   "【我方參與】" if x.get("ours") else "") for x in L)


def tender_save(c, user, p, d):
    """更新標案資訊（v0.94）：fields 只更新有送出的欄位；items 有送出時整批取代；回傳異動清單"""
    f = d.get("fields") if isinstance(d.get("fields"), dict) else {}
    upd, ch = {}, []
    for k, v in f.items():
        if k not in TENDER_LBL:
            raise ApiError("不明的欄位：%s" % k)
        if k in PM_TENDER_MONEY:
            v = int_amount(v, TENDER_LBL[k]) if txt(v) else None
        elif k == "tender_notice_date":
            v = pm_date(v, TENDER_LBL[k])
        else:
            v = txt(v)
            if v and len(v) > (3000 if k in TENDER_LONG else 300):
                raise ApiError("「%s」太長" % TENDER_LBL[k])
        if k == "ext_option" and v not in (None, "是", "否"):
            raise ApiError("後續擴充只能填是或否")
        if k == "agency_email" and v and not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", v):
            raise ApiError("機關電子郵件格式不正確")
        if k == "customer" and not v:
            continue
        if k in ("tender_method", "award_method") and v:
            cat = "pm_tender_method" if k == "tender_method" else "pm_award_method"
            vals = opt_list(c, cat)
            if v not in vals:                        # 公告上的新方式自動加入選單
                c.execute("INSERT INTO options VALUES(?,?,?)", (cat, v, len(vals)))
                audit(c, user, "新增選單項目", ADMIN_OPTIONS[cat][0], "%s（由標案資訊自動加入）" % v)
        if (v if v != "" else None) != (p[k] if p[k] != "" else None):
            upd[k] = v
            ch.append({"label": TENDER_LBL[k], "old": "" if p[k] is None else ("{:,}".format(p[k]) if k in PM_TENDER_MONEY else str(p[k])),
                       "new": "" if v is None else ("{:,}".format(v) if k in PM_TENDER_MONEY else str(v))})
    if upd:
        c.execute("UPDATE pm_projects SET %s, updated_at=? WHERE id=?" % ",".join("%s=?" % k for k in upd), list(upd.values()) + [now(), p["id"]])
    if isinstance(d.get("items"), list):
        new = []
        for i, x in enumerate(d["items"]):
            if not isinstance(x, dict):
                continue
            nm = txt(x.get("name"))
            if not nm and not txt(x.get("item_no")):
                continue
            if not nm:
                raise ApiError("第 %d 個分項請填品項名稱" % (i + 1))
            new.append({"seq": len(new) + 1, "item_no": (txt(x.get("item_no")) or "")[:20] or None, "name": nm[:300],
                        "budget": int_amount(x.get("budget"), "分項預算金額") if txt(x.get("budget")) else None,
                        "ours": 1 if x.get("ours") else 0, "note": (txt(x.get("note")) or "")[:300] or None})
        old = tender_items(c, p["id"])
        if tender_items_text(old) != tender_items_text(new) or [x.get("note") for x in old] != [x["note"] for x in new]:
            c.execute("DELETE FROM pm_tender_items WHERE project_id=?", (p["id"],))
            for x in new:
                c.execute("INSERT INTO pm_tender_items(project_id, seq, item_no, name, budget, ours, note) VALUES(?,?,?,?,?,?,?)",
                          (p["id"], x["seq"], x["item_no"], x["name"], x["budget"], x["ours"], x["note"]))
            ch.append({"label": "招標品項", "old": tender_items_text(old), "new": tender_items_text(new)})
    return ch


def notice_ms(c, parsed, src):
    """公告日期 → 適用的重要時程項目（新增專案時使用）"""
    out = []
    for d in ms_defs(c):
        v = parsed["dates"].get(d["code"])
        if v and d["active"] and (not d.get("src") or d["src"] == src):
            if not d.get("has_time") and " " in v:
                v = v.split(" ")[0]
            out.append({"def_id": d["id"], "code": d["code"], "name": d["name"], "value": v})
    return out


def notice_preview(c, p, parsed, want):
    """公告辨識結果 → 對應重要時程項目、目前值、預設是否勾選（空白才勾；分包商的履約起迄預設不勾）"""
    defs = ms_defs(c)
    by = {d["code"]: d for d in defs}
    cur = ms_values(c, p, defs)
    warn = []
    fix = (parsed["info"].get("公告類型") or "").startswith("更正")      # 更正公告：與目前不同的日期與內容預設以更正後的為準
    if fix:
        warn.append("這是更正公告：與目前不同的日期和內容預設勾選，以更正後的為準；不需要更新的請取消勾選")
    if parsed["kind"] and parsed["kind"] != want:
        warn.append("這份檔案看起來是「%s」，不是「%s」，請確認是否選錯檔案" % (parsed["kind"], want))
    if not parsed["kind"]:
        warn.append("無法判斷這份檔案是招標公告或決標公告，請確認是政府電子採購網的公告")
    items = []
    for d in defs:
        v = parsed["dates"].get(d["code"])
        if not v:
            continue
        if not d.get("has_time") and " " in v:
            v = v.split(" ")[0]
        ok, old = ms_applicable(d, p), cur.get(d["id"]) or None
        st = "same" if old == v else ("conflict" if old else "empty")
        sub = d["code"] in ("contract_start_date", "contract_end_date") and p["crole"] == "分包商"
        items.append({"def_id": d["id"], "code": d["code"], "name": d["name"], "value": v, "current": old, "status": st,
                      "editable": ok, "checked": ok and (st == "empty" or (fix and st == "conflict")) and not sub,
                      "note": ("得標廠商的履約期間；我方為分包商時，自己的契約期間可能不同" if sub else "") or
                              ("" if ok else "此項目已停用或不適用此專案的案件來源")})
    flds = []
    for k in ["customer"] + PM_TENDER_FIELDS:
        v = parsed.get("fields", {}).get(k)
        if v in (None, ""):
            continue
        old = p[k] if p[k] not in ("",) else None
        st = "same" if old == v else ("conflict" if old not in (None, "") else "empty")
        flds.append({"key": k, "label": TENDER_LBL[k], "value": v, "current": old, "status": st,
                     "checked": st == "empty" or (fix and st == "conflict" and k != "customer"), "long": k in TENDER_LONG})
    cur_items = tender_items(c, p["id"])
    pit = parsed.get("items") or []
    if not items and not flds:
        warn.append("沒有辨識到可帶入的時程或標案資訊")
    if any(not x["editable"] for x in items) and p["src"] != PM_TENDER:
        warn.append("專案的案件來源不是「標案」，招標相關時程無法帶入；請先把案件來源改為標案")
    return {"kind": parsed["kind"], "info": parsed["info"], "items": items, "warnings": warn, "fields": flds,
            "tender_items": {"rows": pit, "current": cur_items, "checked": bool(pit) and not cur_items}}


def ct_tables(c):
    c.executescript("""
    CREATE TABLE IF NOT EXISTS pm_contracts(id INTEGER PRIMARY KEY AUTOINCREMENT, review_no TEXT, formal_no TEXT, status TEXT, ctype TEXT,
        name TEXT NOT NULL, party_a TEXT, party_b TEXT, counterparty TEXT, summary TEXT, applicant TEXT, start_date TEXT, end_date TEXT,
        amount INTEGER, our_contact TEXT, client_contact TEXT, project_id INTEGER, note TEXT, ver_seq INTEGER DEFAULT 0,
        created_at TEXT, created_by TEXT, updated_at TEXT, updated_by TEXT);
    CREATE INDEX IF NOT EXISTS ix_ct_prj ON pm_contracts(project_id);
    CREATE TABLE IF NOT EXISTS pm_ct_logs(id INTEGER PRIMARY KEY AUTOINCREMENT, contract_id INTEGER, log_date TEXT, content TEXT,
        file_id INTEGER, created_by TEXT, created_at TEXT, updated_by TEXT, updated_at TEXT);
    CREATE INDEX IF NOT EXISTS ix_ct_log ON pm_ct_logs(contract_id);
    CREATE TABLE IF NOT EXISTS pm_ct_files(id INTEGER PRIMARY KEY AUTOINCREMENT, contract_id INTEGER, ver INTEGER, src TEXT, name TEXT,
        path TEXT, size INTEGER, note TEXT, uploaded_by TEXT, uploaded_at TEXT);
    CREATE INDEX IF NOT EXISTS ix_ct_file ON pm_ct_files(contract_id);
    CREATE TABLE IF NOT EXISTS pm_ct_blobs(file_id INTEGER PRIMARY KEY, data BLOB);
    """)
    if get_setting(c, "pm_ct_init") is None:           # 內建角色加入「合約」頁面權限：編輯者全部、檢視者檢視
        for r in c.execute("SELECT * FROM roles WHERE sys IN ('editor','viewer')").fetchall():
            p = clean_perms(json.loads(r["perms"] or "{}"))
            p["pm_contracts"] = full_perms()["pm_contracts"] if r["sys"] == "editor" else {"view": True}
            c.execute("UPDATE roles SET perms=?, updated_at=? WHERE id=?", (json.dumps(clean_perms(p), ensure_ascii=False), now(), r["id"]))
        role_sync(c)
        set_setting(c, "pm_ct_init", now())


def ct_file_dir(cid):
    return os.path.join(os.path.dirname(DB_PATH), "附件", "合約", str(cid))


def ct_file_save(c, fid, cid, name, b):
    if PG:
        c.execute("INSERT INTO pm_ct_blobs(file_id, data) VALUES(?,?)", (fid, b))
        return "db:%d" % fid
    folder = ct_file_dir(cid)
    os.makedirs(folder, exist_ok=True)
    path = os.path.join(folder, "%d_%s" % (fid, name[:150]))
    with open(path, "wb") as fh:
        fh.write(b)
    return path


def ct_file_read(c, f):
    if PG:
        r = c.execute("SELECT data FROM pm_ct_blobs WHERE file_id=?", (f["id"],)).fetchone()
        if not r:
            raise ApiError("檔案不存在", 404)
        return bytes(r[0])
    try:
        with open(f["path"], "rb") as fh:
            return fh.read()
    except (OSError, TypeError):
        raise ApiError("檔案不存在", 404)


def ct_file_remove(f, c=None):
    if PG:
        if c is not None:
            c.execute("DELETE FROM pm_ct_blobs WHERE file_id=?", (f["id"],))
        return
    try:
        os.remove(f["path"])
    except (OSError, TypeError):
        pass


def ct_next_no(c, year=None):
    y = str(year or datetime.date.today().year)
    pre = CT_NO_PREFIX + y
    n = 0
    for r in c.execute("SELECT review_no FROM pm_contracts WHERE review_no LIKE ?", (pre + "%",)):
        m = re.fullmatch(re.escape(pre) + r"(\d+)", r["review_no"] or "")
        if m:
            n = max(n, int(m.group(1)))
    return "%s%04d" % (pre, n + 1)


def ct_label(r):
    return " ".join(x for x in (r["review_no"] if r["review_no"] else "", r["name"] or "") if x)


def ct_clean(c, d, cid=None):
    o = {}
    for k in CT_FIELDS:
        o[k] = txt(d.get(k)) if k not in ("amount", "project_id") else d.get(k)
    if not o["name"]:
        raise ApiError("請填寫合約名稱")
    lim = {"name": 200, "summary": 1000, "note": 4000, "client_contact": 1000}
    for k, v in o.items():
        if isinstance(v, str) and len(v) > lim.get(k, 120):
            raise ApiError("「%s」太長（最多 %d 字）" % (CT_LABELS[k], lim.get(k, 120)))
    sts = opt_list(c, "pm_ct_status")
    if not o["status"]:
        o["status"] = sts[0] if sts else None
    if o["status"] not in sts:
        raise ApiError("合約進度「%s」不在選單中（可到管理後台 → 選單管理 → 合約進度新增）" % o["status"])
    if o["ctype"] and o["ctype"] not in opt_list(c, "pm_ct_type"):
        raise ApiError("類型「%s」不在選單中（可到管理後台 → 選單管理 → 合約類型新增）" % o["ctype"])
    o["start_date"] = pm_date(o["start_date"], "合約起始日")
    o["end_date"] = pm_date(o["end_date"], "合約終止日")
    if o["start_date"] and o["end_date"] and o["end_date"] < o["start_date"]:
        raise ApiError("合約終止日不可早於起始日")
    a = num(o["amount"])
    if o["amount"] not in (None, "") and (a is None or a < 0):
        raise ApiError("合約金額請填 0 以上的數字（未稅）")
    o["amount"] = int(round(a)) if a is not None else None
    pid = o["project_id"]
    if pid in (None, "", 0, "0"):
        o["project_id"] = None
    else:
        try:
            pid = int(pid)
        except (TypeError, ValueError):
            raise ApiError("對應專案不正確")
        if not c.execute("SELECT 1 FROM pm_projects WHERE id=?", (pid,)).fetchone():
            raise ApiError("找不到對應的專案（可能已刪除）")
        o["project_id"] = pid
    if o["review_no"]:
        dup = c.execute("SELECT id FROM pm_contracts WHERE review_no=? AND id<>?", (o["review_no"], cid or 0)).fetchone()
        if dup:
            raise ApiError("合約編號（審查）「%s」已被其他合約使用" % o["review_no"])
    return o


def ct_show(c, k, v):
    if v in (None, ""):
        return ""
    if k == "project_id":
        p = c.execute("SELECT case_id, name FROM pm_projects WHERE id=?", (v,)).fetchone()
        return "%s %s" % (p["case_id"], p["name"]) if p else str(v)
    if k == "amount":
        return "{:,}".format(int(v))
    return str(v)


def ct_list(c, project=None):
    files = collections.defaultdict(list)
    for f in c.execute("SELECT contract_id, ver, src, name, uploaded_at FROM pm_ct_files ORDER BY ver"):
        files[f["contract_id"]].append(f)
    last = {}
    for g in c.execute("SELECT contract_id, log_date, content FROM pm_ct_logs ORDER BY COALESCE(log_date,''), id"):
        last[g["contract_id"]] = g
    prj = {r["id"]: r for r in c.execute("SELECT id, case_id, name FROM pm_projects")}
    out = []
    q, a = "SELECT * FROM pm_contracts", ()
    if project:
        q, a = q + " WHERE project_id=?", (project,)
    for r in c.execute(q + " ORDER BY id DESC", a).fetchall():
        x = dict(r)
        fs, lg, p = files.get(r["id"], []), last.get(r["id"]), prj.get(r["project_id"])
        x.update({"n_files": len(fs), "last_ver": ("V%d" % fs[-1]["ver"]) if fs else "", "last_ver_src": fs[-1]["src"] if fs else "",
                  "last_log_date": lg["log_date"] if lg else None, "last_log": lg["content"] if lg else "",
                  "project": ("%s %s" % (p["case_id"], p["name"])) if p else "", "project_case": p["case_id"] if p else "",
                  "done": r["status"] in CT_DONE})
        out.append(x)
    return out


def ct_full(c, cid):
    r = c.execute("SELECT * FROM pm_contracts WHERE id=?", (cid,)).fetchone()
    if not r:
        raise ApiError("找不到這份合約（可能已刪除）", 404)
    x = dict(r)
    p = c.execute("SELECT id, case_id, name FROM pm_projects WHERE id=?", (r["project_id"],)).fetchone() if r["project_id"] else None
    x["project"] = dict(p) if p else None
    x["files"] = rows(c.execute("SELECT id, ver, src, name, size, note, uploaded_by, uploaded_at FROM pm_ct_files WHERE contract_id=? ORDER BY ver DESC", (cid,)))
    x["logs"] = rows(c.execute("""SELECT id, log_date, content, file_id, created_by, created_at, updated_by, updated_at FROM pm_ct_logs
                                  WHERE contract_id=? ORDER BY COALESCE(log_date,'') DESC, id DESC""", (cid,)))
    return x


def ct_note_logs(note, year):
    """備註欄逐行轉進度紀錄：開頭為「7/15」「2026/7/15」者帶入日期（沒寫年用合約年度），其他行併入前一筆或無日期"""
    out = []
    for ln in (note or "").splitlines():
        ln = ln.strip()
        if not ln:
            continue
        m = re.match(r"^(?:(\d{4})[/\-.])?(\d{1,2})[/\-.](\d{1,2})\s*[:：、，,]?\s*(.*)$", ln)
        if m:
            y, mo, dd = int(m.group(1) or year), int(m.group(2)), int(m.group(3))
            try:
                dt = datetime.date(y, mo, dd).isoformat()
            except ValueError:
                dt = None
            out.append([dt, (m.group(4) or ln).strip() or ln])
        elif out:
            out[-1][1] += "\n" + ln
        else:
            out.append([None, ln])
    return out


def ct_import(c, user, data, dry=True):
    """匯入《合約審閱申請表》：依表頭名稱對應；合約編號（審查）相同視為重複（略過）；備註逐行轉為進度紀錄"""
    try:
        tbl = read_xlsx(data)
    except Exception:
        raise ApiError("無法讀取這個檔案，請使用 .xlsx 格式（可先下載匯入範本）")
    hi = next((i for i, r in enumerate(tbl[:10]) if r and any(str(v or "").strip() in ("合約名稱", "合約進度") for v in r)), None)
    if hi is None:
        raise ApiError("找不到表頭（需包含「合約名稱」欄位）")
    names = {lab: k for k, lab in CT_IMPORT}
    names.update(CT_ALIAS)
    norm = lambda s: re.sub(r"\s+", "", str(s or "")).replace("（", "(").replace("）", ")")  # noqa: E731
    nmap = {norm(k): v for k, v in names.items()}
    cols = {}
    for j, h in enumerate(tbl[hi]):
        k = nmap.get(norm(h))
        if k and k not in cols:
            cols[k] = j
    if "name" not in cols:
        raise ApiError("找不到「合約名稱」欄位")
    sts, types = opt_list(c, "pm_ct_status"), opt_list(c, "pm_ct_type")
    staff = {r["name_zh"] for r in c.execute("SELECT name_zh FROM staff")}
    seen, res, add_types = set(), [], []
    for i, row in enumerate(tbl[hi + 1:], hi + 2):
        g = lambda k: row[cols[k]] if k in cols and cols[k] < len(row) else None  # noqa: E731
        if not any(v not in (None, "") for v in row) or not txt(g("name")):
            if any(txt(v) for k, v in ((k, g(k)) for k in cols if k != "name")):
                res.append({"row": i, "state": "錯誤", "msg": "缺少合約名稱"})
            continue
        d = {k: g(k) for k in cols}
        for k in ("start_date", "end_date"):
            if isinstance(d.get(k), (int, float)):
                d[k] = excel_date(d[k])
        item = {"row": i, "name": txt(d.get("name")), "review_no": txt(d.get("review_no")) or "", "status": txt(d.get("status")) or ""}
        try:
            if d.get("ctype") and txt(d["ctype"]) not in types and txt(d["ctype"]) not in add_types:
                add_types.append(txt(d["ctype"]))
            if txt(d.get("status")) and txt(d["status"]) not in sts:
                raise ApiError("合約進度「%s」不在選單中" % txt(d["status"]))
            pj = txt(d.pop("project", None))
            if pj:
                p = c.execute("SELECT id FROM pm_projects WHERE case_id=?", (pj,)).fetchone()
                if not p:
                    raise ApiError("找不到案件ID「%s」的專案" % pj)
                d["project_id"] = p["id"]
            rn = txt(d.get("review_no"))
            if rn and (rn in seen or c.execute("SELECT 1 FROM pm_contracts WHERE review_no=?", (rn,)).fetchone()):
                item.update(state="重複", msg="合約編號（審查）已存在，略過")
                res.append(item)
                continue
            if not rn and c.execute("SELECT 1 FROM pm_contracts WHERE name=? AND COALESCE(counterparty,'')=?",
                                    (txt(d.get("name")), txt(d.get("counterparty")) or "")).fetchone():
                item.update(state="重複", msg="已有相同合約名稱與對造方的合約，略過")
                res.append(item)
                continue
            if rn:
                seen.add(rn)
            note = txt(d.get("note"))
            logs = ct_note_logs(note, int((excel_date(d.get("start_date")) or str(datetime.date.today().year))[:4]))
            d["note"] = None if logs else note
            if d.get("our_contact") and txt(d["our_contact"]) not in staff:
                item["warn"] = "我方窗口「%s」不在人員管理中（仍會匯入）" % txt(d["our_contact"])
            for t in add_types:
                if not c.execute("SELECT 1 FROM options WHERE category='pm_ct_type' AND value=?", (t,)).fetchone():
                    c.execute("INSERT INTO options(category, value, sort) VALUES('pm_ct_type',?,?)", (t, 999))
            o = ct_clean(c, d)
            item.update(state="新增", logs=len(logs), status=o["status"])
            if not dry:
                o.update(created_at=now(), created_by=user["email"], updated_at=now(), updated_by=user["email"])
                ks = list(o)
                cid = c.execute("INSERT INTO pm_contracts(%s) VALUES(%s)" % (",".join(ks), ",".join("?" * len(ks))), [o[k] for k in ks]).lastrowid
                for dt, tx in logs:
                    c.execute("INSERT INTO pm_ct_logs(contract_id, log_date, content, created_by, created_at) VALUES(?,?,?,?,?)",
                              (cid, dt, tx[:2000], user["email"], now()))
                audit(c, user, "匯入合約", ct_label(o), "第 %d 列；進度紀錄 %d 筆" % (i, len(logs)), rec=("pm_contracts", cid))
                item["id"] = cid
        except ApiError as e:
            item.update(state="錯誤", msg=str(e))
        res.append(item)
    return {"rows": res, "new_types": add_types, "count": {s: sum(1 for x in res if x["state"] == s) for s in ("新增", "重複", "錯誤")}}


def pm_file_dir(pid):
    return os.path.join(os.path.dirname(DB_PATH), "附件", "專案管理", str(pid))


def pm_file_remove(f, c=None):
    """刪除附件檔：SQLite 存在 data/附件；PostgreSQL（雲端主機沒有永久磁碟）存在資料表 pm_file_blobs"""
    if PG:
        if c is not None:
            c.execute("DELETE FROM pm_file_blobs WHERE file_id=?", (f["id"],))
        return
    try:
        os.remove(f["path"])
    except (OSError, TypeError):
        pass


def pm_file_save(c, fid, pid, name, b):
    if PG:
        c.execute("INSERT INTO pm_file_blobs(file_id, data) VALUES(?,?)", (fid, b))
        return "db:%d" % fid
    folder = pm_file_dir(pid)
    os.makedirs(folder, exist_ok=True)
    path = os.path.join(folder, "%d_%s" % (fid, name[:150]))
    with open(path, "wb") as fh:
        fh.write(b)
    return path


def pm_file_read(c, f):
    if PG:
        r = c.execute("SELECT data FROM pm_file_blobs WHERE file_id=?", (f["id"],)).fetchone()
        if not r:
            raise ApiError("附件檔案不存在", 404)
        return bytes(r[0])
    try:
        with open(f["path"], "rb") as fh:
            return fh.read()
    except (OSError, TypeError):
        raise ApiError("附件檔案不存在", 404)


def pm_project_full(c, pid):
    p = dict(c.execute("SELECT * FROM pm_projects WHERE id=?", (pid,)).fetchone())
    ph = rows(c.execute("SELECT * FROM pm_phases WHERE project_id=? ORDER BY sort, id", (pid,)))
    ck = rows(c.execute("SELECT * FROM pm_checks WHERE project_id=? ORDER BY sort, id", (pid,)))
    files = collections.defaultdict(list)
    for f in c.execute("SELECT id, check_id, name, size, uploaded_by, uploaded_at FROM pm_files WHERE project_id=? ORDER BY id", (pid,)):
        files[f["check_id"]].append(dict(f))
    for k in ck:
        k["items"] = json.loads(k["items"] or "[]")
        k["files"] = files.get(k["id"], [])
    mb = rows(c.execute("SELECT * FROM pm_members WHERE project_id=? ORDER BY id", (pid,)))
    p["parties"] = pm_parties_get(c, pid)
    p["milestones"] = ms_project(c, p)
    p["tender_items"] = tender_items(c, pid)
    if p["order_id"]:
        o = c.execute("SELECT project_no, amount, customer, project_name FROM orders WHERE id=?", (p["order_id"],)).fetchone()
        p["order"] = dict(o) if o else None
    if p["opp_id"]:
        o = c.execute("SELECT customer, content, est_amount FROM opportunities WHERE id=?", (p["opp_id"],)).fetchone()
        p["opp"] = dict(o) if o else None
    return p, ph, ck, mb


def pm_summary(c, p, today):
    """清單用：目前階段、查核點進度、逾期數"""
    st = collections.Counter()
    overdue = 0
    ph = collections.defaultdict(collections.Counter)    # 甘特圖（v0.73）：各階段的預定／實際進度（不含「不適用」）
    pend = {r["id"]: r["plan_end"] for r in c.execute("SELECT id, plan_end FROM pm_phases WHERE project_id=?", (p["id"],))}
    for k in c.execute("SELECT status, due_date, required, phase_id FROM pm_checks WHERE project_id=?", (p["id"],)):
        st["all"] += 1
        if k["status"] in (PM_ACT, PM_NA):
            st["done"] += 1
        elif k["due_date"] and k["due_date"] < today and p["status"] not in PM_INACTIVE:
            overdue += 1
        if k["status"] != PM_NA:
            for key in ("_all", k["phase_id"]):
                ph[key]["n"] += 1
                due = k["due_date"] or pend.get(k["phase_id"])      # 沒有預計完成日時以階段預計結束日計
                ph[key]["plan"] += 1 if due and due <= today else 0
                ph[key]["act"] += 1 if k["status"] == PM_ACT else 0
    cur = c.execute("SELECT name FROM pm_phases WHERE id=?", (p["cur_phase_id"],)).fetchone() if p["cur_phase_id"] else None
    return {"cur_phase": cur["name"] if cur else "", "checks_all": st["all"], "checks_done": st["done"], "overdue": overdue,
            "prog": {("all" if k == "_all" else str(k)): dict(v) for k, v in ph.items()}}


def chg_list_pm(fields, before, after, lbl=None):
    out = []
    for k in fields:
        b, a = (before or {}).get(k), (after or {}).get(k)
        if (a if a != "" else None) == (b if b != "" else None):
            continue
        if k == "pct" and num(a) == num(b):
            continue
        out.append({"label": (lbl or {}).get(k) or PM_LABELS.get(k, k), "old": "" if b is None else str(b), "new": "" if a is None else str(a)})
    return out


def chg_snapshot_pm(o):
    return [{"label": PM_LABELS.get(k, k), "old": "", "new": str(o[k])} for k in PM_PROJ_FIELDS if o.get(k) not in (None, "")]


# ================================================================ 使用反饋（v0.102）
FEEDBACK_KEY = os.environ.get("FEEDBACK_KEY", "").strip()      # AI 處理反饋專用：只能讀反饋、更新處理狀態；本機沒有設定時由 fb_local_key() 產生
FB_STATUS = ("待處理", "討論中", "已完成", "不調整", "已撤回")
FB_OPEN = ("待處理", "討論中")                # 還沒處理完
FB_LIMIT = 4000
FB_SHOW = 200                                 # 面板最多顯示筆數
FB_ADMIN = ("adm_backup", "adm_feedback")     # 只限系統管理者的頁面
FB_PERM = {"pm_plan": "pm_gantt", "pm_graph": "pm_projects"}      # 沿用其他頁面權限的頁面
FB_PAGES = dict({k: v for k, v in PAGE_NAMES.items() if k != "admin"}, pm_gantt="專案期程", pm_plan="甘特圖", pm_graph="專案關係圖（獨立視窗）",
                adm_backup="資料備份", adm_feedback="使用反饋")
FB_EDIT = (("reply", "處理說明", FB_LIMIT), ("reason", "判斷理由", FB_LIMIT), ("done_version", "完成版本號", 60))


def fb_tables(c):
    c.executescript("""
    CREATE TABLE IF NOT EXISTS feedback(id INTEGER PRIMARY KEY AUTOINCREMENT, no TEXT UNIQUE NOT NULL, at TEXT NOT NULL, user_id INTEGER, name TEXT, email TEXT,
        role TEXT, status TEXT NOT NULL, page TEXT NOT NULL, url TEXT, title TEXT, version TEXT, screen TEXT, theme TEXT, pos TEXT, selector TEXT,
        content TEXT NOT NULL, reply TEXT, reason TEXT, done_version TEXT, updated_by TEXT, updated_at TEXT);
    CREATE INDEX IF NOT EXISTS ix_feedback ON feedback(page, status);
    CREATE TABLE IF NOT EXISTS fb_seq(k TEXT PRIMARY KEY, n INTEGER NOT NULL);
    """)
    c.execute("INSERT OR IGNORE INTO fb_seq(k, n) VALUES('F', 0)")


def fb_local_key():
    """本機環境的讀取金鑰：第一次啟動時產生，放在資料庫旁的 feedback.key（不進 Git）"""
    global FEEDBACK_KEY
    if FEEDBACK_KEY or CLOUD or PG:
        return
    f = os.path.join(os.path.dirname(DB_PATH), "feedback.key")
    try:
        if os.path.exists(f):
            with open(f, encoding="ascii") as fh:
                FEEDBACK_KEY = fh.read().strip()
        if not FEEDBACK_KEY:
            k = secrets.token_urlsafe(32)
            with open(f, "w", encoding="ascii") as fh:
                fh.write(k)
            FEEDBACK_KEY = k
    except (OSError, ValueError) as e:
        print("[使用反饋] 無法建立讀取金鑰，AI 將讀不到反饋：%r" % e)


def fb_next_no(c):
    """單號遞增、不重用：先 UPDATE 取得鎖（SQLite 鎖資料庫、PostgreSQL 鎖該列），同時送出也不會撞號"""
    if not c.execute("UPDATE fb_seq SET n=n+1 WHERE k='F'").rowcount:
        c.execute("INSERT INTO fb_seq(k, n) VALUES('F', 1)")
    n = c.execute("SELECT n FROM fb_seq WHERE k='F'").fetchone()[0]
    return "F-%03d" % n


def fb_text(v, label, limit, required=False):
    if v is not None and not isinstance(v, str):
        raise ApiError("「%s」格式不正確，沒有存到" % label)
    v = (v or "").replace("\x00", "").replace("\r\n", "\n").strip()
    if required and not v:
        raise ApiError("請填寫「%s」" % label)
    if len(v) > limit:
        raise ApiError("「%s」最多 %d 個字，目前 %d 個字，沒有存到" % (label, limit, len(v)))
    return v or None


def fb_page(user, p):
    """只能讀寫自己看得到的頁面"""
    if p in FB_ADMIN:
        ok = user["role"] == "admin"
    else:
        ok = p in FB_PAGES and user_perms(user)[FB_PERM.get(p, p)].get("view")
    if not ok:
        raise ApiError("找不到這個頁面，或您沒有檢視權限", 403)
    return p


def fb_get(c, where, v):
    r = c.execute("SELECT * FROM feedback WHERE %s=?" % where, (v,)).fetchone()
    if not r:
        raise ApiError("找不到這筆反饋", 404)
    return dict(r)


def fb_show(r):
    r = dict(r)
    r["page_name"] = FB_PAGES.get(r["page"], r["page"])
    return r


def fb_list(c):
    return [fb_show(r) for r in c.execute("SELECT * FROM feedback ORDER BY id DESC").fetchall()]


def fb_update(c, user, r, d, who, only_open=False):
    """更新處理資訊；不能改反饋內容（只有反饋人能改，見 fb_edit）"""
    o = {}
    if "status" in d:
        if d["status"] not in FB_STATUS:
            raise ApiError("狀態不正確，沒有存到")
        o["status"] = d["status"]
    for k, lab, lim in FB_EDIT:
        if k in d:
            o[k] = fb_text(d[k], lab, lim)
    if o.get("status") == "已完成" and not (o.get("done_version") or r["done_version"]):
        o["done_version"] = APP_VERSION
    ch = [{"label": lab, "old": r[k] or "", "new": o[k] or ""} for k, lab in [("status", "狀態")] + [x[:2] for x in FB_EDIT]
          if k in o and (o[k] or None) != (r[k] or None)]
    if ch:
        o.update(updated_by=who, updated_at=now())
        sql, args = "UPDATE feedback SET %s WHERE id=?" % ",".join("%s=?" % k for k in o), list(o.values()) + [r["id"]]
        if only_open:                          # 讀取後狀態已被別人改掉時不覆蓋
            sql, args = sql + " AND status=?", args + [r["status"]]
        if not c.execute(sql, args).rowcount:
            raise ApiError("這筆反饋剛被更新過，沒有存到，請重新整理後再試", 409)
        audit(c, user, "更新反饋", r["no"], "；".join("%s：%s → %s" % (x["label"], x["old"], x["new"]) for x in ch), rec=("feedback", r["id"]), changes=ch)
    return fb_show(fb_get(c, "id", r["id"]))


def fb_edit(c, user, rid, content):
    """反饋人修改還沒處理完的內容並重新提交：狀態回到「待處理」，單號、時間、頁面、位置不變；只保留最後一次的內容，紀錄也不留文字"""
    content = fb_text(content, "反饋內容", FB_LIMIT, True)
    c.execute("UPDATE feedback SET status=status WHERE id=?", (rid,))      # 先鎖定該筆再讀，避免與改狀態、撤回互相覆蓋
    r = fb_get(c, "id", rid)
    if r["user_id"] != user["id"]:
        raise ApiError("只有反饋人本人可以編輯反饋內容，沒有存到", 403)
    if r["status"] not in FB_OPEN:
        raise ApiError("這筆反饋的狀態已是「%s」，不能再編輯；需要時請另送一筆新反饋" % r["status"], 409)
    if content == r["content"]:
        return {"no": r["no"], "status": r["status"], "changed": False}
    st = FB_STATUS[0]
    c.execute("UPDATE feedback SET content=?, status=?, updated_by=?, updated_at=? WHERE id=?", (content, st, user["name"] or user["email"], now(), rid))
    audit(c, user, "編輯反饋", r["no"], "修改反饋內容並重新提交" + ("" if r["status"] == st else "；狀態：%s → %s" % (r["status"], st)), rec=("feedback", rid),
          changes=[{"label": "狀態", "old": r["status"], "new": st}] if r["status"] != st else None)
    return {"no": r["no"], "status": st, "changed": True}


def fb_ai(c, method, no, q, d):
    """AI 專用：讀取反饋、回寫處理結果；不提供帳號 Email，也讀不到其他資料"""
    if method == "GET" and not no:
        st = q.get("status")
        if st and st not in FB_STATUS:
            raise ApiError("狀態不正確")
        out = [{k: v for k, v in r.items() if k not in ("id", "user_id", "email")} for r in reversed(fb_list(c)) if not st or r["status"] == st]
        return {"version": APP_VERSION, "env": "雲端" if CLOUD else "本機", "count": len(out), "rows": out}
    if method != "POST" or not no:
        raise ApiError("not found", 404)
    r, st = fb_get(c, "no", no), d.get("status")
    if r["status"] not in FB_OPEN:
        raise ApiError("%s 的狀態是「%s」，AI 不能再修改" % (no, r["status"]), 409)
    if st not in FB_STATUS[:4]:
        raise ApiError("狀態須為：待處理、討論中、已完成、不調整")
    need = [("reason", "判斷理由")] + ([("reply", "處理說明")] if st in ("已完成", "不調整") else []) + ([("done_version", "完成版本號")] if st == "已完成" else [])
    for k, lab in need:
        fb_text(d.get(k), lab, FB_LIMIT, True)
    d = {k: d[k] for k in ("status", "reply", "reason", "done_version") if d.get(k)}
    return {k: v for k, v in fb_update(c, {"email": "AI 開發助理"}, r, d, "AI 開發助理", True).items() if k in ("no", "status", "updated_at")}


# ================================================================ HTTP
class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    # ---------- 回應
    def send_json(self, obj, code=200, cookie=None):
        b = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(b)))
        self.send_header("Cache-Control", "no-store")
        if cookie is not None:
            self.send_header("Set-Cookie", cookie)
        self.end_headers()
        self.wfile.write(b)

    def body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n > 30 * 1024 * 1024:
            raise ApiError("檔案過大")
        return self.rfile.read(n) if n else b""

    def jbody(self):
        b = self.body()
        try:
            return json.loads(b.decode("utf-8")) if b else {}
        except ValueError:
            raise ApiError("資料格式錯誤")

    def cookie(self, token, max_age):
        sec = "; Secure" if CLOUD or self.headers.get("X-Forwarded-Proto") == "https" else ""
        return "sid=%s; Path=/; HttpOnly; SameSite=Strict; Max-Age=%d%s" % (token, max_age, sec)

    # ---------- 路由
    def route(self, method):
        u = urlparse(self.path)
        p = u.path.rstrip("/") or "/"
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        try:
            if p == "/healthz" and method == "GET":          # 健康檢查（不需登入）；預設不連資料庫（雲端資料庫閒置會自動暫停以節省免費額度），?db=1 才檢查資料庫
                if q.get("db") == "1":
                    with tx() as c:
                        c.execute("SELECT 1").fetchone()
                return self.send_json({"ok": True, "version": APP_VERSION, "db": "postgresql" if PG else "sqlite"})
            if p.startswith("/tasks/"):
                return self.tasks(method, p[len("/tasks/"):])
            m = re.fullmatch(r"/ai/feedback(?:/(F-\d{3,}))?", p)
            if m:
                return self.ai_feedback(method, m.group(1), q)
            if p.startswith("/api/"):
                # 防止跨站請求：非 GET 一律要求自訂標頭
                if method != "GET" and self.headers.get("X-Req") != "1":
                    raise ApiError("不允許的請求", 403)
                self.query = q
                return self.api(method, p[5:].split("/"), q)
            if method != "GET":
                raise ApiError("not found", 404)
            return self.static(p)
        except ApiError as e:
            self.send_json({"error": str(e)}, e.code)
        except Exception as e:  # noqa
            print("[錯誤]", repr(e))
            self.send_json({"error": "伺服器錯誤：%s" % e}, 500)

    def do_GET(self):
        self.route("GET")

    def do_POST(self):
        self.route("POST")

    def do_PUT(self):
        self.route("PUT")

    def do_DELETE(self):
        self.route("DELETE")

    def static(self, p):
        if p == "/":
            p = "/index.html"
        f = os.path.normpath(os.path.join(STATIC, p.lstrip("/")))
        if not f.startswith(STATIC) or not os.path.isfile(f):
            raise ApiError("not found", 404)
        ctype = {".html": "text/html; charset=utf-8", ".js": "text/javascript; charset=utf-8",
                 ".css": "text/css; charset=utf-8", ".svg": "image/svg+xml"}.get(os.path.splitext(f)[1], "application/octet-stream")
        with open(f, "rb") as fh:
            b = fh.read()
        if f.endswith(".html"):          # 網頁內嵌版號：前端發現與伺服器版號不同時自動重新載入（避免手機沿用舊網頁）
            b = b.replace(b"__APP_VERSION__", APP_VERSION.encode())
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    # ---------- 身分
    def current_user(self, c):
        ck = SimpleCookie(self.headers.get("Cookie") or "")
        tok = ck["sid"].value if "sid" in ck else None
        if not tok:
            return None
        r = c.execute("""SELECT u.*, s.log_id AS _log_id, s.expires AS _expires, s.last_act AS _last_act,
                         (SELECT name FROM roles WHERE id=u.role_id) AS role_name FROM sessions s
                         JOIN users u ON u.id=s.user_id WHERE s.token=?""", (tok,)).fetchone()
        if not r:
            return None
        if r["_expires"] < now():
            c.execute("""UPDATE session_log SET logout_at=COALESCE(last_seen, login_at), logout_type='逾時'
                         WHERE id=? AND logout_at IS NULL""", (r["_log_id"],))
            c.execute("DELETE FROM sessions WHERE token=?", (tok,))
            return None
        if r["status"] != "active" or is_expired(r):
            end_sessions(c, "帳號到期" if is_expired(r) else "帳號停用", token=tok)
            return None
        # 閒置自動登出（v0.84）：前端以 X-Idle 回報距離上次操作的秒數（心跳也會帶）；沒有帶視為剛操作
        idle = self.headers.get("X-Idle")
        try:
            idle = max(0, int(float(idle))) if idle is not None else 0
        except ValueError:
            idle = 0
        lim = idle_minutes(c)
        if lim:
            nowdt = datetime.datetime.now()
            last = r["_last_act"]
            stale = idle > lim * 60 + IDLE_GRACE
            if last and not stale:
                try:
                    stale = (nowdt - datetime.datetime.strptime(last, "%Y-%m-%d %H:%M:%S")).total_seconds() > lim * 60 + IDLE_GRACE
                except ValueError:
                    stale = False
            if stale:
                end_sessions(c, "閒置登出", token=tok)
                c.commit()                                     # 之後回 401 會還原交易，先確定登出
                return None
        act = (datetime.datetime.now() - datetime.timedelta(seconds=idle)).strftime("%Y-%m-%d %H:%M:%S")
        if not r["_last_act"] or act > r["_last_act"]:
            c.execute("UPDATE sessions SET expires=?, last_act=? WHERE token=?", (later(hours=SESSION_HOURS), act, tok))
        else:
            c.execute("UPDATE sessions SET expires=? WHERE token=?", (later(hours=SESSION_HOURS), tok))
        if r["_log_id"]:
            c.execute("UPDATE session_log SET last_seen=? WHERE id=?", (now(), r["_log_id"]))
        REQ.sid = r["_log_id"]
        return dict(r)

    @staticmethod
    def need(user, page, act="view"):
        if not user:
            raise ApiError("請先登入", 401)
        if not user_perms(user)[page].get(act):
            raise ApiError("您沒有此功能的權限，請洽系統管理者", 403)

    # ================================================================ 專案管理 API：/api/pm/...
    def api_pm(self, c, user, method, parts):
        need = lambda page, act="view": self.need(user, page, act)  # noqa: E731
        scope = dom_scope(user)
        res = parts[1] if len(parts) > 1 else ""
        pid = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else None
        sub = parts[3] if len(parts) > 3 else None
        today = datetime.date.today().isoformat()
        mine = pm_staff_names(c, user)

        def get_project(i, act="view"):
            p = c.execute("SELECT * FROM pm_projects WHERE id=?", (i,)).fetchone() if i else None
            if not p or not pm_can_see(c, user, scope, p, mine):
                raise ApiError("找不到這個專案，或您沒有查看權限", 404)
            if act == "edit" and not pm_can_edit(c, user, scope, p):
                raise ApiError("您沒有編修這個專案的權限（需「專案」編輯權限與該應用領域的編修權限）", 403)
            return p

        # ---------- 基本資料：選單、範本清單
        if res == "meta" and method == "GET":
            return self.send_json({
                "templates": rows(c.execute("""SELECT t.id, t.name, t.ptype, t.src, (SELECT COUNT(*) FROM pm_tpl_phases WHERE tpl_id=t.id) AS n_phases
                                               FROM pm_templates t ORDER BY sort, id""")),
                "lead_roles": pm_lead_roles(c), "fixed_check": list(PM_CHECK_FIXED), "inactive": list(PM_INACTIVE),
                "done": [PM_ACT, PM_NA], "mine": sorted(mine), "my_company": my_company(c), "tender": PM_TENDER, "croles": list(PM_CROLES),
                "tender_ms": [{"id": d["id"], "code": d["code"], "name": d["name"], "has_time": d.get("has_time") or 0} for d in ms_defs(c)
                              if d["code"] in TENDER_MS and ms_applicable(d, {"src": PM_TENDER})]})

        if res == "companies" and method == "GET":         # 公司名稱建議（承攬關係用）：專案廠商、可看到的訂單／案源／專案客戶
            need("pm_projects")
            seen, out = set(), []

            def add(name, tax=None):
                k = co_key(name)
                if name and k not in seen:
                    seen.add(k)
                    out.append({"name": name, "tax_id": tax or ""})
            me = my_company(c)
            add(me["name"], me["tax_id"])
            for r in c.execute("SELECT name, tax_id FROM pm_parties ORDER BY (tax_id IS NULL), name").fetchall():
                add(r["name"], r["tax_id"])
            for p in c.execute("SELECT customer, domain, sub_domain, open_date FROM pm_projects WHERE customer IS NOT NULL").fetchall():
                if dom_ok(scope, "view", p["domain"], c, p["sub_domain"], p["open_date"]):
                    add(p["customer"])
            if user_perms(user)["orders"].get("view"):
                w, a = dom_sql(c, scope)
                for r in c.execute("SELECT o.customer FROM orders o WHERE %s AND COALESCE(o.customer,'')<>'' GROUP BY o.customer ORDER BY COUNT(*) DESC" % w, a).fetchall():
                    add(r[0])
            if user_perms(user)["opps"].get("view"):
                w, a = dom_sql(c, scope, ycol="o.expected_month", src="opportunities o")
                for r in c.execute("SELECT o.customer FROM opportunities o WHERE %s AND COALESCE(o.customer,'')<>'' GROUP BY o.customer ORDER BY COUNT(*) DESC" % w, a).fetchall():
                    add(r[0])
            return self.send_json({"rows": out[:3000]})

        # 新增專案時以招標／決標公告帶入（v0.94）：只辨識不寫入
        if res == "notice-parse" and method == "POST":
            need("pm_projects", "create")
            want = {"tender": "招標公告", "award": "決標公告"}.get(txt(self.query.get("kind")) or "")
            if not want:
                raise ApiError("請指定公告種類")
            b = self.body()
            if not b.startswith(b"%PDF"):
                raise ApiError("請選擇 PDF 檔（政府電子採購網公告「友善列印」另存的 PDF）")
            try:
                parsed = notice_parse(b)
            except ApiError:
                raise
            except Exception:
                raise ApiError("無法解析這個 PDF，請確認檔案是否完整")
            warn = []
            if parsed["kind"] and parsed["kind"] != want:
                warn.append("這份檔案看起來是「%s」，不是「%s」，請確認是否選錯檔案" % (parsed["kind"], want))
            if not parsed["kind"]:
                warn.append("無法判斷這份檔案是招標公告或決標公告")
            return self.send_json(dict(parsed, warnings=warn, ms=notice_ms(c, parsed, PM_TENDER), labels=TENDER_LBL))

        if res == "next-id" and method == "GET":
            need("pm_projects")
            return self.send_json({"case_id": pm_next_case_id(c, txt(self.query.get("no")), txt(self.query.get("type")))})

        # ---------- 招標文件檔案（v0.93）：下載、刪除（永久）
        if res == "tdoc-files" and pid:
            f = c.execute("SELECT * FROM pm_tdoc_files WHERE id=?", (pid,)).fetchone()
            if not f:
                raise ApiError("找不到這個檔案", 404)
            p = get_project(f["project_id"], "edit" if method == "DELETE" else "view")
            if method == "GET":
                b = td_file_read(c, f)
                self.send_response(200)
                self.send_header("Content-Type", mimetypes.guess_type(f["name"])[0] or "application/octet-stream")
                self.send_header("Content-Disposition", "%s; filename*=UTF-8''%s" % ("inline" if self.query.get("inline") else "attachment", quote(f["name"])))
                self.send_header("Content-Length", str(len(b)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(b)
                return
            if method == "DELETE":
                c.execute("DELETE FROM pm_tdoc_files WHERE id=?", (pid,))
                td_file_remove(dict(f), c)
                left = c.execute("SELECT COUNT(*) FROM pm_tdoc_files WHERE doc_id=?", (f["doc_id"],)).fetchone()[0]
                if not left:
                    c.execute("DELETE FROM pm_tdocs WHERE id=?", (f["doc_id"],))
                audit(c, user, "刪除招標文件", pm_label(p), "%s（V%d）永久刪除" % (f["rel_path"], f["ver"]), rec=("pm_projects", p["id"]),
                      changes=[{"label": "招標文件", "old": "%s（V%d）" % (f["rel_path"], f["ver"]), "new": ""}])
                return self.send_json({"ok": True})
            raise ApiError("not found", 404)

        # ---------- 合約（v0.89）：清單、明細、進度紀錄、版本檔案、匯入
        if res in ("contracts", "ct-logs", "ct-files"):
            need("pm_contracts")
            if res == "contracts" and method == "GET" and pid is None and len(parts) > 2 and parts[2] == "next-no":
                return self.send_json({"review_no": ct_next_no(c, txt(self.query.get("year")))})
            if res == "contracts" and method == "GET" and pid is None and len(parts) > 2 and parts[2] == "template":
                cols = [{"t": lab} for _, lab in CT_IMPORT]
                for col, (k, _) in zip(cols, CT_IMPORT):
                    if k == "status":
                        col["opts"] = opt_list(c, "pm_ct_status")
                    elif k == "ctype":
                        col["opts"] = opt_list(c, "pm_ct_type")
                    elif k == "amount":
                        col["type"] = "money"
                b = build_xlsx("合約審閱申請表", cols, [])
                return send_file_bytes(self, b, "xlsx")
            if res == "contracts" and method == "POST" and pid is None and len(parts) > 2 and parts[2] == "import":
                need("pm_contracts", "create")
                b = self.body()
                if not b:
                    raise ApiError("沒有收到檔案")
                dry = self.query.get("dry") == "1"
                out = ct_import(c, user, b, dry)
                if dry:
                    c.rollback()
                else:
                    audit(c, user, "匯入合約", "%d 筆" % out["count"]["新增"], "重複略過 %d 筆；錯誤 %d 筆" % (out["count"]["重複"], out["count"]["錯誤"]))
                return self.send_json(out)
            if res == "contracts" and pid is None:
                if method == "GET":
                    pj = self.query.get("project")
                    return self.send_json({"rows": ct_list(c, int(pj) if pj and str(pj).isdigit() else None),
                                           "done": list(CT_DONE), "next_no": ct_next_no(c)})
                if method == "POST":
                    need("pm_contracts", "create")
                    d = self.jbody()
                    o = ct_clean(c, d)
                    o.update(created_at=now(), created_by=user["email"], updated_at=now(), updated_by=user["email"])
                    ks = list(o)
                    cid = c.execute("INSERT INTO pm_contracts(%s) VALUES(%s)" % (",".join(ks), ",".join("?" * len(ks))), [o[k] for k in ks]).lastrowid
                    lg = txt(d.get("first_log"))
                    if lg:
                        c.execute("INSERT INTO pm_ct_logs(contract_id, log_date, content, created_by, created_at) VALUES(?,?,?,?,?)",
                                  (cid, pm_date(d.get("first_log_date"), "紀錄日期") or datetime.date.today().isoformat(), lg[:2000], user["email"], now()))
                    audit(c, user, "新增合約", ct_label(o), "；".join("%s：%s" % (CT_LABELS[k], ct_show(c, k, o[k])) for k in CT_FIELDS if o[k] not in (None, "")),
                          rec=("pm_contracts", cid))
                    return self.send_json({"id": cid})
                raise ApiError("not found", 404)
            if res == "contracts":
                old = c.execute("SELECT * FROM pm_contracts WHERE id=?", (pid,)).fetchone()
                if not old:
                    raise ApiError("找不到這份合約（可能已刪除）", 404)
                lab = ct_label(old)
                if method == "GET" and not sub:
                    return self.send_json(ct_full(c, pid))
                if method == "PUT" and not sub:
                    need("pm_contracts", "edit")
                    o = ct_clean(c, self.jbody(), pid)
                    ch = [{"label": CT_LABELS[k], "old": ct_show(c, k, old[k]), "new": ct_show(c, k, o[k])} for k in CT_FIELDS
                          if (old[k] if old[k] != "" else None) != o[k]]
                    if ch:
                        o.update(updated_at=now(), updated_by=user["email"])
                        c.execute("UPDATE pm_contracts SET %s WHERE id=?" % ",".join("%s=?" % k for k in o), list(o.values()) + [pid])
                        audit(c, user, "修改合約", ct_label(o), "；".join("%s：%s → %s" % (x["label"], x["old"], x["new"]) for x in ch),
                              rec=("pm_contracts", pid), changes=ch)
                    return self.send_json({"ok": True})
                if method == "DELETE" and not sub:
                    need("pm_contracts", "delete")
                    data = {"row": dict(old), "logs": rows(c.execute("SELECT * FROM pm_ct_logs WHERE contract_id=?", (pid,))),
                            "files": rows(c.execute("SELECT * FROM pm_ct_files WHERE contract_id=?", (pid,)))}
                    trash_put(c, user, "pm_contracts", pid, lab, "進度紀錄 %d 筆；檔案 %d 個" % (len(data["logs"]), len(data["files"])), data)
                    c.execute("DELETE FROM pm_ct_logs WHERE contract_id=?", (pid,))
                    c.execute("DELETE FROM pm_ct_files WHERE contract_id=?", (pid,))
                    c.execute("DELETE FROM pm_contracts WHERE id=?", (pid,))
                    audit(c, user, "刪除合約", lab, "移到回收桶", rec=("pm_contracts", pid))
                    return self.send_json({"ok": True})
                if method == "POST" and sub == "logs":
                    need("pm_contracts", "edit")
                    d = self.jbody()
                    tx_ = txt(d.get("content"))
                    if not tx_:
                        raise ApiError("請填寫進度說明")
                    dt = pm_date(d.get("log_date"), "紀錄日期") or datetime.date.today().isoformat()
                    fid = d.get("file_id") or None
                    if fid and not c.execute("SELECT 1 FROM pm_ct_files WHERE id=? AND contract_id=?", (fid, pid)).fetchone():
                        raise ApiError("對應的版本檔案不存在")
                    lid = c.execute("INSERT INTO pm_ct_logs(contract_id, log_date, content, file_id, created_by, created_at) VALUES(?,?,?,?,?,?)",
                                    (pid, dt, tx_[:2000], fid, user["email"], now())).lastrowid
                    c.execute("UPDATE pm_contracts SET updated_at=?, updated_by=? WHERE id=?", (now(), user["email"], pid))
                    audit(c, user, "新增合約進度紀錄", lab, "%s %s" % (dt, tx_[:200]), rec=("pm_ct_logs", lid, pid))
                    return self.send_json({"id": lid})
                if method == "POST" and sub == "files":
                    need("pm_contracts", "edit")
                    b = self.body()
                    if not b:
                        raise ApiError("沒有收到檔案")
                    if len(b) > PM_FILE_MAX:
                        raise ApiError("檔案不可超過 20 MB")
                    name = unquote(self.headers.get("X-Filename") or "檔案")
                    name = re.sub(r'[\\/:*?"<>|\r\n]+', "_", os.path.basename(name)).strip() or "檔案"
                    src = unquote(self.headers.get("X-Src") or "") or None
                    if src and src not in opt_list(c, "pm_ct_src"):
                        raise ApiError("檔案來源「%s」不在選單中" % src)
                    note = (unquote(self.headers.get("X-Note") or "").strip() or None)
                    if note and len(note) > 500:
                        raise ApiError("版本說明太長（最多 500 字）")
                    # 版本號只增不減：刪除過的版本號不再使用（ver_seq 記錄已用過的最大號）
                    ver = max(old["ver_seq"] or 0, c.execute("SELECT MAX(ver) AS m FROM pm_ct_files WHERE contract_id=?", (pid,)).fetchone()["m"] or 0) + 1
                    fid = c.execute("""INSERT INTO pm_ct_files(contract_id, ver, src, name, size, note, uploaded_by, uploaded_at)
                                       VALUES(?,?,?,?,?,?,?,?)""", (pid, ver, src, name[:150], len(b), note, user["email"], now())).lastrowid
                    c.execute("UPDATE pm_ct_files SET path=? WHERE id=?", (ct_file_save(c, fid, pid, name, b), fid))
                    c.execute("UPDATE pm_contracts SET updated_at=?, updated_by=?, ver_seq=? WHERE id=?", (now(), user["email"], ver, pid))
                    audit(c, user, "上傳合約版本", lab, "V%d %s（%s，%d KB）%s" % (ver, name, src or "未標示來源", max(1, len(b) // 1024), "；" + note if note else ""),
                          rec=("pm_ct_files", fid, pid))
                    return self.send_json({"id": fid, "ver": ver})
                raise ApiError("not found", 404)
            if res == "ct-logs" and pid:
                lg = c.execute("SELECT * FROM pm_ct_logs WHERE id=?", (pid,)).fetchone()
                if not lg:
                    raise ApiError("找不到這筆進度紀錄", 404)
                k = c.execute("SELECT * FROM pm_contracts WHERE id=?", (lg["contract_id"],)).fetchone()
                need("pm_contracts", "edit")
                if method == "PUT":
                    d = self.jbody()
                    tx_ = txt(d.get("content"))
                    if not tx_:
                        raise ApiError("請填寫進度說明")
                    dt = pm_date(d.get("log_date"), "紀錄日期") or lg["log_date"]
                    fid = d.get("file_id") or None
                    if fid and not c.execute("SELECT 1 FROM pm_ct_files WHERE id=? AND contract_id=?", (fid, lg["contract_id"])).fetchone():
                        raise ApiError("對應的版本檔案不存在")
                    ch = [x for x in ({"label": "進度紀錄日期", "old": lg["log_date"] or "", "new": dt or ""},
                                      {"label": "進度說明", "old": lg["content"] or "", "new": tx_[:2000]}) if x["old"] != x["new"]]
                    c.execute("UPDATE pm_ct_logs SET log_date=?, content=?, file_id=?, updated_by=?, updated_at=? WHERE id=?",
                              (dt, tx_[:2000], fid, user["email"], now(), pid))
                    if ch:
                        audit(c, user, "修改合約進度紀錄", ct_label(k), "；".join("%s：%s → %s" % (x["label"], x["old"], x["new"]) for x in ch),
                              rec=("pm_ct_logs", pid, lg["contract_id"]), changes=ch)
                    return self.send_json({"ok": True})
                if method == "DELETE":
                    c.execute("DELETE FROM pm_ct_logs WHERE id=?", (pid,))
                    audit(c, user, "刪除合約進度紀錄", ct_label(k), "%s %s" % (lg["log_date"] or "", (lg["content"] or "")[:200]),
                          rec=("pm_ct_logs", pid, lg["contract_id"]))
                    return self.send_json({"ok": True})
                raise ApiError("not found", 404)
            if res == "ct-files" and pid:
                f = c.execute("SELECT * FROM pm_ct_files WHERE id=?", (pid,)).fetchone()
                if not f:
                    raise ApiError("找不到這個檔案", 404)
                k = c.execute("SELECT * FROM pm_contracts WHERE id=?", (f["contract_id"],)).fetchone()
                if method == "GET":
                    b = ct_file_read(c, f)
                    self.send_response(200)
                    self.send_header("Content-Type", mimetypes.guess_type(f["name"])[0] or "application/octet-stream")
                    self.send_header("Content-Disposition", "attachment; filename*=UTF-8''%s" % quote(f["name"]))
                    self.send_header("Content-Length", str(len(b)))
                    self.send_header("Cache-Control", "no-store")
                    self.end_headers()
                    self.wfile.write(b)
                    return
                if method == "PUT":
                    need("pm_contracts", "edit")
                    d = self.jbody()
                    src, note = txt(d.get("src")), txt(d.get("note"))
                    if src and src not in opt_list(c, "pm_ct_src"):
                        raise ApiError("檔案來源「%s」不在選單中" % src)
                    if note and len(note) > 500:
                        raise ApiError("版本說明太長（最多 500 字）")
                    ch = [x for x in ({"label": "V%d 來源" % f["ver"], "old": f["src"] or "", "new": src or ""},
                                      {"label": "V%d 說明" % f["ver"], "old": f["note"] or "", "new": note or ""}) if x["old"] != x["new"]]
                    c.execute("UPDATE pm_ct_files SET src=?, note=? WHERE id=?", (src, note, pid))
                    if ch:
                        audit(c, user, "修改合約版本說明", ct_label(k), "；".join("%s：%s → %s" % (x["label"], x["old"], x["new"]) for x in ch),
                              rec=("pm_ct_files", pid, f["contract_id"]), changes=ch)
                    return self.send_json({"ok": True})
                if method == "DELETE":
                    need("pm_contracts", "delete")
                    c.execute("DELETE FROM pm_ct_files WHERE id=?", (pid,))
                    c.execute("UPDATE pm_ct_logs SET file_id=NULL WHERE file_id=?", (pid,))
                    ct_file_remove(f, c)
                    audit(c, user, "刪除合約版本", ct_label(k), "V%d %s（版本號不再重複使用）" % (f["ver"], f["name"]), rec=("pm_ct_files", pid, f["contract_id"]))
                    return self.send_json({"ok": True})
                raise ApiError("not found", 404)
            raise ApiError("not found", 404)

        # ---------- 專案
        if res == "projects":
            need("pm_projects")
            if method == "GET" and not pid:
                out = []
                for p in c.execute("SELECT * FROM pm_projects ORDER BY COALESCE(open_date,'') DESC, id DESC").fetchall():
                    if not pm_can_see(c, user, scope, p, mine):
                        continue
                    x = dict(p)
                    x.update(pm_summary(c, p, today))
                    x["phases"] = rows(c.execute("SELECT id, name, sort, plan_start, plan_end, act_start, act_end FROM pm_phases WHERE project_id=? ORDER BY sort, id", (p["id"],)))
                    x["members"] = rows(c.execute("SELECT phase_id, role, staff, kind FROM pm_members WHERE project_id=?", (p["id"],)))
                    x["mine"] = any(m["staff"] in mine for m in x["members"])
                    x["can_edit"] = pm_can_edit(c, user, scope, p)
                    ps = rows(c.execute("SELECT kind, name, tax_id, is_lead, is_prime, pending FROM pm_parties WHERE project_id=? ORDER BY kind, seq", (p["id"],)))
                    x["party_txt"] = " ".join("%s %s" % (r["name"], r["tax_id"] or "") for r in ps)
                    x["jv_lead"] = next((r["name"] for r in ps if r["kind"] == "jv" and r["is_lead"]), None)
                    if p["order_id"]:
                        o = c.execute("SELECT amount FROM orders WHERE id=?", (p["order_id"],)).fetchone()
                        x["amount"] = o["amount"] if o else None
                    out.append(x)
                return self.send_json({"rows": out})
            if method == "GET" and pid and not sub:
                p0 = get_project(pid)
                p, ph, ck, mb = pm_project_full(c, pid)
                p["can_edit"] = pm_can_edit(c, user, scope, p0)
                p["is_lead"] = pm_is_lead(c, user, p0, mine)
                return self.send_json({"project": p, "phases": ph, "checks": ck, "members": mb})
            if method == "POST" and not pid:
                need("pm_projects", "create")
                d = self.jbody()
                o = pm_clean_project(c, d)
                ps = pm_clean_parties(c, o, d)
                need_dom(scope, o["domain"], "edit", c, o["sub_domain"], o["open_date"])
                o["created_at"], o["created_by"], o["updated_at"] = now(), user["email"], now()
                cols = PM_PROJ_FIELDS + ["created_at", "created_by", "updated_at"]
                nid = c.execute("INSERT INTO pm_projects(%s) VALUES(%s)" % (",".join(cols), ",".join("?" * len(cols))), [o[k] for k in cols]).lastrowid
                pm_parties_save(c, nid, ps)
                snap = chg_snapshot_pm(o) + ([{"label": "承攬關係", "old": "", "new": pm_parties_text(ps)}] if ps else [])
                snap += pm_form_ms(c, user, nid, d)
                audit(c, user, "新增專案", pm_label(o), "", rec=("pm_projects", nid), changes=snap)
                p = c.execute("SELECT * FROM pm_projects WHERE id=?", (nid,)).fetchone()
                if str(d.get("tpl_id") or "").isdigit():
                    t, phases = pm_structure_from_tpl(c, int(d["tpl_id"]))
                    pm_apply(c, user, p, phases, t["name"], t["id"])
                elif str(d.get("src_project_id") or "").isdigit():
                    sp, phases = pm_structure_from_project(c, int(d["src_project_id"]))
                    if not pm_can_see(c, user, scope, sp, mine):
                        raise ApiError("找不到作為範本的專案", 404)
                    pm_apply(c, user, p, phases, "專案 " + pm_label(sp))
                return self.send_json({"id": nid, "case_id": o["case_id"]})
            if method == "PUT" and pid and not sub:
                p = get_project(pid, "edit")
                d = self.jbody()
                o = pm_clean_project(c, d, p)
                ps = pm_clean_parties(c, o, d)
                need_dom(scope, o["domain"], "edit", c, o["sub_domain"], o["open_date"])
                c.execute("UPDATE pm_projects SET %s, updated_at=? WHERE id=?" % ",".join("%s=?" % k for k in PM_PROJ_FIELDS),
                          [o[k] for k in PM_PROJ_FIELDS] + [now(), pid])
                old_ps = pm_parties_text(pm_parties_get(c, pid))
                pm_parties_save(c, pid, ps)
                ch = chg_list_pm(PM_PROJ_FIELDS, dict(p), o)
                new_ps = pm_parties_text(pm_parties_get(c, pid))
                if new_ps != old_ps:
                    ch.append({"label": "承攬關係", "old": old_ps, "new": new_ps})
                ch += pm_form_ms(c, user, pid, d)
                audit(c, user, "修改專案", pm_label(o), "；".join("%s：%s → %s" % (x["label"], x["old"], x["new"]) for x in ch),
                      rec=("pm_projects", pid), changes=ch)
                return self.send_json({"ok": True})
            if method == "DELETE" and pid and not sub:
                need("pm_projects", "delete")
                p = get_project(pid, "edit")
                data = {"row": dict(p), "phases": rows(c.execute("SELECT * FROM pm_phases WHERE project_id=?", (pid,))),
                        "checks": rows(c.execute("SELECT * FROM pm_checks WHERE project_id=?", (pid,))),
                        "members": rows(c.execute("SELECT * FROM pm_members WHERE project_id=?", (pid,))),
                        "files": rows(c.execute("SELECT * FROM pm_files WHERE project_id=?", (pid,))),
                        "parties": rows(c.execute("SELECT * FROM pm_parties WHERE project_id=?", (pid,))),
                        "gnodes": rows(c.execute("SELECT * FROM pm_gnodes WHERE project_id=?", (pid,))),
                        "gedges": rows(c.execute("SELECT * FROM pm_gedges WHERE project_id=?", (pid,))),
                        "ms_vals": rows(c.execute("SELECT * FROM pm_ms_vals WHERE project_id=?", (pid,))),
                        "tdocs": rows(c.execute("SELECT * FROM pm_tdocs WHERE project_id=?", (pid,))),
                        "tdoc_files": rows(c.execute("SELECT * FROM pm_tdoc_files WHERE project_id=?", (pid,))),
                        "tdoc_folders": rows(c.execute("SELECT * FROM pm_tdoc_folders WHERE project_id=?", (pid,))),
                        "tender_items": rows(c.execute("SELECT * FROM pm_tender_items WHERE project_id=?", (pid,)))}
                trash_put(c, user, "pm_projects", pid, pm_label(p), "階段 %d；查核點 %d；成員 %d；附件 %d" % (
                    len(data["phases"]), len(data["checks"]), len(data["members"]), len(data["files"])), data,
                    p["domain"], p["sub_domain"], p["open_date"])
                for t in ("pm_files", "pm_checks", "pm_phases", "pm_members", "pm_parties", "pm_gnodes", "pm_gedges", "pm_ms_vals", "pm_tdocs", "pm_tdoc_files", "pm_tdoc_folders", "pm_tender_items"):
                    c.execute("DELETE FROM %s WHERE project_id=?" % t, (pid,))
                c.execute("DELETE FROM pm_projects WHERE id=?", (pid,))
                audit(c, user, "刪除專案", pm_label(p), "移到回收桶", rec=("pm_projects", pid))
                return self.send_json({"ok": True})
            # 轉成案（v0.63）：立案 → 成案；記成案日期、金額、合約竣工日、保固起訖；可建立新訂單、對應既有訂單或不建立
            # 招標文件（v0.93）：清單、上傳（資料夾匯入逐檔上傳，X-Path＝相對路徑）
            # 招標文件移動、資料夾改名（v0.97）
            if pid and sub == "tdocs" and method == "PUT" and len(parts) > 4 and parts[4] in ("move", "rename", "mkdir", "rmdir"):
                p = get_project(pid, "edit")
                f = {"move": td_move, "rename": td_rename, "mkdir": td_mkdir, "rmdir": td_rmdir}[parts[4]]
                r = f(c, user, p, self.jbody())
                return self.send_json({"ok": True, "path": r} if parts[4] == "mkdir" else {"ok": True, "moved": r})
            if pid and sub == "tdocs" and method in ("GET", "POST"):
                p = get_project(pid, "edit" if method == "POST" else "view")
                if method == "GET":
                    return self.send_json({"docs": td_list(c, pid), "folders": [r["path"] for r in c.execute("SELECT path FROM pm_tdoc_folders WHERE project_id=? ORDER BY path", (pid,))],
                                           "can_edit": pm_can_edit(c, user, scope, p)})
                kind = unquote(self.headers.get("X-Kind") or "") or None
                if kind and kind not in TD_KINDS:
                    raise ApiError("文件種類不正確")
                rel = unquote(self.headers.get("X-Path") or self.headers.get("X-Filename") or "")
                r = td_add(c, user, p, rel, self.body(), kind)
                if r["status"] != "dup":
                    audit(c, user, "上傳招標文件", pm_label(p), "%s %s（V%d）" % ("新增" if r["status"] == "new" else "新版本", rel, r["ver"]),
                          rec=("pm_projects", pid), changes=[{"label": "招標文件", "old": "", "new": "%s（V%d）" % (rel, r["ver"])}])
                return self.send_json(r)
            # 標案資訊（v0.94）
            if pid and sub == "tender" and method == "PUT":
                p = get_project(pid, "edit")
                d = self.jbody()
                ch = tender_save(c, user, p, d)
                if ch:
                    why = txt(d.get("reason"))
                    audit(c, user, "修改標案資訊", pm_label(p), "；".join("%s：%s → %s" % (x["label"], (x["old"] or "（空白）")[:80], (x["new"] or "（空白）")[:80]) for x in ch)
                          + ("；原因：" + why if why else ""), rec=("pm_projects", pid), changes=ch + ([{"label": "異動原因", "old": "", "new": why}] if why else []))
                return self.send_json({"ok": True, "changed": len(ch)})
            # 招標／決標公告辨識（v0.93）：只回傳預覽，不寫入；確認後由前端呼叫重要時程與招標文件上傳
            if pid and sub == "notice" and method == "POST":
                p = get_project(pid, "edit")
                want = {"tender": "招標公告", "award": "決標公告"}.get(txt(self.query.get("kind")) or "")
                if not want:
                    raise ApiError("請指定公告種類")
                b = self.body()
                if not b.startswith(b"%PDF"):
                    raise ApiError("請選擇 PDF 檔（政府電子採購網公告「友善列印」另存的 PDF）")
                try:
                    parsed = notice_parse(b)
                except ApiError:
                    raise
                except Exception:
                    raise ApiError("無法解析這個 PDF，請確認檔案是否完整")
                return self.send_json(notice_preview(c, p, parsed, want))
            # 重要時程（v0.92）：GET 查詢、PUT 更新（需專案編輯權限）
            if pid and sub == "milestones" and method in ("GET", "PUT"):
                p = get_project(pid, "edit" if method == "PUT" else "view")
                if method == "GET":
                    return self.send_json(ms_project(c, p))
                d = self.jbody()
                ch = ms_save(c, user, p, d)
                if ch:
                    why = txt(d.get("reason"))
                    audit(c, user, "修改重要時程", pm_label(p), "；".join("%s：%s → %s" % (x["label"], x["old"] or "（空白）", x["new"] or "（空白）") for x in ch)
                          + ("；原因：" + why if why else ""), rec=("pm_projects", pid),
                          changes=ch + ([{"label": "異動原因", "old": "", "new": why}] if why else []))
                return self.send_json({"ok": True, "changed": len(ch)})
            # 專案關係圖（v0.79）：檢視＝可看到專案；編修＝專案編輯權限或專案經理（PJM 主責），與「成員」相同
            if pid and sub == "graph" and method in ("GET", "PUT"):
                p = get_project(pid)
                ok = pm_can_edit(c, user, scope, p) or pm_is_lead(c, user, p, mine)
                gs = txt(self.query.get("scope")) or ""
                if gs and not re.fullmatch(r"[A-Za-z0-9_-]{1,24}", gs):
                    raise ApiError("圖的編號不正確")
                if method == "GET":
                    return self.send_json(dict(pm_graph_get(c, pid, gs), can_edit=ok))
                if not ok:
                    raise ApiError("只有專案經理（PJM 主責）或有專案編輯權限者可以編輯關係圖", 403)
                old = pm_graph_get(c, pid, gs)
                d = self.jbody()
                ns, es = pm_graph_clean(c, d, gs, pid)
                cross = None
                allnm = {r["nid"]: r["name"] for r in c.execute("SELECT nid, name FROM pm_gnodes WHERE project_id=?", (pid,))}
                if gs:
                    cross = pm_graph_cross_clean(c, pid, gs, d, {n["nid"]: n["name"] for n in ns})
                    old = dict(old, edges=old["edges"] + [e for e in old.get("cross", []) if not e.get("ro")])
                dropped = pm_graph_save(c, pid, ns, es, gs, cross)
                changed, ch = pm_graph_diff(old, ns, es + (cross or []), allnm)
                title = ("人員組織圖（%s）" % old["org"]["name"]) if gs else "分包組織圖"
                if dropped:
                    ch.append({"label": "移除人員組織圖", "old": "%d 位人員" % dropped, "new": ""})
                    changed = True
                if changed:
                    for x in ch if gs else []:
                        x["label"] = "%s｜%s" % (title, x["label"])
                    audit(c, user, "修改專案關係圖", pm_label(p), title + "：" + pm_graph_text(ns, es) + "；" + "；".join(
                        "%s：%s" % (x["label"], x["new"] or x["old"]) for x in ch), rec=("pm_projects", pid), changes=ch)
                else:
                    audit(c, user, "調整專案關係圖版面", pm_label(p), title + "：" + pm_graph_text(ns, es))
                return self.send_json(dict(pm_graph_get(c, pid, gs), can_edit=ok))
            if method == "POST" and pid and sub == "award":
                p = get_project(pid, "edit")
                if p["status"] != PM_ST_OPEN:
                    raise ApiError("只有「%s」狀態的專案可以轉成案（目前為「%s」）" % (PM_ST_OPEN, p["status"] or "未設定"))
                d = self.jbody()
                a = {k: pm_date(d.get(k), PM_LABELS[k]) for k in ("award_date", "complete_date", "warranty_start", "warranty_end")}
                if not a["award_date"]:
                    raise ApiError("請填寫成案日期")
                a["award_amount"] = int_amount(d.get("award_amount"), "成案金額（未稅）")
                if a["warranty_start"] and a["warranty_end"] and a["warranty_end"] < a["warranty_start"]:
                    raise ApiError("保固迄日不可早於保固起日")
                mode = d.get("order_mode") or "none"
                order_id, note = p["order_id"], ""
                if mode == "new":
                    need("orders", "create")
                    od = d.get("order") if isinstance(d.get("order"), dict) else {}
                    o = fix_dom(c, clean_order({
                        "project_no": od.get("project_no") or p["project_no"], "open_date": od.get("open_date") or a["award_date"],
                        "customer": p["customer"], "project_name": p["name"], "order_type": od.get("order_type"), "sales": od.get("sales"),
                        "domain": p["domain"], "sub_domain": p["sub_domain"], "amount": a["award_amount"], "note": od.get("note")}))
                    need_dom(scope, o["domain"], "edit", c, o["sub_domain"], o["open_date"])
                    check_order(c, o)
                    opp = c.execute("SELECT * FROM opportunities WHERE id=?", (p["opp_id"],)).fetchone() if p["opp_id"] else None
                    use_opp = opp is not None and not opp["converted_order_id"]
                    order_id = insert(c, "orders", EDIT_FIELDS, o, {"source_opp_id": opp["id"]} if use_opp else None)
                    sync_collected(c, order_id)
                    audit(c, user, "新增訂單", o["project_no"], "由專案 %s 轉成案建立" % p["case_id"], rec=("orders", order_id),
                          changes=chg_snapshot(EDIT_FIELDS, o))
                    if use_opp:
                        c.execute("UPDATE opportunities SET converted_order_id=?, conv_status='已轉訂單', stage=?, probability=1, status='進行中', updated_at=? WHERE id=?",
                                  (order_id, "100% 報價單/合約簽回", now(), opp["id"]))
                        new_o = dict(c.execute("SELECT * FROM opportunities WHERE id=?", (opp["id"],)).fetchone())
                        audit(c, user, "案源轉訂單", o["project_no"], "由專案 %s 轉成案" % p["case_id"], rec=("opportunities", opp["id"]),
                              changes=chg_list(OPP_FIELDS, dict(opp), new_o))
                    note = "；建立訂單 %s" % o["project_no"]
                    if not p["project_no"]:
                        a["project_no"] = o["project_no"]
                elif mode == "link":
                    if not str(d.get("order_id") or "").isdigit():
                        raise ApiError("請選擇要對應的訂單")
                    od = c.execute("SELECT * FROM orders WHERE id=?", (int(d["order_id"]),)).fetchone()
                    if not od or not dom_ok(scope, "view", od["domain"], c, od["sub_domain"], od["open_date"]):
                        raise ApiError("找不到這筆訂單，或您沒有查看權限")
                    order_id = od["id"]
                    note = "；對應訂單 %s" % od["project_no"]
                    if not p["project_no"]:
                        a["project_no"] = od["project_no"]
                elif mode != "none":
                    raise ApiError("訂單選項不正確")
                a["status"], a["order_id"] = PM_ST_AWARD, order_id
                ks = list(a)
                c.execute("UPDATE pm_projects SET %s, updated_at=? WHERE id=?" % ",".join("%s=?" % k for k in ks), [a[k] for k in ks] + [now(), pid])
                ch = chg_list_pm(ks, dict(p), a)
                audit(c, user, "專案轉成案", pm_label(p), "成案金額 %s%s" % (fmt_num(a["award_amount"]), note), rec=("pm_projects", pid), changes=ch)
                return self.send_json({"ok": True, "order_id": order_id})
            # 套用範本或其他專案
            if method == "POST" and pid and sub == "apply":
                p = get_project(pid, "edit")
                d = self.jbody()
                if str(d.get("tpl_id") or "").isdigit():
                    t, phases = pm_structure_from_tpl(c, int(d["tpl_id"]))
                    pm_apply(c, user, p, phases, t["name"], t["id"])
                elif str(d.get("src_project_id") or "").isdigit():
                    if int(d["src_project_id"]) == pid:
                        raise ApiError("不能以專案本身作為範本")
                    sp, phases = pm_structure_from_project(c, int(d["src_project_id"]))
                    if not pm_can_see(c, user, scope, sp, mine):
                        raise ApiError("找不到作為範本的專案", 404)
                    pm_apply(c, user, p, phases, "專案 " + pm_label(sp))
                else:
                    raise ApiError("請選擇生命週期範本或作為範本的專案")
                return self.send_json({"ok": True})
            # 同步範本變更：補上範本中新增的階段與查核點（不刪除既有）
            if method == "POST" and pid and sub == "sync":
                p = get_project(pid, "edit")
                if not p["tpl_id"]:
                    raise ApiError("這個專案不是套用生命週期範本建立的，無法同步")
                t, phases = pm_structure_from_tpl(c, p["tpl_id"])
                exist = {r["name"]: r["id"] for r in c.execute("SELECT id, name FROM pm_phases WHERE project_id=?", (pid,))}
                n_ph = n_ck = 0
                srt = (c.execute("SELECT MAX(sort) FROM pm_phases WHERE project_id=?", (pid,)).fetchone()[0] or 0) + 1
                for ph in phases:
                    if ph["name"] not in exist:
                        exist[ph["name"]] = c.execute("INSERT INTO pm_phases(project_id, name, sort) VALUES(?,?,?)", (pid, ph["name"], srt)).lastrowid
                        srt += 1
                        n_ph += 1
                    phid = exist[ph["name"]]
                    have = {r["name"] for r in c.execute("SELECT name FROM pm_checks WHERE phase_id=?", (phid,))}
                    s2 = (c.execute("SELECT MAX(sort) FROM pm_checks WHERE phase_id=?", (phid,)).fetchone()[0] or 0) + 1
                    for k in ph["checks"]:
                        if k["name"] in have:
                            continue
                        c.execute("""INSERT INTO pm_checks(project_id, phase_id, name, descr, required, items, role, due_days, need_file, sort, status)
                                     VALUES(?,?,?,?,?,?,?,?,?,?,?)""", (pid, phid, k["name"], k.get("descr"), 1 if k.get("required") else 0,
                                                                       json.dumps(pm_items(k.get("items")), ensure_ascii=False), k.get("role"),
                                                                       k.get("due_days"), 1 if k.get("need_file") else 0, s2, PM_TODO))
                        s2 += 1
                        n_ck += 1
                    pm_recalc_due(c, phid)
                audit(c, user, "同步範本變更", pm_label(p), "範本：%s；新增階段 %d 個、查核點 %d 項" % (t["name"], n_ph, n_ck), rec=("pm_projects", pid))
                return self.send_json({"ok": True, "phases": n_ph, "checks": n_ck})
            # 編輯專案的階段與查核點結構
            if method == "PUT" and pid and sub == "structure":
                p = get_project(pid, "edit")
                d = self.jbody()
                return self.send_json(self.pm_save_structure(c, user, p, d.get("phases") or []))
            # 推進階段
            if method == "POST" and pid and sub == "advance":
                p = get_project(pid)
                editor, lead = pm_can_edit(c, user, scope, p), pm_is_lead(c, user, p, mine)
                if not editor and not lead:
                    raise ApiError("只有專案經理（PJM 主責）或有專案編輯權限者可以推進階段", 403)
                d = self.jbody()
                phs = rows(c.execute("SELECT * FROM pm_phases WHERE project_id=? ORDER BY sort, id", (pid,)))
                if not phs:
                    raise ApiError("這個專案還沒有設定階段")
                ids = [x["id"] for x in phs]
                cur = p["cur_phase_id"] if p["cur_phase_id"] in ids else ids[0]
                ci = ids.index(cur)
                to = int(d["to"]) if str(d.get("to") or "").isdigit() else (ids[ci + 1] if ci + 1 < len(ids) else None)
                if not to:
                    raise ApiError("已經是最後一個階段")
                if to not in ids:
                    raise ApiError("階段不正確")
                ti = ids.index(to)
                force, reason = bool(d.get("force")), txt(d.get("reason"))
                left = []
                if ti > ci:
                    # 目標階段之前（含目前階段）尚未完成的必要查核點
                    left = rows(c.execute("""SELECT k.name, ph.name AS phase FROM pm_checks k JOIN pm_phases ph ON ph.id=k.phase_id
                                             WHERE k.required=1 AND k.status NOT IN (?,?) AND ph.id IN (%s) ORDER BY ph.sort, k.sort""" % ",".join("?" * ti),
                                       [PM_ACT, PM_NA] + ids[:ti]))
                    if left and not force:
                        return self.send_json({"ok": False, "blocked": left}, 409)
                    if left and not reason:
                        raise ApiError("強制推進請填寫原因")
                if ti != ci + 1 and not editor:
                    raise ApiError("跳過或退回階段需要專案編輯權限", 403)
                c.execute("UPDATE pm_phases SET act_end=COALESCE(act_end, ?) WHERE project_id=? AND sort<? AND id IN (%s)" % ",".join("?" * len(ids)),
                          [today, pid, phs[ti]["sort"]] + ids)
                if ti < ci:
                    c.execute("UPDATE pm_phases SET act_end=NULL WHERE id IN (%s)" % ",".join("?" * len(ids[ti:])), ids[ti:])
                c.execute("UPDATE pm_phases SET act_start=COALESCE(act_start, ?), act_end=NULL WHERE id=?", (today, to))
                c.execute("UPDATE pm_projects SET cur_phase_id=?, updated_at=? WHERE id=?", (to, now(), pid))
                pm_recalc_due(c, to)
                left_txt = ""
                if ti > ci and force:
                    left_txt = "；強制推進（未完成必要查核點 %d 項）原因：%s" % (len(left), reason)
                audit(c, user, "推進專案階段" if ti > ci else "退回專案階段", pm_label(p), "「%s」→「%s」%s" % (
                    phs[ci]["name"], phs[ti]["name"], left_txt), rec=("pm_projects", pid),
                    changes=[{"label": "目前階段", "old": phs[ci]["name"], "new": phs[ti]["name"]}] +
                    ([{"label": "強制推進原因", "old": "", "new": "%s（未完成必要查核點 %d 項）" % (reason, len(left))}] if left_txt else []))
                return self.send_json({"ok": True})
            raise ApiError("not found", 404)

        # ---------- 查核點（狀態、負責人、日期、檢核項目）
        if res == "checks":
            need("pm_projects")
            if method == "GET" and not pid:
                # 看板：可查看專案中未完成的查核點
                out = []
                for k in c.execute("""SELECT k.*, ph.name AS phase, p.case_id, p.name AS project, p.status AS pstatus, p.domain, p.sub_domain,
                                      p.open_date, p.id AS pid, p.cur_phase_id FROM pm_checks k JOIN pm_projects p ON p.id=k.project_id
                                      LEFT JOIN pm_phases ph ON ph.id=k.phase_id WHERE k.status NOT IN (?,?)""", (PM_ACT, PM_NA)).fetchall():
                    if k["pstatus"] in PM_INACTIVE:
                        continue
                    pr = {"id": k["pid"], "domain": k["domain"], "sub_domain": k["sub_domain"], "open_date": k["open_date"]}
                    if not pm_can_see(c, user, scope, pr, mine):
                        continue
                    x = {kk: k[kk] for kk in ("id", "name", "phase", "phase_id", "case_id", "project", "pstatus", "pid", "owner", "role",
                                              "due_date", "status", "required")}
                    x["current"] = k["phase_id"] == k["cur_phase_id"]
                    x["mine"] = (k["owner"] or "") in mine
                    out.append(x)
                return self.send_json({"rows": out, "today": today})
            k = c.execute("SELECT * FROM pm_checks WHERE id=?", (pid,)).fetchone() if pid else None
            if not k:
                raise ApiError("找不到查核點", 404)
            p = get_project(k["project_id"])
            editor = pm_can_edit(c, user, scope, p)
            if not (editor or (k["owner"] or "") in mine or pm_is_lead(c, user, p, mine)):
                raise ApiError("只有查核點負責人、專案經理（PJM 主責）或有專案編輯權限者可以更新查核點", 403)
            if method == "PUT" and not sub:
                d = self.jbody()
                st = txt(d.get("status")) or k["status"]
                if st not in opt_list(c, "pm_check_status"):
                    raise ApiError("查核點狀態「%s」不在選單中" % st)
                o = {"status": st, "owner": txt(d.get("owner")), "due_date": pm_date(d.get("due_date"), "預計完成日"),
                     "done_date": pm_date(d.get("done_date"), "完成日期"), "note": txt(d.get("note"))}
                if st == PM_ACT and not o["done_date"]:
                    raise ApiError("標示為「%s」時請填寫完成日期" % PM_ACT)
                if st != PM_ACT:
                    o["done_date"] = None
                if st == PM_ACT and k["need_file"] and not c.execute("SELECT 1 FROM pm_files WHERE check_id=?", (pid,)).fetchone():
                    raise ApiError("這個查核點需要上傳附件，請先上傳再標示完成")
                items = pm_items(d.get("items")) if isinstance(d.get("items"), list) else json.loads(k["items"] or "[]")
                manual = 1 if (o["due_date"] or None) != (k["due_date"] or None) else k["due_manual"]
                c.execute("""UPDATE pm_checks SET status=?, owner=?, due_date=?, due_manual=?, done_date=?, note=?, items=?, updated_at=?, updated_by=?
                             WHERE id=?""", (o["status"], o["owner"], o["due_date"], manual, o["done_date"], o["note"],
                                             json.dumps(items, ensure_ascii=False), now(), user["email"], pid))
                before = dict(k)
                ch = chg_list_pm(PM_CHECK_EDIT, before, o, {"due_date": "預計完成日"})
                old_it, new_it = json.loads(k["items"] or "[]"), items
                if old_it != new_it:
                    ch.append({"label": "檢核項目", "old": "%d/%d" % (sum(1 for i in old_it if i["done"]), len(old_it)),
                               "new": "%d/%d" % (sum(1 for i in new_it if i["done"]), len(new_it))})
                if ch:
                    audit(c, user, "更新查核點", pm_label(p), "%s：%s" % (k["name"], "；".join("%s：%s → %s" % (x["label"], x["old"], x["new"]) for x in ch)),
                          rec=("pm_checks", pid, p["id"]), changes=[dict(x, label=k["name"] + "／" + x["label"]) for x in ch])
                return self.send_json({"ok": True})
            if method == "POST" and sub == "files":
                b = self.body()
                if not b:
                    raise ApiError("沒有收到檔案")
                if len(b) > PM_FILE_MAX:
                    raise ApiError("附件不可超過 20 MB")
                name = unquote(self.headers.get("X-Filename") or "附件")
                name = re.sub(r'[\\/:*?"<>|\r\n]+', "_", os.path.basename(name)).strip() or "附件"
                fid = c.execute("INSERT INTO pm_files(check_id, project_id, name, size, uploaded_by, uploaded_at) VALUES(?,?,?,?,?,?)",
                                (pid, p["id"], name[:150], len(b), user["email"], now())).lastrowid
                path = pm_file_save(c, fid, p["id"], name, b)
                c.execute("UPDATE pm_files SET path=? WHERE id=?", (path, fid))
                audit(c, user, "上傳附件", pm_label(p), "%s：%s（%d KB）" % (k["name"], name, max(1, len(b) // 1024)), rec=("pm_checks", pid, p["id"]))
                return self.send_json({"id": fid})
            raise ApiError("not found", 404)

        if res == "files" and pid:
            need("pm_projects")
            f = c.execute("SELECT * FROM pm_files WHERE id=?", (pid,)).fetchone()
            if not f:
                raise ApiError("找不到附件", 404)
            p = get_project(f["project_id"])
            if method == "GET":
                b = pm_file_read(c, f)
                self.send_response(200)
                self.send_header("Content-Type", mimetypes.guess_type(f["name"])[0] or "application/octet-stream")
                self.send_header("Content-Disposition", "attachment; filename*=UTF-8''%s" % quote(f["name"]))
                self.send_header("Content-Length", str(len(b)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(b)
                return
            if method == "DELETE":
                k = c.execute("SELECT * FROM pm_checks WHERE id=?", (f["check_id"],)).fetchone()
                if not (pm_can_edit(c, user, scope, p) or (k and (k["owner"] or "") in mine) or pm_is_lead(c, user, p, mine)):
                    raise ApiError("您沒有刪除這個附件的權限", 403)
                c.execute("DELETE FROM pm_files WHERE id=?", (pid,))
                pm_file_remove(f, c)
                audit(c, user, "刪除附件", pm_label(p), "%s：%s" % (k["name"] if k else "", f["name"]), rec=("pm_checks", f["check_id"], p["id"]))
                return self.send_json({"ok": True})
            raise ApiError("not found", 404)

        # ---------- 專案成員（可指定階段；未指定＝全期）
        if res == "members":
            need("pm_projects")
            d = self.jbody() if method in ("POST", "PUT") else {}
            m0 = c.execute("SELECT * FROM pm_members WHERE id=?", (pid,)).fetchone() if pid else None
            if pid and not m0:
                raise ApiError("找不到成員", 404)
            p = get_project(m0["project_id"] if m0 else (int(d["project_id"]) if str(d.get("project_id") or "").isdigit() else None))
            if not (pm_can_edit(c, user, scope, p) or pm_is_lead(c, user, p, mine)):
                raise ApiError("只有專案經理（PJM 主責）或有專案編輯權限者可以設定成員", 403)
            if method == "DELETE" and m0:
                c.execute("DELETE FROM pm_members WHERE id=?", (pid,))
                audit(c, user, "移除專案成員", pm_label(p), "%s（%s %s）" % (m0["staff"], m0["role"], m0["kind"]), rec=("pm_members", pid, p["id"]))
                return self.send_json({"ok": True})
            if method in ("POST", "PUT"):
                o = {"role": txt(d.get("role")), "staff": txt(d.get("staff")), "kind": txt(d.get("kind")) or "協同",
                     "phase_id": int(d["phase_id"]) if str(d.get("phase_id") or "").isdigit() else None, "note": txt(d.get("note")),
                     "pct": num(d.get("pct"))}
                if not o["role"] or o["role"] not in opt_list(c, "pm_role"):
                    raise ApiError("請選擇專案角色")
                if not o["staff"] or not c.execute("SELECT 1 FROM staff WHERE name_zh=?", (o["staff"],)).fetchone():
                    raise ApiError("請選擇人員（人員須在「人員管理」中）")
                if o["kind"] not in PM_KINDS:
                    raise ApiError("類型須為主責或協同")
                if o["pct"] is not None and not (0 <= o["pct"] <= 100):
                    raise ApiError("參與% 須介於 0～100")
                if o["phase_id"] and not c.execute("SELECT 1 FROM pm_phases WHERE id=? AND project_id=?", (o["phase_id"], p["id"])).fetchone():
                    raise ApiError("階段不正確")
                same = "project_id=? AND role=? AND COALESCE(phase_id,0)=? AND id<>?"
                args = [p["id"], o["role"], o["phase_id"] or 0, pid or -1]
                if o["kind"] == "主責" and c.execute("SELECT 1 FROM pm_members WHERE %s AND kind='主責'" % same, args).fetchone():
                    raise ApiError("同一階段（或全期）的「%s」已有主責，請先把原主責改為協同或移除" % o["role"])
                if c.execute("SELECT 1 FROM pm_members WHERE %s AND staff=?" % same, args + [o["staff"]]).fetchone():
                    raise ApiError("%s 已是此階段的「%s」" % (o["staff"], o["role"]))
                phn = c.execute("SELECT name FROM pm_phases WHERE id=?", (o["phase_id"],)).fetchone() if o["phase_id"] else None
                o["phase"] = phn["name"] if phn else "全期"
                if m0:
                    c.execute("UPDATE pm_members SET role=?, staff=?, kind=?, phase_id=?, note=?, pct=?, updated_at=? WHERE id=?",
                              (o["role"], o["staff"], o["kind"], o["phase_id"], o["note"], o["pct"], now(), pid))
                    b = dict(m0)
                    ph0 = c.execute("SELECT name FROM pm_phases WHERE id=?", (m0["phase_id"],)).fetchone() if m0["phase_id"] else None
                    b["phase"] = ph0["name"] if ph0 else "全期"
                    ch = chg_list_pm(["phase", "role", "staff", "kind", "pct", "note"], b, o)
                    audit(c, user, "修改專案成員", pm_label(p), "%s：%s" % (o["staff"], "；".join("%s：%s → %s" % (x["label"], x["old"], x["new"]) for x in ch)),
                          rec=("pm_members", pid, p["id"]), changes=ch)
                    return self.send_json({"ok": True})
                nid = c.execute("""INSERT INTO pm_members(project_id, phase_id, role, staff, kind, pct, note, created_at, updated_at)
                                   VALUES(?,?,?,?,?,?,?,?,?)""", (p["id"], o["phase_id"], o["role"], o["staff"], o["kind"], o["pct"], o["note"], now(), now())).lastrowid
                audit(c, user, "新增專案成員", pm_label(p), "%s：%s %s（%s）" % (o["staff"], o["role"], o["kind"], o["phase"]), rec=("pm_members", nid, p["id"]),
                      changes=[{"label": "成員", "old": "", "new": "%s｜%s｜%s｜%s" % (o["phase"], o["role"], o["kind"], o["staff"])}])
                return self.send_json({"id": nid})
            raise ApiError("not found", 404)

        # ---------- 人員投入分析
        if res == "load" and method == "GET":
            need("pm_load")
            out = []
            for m in c.execute("""SELECT m.*, p.status, p.domain, p.sub_domain, p.open_date, p.case_id, p.name AS project, p.cur_phase_id,
                                  ph.name AS phase FROM pm_members m JOIN pm_projects p ON p.id=m.project_id LEFT JOIN pm_phases ph ON ph.id=m.phase_id""").fetchall():
                pr = {"id": m["project_id"], "domain": m["domain"], "sub_domain": m["sub_domain"], "open_date": m["open_date"]}
                if not pm_can_see(c, user, scope, pr, mine):
                    continue
                out.append({"staff": m["staff"], "role": m["role"], "kind": m["kind"], "phase": m["phase"] or "全期", "status": m["status"],
                            "pid": m["project_id"], "case_id": m["case_id"], "project": m["project"], "pct": m["pct"],
                            "current": m["phase_id"] is None or m["phase_id"] == m["cur_phase_id"]})
            # v0.100：專案角度需要沒有成員的專案（未配置人力）
            projs = []
            for r in c.execute("""SELECT p.id, p.case_id, p.name, p.status, p.domain, p.sub_domain, p.open_date, p.customer,
                                  (SELECT name FROM pm_phases WHERE id=p.cur_phase_id) AS cur_phase FROM pm_projects p ORDER BY p.id""").fetchall():
                if pm_can_see(c, user, scope, {"id": r["id"], "domain": r["domain"], "sub_domain": r["sub_domain"], "open_date": r["open_date"]}, mine):
                    projs.append({"pid": r["id"], "case_id": r["case_id"], "project": r["name"], "status": r["status"], "customer": r["customer"],
                                  "domain": r["domain"], "cur_phase": r["cur_phase"] or ""})
            return self.send_json({"rows": out, "projects": projs, "inactive": list(PM_INACTIVE)})

        # ---------- 生命週期範本
        if res == "templates":
            need("pm_templates")
            if method == "GET" and not pid:
                out = rows(c.execute("""SELECT t.*, (SELECT COUNT(*) FROM pm_tpl_phases WHERE tpl_id=t.id) AS n_phases,
                                        (SELECT COUNT(*) FROM pm_tpl_checks k JOIN pm_tpl_phases ph ON ph.id=k.phase_id WHERE ph.tpl_id=t.id) AS n_checks,
                                        (SELECT COUNT(*) FROM pm_projects WHERE tpl_id=t.id) AS n_projects FROM pm_templates t ORDER BY sort, id"""))
                return self.send_json({"rows": out})
            if method == "GET" and pid:
                t, phases = pm_structure_from_tpl(c, pid)
                return self.send_json({"template": dict(t), "phases": phases})
            need("pm_templates", "edit")
            if method == "POST" and pid is None and len(parts) > 2 and parts[2] == "from-project":
                d = self.jbody()
                sp = get_project(int(d.get("project_id") or 0))
                _, phases = pm_structure_from_project(c, sp["id"])
                tid = self.pm_save_tpl(c, user, None, {"name": d.get("name"), "ptype": sp["ptype"], "note": "由專案 %s 建立" % pm_label(sp), "phases": phases})
                return self.send_json({"id": tid})
            if method == "POST" and not pid:
                return self.send_json({"id": self.pm_save_tpl(c, user, None, self.jbody())})
            if method == "PUT" and pid:
                return self.send_json({"id": self.pm_save_tpl(c, user, pid, self.jbody())})
            if method == "DELETE" and pid:
                t = c.execute("SELECT * FROM pm_templates WHERE id=?", (pid,)).fetchone()
                if not t:
                    raise ApiError("找不到範本", 404)
                n = c.execute("SELECT COUNT(*) FROM pm_projects WHERE tpl_id=?", (pid,)).fetchone()[0]
                c.execute("UPDATE pm_projects SET tpl_id=NULL WHERE tpl_id=?", (pid,))
                c.execute("DELETE FROM pm_tpl_checks WHERE phase_id IN (SELECT id FROM pm_tpl_phases WHERE tpl_id=?)", (pid,))
                c.execute("DELETE FROM pm_tpl_phases WHERE tpl_id=?", (pid,))
                c.execute("DELETE FROM pm_templates WHERE id=?", (pid,))
                audit(c, user, "刪除生命週期範本", t["name"], "已套用的 %d 個專案保留原有階段與查核點" % n)
                return self.send_json({"ok": True})
            raise ApiError("not found", 404)
        raise ApiError("not found", 404)

    def pm_save_tpl(self, c, user, tid, d):
        name = txt(d.get("name"))
        if not name or len(name) > 60:
            raise ApiError("範本名稱必填，且不超過 60 字")
        if c.execute("SELECT 1 FROM pm_templates WHERE name=? AND id<>?", (name, tid or -1)).fetchone():
            raise ApiError("已有同名的範本")
        phases = d.get("phases") or []
        if not phases:
            raise ApiError("請至少建立一個階段")
        roles = opt_list(c, "pm_role")
        for ph in phases:
            if not txt(ph.get("name")):
                raise ApiError("階段名稱必填")
            for k in ph.get("checks") or []:
                if not txt(k.get("name")):
                    raise ApiError("階段「%s」有查核點沒有名稱" % ph["name"])
                if txt(k.get("role")) and txt(k.get("role")) not in roles:
                    raise ApiError("負責角色「%s」不在專案角色選單中" % k["role"])
        names = [txt(ph["name"]) for ph in phases]
        if len(set(names)) != len(names):
            raise ApiError("階段名稱不可重複")
        is_upd = bool(tid)
        if tid:
            t0 = c.execute("SELECT * FROM pm_templates WHERE id=?", (tid,)).fetchone()
            if not t0:
                raise ApiError("找不到範本", 404)
            c.execute("UPDATE pm_templates SET name=?, ptype=?, src=?, note=?, updated_at=?, updated_by=? WHERE id=?",
                      (name, txt(d.get("ptype")), txt(d.get("src")), txt(d.get("note")), now(), user["email"], tid))
            c.execute("DELETE FROM pm_tpl_checks WHERE phase_id IN (SELECT id FROM pm_tpl_phases WHERE tpl_id=?)", (tid,))
            c.execute("DELETE FROM pm_tpl_phases WHERE tpl_id=?", (tid,))
        else:
            srt = (c.execute("SELECT MAX(sort) FROM pm_templates").fetchone()[0] or 0) + 1
            tid = c.execute("INSERT INTO pm_templates(name, ptype, src, note, sort, created_at, updated_at, updated_by) VALUES(?,?,?,?,?,?,?,?)",
                            (name, txt(d.get("ptype")), txt(d.get("src")), txt(d.get("note")), srt, now(), now(), user["email"])).lastrowid
        n_ck = 0
        for i, ph in enumerate(phases):
            days = int(num(ph.get("days"))) if num(ph.get("days")) else None
            phid = c.execute("INSERT INTO pm_tpl_phases(tpl_id, name, days, sort) VALUES(?,?,?,?)", (tid, txt(ph["name"]), days, i)).lastrowid
            for j, k in enumerate(ph.get("checks") or []):
                dd = num(k.get("due_days"))
                c.execute("""INSERT INTO pm_tpl_checks(phase_id, name, descr, required, items, role, due_days, need_file, sort)
                             VALUES(?,?,?,?,?,?,?,?,?)""", (phid, txt(k["name"]), txt(k.get("descr")), 1 if k.get("required") else 0,
                                                            json.dumps(pm_items(k.get("items")), ensure_ascii=False), txt(k.get("role")),
                                                            int(dd) if dd is not None else None, 1 if k.get("need_file") else 0, j))
                n_ck += 1
        audit(c, user, "修改生命週期範本" if is_upd else "新增生命週期範本", name, "階段 %d 個、查核點 %d 項：%s" % (
            len(phases), n_ck, " → ".join(names)))
        return tid

    def pm_save_structure(self, c, user, p, phases):
        """專案自己的階段與查核點：保留既有編號（狀態、附件不變），新增、刪除、改名、排序"""
        pid = p["id"]
        if not phases:
            raise ApiError("請至少保留一個階段")
        roles = opt_list(c, "pm_role")
        names = [txt(ph.get("name")) for ph in phases]
        if not all(names) or len(set(names)) != len(names):
            raise ApiError("階段名稱必填且不可重複")
        old_ph = {r["id"] for r in c.execute("SELECT id FROM pm_phases WHERE project_id=?", (pid,))}
        old_ck = {r["id"]: r for r in c.execute("SELECT * FROM pm_checks WHERE project_id=?", (pid,)).fetchall()}
        keep_ph, keep_ck, n_new = set(), set(), 0
        for i, ph in enumerate(phases):
            ps, pe = pm_date(ph.get("plan_start"), "預計開始"), pm_date(ph.get("plan_end"), "預計結束")
            if ps and pe and pe < ps:
                raise ApiError("階段「%s」的預計結束早於預計開始" % names[i])
            phid = ph.get("id") if ph.get("id") in old_ph else None
            if phid:
                c.execute("UPDATE pm_phases SET name=?, sort=?, plan_start=?, plan_end=? WHERE id=?", (names[i], i, ps, pe, phid))
            else:
                phid = c.execute("INSERT INTO pm_phases(project_id, name, sort, plan_start, plan_end) VALUES(?,?,?,?,?)", (pid, names[i], i, ps, pe)).lastrowid
            keep_ph.add(phid)
            for j, k in enumerate(ph.get("checks") or []):
                nm = txt(k.get("name"))
                if not nm:
                    raise ApiError("階段「%s」有查核點沒有名稱" % names[i])
                if txt(k.get("role")) and txt(k.get("role")) not in roles:
                    raise ApiError("負責角色「%s」不在專案角色選單中" % k["role"])
                dd = num(k.get("due_days"))
                vals = (phid, nm, txt(k.get("descr")), 1 if k.get("required") else 0, txt(k.get("role")), int(dd) if dd is not None else None,
                        1 if k.get("need_file") else 0, j)
                if k.get("id") in old_ck:
                    ok = old_ck[k["id"]]
                    items = pm_items(k.get("items")) if isinstance(k.get("items"), list) else json.loads(ok["items"] or "[]")
                    c.execute("UPDATE pm_checks SET phase_id=?, name=?, descr=?, required=?, role=?, due_days=?, need_file=?, sort=?, items=? WHERE id=?",
                              vals + (json.dumps(items, ensure_ascii=False), k["id"]))
                    keep_ck.add(k["id"])
                else:
                    c.execute("""INSERT INTO pm_checks(phase_id, name, descr, required, role, due_days, need_file, sort, items, project_id, status)
                                 VALUES(?,?,?,?,?,?,?,?,?,?,?)""", vals + (json.dumps(pm_items(k.get("items")), ensure_ascii=False), pid, PM_TODO))
                    n_new += 1
        gone_ck = [i for i in old_ck if i not in keep_ck]
        for f in c.execute("SELECT * FROM pm_files WHERE check_id IN (%s)" % ",".join("?" * len(gone_ck)), gone_ck).fetchall() if gone_ck else []:
            pm_file_remove(f, c)
        if gone_ck:
            c.execute("DELETE FROM pm_files WHERE check_id IN (%s)" % ",".join("?" * len(gone_ck)), gone_ck)
            c.execute("DELETE FROM pm_checks WHERE id IN (%s)" % ",".join("?" * len(gone_ck)), gone_ck)
        gone_ph = [i for i in old_ph if i not in keep_ph]
        if gone_ph:
            c.execute("UPDATE pm_members SET phase_id=NULL WHERE phase_id IN (%s)" % ",".join("?" * len(gone_ph)), gone_ph)
            c.execute("DELETE FROM pm_phases WHERE id IN (%s)" % ",".join("?" * len(gone_ph)), gone_ph)
        cur = p["cur_phase_id"] if p["cur_phase_id"] in keep_ph else None
        if not cur:
            cur = c.execute("SELECT id FROM pm_phases WHERE project_id=? ORDER BY sort LIMIT 1", (pid,)).fetchone()["id"]
            c.execute("UPDATE pm_phases SET act_start=COALESCE(act_start, ?) WHERE id=?", (p["open_date"] or datetime.date.today().isoformat(), cur))
        c.execute("UPDATE pm_projects SET cur_phase_id=?, updated_at=? WHERE id=?", (cur, now(), pid))
        for phid in keep_ph:
            pm_recalc_due(c, phid)
        audit(c, user, "修改專案階段與查核點", pm_label(p), "階段 %d 個（%s）；新增查核點 %d 項、刪除 %d 項、刪除階段 %d 個" % (
            len(phases), " → ".join(names), n_new, len(gone_ck), len(gone_ph)), rec=("pm_projects", pid))
        return {"ok": True}

    def trash_restore(self, c, user, t):
        """自回收桶還原：以原本的編號寫回，並檢查重複、所屬資料是否存在"""
        data = json.loads(t["data"])
        row, kind = data["row"], t["kind"]
        if kind == "orders":
            if data.get("payments"):
                self.need(user, "payments", "delete")
            if c.execute("SELECT 1 FROM orders WHERE id=?", (row["id"],)).fetchone():
                raise ApiError("這筆訂單已存在，不需還原")
            if same_order(c, row):
                raise ApiError("已有一筆專案編號、客戶、專案名稱、立案日期、金額完全相同的訂單，無法還原（請先確認是否重複）")
            row_insert(c, "orders", row)
            for pm in data.get("payments") or []:
                row_insert(c, "payments", pm)
            sync_collected(c, row["id"])
            n_opp = 0
            for oid in data.get("opps") or []:
                n_opp += c.execute("""UPDATE opportunities SET converted_order_id=?, conv_status=? WHERE id=? AND converted_order_id IS NULL""",
                                   (row["id"], CONV_DONE, oid)).rowcount
            detail = "連同收款 %d 筆%s" % (len(data.get("payments") or []), "；恢復案源轉訂單標示 %d 筆" % n_opp if n_opp else "")
            audit(c, user, "還原訂單", row.get("project_no") or "", detail + "；自回收桶還原", rec=("orders", row["id"]))
        elif kind == "payments":
            if not c.execute("SELECT 1 FROM orders WHERE id=?", (row["order_id"],)).fetchone():
                raise ApiError("所屬訂單已不存在（可能也在回收桶），請先還原所屬訂單")
            row_insert(c, "payments", row)
            sync_collected(c, row["order_id"])
            audit(c, user, "還原收款", t["label"] or "", "自回收桶還原", rec=("payments", row["id"], row["order_id"]))
        elif kind == "opportunities":
            if row.get("converted_order_id") and not c.execute("SELECT 1 FROM orders WHERE id=?", (row["converted_order_id"],)).fetchone():
                row["converted_order_id"], row["conv_status"] = None, None
            row_insert(c, "opportunities", row)
            for lg in data.get("logs") or []:
                row_insert(c, "opp_logs", lg)
            audit(c, user, "還原機會案源", row.get("customer") or "", "連同進度紀錄 %d 筆；自回收桶還原" % len(data.get("logs") or []),
                  rec=("opportunities", row["id"]))
        elif kind == "pm_contracts":
            if row.get("review_no") and c.execute("SELECT 1 FROM pm_contracts WHERE review_no=?", (row["review_no"],)).fetchone():
                raise ApiError("已有合約編號「%s」的合約，無法還原（請先改掉其中一個的合約編號）" % row["review_no"])
            if row.get("project_id") and not c.execute("SELECT 1 FROM pm_projects WHERE id=?", (row["project_id"],)).fetchone():
                row["project_id"] = None
            row_insert(c, "pm_contracts", row)
            for t2, tb in (("logs", "pm_ct_logs"), ("files", "pm_ct_files")):
                for x in data.get(t2) or []:
                    row_insert(c, tb, x)
            audit(c, user, "還原合約", ct_label(row), "連同進度紀錄 %d 筆、檔案 %d 個；自回收桶還原" % (len(data.get("logs") or []), len(data.get("files") or [])),
                  rec=("pm_contracts", row["id"]))
        elif kind == "pm_projects":
            if c.execute("SELECT 1 FROM pm_projects WHERE case_id=?", (row["case_id"],)).fetchone():
                raise ApiError("已有案件ID「%s」的專案，無法還原（請先改掉其中一個的案件ID）" % row["case_id"])
            row_insert(c, "pm_projects", row)
            for t2 in ("phases", "checks", "members", "files", "parties", "gnodes", "gedges", "ms_vals", "tdocs", "tdoc_files", "tdoc_folders", "tender_items"):
                for x in data.get(t2) or []:
                    row_insert(c, "pm_" + t2, x)
            if c.execute("SELECT 1 FROM pm_gnodes WHERE project_id=? AND scope IS NULL", (row["id"],)).fetchone():
                pm_graph_migrate(c, row["id"])                 # v0.87 之前刪除的專案：還原時一併拆分關係圖
            c.execute("UPDATE pm_gedges SET scope='' WHERE project_id=? AND scope IS NULL", (row["id"],))
            audit(c, user, "還原專案", pm_label(row), "自回收桶還原", rec=("pm_projects", row["id"]))
        else:
            if not c.execute("SELECT 1 FROM opportunities WHERE id=?", (row["opp_id"],)).fetchone():
                raise ApiError("所屬案源已不存在（可能也在回收桶），請先還原所屬案源")
            row_insert(c, "opp_logs", row)
            audit(c, user, "還原進度紀錄", t["label"] or "", "自回收桶還原", rec=("opp_logs", row["id"], row["opp_id"]))
        c.execute("DELETE FROM trash WHERE id=?", (t["id"],))
        return {"ok": True, "kind": kind, "id": row["id"]}

    @staticmethod
    def role_list(c):
        out = []
        for r in c.execute("""SELECT r.*, (SELECT COUNT(*) FROM users u WHERE u.role_id=r.id) AS n_users
                              FROM roles r ORDER BY CASE WHEN sys='admin' THEN 0 ELSE 1 END, sort, id""").fetchall():
            out.append({"id": r["id"], "name": r["name"], "sys": r["sys"], "note": r["note"], "n_users": r["n_users"],
                        "perms": role_perms(r), "updated_at": r["updated_at"]})
        return out

    def need_admin(self, user, method, parts):
        """管理後台：依角色的管理頁權限（GET＝檢視，其他＝編輯）"""
        if not user:
            raise ApiError("請先登入", 401)
        res = parts[1] if len(parts) > 1 else ""
        if res in ("audit", "backups", "feedback"):      # 原始稽核資料（除錯用）、資料備份、使用反饋總覽：僅限系統管理者
            if user["role"] != "admin":
                raise ApiError("僅限系統管理者", 403)
            return
        page = ADMIN_RES.get(res)
        if not page:
            raise ApiError("not found", 404)
        perms = user_perms(user)
        if res == "roles" and method == "GET" and (perms["adm_users"]["view"] or perms["adm_roles"]["view"]):
            return                                       # 帳號管理需要角色清單
        self.need(user, page, "view" if method == "GET" else "edit")

    # ---------- API
    def api(self, method, parts, q):
        REQ.sid, REQ.ip = None, client_ip(self)
        try:
            return self._api(method, parts, q)
        except ApiError as e:
            if e.code == 403 and getattr(REQ, "user", None):      # 記錄越權嘗試
                with tx() as c:
                    audit(c, REQ.user, "權限不足", "%s /%s" % (method, "/".join(parts)), str(e))
            raise

    def tasks(self, method, name):
        """外部排程（cron-job.org）：標頭 X-Cron-Secret 須等於環境變數 CRON_SECRET；備份完成後才回應，清除在背景執行。
        ping 不連資料庫（只保持網站喚醒，讓雲端資料庫可以閒置暫停）"""
        if not CRON_SECRET:
            raise ApiError("not found", 404)
        if not hmac.compare_digest(self.headers.get("X-Cron-Secret") or "", CRON_SECRET):
            raise ApiError("排程密鑰不正確", 403)
        if method not in ("GET", "POST"):
            raise ApiError("not found", 404)
        if name == "ping":
            return self.send_json({"ok": True, "version": APP_VERSION, "time": now()})

        def bg(fn, label):
            def run():
                try:
                    fn()
                except Exception as e:
                    print("[排程失敗] %s：%s" % (label, e))
            threading.Thread(target=run, daemon=True).start()
        if name == "backup":
            # 等備份完成才回應：失敗時排程紀錄會顯示 500（不含附件，數秒內完成）
            try:
                bid = backup_run("每日備份")
            except Exception as e:
                print("[排程失敗] 每日備份：%r" % e)
                return self.send_json({"ok": False, "error": "備份失敗，原因見管理後台「資料備份」"}, 500)
            return self.send_json({"ok": True, "id": bid})
        if name == "purge":
            def purge():
                with tx() as c:
                    trash_purge(c)
            bg(purge, "每日清除")
            return self.send_json({"ok": True, "started": "purge"})
        raise ApiError("not found", 404)

    def ai_feedback(self, method, no, q):
        """AI 處理反饋（標頭 X-Feedback-Key）；不使用登入狀態"""
        key = (self.headers.get("X-Feedback-Key") or "").encode("utf-8")
        if not FEEDBACK_KEY or not hmac.compare_digest(key, FEEDBACK_KEY.encode("utf-8")):
            raise ApiError("金鑰不正確，或伺服器尚未設定 FEEDBACK_KEY", 403)
        if int(self.headers.get("Content-Length") or 0) > 65536:
            raise ApiError("資料過大")
        d = self.jbody()
        if not isinstance(d, dict):
            raise ApiError("資料格式錯誤")
        REQ.sid, REQ.ip = None, client_ip(self)
        with tx() as c:
            r = fb_ai(c, method, no, q, d)
        self.send_json(r)

    def api_feedback(self, c, user, method, rid, sub):
        """使用反饋：反饋人、角色、時間、單號一律由伺服器決定，不接受前端傳入"""
        adm = user["role"] == "admin"
        if method == "GET" and not rid:
            p = fb_page(user, self.query.get("page"))
            sql, args = "SELECT id, no, at, user_id, name, status, pos, content, reply FROM feedback WHERE page=?", [p]
            if dom_scope(user)["view"] != "*":             # 只能看部分應用領域的帳號：反饋可能含其他領域的客戶、專案名稱，只給看自己送的
                sql, args = sql + " AND user_id=?", args + [user["id"]]
            out = rows(c.execute(sql + " ORDER BY id DESC", args))
            for r in out:
                r["mine"] = r.pop("user_id") == user["id"]
                r["can_withdraw"] = (r["mine"] or adm) and r["status"] in FB_OPEN
                r["can_edit"] = r["mine"] and r["status"] in FB_OPEN
            return self.send_json({"page": p, "rows": out[:FB_SHOW], "total": len(out), "open": sum(r["status"] in FB_OPEN for r in out)})
        if method == "POST" and not rid:
            d = self.jbody()
            if not isinstance(d, dict):
                raise ApiError("資料格式錯誤")
            p, content = fb_page(user, d.get("page")), fb_text(d.get("content"), "反饋內容", FB_LIMIT, True)

            def cut(k, n):
                return str(d.get(k) or "").replace("\x00", "").strip()[:n] or None

            def size(k):
                return max(0, min(99999, d[k])) if type(d.get(k)) is int else 0
            o = {"no": fb_next_no(c), "at": now(), "user_id": user["id"], "name": user["name"] or user["email"], "email": user["email"],
                 "role": user["role_name"] or "", "status": FB_STATUS[0], "page": p, "url": cut("url", 1000), "title": cut("title", 200),
                 "version": cut("version", 20) or APP_VERSION, "screen": "%d×%d" % (size("w"), size("h")), "theme": "暗色" if d.get("dark") is True else "亮色",
                 "pos": cut("pos", 500) or "整頁", "selector": cut("selector", 1000), "content": content}
            i = c.execute("INSERT INTO feedback(%s) VALUES(%s)" % (",".join(o), ",".join("?" * len(o))), list(o.values())).lastrowid
            audit(c, user, "送出反饋", o["no"], FB_PAGES[p], rec=("feedback", i))
            return self.send_json({"no": o["no"]})
        if method == "PUT" and rid and sub == "content":
            d = self.jbody()
            if not isinstance(d, dict):
                raise ApiError("資料格式錯誤")
            return self.send_json(fb_edit(c, user, rid, d.get("content")))
        if method == "POST" and rid and sub == "withdraw":
            r = fb_get(c, "id", rid)
            if r["user_id"] != user["id"] and not adm:
                raise ApiError("只有本人或系統管理者可以撤回", 403)
            if r["status"] not in FB_OPEN:
                raise ApiError("這筆反饋的狀態是「%s」，不能撤回" % r["status"], 409)
            fb_update(c, user, r, {"status": "已撤回"}, user["name"] or user["email"], True)
            return self.send_json({"ok": True})
        raise ApiError("not found", 404)

    def backup_full(self, c, user):
        """完整備份（含附件）：寫到暫存檔，交易提交後由 _api 分段送出；不存入資料庫"""
        tmp = tempfile.TemporaryFile()
        try:
            counts, n_files, n_bytes = backup_write(c, tmp, blobs=True)
            size = tmp.tell()
            tmp.seek(0)
            audit(c, user, "下載備份", "完整備份（含附件）", "%s；附件 %d 個；%d KB" % (backup_summary(counts), n_files, max(1, size // 1024)))
            self.send_response(200)
            self.send_header("Content-Type", "application/gzip")
            self.send_header("Content-Disposition", "attachment; filename*=UTF-8''%s" % quote("業績管理系統完整備份_%s.json.gz" % re.sub(r"[^0-9]", "", now())[:12]))
            self.send_header("Content-Length", str(size))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
        except BaseException:
            tmp.close()
            raise
        self.send_after = tmp

    def _api(self, method, parts, q):
        """回應先寫入暫存，交易提交（commit）後才送出：避免瀏覽器收到回應立即送出的下一個請求讀到尚未提交的資料"""
        REQ.user = None
        self.send_after = None
        real, buf, done = self.wfile, io.BytesIO(), False
        self.wfile = buf
        try:
            with tx() as c:
                r = self._api_tx(c, method, parts, q)
            done = True
        finally:
            self.wfile = real
            fh, self.send_after = self.send_after, None
            try:
                if done:
                    real.write(buf.getvalue())
                    if fh:
                        shutil.copyfileobj(fh, real, 1024 * 1024)
            finally:
                if fh:
                    fh.close()
        return r

    def _api_tx(self, c, method, parts, q):
        if True:
            user = self.current_user(c)
            REQ.user = user
            res = parts[0]
            if res == "auth":
                return self.api_auth(c, user, method, parts[1] if len(parts) > 1 else "")
            if res == "admin":
                self.need_admin(user, method, parts)
                if user.get("must_change_pw"):
                    raise ApiError("請先變更初始密碼", 428)
                imp = self.headers.get("X-Impact")
                if imp and method in ("POST", "PUT", "DELETE"):
                    return self.admin_impact(c, user, method, parts[1:], imp)
                return self.api_admin(c, user, method, parts[1:])
            if not user:
                raise ApiError("請先登入", 401)
            rid = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else None
            sub = parts[2] if len(parts) > 2 else None
            if user.get("must_change_pw"):
                raise ApiError("請先變更初始密碼", 428)
            if res == "pm":
                return self.api_pm(c, user, method, parts)
            if res == "feedback":
                return self.api_feedback(c, user, method, rid, sub)
            return self.api_data(c, user, method, res, rid, sub, parts)

    def admin_impact(self, c, user, method, parts, imp):
        """執行管理後台異動並比對對既有資料的影響：preview＝只回傳影響清單並還原；否則依指定逐筆保留原值後寫入"""
        before, cap = impact_snap(c), {}
        self.send_json = lambda obj, code=200, cookie=None: cap.update(obj=obj, code=code, cookie=cookie)
        try:
            self.api_admin(c, user, method, parts)
        finally:
            del self.send_json
        after = impact_snap(c)
        rows, tg = impact_diff(before, after)
        if imp == "preview":
            c.rollback()
            return self.send_json({"_impact": {"rows": rows, "targets": tg}})
        try:
            keep = json.loads(imp)
        except ValueError:
            keep = {}
        kept = []
        for t in IMPACT_TABLES:
            for rid in (keep.get(t) or []) if isinstance(keep, dict) else []:
                b, a = before[t].get(rid), after[t].get(rid)
                if not b or not a:
                    continue
                cols = [k for k in a if k != "updated_at" and (a[k] or None) != (b.get(k) or None)]
                if cols:
                    c.execute("UPDATE %s SET %s WHERE id=?" % (t, ",".join(k + "=?" for k in cols)), [b[k] for k in cols] + [rid])
                    kept.append("%s %s" % (IMPACT_TABLES[t], impact_label(t, b)))
        if rows:
            audit(c, user, "管理後台異動影響", "/".join(str(x) for x in parts),
                  "影響 %d 筆既有資料：套用 %d 筆、保留原值 %d 筆%s" % (len(rows), len(rows) - len(kept), len(kept),
                                                             ("；保留：" + "、".join(kept[:20]) + ("…" if len(kept) > 20 else "")) if kept else ""))
        obj = cap.get("obj")
        if isinstance(obj, dict):
            obj = dict(obj, _kept=len(kept), _affected=len(rows))
            if isinstance(obj.get("updated"), int):           # 回報筆數扣除保留原值的資料
                obj["updated"] = max(0, obj["updated"] - len(kept))
        return self.send_json(obj if obj is not None else {"ok": True}, cap.get("code", 200), cap.get("cookie"))

    # ----- 帳號：申請、驗證、登入
    def api_auth(self, c, user, method, act):
        n_users = c.execute("SELECT COUNT(*) FROM users").fetchone()[0]
        if method == "GET" and act == "state":
            return self.send_json({"setup_needed": n_users == 0 and not CLOUD, "user": public_user(user) if user else None,
                                   "version": APP_VERSION, "stage": APP_STAGE,
                                   "smtp": bool(smtp_conf(c).get("host")), "idle_minutes": idle_minutes(c),
                                   "domains": get_setting(c, "allowed_domains", [])})
        if method != "POST":
            raise ApiError("not found", 404)
        d = self.jbody()

        if act == "setup":                                     # 第一次使用：建立管理者
            if n_users:
                raise ApiError("系統已完成初始設定", 403)
            if CLOUD:
                raise ApiError("雲端環境不開放網頁初始設定，請在主機環境變數設定 INITIAL_ADMIN_EMAIL、INITIAL_ADMIN_PASSWORD 後重新啟動", 403)
            email = norm_email(d.get("email"))
            check_pw_rule(d.get("password"))
            c.execute("""INSERT INTO users(email,name,dept,pw_hash,role,status,perms,created_at,verified_at,approved_at,approved_by,role_id)
                         VALUES(?,?,?,?, 'admin','active','{}',?,?,?, '初始設定',?)""",
                      (email, txt(d.get("name")) or email, txt(d.get("dept")), hash_pw(d["password"]), now(), now(), now(), admin_role_id(c)))
            role_sync(c)
            audit(c, {"email": email}, "初始設定", email, "建立系統管理者")
            return self.send_json({"ok": True})

        if act == "register":
            email = norm_email(d.get("email"))
            domains = get_setting(c, "allowed_domains", [])
            if domains and email.split("@")[1] not in domains:
                raise ApiError("僅接受以下網域的 Email 申請：" + "、".join(domains))
            if not txt(d.get("name")):
                raise ApiError("請填寫姓名")
            check_pw_rule(d.get("password"))
            old = c.execute("SELECT * FROM users WHERE email=?", (email,)).fetchone()
            if old and old["status"] != "unverified":
                raise ApiError("此 Email 已申請過帳號；如忘記密碼請使用「忘記密碼」")
            if old:
                c.execute("UPDATE users SET name=?, dept=?, pw_hash=? WHERE id=?",
                          (txt(d.get("name")), txt(d.get("dept")), hash_pw(d["password"]), old["id"]))
            else:
                c.execute("INSERT INTO users(email,name,dept,pw_hash,created_at) VALUES(?,?,?,?,?)",
                          (email, txt(d.get("name")), txt(d.get("dept")), hash_pw(d["password"]), now()))
            audit(c, {"email": email}, "申請帳號", email)
            sent, msg = issue_code(c, email, "verify")
            return self.send_json({"ok": True, "sent": sent, "message": msg})

        if act == "resend":
            email = norm_email(d.get("email"))
            purpose = "reset" if d.get("purpose") == "reset" else "verify"
            u = c.execute("SELECT * FROM users WHERE email=?", (email,)).fetchone()
            if not u or (purpose == "verify" and u["status"] != "unverified"):
                raise ApiError("找不到待驗證的申請")
            sent, msg = issue_code(c, email, purpose)
            return self.send_json({"ok": True, "sent": sent, "message": msg})

        if act == "verify":
            email = norm_email(d.get("email"))
            u = c.execute("SELECT * FROM users WHERE email=?", (email,)).fetchone()
            if not u or u["status"] != "unverified":
                raise ApiError("找不到待驗證的申請")
            check_code(c, email, "verify", d.get("code"))
            c.execute("UPDATE users SET status='pending', verified_at=? WHERE id=?", (now(), u["id"]))
            audit(c, {"email": email}, "完成 Email 驗證", email)
            admins = approver_emails(c)
            notify_bg(smtp_conf(c), admins, "【業績管理系統】新帳號待授權：%s" % email,
                      "%s（%s %s）已完成 Email 驗證，請登入管理後台設定權限並授權。" % (email, u["name"] or "", u["dept"] or ""))
            return self.send_json({"ok": True})

        if act == "login":
            email = (d.get("email") or "").strip().lower()
            u = c.execute("SELECT * FROM users WHERE email=?", (email,)).fetchone()
            if u and u["locked_until"] and u["locked_until"] > now():
                raise ApiError("登入失敗次數過多，請 %d 分鐘後再試" % LOCK_MINUTES, 429)
            if not u or not check_pw(d.get("password") or "", u["pw_hash"]):
                if u:
                    f = (u["failed"] or 0) + 1
                    c.execute("UPDATE users SET failed=?, locked_until=? WHERE id=?",
                              (f % MAX_FAIL, later(minutes=LOCK_MINUTES) if f >= MAX_FAIL else None, u["id"]))
                    audit(c, {"email": email}, "登入失敗", email, "鎖定 %d 分鐘" % LOCK_MINUTES if f >= MAX_FAIL else "第 %d 次" % f)
                raise ApiError("Email 或密碼錯誤", 401, commit=True)
            msg = {"unverified": "此帳號尚未完成 Email 驗證", "pending": "帳號已驗證，正在等待管理者授權",
                   "disabled": "此帳號已停用，請洽系統管理者", "rejected": "此帳號申請未通過，請洽系統管理者"}.get(u["status"])
            if msg:
                return self.send_json({"error": msg, "status": u["status"]}, 403)
            if is_expired(u):
                audit(c, u, "登入失敗", email, "帳號已於 %s 到期" % u["expires_at"])
                return self.send_json({"error": "此帳號已於 %s 到期，請洽系統管理者" % u["expires_at"], "status": "expired"}, 403)
            tok = secrets.token_urlsafe(32)
            ua = self.headers.get("User-Agent", "")
            lid = c.execute("INSERT INTO session_log(user_id,email,login_at,last_seen,ip,ua) VALUES(?,?,?,?,?,?)",
                            (u["id"], u["email"], now(), now(), REQ.ip, ua_short(ua))).lastrowid
            c.execute("INSERT INTO sessions(token,user_id,expires,log_id,last_act) VALUES(?,?,?,?,?)", (tok, u["id"], later(hours=SESSION_HOURS), lid, now()))
            REQ.sid = lid
            c.execute("UPDATE users SET failed=0, locked_until=NULL, last_login=?, reset_requested_at=NULL WHERE id=?", (now(), u["id"]))
            audit(c, u, "登入")
            return self.send_json({"user": public_user(dict(u, role_name=role_name(c, u)))}, cookie=self.cookie(tok, SESSION_HOURS * 3600))

        if act == "logout":
            ck = SimpleCookie(self.headers.get("Cookie") or "")
            idle_out = bool(d.get("idle"))                     # 前端閒置提醒逾時自動登出（v0.84）
            if "sid" in ck:
                if user:
                    audit(c, user, "閒置自動登出" if idle_out else "登出")
                end_sessions(c, "閒置登出" if idle_out else "登出", token=ck["sid"].value)
            return self.send_json({"ok": True}, cookie=self.cookie("", 0))

        if act == "forgot":
            # 不論帳號是否存在，回覆內容都相同，避免被用來查詢哪些 Email 有帳號
            email = norm_email(d.get("email"))
            if not email or "@" not in email:
                raise ApiError("請輸入正確的 Email")
            u = c.execute("SELECT * FROM users WHERE email=? AND status='active'", (email,)).fetchone()
            sent = False
            if smtp_conf(c).get("host"):
                sent = True                                                # 無此帳號時不寄信，但回覆相同
                if u:
                    try:
                        sent = issue_code(c, email, "reset")[0]
                    except ApiError:                                       # 1 分鐘內重複申請：沿用剛寄出的驗證碼
                        sent = True
                if sent:
                    return self.send_json({"ok": True, "sent": True, "message":
                                           "若 %s 為啟用中的帳號，重設密碼驗證碼已寄出，請至信箱收信（%d 分鐘內有效）" % (email, CODE_MINUTES)})
            # 未設定寄信伺服器或寄信失敗：改為送出「密碼重設申請」，由系統管理者設定臨時密碼
            # （同時產生驗證碼顯示在伺服器視窗，管理者也可直接把驗證碼告知本人）
            if u:
                if not smtp_conf(c).get("host"):
                    try:
                        issue_code(c, email, "reset")
                    except ApiError:
                        pass
                last = u["reset_requested_at"]
                if not last or last < (datetime.datetime.now() - datetime.timedelta(seconds=60)).strftime("%Y-%m-%d %H:%M:%S"):
                    c.execute("UPDATE users SET reset_requested_at=? WHERE id=?", (now(), u["id"]))
                    audit(c, {"email": email}, "申請重設密碼", email, "等候系統管理者設定臨時密碼")
                    admins = approver_emails(c)
                    notify_bg(smtp_conf(c), admins, "【業績管理系統】密碼重設申請",
                              "您好：\n\n%s 申請重設密碼，請至「管理後台 → 帳號管理」為其設定臨時密碼。" % email)
            return self.send_json({"ok": True, "sent": False, "requested": True, "message":
                                   "已送出密碼重設申請。系統管理者處理後會提供您臨時密碼，以臨時密碼登入後須先設定新密碼。"
                                   "（若 %s 不是啟用中的帳號，申請不會成立）" % email})

        if act == "reset":
            email = norm_email(d.get("email"))
            check_pw_rule(d.get("password"))
            check_code(c, email, "reset", d.get("code"))
            c.execute("""UPDATE users SET pw_hash=?, failed=0, locked_until=NULL, must_change_pw=0, reset_requested_at=NULL
                         WHERE email=?""", (hash_pw(d["password"]), email))
            r = c.execute("SELECT id FROM users WHERE email=?", (email,)).fetchone()
            if r:
                end_sessions(c, "重設密碼", user_id=r["id"])
            audit(c, {"email": email}, "重設密碼", email)
            return self.send_json({"ok": True})

        if act == "prefs":
            if not user:
                raise ApiError("請先登入", 401)
            prefs = d.get("prefs") if isinstance(d.get("prefs"), dict) else {}
            b = json.dumps(prefs, ensure_ascii=False)
            if len(b) > 20000:
                raise ApiError("設定內容過大")
            c.execute("UPDATE users SET prefs=? WHERE id=?", (b, user["id"]))
            return self.send_json({"ok": True})

        if act == "password":
            if not user:
                raise ApiError("請先登入", 401)
            if not check_pw(d.get("old") or "", user["pw_hash"]):
                raise ApiError("目前密碼錯誤")
            check_pw_rule(d.get("new"))
            if d.get("new") == d.get("old"):
                raise ApiError("新密碼不可與目前密碼相同")
            c.execute("UPDATE users SET pw_hash=?, must_change_pw=0 WHERE id=?", (hash_pw(d["new"]), user["id"]))
            first = bool(user.get("must_change_pw"))
            audit(c, user, "變更密碼", "", "首次登入變更初始密碼，須以新密碼重新登入" if first else "")
            if first:      # 變更初始（臨時）密碼後結束本次登入，須以新密碼重新登入
                end_sessions(c, "變更初始密碼", user_id=user["id"])
            return self.send_json({"ok": True, "relogin": first})
        raise ApiError("not found", 404)

    # ----- 管理後台
    def api_admin(self, c, user, method, parts):
        res = parts[0] if parts else ""
        rid = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else None
        sub = parts[2] if len(parts) > 2 else None

        if res == "users" and method == "POST" and rid is None:
            d = self.jbody()
            email = norm_email(d.get("email"))
            if not txt(d.get("name")):
                raise ApiError("請填寫姓名")
            if c.execute("SELECT 1 FROM users WHERE email=?", (email,)).fetchone():
                raise ApiError("此 Email 已有帳號")
            check_pw_rule(d.get("password"))
            rl = get_role(c, d.get("role_id"))
            assert_grant(c, user, rl)
            exp = clean_expiry(d.get("expires_at"))
            dp = clean_dom_perms(d.get("domain_perms"))
            if user["role"] != "admin" and not dom_within(dp, dom_scope(user)):
                raise ApiError("不能設定超過自己範圍的應用領域", 403)
            must = 1 if d.get("must_change", True) else 0
            uid = c.execute("""INSERT INTO users(email,name,dept,pw_hash,role,status,perms,created_at,verified_at,approved_at,
                               approved_by,expires_at,must_change_pw,created_by,domain_perms,role_id) VALUES(?,?,?,?,'user','active','{}',?,?,?,?,?,?,?,?,?)""",
                            (email, txt(d.get("name")), txt(d.get("dept")), hash_pw(d["password"]),
                             now(), "（管理者建立）", now(), user["email"], exp, must,
                             user["email"], json.dumps(dp, ensure_ascii=False), rl["id"])).lastrowid
            role_sync(c, rl["id"])
            adm = rl["sys"] == "admin"
            audit(c, user, "新增帳號", email, "姓名：%s；部門：%s；角色：%s；有效期限：%s；首次登入須改密碼：%s；應用領域：%s" % (
                txt(d.get("name")), txt(d.get("dept")) or "—", rl["name"], exp or "永久",
                "是" if must else "否", "全部" if adm else dom_text(dp)))
            mailed = False
            if d.get("notify"):
                try:
                    mailed = send_mail(smtp_conf(c), email, "【業績管理系統】帳號已建立",
                                       "您好 %s：\n\n系統管理者已為您建立業績管理系統帳號。\n\n帳號：%s\n初始密碼：%s\n%s%s\n業績管理系統" % (
                                           txt(d.get("name")), email, d["password"],
                                           "首次登入後請立即變更密碼。\n" if must else "",
                                           "帳號有效期限至 %s。\n" % exp if exp else ""))
                except Exception as e:
                    print("[寄信失敗] %s：%s" % (email, e))
            return self.send_json({"id": uid, "mailed": mailed})

        if res == "staff":
            if method == "GET":
                out = rows(c.execute("SELECT * FROM staff ORDER BY status, dept, name_zh"))
                for r in out:
                    r.pop("roles", None)
                    r["usage"] = opt_usage(c, STAFF_USES, r["name_zh"])
                names = {r["name_zh"] for r in out}
                others = [{"value": v, "usage": opt_usage(c, STAFF_USES, v)} for v in sorted(opt_distinct(c, STAFF_USES) - names)]
                return self.send_json({"rows": out, "others": others, "tables": [n for _, _, n in STAFF_USES]})
            if method == "POST" and len(parts) > 1 and parts[1] == "import":
                data = self.body()
                r = import_rows(c, "staff", data)
                audit(c, user, "新增人員", "匯入 Excel", "匯入 %d 筆，略過 %d 筆" % (r["imported"], r["skipped"]))
                return self.send_json(r)
            d = self.jbody()
            if method == "POST":
                o = clean_staff(c, d)
                if c.execute("SELECT 1 FROM staff WHERE name_zh=?", (o["name_zh"],)).fetchone():
                    raise ApiError("「%s」已存在，同名人員請加註區別（例如：王小明A）" % o["name_zh"])
                sid = insert(c, "staff", STAFF_FIELDS, o)
                audit(c, user, "新增人員", o["name_zh"], staff_text(o))
                return self.send_json({"id": sid})
            old = c.execute("SELECT * FROM staff WHERE id=?", (rid,)).fetchone() if rid else None
            if not old:
                raise ApiError("找不到人員", 404)
            if method == "PUT":
                o = clean_staff(c, d)
                if c.execute("SELECT 1 FROM staff WHERE name_zh=? AND id<>?", (o["name_zh"], rid)).fetchone():
                    raise ApiError("「%s」已存在" % o["name_zh"])
                update(c, "staff", STAFF_FIELDS, o, rid)
                n = 0
                if o["name_zh"] != old["name_zh"]:
                    c.execute("UPDATE staff SET manager=? WHERE manager=?", (o["name_zh"], old["name_zh"]))
                    if d.get("cascade", True):
                        n = opt_replace(c, STAFF_USES, old["name_zh"], o["name_zh"])
                audit(c, user, "修改人員", o["name_zh"], staff_text(o) + (
                    "；姓名由「%s」改為「%s」，同步更新資料 %d 筆" % (old["name_zh"], o["name_zh"], n) if o["name_zh"] != old["name_zh"] else ""))
                return self.send_json({"ok": True, "updated": n})
            if method == "DELETE":
                used = sum(opt_usage(c, STAFF_USES, old["name_zh"]).values())
                if used and not d.get("force"):
                    raise ApiError("此人員已有 %d 筆訂單／案源使用，建議改為「離職」；若仍要刪除，資料上的姓名會保留" % used)
                c.execute("DELETE FROM staff WHERE id=?", (rid,))
                audit(c, user, "刪除人員", old["name_zh"], "已使用的 %d 筆資料保留原姓名" % used if used else "")
                return self.send_json({"ok": True})

        # ---------- 成案機率等級：/api/admin/prob-levels
        if res == "prob-levels" and method == "PUT":
            d = self.jbody()
            old = {x["pct"]: x for x in prob_levels(c)}
            new, seen = [], set()
            for i, x in enumerate(d.get("levels") or []):
                try:
                    pct = int(str(x.get("pct")).strip().rstrip("%"))
                except (TypeError, ValueError):
                    raise ApiError("第 %d 列：成案機率請填 0～100 的整數" % (i + 1))
                name, meaning, mode = txt(x.get("name")), txt(x.get("meaning")) or "", x.get("mode") or "weighted"
                if not 0 <= pct <= 100:
                    raise ApiError("第 %d 列：成案機率請填 0～100 的整數" % (i + 1))
                if pct in seen:
                    raise ApiError("成案機率 %d%% 重複" % pct)
                if not name or len(name) > 30:
                    raise ApiError("%d%% 的等級名稱必填，且不超過 30 字" % pct)
                if len(meaning) > 200:
                    raise ApiError("%d%% 的代表意義不超過 200 字" % pct)
                if mode not in PROB_MODES:
                    raise ApiError("統計方式不正確")
                seen.add(pct)
                new.append({"pct": pct, "name": name, "meaning": meaning, "mode": mode})
            if not new:
                raise ApiError("請至少設定一個成案機率等級")
            c.execute("DELETE FROM prob_levels")
            for x in new:
                c.execute("INSERT INTO prob_levels VALUES(?,?,?,?)", (x["pct"], x["name"], x["meaning"], x["mode"]))
            # 同一機率的等級改名時，案源的「洽談進度」一併改為新名稱
            n = 0
            for x in new:
                o = old.get(x["pct"])
                if o and o["name"] != x["name"]:
                    n += c.execute("UPDATE opportunities SET stage=? WHERE stage=?", (level_label(x), level_label(o))).rowcount
            audit(c, user, "設定成案機率等級", "", "；".join("%d%% %s（%s）" % (x["pct"], x["name"], PROB_MODES[x["mode"]].split("（")[0]) for x in sorted(new, key=lambda x: -x["pct"]))
                  + ("；更新案源洽談進度 %d 筆" % n if n else ""))
            return self.send_json({"ok": True, "updated": n})

        # ---------- 年度應用領域設定：/api/admin/domain-years/{年度}[/動作]
        if res == "domain-years" and rid:
            y = rid if rid > 1911 else rid + 1911
            if not 2000 <= y <= 2100:
                raise ApiError("年度不正確")
            act = parts[2] if len(parts) > 2 else ""
            d = self.jbody() if method in ("POST", "PUT", "DELETE") else {}
            lbl = "%d 年應用領域" % y
            K = lambda dn, sv="": dn + (SUB_SEP + sv if sv else "")  # noqa: E731

            def put_items(tree):
                c.execute("DELETE FROM domain_year_items WHERE year=?", (y,))
                for i, (dn, subs) in enumerate(tree.items()):
                    ensure_master(c, dn)
                    c.execute("INSERT INTO domain_year_items VALUES(?,?,'',?)", (y, dn, i))
                    for j, sv in enumerate(subs):
                        ensure_master(c, dn, sv)
                        c.execute("INSERT INTO domain_year_items VALUES(?,?,?,?)", (y, dn, sv, j))

            def need_year():
                if not year_has(c, y):
                    raise ApiError("%d 年尚未建立應用領域設定" % y)
                return year_tree_cfg(c, y)

            def ok_name(x):
                if not x or len(x) > 50 or SUB_SEP in x:
                    raise ApiError("名稱必填、不超過 50 字，且不可含「%s」" % SUB_SEP)

            if method == "GET" and act == "usage":           # 該年度各分類的訂單／案源筆數
                cnt = {}
                for t, col in YEAR_DATE_COL.items():
                    for r in c.execute("SELECT domain, COALESCE(sub_domain,'') AS s, COUNT(*) AS n FROM %s WHERE substr(%s,1,4)=? AND COALESCE(domain,'')<>'' GROUP BY 1,2" % (t, col), (str(y),)):
                        x = cnt.setdefault(r["domain"] + "\t" + r["s"], {"domain": r["domain"], "sub": r["s"], "orders": 0, "opportunities": 0})
                        x[t] = r["n"]
                for r in c.execute("SELECT domain, COALESCE(sub_domain,'') AS s, COUNT(*) AS n FROM domain_targets WHERE year=? GROUP BY 1,2", (y,)):
                    x = cnt.setdefault(r["domain"] + "\t" + r["s"], {"domain": r["domain"], "sub": r["s"], "orders": 0, "opportunities": 0})
                    x["targets"] = r["n"]
                return self.send_json({"rows": list(cnt.values())})

            if method == "POST" and act == "create":
                if year_has(c, y):
                    raise ApiError("%d 年已經有設定" % y)
                src = d.get("copy_from")
                if src == "master":
                    tree, maps = domain_tree(c), []
                elif src in (None, "", "blank"):
                    tree, maps = {}, []
                else:
                    sy = int(src)
                    if not year_has(c, sy):
                        raise ApiError("%s 年沒有設定可複製" % src)
                    tree = year_tree_cfg(c, sy)
                    maps = c.execute("SELECT from_domain, from_sub, to_domain, to_sub FROM domain_year_map WHERE year=?", (sy,)).fetchall()
                c.execute("INSERT INTO domain_year_meta VALUES(?,?,?)", (y, now(), str(src or "blank")))
                put_items(tree)
                for m in maps:
                    c.execute("INSERT OR IGNORE INTO domain_year_map VALUES(?,?,?,?,?)", (y, *m))
                audit(c, user, "建立年度應用領域", lbl, {"master": "以目前所有應用領域建立", "blank": "空白建立"}.get(str(src or "blank"), "複製 %s 年設定" % src))
                return self.send_json({"ok": True})

            if method == "DELETE" and not act:
                c.execute("DELETE FROM domain_year_items WHERE year=?", (y,))
                c.execute("DELETE FROM domain_year_map WHERE year=?", (y,))
                c.execute("DELETE FROM domain_year_meta WHERE year=?", (y,))
                audit(c, user, "取消年度應用領域設定", lbl, "恢復為所有應用領域")
                return self.send_json({"ok": True})

            if method == "PUT" and not act:            # 一次儲存：啟用項目＋統計對應（相容舊版）
                master = domain_tree(c)
                tree = {}
                for it in d.get("items") or []:
                    dn, sv = txt(it[0]), txt(it[1]) if len(it) > 1 else None
                    if dn not in master or (sv and sv not in master[dn]):
                        raise ApiError("「%s」不在選單中" % K(dn, sv or ""))
                    tree.setdefault(dn, [])
                    if sv and sv not in tree[dn]:
                        tree[dn].append(sv)
                if not tree:
                    raise ApiError("請至少啟用一個應用領域")
                tree = {dn: [x for x in master[dn] if x in tree[dn]] for dn in master if dn in tree}
                maps = {}
                for m in d.get("maps") or []:
                    fd, fs, td, ts = (txt(x) for x in (list(m) + [None] * 4)[:4])
                    if not fd or not td:
                        continue
                    if td not in tree or (ts and ts not in tree[td]):
                        raise ApiError("對應目標「%s」不是 %d 年度啟用的應用領域" % (K(td, ts or ""), y))
                    if (fd, fs or "") != (td, ts or ""):
                        maps[(fd, fs or "")] = (td, ts or "")
                c.execute("INSERT OR IGNORE INTO domain_year_meta VALUES(?,?,?)", (y, now(), "manual"))
                put_items(tree)
                c.execute("DELETE FROM domain_year_map WHERE year=?", (y,))
                for (fd, fs), (td, ts) in maps.items():
                    c.execute("INSERT INTO domain_year_map VALUES(?,?,?,?,?)", (y, fd, fs, td, ts))
                audit(c, user, "設定年度應用領域", lbl, "啟用：%s；統計對應：%s" % (
                    "、".join(dn + ("（%s）" % "、".join(sub) if sub else "") for dn, sub in tree.items()),
                    "、".join("%s→%s" % (K(*f), K(*t)) for f, t in maps.items()) or "無"))
                return self.send_json({"ok": True})

            if method == "PUT" and act == "maps":
                tree = need_year()
                c.execute("DELETE FROM domain_year_map WHERE year=?", (y,))
                out = []
                for m in d.get("maps") or []:
                    fd, fs, td, ts = (txt(x) for x in (list(m) + [None] * 4)[:4])
                    if not fd or not td:
                        continue
                    if td not in tree or (ts and ts not in tree[td]):
                        raise ApiError("歸入的項目「%s」不是 %d 年度的應用領域" % (K(td, ts or ""), y))
                    if (fd, fs or "") != (td, ts or ""):
                        c.execute("INSERT OR REPLACE INTO domain_year_map VALUES(?,?,?,?,?)", (y, fd, fs or "", td, ts or ""))
                        out.append("%s→%s" % (K(fd, fs or ""), K(td, ts or "")))
                audit(c, user, "設定年度應用領域", lbl, "統計歸入：" + ("、".join(out) or "無"))
                return self.send_json({"ok": True})

            tree = need_year()
            dn, sv = txt(d.get("domain")), txt(d.get("sub"))

            if method == "POST" and act == "item":           # 新增第1階或第2階
                if sv:
                    ok_name(sv)
                    if dn not in tree:
                        raise ApiError("%d 年沒有「%s」" % (y, dn))
                    if sv in tree[dn]:
                        raise ApiError("「%s」底下已有「%s」" % (dn, sv))
                    tree[dn].append(sv)
                else:
                    ok_name(dn)
                    if dn in tree:
                        raise ApiError("%d 年已有「%s」" % (y, dn))
                    tree[dn] = []
                put_items(tree)
                c.execute("DELETE FROM domain_year_map WHERE year=? AND from_domain=? AND from_sub=?", (y, dn, sv or ""))
                audit(c, user, "新增選單項目", lbl, K(dn, sv or ""))
                return self.send_json({"ok": True})

            if method == "PUT" and act == "order":
                vals = [str(x) for x in d.get("values") or []]
                cur = tree[dn] if dn else list(tree)
                if sorted(vals) != sorted(cur):
                    raise ApiError("項目清單已變更，請重新整理後再試")
                if dn:
                    tree[dn] = vals
                else:
                    tree = {k: tree[k] for k in vals}
                put_items(tree)
                audit(c, user, "調整選單順序", lbl, (dn + "：" if dn else "") + "、".join(vals))
                return self.send_json({"ok": True})

            if method == "PUT" and act == "rename":
                v = txt(d.get("value"))
                ok_name(v)
                if dn not in tree or (sv and sv not in tree[dn]):
                    raise ApiError("找不到「%s」" % K(dn, sv or ""))
                n = 0
                if sv:
                    if v != sv and v in tree[dn]:
                        raise ApiError("「%s」底下已有「%s」" % (dn, v))
                    tree[dn] = [v if x == sv else x for x in tree[dn]]
                    put_items(tree)
                    if d.get("data", True):
                        n = year_data_move(c, y, dn, sv, dn, v)
                    else:                                       # 不同步資料時，該年度目標仍跟著改名（目標不能留在已不存在的名稱下）
                        move_targets(c, dn, sv, dn, v, year=y)
                    c.execute("UPDATE domain_year_map SET to_sub=? WHERE year=? AND to_domain=? AND to_sub=?", (v, y, dn, sv))
                    gc_master(c, dn, sv)
                else:
                    if v != dn and v in tree:
                        raise ApiError("%d 年已有「%s」" % (y, v))
                    tree = {(v if k == dn else k): subs for k, subs in tree.items()}
                    put_items(tree)
                    if d.get("data", True):
                        n = year_data_move(c, y, dn, None, v, None)
                    else:
                        move_targets(c, dn, None, v, None, year=y)
                    c.execute("UPDATE domain_year_map SET to_domain=? WHERE year=? AND to_domain=?", (v, y, dn))
                    if v != dn:
                        for x in [r[0] for r in c.execute("SELECT value FROM domain_subs WHERE domain=?", (dn,))]:
                            gc_master(c, dn, x)
                        gc_master(c, dn)
                audit(c, user, "修改選單項目", lbl, "「%s」改為「%s」；更新 %d 年資料 %d 筆" % (K(dn, sv or ""), K(dn, v) if sv else v, y, n))
                return self.send_json({"ok": True, "updated": n})

            if method == "DELETE" and act == "item":
                mode, to = d.get("mode") or "keep", txt(d.get("to"))
                if dn not in tree or (sv and sv not in tree[dn]):
                    raise ApiError("找不到「%s」" % K(dn, sv or ""))
                td, ts = (to.split(SUB_SEP, 1) + [""])[:2] if to else (None, "")
                if mode in ("map", "move"):
                    if not td or td not in tree or (ts and ts not in tree.get(td, [])) or (td, ts) == (dn, sv or ""):
                        raise ApiError("請選擇 %d 年度要歸入的項目" % y)
                    if not sv and td == dn:
                        raise ApiError("不可歸入自己底下的第2階")
                if sv:
                    tree[dn] = [x for x in tree[dn] if x != sv]
                else:
                    tree.pop(dn)
                put_items(tree)
                n = 0
                if mode == "map":
                    c.execute("INSERT OR REPLACE INTO domain_year_map VALUES(?,?,?,?,?)", (y, dn, sv or "", td, ts))
                elif mode == "move":
                    n = year_data_move(c, y, dn, sv if sv else None, td, ts if (sv or ts) else None)
                c.execute("DELETE FROM domain_year_map WHERE year=? AND to_domain=?" + (" AND to_sub=?" if sv else ""), (y, dn) + ((sv,) if sv else ()))
                if mode == "move":
                    gc_master(c, dn, sv) if sv else gc_master(c, dn)
                audit(c, user, "刪除選單項目", lbl, "移除「%s」；%s" % (K(dn, sv or ""), {
                    "map": "本年度統計歸入「%s」" % to, "move": "本年度資料 %d 筆改為「%s」" % (n, to)}.get(mode, "資料保留原分類")))
                return self.send_json({"ok": True, "updated": n})

            if method == "POST" and act == "move":            # 第2階移到本年度另一個第1階底下（拖拉）
                td, before, mode = txt(d.get("to_domain")), txt(d.get("before")), d.get("mode") or "move"
                if dn not in tree or not sv or sv not in tree[dn]:
                    raise ApiError("找不到「%s」" % K(dn, sv or ""))
                if td not in tree:
                    raise ApiError("%d 年沒有「%s」" % (y, td))
                if td == dn:
                    raise ApiError("已在「%s」底下" % td)
                merged = sv in tree[td]
                tree[dn] = [x for x in tree[dn] if x != sv]
                if not merged:
                    pos = tree[td].index(before) if before in tree[td] else len(tree[td])
                    tree[td].insert(pos, sv)
                put_items(tree)
                n = 0
                if mode == "map":
                    c.execute("INSERT OR REPLACE INTO domain_year_map VALUES(?,?,?,?,?)", (y, dn, sv, td, sv))
                else:
                    n = year_data_move(c, y, dn, sv, td, sv)
                    c.execute("DELETE FROM domain_year_map WHERE year=? AND from_domain=? AND from_sub=?", (y, dn, sv))
                c.execute("UPDATE domain_year_map SET to_domain=? WHERE year=? AND to_domain=? AND to_sub=?", (td, y, dn, sv))
                c.execute("DELETE FROM domain_year_map WHERE year=? AND from_domain=? AND from_sub=?", (y, td, sv))
                if mode != "map":
                    gc_master(c, dn, sv)
                audit(c, user, "移動第2階", lbl, "「%s」移到「%s」底下%s；%s" % (
                    K(dn, sv), td, "（與既有項目合併）" if merged else "",
                    "本年度資料 %d 筆一併搬移" % n if mode != "map" else "資料不變，統計歸入「%s」" % K(td, sv)))
                return self.send_json({"ok": True, "updated": n, "merged": merged})

            if method == "POST" and act == "demote":          # 第1階轉為本年度另一個第1階底下的第2階
                v, parent, child = txt(d.get("value")), txt(d.get("parent")), txt(d.get("child"))
                if v not in tree:
                    raise ApiError("%d 年沒有「%s」" % (y, v))
                ok_name(parent)
                ok_name(child)
                if parent == v:
                    raise ApiError("請選擇其他第1階")
                if tree[v]:
                    raise ApiError("「%s」底下已有第2階，無法再轉為第2階" % v)
                new = {}
                for k, subs in tree.items():
                    if k == v:
                        new.setdefault(parent, tree.get(parent, []))
                    elif k == parent:
                        new[k] = subs
                    else:
                        new[k] = subs
                new.setdefault(parent, [])
                if child not in new[parent]:
                    new[parent].append(child)
                put_items(new)
                n = year_data_move(c, y, v, None, parent, child)
                c.execute("UPDATE domain_year_map SET to_domain=?, to_sub=? WHERE year=? AND to_domain=?", (parent, child, y, v))
                gc_master(c, v)
                audit(c, user, "轉為第2階", lbl, "「%s」改為「%s」；更新 %d 年資料 %d 筆" % (v, K(parent, child), y, n))
                return self.send_json({"ok": True, "updated": n})

            raise ApiError("不支援的操作", 405)

        if res == "options" and len(parts) > 1 and parts[1] == "case_type":
            return self.admin_case_type(c, user, parts, method)

        # ---------- 專案重要時程設定（v0.92）：不提供刪除，只能停用
        if res == "milestones":
            if method == "GET" and len(parts) == 1:
                defs = ms_defs(c)
                cnt = collections.Counter(r["def_id"] for r in c.execute("SELECT def_id FROM pm_ms_vals WHERE date_value IS NOT NULL"))
                for d in defs:
                    d["usage"] = (c.execute("SELECT COUNT(*) FROM pm_projects WHERE %s IS NOT NULL AND %s<>''" % (d["field"], d["field"])).fetchone()[0]
                                  if d.get("field") else cnt.get(d["id"], 0))
                return self.send_json({"items": defs, "phases": MS_PHASES, "reqs": MS_REQ, "srcs": opt_list(c, "pm_src")})
            d = self.jbody() if method in ("POST", "PUT") else {}
            if method == "POST" and len(parts) == 1:
                o = ms_clean_def(c, d)
                code = "custom_" + secrets.token_hex(4)
                srt = (c.execute("SELECT MAX(sort) FROM pm_ms_defs").fetchone()[0] or 0) + 1
                nid = c.execute("INSERT INTO pm_ms_defs(code,name,phase,src,req,sort,active,has_time,created_at,created_by,updated_at,updated_by) VALUES(?,?,?,?,?,?,1,?,?,?,?,?)",
                                (code, o["name"], o["phase"], o["src"], o["req"], srt, o["has_time"], now(), user["email"], now(), user["email"])).lastrowid
                audit(c, user, "新增重要時程設定", o["name"], ms_def_show(o))
                return self.send_json({"ok": True, "id": nid})
            if method == "PUT" and len(parts) == 2 and parts[1] == "order":
                ids = [int(x) for x in (d.get("ids") or []) if str(x).isdigit()]
                have = [r["id"] for r in c.execute("SELECT id FROM pm_ms_defs")]
                if sorted(ids) != sorted(have):
                    raise ApiError("排序資料與目前設定不一致，請重新整理後再試")
                for i, x in enumerate(ids):
                    c.execute("UPDATE pm_ms_defs SET sort=? WHERE id=?", (i + 1, x))
                audit(c, user, "調整重要時程排序", "專案重要時程設定", "、".join(r["name"] for r in ms_defs(c)))
                return self.send_json({"ok": True})
            old = c.execute("SELECT * FROM pm_ms_defs WHERE id=?", (rid,)).fetchone() if rid else None
            if not old:
                raise ApiError("時程項目不存在", 404)
            old = dict(old)
            if method == "PUT" and sub == "status":
                act = 1 if d.get("active") else 0
                c.execute("UPDATE pm_ms_defs SET active=?, updated_at=?, updated_by=? WHERE id=?", (act, now(), user["email"], rid))
                audit(c, user, "啟用重要時程設定" if act else "停用重要時程設定", old["name"], "既有專案日期保留")
                return self.send_json({"ok": True})
            if method == "PUT" and not sub:
                o = ms_clean_def(c, d, old)
                if not o["has_time"] and old.get("has_time"):
                    n_t = c.execute("SELECT COUNT(*) FROM pm_ms_vals WHERE def_id=? AND date_value LIKE '% %'", (rid,)).fetchone()[0]
                    if n_t:
                        raise ApiError("已有 %d 個專案填了時間，不能改為只填日期" % n_t)
                c.execute("UPDATE pm_ms_defs SET name=?, phase=?, src=?, req=?, has_time=?, updated_at=?, updated_by=? WHERE id=?",
                          (o["name"], o["phase"], o["src"], o["req"], o["has_time"], now(), user["email"], rid))
                audit(c, user, "修改重要時程設定", old["name"], "%s → %s" % (ms_def_show(old), ms_def_show(o)))
                return self.send_json({"ok": True})
            raise ApiError("不支援的操作（重要時程設定不提供刪除，請改用停用）", 405)

        if res == "options":
            cat = parts[1] if len(parts) > 1 else ""
            if cat not in ADMIN_OPTIONS:
                raise ApiError("不明的選單類別", 404)
            label, uses = ADMIN_OPTIONS[cat]
            vals = [r["value"] for r in c.execute("SELECT value FROM options WHERE category=? ORDER BY sort", (cat,))]

            def usage(v):
                return opt_usage(c, uses, v)

            def save(lst):
                c.execute("DELETE FROM options WHERE category=?", (cat,))
                for i, v in enumerate(lst):
                    c.execute("INSERT INTO options VALUES(?,?,?)", (cat, v, i))

            # ---- 應用領域第2階：/api/admin/options/domain/sub[/order]、/domain/demote（第1階轉為其他領域的第2階）
            if cat == "domain" and len(parts) > 2 and parts[2] in ("sub", "demote"):
                d = self.jbody()
                tree = domain_tree(c)
                lbl = "應用領域第2階"

                def save_subs(dn, lst):
                    c.execute("DELETE FROM domain_subs WHERE domain=?", (dn,))
                    for i, x in enumerate(lst):
                        c.execute("INSERT INTO domain_subs VALUES(?,?,?)", (dn, x, i))

                def ok_name(x):
                    if not x or len(x) > 50 or SUB_SEP in x:
                        raise ApiError("第2階名稱必填、不超過 50 字，且不可含「%s」" % SUB_SEP)

                if parts[2] == "demote" and method == "POST":
                    v, parent, child = txt(d.get("value")), txt(d.get("parent")), txt(d.get("child"))
                    if v not in vals:
                        raise ApiError("找不到「%s」" % v)
                    if not parent or parent == v or SUB_SEP in parent or len(parent) > 50:
                        raise ApiError("請選擇或輸入要併入的第1階應用領域（不可與原項目相同）")
                    ok_name(child)
                    if tree.get(v) or any(c.execute("SELECT 1 FROM %s WHERE domain=? AND COALESCE(sub_domain,'')<>''" % t, (v,)).fetchone()
                                          for t, _ in SUB_TABLES):
                        raise ApiError("「%s」底下已有第2階項目或資料，無法再轉為第2階" % v)
                    save([parent if x == v else x for x in vals] if parent not in vals else [x for x in vals if x != v])
                    subs = tree.get(parent, [])
                    if child not in subs:
                        save_subs(parent, subs + [child])
                    n = sum(c.execute("UPDATE %s SET domain=?, sub_domain=? WHERE domain=?" % t, (parent, child, v)).rowcount for t, _ in SUB_TABLES)
                    move_targets(c, v, None, parent, child)
                    case_types_move(c, v, parent)
                    f = lambda a, b: (parent, child) if a == v else (a, b)  # noqa: E731
                    year_rewrite(c, f)
                    audit(c, user, "轉為第2階", label, "「%s」改為「%s%s%s」%s；同步更新資料 %d 筆與應用領域目標" % (
                        v, parent, SUB_SEP, child, "（新增第1階「%s」）" % parent if parent not in vals else "", n))
                    return self.send_json({"ok": True, "updated": n})

                dn = txt(d.get("domain"))
                if dn not in tree:
                    raise ApiError("找不到第1階應用領域「%s」" % dn)
                subs = tree[dn]
                if method == "POST":
                    v = txt(d.get("value"))
                    ok_name(v)
                    if v in subs:
                        raise ApiError("「%s」底下已有「%s」" % (dn, v))
                    save_subs(dn, subs + [v])
                    audit(c, user, "新增選單項目", lbl, dn + SUB_SEP + v)
                    return self.send_json({"ok": True})
                if method == "PUT" and len(parts) > 3 and parts[3] == "order":
                    new = [str(x) for x in d.get("values") or []]
                    if sorted(new) != sorted(subs):
                        raise ApiError("項目清單已變更，請重新整理後再試")
                    save_subs(dn, new)
                    audit(c, user, "調整選單順序", lbl, dn + "：" + "、".join(new))
                    return self.send_json({"ok": True})
                if method == "PUT":
                    old, v = txt(d.get("old")), txt(d.get("value"))
                    if old not in subs:
                        raise ApiError("找不到「%s」" % old)
                    ok_name(v)
                    if v != old and v in subs:
                        raise ApiError("「%s」底下已有「%s」" % (dn, v))
                    save_subs(dn, [v if x == old else x for x in subs])
                    n = 0
                    if d.get("cascade", True) and v != old:
                        n = sum(c.execute("UPDATE %s SET sub_domain=? WHERE domain=? AND sub_domain=?" % t, (v, dn, old)).rowcount for t, _ in SUB_TABLES)
                        move_targets(c, dn, old, dn, v)
                    if v != old:
                        year_rewrite(c, lambda a, b: (dn, v) if (a, b) == (dn, old) else (a, b))
                    audit(c, user, "修改選單項目", lbl, "%s：「%s」改為「%s」；同步更新資料 %d 筆" % (dn, old, v, n))
                    return self.send_json({"ok": True, "updated": n})
                if method == "DELETE":
                    v, mode, to = txt(d.get("value")), d.get("mode") or "keep", txt(d.get("replace"))
                    if v not in subs:
                        raise ApiError("找不到「%s」" % v)
                    if mode == "replace" and (to not in subs or to == v):
                        raise ApiError("替換的項目不正確")
                    save_subs(dn, [x for x in subs if x != v])
                    n = 0
                    if mode in ("replace", "clear"):
                        nv = to if mode == "replace" else None
                        n = sum(c.execute("UPDATE %s SET sub_domain=? WHERE domain=? AND sub_domain=?" % t, (nv, dn, v)).rowcount for t, _ in SUB_TABLES)
                        move_targets(c, dn, v, dn, nv or "")
                    hit = lambda a, b: (a, b) == (dn, v)  # noqa: E731
                    if mode == "replace":
                        year_rewrite(c, lambda a, b: (dn, to) if hit(a, b) else (a, b))
                    else:
                        year_rewrite(c, lambda a, b: None if hit(a, b) else (a, b),
                                     f_from=(lambda a, b: (dn, "") if hit(a, b) else (a, b)) if mode == "clear" else None,
                                     f_to=lambda a, b: (dn, "") if hit(a, b) else (a, b))
                    audit(c, user, "刪除選單項目", lbl, "%s：刪除「%s」；%s" % (dn, v, {
                        "replace": "已使用的 %d 筆改為「%s」" % (n, to), "clear": "已使用的 %d 筆改為不分第2階" % n}.get(mode, "已使用的資料保留原值")))
                    return self.send_json({"ok": True, "updated": n})
                raise ApiError("不支援的操作", 405)

            # ---- 案件狀態預設值：PUT /api/admin/options/case_status/default {value}（空白＝不設預設）
            if cat == "case_status" and len(parts) > 2 and parts[2] == "default" and method == "PUT":
                v = txt(self.jbody().get("value")) or ""
                if v and v not in vals:
                    raise ApiError("「%s」不在案件狀態選單中" % v)
                set_setting(c, "case_status_default", v)
                audit(c, user, "設定預設值", label, "預設值改為「%s」" % (v or "（不設預設）"))
                return self.send_json({"ok": True})
            if method == "GET" and len(parts) <= 2:
                items = [{"value": v, "usage": usage(v)} for v in vals]
                if cat == "domain":
                    tree = domain_tree(c)
                    for it in items:
                        dn = it["value"]
                        it["subs"] = [{"value": sv, "usage": sub_usage(c, dn, sv)} for sv in tree.get(dn, [])]
                        used = set()
                        for t, _ in SUB_TABLES:
                            used |= {r[0] for r in c.execute("SELECT DISTINCT sub_domain FROM %s WHERE domain=? AND COALESCE(sub_domain,'')<>''" % t, (dn,))}
                        it["sub_others"] = [{"value": sv, "usage": sub_usage(c, dn, sv)} for sv in sorted(used - set(tree.get(dn, [])))]
                        it["nosub"] = sub_usage(c, dn, "")
                # 資料中有使用、但不在選單內的值（例如匯入的舊資料）
                extra = opt_distinct(c, uses)
                others = [{"value": v, "usage": usage(v)} for v in sorted(extra - set(vals))]
                out = {"label": label, "items": items, "others": others, "tables": [n for _, _, n in uses], "fixed": list(OPT_FIXED.get(cat, ()))}
                if cat == "case_status":
                    out["default"] = case_status_default(c)
                return self.send_json(out)
            # ---- 重新分類：列出使用某項目的資料、逐筆／批次改為其他項目、以 Excel 帶入建議
            if len(parts) > 2 and parts[2] in ("usage", "reassign", "suggest"):
                if any((t, col) in JSON_COLS for t, col, _ in uses):
                    raise ApiError("此選單不支援重新分類")
                if parts[2] == "usage" and method == "GET":
                    v = self.query.get("value") or ""
                    qy = int(self.query.get("year") or 0) if (self.query.get("year") or "").isdigit() else 0
                    qs = self.query.get("sub")
                    out = []
                    for t, col, name in uses:
                        extra, args = "", [v]
                        if qy and cat == "domain":
                            extra += " AND substr(%s,1,4)=?" % YEAR_DATE_COL[t]
                            args.append(str(qy))
                        if qs is not None and cat == "domain":
                            extra += " AND COALESCE(sub_domain,'')=?"
                            args.append(qs)
                        if t == "orders":
                            q = """SELECT id, open_date AS date, project_no, customer, project_name AS name, amount, order_type, domain, sub_domain, sales
                                   FROM orders WHERE %s=?%s ORDER BY open_date, id""" % (col, extra)
                        else:
                            q = """SELECT id, expected_month AS date, NULL AS project_no, customer, content AS name, est_amount AS amount,
                                   order_type, domain, sub_domain, owner AS sales FROM opportunities WHERE %s=?%s ORDER BY expected_month, id""" % (col, extra)
                        for r in c.execute(q, args):
                            x = dict(r)
                            x["table"], x["source"] = t, name
                            out.append(x)
                    if cat == "domain":
                        tree = domain_tree_year(c, qy) if qy else domain_tree(c)
                        vals2 = []
                        for x in tree:
                            vals2 += [x] + [x + SUB_SEP + sv for sv in tree.get(x, [])]
                        return self.send_json({"rows": out, "values": vals2})
                    return self.send_json({"rows": out, "values": vals})
                if parts[2] == "reassign" and method == "PUT":
                    d = self.jbody()
                    tables = {t: col for t, col, _ in uses}
                    cnt = collections.Counter()
                    tree = domain_tree(c) if cat == "domain" else {}
                    for ch in d.get("changes") or []:
                        t, v = ch.get("table"), txt(ch.get("value"))
                        if t not in tables:
                            raise ApiError("資料來源不正確")
                        if cat == "domain":
                            dn, sv = split_dom(c, v)
                            if dn not in vals or (sv and sv not in tree.get(dn, [])):
                                raise ApiError("「%s」不在%s選單中" % (v, label))
                            n = c.execute("UPDATE %s SET domain=?, sub_domain=? WHERE id=?" % t, (dn, sv, int(ch["id"]))).rowcount
                        else:
                            if v not in vals:
                                raise ApiError("「%s」不在%s選單中" % (v, label))
                            n = c.execute("UPDATE %s SET %s=? WHERE id=?" % (t, tables[t]), (v, int(ch["id"]))).rowcount
                        cnt[v] += n
                    audit(c, user, "重新分類", label, "「%s」共 %d 筆：%s" % (
                        d.get("from") or "", sum(cnt.values()), "、".join("改為「%s」%d 筆" % kv for kv in cnt.items())))
                    return self.send_json({"ok": True, "updated": sum(cnt.values())})
                if parts[2] == "suggest" and method == "POST":
                    data = self.body()
                    table = read_table(data)
                    hr = next((i for i, r in enumerate(table) if "系統編號" in [norm(h) for h in r]), None)
                    if hr is None:
                        raise ApiError("找不到「系統編號」欄位")
                    hs = [norm(h) for h in table[hr]]
                    ci = hs.index("系統編號")
                    vi = next((i for i, h in enumerate(hs) if h in ("新分類", "建議分類", "新應用領域", "新訂單類型", "改為")), None)
                    ti = next((i for i, h in enumerate(hs) if h in ("資料來源", "來源")), None)
                    if vi is None:
                        raise ApiError("找不到「建議分類」或「新分類」欄位")
                    out, bad = {}, []
                    for r in table[hr + 1:]:
                        if ci >= len(r) or r[ci] in (None, ""):
                            continue
                        v = txt(r[vi] if vi < len(r) else None)
                        src = "opportunities" if ti is not None and ti < len(r) and "案源" in str(r[ti] or "") else "orders"
                        ok = v in vals
                        if v and cat == "domain":
                            dn, sv = split_dom(c, v)
                            if dn in vals and (not sv or sv in domain_tree(c).get(dn, [])):
                                v, ok = dn + (SUB_SEP + sv if sv else ""), True
                        if v and not ok:
                            bad.append(v)
                            continue
                        if v:
                            out["%s:%d" % (src, int(num(r[ci])))] = v
                    return self.send_json({"map": out, "unknown": sorted(set(bad))})

            d = self.jbody()
            if method == "POST":
                v = txt(d.get("value"))
                if not v or len(v) > 50:
                    raise ApiError("項目名稱必填，且不超過 50 字")
                if v in vals:
                    raise ApiError("「%s」已存在" % v)
                save(vals + [v])
                audit(c, user, "新增選單項目", label, v)
                return self.send_json({"ok": True})
            if method == "PUT" and len(parts) > 2 and parts[2] == "order":
                new = [str(x) for x in d.get("values") or []]
                if sorted(new) != sorted(vals):
                    raise ApiError("項目清單已變更，請重新整理後再試")
                save(new)
                audit(c, user, "調整選單順序", label, "、".join(new))
                return self.send_json({"ok": True})
            if method == "PUT":
                old, v = txt(d.get("old")), txt(d.get("value"))
                if old not in vals:
                    raise ApiError("找不到「%s」" % old)
                if old in OPT_FIXED.get(cat, ()) and v != old:
                    raise ApiError("「%s」是系統固定使用的項目，不能改名" % old)
                if not v or len(v) > 50:
                    raise ApiError("項目名稱必填，且不超過 50 字")
                if v != old and v in vals:
                    raise ApiError("「%s」已存在" % v)
                save([v if x == old else x for x in vals])
                n = 0
                if cat == "case_status" and v != old and get_setting(c, "case_status_default", CASE_STATUS_DEFAULT) == old:
                    set_setting(c, "case_status_default", v)        # 預設值跟著改名
                if cat == "domain" and v != old:
                    c.execute("UPDATE domain_subs SET domain=? WHERE domain=?", (v, old))
                    case_types_move(c, old, v)
                    year_rewrite(c, lambda a, b: (v, b) if a == old else (a, b))
                if d.get("cascade", True) and v != old:
                    n = opt_replace(c, uses, old, v)
                    if cat == "domain":
                        move_targets(c, old, None, v, None)
                audit(c, user, "修改選單項目", label, "「%s」改為「%s」；同步更新資料 %d 筆" % (old, v, n))
                return self.send_json({"ok": True, "updated": n})
            if method == "DELETE":
                v, rep_to = txt(d.get("value")), txt(d.get("replace"))
                if v not in vals:
                    raise ApiError("找不到「%s」" % v)
                if v in OPT_FIXED.get(cat, ()):
                    raise ApiError("「%s」是系統固定使用的項目，不能刪除" % v)
                if rep_to and (rep_to not in vals or rep_to == v):
                    raise ApiError("替換的項目不正確")
                save([x for x in vals if x != v])
                n = 0
                if cat == "domain":
                    tree = collections.defaultdict(list)
                    for r in c.execute("SELECT domain, value FROM domain_subs ORDER BY sort"):
                        tree[r["domain"]].append(r["value"])
                    if rep_to:          # 第2階一併移到替換的項目底下
                        merged = tree.get(rep_to, []) + [x for x in tree.get(v, []) if x not in tree.get(rep_to, [])]
                        c.execute("DELETE FROM domain_subs WHERE domain=?", (rep_to,))
                        for i, x in enumerate(merged):
                            c.execute("INSERT INTO domain_subs VALUES(?,?,?)", (rep_to, x, i))
                        move_targets(c, v, None, rep_to, None)
                        year_rewrite(c, lambda a, b: (rep_to, b) if a == v else (a, b))
                    else:
                        year_rewrite(c, lambda a, b: None if a == v else (a, b), f_from=lambda a, b: (a, b),
                                     f_to=lambda a, b: None if a == v else (a, b))
                    c.execute("DELETE FROM domain_subs WHERE domain=?", (v,))
                    if rep_to:
                        case_types_move(c, v, rep_to)
                    else:
                        c.execute("DELETE FROM case_types WHERE domain=?", (v,))
                if rep_to:
                    n = opt_replace(c, uses, v, rep_to)
                elif cat == "staff_role":          # 角色被刪除：從人員身上移除該角色
                    n = opt_replace(c, uses, v, None)
                total = sum(usage(v).values())
                audit(c, user, "刪除選單項目", label, "刪除「%s」；%s" % (
                    v, "已使用的 %d 筆改為「%s」" % (n, rep_to) if rep_to else "已使用的 %d 筆保留原值" % total))
                return self.send_json({"ok": True, "updated": n})

        if res == "users":
            if method == "GET":
                us = rows(c.execute("""SELECT id,email,name,dept,role,role_id,(SELECT name FROM roles WHERE id=users.role_id) AS role_name,
                                       status,perms,domain_perms,created_at,verified_at,
                                       approved_at,approved_by,last_login,locked_until,expires_at,must_change_pw,created_by,
                                       reset_requested_at FROM users ORDER BY
                                       CASE WHEN reset_requested_at IS NOT NULL THEN 0 ELSE 1 END,
                                       CASE status WHEN 'pending' THEN 0 WHEN 'unverified' THEN 1
                                       WHEN 'active' THEN 2 ELSE 3 END, id"""))
                for u in us:
                    u["perms"] = user_perms(u)
                    u["domain_perms"] = dom_scope(u)
                return self.send_json({"users": us, "pages": PAGES, "roles": self.role_list(c)})
            u = c.execute("SELECT * FROM users WHERE id=?", (rid,)).fetchone() if rid else None
            if not u:
                raise ApiError("找不到帳號", 404)
            if u["role"] == "admin" and user["role"] != "admin":
                raise ApiError("只有系統管理者可以修改系統管理者的帳號", 403)
            n_admin = c.execute("SELECT COUNT(*) FROM users WHERE role='admin' AND status='active'").fetchone()[0]
            if method == "PUT" and not sub:
                d = self.jbody()
                status = d.get("status") if d.get("status") in ("unverified", "pending", "active", "disabled", "rejected") else u["status"]
                new_rid = int(d.get("role_id") or 0) or u["role_id"]
                if u["id"] == user["id"] and new_rid != u["role_id"]:
                    raise ApiError("不能變更自己的角色")
                if u["id"] == user["id"] and status != "active":
                    raise ApiError("不能停用自己的帳號")
                rl = None
                if new_rid or status == "active":
                    rl = get_role(c, new_rid)
                    if new_rid != u["role_id"]:
                        assert_grant(c, user, rl)
                role = "admin" if rl and rl["sys"] == "admin" else "user"
                if u["role"] == "admin" and u["status"] == "active" and (role != "admin" or status != "active") and n_admin <= 1:
                    raise ApiError("系統至少需保留一位啟用中的管理者")
                exp = clean_expiry(d.get("expires_at")) if "expires_at" in d else u["expires_at"]
                if u["id"] == user["id"] and exp != u["expires_at"]:
                    raise ApiError("不能變更自己帳號的有效期限")
                if role == "admin" and status == "active" and exp and exp < today_str() and u["role"] == "admin" and n_admin <= 1:
                    raise ApiError("系統至少需保留一位有效的管理者")
                old_dp = dom_scope(dict(u, role="user"))
                dp = clean_dom_perms(d["domain_perms"]) if "domain_perms" in d else old_dp
                if user["role"] != "admin" and dp != old_dp and not dom_within(dp, dom_scope(user)):
                    raise ApiError("不能設定超過自己範圍的應用領域", 403)
                c.execute("UPDATE users SET domain_perms=? WHERE id=?", (json.dumps(dp, ensure_ascii=False), u["id"]))
                newly = status == "active" and u["status"] != "active"
                c.execute("UPDATE users SET expires_at=? WHERE id=?", (exp, u["id"]))
                c.execute("""UPDATE users SET name=?, dept=?, role_id=?, status=?,
                             approved_at=COALESCE(CASE WHEN ? THEN ? END, approved_at),
                             approved_by=COALESCE(CASE WHEN ? THEN ? END, approved_by) WHERE id=?""",
                          (txt(d.get("name")) or u["name"], txt(d.get("dept")), rl["id"] if rl else None, status,
                           newly, now(), newly, user["email"], u["id"]))
                role_sync(c)
                if status != "active":
                    end_sessions(c, "管理者停用帳號", user_id=u["id"])
                elif exp and exp < today_str():
                    end_sessions(c, "帳號到期", user_id=u["id"])
                if newly and u["status"] == "unverified":
                    c.execute("UPDATE users SET verified_at=? WHERE id=?", (now() + "（管理者確認）", u["id"]))
                st_name = {"unverified": "待 Email 驗證", "pending": "待授權", "active": "啟用", "disabled": "停用", "rejected": "已駁回"}
                audit(c, user, "授權開通" if newly else "設定帳號", u["email"], "角色：%s；狀態：%s；有效期限：%s；應用領域：%s" % (
                    rl["name"] if rl else "（未指定）", st_name[status], exp or "永久", "全部" if role == "admin" else dom_text(dp)))
                if newly:
                    notify_bg(smtp_conf(c), [u["email"]], "【業績管理系統】帳號已開通",
                              "您好：\n\n您申請的業績管理系統帳號（%s）已由管理者授權開通，請登入使用。%s" % (
                                  u["email"], "\n帳號有效期限至 %s。" % exp if exp else ""))
                return self.send_json({"ok": True})
            if method == "POST" and sub == "password":
                d = self.jbody()
                check_pw_rule(d.get("password"))
                must = 1 if d.get("must_change", True) else 0
                c.execute("UPDATE users SET pw_hash=?, failed=0, locked_until=NULL, must_change_pw=?, reset_requested_at=NULL WHERE id=?",
                          (hash_pw(d["password"]), must, u["id"]))
                end_sessions(c, "管理者重設密碼", user_id=u["id"])
                audit(c, user, "重設他人密碼", u["email"], "；".join(x for x in (
                    "處理密碼重設申請" if u["reset_requested_at"] else "", "下次登入須變更密碼" if must else "") if x))
                return self.send_json({"ok": True})
            if method == "POST" and sub == "reset-dismiss":
                c.execute("UPDATE users SET reset_requested_at=NULL WHERE id=?", (u["id"],))
                audit(c, user, "取消密碼重設申請", u["email"])
                return self.send_json({"ok": True})
            if method == "POST" and sub == "unlock":
                c.execute("UPDATE users SET failed=0, locked_until=NULL WHERE id=?", (u["id"],))
                audit(c, user, "解除鎖定", u["email"])
                return self.send_json({"ok": True})
            if method == "DELETE":
                if u["id"] == user["id"]:
                    raise ApiError("不能刪除自己的帳號")
                if u["role"] == "admin" and u["status"] == "active" and n_admin <= 1:
                    raise ApiError("系統至少需保留一位啟用中的管理者")
                end_sessions(c, "帳號刪除", user_id=u["id"])
                c.execute("DELETE FROM users WHERE id=?", (u["id"],))
                audit(c, user, "刪除帳號", u["email"])
                return self.send_json({"ok": True})

        if res == "roles":
            if method == "GET":
                return self.send_json({"roles": self.role_list(c), "pages": PAGES})
            d = self.jbody() if method in ("POST", "PUT") else {}
            r0 = c.execute("SELECT * FROM roles WHERE id=?", (rid,)).fetchone() if rid else None
            if rid and not r0:
                raise ApiError("找不到角色", 404)
            if r0 and r0["sys"] == "admin":
                raise ApiError("「%s」角色固定擁有全部權限，不能修改或刪除" % ROLE_ADMIN)
            if r0 and r0["id"] == user.get("role_id") and user["role"] != "admin":
                raise ApiError("不能修改或刪除自己所屬的角色", 403)
            if method in ("POST", "PUT"):
                name = txt(d.get("name"))
                if not name:
                    raise ApiError("請填寫角色名稱")
                if c.execute("SELECT 1 FROM roles WHERE name=? AND id<>?", (name, rid or -1)).fetchone():
                    raise ApiError("已有同名的角色")
                cp = clean_perms(d.get("perms") or {})
                if not any(cp[pg]["view"] for pg in PAGES if pg not in ADMIN_PAGES and pg != "trash"):
                    raise ApiError("角色至少要有一個主要頁面的「檢視」權限")
                if user["role"] != "admin" and not perms_within(cp, user_perms(user)):
                    raise ApiError("不能設定超過自己權限的角色", 403)
                pj = json.dumps(cp, ensure_ascii=False)
                if method == "POST" and not rid:
                    srt = (c.execute("SELECT MAX(sort) FROM roles").fetchone()[0] or 0) + 1
                    nid = c.execute("INSERT INTO roles(name, perms, note, sort, created_at, updated_at) VALUES(?,?,?,?,?,?)",
                                    (name, pj, txt(d.get("note")), srt, now(), now())).lastrowid
                    audit(c, user, "新增角色", name, "權限：%s" % perm_text(cp))
                    return self.send_json({"id": nid})
                if method == "PUT" and r0:
                    n = c.execute("SELECT COUNT(*) FROM users WHERE role_id=?", (rid,)).fetchone()[0]
                    c.execute("UPDATE roles SET name=?, perms=?, note=?, updated_at=? WHERE id=?", (name, pj, txt(d.get("note")), now(), rid))
                    role_sync(c, rid)
                    before = perm_text(role_perms(r0))
                    audit(c, user, "修改角色", name, "%s權限：%s → %s；套用帳號 %d 個" % (
                        "名稱：%s → %s；" % (r0["name"], name) if r0["name"] != name else "", before, perm_text(cp), n))
                    return self.send_json({"ok": True, "users": n})
            if method == "DELETE" and r0:
                n = c.execute("SELECT COUNT(*) FROM users WHERE role_id=?", (rid,)).fetchone()[0]
                if n:
                    raise ApiError("還有 %d 個帳號使用「%s」角色，請先將這些帳號改為其他角色再刪除" % (n, r0["name"]))
                c.execute("DELETE FROM roles WHERE id=?", (rid,))
                audit(c, user, "刪除角色", r0["name"])
                return self.send_json({"ok": True})
            raise ApiError("not found", 404)

        if res == "config":
            if method == "GET":
                conf = dict(smtp_conf(c))
                conf["password_set"] = bool(conf.pop("password", ""))
                return self.send_json({"smtp": conf, "allowed_domains": get_setting(c, "allowed_domains", []), "company": my_company(c),
                                       "idle_minutes": idle_minutes(c)})
            if method == "PUT":
                d = self.jbody()
                if "smtp" in d:
                    old = smtp_conf(c)
                    s = {k: txt(d["smtp"].get(k)) for k in ("host", "port", "security", "user", "from_addr", "from_name")}
                    s["password"] = d["smtp"].get("password") or old.get("password") or ""
                    if d["smtp"].get("clear_password"):
                        s["password"] = ""
                    set_setting(c, "smtp", s)
                    audit(c, user, "修改寄信設定", s.get("host") or "")
                if isinstance(d.get("company"), dict):
                    nm = txt(d["company"].get("name"))
                    if not nm:
                        raise ApiError("請填寫我方公司名稱")
                    co = {"name": nm, "tax_id": tax_id_check(d["company"].get("tax_id"), "我方公司") or ""}
                    old = my_company(c)
                    set_setting(c, "my_company", co)
                    audit(c, user, "修改我方公司", nm, "%s（%s）→ %s（%s）" % (old["name"], old["tax_id"] or "無統編", nm, co["tax_id"] or "無統編"))
                if "idle_minutes" in d:
                    try:
                        v = int(d["idle_minutes"])
                    except (TypeError, ValueError):
                        raise ApiError("閒置自動登出請填 0（不自動登出）或 5～720 分鐘")
                    if v != 0 and not 5 <= v <= 720:
                        raise ApiError("閒置自動登出請填 0（不自動登出）或 5～720 分鐘")
                    old = idle_minutes(c)
                    set_setting(c, "idle_minutes", v)
                    fm = lambda x: "%d 分鐘" % x if x else "不自動登出"
                    audit(c, user, "修改閒置自動登出", fm(v), "%s → %s" % (fm(old), fm(v)))
                if "allowed_domains" in d:
                    doms = [x.strip().lower().lstrip("@") for x in d["allowed_domains"] if x.strip()]
                    set_setting(c, "allowed_domains", doms)
                    audit(c, user, "修改允許申請網域", "、".join(doms))
                return self.send_json({"ok": True})
            if method == "POST" and sub is None and len(parts) > 1 and parts[1] == "test":
                to = norm_email(self.jbody().get("to"))
                try:
                    ok = send_mail(smtp_conf(c), to, "【業績管理系統】測試信", "寄信設定正常。")
                except Exception as e:
                    raise ApiError("寄送失敗：%s" % e)
                if not ok:
                    raise ApiError("尚未設定寄信伺服器")
                return self.send_json({"ok": True})

        if res == "audit" and method == "GET":
            return self.send_json(rows(c.execute("SELECT * FROM audit ORDER BY id DESC LIMIT 2000")))
        if res == "feedback":                            # 使用反饋總覽（v0.102）：可改狀態與處理資訊，不能改原始內容
            if method == "GET" and not rid:
                return self.send_json({"rows": fb_list(c), "status": list(FB_STATUS), "open": list(FB_OPEN), "limit": FB_LIMIT})
            if method == "PUT" and rid:
                d = self.jbody()
                if not isinstance(d, dict):
                    raise ApiError("資料格式錯誤")
                return self.send_json(fb_update(c, user, fb_get(c, "id", rid), d, user["name"] or user["email"]))
        if res == "backups":
            bid = rid
            if method == "GET" and len(parts) > 1 and parts[1] == "full":
                return self.backup_full(c, user)
            if method == "GET" and not bid:
                return self.send_json({"rows": rows(c.execute("SELECT id, created_at, note, size, summary FROM db_backups ORDER BY created_at DESC, id DESC")),
                                       "keep": BACKUP_KEEP, "cron": bool(CRON_SECRET), "last": get_setting(c, "backup_last"), "now": now()})
            if method == "GET" and bid:
                r = c.execute("SELECT id, created_at, data FROM db_backups WHERE id=?", (bid,)).fetchone()
                if not r:
                    raise ApiError("找不到這份備份", 404)
                b = bytes(r["data"])
                audit(c, user, "下載備份", r["created_at"], "%d KB" % max(1, len(b) // 1024))
                fn = "業績管理系統備份_%s.json.gz" % re.sub(r"[^0-9]", "", r["created_at"] or "")[:12]
                self.send_response(200)
                self.send_header("Content-Type", "application/gzip")
                self.send_header("Content-Disposition", "attachment; filename*=UTF-8''%s" % quote(fn))
                self.send_header("Content-Length", str(len(b)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(b)
                return
            if method == "POST" and not bid:
                c.commit()                                   # 先結束本次請求的交易，備份用自己的交易（SQLite 才不會互相鎖住）
                try:
                    new_id = backup_run("手動備份", user)
                except Exception as e:
                    print("[備份失敗] 手動備份：%r" % e)
                    raise ApiError("備份失敗：%s" % str(e)[:200], 500)
                return self.send_json({"ok": True, "id": new_id})
        raise ApiError("not found", 404)

    # ----- 業務資料
    def api_data(self, c, user, method, res, rid, sub, parts):
        need = lambda page, act="view": self.need(user, page, act)  # noqa: E731
        scope = dom_scope(user)
        ow, oa = dom_sql(c, scope)                                  # 訂單、收款（跟著所屬訂單）：依立案日期判斷年度
        aw, aa = dom_sql(c, scope, ycol="o.expected_month", src="opportunities o")          # 案源、進度紀錄：依預計簽約時間判斷年度

        if res == "track" and method == "POST":
            # 前端：切換頁面、開啟明細、每分鐘心跳（只更新最後活動時間）
            d = self.jbody()
            if d.get("action") in ("瀏覽頁面", "檢視明細", "簡報模式"):
                audit(c, user, d["action"], str(d.get("target") or "")[:100], str(d.get("detail") or "")[:200])
            return self.send_json({"ok": True})

        # ---------- 回收桶
        if res == "trash":
            need("trash")
            perms = user_perms(user)
            if method == "GET" and rid is None:
                trash_purge(c, user)
                out = []
                for r in c.execute("SELECT * FROM trash ORDER BY deleted_at DESC, id DESC").fetchall():
                    kname, page = TRASH_KINDS.get(r["kind"], (r["kind"], None))
                    nd = r["kind"] in TRASH_NODOM
                    if not page or not perms[page]["view"] or not (nd or dom_ok(scope, "view", r["domain"], c, r["sub_domain"], r["ydate"])):
                        continue
                    left = TRASH_DAYS - (datetime.datetime.now() - datetime.datetime.strptime(r["deleted_at"], "%Y-%m-%d %H:%M:%S")).days
                    dn = c.execute("SELECT name FROM users WHERE email=?", (r["deleted_by"],)).fetchone()
                    out.append({"id": r["id"], "kind": r["kind"], "kind_name": kname, "label": r["label"], "detail": r["detail"],
                                "domain": r["domain"], "sub_domain": r["sub_domain"], "deleted_by": r["deleted_by"],
                                "deleted_by_name": dn["name"] if dn else "", "deleted_at": r["deleted_at"], "days_left": max(0, left),
                                "can_restore": bool(perms[page]["delete"] and (nd or dom_ok(scope, "edit", r["domain"], c, r["sub_domain"], r["ydate"])))})
                return self.send_json({"rows": out, "days": TRASH_DAYS, "can_purge": bool(perms["trash"]["edit"])})
            t = c.execute("SELECT * FROM trash WHERE id=?", (rid,)).fetchone() if rid else None
            if not t:
                raise ApiError("回收桶中找不到這筆資料（可能已還原或永久刪除）", 404)
            kname, page = TRASH_KINDS[t["kind"]]
            need(page)
            nd = t["kind"] in TRASH_NODOM
            if not nd:
                need_dom(scope, t["domain"], "view", c, t["sub_domain"], t["ydate"])
            if method == "POST" and sub == "restore":
                need(page, "delete")
                if not nd:
                    need_dom(scope, t["domain"], "edit", c, t["sub_domain"], t["ydate"])
                return self.send_json(self.trash_restore(c, user, t))
            if method == "DELETE":
                need("trash", "edit")
                trash_files_cleanup(t, c)
                c.execute("DELETE FROM trash WHERE id=?", (t["id"],))
                audit(c, user, "永久刪除", "%s｜%s" % (kname, t["label"] or ""), "自回收桶永久刪除")
                return self.send_json({"ok": True})
            raise ApiError("not found", 404)

        # ---------- 更新歷程（資料明細頁）
        if res == "history" and method == "GET" and len(parts) > 2 and parts[1] == "pm_projects":
            need("pm_projects")
            hid = int(parts[2]) if parts[2].isdigit() else 0
            p = c.execute("SELECT * FROM pm_projects WHERE id=?", (hid,)).fetchone()
            if not p or not pm_can_see(c, user, scope, p):
                raise ApiError("找不到這筆資料", 404)
            out = rows(c.execute("""SELECT a.at, a.user_email, u.name AS user_name, a.action, a.target, a.detail, a.rec_kind, a.changes
                                    FROM audit a LEFT JOIN users u ON u.email=a.user_email
                                    WHERE (a.rec_kind='pm_projects' AND a.rec_id=?) OR (a.rec_kind IN ('pm_checks','pm_members') AND a.rec_parent=?)
                                    ORDER BY a.id DESC LIMIT 500""", (hid, hid)))
            for x in out:
                x["changes"] = json.loads(x["changes"]) if x["changes"] else []
            return self.send_json({"rows": hist_names(c, out)})
        if res == "history" and method == "GET" and len(parts) > 2 and parts[1] == "feedback":      # 使用反饋（僅限系統管理者）
            if user["role"] != "admin":
                raise ApiError("僅限系統管理者", 403)
            hid = int(parts[2]) if parts[2].isdigit() else 0
            fb_get(c, "id", hid)
            out = rows(c.execute("""SELECT a.at, a.user_email, u.name AS user_name, a.action, a.target, a.detail, a.rec_kind, a.changes
                                    FROM audit a LEFT JOIN users u ON u.email=a.user_email
                                    WHERE a.rec_kind='feedback' AND a.rec_id=? ORDER BY a.id DESC LIMIT 500""", (hid,)))
            for x in out:
                x["changes"] = json.loads(x["changes"]) if x["changes"] else []
            return self.send_json({"rows": hist_names(c, out)})
        if res == "history" and method == "GET" and len(parts) > 2 and parts[1] == "pm_contracts":
            need("pm_contracts")
            hid = int(parts[2]) if parts[2].isdigit() else 0
            if not c.execute("SELECT 1 FROM pm_contracts WHERE id=?", (hid,)).fetchone():
                raise ApiError("找不到這筆資料", 404)
            out = rows(c.execute("""SELECT a.at, a.user_email, u.name AS user_name, a.action, a.target, a.detail, a.rec_kind, a.changes
                                    FROM audit a LEFT JOIN users u ON u.email=a.user_email
                                    WHERE (a.rec_kind='pm_contracts' AND a.rec_id=?) OR (a.rec_kind IN ('pm_ct_logs','pm_ct_files') AND a.rec_parent=?)
                                    ORDER BY a.id DESC LIMIT 500""", (hid, hid)))
            for x in out:
                x["changes"] = json.loads(x["changes"]) if x["changes"] else []
            return self.send_json({"rows": hist_names(c, out)})
        if res == "history" and method == "GET" and len(parts) > 2 and parts[1] in ("orders", "payments", "opportunities"):
            kind, hid = parts[1], int(parts[2]) if parts[2].isdigit() else 0
            if kind == "orders":
                need("orders")
                r = c.execute("SELECT domain, sub_domain, open_date AS y FROM orders WHERE id=?", (hid,)).fetchone()
                cond, args = "(rec_kind='orders' AND rec_id=?) OR (rec_kind='payments' AND rec_parent=?)", (hid, hid)
            elif kind == "payments":
                need("payments")
                r = c.execute("""SELECT o.domain, o.sub_domain, o.open_date AS y FROM payments p JOIN orders o ON o.id=p.order_id
                                 WHERE p.id=?""", (hid,)).fetchone()
                cond, args = "rec_kind='payments' AND rec_id=?", (hid,)
            else:
                need("opps")
                r = c.execute("SELECT domain, sub_domain, expected_month AS y FROM opportunities WHERE id=?", (hid,)).fetchone()
                cond, args = "(rec_kind='opportunities' AND rec_id=?) OR (rec_kind='opp_logs' AND rec_parent=?)", (hid, hid)
            if not r:
                raise ApiError("找不到這筆資料", 404)
            need_dom(scope, r["domain"], "view", c, r["sub_domain"], r["y"])
            out = rows(c.execute("""SELECT a.at, a.user_email, u.name AS user_name, a.action, a.target, a.detail, a.rec_kind, a.changes
                                    FROM audit a LEFT JOIN users u ON u.email=a.user_email WHERE %s ORDER BY a.id DESC LIMIT 500""" % cond, args))
            for x in out:
                x["changes"] = json.loads(x["changes"]) if x["changes"] else []
            return self.send_json({"rows": hist_names(c, out)})

        if res == "logs" and method == "GET":
            need("logs")
            q = self.query
            dfrom = (q.get("from") or (datetime.date.today() - datetime.timedelta(days=30)).isoformat())[:10]
            dto = (q.get("to") or today_str())[:10] + " 23:59:59"
            kind = parts[1] if len(parts) > 1 else ""
            if kind == "sessions":
                out = rows(c.execute("""SELECT l.*, u.name, u.dept, (SELECT name FROM roles WHERE id=u.role_id) AS role_name,
                        EXISTS(SELECT 1 FROM sessions s WHERE s.log_id=l.id AND s.expires>?) AS active
                        FROM session_log l LEFT JOIN users u ON u.id=l.user_id
                        WHERE l.login_at BETWEEN ? AND ? ORDER BY l.login_at DESC, l.id DESC LIMIT 50000""", (now(), dfrom, dto)))
                return self.send_json({"rows": out, "now": now(), "active_minutes": ACTIVE_MINUTES})
            if kind == "events":
                out = rows(c.execute("""SELECT a.*, u.name, u.dept, (SELECT name FROM roles WHERE id=u.role_id) AS role_name, l.login_at AS session_login, l.ua
                        FROM audit a LEFT JOIN users u ON u.email=a.user_email
                        LEFT JOIN session_log l ON l.id=a.session_id
                        WHERE a.at BETWEEN ? AND ? ORDER BY a.id DESC LIMIT 100000""", (dfrom, dto)))
                return self.send_json({"rows": out, "now": now()})

        if res == "dashboard" and method == "GET":
            # 看板只回傳計算所需欄位，不含客戶名稱等明細（簽約或營收看板任一可檢視即可）
            if not (user_perms(user)["dashboard"]["view"] or user_perms(user)["revenue"]["view"]):
                need("dashboard")
            # 只能看部分應用領域時：全公司目標改為可看領域的目標合計
            dw, da = dom_sql(c, scope, dcol="domain", scol="sub_domain", ycol="year", src="domain_targets")
            if scope["view"] == "*":
                tg = rows(c.execute("SELECT * FROM targets"))
            else:
                tg = rows(c.execute("""SELECT year, month, SUM(sign_target) AS sign_target, SUM(revenue_target) AS revenue_target
                                       FROM domain_targets WHERE %s GROUP BY year, month""" % dw, da))
            return self.send_json({
                "orders": rows(c.execute("""SELECT id, open_date, amount, order_type, domain, sub_domain, project_no, customer, project_name, sales
                                           FROM orders o WHERE """ + ow, oa)),
                "payments": rows(c.execute("""SELECT p.id, p.order_id, p.pay_date, p.amount, p.invoice_no, p.note
                                             FROM payments p JOIN orders o ON o.id=p.order_id WHERE """ + ow, oa)),
                "opps": rows(c.execute("""SELECT id, expected_month, est_amount, probability, converted_order_id,
                                          order_type, domain, sub_domain, affiliate, affiliate_name, status, customer, content,
                                          owner, stage, lead_unit, status_note, site_location, case_type, case_status, conv_status FROM opportunities o WHERE """ + aw, aa)),
                "targets": tg, "scoped": scope["view"] != "*",
                "domain_targets": rows(c.execute("SELECT * FROM domain_targets WHERE " + dw, da)),
                "options": self.options(c)})

        if res == "staff" and method == "GET":
            out = rows(c.execute("SELECT id, name_zh, name_en, dept, title, status FROM staff ORDER BY dept, name_zh"))
            return self.send_json(out)

        if res == "order-list" and method == "GET":
            # 收款明細選擇訂單用的精簡清單
            if not (user_perms(user)["payments"]["view"] or user_perms(user)["orders"]["view"]):
                raise ApiError("您沒有此功能的權限", 403)
            return self.send_json(rows(c.execute(
                "SELECT id, project_no, customer, project_name, amount, collected, domain, sub_domain, open_date FROM orders o WHERE %s ORDER BY project_no" % ow, oa)))

        if res == "options" and method == "GET":
            return self.send_json(self.options(c))
        if res == "options" and method == "PUT":
            need("settings", "edit")
            for cat, vals in self.jbody().items():
                if cat not in DEFAULT_OPTIONS or cat in ADMIN_OPTIONS:
                    continue                      # 訂單類型、應用領域改由管理後台維護
                c.execute("DELETE FROM options WHERE category=?", (cat,))
                seen = []
                for v in vals:
                    v = str(v).strip()
                    if v and v not in seen:
                        seen.append(v)
                for i, v in enumerate(seen):
                    c.execute("INSERT INTO options VALUES(?,?,?)", (cat, v, i))
            audit(c, user, "修改下拉選單")
            return self.send_json({"ok": True})

        if res == "targets" and len(parts) > 1 and parts[1] == "domains":
            if method == "GET":
                need("settings")
                return self.send_json(rows(c.execute("SELECT * FROM domain_targets ORDER BY year, domain, sub_domain, month")))
            if method == "PUT":
                need("settings", "edit")
                d = self.jbody()
                year = int(d["year"])
                for dom in d.get("domains") or []:
                    need_dom(scope, dom["domain"], "edit", c, txt(dom.get("sub_domain")), year)
                    for t in dom["months"]:
                        c.execute("""INSERT OR REPLACE INTO domain_targets(year, domain, sub_domain, month, sign_target, revenue_target)
                                     VALUES(?,?,?,?,?,?)""", (year, dom["domain"], txt(dom.get("sub_domain")) or "", int(t["month"]),
                                                             num(t.get("sign_target")) or 0, num(t.get("revenue_target")) or 0))
                synced = []
                if d.get("sync_company") and scope["edit"] == "*":
                    # 全公司目標＝各應用領域（含第2階）合計；該類目標完全沒有領域目標時保留原全公司目標
                    for k, lb in (("sign_target", "簽約"), ("revenue_target", "營收")):
                        sums = {r[0]: r[1] for r in c.execute("SELECT month, SUM(%s) FROM domain_targets WHERE year=? GROUP BY month" % k, (year,))}
                        if not any(sums.values()):
                            continue
                        for m in range(1, 13):
                            c.execute("INSERT OR IGNORE INTO targets(year, month, sign_target, revenue_target) VALUES(?,?,0,0)", (year, m))
                            c.execute("UPDATE targets SET %s=? WHERE year=? AND month=?" % k, (sums.get(m) or 0, year, m))
                        synced.append("%s %s" % (lb, "{:,.0f}".format(sum(v or 0 for v in sums.values()))))
                audit(c, user, "修改目標", "%d 應用領域目標" % year, ("全公司目標同步為各領域合計：" + "、".join(synced)) if synced else "")
                return self.send_json({"ok": True, "synced": synced})

        if res == "targets" and len(parts) > 1 and parts[1] == "import" and method == "POST":
            need("settings", "edit")
            data = self.body()
            add = parse_qs(urlparse(self.path).query).get("add_subs") == ["1"]
            if add:
                need("adm_options", "edit")
            r = import_targets(c, data, add)
            if r["added_subs"]:
                audit(c, user, "新增選單項目", "應用領域第2階", "匯入目標時新增：" + "、".join(r["added_subs"]))
            audit(c, user, "匯入 Excel", "目標與設定", "寫入 %d 個月份目標；%s" % (r["cells"], "、".join("%s 年" % y for y in r["years"])))
            return self.send_json(r)

        if res == "targets" and len(parts) > 1 and parts[1] == "export" and method == "GET":
            need("settings")
            year = int(self.query.get("year") or datetime.date.today().year)
            comp = {r["month"]: r for r in c.execute("SELECT * FROM targets WHERE year=?", (year,))}
            dom = {(r["domain"], r["sub_domain"], r["month"]): r for r in c.execute("SELECT * FROM domain_targets WHERE year=?", (year,))}
            tree = domain_tree(c)
            keys = []
            for dn, subs in tree.items():
                has = lambda dn, sv: any(k[0] == dn and k[1] == sv for k in dom)  # noqa: E731
                if not subs or has(dn, ""):
                    keys.append((dn, ""))
                keys += [(dn, sv) for sv in subs]
            keys += sorted({(k[0], k[1]) for k in dom} - set(keys))
            data = []
            for m in range(1, 13):
                r = comp.get(m)
                data.append([year, m, "全公司", None, r["sign_target"] if r else 0, r["revenue_target"] if r else 0])
            for dn, sv in keys:
                for m in range(1, 13):
                    r = dom.get((dn, sv, m))
                    data.append([year, m, dn, sv or None, r["sign_target"] if r else 0, r["revenue_target"] if r else 0])
            cols = [{"t": "年度"}, {"t": "月份", "type": "int"}, {"t": "應用領域"}, {"t": "第2階"}, {"t": "簽約目標", "type": "money"}, {"t": "營收目標", "type": "money"}]
            fmt = "csv" if self.query.get("fmt") == "csv" else "xlsx"
            if fmt == "xlsx":
                yt = domain_tree_year(c, year)
                with_lists(cols, {"年度": list(range(year - 1, year + 3)), "月份": list(range(1, 13)) + ["全年"],
                                  "應用領域": ["全公司"] + list(yt), "第2階": {"dep": "應用領域", "map": yt}})
            b = build_csv(cols, data) if fmt == "csv" else build_xlsx("目標", cols, data, title="%d 年目標（應用領域「全公司」＝公司總目標；金額單位：元）" % year)
            audit(c, user, "匯出 CSV" if fmt == "csv" else "匯出 Excel", "目標與設定", "%d 年目標" % year)
            return send_file_bytes(self, b, fmt)

        if res == "targets":
            if method == "GET":
                need("settings")
                return self.send_json(rows(c.execute("SELECT * FROM targets ORDER BY year, month")))
            if method == "PUT":
                need("settings", "edit")
                d = self.jbody()
                for t in d["months"]:
                    c.execute("INSERT OR REPLACE INTO targets VALUES(?,?,?,?)",
                              (int(d["year"]), int(t["month"]), num(t.get("sign_target")) or 0, num(t.get("revenue_target")) or 0))
                audit(c, user, "修改目標", str(d["year"]))
                return self.send_json({"ok": True})

        if res == "batch" and method == "POST" and len(parts) > 1:
            return self.send_json(batch_run(c, user, scope, parts[1], self.jbody(), need))

        if res == "orders":
            if method == "GET" and rid is None:
                need("orders")
                return self.send_json(rows(c.execute("SELECT * FROM orders o WHERE %s ORDER BY open_date DESC, id DESC" % ow, oa)))
            old_o = c.execute("SELECT * FROM orders WHERE id=?", (rid,)).fetchone() if rid else None
            if rid and old_o:
                need_dom(scope, old_o["domain"], "view" if method == "GET" else "edit", c, old_o["sub_domain"], old_o["open_date"])
            if method == "POST" and rid is None:
                need("orders", "create")
                o = fix_dom(c, clean_order(self.jbody()))
                need_dom(scope, o["domain"], "edit", c, o["sub_domain"], o["open_date"])
                check_order(c, o)
                oid = insert(c, "orders", EDIT_FIELDS, o)
                sync_collected(c, oid)
                audit(c, user, "新增訂單", o["project_no"], rec=("orders", oid), changes=chg_snapshot(EDIT_FIELDS, o))
                return self.send_json({"id": oid})
            if method == "PUT" and rid:
                need("orders", "edit")
                if not old_o:
                    raise ApiError("找不到此訂單", 404)
                o = fix_dom(c, clean_order(self.jbody()))
                need_dom(scope, o["domain"], "edit", c, o["sub_domain"], o["open_date"])
                check_order(c, o, rid)
                update(c, "orders", EDIT_FIELDS, o, rid)
                sync_collected(c, rid)
                ch = chg_list(EDIT_FIELDS, dict(old_o), o)
                audit(c, user, "修改訂單", o["project_no"], "；".join("%s：%s → %s" % (x["label"], x["old"], x["new"]) for x in ch),
                      rec=("orders", rid), changes=ch)
                return self.send_json({"ok": True})
            if method == "DELETE" and rid:
                need("orders", "delete")
                if not old_o:
                    raise ApiError("找不到此訂單", 404)
                pays = rows(c.execute("SELECT * FROM payments WHERE order_id=?", (rid,)))
                n = len(pays)
                if n:
                    self.need(user, "payments", "delete")
                linked = [r["id"] for r in c.execute("SELECT id FROM opportunities WHERE converted_order_id=?", (rid,))]
                trash_put(c, user, "orders", rid, "%s｜%s｜%s" % (old_o["project_no"] or "—", old_o["customer"] or "", old_o["project_name"] or ""),
                          "金額 %s；收款 %d 筆" % (fmt_num(old_o["amount"]), n), {"row": dict(old_o), "payments": pays, "opps": linked},
                          old_o["domain"], old_o["sub_domain"], old_o["open_date"])
                c.execute("UPDATE opportunities SET converted_order_id=NULL, conv_status=NULL WHERE converted_order_id=?", (rid,))
                c.execute("DELETE FROM payments WHERE order_id=?", (rid,))
                c.execute("DELETE FROM orders WHERE id=?", (rid,))
                audit(c, user, "刪除訂單", old_o["project_no"] or str(rid), "連同收款 %d 筆；移到回收桶" % n, rec=("orders", rid))
                return self.send_json({"ok": True})

        if res == "payments":
            if method == "GET" and rid is None:
                need("payments")
                return self.send_json(rows(c.execute("""SELECT p.*, o.project_no, o.customer, o.project_name, o.domain
                    FROM payments p JOIN orders o ON o.id=p.order_id WHERE %s ORDER BY p.pay_date DESC, p.id DESC""" % ow, oa)))
            if method in ("POST", "PUT"):
                need("payments", "create" if method == "POST" else "edit")
                o = clean_payment(self.jbody())
                od = c.execute("SELECT project_no, domain, sub_domain, open_date FROM orders WHERE id=?", (o["order_id"],)).fetchone()
                if not od:
                    raise ApiError("對應的訂單不存在")
                need_dom(scope, od["domain"], "edit", c, od["sub_domain"], od["open_date"])
                if method == "PUT" and rid:
                    po = c.execute("SELECT o.domain, o.sub_domain, o.open_date FROM payments p JOIN orders o ON o.id=p.order_id WHERE p.id=?", (rid,)).fetchone()
                    if po:
                        need_dom(scope, po["domain"], "edit", c, po["sub_domain"], po["open_date"])
                old = None
                if method == "POST" and rid is None:
                    pid = insert(c, "payments", PAY_FIELDS, o)
                elif method == "PUT" and rid:
                    old = c.execute("SELECT * FROM payments WHERE id=?", (rid,)).fetchone()
                    if not old:
                        raise ApiError("找不到此筆收款", 404)
                    update(c, "payments", PAY_FIELDS, o, rid)
                    sync_collected(c, old["order_id"])
                    pid = rid
                else:
                    raise ApiError("not found", 404)
                sync_collected(c, o["order_id"])
                pf = [k for k in PAY_FIELDS if k != "order_id"]
                ch = chg_list(pf, dict(old), o) if old else chg_snapshot(pf, o)
                if old and old["order_id"] != o["order_id"]:
                    on = c.execute("SELECT project_no FROM orders WHERE id=?", (old["order_id"],)).fetchone()
                    ch.insert(0, {"label": "所屬訂單", "old": on["project_no"] if on else str(old["order_id"]), "new": od["project_no"]})
                audit(c, user, "新增收款" if method == "POST" else "修改收款", od["project_no"],
                      "%s %s" % (o["pay_date"], o["amount"]), rec=("payments", pid, o["order_id"]), changes=ch)
                return self.send_json({"id": pid})
            if method == "DELETE" and rid:
                need("payments", "delete")
                old = c.execute("SELECT p.*, o.project_no, o.domain, o.sub_domain, o.open_date FROM payments p JOIN orders o ON o.id=p.order_id WHERE p.id=?", (rid,)).fetchone()
                if not old:
                    raise ApiError("找不到此筆收款", 404)
                need_dom(scope, old["domain"], "edit", c, old["sub_domain"], old["open_date"])
                row = dict(c.execute("SELECT * FROM payments WHERE id=?", (rid,)).fetchone())
                trash_put(c, user, "payments", rid, "%s｜%s｜%s" % (old["project_no"] or "—", old["pay_date"] or "", fmt_num(old["amount"])),
                          "發票 %s" % (old["invoice_no"] or "—"), {"row": row}, old["domain"], old["sub_domain"], old["open_date"])
                c.execute("DELETE FROM payments WHERE id=?", (rid,))
                sync_collected(c, old["order_id"])
                audit(c, user, "刪除收款", old["project_no"], "%s %s；移到回收桶" % (old["pay_date"], old["amount"]),
                      rec=("payments", rid, old["order_id"]))
                return self.send_json({"ok": True})

        if res == "opportunities":
            if method == "GET" and rid is None:
                need("opps")
                return self.send_json(rows(c.execute("""SELECT o.*,
                    (SELECT COUNT(*) FROM opp_logs l WHERE l.opp_id=o.id) AS log_count,
                    (SELECT log_date FROM opp_logs l WHERE l.opp_id=o.id ORDER BY log_date DESC, id DESC LIMIT 1) AS last_log_date,
                    (SELECT content FROM opp_logs l WHERE l.opp_id=o.id ORDER BY log_date DESC, id DESC LIMIT 1) AS last_log
                    FROM opportunities o WHERE %s ORDER BY expected_month, id""" % aw, aa)))
            old_p = c.execute("SELECT * FROM opportunities WHERE id=?", (rid,)).fetchone() if rid else None
            if rid and not old_p:
                raise ApiError("找不到此案源", 404)
            if old_p:
                need_dom(scope, old_p["domain"], "view" if method == "GET" else "edit", c, old_p["sub_domain"], old_p["expected_month"])
            if method == "GET" and rid and sub == "logs":
                need("opps")
                return self.send_json(rows(c.execute("SELECT * FROM opp_logs WHERE opp_id=? ORDER BY log_date DESC, id DESC", (rid,))))
            if method == "POST" and rid and sub == "logs":
                need("opps", "edit")
                lg = clean_log(self.jbody())
                lid = c.execute("""INSERT INTO opp_logs(opp_id, log_date, content, next_action, author, author_email, created_at, updated_at)
                                   VALUES(?,?,?,?,?,?,?,?)""", (rid, lg["log_date"], lg["content"], lg["next_action"],
                                                               user["name"] or user["email"], user["email"], now(), now())).lastrowid
                c.execute("UPDATE opportunities SET updated_at=? WHERE id=?", (now(), rid))
                audit(c, user, "新增進度紀錄", old_p["customer"] or "", "%s %s" % (lg["log_date"], lg["content"][:80]),
                      rec=("opp_logs", lid, rid), changes=chg_snapshot(LOG_FIELDS, lg))
                return self.send_json({"id": lid})
            if method == "POST" and rid is None:
                need("opps", "create")
                body = self.jbody()
                o = opp_def(c, fix_dom(c, clean_opp(body)))
                need_dom(scope, o["domain"], "edit", c, o["sub_domain"], o["expected_month"])
                fl = body.get("first_log") if isinstance(body.get("first_log"), dict) else None
                lg = clean_log(fl) if fl and txt(fl.get("content")) else None      # 新增案源時一併填寫的第一筆處理進度紀錄
                oid = insert(c, "opportunities", OPP_FIELDS, o)
                audit(c, user, "新增機會案源", o["customer"] or "", o["content"] or "", rec=("opportunities", oid),
                      changes=chg_snapshot(OPP_FIELDS, o))
                if lg:
                    lid = c.execute("""INSERT INTO opp_logs(opp_id, log_date, content, next_action, author, author_email, created_at, updated_at)
                                 VALUES(?,?,?,?,?,?,?,?)""", (oid, lg["log_date"], lg["content"], lg["next_action"],
                                                             user["name"] or user["email"], user["email"], now(), now())).lastrowid
                    audit(c, user, "新增進度紀錄", o["customer"] or "", "%s %s" % (lg["log_date"], lg["content"][:80]),
                          rec=("opp_logs", lid, oid), changes=chg_snapshot(LOG_FIELDS, lg))
                return self.send_json({"id": oid})
            if method == "PUT" and rid and not sub:
                need("opps", "edit")
                o = opp_def(c, fix_dom(c, clean_opp(self.jbody())))
                need_dom(scope, o["domain"], "edit", c, o["sub_domain"], o["expected_month"])
                if old_p and old_p["converted_order_id"]:      # 由系統轉入的訂單仍存在時，固定為已轉訂單
                    o["conv_status"] = CONV_DONE
                update(c, "opportunities", OPP_FIELDS, o, rid)
                ch = chg_list(OPP_FIELDS, dict(old_p), o)
                audit(c, user, "修改機會案源", o["customer"] or "", "；".join("%s：%s → %s" % (x["label"], x["old"], x["new"]) for x in ch)
                      or (o["content"] or ""), rec=("opportunities", rid), changes=ch)
                return self.send_json({"ok": True})
            if method == "DELETE" and rid:
                need("opps", "delete")
                logs = rows(c.execute("SELECT * FROM opp_logs WHERE opp_id=?", (rid,)))
                trash_put(c, user, "opportunities", rid, "%s｜%s" % (old_p["customer"] or "—", (old_p["content"] or "")[:40]),
                          "預估 %s；進度紀錄 %d 筆" % (fmt_num(old_p["est_amount"]), len(logs)), {"row": dict(old_p), "logs": logs},
                          old_p["domain"], old_p["sub_domain"], old_p["expected_month"])
                c.execute("DELETE FROM opp_logs WHERE opp_id=?", (rid,))
                c.execute("DELETE FROM opportunities WHERE id=?", (rid,))
                audit(c, user, "刪除機會案源", old_p["customer"] or "", "%s；移到回收桶" % (old_p["content"] or ""), rec=("opportunities", rid))
                return self.send_json({"ok": True})
            if method == "POST" and rid and sub == "convert":
                need("opps", "edit")
                need("orders", "create")
                o = fix_dom(c, clean_order(self.jbody()))
                need_dom(scope, o["domain"], "edit", c, o["sub_domain"], o["open_date"])
                check_order(c, o)
                oid = insert(c, "orders", EDIT_FIELDS, o, {"source_opp_id": rid})
                sync_collected(c, oid)
                c.execute("UPDATE opportunities SET converted_order_id=?, conv_status='已轉訂單', stage=?, probability=1, status='進行中', updated_at=? WHERE id=?",
                          (oid, "100% 報價單/合約簽回", now(), rid))
                new_p = dict(c.execute("SELECT * FROM opportunities WHERE id=?", (rid,)).fetchone())
                audit(c, user, "案源轉訂單", o["project_no"], rec=("opportunities", rid), changes=chg_list(OPP_FIELDS, dict(old_p), new_p))
                audit(c, user, "新增訂單", o["project_no"], "由機會案源轉入", rec=("orders", oid), changes=chg_snapshot(EDIT_FIELDS, o))
                return self.send_json({"id": oid})

        # ---------- 機會案源處理進度紀錄
        if res == "opp-logs":
            if method == "GET" and rid is None:
                need("opps")
                return self.send_json(rows(c.execute("""SELECT l.*, o.domain, o.sub_domain, o.customer, o.content AS opp_content,
                    o.owner, o.stage, o.status, o.case_status, o.expected_month, o.est_amount, o.probability, o.converted_order_id, o.conv_status
                    FROM opp_logs l JOIN opportunities o ON o.id=l.opp_id WHERE %s ORDER BY l.log_date DESC, l.id DESC""" % aw, aa)))
            lg0 = c.execute("""SELECT l.*, o.domain, o.sub_domain, o.expected_month, o.customer FROM opp_logs l JOIN opportunities o ON o.id=l.opp_id
                               WHERE l.id=?""", (rid,)).fetchone() if rid else None
            if not lg0:
                raise ApiError("找不到此筆紀錄", 404)
            need("opps", "edit")
            need_dom(scope, lg0["domain"], "edit", c, lg0["sub_domain"], lg0["expected_month"])
            if user["role"] != "admin" and lg0["author_email"] != user["email"]:
                raise ApiError("只能修改或刪除自己建立的進度紀錄（管理者除外）", 403)
            if method == "PUT":
                lg = clean_log(self.jbody())
                c.execute("UPDATE opp_logs SET log_date=?, content=?, next_action=?, updated_at=? WHERE id=?",
                          (lg["log_date"], lg["content"], lg["next_action"], now(), rid))
                audit(c, user, "修改進度紀錄", lg0["customer"] or "", "%s %s" % (lg["log_date"], lg["content"][:80]),
                      rec=("opp_logs", rid, lg0["opp_id"]), changes=chg_list(LOG_FIELDS, dict(lg0), lg))
                return self.send_json({"ok": True})
            if method == "DELETE":
                row = dict(c.execute("SELECT * FROM opp_logs WHERE id=?", (rid,)).fetchone())
                trash_put(c, user, "opp_logs", rid, "%s｜%s" % (lg0["customer"] or "—", lg0["log_date"] or ""),
                          (lg0["content"] or "")[:60], {"row": row}, lg0["domain"], lg0["sub_domain"], lg0["expected_month"])
                c.execute("DELETE FROM opp_logs WHERE id=?", (rid,))
                audit(c, user, "刪除進度紀錄", lg0["customer"] or "", "%s %s；移到回收桶" % (lg0["log_date"], (lg0["content"] or "")[:80]),
                      rec=("opp_logs", rid, lg0["opp_id"]))
                return self.send_json({"ok": True})

        # ---------- 資料轉換
        if res == "convert":
            need("convert")
            act = parts[1] if len(parts) > 1 else ""
            if act == "parse" and method == "POST":           # 上傳檔案或貼上表格（純文字，Tab 分隔）
                return self.send_json(conv_source(self.body(), self.query.get("sheet")))
            if act == "gsheet" and method == "POST":
                d = self.jbody()
                try:
                    data = gsheet_fetch(d.get("url"))
                except GsheetError as e:
                    return self.send_json({"error": str(e), "gs_error": e.kind}, 400)
                return self.send_json(conv_source(data, d.get("sheet")))
            if act == "meta" and method == "GET":
                kind = self.query.get("kind")
                if kind not in CONV_KINDS:
                    raise ApiError("目標資料不正確")
                return self.send_json(conv_meta(c, kind))
            if act == "templates":
                tid = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else None
                if method == "GET":
                    out = rows(c.execute("SELECT * FROM conv_templates ORDER BY kind, name"))
                    for t in out:
                        t["cfg"], t["src_headers"] = json.loads(t["cfg"] or "{}"), json.loads(t["src_headers"] or "[]")
                    return self.send_json(out)
                need("convert", "edit")
                if method == "DELETE" and tid:
                    t = c.execute("SELECT name FROM conv_templates WHERE id=?", (tid,)).fetchone()
                    if not t:
                        raise ApiError("範本不存在", 404)
                    c.execute("DELETE FROM conv_templates WHERE id=?", (tid,))
                    audit(c, user, "刪除轉換範本", t["name"])
                    return self.send_json({"ok": True})
                d = self.jbody()
                name, kind, cfg, src = conv_tpl_clean(d)
                if c.execute("SELECT 1 FROM conv_templates WHERE name=? AND id<>?", (name, tid or -1)).fetchone():
                    raise ApiError("已有同名的範本「%s」" % name)
                who = user["name"] or user["email"]
                if method == "POST":
                    tid = c.execute("""INSERT INTO conv_templates(name,kind,cfg,src_headers,created_by,updated_by,created_at,updated_at)
                                       VALUES(?,?,?,?,?,?,?,?)""", (name, kind, cfg, src, who, who, now(), now())).lastrowid
                    audit(c, user, "新增轉換範本", name, PAGE_NAMES[kind])
                    return self.send_json({"id": tid})
                if method == "PUT" and tid:
                    if not c.execute("SELECT 1 FROM conv_templates WHERE id=?", (tid,)).fetchone():
                        raise ApiError("範本不存在", 404)
                    c.execute("UPDATE conv_templates SET name=?, kind=?, cfg=?, src_headers=?, updated_by=?, updated_at=? WHERE id=?",
                              (name, kind, cfg, src, who, now(), tid))
                    audit(c, user, "修改轉換範本", name, PAGE_NAMES[kind])
                    return self.send_json({"id": tid})
            if act in ("run", "export") and method == "POST":
                d = self.jbody()
                kind, cfg = d.get("kind"), d.get("cfg") or {}
                if kind not in CONV_KINDS:
                    raise ApiError("目標資料不正確")
                header, src = d.get("header") or [], d.get("rows") or []
                if not isinstance(header, list) or not isinstance(src, list):
                    raise ApiError("資料格式錯誤")
                titles, out, lns = conv_apply(kind, header, src, cfg, int(d.get("first_ln") or 2))
                tname = txt(d.get("template")) or "未使用範本"
                if act == "export":
                    cols = with_lists([{"t": t, "type": "money" if t in CONV_MONEY else "text"} for t in titles], menu_lists(c), skip=("專案編號",))
                    audit(c, user, "資料轉換匯出 Excel", PAGE_NAMES[kind], "%d 筆（範本：%s）" % (len(out), tname))
                    return send_file_bytes(self, build_xlsx(TEMPLATES[kind][0], cols, out), "xlsx")
                need(kind, "create")
                up = conv_upsert(cfg, kind)
                if up:
                    need(kind, "edit")
                dry = bool(d.get("dry"))
                r = import_rows(c, kind, scope=dom_scope(user), table=[titles] + out, lns=lns, upsert=up, user=user, dup_opps=True)
                r["titles"], r["total"] = titles, len(out)
                if dry:
                    r["preview"] = [dict(ln=ln, v=v) for ln, v in zip(lns[:3000], out[:3000])]
                    c.rollback()                                   # 預覽：同一交易試跑後全部還原
                    return self.send_json(r)
                audit(c, user, "資料轉換匯入", PAGE_NAMES[kind], "新增 %d 筆、更新 %d 筆、未變動 %d 筆、略過 %d 筆（範本：%s；方式：%s）" % (
                    r["imported"], r["updated"], r["unchanged"], r["skipped"], tname, "依比對欄位更新" if up else "只新增"))
                r.pop("rows", None) if len(r["rows"]) > 5000 else None
                return self.send_json(r)
            raise ApiError("not found", 404)

        if res == "import" and method == "POST" and len(parts) > 1 and parts[1] in ("orders", "opps", "payments"):
            need(parts[1], "create")
            data = self.body()
            r = import_rows(c, parts[1], data, dom_scope(user))
            audit(c, user, "匯入 Excel" if data[:2] == b"PK" else "匯入 CSV", PAGE_NAMES[parts[1]], "匯入 %d 筆，略過 %d 筆" % (r["imported"], r["skipped"]))
            return self.send_json(r)

        if res == "export" and method == "POST" and len(parts) > 1 and parts[1] in ("xlsx", "csv"):
            d = self.jbody()
            page = d.get("page")
            if page == "admin":
                if not any(user_perms(user)[pg]["view"] for pg in ADMIN_PAGES):
                    raise ApiError("您沒有此功能的權限，請洽系統管理者", 403)
            elif page in ADMIN_PAGES or page == "trash":
                need(page, "view")
            elif page in PAGES:
                need(page, "export")
            else:
                raise ApiError("不明的匯出來源")
            cols = [{"t": str(x.get("t", "")), "type": x.get("type") or "text", "opts": x.get("opts"), "dep": x.get("dep")}
                    for x in (d.get("columns") or [])][:80]
            data = d.get("rows") or []
            if len(data) > 100000:
                raise ApiError("資料筆數過多")
            fmt = parts[1]
            b = build_csv(cols, data, d.get("foot")) if fmt == "csv" else \
                build_xlsx(d.get("sheet") or PAGE_NAMES.get(page, "Sheet1"), cols, data, d.get("foot"), d.get("title"))
            audit(c, user, "匯出 CSV" if fmt == "csv" else "匯出 Excel", PAGE_NAMES.get(page, page), "%d 筆；%s" % (len(data), d.get("filter") or ""))
            return send_file_bytes(self, b, fmt)

        # ---------- 匯入範本：/api/template/{種類}?fmt=xlsx|csv|json
        if res == "template" and method == "GET" and len(parts) > 1 and parts[1] in TEMPLATES:
            kind = parts[1]
            if kind == "staff":
                need("adm_staff", "edit")
            elif kind == "targets":
                need("settings", "edit")
            else:
                need(kind, "create")
            label, fields = TEMPLATES[kind]
            fmt = self.query.get("fmt") or "xlsx"
            if fmt == "json":
                return self.send_json({"name": label, "fields": [{"t": t, "req": r, "desc": d_, "ex": e} for t, r, d_, e in fields]})
            cols = [{"t": t} for t, _, _, _ in fields]
            if fmt != "csv":
                L = menu_lists(c)
                if kind == "targets":
                    L["應用領域"] = ["全公司"] + L["應用領域"]
                    y0 = datetime.date.today().year
                    L["年度"] = list(range(y0 - 1, y0 + 3))
                with_lists(cols, L, skip=() if kind == "payments" else ("專案編號",))
            if fmt == "csv":
                b = build_csv(cols, [])
            else:
                b = add_sheet(build_xlsx(label + "匯入", cols, []), "填寫說明",
                              [["欄位", "必填", "說明", "範例"]] + [[t, r, d_, e] for t, r, d_, e in fields] +
                              [[], ["第一張工作表的第 1 列為欄位標題，請從第 2 列開始填寫；欄位順序可調整、不需要的欄位可刪除。"],
                               ["本說明工作表不會被匯入。也可另存為 CSV（UTF-8）後匯入。"]])
            audit(c, user, "下載匯入範本", label, fmt.upper())
            return send_file_bytes(self, b, "csv" if fmt == "csv" else "xlsx")

        if res == "log" and method == "POST":          # 前端匯出時留下紀錄
            d = self.jbody()
            page = d.get("page")
            if page in PAGES:
                need(page, "export")
                audit(c, user, "匯出 CSV", PAGE_NAMES[page], "%s 筆" % d.get("count"))
            return self.send_json({"ok": True})

        raise ApiError("not found", 404)

    def admin_case_type(self, c, user, parts, method):
        """案件類型（依應用領域）：GET 全部；POST {domain,value}；PUT {domain,old,value,cascade}；
        PUT /order {domain,values}；DELETE {domain,value,replace}"""
        label = "案件類型"
        doms = [r["value"] for r in c.execute("SELECT value FROM options WHERE category='domain' ORDER BY sort")]
        tree = case_type_tree(c)

        CT_TABLES = ("opportunities", "pm_projects")      # 業績管理（機會案源）與專案管理（專案）共用案件類型（v0.72）

        def usage2(dn, v):
            return [c.execute("SELECT COUNT(*) FROM %s WHERE domain=? AND case_type=?" % t, (dn, v)).fetchone()[0] for t in CT_TABLES]

        def usage(dn, v):
            return sum(usage2(dn, v))

        def item(dn, v):
            a, b = usage2(dn, v)
            return {"value": v, "usage": a + b, "usage_opp": a, "usage_pm": b}

        def cascade(dn, old, new):
            return sum(c.execute("UPDATE %s SET case_type=? WHERE domain=? AND case_type=?" % t, (new, dn, old)).rowcount for t in CT_TABLES)

        if method == "GET":
            out = []
            for dn in doms + sorted(set(tree) - set(doms)):
                items = [item(dn, v) for v in tree.get(dn, [])]
                used = {r[0] for t in CT_TABLES for r in c.execute("SELECT DISTINCT case_type FROM %s WHERE domain=? AND COALESCE(case_type,'')<>''" % t, (dn,))}
                others = [item(dn, v) for v in sorted(used - set(tree.get(dn, [])))]
                out.append({"domain": dn, "items": items, "others": others, "inactive": dn not in doms})
            return self.send_json({"label": label, "domains": out})
        d = self.jbody()
        dn = txt(d.get("domain"))
        if not dn or (dn not in doms and dn not in tree):
            raise ApiError("請選擇應用領域")
        vals = tree.get(dn, [])
        where = "%s（%s）" % (label, dn)
        if method == "POST":
            v = txt(d.get("value"))
            if not v or len(v) > 50:
                raise ApiError("項目名稱必填，且不超過 50 字")
            if v in vals:
                raise ApiError("「%s」已存在" % v)
            case_types_save(c, dn, vals + [v])
            audit(c, user, "新增選單項目", where, v)
            return self.send_json({"ok": True})
        if method == "PUT" and len(parts) > 2 and parts[2] == "order":
            new = [str(x) for x in d.get("values") or []]
            if sorted(new) != sorted(vals):
                raise ApiError("項目清單已變更，請重新整理後再試")
            case_types_save(c, dn, new)
            audit(c, user, "調整選單順序", where, "、".join(new))
            return self.send_json({"ok": True})
        if method == "PUT":
            old, v = txt(d.get("old")), txt(d.get("value"))
            if old not in vals:
                raise ApiError("找不到「%s」" % old)
            if not v or len(v) > 50:
                raise ApiError("項目名稱必填，且不超過 50 字")
            if v != old and v in vals:
                raise ApiError("「%s」已存在" % v)
            case_types_save(c, dn, [v if x == old else x for x in vals])
            n = 0
            if d.get("cascade", True) and v != old:
                n = cascade(dn, old, v)
            audit(c, user, "修改選單項目", where, "「%s」改為「%s」；同步更新資料 %d 筆" % (old, v, n))
            return self.send_json({"ok": True, "updated": n})
        if method == "DELETE":
            v, rep_to = txt(d.get("value")), txt(d.get("replace"))
            if v not in vals:
                raise ApiError("找不到「%s」" % v)
            if rep_to and (rep_to not in vals or rep_to == v):
                raise ApiError("替換的項目不正確")
            total = usage(dn, v)
            case_types_save(c, dn, [x for x in vals if x != v])
            n = cascade(dn, v, rep_to) if rep_to else 0
            audit(c, user, "刪除選單項目", where, "刪除「%s」；%s" % (
                v, "已使用的 %d 筆改為「%s」" % (n, rep_to) if rep_to else "已使用的 %d 筆保留原值" % total))
            return self.send_json({"ok": True, "updated": n})
        raise ApiError("不支援的操作", 405)

    @staticmethod
    def options(c):
        out = {k: [] for k in DEFAULT_OPTIONS}
        for r in c.execute("SELECT * FROM options ORDER BY category, sort"):
            out.setdefault(r["category"], []).append(r["value"])
        out["sub_domain"] = domain_tree(c)
        out["domain_years"] = domain_years(c)
        out["case_status_default"] = case_status_default(c)
        out["case_type"] = case_type_tree(c)
        out["prob_levels"] = prob_levels(c)
        if out["prob_levels"]:                    # 洽談進度選單＝成案機率等級
            out["stage"] = [level_label(x) for x in out["prob_levels"]]
        return out


def arg(name, default=None):
    if name in sys.argv:
        i = sys.argv.index(name)
        if i + 1 < len(sys.argv):
            return sys.argv[i + 1]
    return default


def client_ip(h):
    """雲端主機在代理伺服器之後：以 X-Forwarded-For 第一個位址為使用者 IP"""
    if CLOUD:
        fw = (h.headers.get("X-Forwarded-For") or "").split(",")[0].strip()
        if fw:
            return fw[:64]
    return h.client_address[0]


def cloud_init():
    """雲端環境啟動時：沒有帳號時以環境變數建立第一位系統管理者（首次登入須變更密碼）；DEMO_DATA=1 時建立示範資料（只建一次）"""
    with tx() as c:
        if not c.execute("SELECT COUNT(*) FROM users").fetchone()[0]:
            email = norm_email(os.environ.get("INITIAL_ADMIN_EMAIL", ""))
            pw = os.environ.get("INITIAL_ADMIN_PASSWORD", "")
            if email and pw:
                check_pw_rule(pw)
                c.execute("""INSERT INTO users(email,name,dept,pw_hash,role,status,perms,created_at,verified_at,approved_at,approved_by,role_id,must_change_pw)
                             VALUES(?,?,?,?, 'admin','active','{}',?,?,?, '初始設定',?,1)""",
                          (email, os.environ.get("INITIAL_ADMIN_NAME", "") or email, None, hash_pw(pw), now(), now(), now(), admin_role_id(c)))
                role_sync(c)
                audit(c, {"email": email}, "初始設定", email, "由主機環境變數建立系統管理者（首次登入須變更密碼）")
                print("已建立系統管理者：%s（首次登入須變更密碼）" % email)
            else:
                print("尚無帳號：請設定環境變數 INITIAL_ADMIN_EMAIL、INITIAL_ADMIN_PASSWORD 後重新啟動")
        if os.environ.get("DEMO_DATA") == "1" and get_setting(c, "demo_seeded") is None:
            if not c.execute("SELECT COUNT(*) FROM orders").fetchone()[0]:
                n = seed_demo(c)
                print("已建立示範資料：%s" % n)
            set_setting(c, "demo_seeded", now())


def seed_demo(c):
    """示範資料（客戶、專案名稱皆標示「示範」，非真實資料）"""
    import random
    rnd = random.Random(2026)
    y = datetime.date.today().year
    doms = (opt_list(c, "domain") or DEFAULT_OPTIONS["domain"])[:5]
    types = opt_list(c, "order_type") or DEFAULT_OPTIONS["order_type"]
    people = [("示範業務甲", "業務處", "業務經理"), ("示範業務乙", "業務處", "業務專員"), ("示範售前丙", "業務處", "售前工程師"),
              ("示範專案丁", "專案處", "專案經理"), ("示範研發戊", "研發處", "資深工程師"), ("示範維運己", "維運處", "維運工程師")]
    for nm, dp, tt in people:
        c.execute("INSERT OR IGNORE INTO staff(name_zh, dept, title, status, created_at, updated_at) VALUES(?,?,?,'active',?,?)", (nm, dp, tt, now(), now()))
    sales = [p[0] for p in people[:3]]
    no = 0
    for m in range(1, 13):
        for _ in range(rnd.randint(1, 3)):
            no += 1
            d = datetime.date(y, m, rnd.randint(1, 28)).isoformat()
            amt = rnd.randrange(30, 900) * 10000
            oid = c.execute("""INSERT INTO orders(order_type, domain, open_date, project_no, customer, project_name, amount, collected, sales, note, created_at, updated_at)
                               VALUES(?,?,?,?,?,?,?,0,?,?,?,?)""", (rnd.choice(types), rnd.choice(doms), d, "DEMO-%d%03d" % (y, no),
                                                                    "示範客戶%s" % "甲乙丙丁戊己庚辛"[no % 8], "示範專案 %d" % no, amt,
                                                                    rnd.choice(sales), "示範資料", now(), now())).lastrowid
            if datetime.date(y, m, 1) <= datetime.date.today():
                for k in range(rnd.randint(0, 2)):
                    pd = min(datetime.date.today(), datetime.date(y, m, 1) + datetime.timedelta(days=30 * (k + 1))).isoformat()
                    c.execute("INSERT INTO payments(order_id, pay_date, amount, invoice_no, note, created_at, updated_at) VALUES(?,?,?,?,?,?,?)",
                              (oid, pd, round(amt * rnd.choice((0.3, 0.4, 0.5))), "DM%08d" % rnd.randrange(10 ** 8), "示範資料", now(), now()))
    sync_collected(c)
    for i in range(24):
        est = rnd.randrange(50, 1500) * 10000
        mo = "%d-%02d" % (y + (1 if i % 5 == 0 else 0), rnd.randint(1, 12))
        c.execute("""INSERT INTO opportunities(order_type, domain, owner, customer, content, est_amount, est_amount_tax, expected_month, probability,
                     status, lead_unit, note, created_at, updated_at) VALUES(?,?,?,?,?,?,?,?,?,'進行中',?,?,?,?)""",
                  (rnd.choice(types), rnd.choice(doms), rnd.choice(sales), "示範潛在客戶%d" % (i + 1), "示範案源 %d" % (i + 1), est,
                   round(est * 1.05), mo, rnd.choice((0.1, 0.3, 0.5, 0.8, 0.9)), rnd.choice(("遠傳", "思納捷")), "示範資料", now(), now()))
    for dm in doms:
        for m in range(1, 13):
            c.execute("INSERT OR IGNORE INTO domain_targets(year, domain, sub_domain, month, sign_target, revenue_target) VALUES(?,?,'',?,?,?)",
                      (y, dm, m, 1500000, 1200000))
    for m in range(1, 13):
        c.execute("INSERT OR REPLACE INTO targets VALUES(?,?,?,?)", (y, m, 1500000 * len(doms), 1200000 * len(doms)))
    return "訂單 %d 筆、案源 24 筆、人員 %d 位、%d 年目標" % (no, len(people), y)


def main():
    global DB_PATH, PORT
    PORT = int(os.environ.get("PORT") or arg("--port", PORT))
    if arg("--data"):
        DB_PATH = os.path.join(os.path.abspath(arg("--data")), "sales.db")
    init_db()
    fb_local_key()
    if arg("--restore"):
        backup_restore(arg("--restore"), force="--force" in sys.argv)
        return
    if CLOUD or os.environ.get("INITIAL_ADMIN_EMAIL") or os.environ.get("DEMO_DATA") == "1":
        cloud_init()
    host = "0.0.0.0" if "--lan" in sys.argv or os.environ.get("PORT") else "127.0.0.1"
    srv = ThreadingHTTPServer((host, PORT), Handler)
    url = "http://127.0.0.1:%d" % PORT
    print("業績管理系統 %s（%s）已啟動：%s" % (APP_VERSION, APP_STAGE, url))
    if host == "0.0.0.0":
        print("已開放區網連線，其他電腦請用本機 IP:%d 開啟" % PORT)
    print("資料庫：%s" % ("PostgreSQL（DATABASE_URL）" if PG else DB_PATH))
    print("未設定寄信伺服器時，驗證碼會顯示在此視窗。關閉此視窗即停止系統。")
    if "--no-browser" not in sys.argv and not os.environ.get("PORT"):
        threading.Timer(1.0, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
