# 業績管理系統

內部使用的業績與營收管理、專案管理網頁系統（同一套程式，頁首切換）。業績管理：簽約／營收達成率看板、已簽約訂單、收款明細、機會案源、目標與設定、資料轉換、使用紀錄、回收桶、管理後台（帳號、角色、人員、選單、成案機率等級、寄信與申請設定）。

- 後端：`開發原始程式/server.py`（Python 3.8 以上，只用標準函式庫）
- 前端：`開發原始程式/static/index.html`（單一檔案，原生 JavaScript）
- 資料庫：本機 SQLite（`data/sales.db`，不在版本控管內）；雲端設定 `DATABASE_URL` 改用 PostgreSQL（需 `requirements.txt` 的 psycopg）
- 雲端測試環境：Render＋Neon，見 `雲端部署說明.md`

## 文件
| 文件 | 對象 |
|---|---|
| `專案管理_規格與設計索引.md` | 專案管理的規格與【例外】 |
| `規格與設計索引.md` | 本系統專屬規格與【例外】（通用規範見本機 `D:\Claude\AI系統開發\AI系統開發通用規範與設計索引.md`） |
| `開發原始程式/開發說明.md` | 開發者：資料表、API、各版技術細節 |
| `開發原始程式/發佈檔/使用說明.md` | 使用者 |
| `HANDOFF.md` | 目前進度、待使用者事項 |
| `CLAUDE.md` | 給 AI 開發助理的專案規則 |

## 開發
```
cd 開發原始程式
python -B tests/test_api.py      # 自動測試（SQLite）
TEST_PG_URL=postgresql://… python -B tests/test_api.py   # PostgreSQL（會清空該測試資料庫）
啟動開發伺服器.bat                # http://127.0.0.1:8766，測試資料庫
發佈到安裝後程式.bat              # 測試通過後更新正式環境
```
版號只在 `server.py` 的 `APP_VERSION` 設定；每次發佈 commit 並打 `vX.Y` 標籤。
