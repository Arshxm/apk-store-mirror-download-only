"""Test helpers. No network: a local HTTP server stands in for the CDN, FakeApi for the REST gateway."""
from __future__ import annotations

import hashlib
import json
import random
import re
import sys
import tempfile
import threading
import unittest
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

from stores import bazaar_api as bz  # noqa: E402
from config import from_dict  # noqa: E402
from db import Database  # noqa: E402
from engine import Engine  # noqa: E402

FIXTURES = Path(__file__).resolve().parent / "fixtures"


def load_fixture(name: str) -> dict:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def blob(seed: int, size: int) -> bytes:
    return random.Random(seed).randbytes(size)


def sha1(data: bytes) -> str:
    return hashlib.sha1(data).hexdigest()


# --------------------------------------------------------------------------- local CDN


class Cdn:
    """Serves self.files[path] with Range support. Fault injection: cut_once, forbid, request log."""

    def __init__(self) -> None:
        self.files: dict[str, bytes] = {}
        self.cut_once: dict[str, int] = {}  # path -> bytes to send before dropping the connection (once)
        self.forbid: set[str] = set()
        self.requests: list[tuple[str, str | None]] = []
        cdn = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a: Any) -> None:  # silence
                pass

            def do_GET(self) -> None:
                path = self.path.split("?")[0]
                cdn.requests.append((path, self.headers.get("Range")))
                if path in cdn.forbid:
                    return self._plain(403)
                data = cdn.files.get(path)
                if data is None:
                    return self._plain(404)
                start, end, code = 0, len(data) - 1, 200
                rng = self.headers.get("Range")
                if rng:
                    m = re.match(r"bytes=(\d+)-(\d*)", rng)
                    start = int(m.group(1))
                    end = int(m.group(2)) if m.group(2) else len(data) - 1
                    if start >= len(data):
                        return self._plain(416)
                    code = 206
                body = data[start:end + 1]
                self.send_response(code)
                self.send_header("Content-Length", str(len(body)))
                if code == 206:
                    self.send_header("Content-Range", f"bytes {start}-{end}/{len(data)}")
                self.end_headers()
                n = cdn.cut_once.pop(path, None)
                if n is not None:
                    self.wfile.write(body[:n])
                    self.wfile.flush()
                    self.close_connection = True
                    return
                self.wfile.write(body)

            def _plain(self, code: int) -> None:
                self.send_response(code)
                self.send_header("Content-Length", "0")
                self.end_headers()

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    @property
    def base(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def url(self, path: str) -> str:
        return self.base + path + "?token=REDACTED&expire=1999999999"

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


def dead_url(path: str = "/dead.apk") -> str:
    """A URL on a port nothing listens on (connection refused)."""
    import socket
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return f"http://127.0.0.1:{port}{path}"


# --------------------------------------------------------------------------- fake gateway


def fa(text: str) -> str:
    """ASCII digits -> Persian digits, the way the gateway sends versionName and friends."""
    return text.translate(str.maketrans("0123456789", "\u06f0\u06f1\u06f2\u06f3\u06f4\u06f5\u06f6\u06f7\u06f8\u06f9"))


def make_details(pkg: str, vc: int, size: int, neighbors: list[str] = (), price: int = 0,
                 incompatible: bool = False, signatures: tuple[str, ...] = ("sigA",), bazaar_id: int = 1,
                 name: str = "Test App", version_name: str | None = None) -> dict:
    apps = [{"info": {"packageName": n}} for n in neighbors]
    version_name = fa(version_name if version_name is not None else f"1.{vc}")
    return {"properties": None, "singleReply": {"appDetailsV2Reply": {
        "package": {"id": bazaar_id, "name": pkg, "size": str(size), "versionCode": 0 if incompatible else vc,
                    "versionName": version_name, "lastUpdated": "\u06f3\u06f0 \u0634\u0647\u0631\u06cc\u0648\u0631 \u06f1\u06f4\u06f0\u06f5",
                    "incompatibilityInfo": {"isIncompatible": incompatible, "incompatibilityMessage": ""},
                    "permissions": ["android.permission.INTERNET"], "signatures": list(signatures)},
        "meta": {"name": name, "payment": {"price": price}, "category": {"slug": "category/?cat=tools"},
                 "author": {"slug": "developer_apps/?slug=77"}, "installCount": {"range": "\u06f1\u060c\u06f0\u06f0\u06f0"}},
        "extraContentPageBodyInfo": {"pageBody": {"rows": [{"simpleAppList": {"apps": apps}}]}},
    }}}


def make_dlinfo(vc: int, data: bytes, urls: list[str], splits: list[dict] | None = None, **extra: Any) -> dict:
    """extra keys land in appDownloadInfoReply (e.g. appName="Example App")."""
    rep = {"versionCode": vc, "packageSize": str(len(data)), "hashCode": sha1(data), "fullPathUrls": urls,
           "hasSplits": bool(splits), "splits": splits or [], "hasAdditionalFiles": False, "additionalFiles": []}
    rep.update(extra)
    return {"properties": None, "singleReply": {"appDownloadInfoReply": rep}}


def split_entry(cdn: Cdn, name: str, data: bytes) -> dict:
    """Real Phase 0 shape: size, sha1hash, relativePath, token, cdnPrefix, splitDiffs, fullPathUrls."""
    return {"size": str(len(data)), "sha1hash": sha1(data), "relativePath": name, "token": "tok",
            "cdnPrefix": [cdn.base + "/"], "splitDiffs": [],
            "fullPathUrls": [cdn.url(f"/m1/{name}"), cdn.url(f"/m2/{name}")]}


Spec = Any  # dict (200 body) | ("http", code[, headers]) | ("net",) | callable(call_no) -> one of those


class FakeApi:
    def __init__(self) -> None:
        self.details: dict[str, Spec] = {}
        self.dlinfo: dict[str, Spec] = {}
        self.calls: Counter[str] = Counter()

    def _resp(self, request: str, spec: Spec, n: int) -> bz.ApiResponse:
        if callable(spec):
            spec = spec(n)
        if spec is None:
            spec = ("http", 404)
        if isinstance(spec, tuple):
            if spec[0] == "net":
                return bz.ApiResponse(request, None, None, "network:ConnectionError", 0.0)
            headers = spec[2] if len(spec) > 2 else {}
            return bz.ApiResponse(request, spec[1], None, f"http_{spec[1]}", 0.0, headers)
        return bz.ApiResponse(request, 200, spec, "", 0.0, {})

    def fetch_details(self, pkg: str, profile: bz.Profile) -> bz.ApiResponse:
        self.calls["details"] += 1
        self.calls[f"details:{pkg}"] += 1
        return self._resp(bz.DETAILS_REQUEST, self.details.get(pkg), self.calls[f"details:{pkg}"])

    def fetch_download_info(self, pkg: str, profile: bz.Profile) -> bz.ApiResponse:
        self.calls["dlinfo"] += 1
        self.calls[f"dlinfo:{pkg}"] += 1
        return self._resp(bz.DOWNLOAD_INFO_REQUEST, self.dlinfo.get(pkg), self.calls[f"dlinfo:{pkg}"])


# --------------------------------------------------------------------------- base test case


class MirrorTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.cdn = Cdn()
        self.api = FakeApi()
        self.engine = self.make_engine()
        self.db = self.engine.db
        self.cfg = self.engine.cfg

    def tearDown(self) -> None:
        import gc
        self.cdn.close()
        if hasattr(self, "db") and self.db:
            try:
                self.db.close()
            except Exception:
                pass
        gc.collect()
        try:
            self._tmp.cleanup()
        except Exception:
            pass

    def make_engine(self, **overrides: Any) -> Engine:
        raw: dict[str, Any] = {
            "rate": {"requests_per_second": 20, "jitter": 0},
            "download": {"retries_per_mirror": 2, "backoff_base_seconds": 0, "chunk_kb": 16},
            "min_free_space_gb": 0,
        }
        raw.update(overrides)
        cfg = from_dict(raw, self.tmp)
        db = Database(str(cfg.db_path))
        return Engine(cfg, db, self.api, sleep=lambda s: None, rng=random.Random(1))

    def serve(self, name: str, data: bytes) -> list[str]:
        """Publish `data` on two mirror paths; returns the two URLs the API would hand out."""
        self.cdn.files[f"/m1/{name}"] = data
        self.cdn.files[f"/m2/{name}"] = data
        return [self.cdn.url(f"/m1/{name}"), self.cdn.url(f"/m2/{name}")]

    def publish(self, pkg: str, vc: int, data: bytes, **kw: Any) -> None:
        """Make `pkg` free and downloadable at versionCode `vc` with APK bytes `data`."""
        neighbors = kw.pop("neighbors", [])
        sigs = kw.pop("signatures", ("sigA",))
        name = kw.pop("name", "Test App")
        version_name = kw.pop("version_name", None)
        app_name = kw.pop("app_name", None)  # dlinfo.appName; None = absent, so the details name is used
        self.api.details[pkg] = make_details(pkg, vc, len(data), neighbors=neighbors, signatures=sigs, name=name,
                                             version_name=version_name)
        extra = {"appName": app_name} if app_name else {}
        self.api.dlinfo[pkg] = make_dlinfo(vc, data, self.serve(f"{pkg}_{vc}.apk", data), **extra)

    def drive(self, pkg: str) -> str:
        """check -> (queued) -> download, the way the loop does it."""
        status = self.engine.check_package(pkg)
        if status == "queued":
            return self.engine.download_package(pkg)
        return status


def stem_for(vc: int, name: str = "Test_App") -> str:
    """Default naming for the fake apps: <app name>_<versionName>, where versionName is 1.<versionCode>."""
    return f"{name}_1.{vc}"
