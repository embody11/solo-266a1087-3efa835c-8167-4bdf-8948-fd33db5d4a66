"""Index calculation engine and base-table fingerprints."""
import hashlib
import json


def shift_month(month, delta):
    """'YYYY-MM' 加减月数，返回 'YYYY-MM'。"""
    y, m = int(month[:4]), int(month[5:7])
    total = y * 12 + (m - 1) + delta
    return f"{total // 12:04d}-{total % 12 + 1:02d}"


def month_range(start, end):
    """含首尾的闭区间月份序列。"""
    if start > end:
        raise ValueError("起始月晚于截止月")
    out, cur = [], start
    while cur <= end:
        out.append(cur)
        cur = shift_month(cur, 1)
    return out


def validate_span(start, end):
    for label, value in (("起始月", start), ("截止月", end)):
        if not (isinstance(value, str) and len(value) == 7
                and value[4] == "-" and value[:4].isdigit()
                and value[5:].isdigit() and 1 <= int(value[5:7]) <= 12):
            raise ValueError(f"{label}格式应为 YYYY-MM")
    if start > end:
        raise ValueError("起始月不能晚于截止月")


def table_hashes(conn):
    """对价格表与菜篮表的当前内容分别取规范哈希。

    任何补价、订正、换篮（含删除）都会改变哈希；
    报告开算时记录，发布前比对，不一致即拒绝发布。
    """
    return hashes_from_snapshot(*read_snapshot(conn))


def hashes_from_snapshot(prices, baskets):
    """用同一份底表快照取价格表 / 菜篮表指纹（规范顺序与内容同 table_hashes）。"""
    price_rows = sorted(prices.items(), key=lambda kv: (kv[0][0], kv[0][1]))
    price_canon = json.dumps(
        [[vid, month, round(price, 6)] for (vid, month), price in price_rows],
        ensure_ascii=False, sort_keys=True,
    )
    basket_rows = []
    for b in sorted(baskets, key=lambda b: (b["effect_month"], b["basket_id"])):
        for item in sorted(b["entries"], key=lambda it: it["variety_id"]):
            basket_rows.append(
                [b["effect_month"], item["variety_id"],
                 round(item["weight"], 6), b["note"]])
    basket_canon = json.dumps(basket_rows, ensure_ascii=False, sort_keys=True)
    return (
        hashlib.sha256(price_canon.encode("utf-8")).hexdigest(),
        hashlib.sha256(basket_canon.encode("utf-8")).hexdigest(),
    )


def get_basket_for_month(conn, month):
    """取当月已生效的最新菜篮（生效月 <= 当月，取最大生效月；同批取最新 id）。

    返回 {"basket_id", "effect_month", "note", "entries": [{variety_id,name,weight}]}
    无任何已生效菜篮时返回 None。
    """
    basket = conn.execute(
        """SELECT * FROM basket
           WHERE effect_month <= ?
           ORDER BY effect_month DESC, id DESC LIMIT 1""",
        (month,),
    ).fetchone()
    if basket is None:
        return None
    items = conn.execute(
        """SELECT bi.variety_id, v.name, v.unit, bi.weight
           FROM basket_item bi JOIN variety v ON v.id = bi.variety_id
           WHERE bi.basket_id = ? ORDER BY bi.variety_id""",
        (basket["id"],),
    ).fetchall()
    return {
        "basket_id": basket["id"],
        "effect_month": basket["effect_month"],
        "note": basket["note"],
        "entries": [dict(r) for r in items],
    }


def read_snapshot(conn):
    """一次性读入价格与菜篮底表，供整份算稿与指纹共用同一份数据。"""
    return _price_map(conn), _basket_snapshot(conn)


def read_snapshot_consistent(conn):
    """在同一读事务里读取价格与菜篮，得到一致的底表快照。

    并发的补价/换篮在提交前不可见，整份算稿与开算指纹都基于同一个已提交
    状态；读事务随即结束，开算期间其他请求仍可照常写入。
    """
    try:
        conn.execute("BEGIN")
    except Exception:
        pass  # 已有事务时直接沿用当前事务的读视图
    try:
        return read_snapshot(conn)
    finally:
        conn.commit()


def _price_map(conn):
    return {
        (r["variety_id"], r["month"]): r["price"]
        for r in conn.execute("SELECT variety_id, month, price FROM price")
    }


def _basket_snapshot(conn):
    """一次读入全部菜篮与篮内品种，保证整份算稿用同一份已提交的底表。

    返回按 (effect_month, id) 排列的列表；取某月菜篮时在内存里挑选，
    避免逐月回查底表期间被并发补价/换篮“看”到半新半旧的数据。
    """
    baskets = []
    by_id = {}
    for r in conn.execute("SELECT * FROM basket ORDER BY effect_month, id"):
        b = {
            "basket_id": r["id"],
            "effect_month": r["effect_month"],
            "note": r["note"],
            "entries": [],
        }
        baskets.append(b)
        by_id[r["id"]] = b
    for r in conn.execute(
        """SELECT bi.basket_id, bi.variety_id, v.name, v.unit, bi.weight
           FROM basket_item bi JOIN variety v ON v.id = bi.variety_id
           ORDER BY bi.variety_id"""
    ):
        by_id[r["basket_id"]]["entries"].append({
            "variety_id": r["variety_id"],
            "name": r["name"],
            "unit": r["unit"],
            "weight": r["weight"],
        })
    return baskets


def basket_for_month(baskets, month):
    """在内存快照里取当月已生效的最新菜篮（规则同 get_basket_for_month）。"""
    chosen = None
    for b in baskets:
        if b["effect_month"] <= month:
            if chosen is None or (b["effect_month"], b["basket_id"]) > \
                    (chosen["effect_month"], chosen["basket_id"]):
                chosen = b
    return chosen


def compute_index(conn, start_month, end_month, detail_provider=None,
                  snapshot=None):
    """按月递推菜篮加权价格指数。

    规则：
      1. 首月指数 = 100；
      2. 之后每月取当月已生效的最新菜篮，对“本月价/上月价”之比
         做加权平均（权重按菜篮内品种归一化），再乘上月指数；
      3. 菜篮内任一品种缺本月价或上月价（含换篮引入的新品种无上月价），
         自该月起停列指数，并在 break 中注明缺哪个品种、哪个月的价；
      4. 断点之后的月份一律停列，补价/换篮后重新计算即可恢复。
    返回可直接 JSON 序列化的编报稿 payload。

    ``detail_provider(month, basket, prev_month, prices)`` 可选：返回
    ``(detail, reused)``，用于复用已算过的月份环比明细；detail 含
    ``missing`` / ``ratios`` / ``weighted_avg``。为 None 时现场逐品种求价比。
    detail 只提供“本月环比”，指数仍由本稿上月指数递推。

    底表（价格、菜篮）在开算时一次性读入内存快照，整份算稿都从同一份
    已提交的数据取数（也可传入 ``snapshot=(prices, baskets)`` 复用同一份
    快照取指纹）；开算期间新保存的补价/换篮留到下一次重算才生效。
    """
    validate_span(start_month, end_month)
    months = month_range(start_month, end_month)
    prices, baskets = snapshot if snapshot is not None else read_snapshot(conn)

    rows = []
    prev_index = None
    break_info = None
    stopped = False
    reused_months, fresh_months = [], []

    for idx, month in enumerate(months):
        basket = basket_for_month(baskets, month)
        row = {
            "month": month,
            "basket": None,
            "index_value": None,
            "ratios": [],
            "note": "",
            "reused": False,
        }
        if basket is None:
            stopped = True
            break_info = {
                "month": month,
                "kind": "no_basket",
                "message": f"{month} 没有已生效的菜篮，无法计算指数",
                "missing": [],
            }
            rows.append(row)
            continue

        row["basket"] = {
            "basket_id": basket["basket_id"],
            "effect_month": basket["effect_month"],
            "note": basket["note"],
        }

        if stopped:
            row["note"] = "指数已停列（见断点说明）"
            rows.append(row)
            continue

        if idx == 0:
            # 首月：指数记 100；同时核对首月菜篮品种价格是否齐备
            missing = []
            for item in basket["entries"]:
                if (item["variety_id"], month) not in prices:
                    missing.append({
                        "variety": item["name"],
                        "month": month,
                        "which": "本月",
                    })
            if missing:
                stopped = True
                break_info = _make_break(month, missing)
                row["note"] = "首月菜篮存在缺价，指数停列"
            else:
                row["index_value"] = 100.0
                row["note"] = "基期月，指数记 100"
                prev_index = 100.0
            rows.append(row)
            continue

        prev_month = shift_month(month, -1)
        detail, reused = None, False
        if detail_provider is not None:
            detail, reused = detail_provider(month, basket, prev_month, prices)
        if detail is None:
            detail = _month_detail(basket, month, prev_month, prices)
            reused = False

        missing, ratios = detail["missing"], detail["ratios"]
        if missing:
            stopped = True
            break_info = _make_break(month, missing)
            row["note"] = "存在缺价，自本月起停列指数"
            (reused_months if reused else fresh_months).append(month)
            row["reused"] = reused
            rows.append(row)
            continue

        weighted_avg = detail["weighted_avg"]
        index_value = round(prev_index * weighted_avg, 4)
        row["ratios"] = [
            {
                "variety": r["variety"],
                "weight_share": round(r["weight_share"], 6),
                "prev_price": r["prev_price"],
                "cur_price": r["cur_price"],
                "ratio": round(r["ratio"], 6),
            }
            for r in ratios
        ]
        row["index_value"] = index_value
        row["note"] = f"加权平均环比 {weighted_avg:.6f} × 上月指数 {prev_index}"
        if reused:
            row["note"] = "复用已有环比明细；" + row["note"]
        (reused_months if reused else fresh_months).append(month)
        row["reused"] = reused
        prev_index = index_value
        rows.append(row)

    # 断点后剩余月份补停列标记
    for row in rows:
        if stopped and row["index_value"] is None and not row["note"]:
            row["note"] = "指数已停列（见断点说明）"

    return {
        "start_month": start_month,
        "end_month": end_month,
        "months": rows,
        "break": break_info,
        "has_break": break_info is not None,
        "reused_months": reused_months,
        "fresh_months": fresh_months,
    }


def _month_detail(basket, month, prev_month, prices):
    """现场算某月的环比明细：逐品种取本月价/上月价、归一化权重与价比。"""
    missing, ratios = [], []
    total_weight = sum(it["weight"] for it in basket["entries"])
    for item in basket["entries"]:
        vid = item["variety_id"]
        cur_price = prices.get((vid, month))
        prev_price = prices.get((vid, prev_month))
        if cur_price is None:
            missing.append({"variety": item["name"], "month": month,
                            "which": "本月"})
        if prev_price is None:
            missing.append({"variety": item["name"], "month": prev_month,
                            "which": "上月"})
        if cur_price is not None and prev_price is not None:
            ratios.append({
                "variety_id": vid,
                "variety": item["name"],
                "weight": item["weight"],
                "weight_share": item["weight"] / total_weight,
                "prev_price": prev_price,
                "cur_price": cur_price,
                "ratio": cur_price / prev_price,
            })
    return {
        "missing": missing,
        "ratios": ratios,
        "weighted_avg": (
            None if missing
            else sum(r["ratio"] * r["weight_share"] for r in ratios)
        ),
    }


def _make_break(month, missing):
    parts = [f"{m['which']} {m['month']} {m['variety']}价" for m in missing]
    return {
        "month": month,
        "kind": "missing_price",
        "missing": missing,
        "message": f"自 {month} 起停列指数；缺价：" + "、".join(parts),
    }
