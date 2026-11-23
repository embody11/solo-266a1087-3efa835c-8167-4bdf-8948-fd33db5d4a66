"""端到端测试：引擎规则 + Flask 全流程（断点 / 拒绝发布 / 整份换发）。

运行：MARKET_DB 指向临时库，python -I tests/test_app.py
"""
import os
import sys
import tempfile

_tmp = tempfile.mkdtemp(prefix="market-test-")
os.environ["MARKET_DB"] = os.path.join(_tmp, "test.db")
os.environ["FLASK_SECRET_KEY"] = "test"

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import create_app  # noqa: E402
from app.db import get_db, init_db  # noqa: E402
from app import engine  # noqa: E402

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
        db = get_db()
        return db.execute("SELECT id FROM variety WHERE name=?", (name,)).fetchone()["id"]


print("== 1. 种子数据与基础计算 ==")
with app.app_context():
    db = get_db()
    payload = engine.compute_index(db, "2026-01", "2026-03")
    vals = {m["month"]: m["index_value"] for m in payload["months"]}
    check("首月指数=100", vals["2026-01"] == 100.0)
    check("前三月无断点", payload["has_break"] is False)
    # 手工核对 2026-02：等权五品种，价比均值 × 100
    ratios = [2.1/2.0, 1.4/1.5, 5.2/5.0, 4.3/4.0, 2.5/2.4]
    expect = round(100 * sum(ratios) / 5, 4)
    check("2026-02 加权算法正确", abs(vals["2026-02"] - expect) < 1e-9,
          f"got={vals['2026-02']} expect={expect}")
    # 2026-03 链式递推
    ratios2 = [1.9/2.1, 1.6/1.4, 4.8/5.2, 4.5/4.3, 2.3/2.5]
    expect2 = round(expect * sum(ratios2) / 5, 4)
    check("2026-03 链式递推正确", abs(vals["2026-03"] - expect2) < 1e-9)

print("== 2. 缺价断点 ==")
with app.app_context():
    db = get_db()
    payload = engine.compute_index(db, "2026-01", "2026-04")
    check("检测到断点", payload["has_break"] is True)
    check("断点始于 2026-04", payload["break"]["month"] == "2026-04")
    names = [m["variety"] for m in payload["break"]["missing"]]
    check("断点注明缺黄瓜本月价", "黄瓜" in names and
          any(m["month"] == "2026-04" for m in payload["break"]["missing"]))
    apr = next(m for m in payload["months"] if m["month"] == "2026-04")
    check("断点月指数停列", apr["index_value"] is None)
    check("断点说明含品种与月份", "黄瓜" in payload["break"]["message"]
          and "2026-04" in payload["break"]["message"])

print("== 3. 补价后重算恢复 ==")
resp = client.post("/prices/save", data={
    "variety_id": vid_of("黄瓜"), "month": "2026-04",
    "price": "4.6", "reason": "补录测试"}, follow_redirects=True)
check("补录 HTTP 200", resp.status_code == 200)
with app.app_context():
    db = get_db()
    payload = engine.compute_index(db, "2026-01", "2026-04")
    check("补价后断点消除", payload["has_break"] is False)
    apr = next(m for m in payload["months"] if m["month"] == "2026-04")
    check("补价后指数恢复", apr["index_value"] is not None)
    rev = db.execute("SELECT * FROM price_revision ORDER BY id DESC LIMIT 1").fetchone()
    check("补录留痕且旧价为空", rev["old_price"] is None and rev["new_price"] == 4.6)

print("== 4. 菜篮整篮换交（新品种无上期价 → 断点）==")
client.post("/varieties", data={"name": "菠菜", "unit": "元/公斤"})
with app.app_context():
    db = get_db()
    spinach = db.execute("SELECT id FROM variety WHERE name='菠菜'").fetchone()["id"]
# 2026-03 起换篮：六品种等权，菠菜无 2026-02 价
with app.app_context():
    db = get_db()
    all_ids = [r["id"] for r in db.execute("SELECT id FROM variety ORDER BY id")]
    cur = db.execute("INSERT INTO basket(effect_month, note) VALUES (?,?)",
                     ("2026-03", "春季换篮加菠菜"))
    bid = cur.lastrowid
    db.executemany("INSERT INTO basket_item(basket_id, variety_id, weight) VALUES (?,?,1)",
                   [(bid, i) for i in all_ids])
    db.commit()
    payload = engine.compute_index(db, "2026-01", "2026-04")
    check("换篮月取新篮", payload["months"][2]["basket"]["basket_id"] == bid)
    check("新品种无上期价触发断点", payload["has_break"] is True
          and payload["break"]["month"] == "2026-03")
    check("断点注明菠菜缺上月(2026-02)价",
          any(m["variety"] == "菠菜" and m["month"] == "2026-02"
              for m in payload["break"]["missing"]))
    # 前两月仍用旧篮
    check("换篮前月份用旧篮", payload["months"][0]["basket"]["basket_id"] != bid)
# 补上菠菜历史价后恢复
for month, price in (("2026-02", 6.0), ("2026-03", 6.2), ("2026-04", 6.1)):
    client.post("/prices/save", data={
        "variety_id": spinach, "month": month, "price": str(price)})
with app.app_context():
    db = get_db()
    payload = engine.compute_index(db, "2026-01", "2026-04")
    check("补齐后断点消除", payload["has_break"] is False)
    # 权重归一化：六品种等权 → 每份 1/6
    share = payload["months"][2]["ratios"][0]["weight_share"]
    check("权重自动归一化", abs(share - 1/6) < 1e-6)

print("== 5. 开算→改价→拒绝发布 ==")
client.post("/reports/calculate", data={"start_month": "2026-01", "end_month": "2026-04"})
with app.app_context():
    db = get_db()
    draft = db.execute("SELECT * FROM report WHERE status='draft'").fetchone()
    draft_id = draft["id"]
    check("草稿已建并记录指纹", bool(draft["price_hash"]) and bool(draft["basket_hash"]))
# 开算后订正价格
client.post("/prices/save", data={
    "variety_id": vid_of("白菜"), "month": "2026-02",
    "price": "2.15", "reason": "源单订正"})
resp = client.post(f"/reports/{draft_id}/publish", follow_redirects=True)
check("拒绝发布返回 200（提示页）", resp.status_code == 200)
with app.app_context():
    db = get_db()
    r = db.execute("SELECT * FROM report WHERE id=?", (draft_id,)).fetchone()
    check("状态仍为草稿", r["status"] == "draft")
    check("拒绝原因已记录", "拒绝" in r["error_note"] or "重算" in r["error_note"])
    # 更正仍可查
    check("更正记录保留", db.execute(
        "SELECT COUNT(*) c FROM price_revision WHERE reason='源单订正'").fetchone()["c"] == 1)

print("== 6. 重算→发布成功 ==")
client.post("/reports/calculate", data={"start_month": "2026-01", "end_month": "2026-04"})
with app.app_context():
    db = get_db()
    draft_id = db.execute("SELECT id FROM report WHERE status='draft'").fetchone()["id"]
resp = client.post(f"/reports/{draft_id}/publish", follow_redirects=True)
check("发布成功", resp.status_code == 200)
with app.app_context():
    db = get_db()
    r = db.execute("SELECT * FROM report WHERE id=?", (draft_id,)).fetchone()
    check("状态=已发布 V1", r["status"] == "published" and r["version_no"] == 1
          and r["published_at"] is not None)
    first_published_id = draft_id

print("== 7. 整份换发：同区间再发布 V2，旧版保留 ==")
client.post("/prices/save", data={
    "variety_id": vid_of("土豆"), "month": "2026-03",
    "price": "2.35", "reason": "二次订正"})
client.post("/reports/calculate", data={"start_month": "2026-01", "end_month": "2026-04"})
with app.app_context():
    db = get_db()
    draft_id = db.execute("SELECT id FROM report WHERE status='draft'").fetchone()["id"]
client.post(f"/reports/{draft_id}/publish", follow_redirects=True)
with app.app_context():
    db = get_db()
    old = db.execute("SELECT * FROM report WHERE id=?",
                     (first_published_id,)).fetchone()
    new = db.execute("SELECT * FROM report WHERE id=?", (draft_id,)).fetchone()
    check("旧版标记 superseded 且仍可查", old["status"] == "superseded")
    check("新版 V2 且 replaces 指向旧版",
          new["version_no"] == 2 and new["replaces_id"] == first_published_id)
    check("旧月报数据未被覆盖", "2.3" in old["payload_json"])

print("== 8. 发布失败不影响旧月报（先制造拒绝再确认旧版仍可读）==")
client.post("/reports/calculate", data={"start_month": "2026-01", "end_month": "2026-04"})
with app.app_context():
    db = get_db()
    draft_id = db.execute("SELECT id FROM report WHERE status='draft'").fetchone()["id"]
# 改篮后直接发布 → 拒绝
with app.app_context():
    db = get_db()
    cur = db.execute("INSERT INTO basket(effect_month, note) VALUES (?,?)",
                     ("2026-04", "再换篮测试"))
    bid2 = cur.lastrowid
    ids = [r["id"] for r in db.execute("SELECT id FROM variety ORDER BY id")]
    db.executemany("INSERT INTO basket_item(basket_id, variety_id, weight) VALUES (?,?,2)",
                   [(bid2, i) for i in ids])
    db.commit()
client.post(f"/reports/{draft_id}/publish", follow_redirects=True)
with app.app_context():
    db = get_db()
    check("已发布 V2 依旧存在可查", db.execute(
        "SELECT COUNT(*) c FROM report WHERE status='published' AND version_no=2"
    ).fetchone()["c"] == 1)
    check("草稿仍保留并带拒绝提示", db.execute(
        "SELECT error_note FROM report WHERE id=?", (draft_id,)
    ).fetchone()["error_note"] != "")

print("== 9. 参数校验 ==")
for bad in [("2026-13", "2026-12"), ("2026-05", "2026-01")]:
    try:
        with app.app_context():
            engine.compute_index(get_db(), bad[0], bad[1])
        raise AssertionError(f"应拒绝 {bad}")
    except ValueError:
        pass
passed += 2
print("  ✓ 非法月份/逆序区间被拒绝（2 例）")

print("== 10. 页面可渲染 ==")
for path in ["/", "/prices", "/prices?month=2026-01", "/baskets", "/reports",
             f"/reports/{first_published_id}"]:
    resp = client.get(path)
    check(f"GET {path} → 200", resp.status_code == 200)

print(f"\n全部通过：{passed} 项检查 ✓")
