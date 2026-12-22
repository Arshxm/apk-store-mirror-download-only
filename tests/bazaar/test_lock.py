import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

from db import Database
from mirror import SingleInstanceLock, main


class TestSingleInstanceLock(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.base = Path(self.td.name)
        self.lock_path = self.base / "mirror.lock"

    def tearDown(self):
        import logging
        root = logging.getLogger("mirror")
        for h in list(root.handlers):
            try:
                h.close()
            except Exception:
                pass
        root.handlers.clear()
        self.td.cleanup()

    def test_single_instance_lock_mutual_exclusion(self):
        lock1 = SingleInstanceLock(self.lock_path)
        self.assertTrue(lock1.acquire())

        lock2 = SingleInstanceLock(self.lock_path)
        self.assertFalse(lock2.acquire())

        with self.assertRaises(RuntimeError):
            with lock2:
                pass

        lock1.release()
        self.assertTrue(lock2.acquire())
        lock2.release()

    def test_commands_while_lock_is_held(self):
        db_path = self.base / "test.db"
        db = Database(db_path)
        db.close()

        cfg_path = self.base / "config.yaml"
        cfg_path.write_text(
            "paths:\n"
            "  db: test.db\n"
            "  downloads: downloads\n"
            "  logs: logs\n",
            encoding="utf-8",
        )

        logs_dir = self.base / "logs"
        logs_dir.mkdir(parents=True, exist_ok=True)
        active_lock_file = logs_dir / "mirror.lock"

        running_lock = SingleInstanceLock(active_lock_file)
        self.assertTrue(running_lock.acquire())

        try:
            self.assertEqual(main(["--config", str(cfg_path), "stats"]), 0)
            self.assertEqual(main(["--config", str(cfg_path), "add", "com.test.concurrent"]), 0)
            self.assertEqual(main(["--config", str(cfg_path), "consolidate", "--dry-run"]), 0)
            self.assertEqual(main(["--config", str(cfg_path), "reconcile"]), 1)
            self.assertEqual(main(["--config", str(cfg_path), "run", "--once"]), 1)
        finally:
            running_lock.release()


if __name__ == "__main__":
    unittest.main()
