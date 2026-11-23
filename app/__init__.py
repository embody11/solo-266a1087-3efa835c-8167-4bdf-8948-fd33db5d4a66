"""Flask application factory and routes for the market monthly index."""
import json
import os
from datetime import date

from flask import (Flask, abort, flash, redirect, render_template, request,
                   url_for)

from . import cache, engine
from .db import close_db, get_db, init_db

MONTH_REQ = "YYYY-MM 格式（如 2026-04）"


def create_db_if_needed():
    # 每次启动都跑一遍建表/补列（全部幂等），老库也能平滑升级；
    # 已有数据时不会重复播种。
    init_db(seed=True)


def create_app():
    app = Flask(__name__)
    app.secret_key = os.environ.get("FLASK_SECRET_KEY", "dev-secret-key")
    app.teardown_appcontext(close_db)
    app.jinja_env.filters["fromjson"] = json.loads

    with app.app_context():
        create_db_if_needed()

    # ---------------- 首页：台账总览 ----------------
    @app.route("/")
    def index():
        db = get_db()
        varieties = db.execute("SELECT * FROM variety ORDER BY id").fetchall()
        months = [r["month"] for r in db.execute(
            "SELECT DISTINCT month FROM price ORDER BY month").fetchall()]
        latest_basket = engine.get_basket_for_month(
            db, date.today().strftime("%Y-%m"))
        baskets = db.execute(
            "SELECT * FROM basket ORDER BY effect_month DESC, id DESC").fetchall()
        return render_template("index.html", varieties=varieties, months=months,
                               latest_basket=latest_basket, baskets=baskets)

    # ---------------- 品种管理 ----------------
    @app.route("/varieties", methods=["POST"])
    def add_variety():
        db = get_db()
        name = (request.form.get("name") or "").strip()
        unit = (request.form.get("unit") or "元/公斤").strip() or "元/公斤"
        if not name:
            flash("品种名称不能为空", "error")
        else:
            try:
                db.execute("INSERT INTO variety(name, unit) VALUES (?,?)",
                           (name, unit))
                db.commit()
                flash(f"已新增品种「{name}」", "ok")
            except Exception as exc:  # UNIQUE 等
                flash(f"新增失败：{exc}", "error")
        return redirect(url_for("index"))

    # ---------------- 月均价：补录 / 订正 ----------------
    @app.route("/prices")
    def prices_page():
        db = get_db()
        month = request.args.get("month", "").strip()
        varieties = db.execute("SELECT * FROM variety ORDER BY id").fetchall()
        prices = {}
        if month:
            if len(month) != 7:
                abort(400, MONTH_REQ)
            for r in db.execute(
                    "SELECT * FROM price WHERE month = ?", (month,)):
                prices[r["variety_id"]] = r
        all_months = [r["month"] for r in db.execute(
            "SELECT DISTINCT month FROM price ORDER BY month").fetchall()]
        revisions = db.execute(
            """SELECT pr.*, v.name AS variety_name FROM price_revision pr
               JOIN variety v ON v.id = pr.variety_id
               ORDER BY pr.id DESC LIMIT 30"""
        ).fetchall()
        return render_template("prices.html", month=month, varieties=varieties,
                               prices=prices, all_months=all_months,
                               revisions=revisions)

    @app.route("/prices/save", methods=["POST"])
    def save_price():
        db = get_db()
        variety_id = int(request.form["variety_id"])
        month = request.form["month"].strip()
        reason = (request.form.get("reason") or "").strip()
        try:
            price = float(request.form["price"])
        except (KeyError, TypeError, ValueError):
            flash("价格必须是数字", "error")
            return redirect(url_for("prices_page", month=month))
        if len(month) != 7 or price <= 0:
            flash("月份须为 YYYY-MM，价格须大于 0", "error")
            return redirect(url_for("prices_page", month=month))

        var = db.execute("SELECT name FROM variety WHERE id = ?",
                         (variety_id,)).fetchone()
        if var is None:
            abort(404, "品种不存在")
        old = db.execute(
            "SELECT price FROM price WHERE variety_id = ? AND month = ?",
            (variety_id, month)).fetchone()
        old_price = old["price"] if old else None

        if old_price is not None and abs(old_price - price) < 1e-9:
            flash("价格未变化，无需订正", "info")
            return redirect(url_for("prices_page", month=month))

        db.execute(
            """INSERT INTO price(variety_id, month, price) VALUES (?,?,?)
               ON CONFLICT(variety_id, month)
               DO UPDATE SET price = excluded.price""",
            (variety_id, month, price))
        # 该价格同时被本月（作为本月价）和下月（作为上月价）的环比明细使用，
        # 只失效真正用到这笔价格的月份明细。
        purged = cache.invalidate_price(db, variety_id, month)
        db.execute(
            """INSERT INTO price_revision
               (variety_id, month, old_price, new_price, reason)
               VALUES (?,?,?,?,?)""",
            (variety_id, month, old_price, price,
             reason or ("补录" if old_price is None else "订正")))
        db.commit()
        action = "补录" if old_price is None else \
            f"订正（{old_price} → {price}）"
        reuse_note = f"已失效 {purged} 个月份的环比明细" if purged else \
            "没有已算环比明细用到这笔价格"
        flash(f"{var['name']} {month} 月均价{action}已保存；{reuse_note}；"
              "如有在编算稿，发布前需重算", "ok")
        return redirect(url_for("prices_page", month=month))

    # ---------------- 菜篮子：按生效月整篮换交 ----------------
    @app.route("/baskets")
    def baskets_page():
        db = get_db()
        varieties = db.execute("SELECT * FROM variety ORDER BY id").fetchall()
        baskets = db.execute(
            "SELECT * FROM basket ORDER BY effect_month DESC, id DESC").fetchall()
        detail = {}
        for b in baskets:
            detail[b["id"]] = db.execute(
                """SELECT bi.*, v.name, v.unit FROM basket_item bi
                   JOIN variety v ON v.id = bi.variety_id
                   WHERE bi.basket_id = ? ORDER BY bi.variety_id""",
                (b["id"],)).fetchall()
        return render_template("baskets.html", varieties=varieties,
                               baskets=baskets, detail=detail)

    @app.route("/baskets/save", methods=["POST"])
    def save_basket():
        db = get_db()
        effect_month = request.form["effect_month"].strip()
        note = (request.form.get("note") or "").strip()
        if len(effect_month) != 7:
            flash(f"生效月须为 {MONTH_REQ}", "error")
            return redirect(url_for("baskets_page"))

        variety_ids = [int(x) for x in request.form.getlist("variety_id")]
        weights = {}
        for vid in variety_ids:
            raw = request.form.get(f"weight_{vid}", "").strip()
            if not raw:
                continue
            try:
                w = float(raw)
            except ValueError:
                flash("权重必须是数字", "error")
                return redirect(url_for("baskets_page"))
            if w <= 0:
                flash("权重必须大于 0", "error")
                return redirect(url_for("baskets_page"))
            weights[vid] = w
        if not weights:
            flash("整篮换交至少要包含一个品种且填写正权重", "error")
            return redirect(url_for("baskets_page"))

        cur = db.execute(
            "INSERT INTO basket(effect_month, note) VALUES (?,?)",
            (effect_month, note or "整篮换交"))
        basket_id = cur.lastrowid
        db.executemany(
            "INSERT INTO basket_item(basket_id, variety_id, weight) VALUES (?,?,?)",
            [(basket_id, vid, w) for vid, w in weights.items()])
        db.commit()
        flash(f"新菜篮已建档，自 {effect_month} 起生效（整篮换交，"
              f"共 {len(weights)} 个品种）；如有在编算稿，发布前需重算", "ok")
        return redirect(url_for("baskets_page"))

    # ---------------- 月报：开算 / 发布 / 查看 / 换发 ----------------
    @app.route("/reports")
    def reports_page():
        db = get_db()
        reports = db.execute(
            "SELECT * FROM report ORDER BY id DESC").fetchall()
        draft = next((r for r in reports if r["status"] == "draft"), None)
        draft_payload = json.loads(draft["payload_json"]) if draft else None
        cur_price_hash, cur_basket_hash = engine.table_hashes(db)
        return render_template(
            "reports.html", reports=reports, draft=draft,
            draft_payload=draft_payload,
            reused_months=json.loads(draft["reused_months"]) if draft else [],
            fresh_months=json.loads(draft["fresh_months"]) if draft else [],
            cur_price_hash=cur_price_hash,
            cur_basket_hash=cur_basket_hash)

    @app.route("/reports/calculate", methods=["POST"])
    def calculate_report():
        db = get_db()
        start_month = request.form["start_month"].strip()
        end_month = request.form["end_month"].strip()
        try:
            engine.validate_span(start_month, end_month)
        except ValueError as exc:
            flash(str(exc), "error")
            return redirect(url_for("reports_page"))

        snapshot = engine.read_snapshot_consistent(db)
        try:
            payload = cache.compute(db, start_month, end_month, snapshot=snapshot)
            price_hash, basket_hash = engine.hashes_from_snapshot(*snapshot)
        except Exception as exc:  # 开算失败：不动旧草稿，保留已保存的底表
            db.rollback()
            app.logger.exception("开算失败：%s 至 %s", start_month, end_month)
            flash(f"开算失败：{exc}。原有草稿与已保存的补价/换篮均保留，"
                  "可稍后重试。", "error")
            return redirect(url_for("reports_page"))

        try:
            old_draft = db.execute(
                "SELECT id FROM report WHERE status = 'draft'").fetchone()
            # 删除旧草稿与写入新草稿在同一事务里：任一步失败都回滚，
            # 原草稿原样保留。
            if old_draft:
                # 重算：旧算稿作废（未发布，不影响已发布月报）
                db.execute("DELETE FROM report WHERE id = ?", (old_draft["id"],))
            db.execute(
                """INSERT INTO report(start_month, end_month, status, payload_json,
                                      price_hash, basket_hash,
                                      reused_months, fresh_months, error_note)
                   VALUES (?,?, 'draft', ?, ?, ?, ?, ?, ?)""",
                (start_month, end_month, json.dumps(payload, ensure_ascii=False),
                 price_hash, basket_hash,
                 json.dumps(payload["reused_months"], ensure_ascii=False),
                 json.dumps(payload["fresh_months"], ensure_ascii=False),
                 payload["break"]["message"] if payload["has_break"] else ""))
            db.commit()
        except Exception as exc:
            db.rollback()
            app.logger.exception("保存算稿失败：%s 至 %s", start_month, end_month)
            flash(f"开算结果保存失败：{exc}。原有草稿与已保存的补价/换篮均保留。",
                  "error")
            return redirect(url_for("reports_page"))
        reuse_note = ""
        if payload["reused_months"]:
            reuse_note = (f"复用 {len(payload['reused_months'])} 个月份的环比明细"
                          f"（{'、'.join(payload['reused_months'])}）；")
        if payload["has_break"]:
            flash(f"算稿已生成，{reuse_note}但存在断点："
                  + payload["break"]["message"] + "。补价后可重新计算", "info")
        else:
            flash(f"算稿已生成，{reuse_note}可核对后发布", "ok")
        return redirect(url_for("reports_page"))

    @app.route("/reports/<int:report_id>")
    def view_report(report_id):
        db = get_db()
        report = db.execute("SELECT * FROM report WHERE id = ?",
                            (report_id,)).fetchone()
        if report is None:
            abort(404)
        payload = json.loads(report["payload_json"])
        cur_price_hash, cur_basket_hash = engine.table_hashes(db)
        stale = (report["status"] == "draft" and
                 (cur_price_hash != report["price_hash"]
                  or cur_basket_hash != report["basket_hash"]))
        return render_template("report_detail.html", r=report, payload=payload,
                               stale=stale,
                               reused_months=json.loads(report["reused_months"]),
                               fresh_months=json.loads(report["fresh_months"]))

    @app.route("/reports/<int:report_id>/publish", methods=["POST"])
    def publish_report(report_id):
        db = get_db()
        report = db.execute("SELECT * FROM report WHERE id = ?",
                            (report_id,)).fetchone()
        if report is None:
            abort(404)
        if report["status"] != "draft":
            flash("该算稿不是草稿状态，不能发布", "error")
            return redirect(url_for("view_report", report_id=report_id))

        cur_price_hash, cur_basket_hash = engine.table_hashes(db)
        if (cur_price_hash != report["price_hash"]
                or cur_basket_hash != report["basket_hash"]):
            db.execute(
                """UPDATE report SET error_note = ? WHERE id = ?""",
                ("发布被拒：开算后价格表或菜篮表已变更，请重算后再发布。",
                 report_id))
            db.commit()
            flash("拒绝发布：价格表或菜篮表在开算后已变更，请重新计算后再发布。"
                  "本次已保存的更正和已发布的旧月报均不受影响。", "error")
            return redirect(url_for("view_report", report_id=report_id))

        # 整份月报换发：同区间的已发布件整体标记为 superseded，新版本接续版本号
        prior = db.execute(
            """SELECT * FROM report
               WHERE status = 'published' AND start_month = ? AND end_month = ?
               ORDER BY version_no DESC LIMIT 1""",
            (report["start_month"], report["end_month"])).fetchone()
        version_no = (prior["version_no"] + 1) if prior else 1
        replaces_id = prior["id"] if prior else None
        if prior:
            db.execute(
                "UPDATE report SET status = 'superseded' WHERE id = ?",
                (prior["id"],))
        db.execute(
            """UPDATE report SET status = 'published', version_no = ?,
                                  replaces_id = ?, published_at = datetime('now','localtime')
               WHERE id = ?""",
            (version_no, replaces_id, report_id))
        db.commit()
        title = f"{report['start_month']} 至 {report['end_month']} 月报"
        if prior:
            flash(f"{title}已整份换发为第 {version_no} 版，"
                  "旧版本保留可查", "ok")
        else:
            flash(f"{title}（第 {version_no} 版）已发布", "ok")
        return redirect(url_for("view_report", report_id=report_id))

    @app.route("/reports/<int:report_id>/discard", methods=["POST"])
    def discard_draft(report_id):
        db = get_db()
        report = db.execute("SELECT * FROM report WHERE id = ?",
                            (report_id,)).fetchone()
        if report is None:
            abort(404)
        if report["status"] != "draft":
            flash("仅可丢弃草稿算稿", "error")
            return redirect(url_for("reports_page"))
        db.execute("DELETE FROM report WHERE id = ?", (report_id,))
        db.commit()
        flash("草稿算稿已丢弃；已保存的价格更正与已发布月报不受影响", "info")
        return redirect(url_for("reports_page"))

    @app.errorhandler(400)
    @app.errorhandler(404)
    def bad_request(err):
        return render_template("error.html", err=err), err.code

    return app
