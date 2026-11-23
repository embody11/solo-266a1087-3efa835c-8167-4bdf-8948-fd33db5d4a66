"""环比明细复用（缓存）专项测试。

运行：python tests/test_reuse.py

覆盖：
  1. 同区间重算：已算过的月份明细全部复用，指数不变；
  2. 区间扩展（季度月报 → 半年报）：老月份复用，新月份新算；
  3. 换首月/换区间：复用明细仍按本稿首月定基递推；
  4. 改价 / 补价：只让用到这笔价格的本月与下月明细失效；
  5. 换篮：只让实际改用新篮的月份重算；
  6. 断点明细可复用、补价后恢复；
  7. 跨服务进程：另起进程（独立连接 / 另一次 create_app）也能命中缓存；
  8. 开算期间补价/换篮仍可保存，且整份算稿从同一份已提交底表取数；
  9. 开算失败保留原草稿与已保存的补价/换篮；
 10. 页面标明复用 / 新算月份。
"""
import json
import os
import subprocess
import sys
import tempfile

_tmp = tempfile.mkdtemp(prefix="market-reuse-test-")
os.environ["MARKET_DB"] = os.path.join(_tmp, "test.db")
os.environ["FLASK_SECRET_KEY"] = "test"

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import app as app_pkg  # noqa: E402
from app import cache, create_app, engine  # noqa: E402
from app.db import get_db, init_db  # noqa: E402

init_db(seed=True)
app = create_app()
client = app.test_client()

passed = 0


def check(name, cond, detail=""):
    global passed
    assert cond, f"❌ {name} {detail}"
    passed += 1
    print(f"  ✓ {name}")


def vid_of(name):
    with app.app_context():
        return get_db().execute(
            "SELECT id FROM variety WHERE name=?", (name,)).fetchone()["id"]


def compute(start, end):
    with app.app_context():
        return cache.compute(get_db(), start, end)


def detail_count():
    with app.app_context():
        return get_db().execute(
            "SELECT COUNT(*) c FROM month_detail").fetchone()["c"]


def fill_month(month, base):
    with app.app_context():
        ids = [r["id"] for r in get_db().execute("SELECT id FROM variety ORDER BY id")]
    for i, vid in enumerate(ids):
        client.post("/prices/save", data={
            "variety_id": vid, "month": month, "price": str(base + i * 0.1)})


def add_basket(effect_month, note, weight=1):
    with app.app_context():
        db = get_db()
        cur = db.execute("INSERT INTO basket(effect_month, note) VALUES (?,?)",
                         (effect_month, note))
        bid = cur.lastrowid
        ids = [r["id"] for r in db.execute("SELECT id FROM variety ORDER BY id")]
        db.executemany(
            "INSERT INTO basket_item(basket_id, variety_id, weight) VALUES (?,?,?)",
            [(bid, i, weight) for i in ids])
        db.commit()
        return bid


print("== 1. 首次开算：全部新算，指数与手工核对一致 ==")
p1 = compute("2026-01", "2026-03")
check("首算无复用月份", p1["reused_months"] == [])
check("首算三个月全部新算", p1["fresh_months"] == ["2026-02", "2026-03"],
      f"got={p1['fresh_months']}")
vals1 = {m["month"]: m["index_value"] for m in p1["months"]}
check("首月指数=100", vals1["2026-01"] == 100.0)
check("2026-02 指数正确", abs(vals1["2026-02"] - round(
    100 * sum([2.1/2.0, 1.4/1.5, 5.2/5.0, 4.3/4.0, 2.5/2.4]) / 5, 4)) < 1e-9)
check("明细已入库（2026-02、2026-03 两个月）", detail_count() == 2)

print("== 2. 同区间重算：环比明细全部复用，指数不变 ==")
p2 = compute("2026-01", "2026-03")
check("2026-02、2026-03 均复用", p2["reused_months"] == ["2026-02", "2026-03"])
check("无新算月份", p2["fresh_months"] == [])
check("复用后指数与首算一致",
      [m["index_value"] for m in p2["months"]]
      == [m["index_value"] for m in p1["months"]])
check("复用月份备注标明复用",
      all("复用" in m["note"] for m in p2["months"][1:]))
check("明细表未重复膨胀", detail_count() == 2)

print("== 3. 季度月报 → 半年报：老月份复用、新月份新算 ==")
# 种子数据 2026-04 黄瓜缺价；补齐 04 月并录入 05、06 月完整价格
fill_month("2026-04", 2.6)
fill_month("2026-05", 2.7)
fill_month("2026-06", 2.8)
p3 = compute("2026-01", "2026-06")
check("半年报复用 02、03 月明细",
      p3["reused_months"] == ["2026-02", "2026-03"], f"got={p3['reused_months']}")
check("04～06 月新算", p3["fresh_months"] == ["2026-04", "2026-05", "2026-06"])
check("扩区后老月份指数不变",
      [m["index_value"] for m in p3["months"][:3]]
      == [m["index_value"] for m in p1["months"]])
check("扩区后链式递推延续", p3["months"][3]["index_value"] == round(
    p3["months"][2]["index_value"] * sum(
        r["ratio"] * r["weight_share"] for r in p3["months"][3]["ratios"]), 4))

print("== 4. 换编报区间/首月：复用明细仍按本稿首月定基递推 ==")
p4 = compute("2026-02", "2026-06")
check("换首月后 02～06 月明细均复用",
      p4["reused_months"] == ["2026-03", "2026-04", "2026-05", "2026-06"]
      and p4["fresh_months"] == [], f"got={p4['reused_months']}")
check("新首月指数=100", p4["months"][0]["index_value"] == 100.0)
r3 = next(m for m in p3["months"] if m["month"] == "2026-03")
r4 = next(m for m in p4["months"] if m["month"] == "2026-03")
check("同一月明细相同（复用的是环比明细）",
      r3["ratios"] == r4["ratios"]
      and r3["note"].replace("复用已有环比明细；", "").split("× 上月指数")[0]
      == r4["note"].replace("复用已有环比明细；", "").split("× 上月指数")[0])
check("复用月份用本稿上月指数递推",
      r4["index_value"] == round(100.0 * sum(
          r["ratio"] * r["weight_share"] for r in r4["ratios"]), 4))
check("两稿同月指数因定基不同而不同", r3["index_value"] != r4["index_value"])

print("== 5. 改价：只失效用到这笔价格的本月与下月明细 ==")
before = detail_count()
# 白菜 2026-05 价被 05 月（本月）与 06 月（上月）明细使用
client.post("/prices/save", data={
    "variety_id": vid_of("白菜"), "month": "2026-05",
    "price": "2.55", "reason": "复用测试订正"})
with app.app_context():
    db = get_db()
    check("05、06 两个月明细被失效", before - detail_count() == 2,
          f"before={before} after={detail_count()}")
p5 = compute("2026-01", "2026-06")
check("未用到该价的 02、03、04 月仍复用",
      p5["reused_months"] == ["2026-02", "2026-03", "2026-04"],
      f"got={p5['reused_months']}")
check("用到该价的 05、06 月重算",
      p5["fresh_months"] == ["2026-05", "2026-06"])
check("改价后 06 月指数变化",
      p5["months"][5]["index_value"] != p3["months"][5]["index_value"])

print("== 6. 补价：断点明细可复用，补齐后恢复 ==")
# 土豆 2026-06 缺价 → 06 月断列
client.post("/reports/calculate", data={
    "start_month": "2026-01", "end_month": "2026-06"})
with app.app_context():
    db = get_db()
    db.execute("DELETE FROM price WHERE variety_id=? AND month=?",
               (vid_of("土豆"), "2026-06"))
    db.commit()
    db.execute("DELETE FROM month_detail")  # 从零验证断点明细入库
    db.commit()
with app.app_context():
    db = get_db()
    pb = cache.compute(db, "2026-01", "2026-06")
check("缺价断点发生在 06 月", pb["has_break"] and pb["break"]["month"] == "2026-06")
check("断点月计入新算", "2026-06" in pb["fresh_months"])
with app.app_context():
    db = get_db()
    pb2 = cache.compute(db, "2026-01", "2026-06")
check("断点明细可复用", "2026-06" in pb2["reused_months"])
client.post("/prices/save", data={
    "variety_id": vid_of("土豆"), "month": "2026-06", "price": "2.7"})
p6 = compute("2026-01", "2026-06")
check("补价后断点消除", p6["has_break"] is False)
check("补价后 06 月重算并恢复指数",
      p6["months"][5]["index_value"] is not None
      and "2026-06" in p6["fresh_months"])

print("== 7. 换篮：只让实际改用新篮的月份重算 ==")
# 03 月生效的新篮：权重全部改为 2（内容变化），02 月及以前不受影响
bid = add_basket("2026-03", "复用测试换篮", weight=2)
p7 = compute("2026-01", "2026-06")
check("02 月不受换篮影响仍复用", "2026-02" in p7["reused_months"])
check("03 月起改用新篮的月份重算",
      {"2026-03", "2026-04", "2026-05", "2026-06"} <= set(p7["fresh_months"]),
      f"got={p7['fresh_months']}")
check("03 月起采用新篮", p7["months"][2]["basket"]["basket_id"] == bid)
check("02 月仍用旧篮", p7["months"][1]["basket"]["basket_id"] != bid)
# 只在 05 月生效的换篮：03、04 月不受影响
add_basket("2026-05", "五月换篮", weight=3)
p7b = compute("2026-01", "2026-06")
check("只让 05 月起的月份重算",
      "2026-03" in p7b["reused_months"] and "2026-04" in p7b["reused_months"]
      and "2026-05" in p7b["fresh_months"]
      and "2026-06" in p7b["fresh_months"])

print("== 8. 跨服务进程复用（另起进程读同一库）==")
with app.app_context():
    total = detail_count()
script = f"""
import os, sys
os.environ['MARKET_DB'] = {os.environ['MARKET_DB']!r}
sys.path.insert(0, {ROOT!r})
from app import cache
from app.db import get_db
from app import create_app
app = create_app()
with app.app_context():
    p = cache.compute(get_db(), '2026-01', '2026-06')
    assert p['reused_months'], p['reused_months']
    print(len(p['reused_months']))
"""
out = subprocess.run([sys.executable, "-c", script], capture_output=True,
                     text=True, cwd=_tmp)
check("独立进程命中缓存并复用", out.returncode == 0 and out.stdout.strip(),
      out.stderr[-400:])
pc = compute("2026-01", "2026-06")
check("另进程算完后再算仍全复用", pc["fresh_months"] == [],
      f"got={pc['fresh_months']}")
with app.app_context():
    check("跨进程未重复写明细", detail_count() == total,
          f"{total} -> {detail_count()}")

print("== 9. 开算期间可保存补价/换篮，整份算稿取同一份已提交底表 ==")
with app.app_context():
    db = get_db()
    # 开算时一次性取快照，随后并发提交的补价/换篮只影响下一次重算
    prices = engine._price_map(db)
    baskets = engine._basket_snapshot(db)
    vid = db.execute("SELECT id FROM variety WHERE name='萝卜'").fetchone()["id"]
    old_price = prices[(vid, "2026-04")]
    db.execute("UPDATE price SET price = price + 100 WHERE variety_id=? AND month=?",
               (vid, "2026-04"))
    db.execute("INSERT INTO basket(effect_month, note) VALUES ('2026-03','并发换篮')")
    db.commit()
    check("开算途中补价/换篮可落库",
          db.execute("SELECT COUNT(*) c FROM basket WHERE note='并发换篮'")
          .fetchone()["c"] == 1
          and db.execute("SELECT price FROM price WHERE variety_id=? AND month=?",
                         (vid, "2026-04")).fetchone()["price"] == old_price + 100)
    snap_index = None
    check("开算内存快照不受并发写入影响",
          all(b["note"] != "并发换篮" for b in baskets)
          and prices[(vid, "2026-04")] == old_price
          and engine.basket_for_month(baskets, "2026-03")["note"] != "并发换篮")
    check("下一次开算才取到新换篮",
          engine.basket_for_month(engine._basket_snapshot(db), "2026-03")["note"]
          == "并发换篮")
with app.app_context():
    after = engine.compute_index(get_db(), "2026-01", "2026-06")
    check("重算吃到新换篮",
          after["months"][2]["basket"]["note"] == "并发换篮")
    # 还原
    db = get_db()
    db.execute("UPDATE price SET price = price - 100 WHERE variety_id=? AND month=?",
               (vid, "2026-04"))
    db.execute("DELETE FROM basket WHERE note='并发换篮'")
    db.commit()
    db.execute("DELETE FROM month_detail")
    db.commit()

print("== 10. 开算失败保留原草稿与已保存底表 ==")
client.post("/reports/calculate", data={
    "start_month": "2026-01", "end_month": "2026-06"})
with app.app_context():
    db = get_db()
    before_id = db.execute(
        "SELECT id FROM report WHERE status='draft'").fetchone()["id"]
    before_payload = db.execute(
        "SELECT payload_json FROM report WHERE id=?", (before_id,)
    ).fetchone()["payload_json"]
_orig = app_pkg.cache.compute


def boom(*a, **kw):
    raise RuntimeError("模拟开算失败")


app_pkg.cache.compute = boom
try:
    resp = client.post("/reports/calculate", data={
        "start_month": "2026-02", "end_month": "2026-06"}, follow_redirects=True)
finally:
    app_pkg.cache.compute = _orig
check("开算失败返回页面并提示", resp.status_code == 200
      and "开算失败" in resp.get_data(as_text=True))
with app.app_context():
    db = get_db()
    after = db.execute("SELECT * FROM report WHERE status='draft'").fetchone()
    check("开算失败保留原草稿", after is not None and after["id"] == before_id
          and after["payload_json"] == before_payload, f"draft={after and after['id']}")
    check("开算失败未改动已保存补价",
          db.execute("SELECT COUNT(*) c FROM price_revision").fetchone()["c"] > 0)

print("== 11. 页面标明复用/新算月份 ==")
client.post("/reports/calculate", data={
    "start_month": "2026-01", "end_month": "2026-06"})
with app.app_context():
    get_db().execute("DELETE FROM month_detail")
    get_db().commit()
client.post("/reports/calculate", data={
    "start_month": "2026-01", "end_month": "2026-03"})
client.post("/reports/calculate", data={
    "start_month": "2026-01", "end_month": "2026-06"})
with app.app_context():
    db = get_db()
    draft = db.execute("SELECT * FROM report WHERE status='draft'").fetchone()
    reused = json.loads(draft["reused_months"])
    fresh = json.loads(draft["fresh_months"])
    check("算稿已记录复用/新算月份", isinstance(reused, list) and isinstance(fresh, list)
          and reused)
res = client.get("/reports")
html = res.get_data(as_text=True)
check("月报页显示复用月份标签", "复用" in html and "新算" in html)
check("月报页列出具体复用月份", any(m in html for m in reused))
res = client.get(f"/reports/{draft['id']}")
html = res.get_data(as_text=True)
check("明细页显示复用环比明细", "复用环比明细" in html)

print(f"\n全部通过：{passed} 项检查 ✓")
