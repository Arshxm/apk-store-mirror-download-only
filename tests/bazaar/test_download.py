import json
import os
import unittest
from unittest import mock

import urllib3

from tests.bazaar.helpers_bazaar import MirrorTestCase, blob, dead_url, make_details, make_dlinfo, sha1, split_entry, stem_for

import storage


def pkg_files(cfg, pkg):
    d = cfg.downloads_dir / pkg
    return sorted(str(p.relative_to(d)).replace("\\", "/") for p in d.rglob("*")) if d.exists() else []


class AtomicDownloadTests(MirrorTestCase):
    def test_hash_mismatch_leaves_no_file_no_row_no_part(self):
        data = blob(20, 60_000)
        self.publish("com.h.bad", 1, data)
        bad = make_dlinfo(1, data, self.serve("bad.apk", data))
        bad["singleReply"]["appDownloadInfoReply"]["hashCode"] = "0" * 40
        self.api.dlinfo["com.h.bad"] = bad
        self.engine.seed(["com.h.bad"])
        self.assertEqual(self.drive("com.h.bad"), "failed")
        self.assertEqual(pkg_files(self.cfg, "com.h.bad"), [])  # nothing at all, not even a .part
        self.assertEqual(self.db.list_versions(), [])
        app = self.db.get_app("com.h.bad")
        self.assertEqual(app["status"], "failed")
        self.assertIn("sha1", app["last_error"])
        self.assertEqual(self.engine.failures["download"], 1)

    def test_size_mismatch_is_rejected(self):
        data = blob(21, 60_000)
        self.publish("com.h.size", 1, data)
        wrong = make_dlinfo(1, data, self.serve("size.apk", data))
        wrong["singleReply"]["appDownloadInfoReply"]["packageSize"] = str(len(data) + 1)
        self.api.dlinfo["com.h.size"] = wrong
        self.engine.seed(["com.h.size"])
        self.assertEqual(self.drive("com.h.size"), "failed")
        self.assertEqual(self.db.list_versions(), [])
        self.assertEqual(pkg_files(self.cfg, "com.h.size"), [])

    def test_crash_between_rename_and_commit_leaves_nothing_visible_and_retry_works(self):
        data = blob(22, 80_000)
        self.publish("com.h.crash", 3, data)
        self.engine.seed(["com.h.crash"])
        real_replace = os.replace
        calls = {"n": 0}

        def flaky(src, dst):
            calls["n"] += 1
            if calls["n"] == 2:  # 1st = sidecar, 2nd = the APK itself
                raise OSError("simulated crash during rename")
            return real_replace(src, dst)

        with mock.patch("storage.os.replace", flaky):
            self.assertEqual(self.drive("com.h.crash"), "failed")
        self.assertEqual(self.db.list_versions(), [])  # DB transaction rolled back
        files = pkg_files(self.cfg, "com.h.crash")
        self.assertNotIn(stem_for(3) + ".apk", files)
        self.assertNotIn(stem_for(3) + ".json", files)  # sidecar removed again
        self.assertEqual(files, [stem_for(3) + ".apk.part"])  # verified bytes kept for the retry
        # retry: the complete verified .part is accepted without downloading it again
        before = len(self.cdn.requests)
        self.assertEqual(self.engine.download_package("com.h.crash"), "downloaded")
        self.assertEqual(len(self.cdn.requests), before)  # no new CDN request at all
        self.assertEqual((self.cfg.downloads_dir / "com.h.crash" / (stem_for(3) + ".apk")).read_bytes(), data)
        self.assertEqual(len(self.db.list_versions()), 1)

    def test_db_failure_during_commit_rolls_back_the_renames(self):
        data = blob(23, 50_000)
        self.publish("com.h.db", 4, data)
        self.engine.seed(["com.h.db"])
        with mock.patch.object(self.db, "update_app", side_effect=[None, RuntimeError("db boom")]):
            # first update_app = status 'downloading'; second = inside the commit transaction
            with self.assertRaises(RuntimeError):
                self.drive("com.h.db")
        self.assertEqual(self.db.list_versions(), [])
        self.assertNotIn(stem_for(4) + ".apk", pkg_files(self.cfg, "com.h.db"))

    def test_resume_after_dropped_connection(self):
        data = blob(24, 300_000)
        self.publish("com.h.resume", 1, data)
        self.cdn.cut_once["/m1/com.h.resume_1.apk"] = 100_000
        self.engine.seed(["com.h.resume"])
        self.assertEqual(self.drive("com.h.resume"), "downloaded")
        self.assertEqual((self.cfg.downloads_dir / "com.h.resume" / (stem_for(1) + ".apk")).read_bytes(), data)
        if int(urllib3.__version__.split(".")[0]) >= 2:  # urllib3 1.x silently accepts short bodies
            ranges = [r for path, r in self.cdn.requests if path == "/m1/com.h.resume_1.apk" and r]
            self.assertTrue(ranges and ranges[0].startswith("bytes=") and not ranges[0].startswith("bytes=0-"), ranges)

    def test_falls_back_to_second_mirror_when_first_refuses_connections(self):
        data = blob(25, 70_000)
        self.api.details["com.h.fb"] = make_details("com.h.fb", 1, len(data))
        self.api.dlinfo["com.h.fb"] = make_dlinfo(1, data, [dead_url(), self.serve("fb.apk", data)[1]])
        self.engine.seed(["com.h.fb"])
        self.assertEqual(self.drive("com.h.fb"), "downloaded")
        v = self.db.get_version("com.h.fb", 1)
        self.assertEqual(v["sha1"], sha1(data))
        self.assertEqual(v["mirror"], f"127.0.0.1:{self.cdn.port}")

    def test_all_mirrors_down_fails_and_schedules_retry(self):
        data = blob(26, 10_000)
        self.api.details["com.h.down"] = make_details("com.h.down", 1, len(data))
        self.api.dlinfo["com.h.down"] = make_dlinfo(1, data, [dead_url("/a.apk"), dead_url("/b.apk")])
        self.engine.seed(["com.h.down"])
        self.assertEqual(self.drive("com.h.down"), "failed")
        self.assertEqual(self.db.list_versions(), [])
        self.assertIn("all mirrors failed", self.db.get_app("com.h.down")["last_error"])

    def test_stale_links_are_re_resolved_once(self):
        data = blob(27, 40_000)
        self.api.details["com.h.stale"] = make_details("com.h.stale", 1, len(data))
        stale = [self.cdn.url("/old/1.apk"), self.cdn.url("/old/2.apk")]
        self.cdn.forbid.update({"/old/1.apk", "/old/2.apk"})
        fresh = self.serve("stale.apk", data)
        self.api.dlinfo["com.h.stale"] = lambda n: make_dlinfo(1, data, stale if n == 1 else fresh)
        self.engine.seed(["com.h.stale"])
        self.assertEqual(self.drive("com.h.stale"), "downloaded")
        self.assertEqual(self.api.calls["dlinfo:com.h.stale"], 2)

    def test_permanently_stale_links_fail_after_one_reresolve(self):
        data = blob(28, 10_000)
        self.api.details["com.h.stale2"] = make_details("com.h.stale2", 1, len(data))
        urls = [self.cdn.url("/x/1.apk"), self.cdn.url("/x/2.apk")]
        self.cdn.forbid.update({"/x/1.apk", "/x/2.apk"})
        self.api.dlinfo["com.h.stale2"] = make_dlinfo(1, data, urls)
        self.engine.seed(["com.h.stale2"])
        self.assertEqual(self.drive("com.h.stale2"), "failed")
        self.assertEqual(self.api.calls["dlinfo:com.h.stale2"], 2)
        self.assertIn("link_expired", self.db.get_app("com.h.stale2")["last_error"])

    def test_name_collision_gets_the_version_code_suffix_and_the_old_file_is_untouched(self):
        data = blob(29, 20_000)
        self.publish("com.h.keep", 6, data)
        d = self.cfg.downloads_dir / "com.h.keep"
        d.mkdir(parents=True)
        (d / (stem_for(6) + ".apk")).write_bytes(b"precious older bytes")  # same app name + versionName already on disk
        self.engine.seed(["com.h.keep"])
        self.assertEqual(self.drive("com.h.keep"), "downloaded")
        self.assertEqual((d / (stem_for(6) + ".apk")).read_bytes(), b"precious older bytes")
        self.assertEqual((d / (stem_for(6) + "_6.apk")).read_bytes(), data)
        self.assertEqual(self.db.get_version("com.h.keep", 6)["path"], f"com.h.keep/{stem_for(6)}_6.apk")

    def test_same_version_name_for_a_new_version_code_never_overwrites(self):
        a, b = blob(31, 20_000), blob(32, 22_000)
        self.publish("com.h.same", 10, a, version_name="2.0")
        self.drive("com.h.same")
        self.publish("com.h.same", 11, b, version_name="2.0")  # the developer forgot to bump versionName
        self.drive("com.h.same")
        d = self.cfg.downloads_dir / "com.h.same"
        self.assertEqual((d / "Test_App_2.0.apk").read_bytes(), a)
        self.assertEqual((d / "Test_App_2.0_11.apk").read_bytes(), b)
        self.assertEqual([v["version_code"] for v in self.db.list_versions("com.h.same")], [10, 11])

    def test_both_candidate_names_taken_refuses_and_flags(self):
        data = blob(33, 20_000)
        self.publish("com.h.full", 6, data)
        d = self.cfg.downloads_dir / "com.h.full"
        d.mkdir(parents=True)
        (d / (stem_for(6) + ".apk")).write_bytes(b"one")
        (d / (stem_for(6) + "_6.apk")).write_bytes(b"two")
        self.engine.seed(["com.h.full"])
        self.assertEqual(self.drive("com.h.full"), "failed")
        self.assertEqual((d / (stem_for(6) + ".apk")).read_bytes(), b"one")
        self.assertEqual((d / (stem_for(6) + "_6.apk")).read_bytes(), b"two")
        self.assertEqual(self.db.list_versions(), [])

    def test_dlinfo_app_name_is_preferred_and_persian_names_survive(self):
        data = blob(34, 20_000)
        self.publish("com.h.fa", 3, data, name="\u0637\u0644\u0627\u0646\u0648 | \u062e\u0631\u06cc\u062f\u060c \u0641\u0631\u0648\u0634")
        self.drive("com.h.fa")
        names = [p.name for p in (self.cfg.downloads_dir / "com.h.fa").iterdir()]
        self.assertIn("\u0637\u0644\u0627\u0646\u0648_\u062e\u0631\u06cc\u062f\u060c_\u0641\u0631\u0648\u0634_1.3.apk", names)
        self.publish("com.h.en", 3, data, name="\u0646\u0645\u0648\u0646\u0647", app_name="ExampleApp")
        self.drive("com.h.en")
        self.assertIn("ExampleApp_1.3.apk", [p.name for p in (self.cfg.downloads_dir / "com.h.en").iterdir()])

    def test_shutdown_during_download_leaves_the_app_queued_not_failed(self):
        data = blob(35, 300_000)
        self.publish("com.h.stop", 1, data)
        self.engine.seed(["com.h.stop"])
        self.assertEqual(self.engine.check_package("com.h.stop"), "queued")
        self.engine.stop.set()
        self.assertEqual(self.engine.download_package("com.h.stop"), "interrupted")
        app = self.db.get_app("com.h.stop")
        self.assertEqual((app["status"], app["attempts"]), ("queued", 0))
        self.assertEqual(self.db.list_versions(), [])
        self.assertEqual(self.engine.failures.total(), 0)


class DiskSpaceTests(MirrorTestCase):
    def test_low_disk_defers_instead_of_failing(self):
        eng = self.make_engine(min_free_space_gb=5)
        data = blob(30, 10_000)
        self.publish("com.d.app", 1, data)
        eng.seed(["com.d.app"])
        self.assertEqual(eng.check_package("com.d.app"), "queued")

        class Usage:
            free = 1 << 30  # 1 GiB free, 5 GiB reserve required

        with mock.patch("downloader.shutil.disk_usage", return_value=Usage):
            self.assertEqual(eng.download_package("com.d.app"), "deferred")
        app = self.db.get_app("com.d.app")
        self.assertEqual(app["status"], "queued")  # not 'failed', not 'downloading'
        self.assertIn("low_disk", app["last_error"])
        self.assertEqual(self.api.calls["dlinfo"], 0)
        self.assertEqual(eng.stats["deferred_low_disk"], 1)
        self.assertIsNone(self.db.pick_download(__import__("db").utcnow()))  # not retried immediately


class MultiPartTests(MirrorTestCase):
    def test_splits_are_stored_in_a_version_folder_with_manifest(self):
        base, split = blob(40, 90_000), blob(41, 30_000)
        total = len(base) + len(split)
        self.api.details["com.m.game"] = make_details("com.m.game", 245, total)  # details.size = base + splits (Phase 0)
        self.api.dlinfo["com.m.game"] = make_dlinfo(
            245, base, self.serve("base.apk", base), splits=[split_entry(self.cdn, "config.arm64_v8a.apk", split)])
        self.cdn.files["/m1/config.arm64_v8a.apk"] = split
        self.cdn.files["/m2/config.arm64_v8a.apk"] = split
        self.engine.seed(["com.m.game"])
        self.assertEqual(self.drive("com.m.game"), "downloaded")

        files = pkg_files(self.cfg, "com.m.game")
        folder = stem_for(245)
        self.assertEqual(files[0], folder)
        self.assertIn(f"{folder}/base.apk", files)
        self.assertIn(f"{folder}/manifest.json", files)
        split_files = [f for f in files if "split_00" in f]
        self.assertEqual(len(split_files), 1)
        self.assertFalse([f for f in files if f.endswith(".part") or f.endswith(".partdir")])
        self.assertEqual((self.cfg.downloads_dir / "com.m.game" / folder / "base.apk").read_bytes(), base)
        man = json.loads((self.cfg.downloads_dir / "com.m.game" / folder / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual([p["role"] for p in man["parts"]], ["base", "split"])
        self.assertEqual(man["parts"][1]["sha1"], sha1(split))
        self.assertEqual(man["parts"][1]["source_path"], "config.arm64_v8a.apk")
        v = self.db.get_version("com.m.game", 245)
        self.assertEqual(v["size"], total)
        self.assertEqual(v["path"], f"com.m.game/{folder}/")
        self.assertEqual((man["package"], man["versionCode"], man["file"]), ("com.m.game", 245, folder + "/"))
        self.assertEqual(v["sha1"], sha1(base))
        # the cdnPrefix root (a 404 in Phase 0) was never requested
        self.assertNotIn(("/", None), self.cdn.requests)
        # re-check: details.size equals the stored total, so no anomaly and no download-info call
        calls = self.api.calls["dlinfo"]
        self.assertEqual(self.engine.check_package("com.m.game"), "downloaded")
        self.assertEqual(self.api.calls["dlinfo"], calls)
        self.assertEqual(self.db.list_anomalies(), [])

    def test_one_bad_split_fails_the_whole_version_and_publishes_nothing(self):
        base, split = blob(42, 40_000), blob(43, 20_000)
        self.api.details["com.m.bad"] = make_details("com.m.bad", 1, len(base) + len(split))
        entry = split_entry(self.cdn, "s.apk", split)
        entry["sha1hash"] = "f" * 40
        self.cdn.files["/m1/s.apk"] = split
        self.cdn.files["/m2/s.apk"] = split
        self.api.dlinfo["com.m.bad"] = make_dlinfo(1, base, self.serve("b.apk", base), splits=[entry])
        self.engine.seed(["com.m.bad"])
        self.assertEqual(self.drive("com.m.bad"), "failed")
        self.assertEqual(self.db.list_versions(), [])
        self.assertFalse((self.cfg.downloads_dir / "com.m.bad" / stem_for(1)).exists())

    def test_unsupported_additional_files_are_reported_not_skipped(self):
        data = blob(44, 20_000)
        self.api.details["com.m.obb"] = make_details("com.m.obb", 1, len(data))
        dl = make_dlinfo(1, data, self.serve("o.apk", data))
        rep = dl["singleReply"]["appDownloadInfoReply"]
        rep["hasAdditionalFiles"] = True
        rep["additionalFiles"] = [{"fileType": 1, "mystery": "shape"}]
        self.api.dlinfo["com.m.obb"] = dl
        self.engine.seed(["com.m.obb"])
        self.assertEqual(self.drive("com.m.obb"), "failed")
        self.assertIn("unsupported_shape", self.db.get_app("com.m.obb")["last_error"])
        self.assertEqual(self.db.list_versions(), [])
        self.assertTrue((self.cfg.downloads_dir / "com.m.obb" / "1.dlinfo.unsupported.json").is_file())
        self.assertNotIn(stem_for(1) + ".apk", pkg_files(self.cfg, "com.m.obb"))


if __name__ == "__main__":
    unittest.main()
