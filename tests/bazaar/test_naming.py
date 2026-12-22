import unittest
from pathlib import Path

from tests.bazaar import helpers_bazaar as helpers  # noqa: F401  (puts the project root on sys.path)

import naming
from config import from_dict


class SanitizeTests(unittest.TestCase):
    def test_forbidden_characters_whitespace_and_dots(self):
        self.assertEqual(naming.sanitize('My: App? <v2> | "best"/x\\y*'), "My_App_v2_best_x_y")
        self.assertEqual(naming.sanitize("  Spaced   out  name  "), "Spaced_out_name")
        self.assertEqual(naming.sanitize("name..."), "name")
        self.assertEqual(naming.sanitize(".hidden"), "hidden")
        self.assertEqual(naming.sanitize(None), "")
        self.assertEqual(naming.sanitize("???"), "")

    def test_reserved_windows_device_names(self):
        self.assertEqual(naming.sanitize("CON"), "_CON")
        self.assertEqual(naming.sanitize("nul.txt"), "_nul.txt")
        self.assertEqual(naming.sanitize("Console"), "Console")

    def test_length_cap(self):
        s = naming.sanitize("a" * 200, max_len=40)
        self.assertEqual(len(s), 40)

    def test_persian_is_kept_including_zwnj_but_bidi_marks_are_not(self):
        fa = "\u067e\u0633\u200c\u0627\u0646\u062f\u0627\u0632"  # contains a zero-width non-joiner
        self.assertEqual(naming.sanitize(fa), fa)
        self.assertEqual(naming.sanitize("\u200fExampleApp\u200e"), "ExampleApp")
        self.assertEqual(naming.sanitize(fa, ascii_only=True), "")


class RenderTests(unittest.TestCase):
    kw = dict(version_code=100, package="com.example.app")

    def test_default_pattern(self):
        s = naming.render_stem("{app_name}_{version_name}", app_name="ExampleApp", version_name="1.00", **self.kw)
        self.assertEqual(s, "ExampleApp_1.00")

    def test_bare_name_pattern(self):
        self.assertEqual(naming.render_stem("{app_name}", app_name="ExampleApp", version_name="1.00", **self.kw), "ExampleApp")

    def test_missing_pieces_fall_back_instead_of_producing_empty_or_ugly_names(self):
        self.assertEqual(naming.render_stem("{app_name}_{version_name}", app_name="ExampleApp", version_name="", **self.kw),
                         "ExampleApp_100")
        self.assertEqual(naming.render_stem("{app_name}_{version_name}", app_name="", version_name="1.00", **self.kw),
                         "com.example.app_1.00")
        self.assertEqual(naming.render_stem("{app_name}_{version_name}", app_name="???", version_name="", **self.kw),
                         "com.example.app_100")

    def test_other_placeholders(self):
        s = naming.render_stem("{package}-{version_code}", app_name="x", version_name="y", **self.kw)
        self.assertEqual(s, "com.example.app-100")

    def test_total_length_is_capped(self):
        s = naming.render_stem("{app_name}_{version_name}_{package}", app_name="n" * 60, version_name="v" * 30,
                               version_code=1, package="p." + "q" * 100)
        self.assertLessEqual(len(s), naming.MAX_STEM)

    def test_pattern_validation(self):
        naming.validate_pattern("{app_name}_{version_name}")
        for bad in ("{nope}", "{app_name", "{0}"):
            with self.assertRaises(naming.NamingError):
                naming.validate_pattern(bad)


class ConfigNamingTests(unittest.TestCase):
    def test_bad_pattern_and_folder_are_rejected(self):
        with self.assertRaises(Exception):
            from_dict({"naming": {"pattern": "{nope}"}}, Path("."))
        for folder in ("", "a.b", "x/y", "_orphans"):
            with self.assertRaises(ValueError):
                from_dict({"paths": {"all_folder": folder}}, Path("."))

    def test_defaults(self):
        cfg = from_dict({}, Path("/base"))
        self.assertEqual(cfg.name_pattern, "{app_name}_{version_name}")
        self.assertEqual(cfg.all_dir, Path("/base") / "downloads" / "all")


if __name__ == "__main__":
    unittest.main()
