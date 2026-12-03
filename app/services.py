"""业务工作流：重比清单计算、领单/回填/解锁、排序与冲突处理。

状态机（comparison.state）
--------------------------
active  参与排序的有效结论
listed  在当前重比清单上，可领单，暂不参与排序
claimed 已被领走在办；暂不参与排序、不能再被领
locked  回填后锁定；排序必须遵守，且该边不允许再进重比清单

重算规则（recompute）
---------------------
1. 候选池 = active + listed（claimed 完全排除，locked 作为硬约束）。
2. 在候选池边 + 锁定边上求“笔数最少”的最小反馈弧集；锁定边不可删。
3. 被选中的笔 → listed，候选池其余笔 → active；claimed / locked 不动。
4. 若锁定边自身成环：blocked=1，记下一圈冲突，停发新单
   （listed 笔保留但禁止再领）；已 claimed 的笔仍可回填。
"""
from __future__ import annotations

import json
import sqlite3

from .solver import find_cycle, min_feedback_arcs, topo_order

STATE_ACTIVE = "active"
STATE_LISTED = "listed"
STATE_CLAIMED = "claimed"
STATE_LOCKED = "locked"

STATE_LABELS = {
    "active": "有效",
    "listed": "待领单",
    "claimed": "在办",
    "locked": "已锁定",
}


# ---------------------------------------------------------------- 输入解析

def parse_sample_codes(text: str) -> list[str]:
    codes = [t.strip() for t in text.replace("，", ",").replace("、", ",").split(",")]
    codes = [c for c in codes if c]
    if not codes:
        raise ValueError("至少需要一块布样")
    if len(codes) > 14:
        raise ValueError("一批至多 14 块布样")
    if len(set(codes)) != len(codes):
        raise ValueError("布样编号有重复")
    return codes


def parse_comparison_lines(text: str) -> list[tuple[str, str, str]]:
    """解析比对录入文本，每行形如  A<B  或  A < B # 备注。"""
    out: list[tuple[str, str, str]] = []
    for lineno, raw in enumerate(text.splitlines(), 1):
        line = raw.strip().replace("＜", "<")
        if not line or line.startswith("#"):
            continue
        note = ""
        if "#" in line:
            line, note = line.split("#", 1)
            line, note = line.strip(), note.strip()
        if "<" not in line:
            raise ValueError(f"第 {lineno} 行格式有误，应为 浅布样<深布样：{raw.strip()}")
        left, right = line.split("<", 1)
        a, b = left.strip(), right.strip()
        if not a or not b or a == b:
            raise ValueError(f"第 {lineno} 行布样编号无效：{raw.strip()}")
        out.append((a, b, note))
    return out


# ---------------------------------------------------------------- 流水

def _log(conn: sqlite3.Connection, batch_id: int, action: str, detail: str) -> None:
    conn.execute(
        "INSERT INTO event(batch_id, action, detail) VALUES (?, ?, ?)",
        (batch_id, action, detail),
    )


# ---------------------------------------------------------------- 建批

def create_batch(conn: sqlite3.Connection, name: str, code_text: str,
                 comp_text: str) -> int:
    name = name.strip() or "未命名批次"
    codes = parse_sample_codes(code_text)
    pairs = parse_comparison_lines(comp_text)
    code_set = set(codes)
    for a, b, _ in pairs:
        if a not in code_set or b not in code_set:
            raise ValueError(f"比对里出现了未登记的布样：{a} 或 {b}")

    cur = conn.execute("INSERT INTO batch(name) VALUES (?)", (name,))
    batch_id = cur.lastrowid
    conn.executemany(
        "INSERT INTO sample(batch_id, code) VALUES (?, ?)",
        [(batch_id, c) for c in codes],
    )
    sample_map = {r["code"]: r["id"] for r in conn.execute(
        "SELECT id, code FROM sample WHERE batch_id=?", (batch_id,))}
    conn.executemany(
        "INSERT INTO comparison(batch_id, lighter_id, darker_id, note) "
        "VALUES (?, ?, ?, ?)",
        [(batch_id, sample_map[a], sample_map[b], note) for a, b, note in pairs],
    )
    _log(conn, batch_id, "create",
         f"建档：{len(codes)} 块布样，{len(pairs)} 笔比对")
    conn.commit()
    recompute(conn, batch_id)
    return batch_id


# ---------------------------------------------------------------- 重算

def recompute(conn: sqlite3.Connection, batch_id: int, *,
              log: bool = True) -> dict:
    samples = conn.execute(
        "SELECT id, code FROM sample WHERE batch_id=? ORDER BY code",
        (batch_id,)).fetchall()
    node_ids = [r["id"] for r in samples]
    comps = conn.execute(
        "SELECT id, lighter_id, darker_id, state FROM comparison "
        "WHERE batch_id=?", (batch_id,)).fetchall()

    raw_arcs = []
    pool_ids: set[int] = set()
    for c in comps:
        if c["state"] in (STATE_ACTIVE, STATE_LISTED):
            # active：普通候选；listed：解锁后重新进入流程的笔同样可被列入重比
            pool_ids.add(c["id"])
            raw_arcs.append((c["lighter_id"], c["darker_id"], 1, True, [c["id"]]))
        elif c["state"] == STATE_LOCKED:
            # 锁定边：参与成环约束，但不可删（removable=False）
            raw_arcs.append((c["lighter_id"], c["darker_id"], 1, False, []))

    result = min_feedback_arcs(node_ids, raw_arcs)
    listed_ids = set(result["record_ids"])

    if not result["feasible"]:
        # 锁定结论成环：停发新单，已领走的仍可回填
        cycle_codes = [
            next(r["code"] for r in samples if r["id"] == nid)
            for nid in (result["locked_cycle"] or [])
        ]
        conn.execute(
            "UPDATE batch SET blocked=1, cycle_json=? WHERE id=?",
            (json.dumps(cycle_codes, ensure_ascii=False), batch_id))
        if log:
            _log(conn, batch_id, "blocked",
                 "锁定结论成环，停发新单：" + " < ".join(cycle_codes) + " 闭合")
        conn.commit()
        return {"blocked": True, "cycle": cycle_codes,
                "cost": None, "exact": True, "listed_ids": sorted(listed_ids)}

    # 候选池内：选中的上清单，其余恢复为有效；claimed / locked 不动
    for cid in pool_ids:
        new_state = STATE_LISTED if cid in listed_ids else STATE_ACTIVE
        conn.execute(
            "UPDATE comparison SET state=?, updated_at=datetime('now') WHERE id=?",
            (new_state, cid))
    conn.execute(
        "UPDATE batch SET blocked=0, cycle_json=NULL WHERE id=?", (batch_id,))
    if log:
        kind = "最优" if result["exact"] else "贪心（规模保护回退）"
        _log(conn, batch_id, "recompute",
             f"重算重比清单：{len(listed_ids)} 笔（{kind}）")
    conn.commit()
    return {"blocked": False, "cycle": None,
            "cost": result["cost"], "exact": result["exact"],
            "listed_ids": sorted(listed_ids)}


# ---------------------------------------------------------------- 领单/回填/解锁

def claim(conn: sqlite3.Connection, batch_id: int, comparison_id: int,
          worker: str) -> None:
    row = conn.execute(
        "SELECT state FROM comparison WHERE id=? AND batch_id=?",
        (comparison_id, batch_id)).fetchone()
    if row is None:
        raise ValueError("比对记录不存在")
    batch = conn.execute(
        "SELECT blocked FROM batch WHERE id=?", (batch_id,)).fetchone()
    if batch["blocked"]:
        raise ValueError("锁定结论已成环，已停发新单；在办记录仍可回填")
    if row["state"] != STATE_LISTED:
        raise ValueError("只有当前清单上的记录才能领单，且在办的不能再领")
    conn.execute(
        "UPDATE comparison SET state='claimed', worker=?, "
        "updated_at=datetime('now') WHERE id=?",
        (worker.strip() or "未署名", comparison_id))
    _log(conn, batch_id, "claim", f"领走比对 #{comparison_id}（{worker or '未署名'}）")
    conn.commit()
    # 领单也刷新清单（在办笔退出候选池）
    recompute(conn, batch_id, log=False)


def backfill(conn: sqlite3.Connection, batch_id: int, comparison_id: int,
             result: str, note: str = "") -> None:
    row = conn.execute(
        "SELECT * FROM comparison WHERE id=? AND batch_id=?",
        (comparison_id, batch_id)).fetchone()
    if row is None:
        raise ValueError("比对记录不存在")
    if row["state"] != STATE_CLAIMED:
        raise ValueError("只有在办（已领走）的记录才能回填")
    if result not in ("light", "dark"):
        raise ValueError("回填结论无效")

    if result == "light":   # 原浅端确实更浅，方向不变
        lighter, darker = row["lighter_id"], row["darker_id"]
        result_text = "原浅端更浅（方向不变）"
    else:                   # 原浅端其实更深，翻转方向
        lighter, darker = row["darker_id"], row["lighter_id"]
        result_text = "方向翻转"
    conn.execute(
        "UPDATE comparison SET state='locked', result=?, lighter_id=?, "
        "darker_id=?, note=?, updated_at=datetime('now') WHERE id=?",
        (result, lighter, darker, note.strip(), comparison_id))
    _log(conn, batch_id, "backfill",
         f"回填比对 #{comparison_id} 并锁定：{result_text}")
    conn.commit()
    recompute(conn, batch_id)


def unlock(conn: sqlite3.Connection, batch_id: int, comparison_id: int) -> None:
    row = conn.execute(
        "SELECT state FROM comparison WHERE id=? AND batch_id=?",
        (comparison_id, batch_id)).fetchone()
    if row is None:
        raise ValueError("比对记录不存在")
    if row["state"] != STATE_LOCKED:
        raise ValueError("只有已锁定的记录才能解锁")
    # 先放回清单候选，再统一重算（重算可能让它继续 listed 或回到 active）
    conn.execute(
        "UPDATE comparison SET state='listed', updated_at=datetime('now') WHERE id=?",
        (comparison_id,))
    _log(conn, batch_id, "unlock", f"解锁比对 #{comparison_id}，重新进入重比流程")
    conn.commit()
    recompute(conn, batch_id)


# ---------------------------------------------------------------- 查询

def list_batches(conn: sqlite3.Connection):
    return conn.execute(
        "SELECT b.*, "
        " (SELECT COUNT(*) FROM sample s WHERE s.batch_id=b.id) AS n_samples, "
        " (SELECT COUNT(*) FROM comparison c WHERE c.batch_id=b.id) AS n_comps "
        "FROM batch b ORDER BY b.id DESC").fetchall()


def get_batch(conn: sqlite3.Connection, batch_id: int):
    batch = conn.execute("SELECT * FROM batch WHERE id=?", (batch_id,)).fetchone()
    if batch is None:
        return None
    samples = conn.execute(
        "SELECT * FROM sample WHERE batch_id=? ORDER BY code", (batch_id,)).fetchall()
    return batch, samples


def get_comparisons(conn: sqlite3.Connection, batch_id: int):
    return conn.execute(
        "SELECT c.*, sl.code AS lighter_code, sd.code AS darker_code "
        "FROM comparison c "
        "JOIN sample sl ON sl.id=c.lighter_id "
        "JOIN sample sd ON sd.id=c.darker_id "
        "WHERE c.batch_id=? ORDER BY c.id", (batch_id,)).fetchall()


def get_events(conn: sqlite3.Connection, batch_id: int):
    return conn.execute(
        "SELECT * FROM event WHERE batch_id=? ORDER BY id DESC LIMIT 50",
        (batch_id,)).fetchall()


def get_ordering(conn: sqlite3.Connection, batch_id: int):
    """按 active + locked 结论排浅→深；claimed/listed 暂不参与。"""
    batch, samples = get_batch(conn, batch_id)
    edges = conn.execute(
        "SELECT lighter_id, darker_id FROM comparison "
        "WHERE batch_id=? AND state IN ('active','locked')",
        (batch_id,)).fetchall()
    node_ids = [r["id"] for r in samples]
    order, layers = topo_order(node_ids, [(r["lighter_id"], r["darker_id"])
                                          for r in edges])
    if order is None:
        return None, None
    code_of = {r["id"]: r["code"] for r in samples}
    ordered = [code_of[nid] for nid in order]
    layer_groups: dict[int, list[str]] = {}
    for nid in node_ids:
        layer_groups.setdefault(layers[nid], []).append(code_of[nid])
    return ordered, [layer_groups[k] for k in sorted(layer_groups)]


def current_cycle(conn: sqlite3.Connection, batch_id: int):
    row = conn.execute(
        "SELECT cycle_json FROM batch WHERE id=?", (batch_id,)).fetchone()
    if not row or not row["cycle_json"]:
        return None
    return json.loads(row["cycle_json"])
