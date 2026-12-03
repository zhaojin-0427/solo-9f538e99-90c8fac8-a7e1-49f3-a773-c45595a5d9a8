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

-- TL84 等另录灯箱下的比对结论（D65 直接复用 comparison 中 active+locked 笔）。
CREATE TABLE IF NOT EXISTS tl84_comparison (
    id         INTEGER PRIMARY KEY,
    batch_id   INTEGER NOT NULL REFERENCES batch(id) ON DELETE CASCADE,
    lamp       TEXT NOT NULL DEFAULT 'TL84',
    lighter_id INTEGER NOT NULL REFERENCES sample(id) ON DELETE CASCADE,
    darker_id  INTEGER NOT NULL REFERENCES sample(id) ON DELETE CASCADE,
    note       TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE INDEX IF NOT EXISTS idx_tl84_batch ON tl84_comparison(batch_id);

-- 换灯深浅颠倒取证盒：一盒对应一批中一对争议布样。
-- 封盒时固化两条链快照与盒内布样清单；封盒后的重新核验只更新状态与核验记录，
-- 不改动封盒快照（原装盒记录照旧）。
CREATE TABLE IF NOT EXISTS evidence_box (
    id                INTEGER PRIMARY KEY,
    batch_id          INTEGER NOT NULL REFERENCES batch(id) ON DELETE CASCADE,
    dispute_a_id      INTEGER NOT NULL REFERENCES sample(id) ON DELETE CASCADE,
    dispute_b_id      INTEGER NOT NULL REFERENCES sample(id) ON DELETE CASCADE,
    status            TEXT NOT NULL DEFAULT 'sealed',  -- sealed 已封盒 / supplement 待补样
    sealed_by         TEXT,
    sealed_at         TEXT NOT NULL DEFAULT (datetime('now')),
    d65_chain_json    TEXT NOT NULL,   -- 封盒时 D65 链快照（含每步笔号与布样编号）
    tl84_chain_json   TEXT NOT NULL,   -- 封盒时 TL84 链快照
    box_samples_json TEXT NOT NULL,    -- 封盒登记的盒内布样 id 有序列表（不变）
    last_check_at     TEXT,
    last_check_ok     INTEGER,
    last_check_reason TEXT
);

CREATE INDEX IF NOT EXISTS idx_evidence_box_batch ON evidence_box(batch_id);

-- 盒内布样登记（同一块只登记一次；封盒后不随结论变化而改动）。
CREATE TABLE IF NOT EXISTS evidence_box_sample (
    box_id    INTEGER NOT NULL REFERENCES evidence_box(id) ON DELETE CASCADE,
    sample_id INTEGER NOT NULL REFERENCES sample(id) ON DELETE CASCADE,
    PRIMARY KEY (box_id, sample_id)
) WITHOUT ROWID;

-- 每次封盒核对 / 封盒后重新核验留痕。
CREATE TABLE IF NOT EXISTS evidence_check (
    id              INTEGER PRIMARY KEY,
    box_id          INTEGER NOT NULL REFERENCES evidence_box(id) ON DELETE CASCADE,
    ok              INTEGER NOT NULL,
    reason          TEXT,
    d65_chain_json  TEXT,
    tl84_chain_json TEXT,
    created_at      TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE INDEX IF NOT EXISTS idx_evidence_check_box ON evidence_check(box_id);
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
