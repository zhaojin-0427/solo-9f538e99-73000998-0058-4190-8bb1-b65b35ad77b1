"""SQLite 连接与建表。

锁版、印次全部落盘，进程重启后凭库内状态接着办。
每次请求开独立连接（check_same_thread=False），写事务一律
BEGIN IMMEDIATE，靠库级写锁串行化，杜绝两页并发超领活字。
"""
from __future__ import annotations

import sqlite3
from pathlib import Path

SCHEMA = """
PRAGMA journal_mode=WAL;

CREATE TABLE IF NOT EXISTS sorts (
    char      TEXT PRIMARY KEY,
    total     INTEGER NOT NULL CHECK (total >= 0),
    held      INTEGER NOT NULL DEFAULT 0 CHECK (held >= 0)
);

-- 页：同一字号；正文逐字统计，空白不占字（建页时就剥离）
CREATE TABLE IF NOT EXISTS pages (
    page_id       TEXT PRIMARY KEY,
    body          TEXT NOT NULL,
    status        TEXT NOT NULL,                 -- set/printed_out/inspection_in/approved/rejected
    reject_reason TEXT
);

CREATE TABLE IF NOT EXISTS page_sorts (
    page_id TEXT NOT NULL REFERENCES pages(page_id),
    char    TEXT NOT NULL,
    need    INTEGER NOT NULL CHECK (need > 0),
    PRIMARY KEY (page_id, char)
);

-- 锁版：一次领齐该页所需全部活字；拆版后行删除
CREATE TABLE IF NOT EXISTS lockups (
    page_id TEXT PRIMARY KEY REFERENCES pages(page_id),
    locked_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS lockup_sorts (
    page_id TEXT NOT NULL REFERENCES lockups(page_id),
    char    TEXT NOT NULL,
    qty     INTEGER NOT NULL CHECK (qty > 0),
    PRIMARY KEY (page_id, char)
);

-- 印次：重印另开印次，run_no 按页递增
CREATE TABLE IF NOT EXISTS runs (
    run_id     INTEGER PRIMARY KEY AUTOINCREMENT,
    page_id    TEXT NOT NULL REFERENCES pages(page_id),
    run_no     INTEGER NOT NULL,
    status     TEXT NOT NULL,                    -- printing/printed/inspection_in/approved/rejected
    result     TEXT,                             -- ok / rejected
    reject_reason TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    printed_at TEXT,
    inspected_at TEXT,
    UNIQUE (page_id, run_no)
);

-- 各印次“开印时”的正文快照：勘误区间一律以该次实印正文定位，
-- 后续勘误增删文字也不改变旧印次快照。旧库升级时由 init_db 用 pages.body 回填。
CREATE TABLE IF NOT EXISTS run_texts (
    run_id     INTEGER PRIMARY KEY REFERENCES runs(run_id),
    body       TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

-- 勘误确认记录：区间坐标锚定 run_no 那次实印正文（Unicode 码位，从 0 起，
-- 含空白，左闭右开 [start_idx,end_idx)，非空）；replacement 可为空串（删除）。
CREATE TABLE IF NOT EXISTS errata (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    page_id          TEXT NOT NULL REFERENCES pages(page_id),
    run_no           INTEGER NOT NULL,
    run_id           INTEGER REFERENCES runs(run_id),
    seq              INTEGER NOT NULL,           -- 同一退样印次内的确认顺序
    start_idx        INTEGER NOT NULL CHECK (start_idx >= 0),
    end_idx          INTEGER NOT NULL CHECK (end_idx > start_idx),
    replacement      TEXT NOT NULL DEFAULT '',
    original_slice   TEXT NOT NULL,              -- 锚定正文里被替换的原片段（审计/冲突提示）
    synthesized_body TEXT NOT NULL,              -- 本笔确认后合成的待印稿
    adjustment       TEXT NOT NULL DEFAULT '{}', -- 本次领还明细 JSON：{drawn,returned,delta}
    created_at       TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE (page_id, run_no, seq)
);

-- 流水审计：旧回报不动当前版、不重复归字，全靠这里可追溯
CREATE TABLE IF NOT EXISTS events (
    id      INTEGER PRIMARY KEY AUTOINCREMENT,
    at      TEXT NOT NULL DEFAULT (datetime('now')),
    kind    TEXT NOT NULL,
    page_id TEXT,
    run_id  INTEGER,
    detail  TEXT NOT NULL
);
"""


def connect(db_path: str | Path) -> sqlite3.Connection:
    path = Path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    # isolation_level=None：打开 autocommit，事务边界完全由 service 层的
    # BEGIN IMMEDIATE / COMMIT 掌控，避免 sqlite3 隐式 BEGIN 与显式语句冲突
    conn = sqlite3.connect(str(db_path), check_same_thread=False, timeout=30,
                           isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=30000")
    return conn


def init_db(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)
    # 旧库迁移：基线版从不更新 pages.body，故旧印次开印正文即当时的 pages.body；
    # 仅回填尚无快照的印次（新库的新印次由 service._open_run 写入快照）。
    conn.execute(
        """
        INSERT INTO run_texts(run_id, body)
        SELECT r.run_id, p.body
        FROM runs r
        JOIN pages p ON p.page_id = r.page_id
        WHERE NOT EXISTS (SELECT 1 FROM run_texts t WHERE t.run_id = r.run_id)
        """
    )
    conn.commit()
