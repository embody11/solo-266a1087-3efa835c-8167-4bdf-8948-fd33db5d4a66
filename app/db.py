"""SQLite schema and connection helpers."""
import os
import sqlite3
import time

from flask import g


def db_path():
    """当前数据库路径（运行期读取环境变量，便于测试/部署切库）。"""
    return os.environ.get("MARKET_DB", os.path.join(os.getcwd(), "market.db"))


# 兼容旧引用：导入时快照，运行期请用 db_path()
DB_PATH = db_path()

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

-- 环比明细缓存：同一月份、同一「菜篮 + 篮内品种本月/上月价」组合
-- 可跨编报区间、跨算稿、跨服务进程复用（持久化在库里）
CREATE TABLE IF NOT EXISTS month_detail (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    month        TEXT NOT NULL CHECK (length(month) = 7), -- YYYY-MM
    signature    TEXT NOT NULL,
    detail_json  TEXT NOT NULL,
    created_at   TEXT NOT NULL DEFAULT (datetime('now','localtime')),
    UNIQUE(month, signature)
);

-- 环比明细实际用到的价格键。改价/补价时据此定位「本月」与「下月」
-- 受影响的明细，只让真正用到这笔价格的月份重算。
CREATE TABLE IF NOT EXISTS month_detail_price (
    detail_id  INTEGER NOT NULL REFERENCES month_detail(id) ON DELETE CASCADE,
    variety_id INTEGER NOT NULL,
    month      TEXT NOT NULL, -- 价格所属月份（明细本月或上月）
    PRIMARY KEY(detail_id, variety_id, month)
);

CREATE INDEX IF NOT EXISTS idx_month_detail_price
    ON month_detail_price(variety_id, month);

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
    -- 本份算稿里实际复用 / 新算的环比月份（JSON 数组）
    reused_months TEXT NOT NULL DEFAULT '[]',
    fresh_months  TEXT NOT NULL DEFAULT '[]',
    error_note    TEXT NOT NULL DEFAULT '',
    published_at  TEXT,
    created_at    TEXT NOT NULL DEFAULT (datetime('now','localtime'))
);
"""


def get_db():
    if "db" not in g:
        conn = sqlite3.connect(db_path(), timeout=30)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        # 多进程（Gunicorn 多 worker）共用同一库：WAL + 忙等，避免读写互锁
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA busy_timeout = 30000")
        g.db = conn
    return g.db


def close_db(_exc=None):
    conn = g.pop("db", None)
    if conn is not None:
        conn.close()


def init_db(seed=True, retries=8):
    """Create schema and optionally seed demo varieties/basket/prices.

    多个服务进程可能同时首次启动（Gunicorn 多 worker / 滚动重启），
    建表、补列、播种均按幂等处理，并对短暂的写锁竞争重试。
    """
    last_exc = None
    for attempt in range(retries):
        conn = sqlite3.connect(db_path(), timeout=30)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA busy_timeout = 30000")
            conn.execute("PRAGMA journal_mode = WAL")
            conn.execute("PRAGMA foreign_keys = ON")
            conn.executescript(SCHEMA)
            _migrate(conn)
            if seed:
                _seed(conn)
            conn.commit()
            return
        except sqlite3.OperationalError as exc:  # database is locked 等
            last_exc = exc
            conn.rollback()
            time.sleep(0.1 * (attempt + 1))
        finally:
            conn.close()
    raise last_exc


def _migrate(conn):
    """给既有库补列（CREATE TABLE IF NOT EXISTS 不会补新列）。

    多个服务进程可能同时启动，重复 ALTER 会报「duplicate column」，
    这里按列存在性判断并吞掉并发竞争导致的重复错误，保证幂等。
    """
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(report)")}
    for name in ("reused_months", "fresh_months"):
        if name not in cols:
            try:
                conn.execute(
                    f"ALTER TABLE report ADD COLUMN {name} "
                    "TEXT NOT NULL DEFAULT '[]'")
            except sqlite3.OperationalError as exc:
                if "duplicate column" not in str(exc).lower():
                    raise


def _seed(conn):
    """首次运行时播种一个可直接演示的示例数据集。

    多个 worker 同时首次启动时可能并发播种，UNIQUE 冲突视为已被别处
    播过种，直接跳过，保证幂等。
    """
    try:
        if conn.execute("SELECT COUNT(*) AS c FROM variety").fetchone()["c"]:
            return
    except sqlite3.OperationalError:
        return
    demo = [
        ("白菜", "元/公斤"), ("萝卜", "元/公斤"), ("西红柿", "元/公斤"),
        ("黄瓜", "元/公斤"), ("土豆", "元/公斤"),
    ]
    try:
        conn.executemany("INSERT INTO variety(name, unit) VALUES (?,?)", demo)
        # 初始菜篮：2026-01 生效
        cur = conn.execute(
            "INSERT INTO basket(effect_month, note) VALUES (?,?)",
            ("2026-01", "初始菜篮（五品种等权）"),
        )
    except sqlite3.IntegrityError:
        conn.rollback()
        return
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
