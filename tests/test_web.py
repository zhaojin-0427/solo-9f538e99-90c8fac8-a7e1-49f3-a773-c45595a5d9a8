"""Flask 视图层冒烟测试（安装了 Flask 才运行）。

    python3 -m unittest discover -s tests -v
"""
import os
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
class WebTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "web.db"
        os.environ["DYEHOUSE_DB"] = str(self.db_path)
        # 若 app.db 已被其它测试模块提前导入，DB_PATH 常量不会再读环境变量，
        # 这里显式把默认库指到本用例的临时文件，保证发现顺序无关。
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

    def test_full_flow_over_http(self):
        # 首页
        r = self.client.get("/")
        self.assertEqual(r.status_code, 200)

        # 建档（含一个三环）
        r = self.client.post("/batches/new", data={
            "name": "藏青",
            "codes": "S1,S2,S3",
            "comparisons": "S1<S2\nS2<S3\nS3<S1",
        }, follow_redirects=True)
        self.assertEqual(r.status_code, 200)
        self.assertIn("重比清单", r.get_data(as_text=True))

        import sqlite3
        conn = sqlite3.connect(os.environ["DYEHOUSE_DB"])
        cid = conn.execute(
            "SELECT id FROM comparison WHERE state='listed'").fetchone()[0]
        conn.close()

        # 领单
        r = self.client.post(f"/batches/1/claim/{cid}",
                             data={"worker": "阿英"}, follow_redirects=True)
        self.assertEqual(r.status_code, 200)
        self.assertIn("在办", r.get_data(as_text=True))

        # 回填锁定
        r = self.client.post(f"/batches/1/backfill/{cid}",
                             data={"result": "light", "note": ""},
                             follow_redirects=True)
        self.assertEqual(r.status_code, 200)
        self.assertIn("从浅到深", r.get_data(as_text=True))

        # 解锁
        r = self.client.post(f"/batches/1/unlock/{cid}",
                             follow_redirects=True)
        self.assertEqual(r.status_code, 200)


if __name__ == "__main__":
    unittest.main()
