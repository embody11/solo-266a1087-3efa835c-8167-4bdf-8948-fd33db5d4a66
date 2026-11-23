"""环比明细缓存：同月、同菜篮、同篮内本月/上月价 → 直接复用已算过的环比明细。

缓存持久化在 SQLite（``month_detail`` / ``month_detail_price`` 两张表）里，
因此换编报区间、跨算稿、跨服务进程（Gunicorn 多 worker）都能命中。缓存只
保存某一月份的「环比明细」（逐品种权重、本月价、上月价、价比、加权平均），
不保存指数；指数始终由各算稿按自己首月的定基逐月递推，所以复用明细的
月份仍用本稿的上月指数往下算。

失效规则：
  * 明细按「月份 + 内容签名」寻址。签名覆盖当月采用菜篮的内容（篮内品种
    与权重）以及篮内每个品种的本月价、上月价；其中任何一项变化，签名即
    变化，旧明细自然不可命中。
  * 改价/补价后，按明细实际用到的价格键（``month_detail_price``）找出用到
    这笔价格的月份并删除对应明细：某品种某月的价会同时进入「该月（作为
    本月价）」和「下一个月（作为上月价）」的明细，两处都会失效。
  * 换篮只影响换篮生效月起改用新篮的月份：这些月份的签名包含菜篮内容，
    自然不再命中；未改用新篮的月份签名不变，仍可复用。
  * 权重归一化只依赖菜篮内的权重，与价格无关，因此复用明细得到的
    ``weight_share`` 与新算完全一致。

缓存读写使用一条独立连接并在每月明细后立即提交，避免开算过程长时间占住
写锁；补价、换篮等操作在开算期间仍可照常保存。
"""
import hashlib
import json
import sqlite3

from . import engine
from .db import db_path

SCHEMA_VERSION = 1


def _open_cache_db(path=None):
    conn = sqlite3.connect(path or db_path(), timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA busy_timeout = 30000")
    return conn


def basket_signature(basket):
    """菜篮内容签名：当月采用的菜篮中「品种、名称与权重」的完整内容。

    同内容的菜篮（无论篮号）环比明细必然相同，可直接复用；换篮后只有
    生效月起实际改用新篮、篮内品种或权重确有变化的月份，签名才变化。
    """
    if basket is None:
        return ["no_basket"]
    items = sorted(
        [it["variety_id"], it["name"], repr(float(it["weight"]))]
        for it in basket["entries"]
    )
    return [SCHEMA_VERSION, items]


def detail_signature(basket, prev_month, month, prices):
    """月份环比明细的缓存键。

    签名覆盖：当月采用菜篮的内容 + 篮内各品种的「本月价 / 上月价」。
    任一品种缺价时也照常生成签名（缺价按 None 计入），
    这样断点明细同样可复用，补价后签名变化自动重算。
    """
    payload = {
        "v": SCHEMA_VERSION,
        "month": month,
        "basket": basket_signature(basket),
        "prices": [
            [it["variety_id"], prices.get((it["variety_id"], prev_month)),
             prices.get((it["variety_id"], month))]
            for it in basket["entries"]
        ],
    }
    canon = json.dumps(payload, ensure_ascii=False, sort_keys=True,
                       separators=(",", ":"))
    return hashlib.sha256(canon.encode("utf-8")).hexdigest()


def load_detail(conn, month, signature):
    """命中则返回缓存的明细 dict；未命中返回 None。

    命中路径只读不写，多个进程同时开算时不会争用写锁。
    """
    row = conn.execute(
        "SELECT detail_json FROM month_detail WHERE month = ? AND signature = ?",
        (month, signature),
    ).fetchone()
    if row is None:
        return None
    return json.loads(row["detail_json"])


def store_detail(conn, month, signature, detail, keys=None):
    """写入（或覆盖）某月某签名的明细，并登记其用到的价格键。

    ``keys`` 为显式登记的 (variety_id, price_month) 集合，可包含缺价品种
    的价格键——缺价与否同样决定该月明细能否成立，补价时应一并失效。
    """
    conn.execute(
        """INSERT INTO month_detail(month, signature, detail_json)
           VALUES (?,?,?)
           ON CONFLICT(month, signature)
           DO UPDATE SET detail_json = excluded.detail_json""",
        (month, signature, json.dumps(detail, ensure_ascii=False)),
    )
    detail_id = conn.execute(
        "SELECT id FROM month_detail WHERE month = ? AND signature = ?",
        (month, signature)).fetchone()["id"]
    conn.execute("DELETE FROM month_detail_price WHERE detail_id = ?",
                 (detail_id,))
    used = set(keys or ())
    for r in detail.get("ratios", []):
        vid = r.get("variety_id")
        if vid is None:
            continue
        if r.get("prev_price") is not None:
            used.add((vid, engine.shift_month(month, -1)))
        if r.get("cur_price") is not None:
            used.add((vid, month))
    if used:
        conn.executemany(
            """INSERT OR IGNORE INTO month_detail_price
               (detail_id, variety_id, month) VALUES (?,?,?)""",
            [(detail_id, vid, m) for vid, m in sorted(used)])
    conn.commit()
    return detail_id


def invalidate_price(conn, variety_id, month):
    """某品种某月价格变动后，删除所有用到该价格的月份明细。

    该价格既是「month」当月的本月价，也是「month + 1」月的上月价，
    因此按明细登记的价格键即可同时定位这两个月份的明细。
    返回被删除的明细条数。
    """
    rows = conn.execute(
        """SELECT DISTINCT detail_id FROM month_detail_price
           WHERE variety_id = ? AND month = ?""",
        (variety_id, month),
    ).fetchall()
    ids = [r["detail_id"] for r in rows]
    if not ids:
        return 0
    placeholders = ",".join("?" for _ in ids)
    conn.execute(f"DELETE FROM month_detail WHERE id IN ({placeholders})", ids)
    conn.execute(
        f"DELETE FROM month_detail_price WHERE detail_id IN ({placeholders})", ids)
    return len(ids)


def _provider(cache_conn):
    """返回 engine.compute_index 用的明细提供器：命中即复用，否则新算并入库。"""

    def provide(month, basket, prev_month, prices):
        signature = detail_signature(basket, prev_month, month, prices)
        cached = load_detail(cache_conn, month, signature)
        if cached is not None:
            return cached, True
        detail = engine._month_detail(basket, month, prev_month, prices)
        # 登记篮内每个品种在本月、上月两个价格键（含缺价的），
        # 这样改价/补价都能定位到该月明细。
        keys = []
        for item in basket["entries"]:
            keys.append((item["variety_id"], month))
            keys.append((item["variety_id"], prev_month))
        store_detail(cache_conn, month, signature, detail, keys=keys)
        return detail, False

    return provide


def compute(conn, start_month, end_month, cache_path=None, snapshot=None):
    """带环比明细复用的编报入口，返回与 engine.compute_index 相同的 payload。

    ``conn`` 只用于读取底表；缓存走独立连接，读写互不长时间占锁。
    ``snapshot`` 可传入与取指纹共用的同一份底表快照。
    """
    cache_conn = _open_cache_db(cache_path)
    try:
        return engine.compute_index(
            conn, start_month, end_month,
            detail_provider=_provider(cache_conn),
            snapshot=snapshot)
    finally:
        cache_conn.close()
