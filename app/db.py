"""SQLite 连接与建表。

进度全部保存在 SQLite 中：批次、布样、比对笔数、操作流水。
同一文件支持多批次，每个批次独立排色阶与重比流程。
"""
from __future__ import annotations

import os
import sqlite3
from pathlib import Path

DB_PATH = Path(os.environ.get("DYEHOUSE_DB", "/data/dyehouse.db"))

SCHEMA = """
PRAGMA journal_mode=WAL;

CREATE TABLE IF NOT EXISTS batch (
    id          INTEGER PRIMARY KEY,
    name        TEXT NOT NULL,
    blocked     INTEGER NOT NULL DEFAULT 0,
    cycle_json  TEXT,
    created_at  TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS sample (
    id        INTEGER PRIMARY KEY,
    batch_id  INTEGER NOT NULL REFERENCES batch(id) ON DELETE CASCADE,
    code      TEXT NOT NULL,
    UNIQUE(batch_id, code)
);

CREATE TABLE IF NOT EXISTS comparison (
    id         INTEGER PRIMARY KEY,
    batch_id   INTEGER NOT NULL REFERENCES batch(id) ON DELETE CASCADE,
    lighter_id INTEGER NOT NULL REFERENCES sample(id) ON DELETE CASCADE,
    darker_id  INTEGER NOT NULL REFERENCES sample(id) ON DELETE CASCADE,
    -- 结论方向：lighter_id 比 darker_id 浅，即 lighter -> darker
    state      TEXT NOT NULL DEFAULT 'active',
    -- active   参与当前排序、可参与重比清单计算
    -- listed   在当前重比清单上、可领单
    -- claimed  已领走在办，暂不参与排序，不能再被领
    -- locked   回填后锁定，排序必须遵守，且该边不可再被列入重比
    worker     TEXT,
    result     TEXT,                       -- 回填结论：light|dark
    note       TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE INDEX IF NOT EXISTS idx_comparison_batch ON comparison(batch_id);
CREATE INDEX IF NOT EXISTS idx_sample_batch ON sample(batch_id);

CREATE TABLE IF NOT EXISTS event (
    id         INTEGER PRIMARY KEY,
    batch_id   INTEGER NOT NULL REFERENCES batch(id) ON DELETE CASCADE,
    action     TEXT NOT NULL,
    detail     TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE INDEX IF NOT EXISTS idx_event_batch ON event(batch_id);
"""


def get_conn(db_path: Path | str | None = None) -> sqlite3.Connection:
    path = Path(db_path) if db_path is not None else DB_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=5000")
    return conn


def init_db(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)
    conn.commit()
