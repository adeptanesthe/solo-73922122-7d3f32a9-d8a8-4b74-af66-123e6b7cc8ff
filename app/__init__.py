"""Application factory, routes, and template filters."""

from __future__ import annotations

import os
from dataclasses import asdict

from flask import Flask, flash, jsonify, redirect, render_template, request, url_for

from . import ledger, seed
from .db import ensure_schema, get_db, init_app as init_db_app
from .formats import fraction, money, qty, signed_money, stamp


def create_app(test_config: dict | None = None) -> Flask:
    app = Flask(__name__, instance_relative_config=False)
    app.config.from_mapping(
        DATABASE=os.environ.get(
            "LEDGER_DB", os.path.join(app.root_path, "..", "data", "ledger.sqlite3")
        ),
        SEED_DEMO=os.environ.get("LEDGER_SEED_DEMO", "1") == "1",
        SECRET_KEY=os.environ.get("SECRET_KEY", "offline-recon-dev-key"),
        MAX_CONTENT_LENGTH=2 * 1024 * 1024,
    )
    if test_config:
        app.config.update(test_config)

    init_db_app(app)

    app.jinja_env.filters["money"] = money
    app.jinja_env.filters["signed_money"] = signed_money
    app.jinja_env.filters["qty"] = qty
    app.jinja_env.filters["stamp"] = stamp
    app.jinja_env.filters["fraction"] = fraction

    _register_routes(app)

    with app.app_context():
        db = get_db()
        ensure_schema(db)
        if app.config["SEED_DEMO"]:
            seed.maybe_seed_demo(db)

    return app


def _register_routes(app: Flask) -> None:
    @app.get("/")
    def index():
        state = ledger.dashboard_state(get_db())
        return render_template(
            "index.html",
            **state,
            demo_csv=seed.DEMO_CSV,
            demo_correction=seed.DEMO_CORRECTION,
            demo_rejection=seed.DEMO_REJECTION,
        )

    @app.get("/trades")
    def trades_view():
        state = ledger.dashboard_state(get_db())
        return render_template(
            "trades.html",
            **state,
            demo_csv=seed.DEMO_CSV,
            demo_correction=seed.DEMO_CORRECTION,
            demo_rejection=seed.DEMO_REJECTION,
        )

    @app.post("/trades/import")
    def import_trades():
        try:
            result = ledger.import_csv(get_db(), request.form.get("csv", ""))
        except ledger.LedgerError as exc:
            flash(str(exc), "error")
            return redirect(url_for("trades_view"))
        flash(f"导入 {result['inserted']} 笔流水。", "success")
        return redirect(url_for("trades_view"))

    @app.post("/trades/reset")
    def reset_trades():
        try:
            ledger.import_csv(
                get_db(), seed.DEMO_CSV, replace=True
            )
        except ledger.LedgerError as exc:
            flash(str(exc), "error")
            return redirect(url_for("trades_view"))
        flash(f"已重建演示流水：{len(seed.DEMO_ROWS)} 笔。", "success")
        return redirect(url_for("trades_view"))

    @app.post("/closings")
    def close_day():
        try:
            outcome = ledger.close_through(
                get_db(),
                request.form.get("cutoff_date", ""),
                request.form.get("note", "").strip(),
            )
        except ledger.LedgerError as exc:
            flash(str(exc), "error")
            return redirect(url_for("index"))
        if outcome["new_days"]:
            flash(
                "封账成功：新冻结 {} 日，合计 {}".format(
                    len(outcome["new_days"]), money(outcome["frozen_total_cents"])
                ),
                "success",
            )
        else:
            flash("截止日之前没有新的交易日可封账（已封账日保持首次金额）。", "notice")
        return redirect(url_for("index"))

    @app.post("/corrections")
    def submit_correction():
        try:
            outcome = ledger.apply_correction(
                get_db(),
                request.form.get("items", ""),
                request.form.get("note", "").strip(),
            )
        except ledger.LedgerError as exc:
            flash(str(exc), "error")
            return redirect(url_for("index"))
        if outcome["status"] == "applied":
            flash(
                "更正批次 #{} 已入账，封账日补记合计 {}。".format(
                    outcome["batch_id"], money(outcome["total_supplement_cents"])
                ),
                "success",
            )
        else:
            flash(
                "更正批次 #{} 被拒绝：{}。整批未入账。".format(
                    outcome["batch_id"], outcome["reason"]
                ),
                "error",
            )
        return redirect(url_for("batch_detail", batch_id=outcome["batch_id"]))

    @app.get("/corrections/<int:batch_id>")
    def batch_detail(batch_id: int):
        try:
            detail = ledger.batch_detail(get_db(), batch_id)
        except ledger.LedgerError as exc:
            flash(str(exc), "error")
            return redirect(url_for("index"))
        return render_template("batch.html", **detail)

    @app.get("/days/<day>")
    def day_detail(day: str):
        try:
            detail = ledger.day_detail(get_db(), day)
        except ledger.LedgerError as exc:
            flash(str(exc), "error")
            return redirect(url_for("index"))
        return render_template("day.html", **detail)

    @app.get("/splits")
    def splits_view():
        db = get_db()
        notices = ledger.list_splits(db)
        return render_template(
            "splits.html",
            notices=notices,
            latest=notices[0] if notices else None,
        )

    @app.post("/splits")
    def register_split():
        try:
            notice_id = ledger.register_split(get_db(), request.form)
        except ledger.LedgerError as exc:
            flash(str(exc), "error")
            return redirect(url_for("splits_view"))
        flash(f"并股通知 #{notice_id} 已登记，应收按当前流水重算。", "success")
        return redirect(url_for("split_detail", notice_id=notice_id))

    @app.get("/splits/<int:notice_id>")
    def split_detail(notice_id: int):
        try:
            detail = ledger.split_detail(get_db(), notice_id)
        except ledger.LedgerError as exc:
            flash(str(exc), "error")
            return redirect(url_for("splits_view"))
        return render_template("split_detail.html", **detail)

    @app.get("/healthz")
    def healthz():
        return jsonify({"ok": True})

    @app.get("/api/state")
    def api_state():
        db = get_db()
        state = ledger.dashboard_state(db)
        replay = state["replay"]
        return jsonify(
            {
                "closings": state["closings"],
                "closed_days": list(state["closed"].values()),
                "days": state["days"],
                "trades": state["trades"],
                "batches": state["batches"],
                "frozen_total_cents": state["frozen_total_cents"],
                "supplement_total_cents": state["supplement_total_cents"],
                "current_total_cents": state["current_total_cents"],
                "last_closed_day": state["last_closed_day"],
                "replay": {
                    "sales": [asdict(s) for s in replay.sales],
                    "open_lots": replay.open_lots,
                    "oversell": asdict(replay.oversell) if replay.oversell else None,
                    "day_pnl": replay.day_pnl,
                    "total_pnl_cents": replay.total_pnl_cents,
                },
            }
        )

    @app.errorhandler(413)
    def too_large(_err):
        flash("提交内容超过 2 MB 限制。", "error")
        return redirect(url_for("trades_view"))
