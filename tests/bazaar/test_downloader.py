import hashlib
import sys
import tempfile
import unittest
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

import requests
from downloader import ChecksumMismatch, DownloadError, download_part
from tests.bazaar.helpers_bazaar import Cdn, blob


@dataclass
class DownloadPart:
    role: str
    name: str
    servers: list[str]
    uri_path: str
    size: int
    md5: str = ""
    urls: list[str] = field(default_factory=list)

    def full_urls(self) -> list[str]:
        if self.urls:
            return list(self.urls)
        return [s.rstrip("/") + "/" + self.uri_path.lstrip("/") for s in self.servers]


def md5_hex(data: bytes) -> str:
    return hashlib.md5(data).hexdigest()


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class TestDownloader(unittest.TestCase):
    def setUp(self):
        self.cdn = Cdn()
        self.td = tempfile.TemporaryDirectory()
        self.dest = Path(self.td.name) / "test.apk.part"
        self.session = requests.Session()

    def tearDown(self):
        self.cdn.close()
        self.td.cleanup()
        self.session.close()

    def test_single_part_download_and_hash(self):
        data = blob(42, 65536)
        expected_md5 = md5_hex(data)
        self.cdn.files["/file.apk"] = data

        spec = DownloadPart(
            role="base",
            name="base.apk",
            servers=[self.cdn.base],
            uri_path="/file.apk",
            size=len(data),
            md5=expected_md5,
        )

        res = download_part(
            self.session,
            spec,
            self.dest,
            retries=2,
            backoff_base=0.1,
            chunk=16384,
            timeout=(5.0, 5.0),
        )

        self.assertEqual(res.size, len(data))
        self.assertEqual(res.md5, expected_md5)
        self.assertEqual(res.sha256, sha256_hex(data))
        self.assertTrue(self.dest.is_file())
        self.assertEqual(self.dest.stat().st_size, len(data))

    def test_range_resume_on_partial_file(self):
        data = blob(101, 100000)
        expected_md5 = md5_hex(data)
        self.cdn.files["/resumable.apk"] = data

        self.dest.write_bytes(data[:30000])
        self.assertEqual(self.dest.stat().st_size, 30000)

        spec = DownloadPart(
            role="base",
            name="base.apk",
            servers=[self.cdn.base],
            uri_path="/resumable.apk",
            size=len(data),
            md5=expected_md5,
        )

        res = download_part(
            self.session,
            spec,
            self.dest,
            retries=2,
            backoff_base=0.1,
            chunk=16384,
            timeout=(5.0, 5.0),
        )

        self.assertEqual(res.size, len(data))
        self.assertEqual(self.dest.read_bytes(), data)
        ranges = [r for path, r in self.cdn.requests if path == "/resumable.apk" and r is not None]
        self.assertTrue(any("bytes=30000-" in r for r in ranges))

    def test_mirror_fallback(self):
        cdn2 = Cdn()
        try:
            data = blob(7, 20000)
            self.cdn.forbid.add("/app.apk")
            cdn2.files["/app.apk"] = data

            spec = DownloadPart(
                role="base",
                name="base.apk",
                servers=[self.cdn.base, cdn2.base],
                uri_path="/app.apk",
                size=len(data),
                md5=md5_hex(data),
            )

            res = download_part(
                self.session,
                spec,
                self.dest,
                retries=1,
                backoff_base=0.1,
                chunk=8192,
                timeout=(5.0, 5.0),
            )

            self.assertEqual(res.size, len(data))
            self.assertEqual(res.mirror_index, 1)
        finally:
            cdn2.close()

    def test_md5_mismatch_raises_and_cleans_up(self):
        data = blob(99, 10000)
        self.cdn.files["/corrupt.apk"] = data

        spec = DownloadPart(
            role="base",
            name="base.apk",
            servers=[self.cdn.base],
            uri_path="/corrupt.apk",
            size=len(data),
            md5="00000000000000000000000000000000",
        )

        with self.assertRaises(DownloadError):
            download_part(
                self.session,
                spec,
                self.dest,
                retries=1,
                backoff_base=0.1,
                chunk=8192,
                timeout=(5.0, 5.0),
            )

        self.assertFalse(self.dest.exists())

    def test_checksum_mismatch_identical_bytes_across_mirrors_keeps_file(self):
        cdn2 = Cdn()
        try:
            data = blob(123, 10000)
            self.cdn.files["/file.apk"] = data
            cdn2.files["/file.apk"] = data

            wrong_md5 = "bad00000000000000000000000000000"
            spec = DownloadPart(
                role="base",
                name="base.apk",
                servers=[self.cdn.base, cdn2.base],
                uri_path="/file.apk",
                size=len(data),
                md5=wrong_md5,
            )

            with self.assertRaises(ChecksumMismatch) as ctx:
                download_part(
                    self.session,
                    spec,
                    self.dest,
                    retries=3,
                    backoff_base=0.01,
                    chunk=4096,
                    timeout=(5.0, 5.0),
                )

            exc = ctx.exception
            self.assertEqual(exc.announced_md5, wrong_md5)
            self.assertEqual(exc.computed_md5, md5_hex(data))
            self.assertEqual(exc.sha256, sha256_hex(data))
            self.assertTrue(self.dest.is_file())
            self.assertEqual(self.dest.stat().st_size, len(data))

            reqs1 = [p for p, _ in self.cdn.requests if p == "/file.apk"]
            reqs2 = [p for p, _ in cdn2.requests if p == "/file.apk"]
            self.assertEqual(len(reqs1), 1)
            self.assertEqual(len(reqs2), 1)
        finally:
            cdn2.close()

    def test_checksum_mismatch_different_bytes_across_mirrors_retries_and_fails(self):
        cdn2 = Cdn()
        try:
            data1 = blob(11, 10000)
            data2 = blob(22, 10000)
            self.cdn.files["/file.apk"] = data1
            cdn2.files["/file.apk"] = data2

            wrong_md5 = "bad00000000000000000000000000000"
            spec = DownloadPart(
                role="base",
                name="base.apk",
                servers=[self.cdn.base, cdn2.base],
                uri_path="/file.apk",
                size=10000,
                md5=wrong_md5,
            )

            with self.assertRaises(DownloadError) as ctx:
                download_part(
                    self.session,
                    spec,
                    self.dest,
                    retries=2,
                    backoff_base=0.01,
                    chunk=4096,
                    timeout=(5.0, 5.0),
                )

            self.assertNotIsInstance(ctx.exception, ChecksumMismatch)
            self.assertFalse(self.dest.exists())
            reqs2 = [p for p, _ in cdn2.requests if p == "/file.apk"]
            self.assertGreater(len(reqs2), 1)
        finally:
            cdn2.close()


if __name__ == "__main__":
    unittest.main()
