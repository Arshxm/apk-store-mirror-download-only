import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

from db import Database, utcnow


class TestDatabase(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.db_path = Path(self.td.name) / "test.db"
        self.db = Database(self.db_path)

    def tearDown(self):
        self.db.close()
        self.td.cleanup()

    def test_add_discovered_and_counts(self):
        added = self.db.add_discovered(["com.app.a", "com.app.b"], source_pkg="test", now=utcnow())
        self.assertEqual(added, 2)

        # Duplicate should not re-add
        dup = self.db.add_discovered(["com.app.a"], source_pkg="test", now=utcnow())
        self.assertEqual(dup, 0)

        counts = self.db.status_counts()
        self.assertEqual(counts["discovered"], 2)

    def test_version_insert_and_totals(self):
        self.db.add_discovered(["com.app.a"], source_pkg="test", now=utcnow())
        self.db.insert_version({
            "package": "com.app.a",
            "version_code": 100,
            "size": 5000,
            "md5": "abc123md5",
            "sha256": "def456sha256",
            "path": "com.app.a/App_1.0.apk",
            "mirror": "cdn.example.invalid",
        })

        v = self.db.get_version("com.app.a", 100)
        self.assertIsNotNone(v)
        self.assertEqual(v["md5"], "abc123md5")
        self.assertEqual(v["size"], 5000)

        vers, pkgs, nbytes = self.db.version_totals()
        self.assertEqual(vers, 1)
        self.assertEqual(pkgs, 1)
        self.assertEqual(nbytes, 5000)

    def test_anomalies(self):
        self.assertFalse(self.db.anomaly_exists("com.app.a", 100, "size_changed", "diff"))
        self.db.add_anomaly("com.app.a", 100, "size_changed", "diff", utcnow())
        self.assertTrue(self.db.anomaly_exists("com.app.a", 100, "size_changed", "diff"))
        self.assertEqual(len(self.db.list_anomalies()), 1)

    def test_reset_downloading(self):
        pkg = "com.reset.app"
        self.db.add_discovered([pkg], source_pkg="test", now=utcnow())
        self.db.update_app(pkg, status="downloading")
        self.assertEqual(self.db.get_app(pkg)["status"], "downloading")
        reset_count = self.db.reset_downloading()
        self.assertEqual(reset_count, 1)
        self.assertEqual(self.db.get_app(pkg)["status"], "queued")

    def test_legacy_schema_migration_is_idempotent(self):
        # 1. Legacy DB missing market_id on apps and md5 on versions
        b_path = Path(self.td.name) / "legacy_a.db"
        con = sqlite3.connect(str(b_path))
        con.executescript("""
            CREATE TABLE apps(package TEXT PRIMARY KEY, status TEXT NOT NULL, first_seen TEXT NOT NULL,
                source_pkg TEXT, last_checked TEXT, next_check TEXT, attempts INTEGER NOT NULL DEFAULT 0,
                last_error TEXT, unchanged_checks INTEGER NOT NULL DEFAULT 0, bazaar_id INTEGER, meta_json TEXT);
            CREATE TABLE versions(package TEXT NOT NULL, version_code INTEGER NOT NULL, size INTEGER,
                sha256 TEXT, sha1 TEXT, signature TEXT, mirror TEXT, path TEXT, downloaded_at TEXT,
                PRIMARY KEY(package, version_code));
            INSERT INTO apps(package, status, first_seen, bazaar_id) VALUES('com.old.a', 'downloaded', '2026-01-01T00:00:00Z', 123);
            INSERT INTO versions(package, version_code, size, sha256, sha1, path) VALUES('com.old.a', 1, 500, 's256', 's1', 'com.old.a/a.apk');
        """)
        con.commit()
        con.close()

        for _ in range(2):
            db = Database(b_path)
            try:
                cols_a = {r[1] for r in db.conn.execute("PRAGMA table_info(apps)").fetchall()}
                cols_v = {r[1] for r in db.conn.execute("PRAGMA table_info(versions)").fetchall()}
                self.assertIn("market_id", cols_a)
                self.assertIn("md5", cols_v)
                v = db.get_version("com.old.a", 1)
                self.assertEqual((v["sha1"], v["sha256"], v["size"], v["path"]), ("s1", "s256", 500, "com.old.a/a.apk"))
            finally:
                db.close()

        # 2. Legacy DB missing bazaar_id on apps
        m_path = Path(self.td.name) / "legacy_b.db"
        con = sqlite3.connect(str(m_path))
        con.executescript("""
            CREATE TABLE apps(package TEXT PRIMARY KEY, status TEXT NOT NULL, first_seen TEXT NOT NULL,
                source_pkg TEXT, last_checked TEXT, next_check TEXT, attempts INTEGER NOT NULL DEFAULT 0,
                last_error TEXT, unchanged_checks INTEGER NOT NULL DEFAULT 0, market_id TEXT, meta_json TEXT);
            INSERT INTO apps(package, status, first_seen, market_id) VALUES('com.old.b', 'downloaded', '2026-01-01T00:00:00Z', 'cat1');
        """)
        con.commit()
        con.close()
        for _ in range(2):
            db = Database(m_path)
            try:
                cols_a = {r[1] for r in db.conn.execute("PRAGMA table_info(apps)").fetchall()}
                self.assertIn("bazaar_id", cols_a)
                self.assertEqual(db.get_app("com.old.b")["market_id"], "cat1")
            finally:
                db.close()


if __name__ == "__main__":
    unittest.main()
