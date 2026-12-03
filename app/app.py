"""Flask 视图：录入、重比清单、领单/回填/解锁、排序展示。"""
from __future__ import annotations

from flask import (Flask, flash, redirect, render_template, request, url_for)

from . import services as svc
from . import box_service as boxes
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
            tl84_comps = boxes.list_tl84(conn, batch_id)
            box_views = boxes.list_box_views(conn, batch_id)

            # 取证盒：争议布样通过 GET 查询参数选择，便于刷新/分享预览；
            # 真正封盒时服务端会用最新结论重新计算核对。
            sel_a = request.args.get("da", type=int)
            sel_b = request.args.get("db", type=int)
            sample_ids = {s["id"] for s in samples}
            box_plan = None
            plan_error = None
            if sel_a is not None or sel_b is not None:
                if (sel_a is None or sel_b is None
                        or sel_a not in sample_ids or sel_b not in sample_ids):
                    plan_error = "请从本批次布样中选择两块争议布样"
                elif sel_a == sel_b:
                    plan_error = "两块争议布样不能是同一块"
                else:
                    box_plan = boxes.plan_for_pair(conn, batch_id, sel_a, sel_b)
        return render_template(
            "batch.html", batch=batch, samples=samples, comps=comps,
            events=events, ordering=ordering, layers=layers, cycle=cycle,
            listed=listed, claimed=claimed, locked=locked, active=active,
            state_labels=svc.STATE_LABELS,
            tl84_comps=tl84_comps, box_views=box_views,
            box_plan=box_plan, plan_error=plan_error,
            sel_a=sel_a, sel_b=sel_b)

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

    # ---------------------------------------------------------------- 换灯取证盒
    @app.route("/batches/<int:batch_id>/tl84/add", methods=["POST"])
    def tl84_add(batch_id: int):
        try:
            with get_conn() as conn:
                n = boxes.add_tl84_text(
                    conn, batch_id, request.form.get("tl84_text", ""))
            flash(f"已录入 {n} 笔 TL84 灯下比对", "ok")
        except ValueError as exc:
            flash(str(exc), "err")
        return redirect(url_for("batch_detail", batch_id=batch_id) + "#evidence")

    @app.route("/batches/<int:batch_id>/tl84/<int:tl84_id>/delete",
               methods=["POST"])
    def tl84_delete(batch_id: int, tl84_id: int):
        try:
            with get_conn() as conn:
                boxes.delete_tl84(conn, batch_id, tl84_id)
            flash("已删除该笔 TL84 比对（取证链将按最新结论重算）", "ok")
        except ValueError as exc:
            flash(str(exc), "err")
        return redirect(url_for("batch_detail", batch_id=batch_id) + "#evidence")

    @app.route("/batches/<int:batch_id>/boxes/seal", methods=["POST"])
    def box_seal(batch_id: int):
        da = request.form.get("da", type=int)
        db = request.form.get("db", type=int)
        try:
            with get_conn() as conn:
                box_id = boxes.seal_box(
                    conn, batch_id, da, db, request.form.get("sealed_by", ""))
            flash(f"取证盒 #{box_id} 已按最新结论核对通过，并登记盒内布样", "ok")
            return redirect(url_for("batch_detail", batch_id=batch_id)
                           + f"#box-{box_id}")
        except ValueError as exc:
            flash(str(exc), "err")
            return redirect(
                f"/batches/{batch_id}?da={da or ''}&db={db or ''}#evidence")

    @app.route("/batches/<int:batch_id>/boxes/<int:box_id>/recheck",
               methods=["POST"])
    def box_recheck(batch_id: int, box_id: int):
        try:
            with get_conn() as conn:
                result = boxes.recheck_box(conn, box_id)
            if result["ok"]:
                flash(f"取证盒 #{box_id} 重新核验通过：{result['reason']}", "ok")
            else:
                flash(f"取证盒 #{box_id} 已标记为待补样：{result['reason']}",
                      "warn")
        except ValueError as exc:
            flash(str(exc), "err")
        return redirect(url_for("batch_detail", batch_id=batch_id)
                       + f"#box-{box_id}")

    @app.route("/batches/<int:batch_id>/boxes/<int:box_id>/delete",
               methods=["POST"])
    def box_delete(batch_id: int, box_id: int):
        try:
            with get_conn() as conn:
                boxes.delete_box(conn, box_id)
            flash(f"取证盒 #{box_id} 记录已删除", "ok")
        except ValueError as exc:
            flash(str(exc), "err")
        return redirect(url_for("batch_detail", batch_id=batch_id) + "#boxes")

    return app


app = create_app()

if __name__ == "__main__":
    init_db(get_conn())
    app.run(host="0.0.0.0", port=8000)
