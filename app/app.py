"""Flask 视图：录入、重比清单、领单/回填/解锁、排序展示。"""
from __future__ import annotations

from flask import (Flask, flash, redirect, render_template, request, url_for)

from . import services as svc
from .db import get_conn, init_db


def create_app() -> Flask:
    app = Flask(__name__)
    app.config["SECRET_KEY"] = "dyehouse-local-secret"

    @app.before_request
    def _ensure_db():
        init_db(get_conn())

    # ---------------------------------------------------------------- 首页
    @app.route("/")
    def index():
        with get_conn() as conn:
            batches = svc.list_batches(conn)
        return render_template("index.html", batches=batches)

    @app.route("/batches/new", methods=["POST"])
    def new_batch():
        try:
            with get_conn() as conn:
                bid = svc.create_batch(
                    conn,
                    request.form.get("name", ""),
                    request.form.get("codes", ""),
                    request.form.get("comparisons", ""),
                )
            flash("批次已建档，重比清单已生成", "ok")
            return redirect(url_for("batch_detail", batch_id=bid))
        except ValueError as exc:
            flash(str(exc), "err")
            return redirect(url_for("index"))

    # ---------------------------------------------------------------- 批次详情
    @app.route("/batches/<int:batch_id>")
    def batch_detail(batch_id: int):
        with get_conn() as conn:
            got = svc.get_batch(conn, batch_id)
            if got is None:
                flash("批次不存在", "err")
                return redirect(url_for("index"))
            batch, samples = got
            comps = svc.get_comparisons(conn, batch_id)
            events = svc.get_events(conn, batch_id)
            ordering, layers = svc.get_ordering(conn, batch_id)
            cycle = svc.current_cycle(conn, batch_id)
            listed = [c for c in comps if c["state"] == svc.STATE_LISTED]
            claimed = [c for c in comps if c["state"] == svc.STATE_CLAIMED]
            locked = [c for c in comps if c["state"] == svc.STATE_LOCKED]
            active = [c for c in comps if c["state"] == svc.STATE_ACTIVE]
        return render_template(
            "batch.html", batch=batch, samples=samples, comps=comps,
            events=events, ordering=ordering, layers=layers, cycle=cycle,
            listed=listed, claimed=claimed, locked=locked, active=active,
            state_labels=svc.STATE_LABELS)

    # ---------------------------------------------------------------- 操作
    @app.route("/batches/<int:batch_id>/claim/<int:comparison_id>",
               methods=["POST"])
    def claim(batch_id: int, comparison_id: int):
        try:
            with get_conn() as conn:
                svc.claim(conn, batch_id, comparison_id,
                          request.form.get("worker", ""))
            flash("领单成功，该笔已在办，清单已刷新", "ok")
        except ValueError as exc:
            flash(str(exc), "err")
        return redirect(url_for("batch_detail", batch_id=batch_id))

    @app.route("/batches/<int:batch_id>/backfill/<int:comparison_id>",
               methods=["POST"])
    def backfill(batch_id: int, comparison_id: int):
        try:
            with get_conn() as conn:
                svc.backfill(conn, batch_id, comparison_id,
                             request.form.get("result", ""),
                             request.form.get("note", ""))
            flash("回填完成，该笔已锁定并参与排序", "ok")
        except ValueError as exc:
            flash(str(exc), "err")
        return redirect(url_for("batch_detail", batch_id=batch_id))

    @app.route("/batches/<int:batch_id>/unlock/<int:comparison_id>",
               methods=["POST"])
    def unlock(batch_id: int, comparison_id: int):
        try:
            with get_conn() as conn:
                svc.unlock(conn, batch_id, comparison_id)
            flash("已解锁，该笔重新进入重比流程，清单已刷新", "ok")
        except ValueError as exc:
            flash(str(exc), "err")
        return redirect(url_for("batch_detail", batch_id=batch_id))

    @app.route("/batches/<int:batch_id>/recompute", methods=["POST"])
    def recompute(batch_id: int):
        with get_conn() as conn:
            svc.recompute(conn, batch_id)
        flash("重比清单已重算", "ok")
        return redirect(url_for("batch_detail", batch_id=batch_id))

    return app


app = create_app()

if __name__ == "__main__":
    init_db(get_conn())
    app.run(host="0.0.0.0", port=8000)
