"""工作流测试：建批、最小重比清单、领单/回填/解锁、成环停单、排序。

仅依赖标准库（直接使用 sqlite3 与 services 层），离线可跑：
    python3 -m unittest discover -s tests -v
"""
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.db import get_conn, init_db            # noqa: E402
from app import services as svc                 # noqa: E402


class WorkflowTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "test.db"
        self.conn = get_conn(self.db_path)
        init_db(self.conn)

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def states(self, bid):
        rows = self.conn.execute(
            "SELECT id, state FROM comparison WHERE batch_id=? ORDER BY id",
            (bid,)).fetchall()
        return {r["id"]: r["state"] for r in rows}

    def make_batch(self, codes, lines, name="t"):
        return svc.create_batch(
            self.conn, name, ",".join(codes), "\n".join(lines))


class RecomputeTests(WorkflowTestBase):

    def test_minimum_list_on_three_cycle(self):
        bid = self.make_batch(
            ["S1", "S2", "S3"], ["S1<S2", "S2<S3", "S3<S1"])
        states = self.states(bid)
        listed = [cid for cid, s in states.items() if s == svc.STATE_LISTED]
        active = [cid for cid, s in states.items() if s == svc.STATE_ACTIVE]
        self.assertEqual(len(listed), 1)   # 最少一笔重比即可破环
        self.assertEqual(len(active), 2)
        ordering, _ = svc.get_ordering(self.conn, bid)
        self.assertEqual(len(ordering), 3)
        self.assertIsNotNone(ordering)

    def test_no_conflict_empty_list(self):
        bid = self.make_batch(
            ["S1", "S2", "S3"], ["S1<S2", "S2<S3", "S1<S3"])
        states = self.states(bid)
        self.assertTrue(all(s == svc.STATE_ACTIVE for s in states.values()))
        ordering, layers = svc.get_ordering(self.conn, bid)
        self.assertEqual(ordering, ["S1", "S2", "S3"])
        self.assertEqual(layers, [["S1"], ["S2"], ["S3"]])

    def test_duplicate_pair_allowed_and_weighted(self):
        # 1→2 两笔，2→1 一笔：删代价小的 2→1 那一笔
        bid = self.make_batch(
            ["S1", "S2"], ["S1<S2", "S1<S2", "S2<S1"])
        states = self.states(bid)
        listed = [cid for cid, s in states.items() if s == svc.STATE_LISTED]
        self.assertEqual(len(listed), 1)
        row = self.conn.execute(
            "SELECT sl.code AS lighter_code, sd.code AS darker_code "
            "FROM comparison c "
            "JOIN sample sl ON sl.id=c.lighter_id "
            "JOIN sample sd ON sd.id=c.darker_id WHERE c.id=?",
            (listed[0],)).fetchone()
        self.assertEqual((row["lighter_code"], row["darker_code"]),
                         ("S2", "S1"))

    def test_repeated_comparisons_more_than_14_samples_rejected(self):
        with self.assertRaises(ValueError):
            svc.parse_sample_codes(",".join(f"S{i}" for i in range(15)))


class ClaimBackfillTests(WorkflowTestBase):

    def _one_listed(self, bid):
        return next(cid for cid, s in self.states(bid).items()
                    if s == svc.STATE_LISTED)

    def test_claim_only_listed_and_no_double_claim(self):
        bid = self.make_batch(
            ["S1", "S2", "S3"], ["S1<S2", "S2<S3", "S3<S1"])
        cid = self._one_listed(bid)
        svc.claim(self.conn, bid, cid, "阿英")
        self.assertEqual(self.states(bid)[cid], svc.STATE_CLAIMED)
        # 在办的不能再领
        with self.assertRaises(ValueError):
            svc.claim(self.conn, bid, cid, "别人")
        # active 的也不能领
        active_id = next(cid for cid, s in self.states(bid).items()
                         if s == svc.STATE_ACTIVE)
        with self.assertRaises(ValueError):
            svc.claim(self.conn, bid, active_id, "阿英")
        # 在办笔不参与排序：剩余两笔若成不了链则只排出可比部分
        ordering, _ = svc.get_ordering(self.conn, bid)
        self.assertEqual(len(ordering), 3)  # 剩两条边仍是一条链或断链，节点都在

    def test_backfill_locks_and_ordering_obeys(self):
        bid = self.make_batch(
            ["S1", "S2", "S3"], ["S1<S2", "S2<S3", "S3<S1"])
        cid = self._one_listed(bid)
        # 记录该笔原始方向
        row = self.conn.execute(
            "SELECT sl.code AS lighter_code, sd.code AS darker_code "
            "FROM comparison c "
            "JOIN sample sl ON sl.id=c.lighter_id "
            "JOIN sample sd ON sd.id=c.darker_id WHERE c.id=?",
            (cid,)).fetchone()
        svc.claim(self.conn, bid, cid, "阿英")
        svc.backfill(self.conn, bid, cid, "light", "复核无误")
        self.assertEqual(self.states(bid)[cid], svc.STATE_LOCKED)
        ordering, _ = svc.get_ordering(self.conn, bid)
        # 锁定方向必须被遵守：原浅端在原深端前面
        self.assertLess(ordering.index(row["lighter_code"]),
                        ordering.index(row["darker_code"]))
        # 该笔锁定后离开重比清单（清单里只剩后续破环仍需要的笔）
        self.assertNotEqual(self.states(bid)[cid], svc.STATE_LISTED)

    def test_backfill_flip_direction(self):
        bid = self.make_batch(["S1", "S2"], ["S1<S2", "S2<S1"])
        cid = self._one_listed(bid)  # 代价相同，取 id 小者，即 S1<S2 那笔
        row = self.conn.execute(
            "SELECT lighter_id, darker_id FROM comparison WHERE id=?",
            (cid,)).fetchone()
        svc.claim(self.conn, bid, cid, "阿英")
        svc.backfill(self.conn, bid, cid, "dark")  # 翻转：S2 更浅
        row2 = self.conn.execute(
            "SELECT lighter_id, darker_id, result FROM comparison WHERE id=?",
            (cid,)).fetchone()
        self.assertEqual(row2["result"], "dark")
        self.assertEqual(row2["lighter_id"], row["darker_id"])
        self.assertEqual(row2["darker_id"], row["lighter_id"])
        ordering, _ = svc.get_ordering(self.conn, bid)
        self.assertEqual(ordering, ["S2", "S1"])

    def test_unlock_returns_to_workflow(self):
        bid = self.make_batch(
            ["S1", "S2", "S3"], ["S1<S2", "S2<S3", "S3<S1"])
        cid = self._one_listed(bid)
        svc.claim(self.conn, bid, cid, "阿英")
        svc.backfill(self.conn, bid, cid, "light")
        self.assertEqual(self.states(bid)[cid], svc.STATE_LOCKED)
        svc.unlock(self.conn, bid, cid)
        self.assertIn(self.states(bid)[cid],
                      (svc.STATE_LISTED, svc.STATE_ACTIVE))
        # 解锁后重新出现清单（环又回来了）
        self.assertIn(svc.STATE_LISTED, self.states(bid).values())

    def test_events_recorded(self):
        bid = self.make_batch(
            ["S1", "S2"], ["S1<S2", "S2<S1"])
        cid = self._one_listed(bid)
        svc.claim(self.conn, bid, cid, "阿英")
        svc.backfill(self.conn, bid, cid, "light")
        actions = {r["action"] for r in
                   self.conn.execute("SELECT action FROM event WHERE batch_id=?",
                                     (bid,)).fetchall()}
        self.assertIn("claim", actions)
        self.assertIn("backfill", actions)
        self.assertIn("recompute", actions)


class BlockedCycleTests(WorkflowTestBase):

    def test_locked_cycle_blocks_new_claims_but_claimed_can_backfill(self):
        # 四个互不相交的双向对（四个独立 2-环），最小重比清单恰为 4 笔
        bid = self.make_batch(
            ["S1", "S2", "S3", "S4", "S5", "S6", "S7", "S8"],
            ["S1<S2", "S2<S1",
             "S3<S4", "S4<S3",
             "S5<S6", "S6<S5",
             "S7<S8", "S8<S7"])
        listed_ids = [cid for cid, s in self.states(bid).items()
                      if s == svc.STATE_LISTED]
        self.assertEqual(len(listed_ids), 4)
        # 领走前三对的重比笔，第四对的 listed 保留，用来验证停单后不可领
        claimed_a, claimed_b, claimed_c, leftover_listed = listed_ids
        for cid, worker in ((claimed_a, "阿英"), (claimed_b, "阿芳"),
                            (claimed_c, "阿兰")):
            svc.claim(self.conn, bid, cid, worker)

        # 只把第四对两条边都置为锁定，构造唯一的“纯锁定 2-环”；
        # 其余对的对向 active 笔保持在候选池，不另造锁定环
        pair_rows = self.conn.execute(
            "SELECT id FROM comparison WHERE batch_id=? "
            "AND lighter_id IN (SELECT id FROM sample WHERE code IN ('S7','S8'))",
            (bid,)).fetchall()
        pair_ids = {r["id"] for r in pair_rows}
        self.assertEqual(len(pair_ids), 2)
        self.assertIn(leftover_listed, pair_ids)
        self.conn.execute(
            "UPDATE comparison SET state='locked' WHERE id IN (%s)"
            % ",".join(str(i) for i in pair_ids))
        self.conn.commit()
        svc.recompute(self.conn, bid)

        batch = self.conn.execute(
            "SELECT blocked, cycle_json FROM batch WHERE id=?",
            (bid,)).fetchone()
        self.assertEqual(batch["blocked"], 1)
        self.assertTrue(batch["cycle_json"])
        # 停发新单：清单上若还有笔也不能领
        for cid, s in self.states(bid).items():
            if s == svc.STATE_LISTED:
                with self.assertRaises(ValueError):
                    svc.claim(self.conn, bid, cid, "新人")
        # 在办的仍可回填
        svc.backfill(self.conn, bid, claimed_a, "light")
        self.assertEqual(self.states(bid)[claimed_a], svc.STATE_LOCKED)
        # 回填后重算：唯一锁定环仍在，继续停单
        batch = self.conn.execute(
            "SELECT blocked FROM batch WHERE id=?", (bid,)).fetchone()
        self.assertEqual(batch["blocked"], 1)

        # 解锁锁定环上那笔原 listed 记录后恢复发单
        svc.unlock(self.conn, bid, leftover_listed)
        batch = self.conn.execute(
            "SELECT blocked FROM batch WHERE id=?", (bid,)).fetchone()
        self.assertEqual(batch["blocked"], 0)
        new_listed = [cid for cid, s in self.states(bid).items()
                      if s == svc.STATE_LISTED]
        self.assertTrue(new_listed)

    def test_ordering_none_when_locked_graph_cyclic(self):
        bid = self.make_batch(
            ["S1", "S2", "S3"], ["S1<S2", "S2<S3", "S3<S1"])
        self.conn.execute(
            "UPDATE comparison SET state='locked' WHERE batch_id=?", (bid,))
        self.conn.commit()
        svc.recompute(self.conn, bid)
        ordering, layers = svc.get_ordering(self.conn, bid)
        self.assertIsNone(ordering)
        self.assertIsNone(layers)


if __name__ == "__main__":
    unittest.main()
