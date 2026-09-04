"""SQLite 連線與 schema。"""

import sqlite3
from pathlib import Path

DB_PATH = Path(__file__).resolve().parent.parent / "finvid.db"

SCHEMA = """
CREATE TABLE IF NOT EXISTS tickers (
    symbol TEXT PRIMARY KEY,
    market TEXT NOT NULL,
    name_zh TEXT NOT NULL,
    name_en TEXT,
    aliases TEXT,
    phonetic TEXT
);

CREATE TABLE IF NOT EXISTS sources (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    channel_id TEXT NOT NULL UNIQUE,
    type TEXT NOT NULL DEFAULT 'channel',
    name TEXT,
    active INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

-- status 是 pipeline 狀態機的當前狀態，合法值與轉換規則由 app/pipeline.py 管，
-- 不在 DB 層用 CHECK 約束：狀態機日後會增修，改 CHECK 得整表重建。
-- url 存下來是為了重跑：download 階段失敗或要重下載時不必再叫使用者提供網址。
CREATE TABLE IF NOT EXISTS videos (
    video_id TEXT PRIMARY KEY,
    title TEXT,
    url TEXT,
    published_at TEXT,
    status TEXT NOT NULL DEFAULT 'PENDING',
    source_id INTEGER REFERENCES sources(id),
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE INDEX IF NOT EXISTS idx_videos_status ON videos(status);

-- 一支影片的每個 stage 只留一列，重跑時累加 retry_count。
-- 不用「每次執行插一列」的作法：CLAUDE.md 的欄位定義裡有 retry_count，
-- 表示這張表要的是「該階段目前狀態」而非完整執行歷史。
CREATE TABLE IF NOT EXISTS jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    video_id TEXT NOT NULL,
    stage TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'running',
    retry_count INTEGER NOT NULL DEFAULT 0,
    error_detail TEXT,
    started_at TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE(video_id, stage)
);

CREATE INDEX IF NOT EXISTS idx_jobs_video ON jobs(video_id);

-- 表定義裡已有 UNIQUE(video_id, stage)，這道索引是給「表已存在但沒帶約束」的
-- 舊 DB 補的：ON CONFLICT(video_id, stage) 要有 unique 約束或 unique index 才成立。
CREATE UNIQUE INDEX IF NOT EXISTS idx_jobs_video_stage ON jobs(video_id, stage);

CREATE TABLE IF NOT EXISTS transcripts (
    video_id TEXT PRIMARY KEY,
    raw_text TEXT NOT NULL,
    corrected_text TEXT,
    segments TEXT,
    applied_count INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL DEFAULT (datetime('now'))
);

-- status：
--   auto         信心足夠，直接套用（人工審核時仍看得到，可退回）
--   needs_review 有修正建議但信心不足，必須人工確認才算數
--   rejected     LLM 判斷不需替換
CREATE TABLE IF NOT EXISTS corrections (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    video_id TEXT NOT NULL,
    segment_index INTEGER,
    context TEXT,
    original TEXT NOT NULL,
    corrected TEXT,
    confidence REAL,
    candidates TEXT,
    reason TEXT,
    status TEXT NOT NULL DEFAULT 'needs_review',
    human_reviewed INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE INDEX IF NOT EXISTS idx_corrections_video ON corrections(video_id);

-- 節目畫面上出現過的股票，由 app/screenboard.py 掃出來，當作該集校正的候選白名單。
--
-- tier 是證據強度：
--   pair 同一列有股號也有股名，兩者在 tickers 表對得起來，最可信
--   name 只比對到股名，容許 OCR 形近錯誤
--   code 只有一串合法四位數，可能其實是股價或指數點位，最弱
--
-- raw 留下 OCR 的原始字串，方便事後稽核「畫面上到底寫了什麼」，
-- 也能反過來看出 OCR 常錯在哪些字。
CREATE TABLE IF NOT EXISTS screen_tickers (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    video_id TEXT NOT NULL,
    symbol TEXT NOT NULL,
    name_zh TEXT NOT NULL,
    tier TEXT NOT NULL,
    first_seen REAL,
    shots INTEGER NOT NULL DEFAULT 1,
    raw TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE (video_id, symbol)
);

CREATE INDEX IF NOT EXISTS idx_screen_tickers_video ON screen_tickers(video_id);

-- 節目底部標題條掃出來的段落，由 app/outline.py 產生。
-- 那是節目自己打的段落標題，等於一份現成的章節表，摘要階段拿來對齊分節。
CREATE TABLE IF NOT EXISTS screen_topics (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    video_id TEXT NOT NULL,
    start REAL NOT NULL,
    end REAL NOT NULL,
    title TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE INDEX IF NOT EXISTS idx_screen_topics_video ON screen_topics(video_id);

-- 一支影片可以有多個版本的摘要：重跑摘要階段、或人工在審核台改完想留底，
-- 都是新增一列而非覆寫。version 由寫入端取「目前最大值 + 1」。
--
-- content 是給 Vocus/Medium 用的 Markdown 草稿，ig_caption 是 IG 貼文文案，
-- 兩者長度與語氣差很多，所以分欄存而不是共用一份。
CREATE TABLE IF NOT EXISTS summaries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    video_id TEXT NOT NULL,
    version INTEGER NOT NULL,
    title TEXT,
    content TEXT NOT NULL,
    ig_caption TEXT,
    model TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE(video_id, version)
);

CREATE INDEX IF NOT EXISTS idx_summaries_video ON summaries(video_id);

-- IG 圖卡等產出的檔案。file_path 存相對於專案根目錄的路徑，
-- 圖檔本身不進 DB 也不進版控。
CREATE TABLE IF NOT EXISTS media_assets (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    summary_id INTEGER NOT NULL REFERENCES summaries(id),
    file_path TEXT NOT NULL,
    type TEXT NOT NULL,
    width INTEGER,
    height INTEGER,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE INDEX IF NOT EXISTS idx_media_summary ON media_assets(summary_id);

-- 各平台的發布狀態。Vocus/Medium 沒有可用的發文 API，走「產出草稿、人工貼上」，
-- 所以它們的 status 會停在 draft，external_url 由人工回填。
CREATE TABLE IF NOT EXISTS posts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    summary_id INTEGER NOT NULL REFERENCES summaries(id),
    platform TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'draft',
    external_url TEXT,
    published_at TEXT,
    error TEXT,
    updated_at TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE(summary_id, platform)
);

CREATE INDEX IF NOT EXISTS idx_posts_summary ON posts(summary_id);
"""


def connect() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_schema() -> None:
    with connect() as conn:
        # 先遷移再建 schema：SCHEMA 裡的 CREATE INDEX 會參照新欄位（例如
        # videos.status），舊 DB 還沒有那些欄位時建索引會直接失敗。
        _migrate(conn)
        conn.executescript(SCHEMA)


def _migrate(conn: sqlite3.Connection) -> None:
    """補上既有資料庫缺少的欄位。

    CREATE TABLE IF NOT EXISTS 不會動到已存在的表，所以新欄位要另外加。
    """
    _add_columns(
        conn,
        "corrections",
        {"status": "TEXT NOT NULL DEFAULT 'needs_review'"},
    )
    _add_columns(
        conn,
        "videos",
        {
            "title": "TEXT",
            "url": "TEXT",
            "published_at": "TEXT",
            "status": "TEXT NOT NULL DEFAULT 'PENDING'",
            "source_id": "INTEGER",
            "created_at": "TEXT",
            "updated_at": "TEXT",
        },
    )
    _add_columns(
        conn,
        "sources",
        {
            "type": "TEXT NOT NULL DEFAULT 'channel'",
            "name": "TEXT",
            "active": "INTEGER NOT NULL DEFAULT 1",
            "created_at": "TEXT",
        },
    )
    _add_columns(
        conn,
        "jobs",
        {
            "status": "TEXT NOT NULL DEFAULT 'running'",
            "retry_count": "INTEGER NOT NULL DEFAULT 0",
            "error_detail": "TEXT",
            "started_at": "TEXT",
            "updated_at": "TEXT",
        },
    )


def _add_columns(conn: sqlite3.Connection, table: str, columns: dict[str, str]) -> None:
    """對既有表補欄位；表還不存在時直接略過（CREATE 已經帶了完整定義）。

    ALTER TABLE ADD COLUMN 不接受非常數 DEFAULT，所以 created_at/updated_at
    這類欄位在遷移路徑上只能給 NULL default，由寫入端負責填值。
    """
    info = conn.execute(f"PRAGMA table_info({table})").fetchall()
    if not info:
        return
    existing = {r["name"] for r in info}
    for col, ddl in columns.items():
        if col not in existing:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {ddl}")


if __name__ == "__main__":
    init_schema()
    print(f"Schema initialised at {DB_PATH}")
