import json
import shutil
import unittest
from pathlib import Path
from unittest import mock

import yaml

from tests.bazaar.helpers_bazaar import MirrorTestCase, blob, make_details, make_dlinfo, split_entry, stem_for

import mirror
import storage
from db import utcnow


class ConsolidateTests(MirrorTestCase):
    def two_apps(self):
        a, b = blob(70, 30_000), blob(71, 35_000)
        self.publish("com.c.one", 1, a, name="Alpha")
        self.publish("com.c.two", 2, b, name="Beta")
        for p in ("com.c.one", "com.c.two"):
            self.engine.seed([p])
            self.drive(p)
        return a, b

    def run_consolidate(self, **kw):
        msgs = []
        return storage.consolidate(self.db, self.cfg, log=msgs.append, **kw), msgs

    def test_apks_move_to_the_flat_folder_and_the_database_follows(self):
        a, b = self.two_apps()
        st, _ = self.run_consolidate()
        self.assertEqual((st["moved"], st["failed"], st["missing"]), (2, 0, 0))
        allf = self.cfg.all_dir
        self.assertEqual(sorted(p.name for p in allf.iterdir()), ["Alpha_1.1.apk", "Beta_1.2.apk"])
        self.assertEqual((allf / "Alpha_1.1.apk").read_bytes(), a)
        self.assertEqual((allf / "Beta_1.2.apk").read_bytes(), b)
        # APKs are gone from the package folders; the sidecar metadata stays
        self.assertEqual([p.name for p in (self.cfg.downloads_dir / "com.c.one").iterdir()], ["Alpha_1.1.json"])
        self.assertEqual(self.db.get_version("com.c.one", 1)["path"], "all/Alpha_1.1.apk")
        side = json.loads((self.cfg.downloads_dir / "com.c.one" / "Alpha_1.1.json").read_text(encoding="utf-8"))
        self.assertEqual(side["sha1"], self.db.get_version("com.c.one", 1)["sha1"])

    def test_dry_run_changes_nothing(self):
        self.two_apps()
        st, msgs = self.run_consolidate(dry_run=True)
        self.assertEqual(st["moved"], 2)  # "would move"
        self.assertFalse(self.cfg.all_dir.exists())
        self.assertEqual(self.db.get_version("com.c.one", 1)["path"], "com.c.one/Alpha_1.1.apk")
        self.assertTrue(any("dry run" in m for m in msgs))

    def test_rerun_is_idempotent(self):
        self.two_apps()
        self.run_consolidate()
        st, _ = self.run_consolidate()
        self.assertEqual((st["moved"], st["already_in_flat"]), (0, 2))

    def test_two_apps_with_the_same_name_and_version_do_not_clobber_each_other(self):
        a, b = blob(72, 20_000), blob(73, 21_000)
        self.publish("com.c.x", 1, a, name="Calculator")
        self.publish("com.c.y", 1, b, name="Calculator")
        for p in ("com.c.x", "com.c.y"):
            self.engine.seed([p])
            self.drive(p)
        st, _ = self.run_consolidate()
        self.assertEqual((st["moved"], st["renamed_for_collision"]), (2, 1))
        names = sorted(p.name for p in self.cfg.all_dir.iterdir())
        self.assertEqual(len(names), 2)
        self.assertIn("Calculator_1.1.apk", names)
        self.assertTrue(any(n.endswith("__com.c.y.apk") or n.endswith("__com.c.x.apk") for n in names))
        contents = {p.read_bytes() for p in self.cfg.all_dir.iterdir()}
        self.assertEqual(contents, {a, b})

    def test_skip_rule_still_works_after_consolidation_and_new_versions_land_in_the_package_folder(self):
        self.two_apps()
        self.run_consolidate()
        calls = self.api.calls["dlinfo"]
        self.assertEqual(self.engine.check_package("com.c.one"), "downloaded")
        self.assertEqual(self.api.calls["dlinfo"], calls)  # known versionCode: no download-info, no re-download
        self.assertEqual(self.db.list_anomalies(), [])
        # a new version is downloaded into the package folder, the old APK stays in the flat folder
        new = blob(74, 31_000)
        self.publish("com.c.one", 5, new, name="Alpha")
        self.assertEqual(self.drive("com.c.one"), "downloaded")
        self.assertTrue((self.cfg.downloads_dir / "com.c.one" / "Alpha_1.5.apk").is_file())
        st, _ = self.run_consolidate()
        self.assertEqual((st["moved"], st["already_in_flat"]), (1, 2))
        self.assertEqual(sorted(p.name for p in self.cfg.all_dir.iterdir()), ["Alpha_1.1.apk", "Alpha_1.5.apk", "Beta_1.2.apk"])

    def test_multipart_versions_move_as_a_folder(self):
        base, split = blob(75, 40_000), blob(76, 15_000)
        self.api.details["com.c.game"] = make_details("com.c.game", 9, len(base) + len(split), name="Big Game")
        self.cdn.files["/m1/s.apk"] = self.cdn.files["/m2/s.apk"] = split
        self.api.dlinfo["com.c.game"] = make_dlinfo(9, base, self.serve("g.apk", base), splits=[split_entry(self.cdn, "s.apk", split)])
        self.engine.seed(["com.c.game"])
        self.drive("com.c.game")
        st, _ = self.run_consolidate()
        self.assertEqual(st["moved"], 1)
        moved = self.cfg.all_dir / "Big_Game_1.9"
        self.assertTrue((moved / "base.apk").is_file() and (moved / "manifest.json").is_file())
        self.assertEqual(self.db.get_version("com.c.game", 9)["path"], "all/Big_Game_1.9/")
        self.assertFalse((self.cfg.downloads_dir / "com.c.game").exists())  # emptied package folder is removed
        self.assertEqual(sum(storage.reconcile(self.db, self.cfg, utcnow()).values()), 0)  # and the state is healthy

    def test_failed_move_rolls_the_database_back(self):
        self.two_apps()
        with mock.patch("storage.shutil.move", side_effect=OSError("disk says no")):
            st, msgs = self.run_consolidate()
        self.assertEqual((st["moved"], st["failed"]), (0, 2))
        self.assertEqual(self.db.get_version("com.c.one", 1)["path"], "com.c.one/Alpha_1.1.apk")
        self.assertTrue((self.cfg.downloads_dir / "com.c.one" / "Alpha_1.1.apk").is_file())

    def test_missing_files_are_reported_not_hidden(self):
        self.two_apps()
        (self.cfg.downloads_dir / "com.c.one" / "Alpha_1.1.apk").unlink()
        st, msgs = self.run_consolidate()
        self.assertEqual((st["moved"], st["missing"]), (1, 1))
        self.assertTrue(any("missing on disk" in m for m in msgs))

    def test_crash_after_the_move_but_before_the_db_update_is_repaired_by_reconcile_without_redownloading(self):
        a, _ = self.two_apps()
        src = self.cfg.downloads_dir / "com.c.one" / "Alpha_1.1.apk"
        self.cfg.all_dir.mkdir()
        shutil.move(str(src), str(self.cfg.all_dir / "Alpha_1.1.apk"))  # moved on disk, DB still says com.c.one/...
        st = storage.reconcile(self.db, self.cfg, utcnow())
        self.assertEqual((st["relocated"], st["rows_dropped"]), (1, 0))
        self.assertEqual(self.db.get_version("com.c.one", 1)["path"], "all/Alpha_1.1.apk")
        self.assertEqual(self.db.get_app("com.c.one")["status"], "downloaded")  # not re-queued
        self.assertEqual(self.db.list_anomalies(), [])

    def test_collision_renamed_file_is_also_found_after_such_a_crash(self):
        a, b = blob(77, 20_000), blob(78, 21_000)
        self.publish("com.c.x", 1, a, name="Calculator")
        self.publish("com.c.y", 1, b, name="Calculator")
        for p in ("com.c.x", "com.c.y"):
            self.engine.seed([p])
            self.drive(p)
        (self.cfg.all_dir).mkdir()
        (self.cfg.all_dir / "Calculator_1.1.apk").write_bytes(b"someone else's file")  # forces the __package name
        src = self.cfg.downloads_dir / "com.c.y" / "Calculator_1.1.apk"
        shutil.move(str(src), str(self.cfg.all_dir / "Calculator_1.1__com.c.y.apk"))
        st = storage.reconcile(self.db, self.cfg, utcnow())
        self.assertEqual((st["relocated"], st["rows_dropped"]), (1, 0))
        self.assertEqual(self.db.get_version("com.c.y", 1)["path"], "all/Calculator_1.1__com.c.y.apk")


class CliTests(unittest.TestCase):
    def test_consolidate_command_does_not_reconcile_and_runs_end_to_end(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            (tmp / "config.yaml").write_text(yaml.safe_dump({"min_free_space_gb": 0}), encoding="utf-8")
            with mock.patch("storage.reconcile", side_effect=AssertionError("consolidate must not reconcile")):
                self.assertEqual(mirror.main(["--config", str(tmp / "config.yaml"), "consolidate", "--dry-run"]), 0)
            self.assertEqual(mirror.main(["--config", str(tmp / "config.yaml"), "stats"]), 0)
            import logging
            lg = logging.getLogger("mirror")
            for h in list(lg.handlers):  # the temp log folder is about to disappear: detach, do not just close
                lg.removeHandler(h)
                h.close()


class HeartbeatTests(MirrorTestCase):
    def test_run_writes_a_heartbeat_file(self):
        self.engine.run(once=True)
        beat = self.cfg.log_dir / "heartbeat.txt"
        self.assertTrue(beat.is_file())
        self.assertIn("downloads=", beat.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
