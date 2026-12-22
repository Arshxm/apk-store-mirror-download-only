import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

import storage
from config import from_dict
from db import Database, utcnow
from downloader import PartResult


class TestStorage(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.base = Path(self.td.name)
        self.cfg = from_dict({"min_free_space_gb": 0.1}, self.base)
        self.dl = self.cfg.downloads_dir
        self.db_path = self.cfg.db_path
        self.db = Database(self.db_path)

    def tearDown(self):
        self.db.close()
        self.td.cleanup()

    def test_commit_single_and_sidecar(self):
        pkg = "com.example.app"
        self.db.add_discovered([pkg], source_pkg="test", now=utcnow())

        pkg_dir = storage.package_dir(self.cfg, pkg)
        pkg_dir.mkdir(parents=True, exist_ok=True)
        part_path = pkg_dir / "Example_App_2.0.apk.part"
        part_path.write_bytes(b"dummy apk content")

        res = PartResult(
            name="base.apk",
            role="base",
            size=17,
            md5="md5dummy",
            sha256="sha256dummy",
            sha1="sha1dummy",
            mirror_host="host1",
            mirror_index=0,
            path=part_path,
        )
        sidecar = {"package": pkg, "versionCode": 100, "appName": "Example App"}
        app_fields = {"status": "downloaded"}

        final = storage.commit_single(
            self.db, self.cfg, pkg, 100, "Example_App_2.0", res, sidecar, app_fields, utcnow()
        )

        self.assertTrue(final.is_file())
        side_path = final.with_suffix(".json")
        self.assertTrue(side_path.is_file())
        self.assertFalse(part_path.exists())

        v = self.db.get_version(pkg, 100)
        self.assertIsNotNone(v)
        self.assertEqual(v["md5"], "md5dummy")

    def test_commit_multi_stores_md5_and_existing_row_without_md5_loads(self):
        pkg = "com.example.multi"
        self.db.add_discovered([pkg], source_pkg="test", now=utcnow())

        pkg_dir = storage.package_dir(self.cfg, pkg)
        staging = pkg_dir / "App_2.0.partdir"
        staging.mkdir(parents=True, exist_ok=True)
        base_part = staging / "base.apk.part"
        split_part = staging / "split_00.apk.part"
        base_bytes = b"base apk content"
        split_bytes = b"split apk content"
        base_part.write_bytes(base_bytes)
        split_part.write_bytes(split_bytes)

        results = [
            PartResult(
                name="base.apk",
                role="base",
                size=len(base_bytes),
                md5="basemd5",
                sha256="basesha256",
                sha1="basesha1",
                mirror_host="host1",
                mirror_index=0,
                path=base_part,
            ),
            PartResult(
                name="split_00.apk",
                role="split",
                size=len(split_bytes),
                md5="splitmd5",
                sha256="splitsha256",
                sha1="splitsha1",
                mirror_host="host1",
                mirror_index=0,
                path=split_part,
            ),
        ]
        manifest = {
            "package": pkg,
            "versionCode": 200,
            "appName": "App",
            "parts": [
                {"name": "base.apk", "role": "base", "size": len(base_bytes)},
                {"name": "split_00.apk", "role": "split", "size": len(split_bytes)},
            ],
        }
        final = storage.commit_multi(
            self.db, self.cfg, pkg, 200, "App_2.0", staging, results, manifest, {"status": "downloaded"}, utcnow()
        )
        self.assertTrue(final.is_dir())
        v = self.db.get_version(pkg, 200)
        self.assertIsNotNone(v)
        self.assertEqual(v["md5"], "basemd5")

        # Existing pre-fix multi-part row without md5 still loads and is not backfilled
        old_pkg = "com.old.multi"
        self.db.add_discovered([old_pkg], source_pkg="test", now=utcnow())
        self.db.update_app(old_pkg, status="downloaded")
        old_dir = storage.package_dir(self.cfg, old_pkg) / "Old_1.0"
        old_dir.mkdir(parents=True, exist_ok=True)
        (old_dir / "base.apk").write_bytes(b"oldbase")
        (old_dir / "manifest.json").write_text(
            json.dumps({
                "package": old_pkg,
                "versionCode": 100,
                "file": "Old_1.0/",
                "parts": [{"name": "base.apk", "role": "base", "size": 7}],
            }),
            encoding="utf-8",
        )
        self.db.insert_version({
            "package": old_pkg,
            "version_code": 100,
            "size": 7,
            "sha256": "oldsha256",
            "sha1": "oldsha1",
            "path": f"{old_pkg}/Old_1.0/",
            "downloaded_at": utcnow().isoformat(),
        })
        old_row = self.db.get_version(old_pkg, 100)
        self.assertIsNotNone(old_row)
        self.assertIsNone(old_row["md5"])
        listed = self.db.list_versions_for_app(old_pkg)
        self.assertEqual(len(listed), 1)
        self.assertIsNone(listed[0]["md5"])
        st = storage.reconcile(self.db, self.cfg)
        self.assertEqual(st["rows_dropped"], 0)
        self.assertIsNone(self.db.get_version(old_pkg, 100)["md5"])

    def test_reconcile_removes_orphaned_part_files(self):
        self.dl.mkdir(parents=True, exist_ok=True)
        stray_part = self.dl / "com.app.x" / "stray.apk.part"
        stray_part.parent.mkdir(parents=True, exist_ok=True)
        stray_part.write_bytes(b"incomplete")

        stats = storage.reconcile(self.db, self.cfg)
        self.assertEqual(stats["parts_removed"], 1)
        self.assertFalse(stray_part.exists())

    def test_reconcile_drops_missing_disk_rows_even_if_downloads_dir_did_not_exist(self):
        pkg = "com.missing.app"
        self.db.add_discovered([pkg], source_pkg="test", now=utcnow())
        self.db.update_app(pkg, status="downloaded")
        self.db.insert_version({
            "package": pkg,
            "version_code": 10,
            "size": 1234,
            "path": f"{pkg}/Missing_10.apk",
            "downloaded_at": utcnow().isoformat(),
        })
        if self.dl.exists():
            shutil.rmtree(self.dl)

        stats = storage.reconcile(self.db, self.cfg)
        self.assertEqual(stats["missing_on_disk"], 1)
        self.assertEqual(stats["rows_dropped"], 1)
        self.assertIsNone(self.db.get_version(pkg, 10))
        self.assertEqual(self.db.get_app(pkg)["status"], "queued")

    def test_consolidate_moves_to_all_folder(self):
        pkg = "com.test.app"
        self.db.add_discovered([pkg], source_pkg="test", now=utcnow())
        pkg_dir = storage.package_dir(self.cfg, pkg)
        pkg_dir.mkdir(parents=True, exist_ok=True)

        apk = pkg_dir / "App_1.apk"
        apk.write_bytes(b"apk bytes")
        self.db.insert_version({
            "package": pkg,
            "version_code": 1,
            "size": 9,
            "path": f"{pkg}/App_1.apk",
        })

        moved = storage.consolidate(self.db, self.cfg)
        self.assertEqual(moved["moved"], 1)
        self.assertTrue((self.cfg.all_dir / "App_1.apk").is_file())
        self.assertFalse(apk.exists())

        v = self.db.get_version(pkg, 1)
        self.assertEqual(v["path"], "all/App_1.apk")


if __name__ == "__main__":
    unittest.main()
