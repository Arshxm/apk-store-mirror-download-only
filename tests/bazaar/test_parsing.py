import copy
import unittest

from tests.bazaar.helpers_bazaar import load_fixture

from stores import bazaar_api as bz


class SyntheticFixtureTests(unittest.TestCase):
    """details2.json / dlinfo.json are synthetic replies matching the Phase 0 schema."""

    @classmethod
    def setUpClass(cls):
        cls.details = load_fixture("details2.json")
        cls.dlinfo = load_fixture("dlinfo.json")

    def test_details_fields(self):
        i = bz.parse_details(self.details, "com.example.app")
        self.assertTrue(i.reply_present)
        self.assertEqual(i.version_code, 100)
        self.assertEqual(i.size, 1234567)
        self.assertEqual(len(i.signatures), 1)
        self.assertEqual(len(i.permissions), 2)
        self.assertFalse(i.is_incompatible)
        self.assertEqual(i.price_value, 0)
        self.assertFalse(i.is_paid)
        self.assertTrue(i.is_downloadable)
        self.assertEqual(i.category, "tools")          # from "category/?cat=tools"
        self.assertEqual(i.author, "dev1")             # from "developer_apps/?slug=dev1"
        self.assertEqual(i.version_name, "1.00")       # Persian digits normalised
        self.assertEqual(i.bazaar_id, 10001)
        self.assertEqual(bz.install_lower_bound(i.install_range_raw), 100_000)

    def test_neighbours(self):
        i = bz.parse_details(self.details, "com.example.app")
        self.assertEqual(len(i.neighbors), 4)
        self.assertEqual(len(set(i.neighbors)), 4)  # de-duplicated across the three blocks
        self.assertNotIn("com.example.app", i.neighbors)
        self.assertEqual(i.neighbors[0], "com.example.neighbor1")  # first app of the first shelf: order preserved
        again = bz.parse_details(copy.deepcopy(self.details), "com.example.app")
        self.assertEqual(i.neighbors, again.neighbors)

    def test_download_info(self):
        d = bz.parse_download_info(self.dlinfo)
        self.assertEqual(d.version_code, 100)
        self.assertEqual(d.package_size, 1234567)
        self.assertEqual(len(d.hash_code), 40)
        self.assertEqual(len(d.urls), 2)
        self.assertFalse(d.has_splits)
        parts = bz.build_parts(d)
        self.assertEqual([(p.role, p.name, p.size) for p in parts], [("base", "base.apk", 1234567)])

    def test_redaction_drops_tokens_keeps_expiry(self):
        url = self.dlinfo["singleReply"]["appDownloadInfoReply"]["fullPathUrls"][0]
        red = bz.redact_url(url)
        self.assertNotIn("fake_sig_1", red)
        self.assertIn("sig=<redacted>", red)
        self.assertIn("expire=1900000000", red)


class SyntheticShapeTests(unittest.TestCase):
    def test_neighbour_extraction_dedupes_and_matches_block_suffix(self):
        def shelf(*names):
            return {"pageBody": {"rows": [{"simpleAppList": {"apps": [{"info": {"packageName": n}} for n in names]}}]}}
        reply = {"extraContentPageBodyInfo": shelf("a.a", "b.b", "a.a"),
                 "afterInstallTapBelowSomethingNewExtraContentPageBodyInfo": shelf("b.b", "c.c", "me.me"),
                 "unrelated": shelf("zzz.zzz")}
        self.assertEqual(bz.extract_neighbors(reply, exclude="me.me"), ["a.a", "b.b", "c.c"])
        self.assertEqual(bz.extract_neighbors(None), [])
        self.assertEqual(bz.extract_neighbors({"extraContentPageBodyInfo": {"pageBody": {"rows": None}}}), [])

    def test_normalisers(self):
        self.assertEqual(bz.normalise_digits("\u06f1\u06f2\u0663"), "123")
        self.assertEqual(bz.to_int("\u06f1\u06f2\u066c\u06f3\u06f4\u06f5"), 12345)
        self.assertEqual(bz.to_int("18588164"), 18588164)
        self.assertIsNone(bz.to_int("free"))
        self.assertEqual(bz.normalise_slug("category/?cat=entertainment"), "entertainment")
        self.assertEqual(bz.normalise_slug("developer_apps/?slug=dev1"), "dev1")
        self.assertEqual(bz.normalise_slug("editors-choice-apps"), "editors-choice-apps")
        self.assertEqual(bz.normalise_slug(None), "")

    def test_price_shapes(self):
        base = bz.parse_details({"singleReply": {"appDetailsV2Reply": {"package": {"versionCode": 1}, "meta": {"payment": {"price": 10000}}}}})
        self.assertTrue(base.is_paid)
        free = bz.parse_details({"singleReply": {"appDetailsV2Reply": {"package": {"versionCode": 1}, "meta": {"payment": {"price": 0}}}}})
        self.assertFalse(free.is_paid)
        self.assertFalse(bz.parse_details(None).reply_present)

    def test_build_parts_with_splits_uses_per_split_urls_not_cdn_prefix(self):
        reply = {"versionCode": 7, "packageSize": "100", "hashCode": "ab" * 20, "fullPathUrls": ["http://m1/b", "http://m2/b"],
                 "hasSplits": True,
                 "splits": [{"size": "26", "sha1hash": "cd" * 20, "relativePath": "x/config.arm64_v8a.apk", "token": "t",
                             "cdnPrefix": ["http://cdn/"], "splitDiffs": [], "fullPathUrls": ["http://m1/s", "http://m2/s"]}]}
        parts = bz.build_parts(bz.parse_download_info({"singleReply": {"appDownloadInfoReply": reply}}))
        self.assertEqual([p.role for p in parts], ["base", "split"])
        self.assertEqual(parts[1].urls, ["http://m1/s", "http://m2/s"])
        self.assertEqual(parts[1].size, 26)
        self.assertEqual(parts[1].sha1, "cd" * 20)
        self.assertTrue(parts[1].name.endswith("config.arm64_v8a.apk"))

    def test_unreadable_shapes_raise_instead_of_skipping(self):
        def info(**kw):
            rep = {"versionCode": 7, "packageSize": "100", "hashCode": "ab" * 20, "fullPathUrls": ["http://m1/b"]}
            rep.update(kw)
            return bz.parse_download_info({"singleReply": {"appDownloadInfoReply": rep}})
        with self.assertRaises(bz.UnsupportedShape):
            bz.build_parts(info(hasSplits=True, splits=[]))
        with self.assertRaises(bz.UnsupportedShape):
            bz.build_parts(info(hasAdditionalFiles=True, additionalFiles=[{"name": "main.obb"}]))  # never observed in Phase 0
        with self.assertRaises(bz.UnsupportedShape):
            bz.build_parts(info(fullPathUrls=[]))


if __name__ == "__main__":
    unittest.main()
