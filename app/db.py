"""SQLite schema and connection helpers."""
import os
import sqlite3
from flask import g

DB_PATH = os.environ.get("MARKET_DB", os.path.join(os.getcwd(), "market.db"))

SCHEMA = """
PRAGMA foreign_keys = ON;

-- 品种（蔬菜品类）
CREATE TABLE IF NOT EXISTS variety (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    name        TEXT NOT NULL UNIQUE,
    unit        TEXT NOT NULL DEFAULT '元/公斤',
    created_at  TEXT NOT NULL DEFAULT (datetime('now','localtime'))
);

-- 月均价底表：一个品种一个月至多一条有效价格，补录/订正走版本表
CREATE TABLE IF NOT EXISTS price (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    variety_id  INTEGER NOT NULL REFERENCES variety(id),
    month       TEXT NOT NULL CHECK (length(month) = 7), -- YYYY-MM
    price       REAL NOT NULL CHECK (price > 0),
    created_at  TEXT NOT NULL DEFAULT (datetime('now','localtime')),
    UNIQUE(variety_id, month)
);

-- 菜篮子：按生效月整篮换交。同一篮子内品种+权重
CREATE TABLE IF NOT EXISTS basket (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    effect_month TEXT NOT NULL CHECK (length(effect_month) = 7),
    note         TEXT NOT NULL DEFAULT '',
    created_at   TEXT NOT NULL DEFAULT (datetime('now','localtime'))
);

CREATE TABLE IF NOT EXISTS basket_item (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    basket_id  INTEGER NOT NULL REFERENCES basket(id) ON DELETE CASCADE,
    variety_id INTEGER NOT NULL REFERENCES variety(id),
    weight     REAL NOT NULL CHECK (weight > 0),
    UNIQUE(basket_id, variety_id)
);

-- 价格补录/订正留痕
CREATE TABLE IF NOT EXISTS price_revision (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    variety_id  INTEGER NOT NULL REFERENCES variety(id),
    month       TEXT NOT NULL,
    old_price   REAL,
    new_price   REAL NOT NULL,
    reason      TEXT NOT NULL DEFAULT '',
    created_at  TEXT NOT NULL DEFAULT (datetime('now','localtime'))
);

-- 月报（编报稿与发布件都在这里，replaces 指向被换发的上一版）
CREATE TABLE IF NOT EXISTS report (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    start_month   TEXT NOT NULL,
    end_month     TEXT NOT NULL,
    status        TEXT NOT NULL CHECK (status IN ('draft','published','superseded')),
    version_no    INTEGER NOT NULL DEFAULT 1,
    replaces_id   INTEGER REFERENCES report(id),
    payload_json  TEXT NOT NULL,
    -- 开算时底表指纹：发布前若现行指纹与此不同则拒绝发布
    price_hash    TEXT NOT NULL,
    basket_hash   TEXT NOT NULL,
    error_note    TEXT NOT NULL DEFAULT '',
    published_at  TEXT,
    created_at    TEXT NOT NULL DEFAULT (datetime('now','localtime'))
);
"""


def get_db():
    if "db" not in g:
        conn = sqlite3.connect(DB_PATH)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        g.db = conn
    return g.db


def close_db(_exc=None):
    conn = g.pop("db", None)
    if conn is not None:
        conn.close()


def init_db(seed=True):
    """Create schema and optionally seed demo varieties/basket/prices."""
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.executescript(SCHEMA)
    if seed:
        _seed(conn)
    conn.commit()
    conn.close()


def _seed(conn):
    """首次运行时播种一个可直接演示的示例数据集。"""
    if conn.execute("SELECT COUNT(*) AS c FROM variety").fetchone()["c"]:
        return
    demo = [
        ("白菜", "元/公斤"), ("萝卜", "元/公斤"), ("西红柿", "元/公斤"),
        ("黄瓜", "元/公斤"), ("土豆", "元/公斤"),
    ]
    conn.executemany("INSERT INTO variety(name, unit) VALUES (?,?)", demo)
    # 初始菜篮：2026-01 生效
    cur = conn.execute(
        "INSERT INTO basket(effect_month, note) VALUES (?,?)",
        ("2026-01", "初始菜篮（五品种等权）"),
    )
    basket_id = cur.lastrowid
    rows = conn.execute("SELECT id FROM variety ORDER BY id").fetchall()
    conn.executemany(
        "INSERT INTO basket_item(basket_id, variety_id, weight) VALUES (?,?,1)",
        [(basket_id, r["id"]) for r in rows],
    )
    # 2026-01 ~ 2026-04 的演示月均价（其中 2026-04 黄瓜故意留空，演示断点）
    prices = {
        "2026-01": (2.0, 1.5, 5.0, 4.0, 2.4),
        "2026-02": (2.1, 1.4, 5.2, 4.3, 2.5),
        "2026-03": (1.9, 1.6, 4.8, 4.5, 2.3),
        "2026-04": (2.2, 1.7, 5.1, None, 2.6),  # 黄瓜缺价
    }
    for month, vals in prices.items():
        for vid, price in zip([r["id"] for r in rows], vals):
            if price is not None:
                conn.execute(
                    "INSERT INTO price(variety_id, month, price) VALUES (?,?,?)",
                    (vid, month, price),
                )
