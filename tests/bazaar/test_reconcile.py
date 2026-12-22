import shutil
import unittest

from tests.bazaar.helpers_bazaar import MirrorTestCase, blob, make_details, make_dlinfo, split_entry, stem_for

import storage
from config import from_dict
from db import utcnow


class ReconcileTests(MirrorTestCase):
    def committed(self, pkg="com.r.app", vc=1, size=40_000, seed=50):
        data = blob(seed, size)
        self.publish(pkg, vc, data)
        self.engine.seed([pkg])
        self.assertEqual(self.drive(pkg), "downloaded")
        return data

    def run_reconcile(self):
        msgs = []
        st = storage.reconcile(self.db, self.cfg, utcnow(), log=msgs.append)
        return st, msgs

    def test_stale_part_files_and_dirs_are_removed_and_downloading_requeued(self):
        self.committed()
        d = self.cfg.downloads_dir / "com.r.app"
        (d / "2.apk.part").write_bytes(b"half")
        (d / "3.partdir").mkdir()
        (d / "3.partdir" / "base.apk.part").write_bytes(b"x")
        self.db.add_discovered(["com.r.mid"], None, utcnow())
        self.db.update_app("com.r.mid", status="downloading")
        st, _ = self.run_reconcile()
        self.assertEqual(st["stale_part_removed"], 3)  # two .part files + one .partdir
        self.assertEqual(st["requeued_downloading"], 1)
        self.assertEqual(self.db.get_app("com.r.mid")["status"], "queued")
        self.assertEqual(sorted(p.name for p in d.iterdir()), [stem_for(1) + ".apk", stem_for(1) + ".json"])

    def test_row_whose_file_vanished_is_dropped_and_requeued_with_a_flag(self):
        self.committed()
        (self.cfg.downloads_dir / "com.r.app" / (stem_for(1) + ".apk")).unlink()
        st, msgs = self.run_reconcile()
        self.assertEqual(st["rows_dropped"], 1)
        self.assertIsNone(self.db.get_version("com.r.app", 1))
        self.assertEqual(self.db.get_app("com.r.app")["status"], "queued")
        self.assertEqual([a["kind"] for a in self.db.list_anomalies()], ["reconcile_missing_files"])
        self.assertTrue(any("missing/bad files" in m for m in msgs))

    def test_row_with_wrong_size_file_is_quarantined_not_deleted(self):
        self.committed()
        f = self.cfg.downloads_dir / "com.r.app" / (stem_for(1) + ".apk")
        f.write_bytes(b"truncated")
        st, _ = self.run_reconcile()
        self.assertEqual(st["rows_dropped"], 1)
        names = sorted(p.name for p in (self.cfg.downloads_dir / "_orphans").iterdir())
        self.assertEqual(names, [f"com.r.app__{stem_for(1)}.apk", f"com.r.app__{stem_for(1)}.json"])  # bad file + its now-orphaned sidecar

    def test_committed_files_without_a_row_are_adopted(self):
        data = self.committed()
        old = self.db.get_version("com.r.app", 1)
        self.db.delete_version("com.r.app", 1)  # simulate: renamed on disk, crash before COMMIT
        st, _ = self.run_reconcile()
        self.assertEqual(st["adopted"], 1)
        row = self.db.get_version("com.r.app", 1)
        self.assertEqual((row["sha256"], row["sha1"], row["size"]), (old["sha256"], old["sha1"], len(data)))
        self.assertEqual(self.db.get_app("com.r.app")["status"], "downloaded")

    def test_apk_without_sidecar_is_quarantined(self):
        d = self.cfg.downloads_dir / "com.r.lone"
        d.mkdir(parents=True)
        (d / "9.apk").write_bytes(b"who knows")
        st, _ = self.run_reconcile()
        self.assertEqual(st["orphans_moved"], 1)
        self.assertFalse((d / "9.apk").exists())
        self.assertEqual(self.db.list_versions(), [])

    def test_apk_with_tampered_content_is_not_adopted(self):
        self.committed()
        self.db.delete_version("com.r.app", 1)
        f = self.cfg.downloads_dir / "com.r.app" / (stem_for(1) + ".apk")
        raw = bytearray(f.read_bytes())
        raw[10] ^= 0xFF  # same size, different content
        f.write_bytes(bytes(raw))
        st, _ = self.run_reconcile()
        self.assertEqual(st["adopted"], 0)
        self.assertEqual(st["orphans_moved"], 2)  # the tampered apk and its sidecar
        self.assertIsNone(self.db.get_version("com.r.app", 1))

    def test_multipart_version_survives_reconcile_and_can_be_adopted(self):
        base, split = blob(60, 50_000), blob(61, 20_000)
        self.api.details["com.r.multi"] = make_details("com.r.multi", 8, len(base) + len(split))
        self.cdn.files["/m1/sp.apk"] = self.cdn.files["/m2/sp.apk"] = split
        self.api.dlinfo["com.r.multi"] = make_dlinfo(8, base, self.serve("mb.apk", base), splits=[split_entry(self.cdn, "sp.apk", split)])
        self.engine.seed(["com.r.multi"])
        self.assertEqual(self.drive("com.r.multi"), "downloaded")
        st, _ = self.run_reconcile()
        self.assertEqual((st["rows_dropped"], st["adopted"]), (0, 0))  # healthy: nothing to fix
        self.db.delete_version("com.r.multi", 8)
        st, _ = self.run_reconcile()
        self.assertEqual(st["adopted"], 1)
        self.assertEqual(self.db.get_version("com.r.multi", 8)["size"], len(base) + len(split))
        # a missing split makes the row invalid
        next(p for p in (self.cfg.downloads_dir / "com.r.multi" / stem_for(8)).iterdir() if "split_00" in p.name).unlink()
        st, _ = self.run_reconcile()
        self.assertEqual(st["rows_dropped"], 1)

    def test_healthy_state_is_untouched(self):
        self.committed()
        before = self.db.list_versions()[0]["sha256"]
        st, _ = self.run_reconcile()
        self.assertEqual(sum(st.values()), 0)
        self.assertEqual(self.db.list_versions()[0]["sha256"], before)


class StorageNameTests(unittest.TestCase):
    def test_package_names(self):
        for ok in ("com.example.app", "org.example.ToolsApp", "a1_b.c2"):
            self.assertTrue(storage.valid_package_name(ok), ok)
        for bad in ("", "..", "../x", "a/b", "a\\b", "a b", "a.", ".a", "a..b", "x:y", "con\x00", "a" * 200, "nodots", "all", "_orphans"):
            self.assertFalse(storage.valid_package_name(bad), bad)


class ConfigTests(unittest.TestCase):
    def test_defaults_and_overrides(self):
        from pathlib import Path
        cfg = from_dict({"profile": {"sdk": 25}, "rate": {"requests_per_second": 2}}, Path("/base"))
        self.assertEqual((cfg.sdk, cfg.cpu.split(",")[0], cfg.rps), (25, "arm64-v8a", 2.0))
        self.assertEqual(cfg.downloads_dir, Path("/base") / "downloads")
        self.assertFalse(cfg.store_raw_details)

    def test_unknown_keys_and_bad_values_are_rejected(self):
        from pathlib import Path
        with self.assertRaises(ValueError):
            from_dict({"rate": {"requests_per_sec": 2}}, Path("."))
        with self.assertRaises(ValueError):
            from_dict({"rate": {"requests_per_second": 0}}, Path("."))
        with self.assertRaises(ValueError):
            from_dict({"nonsense": 1}, Path("."))


if __name__ == "__main__":
    unittest.main()
