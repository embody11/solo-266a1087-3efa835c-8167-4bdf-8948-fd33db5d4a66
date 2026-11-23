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
    price_rows = conn.execute(
        "SELECT variety_id, month, price FROM price ORDER BY variety_id, month"
    ).fetchall()
    price_canon = json.dumps(
        [[r["variety_id"], r["month"], round(r["price"], 6)] for r in price_rows],
        ensure_ascii=False, sort_keys=True,
    )
    basket_rows = conn.execute(
        """
        SELECT b.effect_month, bi.variety_id, bi.weight, b.note
        FROM basket b JOIN basket_item bi ON bi.basket_id = b.id
        ORDER BY b.effect_month, b.id, bi.variety_id
        """
    ).fetchall()
    basket_canon = json.dumps(
        [[r["effect_month"], r["variety_id"], round(r["weight"], 6), r["note"]]
         for r in basket_rows],
        ensure_ascii=False, sort_keys=True,
    )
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


def _price_map(conn):
    return {
        (r["variety_id"], r["month"]): r["price"]
        for r in conn.execute("SELECT variety_id, month, price FROM price")
    }


def compute_index(conn, start_month, end_month):
    """按月递推菜篮加权价格指数。

    规则：
      1. 首月指数 = 100；
      2. 之后每月取当月已生效的最新菜篮，对“本月价/上月价”之比
         做加权平均（权重按菜篮内品种归一化），再乘上月指数；
      3. 菜篮内任一品种缺本月价或上月价（含换篮引入的新品种无上月价），
         自该月起停列指数，并在 break 中注明缺哪个品种、哪个月的价；
      4. 断点之后的月份一律停列，补价/换篮后重新计算即可恢复。
    返回可直接 JSON 序列化的编报稿 payload。
    """
    validate_span(start_month, end_month)
    months = month_range(start_month, end_month)
    prices = _price_map(conn)
    variety_name = {
        r["id"]: r["name"]
        for r in conn.execute("SELECT id, name FROM variety")
    }

    rows = []
    prev_index = None
    break_info = None
    stopped = False

    for idx, month in enumerate(months):
        basket = get_basket_for_month(conn, month)
        row = {
            "month": month,
            "basket": None,
            "index_value": None,
            "ratios": [],
            "note": "",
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

        if missing:
            stopped = True
            break_info = _make_break(month, missing)
            row["note"] = "存在缺价，自本月起停列指数"
            rows.append(row)
            continue

        weighted_avg = sum(r["ratio"] * r["weight_share"] for r in ratios)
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
    }


def _make_break(month, missing):
    parts = [f"{m['which']} {m['month']} {m['variety']}价" for m in missing]
    return {
        "month": month,
        "kind": "missing_price",
        "missing": missing,
        "message": f"自 {month} 起停列指数；缺价：" + "、".join(parts),
    }
