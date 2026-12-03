"""取证盒 Flask 视图层测试：建档 → 录 TL84 → 预览双链 → 封盒 → 改结论 → 重核验。

安装了 Flask 才运行（与 test_web.py 同样的跳过策略）：
    PYTHONPATH=/path/to/flask python3 -m unittest tests.test_evidence_box_web -v
"""
import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

try:
    import flask  # noqa: F401
    FLASK_AVAILABLE = True
except ImportError:
    FLASK_AVAILABLE = False


@unittest.skipUnless(FLASK_AVAILABLE, "环境未安装 Flask，跳过视图测试")
class EvidenceBoxWebTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "web_box.db"
        # 必须在 create_app / 请求取连接前把默认库指到临时文件
        from app import db as db_mod
        self._orig_db_path = db_mod.DB_PATH
        db_mod.DB_PATH = self.db_path
        from app.app import create_app
        self.app = create_app()
        self.client = self.app.test_client()

    def tearDown(self):
        from app import db as db_mod
        db_mod.DB_PATH = self._orig_db_path
        self.tmp.cleanup()

    def _conn(self):
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        return conn

    def test_full_evidence_flow_over_http(self):
        # 1) 建批次：A⇄B 争议，C 为两链共用中间块，D 暂不参与
        r = self.client.post("/batches/new", data={
            "name": "换灯争议",
            "codes": "A,B,C,D",
            "comparisons": "A<C\nC<B\nA<D\nD<B",
        }, follow_redirects=True)
        self.assertEqual(r.status_code, 200)
        page = r.get_data(as_text=True)
        self.assertIn("染坊排色阶", page)

        # 2) 另录 TL84 反向链（B→C→A）
        r = self.client.post("/batches/1/tl84/add",
                             data={"tl84_text": "B<C\nC<A"},
                             follow_redirects=True)
        self.assertEqual(r.status_code, 200)
        self.assertIn("已录入 2 笔 TL84", r.get_data(as_text=True))

        # 3) GET 预览：选 A(id=1) 与 B(id=2)
        r = self.client.get("/batches/1?da=1&db=2")
        self.assertEqual(r.status_code, 200)
        page = r.get_data(as_text=True)
        self.assertIn("反转成立", page)
        self.assertIn("D65 链", page)
        self.assertIn("TL84 链", page)
        self.assertIn("A</code> → <code>C", page)
        self.assertIn("B</code> → <code>C", page)
        self.assertIn("需装盒布样（3 块", page)
        self.assertIn("两链共用布样：A、B、C", page)
        self.assertIn('value="1" selected', page)
        self.assertIn('value="2" selected', page)

        # 4) 封盒
        r = self.client.post("/batches/1/boxes/seal",
                             data={"da": "1", "db": "2", "sealed_by": "测试员"},
                             follow_redirects=True)
        self.assertEqual(r.status_code, 200)
        page = r.get_data(as_text=True)
        self.assertIn("取证盒 #1 已按最新结论核对通过", page)
        self.assertIn("已封盒", page)
        self.assertIn("盒内布样（3 块", page)
        self.assertIn("封盒时固化的两条链", page)

        with self._conn() as conn:
            box = conn.execute(
                "SELECT status, d65_chain_json, tl84_chain_json, "
                "box_samples_json FROM evidence_box WHERE id=1").fetchone()
            self.assertEqual(box["status"], "sealed")
            frozen_tl = box["tl84_chain_json"]
            self.assertEqual(json.loads(box["box_samples_json"]), [1, 2, 3])
            tl_c_a = conn.execute(
                "SELECT id FROM tl84_comparison WHERE lighter_id=3 "
                "AND darker_id=1").fetchone()["id"]

        # 5) 结论变动：删掉 TL84 的 C<A，并在盒外 D 上补绕链
        r = self.client.post(f"/batches/1/tl84/{tl_c_a}/delete",
                             follow_redirects=True)
        self.assertEqual(r.status_code, 200)
        r = self.client.post("/batches/1/tl84/add",
                             data={"tl84_text": "B<D\nD<A"},
                             follow_redirects=True)
        self.assertEqual(r.status_code, 200)

        # 6) 封盒后只用盒内布样重新核验 → 待补样
        r = self.client.post("/batches/1/boxes/1/recheck",
                             follow_redirects=True)
        self.assertEqual(r.status_code, 200)
        page = r.get_data(as_text=True)
        self.assertIn("已标记为待补样", page)
        self.assertIn("待补样", page)
        self.assertIn("原装盒记录（盒内布样清单与封盒时两条链快照）照旧保留",
                      page)
        # 封盒快照仍渲染旧链（含被删的 TL#2 笔号）
        self.assertIn("TL84#2", page)

        with self._conn() as conn:
            box = conn.execute(
                "SELECT status, tl84_chain_json FROM evidence_box "
                "WHERE id=1").fetchone()
            self.assertEqual(box["status"], "supplement")
            # 原装快照未被重核验改写
            self.assertEqual(box["tl84_chain_json"], frozen_tl)
            n_samples = conn.execute(
                "SELECT COUNT(*) AS n FROM evidence_box_sample WHERE box_id=1"
            ).fetchone()["n"]
            self.assertEqual(n_samples, 3)
            n_checks = conn.execute(
                "SELECT COUNT(*) AS n FROM evidence_check WHERE box_id=1"
            ).fetchone()["n"]
            self.assertEqual(n_checks, 2)  # 封盒核对 + 失败重核验

        # 7) 无法证实反转的封盒请求被拒（同向结论批次）
        r = self.client.post("/batches/new", data={
            "name": "同向",
            "codes": "X,Y,Z",
            "comparisons": "X<Z\nZ<Y",
        }, follow_redirects=True)
        self.assertEqual(r.status_code, 200)
        with self._conn() as conn:
            x_id = conn.execute(
                "SELECT id FROM sample WHERE batch_id=2 AND code='X'").fetchone()["id"]
            y_id = conn.execute(
                "SELECT id FROM sample WHERE batch_id=2 AND code='Y'").fetchone()["id"]
        r = self.client.post("/batches/2/tl84/add",
                             data={"tl84_text": "X<Z\nZ<Y"},
                             follow_redirects=True)
        self.assertEqual(r.status_code, 200)
        r = self.client.post("/batches/2/boxes/seal",
                             data={"da": str(x_id), "db": str(y_id), "sealed_by": ""},
                             follow_redirects=True)
        self.assertEqual(r.status_code, 200)
        page = r.get_data(as_text=True)
        self.assertIn("两灯现有结论同向", page)
        with self._conn() as conn:
            self.assertIsNone(conn.execute(
                "SELECT id FROM evidence_box WHERE batch_id=2").fetchone())

        # 8) 环提示经页面可见（TL84 环：补 Y<X 后与 X<Z<Y 成环）
        r = self.client.post("/batches/2/tl84/add",
                             data={"tl84_text": "Y<X"},
                             follow_redirects=True)
        r = self.client.get(f"/batches/2?da={x_id}&db={y_id}")
        page = r.get_data(as_text=True)
        self.assertIn("TL84 灯下比对结论成环", page)


if __name__ == "__main__":
    unittest.main()
