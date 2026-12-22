import json
import unittest
from datetime import timedelta

from tests.bazaar.helpers_bazaar import FakeApi, MirrorTestCase, blob, load_fixture, make_details, make_dlinfo, sha1, stem_for

from stores import bazaar_api as bz
from db import iso, utcnow
from engine import RateLimiter, classify


class VersionRuleTests(MirrorTestCase):
    def test_known_version_is_never_requested_again_but_new_version_is(self):
        v100 = blob(1, 50_000)
        self.publish("com.a.app", 100, v100)

        self.assertEqual(self.drive("com.a.app"), "downloaded")
        self.assertEqual(self.api.calls["dlinfo"], 1)
        files = sorted(p.name for p in (self.cfg.downloads_dir / "com.a.app").iterdir())
        self.assertEqual(files, [stem_for(100) + ".apk", stem_for(100) + ".json"])  # named after the app, not the code
        self.assertEqual((self.cfg.downloads_dir / "com.a.app" / (stem_for(100) + ".apk")).read_bytes(), v100)
        side = json.loads((self.cfg.downloads_dir / "com.a.app" / (stem_for(100) + ".json")).read_text(encoding="utf-8"))
        self.assertEqual(side["file"], stem_for(100) + ".apk")
        self.assertEqual((side["package"], side["versionCode"], side["versionName"]), ("com.a.app", 100, "1.100"))
        for key in ("versionCode", "size", "sha256", "sha1", "signatures", "permissions", "category", "author",
                    "mirror", "profile", "downloaded_at", "details_checked_at"):
            self.assertIn(key, side)
        self.assertEqual(side["category"], "tools")
        self.assertEqual(side["author"], "77")
        self.assertEqual(side["profile"]["sdk"], 33)

        # same versionCode again, several times: details only, no download-info, no new file
        for _ in range(3):
            self.assertEqual(self.engine.check_package("com.a.app"), "downloaded")
        self.assertEqual(self.api.calls["dlinfo"], 1)
        self.assertEqual(self.engine.stats["skipped_known_version"], 3)
        self.assertEqual(len(self.db.list_versions("com.a.app")), 1)
        self.assertEqual(self.db.get_app("com.a.app")["unchanged_checks"], 3)

        # new versionCode: downloaded into the same folder, the old one is untouched
        v101 = blob(2, 60_000)
        self.publish("com.a.app", 101, v101)
        self.assertEqual(self.drive("com.a.app"), "downloaded")
        d = self.cfg.downloads_dir / "com.a.app"
        self.assertEqual(sorted(p.name for p in d.iterdir()),
                         sorted([stem_for(100) + ".apk", stem_for(100) + ".json", stem_for(101) + ".apk", stem_for(101) + ".json"]))
        self.assertEqual((d / (stem_for(100) + ".apk")).read_bytes(), v100)
        self.assertEqual((d / (stem_for(101) + ".apk")).read_bytes(), v101)
        self.assertEqual(self.db.get_app("com.a.app")["unchanged_checks"], 0)
        self.assertEqual([v["version_code"] for v in self.db.list_versions("com.a.app")], [100, 101])
        self.assertEqual(self.engine.stats["new_versions"], 1)

    def test_db_row_is_complete(self):
        data = blob(3, 40_000)
        self.publish("com.b.app", 5, data)
        self.drive("com.b.app")
        v = self.db.get_version("com.b.app", 5)
        self.assertEqual((v["size"], v["sha1"]), (len(data), sha1(data)))
        self.assertEqual(len(v["sha256"]), 64)
        self.assertEqual(v["signature"], "sigA")
        self.assertEqual(v["path"], "com.b.app/" + stem_for(5) + ".apk")
        self.assertTrue(v["mirror"].startswith("127.0.0.1"))

    def test_known_version_with_changed_signature_is_flagged_not_skipped_silently(self):
        data = blob(4, 30_000)
        self.publish("com.c.app", 9, data)
        self.drive("com.c.app")
        # same versionCode, different signing cert and different bytes
        other = blob(5, 30_000)
        self.api.details["com.c.app"] = make_details("com.c.app", 9, len(other), signatures=("sigB",))
        self.api.dlinfo["com.c.app"] = make_dlinfo(9, other, self.serve("other.apk", other))
        before = self.api.calls["dlinfo"]

        self.assertEqual(self.engine.check_package("com.c.app"), "downloaded")
        self.assertEqual(self.api.calls["dlinfo"], before + 1)  # one extra call to compare the hash
        anomalies = self.db.list_anomalies()
        self.assertEqual(len(anomalies), 1)
        self.assertIn("signature_changed", anomalies[0]["kind"])
        self.assertIn("hash_changed", anomalies[0]["kind"])
        self.assertTrue(self.db.get_app("com.c.app")["last_error"].startswith("anomaly"))
        # the stored file was NOT overwritten and no second version appeared
        self.assertEqual((self.cfg.downloads_dir / "com.c.app" / (stem_for(9) + ".apk")).read_bytes(), data)
        self.assertEqual(len(self.db.list_versions("com.c.app")), 1)
        # flagging is not repeated for the same observation
        self.engine.check_package("com.c.app")
        self.assertEqual(len(self.db.list_anomalies()), 1)


class FrontierTests(MirrorTestCase):
    def test_cycles_do_not_loop_and_each_package_is_checked_once(self):
        for pkg, nbrs in {"com.x.a": ["com.x.b"], "com.x.b": ["com.x.a", "com.x.c"], "com.x.c": ["com.x.a", "com.x.b", "com.x.c"]}.items():
            self.publish(pkg, 1, blob(hash(pkg) % 1000, 20_000), neighbors=nbrs)
        self.engine.seed(["com.x.a"])
        self.engine.run(once=True)
        for pkg in ("com.x.a", "com.x.b", "com.x.c"):
            self.assertEqual(self.api.calls[f"details:{pkg}"], 1, pkg)
            self.assertEqual(self.db.get_app(pkg)["status"], "downloaded")
        self.assertEqual(sum(self.db.status_counts().values()), 3)
        self.assertEqual(self.db.get_app("com.x.b")["source_pkg"], "com.x.a")

    def test_seeding_twice_does_not_reset_known_apps(self):
        self.publish("com.y.a", 1, blob(7, 10_000))
        self.engine.seed(["com.y.a"])
        self.drive("com.y.a")
        self.assertEqual(self.engine.seed(["com.y.a"]), 0)
        self.assertEqual(self.db.get_app("com.y.a")["status"], "downloaded")

    def test_invalid_package_names_are_never_stored(self):
        self.assertEqual(self.engine.seed(["../evil", "good.pkg", "a b", "x/y"]), 1)

    def test_details_fixture_end_to_end(self):
        self.api.details["com.example.app"] = load_fixture("details2.json")
        self.engine.seed(["com.example.app"])
        self.assertEqual(self.engine.check_package("com.example.app"), "queued")
        self.assertEqual(sum(self.db.status_counts().values()), 5)  # seed + 4 distinct neighbours
        self.assertEqual(self.db.status_counts()["discovered"], 4)
        app = self.db.get_app("com.example.app")
        self.assertEqual(app["bazaar_id"], 10001)
        self.assertEqual(json.loads(app["meta_json"])["version_code"], 100)


class AvailabilityTests(MirrorTestCase):
    def test_paid_incompatible_unknown_and_forbidden_are_unavailable(self):
        self.api.details["com.p.paid"] = make_details("com.p.paid", 5, 1000, price=10000)
        self.api.details["com.p.inc"] = make_details("com.p.inc", 5, 0, incompatible=True)
        self.api.details["com.p.gone"] = ("http", 404)
        data = blob(8, 10_000)
        self.api.details["com.p.forb"] = make_details("com.p.forb", 5, len(data))
        self.api.dlinfo["com.p.forb"] = ("http", 403)
        for p in ("com.p.paid", "com.p.inc", "com.p.gone", "com.p.forb"):
            self.engine.seed([p])
            self.drive(p)
        reasons = {p: (self.db.get_app(p)["status"], self.db.get_app(p)["last_error"]) for p in
                   ("com.p.paid", "com.p.inc", "com.p.gone", "com.p.forb")}
        self.assertEqual(reasons["com.p.paid"], ("unavailable", "paid"))
        self.assertEqual(reasons["com.p.inc"], ("unavailable", "incompatible"))
        self.assertEqual(reasons["com.p.gone"], ("unavailable", "not_found"))
        self.assertEqual(reasons["com.p.forb"], ("unavailable", "download_forbidden"))
        self.assertEqual(self.api.calls["dlinfo:com.p.paid"], 0)  # never asked to download a paid app
        self.assertEqual(self.api.calls["dlinfo:com.p.inc"], 0)
        self.assertEqual(self.db.list_versions(), [])

    def test_neighbours_of_unavailable_apps_are_still_discovered(self):
        self.api.details["com.p.paid"] = make_details("com.p.paid", 5, 1000, price=10000, neighbors=["com.n.one"])
        self.engine.seed(["com.p.paid"])
        self.engine.check_package("com.p.paid")
        self.assertIsNotNone(self.db.get_app("com.n.one"))

    def test_unavailable_apps_are_rechecked_later_not_immediately(self):
        self.api.details["com.p.paid"] = make_details("com.p.paid", 5, 1000, price=10000)
        self.engine.seed(["com.p.paid"])
        self.engine.check_package("com.p.paid")
        self.assertIsNone(self.db.pick_recheck(utcnow()))
        self.assertEqual(self.db.pick_recheck(utcnow() + timedelta(days=9)), "com.p.paid")

    def test_download_enabled_false_only_checks(self):
        eng = self.make_engine(download_enabled=False)
        self.publish("com.q.app", 1, blob(9, 10_000))
        eng.seed(["com.q.app"])
        self.assertEqual(eng.check_package("com.q.app"), "checked")
        self.assertEqual(eng.step(), "idle" if eng.db.pick_recheck(utcnow()) is None else "check")
        self.assertEqual(self.api.calls["dlinfo"], 0)


class FailureTests(MirrorTestCase):
    def test_server_errors_back_off_and_schedule_a_retry(self):
        self.api.details["com.f.app"] = ("http", 503)
        self.engine.seed(["com.f.app"])
        self.assertEqual(self.engine.check_package("com.f.app"), "failed")
        app = self.db.get_app("com.f.app")
        self.assertEqual((app["status"], app["attempts"]), ("failed", 1))
        self.assertGreater(app["next_check"], iso(utcnow()))
        self.assertGreater(self.engine.limiter.penalty, 0)
        self.assertEqual(self.engine.failures["details_transient"], 1)
        # backoff grows with consecutive failures
        self.api.details["com.f.app"] = ("http", 429, {"retry-after": "42"})
        self.engine.check_package("com.f.app")
        self.assertEqual(self.engine.limiter.penalty, 42)
        self.assertEqual(self.db.get_app("com.f.app")["attempts"], 2)

    def test_network_error_on_a_downloaded_app_keeps_its_status(self):
        self.publish("com.f.keep", 1, blob(10, 10_000))
        self.drive("com.f.keep")
        self.api.details["com.f.keep"] = ("net",)
        self.engine.check_package("com.f.keep")
        self.assertEqual(self.db.get_app("com.f.keep")["status"], "downloaded")
        self.assertIn("details_transient", self.db.get_app("com.f.keep")["last_error"])

    def test_failed_app_recovers_on_the_next_check(self):
        data = blob(11, 10_000)
        self.publish("com.f.rec", 1, data)
        good = self.api.details["com.f.rec"]
        self.api.details["com.f.rec"] = ("http", 500)
        self.engine.seed(["com.f.rec"])
        self.engine.check_package("com.f.rec")
        self.api.details["com.f.rec"] = good
        self.assertEqual(self.drive("com.f.rec"), "downloaded")
        self.assertEqual(self.db.get_app("com.f.rec")["attempts"], 0)


class SchedulingTests(MirrorTestCase):
    def test_unchanged_apps_get_longer_intervals(self):
        eng = self.engine
        d = [eng._recheck_delay(n) for n in (0, 1, 2, 3)]
        self.assertTrue(d[0] < d[1] < d[2] < d[3])
        self.assertLessEqual(eng._recheck_delay(50), timedelta(days=30 * 1.1))

    def test_recheck_picks_oldest_last_checked_first(self):
        now = utcnow()
        for pkg, age in (("com.s.old", 10), ("com.s.new", 1)):
            self.db.add_discovered([pkg], None, now)
            self.db.update_app(pkg, status="downloaded", last_checked=iso(now - timedelta(days=age)), next_check=iso(now - timedelta(hours=1)))
        self.assertEqual(self.db.pick_recheck(now), "com.s.old")

    def test_rate_limiter_gap_and_penalty(self):
        t = [0.0]
        slept = []
        lim = RateLimiter(2.0, 0.0, 100, lambda s: (slept.append(s), t.__setitem__(0, t[0] + s)), clock=lambda: t[0])
        lim.wait()
        lim.wait()
        self.assertAlmostEqual(slept[-1], 0.5)
        lim.penalize()
        self.assertEqual(lim.penalty, 5.0)
        lim.penalize()
        self.assertEqual(lim.penalty, 10.0)
        lim.success()
        self.assertEqual(lim.penalty, 0.0)

    def test_classify(self):
        mk = lambda status, err="": bz.ApiResponse("x", status, {} if status == 200 else None, err, 0.0)
        self.assertEqual(classify(mk(None, "network:X")), "transient")
        self.assertEqual(classify(mk(429, "http_429")), "transient")
        self.assertEqual(classify(mk(502, "http_502")), "transient")
        self.assertEqual(classify(mk(404, "http_404")), "not_found")
        self.assertEqual(classify(mk(403, "http_403")), "forbidden")
        self.assertEqual(classify(mk(200, "")), "ok")
        self.assertEqual(classify(mk(200, "no_reply")), "bad_reply")

    def test_status_report_and_activity(self):
        eng = self.engine
        eng.set_activity("testing activity")
        self.assertEqual(eng._current_step_desc, "testing activity")
        report = eng.status_report()
        self.assertIn("Current Activity: testing activity", report)
        self.assertIn("APK MIRROR STATUS", report)
        eng.write_status_file()
        status_file = eng.cfg.log_dir / "status.txt"
        self.assertTrue(status_file.exists())
        self.assertIn("Current Activity: testing activity", status_file.read_text(encoding="utf-8"))

    def test_watchdog_thread(self):
        from engine import Watchdog
        import threading, time
        stop_evt = threading.Event()
        watchdog = Watchdog(self.engine, stop_evt=stop_evt, check_interval_s=0.05, stall_warn_s=0.1)
        self.engine.set_activity("long operation")
        self.engine._current_step_start = time.monotonic() - 1.0
        watchdog.start()
        time.sleep(0.15)
        stop_evt.set()
        watchdog.join(timeout=1.0)
        self.assertFalse(watchdog.is_alive())


class EngineExtraTests(MirrorTestCase):
    def test_max_downloads_stops_after_exactly_that_many_downloads(self):
        pkgs = [f"com.m.d{i}" for i in range(6)]
        for p in pkgs:
            self.publish(p, 1, blob(hash(p) % 999, 5000))
        self.engine.seed(pkgs)
        self.engine.run(max_downloads=2)
        self.assertEqual(self.engine.stats["downloads"], 2)
        self.assertEqual(len(self.db.list_versions()), 2)

    def test_max_steps_counts_every_operation_not_only_downloads(self):
        pkgs = [f"com.m.s{i}" for i in range(6)]
        for p in pkgs:
            self.publish(p, 1, blob(hash(p) % 999, 5000))
        self.engine.seed(pkgs)
        self.engine.run(max_steps=4)  # check, download, check, download
        self.assertEqual(self.engine.stats["downloads"], 2)

    def test_connection_errors_are_retried_immediately_on_a_fresh_connection(self):
        data = blob(5, 5000)
        self.publish("com.n.app", 1, data)
        good = self.api.details["com.n.app"]
        self.api.details["com.n.app"] = lambda n: ("net",) if n == 1 else good
        resets = []
        self.api.reset = lambda: resets.append(1)
        self.engine.seed(["com.n.app"])
        self.assertEqual(self.engine.check_package("com.n.app"), "queued")
        self.assertEqual((self.api.calls["details:com.n.app"], len(resets)), (2, 1))
        self.assertEqual(sum(self.engine.failures.values()), 0)

    def test_persistent_connection_errors_are_recorded_after_the_retries(self):
        self.api.details["com.n.bad"] = ("net",)
        self.engine.seed(["com.n.bad"])
        self.assertEqual(self.engine.check_package("com.n.bad"), "failed")
        self.assertEqual(self.api.calls["details:com.n.bad"], 3)  # 1 try + 2 immediate retries
        self.assertEqual(self.db.get_app("com.n.bad")["attempts"], 1)


if __name__ == "__main__":
    unittest.main()
