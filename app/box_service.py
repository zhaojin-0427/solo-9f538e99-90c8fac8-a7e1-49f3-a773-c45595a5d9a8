"""取证盒业务层：TL84 比对录入、反转链方案、封盒登记、封盒后重核验。

规则（对应批次页“换灯取证盒”）
--------------------------------
* D65 结论 = 本批次 ``comparison`` 中状态为 ``active``（有效）与
  ``locked``（已锁定）的笔；``listed/claimed`` 是流程中的笔，不算当前结论。
* TL84 结论 = ``tl84_comparison`` 中另录的比对，可增删以反映结论变化。
* 选定争议的两块布样后，由 :mod:`app.evidence` 求两灯各自一条方向相反的链，
  装盒布样取两链节点并集、去重且块数最少。
* 封盒时用**最新结论**重算方案，核对仍能证明反转后才写盒记录、登记盒内布样，
  并把两条链的展示快照固化进 ``evidence_box``。
* 封盒后的“重新核验”只使用 ``evidence_box_sample`` 登记的盒内布样；
  不能再证明反转时把盒状态置为 ``supplement``（待补样），
  封盒快照与登记清单原样保留；每次核验写入 ``evidence_check`` 流水。
"""
from __future__ import annotations

import json
import sqlite3

from . import evidence as ev
from . import services as svc

BOX_SEALED = "sealed"
BOX_SUPPLEMENT = "supplement"

BOX_STATUS_LABELS = {
    BOX_SEALED: "已封盒",
    BOX_SUPPLEMENT: "待补样",
}


class BoxError(ValueError):
    """取证盒操作的可展示业务错误（路由层转成 flash）。"""


# ---------------------------------------------------------------- TL84 录入

def add_tl84_text(conn: sqlite3.Connection, batch_id: int, text: str) -> int:
    """解析并录入一批 TL84 比对文本（语法同 D65 录入框），返回笔数。"""
    pairs = svc.parse_comparison_lines(text or "")
    if not pairs:
        raise BoxError("没有可录入的 TL84 比对：每行写成 浅布样<深布样")
    samples = conn.execute(
        "SELECT id, code FROM sample WHERE batch_id=?", (batch_id,)).fetchall()
    code_of = {r["code"]: r["id"] for r in samples}
    for a, b, _note in pairs:
        if a not in code_of or b not in code_of:
            raise BoxError(f"TL84 比对里出现了未登记的布样：{a} 或 {b}")
    conn.executemany(
        "INSERT INTO tl84_comparison(batch_id, lamp, lighter_id, darker_id, note) "
        "VALUES (?, 'TL84', ?, ?, ?)",
        [(batch_id, code_of[a], code_of[b], note) for a, b, note in pairs],
    )
    svc._log(conn, batch_id, "tl84_add", f"录入 TL84 灯下比对 {len(pairs)} 笔")
    conn.commit()
    return len(pairs)


def list_tl84(conn: sqlite3.Connection, batch_id: int):
    return conn.execute(
        "SELECT t.*, sl.code AS lighter_code, sd.code AS darker_code "
        "FROM tl84_comparison t "
        "JOIN sample sl ON sl.id=t.lighter_id "
        "JOIN sample sd ON sd.id=t.darker_id "
        "WHERE t.batch_id=? ORDER BY t.id", (batch_id,)).fetchall()


def delete_tl84(conn: sqlite3.Connection, batch_id: int, tl84_id: int) -> None:
    row = conn.execute(
        "SELECT id FROM tl84_comparison WHERE id=? AND batch_id=?",
        (tl84_id, batch_id)).fetchone()
    if row is None:
        raise BoxError("TL84 比对记录不存在")
    conn.execute("DELETE FROM tl84_comparison WHERE id=?", (tl84_id,))
    svc._log(conn, batch_id, "tl84_delete", f"删除 TL84 比对 #{tl84_id}")
    conn.commit()


# ---------------------------------------------------------------- 读图与方案

def _sample_map(conn: sqlite3.Connection, batch_id: int):
    rows = conn.execute(
        "SELECT id, code FROM sample WHERE batch_id=? ORDER BY code",
        (batch_id,)).fetchall()
    code_of = {r["id"]: r["code"] for r in rows}
    return code_of, [r["id"] for r in rows]


def _d65_edges(conn: sqlite3.Connection, batch_id: int) -> list[ev.EdgeRef]:
    rows = conn.execute(
        "SELECT c.id, c.lighter_id, c.darker_id FROM comparison c "
        "WHERE c.batch_id=? AND c.state IN ('active','locked')",
        (batch_id,)).fetchall()
    return [ev.EdgeRef(r["lighter_id"], r["darker_id"], r["id"], ev.LAMP_D65)
            for r in rows]


def _tl84_edges(conn: sqlite3.Connection, batch_id: int) -> list[ev.EdgeRef]:
    rows = conn.execute(
        "SELECT id, lighter_id, darker_id FROM tl84_comparison "
        "WHERE batch_id=? AND lamp='TL84'", (batch_id,)).fetchall()
    return [ev.EdgeRef(r["lighter_id"], r["darker_id"], r["id"], ev.LAMP_TL84)
            for r in rows]


def _chain_view(chain: ev.Chain, code_of: dict[int, str]) -> dict:
    return {
        "lamp": chain.lamp,
        "src_code": code_of.get(chain.src, f"#{chain.src}"),
        "dst_code": code_of.get(chain.dst, f"#{chain.dst}"),
        "proves": f"{code_of.get(chain.src, chain.src)} 比 "
                  f"{code_of.get(chain.dst, chain.dst)} 浅",
        "codes": [code_of.get(n, f"#{n}") for n in chain.node_ids],
        "steps": [
            {
                "from_code": code_of.get(e.u, f"#{e.u}"),
                "to_code": code_of.get(e.v, f"#{e.v}"),
                "ref_id": e.ref_id,
                "source": e.source,
                "ref": f"{'D65' if e.source == ev.LAMP_D65 else 'TL84'}#{e.ref_id}",
            }
            for e in chain.steps
        ],
    }


def _dir_text(direction: str, a_code: str, b_code: str) -> str:
    if direction == "x_y":
        return f"{a_code}→{b_code}（{a_code} 更浅）"
    if direction == "y_x":
        return f"{b_code}→{a_code}（{b_code} 更浅）"
    return "无可达链"


def _no_reversal_reason(reach: dict, a_code: str, b_code: str) -> str:
    d65_dir = ("x_y" if reach["d65_x_y"] else
               "y_x" if reach["d65_y_x"] else "none")
    tl_dir = ("x_y" if reach["tl_x_y"] else
              "y_x" if reach["tl_y_x"] else "none")
    d65_text = _dir_text(d65_dir, a_code, b_code)
    tl_text = _dir_text(tl_dir, a_code, b_code)

    if d65_dir != "none" and d65_dir == tl_dir:
        who = a_code if d65_dir == "x_y" else b_code
        other = b_code if who == a_code else a_code
        return (f"两灯现有结论同向：D65 与 TL84 都指向 {who} 比 {other} 浅"
                f"（D65：{d65_text}；TL84：{tl_text}），"
                f"找不到任一灯下的反向链，无法证实换灯深浅颠倒。")
    if d65_dir != "none" and tl_dir == "none":
        return (f"D65 已能证明 {d65_text}，但 TL84 灯下在 {a_code} 与 "
                f"{b_code} 之间没有任何比对链（TL84：{tl_text}），"
                "无法取得相反方向的 TL84 证据；请补录 TL84 比对，"
                "使 TL84 能证明与 D65 相反的深浅方向。")
    if tl_dir != "none" and d65_dir == "none":
        return (f"TL84 已能证明 {tl_text}，但 D65（有效/锁定结论）在 "
                f"{a_code} 与 {b_code} 之间没有任何比对链（D65：{d65_text}），"
                "无法取得相反方向的 D65 证据；请先在批次页补齐/锁定 D65 比对。")
    if d65_dir == "none" and tl_dir == "none":
        return (f"两灯都无法在争议布样 {a_code} 与 {b_code} 之间形成可达链"
                f"（D65：{d65_text}；TL84：{tl_text}），无法证实反转；"
                f"请补录能把两块布样串起来的比对链。")
    # 理论上不可达：成环已在规划入口拦截，同灯不会双向可达。
    return (f"现有结论不足以组成两条相反链（D65：{d65_text}；"
            f"TL84：{tl_text}），无法证实反转。")


def plan_for_pair(conn: sqlite3.Connection, batch_id: int,
                   a_id: int, b_id: int, *, allowed_nodes=None) -> dict:
    """计算一对争议布样的取证方案，并把 id 结果补成可渲染的视图字典。

    ``allowed_nodes`` 非空时（封盒后重核验）只在这些盒内布样上找链。
    """
    code_of, all_nodes = _sample_map(conn, batch_id)
    if a_id not in code_of or b_id not in code_of:
        raise BoxError("争议布样必须是本批次已登记的布样")
    if a_id == b_id:
        raise BoxError("两块争议布样不能是同一块")

    result = ev.plan_reversal(
        a_id, b_id,
        _d65_edges(conn, batch_id),
        _tl84_edges(conn, batch_id),
        all_nodes,
        allowed_nodes=allowed_nodes,
    )
    a_code, b_code = code_of[a_id], code_of[b_id]
    view: dict = {
        "ok": False,
        "reason_code": result["reason_code"],
        "reason": "",
        "a_id": a_id, "b_id": b_id,
        "a_code": a_code, "b_code": b_code,
        "cycle_codes": [],
        "d65": None, "tl84": None,
        "orientation": None,
        "box_ids": [], "box_codes": [], "box_count": 0,
        "shared_ids": [], "shared_codes": [],
        "summary": "",
    }

    if result["reason_code"] == "cycle_d65":
        cycle = [code_of.get(n, f"#{n}") for n in result["cycle"]]
        view["cycle_codes"] = cycle
        loop = " → ".join(cycle)
        view["reason"] = (
            f"D65（原批次有效/锁定）结论成环：{loop} → 回到 {cycle[0]}。"
            "成环结论不能作为单向深浅证据，请先在批次页消解该冲突"
            "（重比清单/领单回填/解锁）后再取证。")
        return view

    if result["reason_code"] == "cycle_tl84":
        cycle = [code_of.get(n, f"#{n}") for n in result["cycle"]]
        view["cycle_codes"] = cycle
        loop = " → ".join(cycle)
        view["reason"] = (
            f"TL84 灯下比对结论成环：{loop} → 回到 {cycle[0]}。"
            "请删除或更正造成矛盾的 TL84 比对后再查找证据链。")
        return view

    if not result["ok"]:
        view["reason"] = _no_reversal_reason(result["reach"], a_code, b_code)
        return view

    d65_view = _chain_view(result["d65_chain"], code_of)
    tl_view = _chain_view(result["tl84_chain"], code_of)
    box_ids = result["box_nodes"]
    shared_ids = result["shared_nodes"]
    view.update({
        "ok": True,
        "d65": d65_view,
        "tl84": tl_view,
        "orientation": result["orientation"],
        "box_ids": box_ids,
        "box_codes": [code_of[n] for n in box_ids],
        "box_count": len(box_ids),
        "shared_ids": shared_ids,
        "shared_codes": [code_of[n] for n in shared_ids],
        "summary": (
            f"D65 链证明 {d65_view['src_code']} 比 {d65_view['dst_code']} 浅；"
            f"TL84 链证明 {tl_view['src_code']} 比 {tl_view['dst_code']} 浅；"
            "两灯结论方向相反，换灯深浅颠倒成立。"),
    })
    return view


def chain_snapshot(chain_view: dict) -> str:
    """链视图固化为 JSON 快照（封盒后不再随结论变化）。"""
    return json.dumps(chain_view, ensure_ascii=False)


# ---------------------------------------------------------------- 封盒 / 重核验

def seal_box(conn: sqlite3.Connection, batch_id: int,
             a_id: int | None, b_id: int | None,
             sealed_by: str = "") -> int:
    """按最新结论核对反转仍成立，然后登记盒内布样并固化双链，返回盒 id。"""
    if a_id is None or b_id is None:
        raise BoxError("请先选择两块争议布样")
    plan = plan_for_pair(conn, batch_id, int(a_id), int(b_id))
    if not plan["ok"]:
        raise BoxError(plan["reason"])

    d65_json = chain_snapshot(plan["d65"])
    tl_json = chain_snapshot(plan["tl84"])
    box_ids = plan["box_ids"]
    cur = conn.execute(
        "INSERT INTO evidence_box(batch_id, dispute_a_id, dispute_b_id, status, "
        "sealed_by, d65_chain_json, tl84_chain_json, box_samples_json, "
        "last_check_at, last_check_ok, last_check_reason) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, datetime('now'), 1, ?)",
        (batch_id, plan["a_id"], plan["b_id"], BOX_SEALED,
         (sealed_by or "").strip() or "未署名",
         d65_json, tl_json, json.dumps(box_ids),
         "封盒时按最新结论核对通过：两条相反链均成立"),
    )
    box_id = cur.lastrowid
    conn.executemany(
        "INSERT OR IGNORE INTO evidence_box_sample(box_id, sample_id) VALUES (?, ?)",
        [(box_id, sid) for sid in box_ids],
    )
    conn.execute(
        "INSERT INTO evidence_check(box_id, ok, reason, d65_chain_json, "
        "tl84_chain_json) VALUES (?, 1, ?, ?, ?)",
        (box_id, "封盒核对通过：反转成立，登记盒内布样", d65_json, tl_json),
    )
    svc._log(
        conn, batch_id, "box_seal",
        f"封盒 #{box_id}：争议 {plan['a_code']} ⇄ {plan['b_code']}；"
        f"D65：{'→'.join(plan['d65']['codes'])}（{plan['d65']['proves']}）；"
        f"TL84：{'→'.join(plan['tl84']['codes'])}（{plan['tl84']['proves']}）；"
        f"装盒 {plan['box_count']} 块、去重后登记：{ '、'.join(plan['box_codes']) }"
        f"；两链共用：{ '、'.join(plan['shared_codes']) }",
    )
    conn.commit()
    return box_id


def recheck_box(conn: sqlite3.Connection, box_id: int) -> dict:
    """封盒后只用盒内登记布样重新核验双链；失败则置待补样，原记录不动。"""
    box = conn.execute(
        "SELECT * FROM evidence_box WHERE id=?", (box_id,)).fetchone()
    if box is None:
        raise BoxError("取证盒不存在")
    batch_id = box["batch_id"]
    box_sample_ids = [
        r["sample_id"] for r in conn.execute(
            "SELECT sample_id FROM evidence_box_sample WHERE box_id=? "
            "ORDER BY sample_id", (box_id,)).fetchall()
    ]
    if not box_sample_ids:
        raise BoxError("该取证盒没有登记任何盒内布样")

    plan = plan_for_pair(
        conn, batch_id, box["dispute_a_id"], box["dispute_b_id"],
        allowed_nodes=box_sample_ids)

    if plan["ok"]:
        reason = (f"重新核验通过：仅用盒内 {len(box_sample_ids)} 块布样，"
                  f"仍能找到两条相反链（D65 {plan['d65']['proves']}；"
                  f"TL84 {plan['tl84']['proves']}）")
        d65_json = chain_snapshot(plan["d65"])
        tl_json = chain_snapshot(plan["tl84"])
        conn.execute(
            "UPDATE evidence_box SET status=?, last_check_at=datetime('now'), "
            "last_check_ok=1, last_check_reason=? WHERE id=?",
            (BOX_SEALED, reason, box_id))
        conn.execute(
            "INSERT INTO evidence_check(box_id, ok, reason, d65_chain_json, "
            "tl84_chain_json) VALUES (?, 1, ?, ?, ?)",
            (box_id, reason, d65_json, tl_json))
        svc._log(conn, batch_id, "box_recheck",
                 f"取证盒 #{box_id} 重新核验通过：{reason}")
        conn.commit()
        return {"box_id": box_id, "ok": True, "reason": reason, "plan": plan}

    reason = ("结论已变化，且只用盒内布样无法再证明反转：" + plan["reason"])
    conn.execute(
        "UPDATE evidence_box SET status=?, last_check_at=datetime('now'), "
        "last_check_ok=0, last_check_reason=? WHERE id=?",
        (BOX_SUPPLEMENT, reason, box_id))
    conn.execute(
        "INSERT INTO evidence_check(box_id, ok, reason) VALUES (?, 0, ?)",
        (box_id, reason))
    svc._log(conn, batch_id, "box_recheck",
             f"取证盒 #{box_id} 标记待补样：{reason}")
    conn.commit()
    return {"box_id": box_id, "ok": False, "reason": reason, "plan": plan}


def delete_box(conn: sqlite3.Connection, box_id: int) -> None:
    box = conn.execute(
        "SELECT batch_id FROM evidence_box WHERE id=?", (box_id,)).fetchone()
    if box is None:
        raise BoxError("取证盒不存在")
    conn.execute("DELETE FROM evidence_box WHERE id=?", (box_id,))
    svc._log(conn, box["batch_id"], "box_delete", f"删除取证盒 #{box_id} 及其核验记录")
    conn.commit()


# ---------------------------------------------------------------- 页面视图

def list_box_views(conn: sqlite3.Connection, batch_id: int) -> list[dict]:
    code_of, _ = _sample_map(conn, batch_id)
    rows = conn.execute(
        "SELECT * FROM evidence_box WHERE batch_id=? ORDER BY id DESC",
        (batch_id,)).fetchall()
    views: list[dict] = []
    for b in rows:
        registered = [
            r["code"] for r in conn.execute(
                "SELECT s.code AS code FROM evidence_box_sample ebs "
                "JOIN sample s ON s.id=ebs.sample_id "
                "WHERE ebs.box_id=? ORDER BY s.code", (b["id"],)).fetchall()
        ]
        checks = [dict(r) for r in conn.execute(
            "SELECT id, ok, reason, created_at FROM evidence_check "
            "WHERE box_id=? ORDER BY id DESC LIMIT 5", (b["id"],)).fetchall()]
        views.append({
            "id": b["id"],
            "status": b["status"],
            "status_label": BOX_STATUS_LABELS.get(b["status"], b["status"]),
            "a_code": code_of.get(b["dispute_a_id"], f"#{b['dispute_a_id']}"),
            "b_code": code_of.get(b["dispute_b_id"], f"#{b['dispute_b_id']}"),
            "sealed_by": b["sealed_by"],
            "sealed_at": b["sealed_at"],
            "registered_codes": registered,
            "registered_count": len(registered),
            "d65": json.loads(b["d65_chain_json"]),
            "tl84": json.loads(b["tl84_chain_json"]),
            "last_check_at": b["last_check_at"],
            "last_check_ok": b["last_check_ok"],
            "last_check_reason": b["last_check_reason"],
            "checks": checks,
        })
    return views
