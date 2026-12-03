"""取证盒功能测试：最少装盒双链、成环/无法反转提示、封盒与封盒后重核验。

仅依赖标准库（sqlite3 + services/evidence 层），离线可跑：
    python3 -I -m unittest tests.test_evidence_box -v
"""
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.db import get_conn, init_db            # noqa: E402
from app import services as svc                 # noqa: E402
from app import box_service as boxes            # noqa: E402
from app import evidence as ev                  # noqa: E402


class BoxTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "box.db"
        self.conn = get_conn(self.db_path)
        init_db(self.conn)

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def make_batch(self, codes, d65_lines, name="取证测试"):
        return svc.create_batch(
            self.conn, name, ",".join(codes), "\n".join(d65_lines))

    def sid(self, bid, code):
        return self.conn.execute(
            "SELECT id FROM sample WHERE batch_id=? AND code=?",
            (bid, code)).fetchone()["id"]

    def add_tl(self, text):
        return boxes.add_tl84_text(self.conn, self.bid, text)

    def plan(self, a, b, allowed=None):
        return boxes.plan_for_pair(
            self.conn, self.bid, self.sid(self.bid, a), self.sid(self.bid, b),
            allowed_nodes=([self.sid(self.bid, c) for c in allowed]
                           if allowed is not None else None))


class MinimalBoxTests(BoxTestBase):

    def setUp(self):
        super().setUp()
        # A⇄B 争议；C 是两链共用中间块；D/E 构成互不共用的备选链。
        self.bid = self.make_batch(
            ["A", "B", "C", "D", "E"],
            ["A<C", "C<B",      # D65 主链 A→C→B（A 比 B 浅）
             "A<D", "D<B"])     # D65 备选 A→D→B
        self.add_tl(
            "B<C\nC<A\n"        # TL84 反向主链 B→C→A（B 比 A 浅），共用 C
            "B<E\nE<A")         # TL84 备选 B→E→A

    def test_two_opposite_chains_share_sample_and_box_is_minimal(self):
        plan = self.plan("A", "B")
        self.assertTrue(plan["ok"], plan.get("reason"))
        # 方向指派：D65 证 A→B，TL84 证 B→A
        self.assertEqual(plan["orientation"], "d65_x_to_y")
        self.assertEqual(plan["d65"]["codes"], ["A", "C", "B"])
        self.assertEqual(plan["tl84"]["codes"], ["B", "C", "A"])
        self.assertEqual(plan["d65"]["proves"], "A 比 B 浅")
        self.assertEqual(plan["tl84"]["proves"], "B 比 A 浅")
        # 盒 = 并集去重 = {A,B,C}，3 块为全局最少
        self.assertEqual(plan["box_codes"], ["A", "B", "C"])
        self.assertEqual(plan["box_count"], 3)
        # 两链共用 A、B（争议两端）与中间块 C
        self.assertEqual(set(plan["shared_codes"]), {"A", "B", "C"})
        # 链上每一步都能定位到具体比对笔
        self.assertEqual([s["ref"] for s in plan["d65"]["steps"]],
                         ["D65#1", "D65#2"])
        self.assertEqual([s["ref"] for s in plan["tl84"]["steps"]],
                         ["TL84#1", "TL84#2"])
        # 独立暴力核验：不存在 ≤2 块的可行盒
        code_of = {r["id"]: r["code"] for r in self.conn.execute(
            "SELECT id,code FROM sample WHERE batch_id=?", (self.bid,))}
        x, y = self.sid(self.bid, "A"), self.sid(self.bid, "B")
        d_edges = boxes._d65_edges(self.conn, self.bid)
        t_edges = boxes._tl84_edges(self.conn, self.bid)
        nodes = list(code_of)
        feasible_sizes = []
        for mask in range(1 << len(nodes)):
            B = [n for i, n in enumerate(nodes) if mask >> i & 1]
            if x not in B or y not in B:
                continue
            if (ev.find_path(B, d_edges, x, y) is not None
                    and ev.find_path(B, t_edges, y, x) is not None):
                feasible_sizes.append(len(B))
        self.assertEqual(min(feasible_sizes), 3)

    def test_disjoint_chains_box_count_is_union(self):
        # 去掉共用 C 的两边后，只能走 D/E 两条不相交链，盒为 4 块
        cid = self.sid(self.bid, "C")
        self.conn.execute("DELETE FROM tl84_comparison WHERE batch_id=?",
                          (self.bid,))
        self.conn.execute(
            "DELETE FROM comparison WHERE batch_id=? "
            "AND (lighter_id=? OR darker_id=?)", (self.bid, cid, cid))
        self.conn.commit()
        self.add_tl("B<E\nE<A")
        plan = self.plan("A", "B")
        self.assertTrue(plan["ok"], plan.get("reason"))
        self.assertEqual(set(plan["box_codes"]), {"A", "B", "D", "E"})
        self.assertEqual(plan["box_count"], 4)
        # 没有共同中间块，共用集合只剩争议两端
        self.assertEqual(set(plan["shared_codes"]), {"A", "B"})


class PlanFailureTests(BoxTestBase):

    def test_tl84_cycle_reported_with_loop(self):
        self.bid = self.make_batch(
            ["A", "B", "C", "D", "E"],
            ["A<C", "C<B"])
        self.add_tl("B<C\nC<A\nD<E\nE<D")  # 反向链之外另造 D↔E 环
        plan = self.plan("A", "B")
        self.assertFalse(plan["ok"])
        self.assertEqual(plan["reason_code"], "cycle_tl84")
        self.assertEqual(set(plan["cycle_codes"]), {"D", "E"})
        self.assertIn("TL84", plan["reason"])
        with self.assertRaises(boxes.BoxError):
            boxes.seal_box(self.conn, self.bid,
                           self.sid(self.bid, "A"), self.sid(self.bid, "B"))

    def test_d65_locked_cycle_blocks_plan_and_seal(self):
        self.bid = self.make_batch(["A", "B"], ["A<B", "B<A"])

        def listed_cid():
            return self.conn.execute(
                "SELECT id FROM comparison WHERE batch_id=? AND state='listed'",
                (self.bid,)).fetchone()["id"]

        # 把两个方向的笔依次领走、原向回填锁定，形成纯锁定 2-环 → 停单
        cid1 = listed_cid()
        svc.claim(self.conn, self.bid, cid1, "阿英")
        svc.backfill(self.conn, self.bid, cid1, "light")
        cid2 = listed_cid()
        self.assertIsNotNone(cid2)
        svc.claim(self.conn, self.bid, cid2, "阿芳")
        svc.backfill(self.conn, self.bid, cid2, "light")
        blocked = self.conn.execute(
            "SELECT blocked, cycle_json FROM batch WHERE id=?",
            (self.bid,)).fetchone()
        self.assertEqual(blocked["blocked"], 1)

        plan = self.plan("A", "B")
        self.assertFalse(plan["ok"])
        self.assertEqual(plan["reason_code"], "cycle_d65")
        self.assertEqual(set(plan["cycle_codes"]), {"A", "B"})
        with self.assertRaises(boxes.BoxError):
            boxes.seal_box(self.conn, self.bid,
                           self.sid(self.bid, "A"), self.sid(self.bid, "B"))

    def test_same_direction_is_not_reversal(self):
        self.bid = self.make_batch(
            ["A", "B", "C"], ["A<C", "C<B"])
        self.add_tl("A<C\nC<B")  # TL84 也说 A 更浅，方向相同
        plan = self.plan("A", "B")
        self.assertFalse(plan["ok"])
        self.assertEqual(plan["reason_code"], "no_opposite_chain")
        self.assertIn("同向", plan["reason"])
        with self.assertRaises(boxes.BoxError):
            boxes.seal_box(self.conn, self.bid,
                           self.sid(self.bid, "A"), self.sid(self.bid, "B"))

    def test_missing_tl84_chain_reason(self):
        self.bid = self.make_batch(["A", "B", "C"], ["A<C", "C<B"])
        plan = self.plan("A", "B")
        self.assertFalse(plan["ok"])
        self.assertIn("TL84", plan["reason"])
        self.assertIn("补录", plan["reason"])

    def test_invalid_pair_rejected(self):
        self.bid = self.make_batch(["A", "B"], ["A<B"])
        with self.assertRaises(boxes.BoxError):
            boxes.plan_for_pair(self.conn, self.bid,
                                self.sid(self.bid, "A"),
                                self.sid(self.bid, "A"))
        with self.assertRaises(boxes.BoxError):
            boxes.add_tl84_text(self.conn, self.bid, "A<Z")


class SealAndRecheckTests(BoxTestBase):

    def setUp(self):
        super().setUp()
        # A、B 争议；C 共用；D 登记在批次但不进盒（封盒后用它造盒外新链）
        self.bid = self.make_batch(
            ["A", "B", "C", "D"],
            ["A<C", "C<B"])
        self.add_tl("B<C\nC<A")
        self.a = self.sid(self.bid, "A")
        self.b = self.sid(self.bid, "B")
        self.c = self.sid(self.bid, "C")
        self.d = self.sid(self.bid, "D")

    def _seal_main_box(self, who="测试员"):
        return boxes.seal_box(self.conn, self.bid, self.a, self.b, who)

    def test_seal_registers_minimal_box_and_snapshot(self):
        box_id = self._seal_main_box()
        box = self.conn.execute(
            "SELECT * FROM evidence_box WHERE id=?", (box_id,)).fetchone()
        self.assertEqual(box["status"], boxes.BOX_SEALED)
        self.assertEqual(box["sealed_by"], "测试员")
        registered = [r["sample_id"] for r in self.conn.execute(
            "SELECT sample_id FROM evidence_box_sample WHERE box_id=? "
            "ORDER BY sample_id", (box_id,)).fetchall()]
        self.assertEqual(registered, sorted([self.a, self.b, self.c]))
        snap_d = json.loads(box["d65_chain_json"])
        snap_t = json.loads(box["tl84_chain_json"])
        self.assertEqual(snap_d["codes"], ["A", "C", "B"])
        self.assertEqual(snap_t["codes"], ["B", "C", "A"])
        # 封盒核验留痕
        checks = self.conn.execute(
            "SELECT ok FROM evidence_check WHERE box_id=?", (box_id,)).fetchall()
        self.assertEqual(len(checks), 1)
        self.assertEqual(checks[0]["ok"], 1)
        # 流水
        actions = {r["action"] for r in self.conn.execute(
            "SELECT action FROM event WHERE batch_id=?", (self.bid,)).fetchall()}
        self.assertIn("box_seal", actions)

        views = boxes.list_box_views(self.conn, self.bid)
        self.assertEqual(len(views), 1)
        view = views[0]
        self.assertEqual(view["registered_codes"], ["A", "B", "C"])
        self.assertEqual(view["registered_count"], 3)
        self.assertEqual(view["d65"]["steps"][0]["ref"], "D65#1")
        self.assertEqual(view["tl84"]["steps"][-1]["ref"], "TL84#2")

    def test_post_seal_change_forces_supplement_without_touching_record(self):
        box_id = self._seal_main_box()
        before = self.conn.execute(
            "SELECT d65_chain_json, tl84_chain_json, box_samples_json "
            "FROM evidence_box WHERE id=?", (box_id,)).fetchone()
        frozen_d, frozen_t, frozen_samples = (
            before["d65_chain_json"], before["tl84_chain_json"],
            before["box_samples_json"])

        # 结论变动 1：删掉 TL84 链最后一步 C<A
        c_a_tl = self.conn.execute(
            "SELECT id FROM tl84_comparison WHERE batch_id=? "
            "AND lighter_id=? AND darker_id=?",
            (self.bid, self.c, self.a)).fetchone()["id"]
        boxes.delete_tl84(self.conn, self.bid, c_a_tl)
        # 结论变动 2：盒外布样 D 上出现一条新的反向绕链 B→D→A
        boxes.add_tl84_text(self.conn, self.bid, "B<D\nD<A")

        # 全批次视角下反转其实仍可证，但最小盒变成 {A,B,C,D}；
        # 封盒后核验只允许用盒内 {A,B,C}，D 不得参与。
        full = boxes.plan_for_pair(self.conn, self.bid, self.a, self.b)
        self.assertTrue(full["ok"])
        self.assertEqual(set(full["box_codes"]), {"A", "B", "C", "D"})

        result = boxes.recheck_box(self.conn, box_id)
        self.assertFalse(result["ok"])
        box = self.conn.execute(
            "SELECT * FROM evidence_box WHERE id=?", (box_id,)).fetchone()
        self.assertEqual(box["status"], boxes.BOX_SUPPLEMENT)
        self.assertEqual(box["last_check_ok"], 0)
        self.assertIn("只用盒内布样无法再证明反转", box["last_check_reason"])
        self.assertIn("TL84", box["last_check_reason"])

        # 原装盒记录照旧：快照 JSON、登记清单、junction 均未变
        after = self.conn.execute(
            "SELECT d65_chain_json, tl84_chain_json, box_samples_json "
            "FROM evidence_box WHERE id=?", (box_id,)).fetchone()
        self.assertEqual(after["d65_chain_json"], frozen_d)
        self.assertEqual(after["tl84_chain_json"], frozen_t)
        self.assertEqual(after["box_samples_json"], frozen_samples)
        registered = [r["sample_id"] for r in self.conn.execute(
            "SELECT sample_id FROM evidence_box_sample WHERE box_id=? "
            "ORDER BY sample_id", (box_id,)).fetchall()]
        self.assertEqual(registered, sorted([self.a, self.b, self.c]))
        # 旧 TL84 快照里的链仍完整可渲染（含已删除笔号与编号）
        snap_t = json.loads(after["tl84_chain_json"])
        self.assertEqual(snap_t["codes"], ["B", "C", "A"])
        self.assertEqual(snap_t["steps"][-1]["ref_id"], c_a_tl)

        # 核验留痕新增一条失败记录，封盒时的成功记录仍在
        oks = [r["ok"] for r in self.conn.execute(
            "SELECT ok FROM evidence_check WHERE box_id=? ORDER BY id",
            (box_id,)).fetchall()]
        self.assertEqual(oks, [1, 0])
        actions = {r["action"] for r in self.conn.execute(
            "SELECT action FROM event WHERE batch_id=?", (self.bid,)).fetchall()}
        self.assertIn("box_recheck", actions)

        # 补回 C<A 结论后重新核验通过，盒状态恢复 sealed；封盒快照仍不变
        boxes.add_tl84_text(self.conn, self.bid, "C<A")
        again = boxes.recheck_box(self.conn, box_id)
        self.assertTrue(again["ok"], again["reason"])
        box2 = self.conn.execute(
            "SELECT status, d65_chain_json, tl84_chain_json, box_samples_json "
            "FROM evidence_box WHERE id=?", (box_id,)).fetchone()
        self.assertEqual(box2["status"], boxes.BOX_SEALED)
        self.assertEqual(box2["d65_chain_json"], frozen_d)
        self.assertEqual(box2["tl84_chain_json"], frozen_t)
        self.assertEqual(box2["box_samples_json"], frozen_samples)

    def test_recheck_cycle_after_change_marks_supplement(self):
        box_id = boxes.seal_box(self.conn, self.bid, self.a, self.b, "阿英")
        # 盒内制造 TL84 环：补一条 A<C 的对向边（盒内已有 C<A）
        boxes.add_tl84_text(self.conn, self.bid, "A<C")
        result = boxes.recheck_box(self.conn, box_id)
        self.assertFalse(result["ok"])
        self.assertEqual(result["plan"]["reason_code"], "cycle_tl84")
        box = self.conn.execute(
            "SELECT status FROM evidence_box WHERE id=?", (box_id,)).fetchone()
        self.assertEqual(box["status"], boxes.BOX_SUPPLEMENT)

    def test_recheck_detects_d65_conclusion_change_inside_box(self):
        box_id = self._seal_main_box()
        # 封盒后 D65 链上 C<B 这笔结论退出当前有效集合（模拟重比流程中被列走/
        # 结论更正），只用盒内 A,B,C 时 D65 链断裂 → 待补样
        c_b = self.conn.execute(
            "SELECT id FROM comparison WHERE batch_id=? "
            "AND lighter_id=? AND darker_id=?",
            (self.bid, self.c, self.b)).fetchone()["id"]
        self.conn.execute(
            "UPDATE comparison SET state='listed' WHERE id=?", (c_b,))
        self.conn.commit()
        result = boxes.recheck_box(self.conn, box_id)
        self.assertFalse(result["ok"])
        box = self.conn.execute(
            "SELECT status, last_check_reason FROM evidence_box WHERE id=?",
            (box_id,)).fetchone()
        self.assertEqual(box["status"], boxes.BOX_SUPPLEMENT)
        self.assertIn("D65", box["last_check_reason"])

    def test_delete_box_removes_records(self):
        box_id = boxes.seal_box(self.conn, self.bid, self.a, self.b)
        boxes.delete_box(self.conn, box_id)
        self.assertIsNone(self.conn.execute(
            "SELECT id FROM evidence_box WHERE id=?", (box_id,)).fetchone())
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) AS n FROM evidence_box_sample WHERE box_id=?",
            (box_id,)).fetchone()["n"], 0)
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) AS n FROM evidence_check WHERE box_id=?",
            (box_id,)).fetchone()["n"], 0)


if __name__ == "__main__":
    unittest.main()
