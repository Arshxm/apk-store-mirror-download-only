"""All Cafe Bazaar specific knowledge lives in this module.

The REST gateway is undocumented and may change, so everything that depends on its
request/reply shapes (request bodies, field names, neighbour extraction, price and slug
normalisation) is kept here. The rest of the project only sees the small dataclasses
returned by the parse_* functions.

Scope: only https://api.cafebazaar.ir/rest-v1/process/<Request>. No page scraping.

The client does NOT retry. Retry, backoff and rate limiting are the caller's job
(Phase 0 wants to see raw behaviour; Phase 2 adds a policy layer on top).
"""
from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from typing import Any, Iterator
from urllib.parse import parse_qsl, urlparse

import requests

DEFAULT_BASE_URL = "https://api.cafebazaar.ir/rest-v1/process/"
CLIENT_VERSION_CODE = 1100301
CLIENT_VERSION = "11.3.1"
DEFAULT_CPU = "arm64-v8a,armeabi-v7a,armeabi"
LANGUAGE = 2

DETAILS_REQUEST = "AppDetailsV2Request"
DOWNLOAD_INFO_REQUEST = "AppDownloadInfoRequest"

# --------------------------------------------------------------------------- normalisation

# Persian (U+06F0..) and Arabic-Indic (U+0660..) digits -> ASCII
_DIGIT_MAP: dict[int, int] = {}
for _base in (0x06F0, 0x0660):
    for _i in range(10):
        _DIGIT_MAP[_base + _i] = ord("0") + _i


def normalise_digits(text: str) -> str:
    return text.translate(_DIGIT_MAP)


def to_int(value: Any) -> int | None:
    """Best-effort int from int / '12345' / '۱۲٬۳۴۵'. None when there are no digits."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    if isinstance(value, str):
        digits = re.sub(r"\D", "", normalise_digits(value))
        return int(digits) if digits else None
    return None


def normalise_slug(value: Any) -> str:
    """'category/?cat=entertainment' -> 'entertainment'; 'developer_apps/?slug=1565' -> '1565'."""
    if value is None:
        return ""
    s = normalise_digits(str(value)).strip()
    m = re.search(r"[?&](?:cat|slug)=([^&#]+)", s)
    if m:
        return m.group(1).strip().lower()
    s = s.split("?")[0].split("#")[0].strip("/")
    return s.split("/")[-1].strip().lower() if s else ""


def _price_to_int(raw: Any) -> int | None:
    """Price shape is unverified (number, string, maybe dict). Return a positive int or None."""
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        return int(raw)
    if isinstance(raw, str):
        return to_int(raw)
    if isinstance(raw, dict):
        for v in raw.values():
            got = _price_to_int(v)
            if got is not None:
                return got
    return None


def install_lower_bound(raw: Any) -> int | None:
    """Rough numeric lower bound of installCount.range, used only for sampling."""
    if raw is None:
        return None
    s = normalise_digits(str(raw)).replace("\u066c", "").replace("\u060c", "").replace(",", "")
    m = re.search(r"(\d+(?:\.\d+)?)", s)
    if not m:
        return None
    n = float(m.group(1))
    if "\u0645\u06cc\u0644\u06cc\u0648\u0646" in s or re.search(r"\d\s*[Mm]\b", s):  # million
        n *= 1_000_000
    elif "\u0647\u0632\u0627\u0631" in s or re.search(r"\d\s*[Kk]\b", s):  # thousand
        n *= 1_000
    return int(n)


def _get(obj: Any, *path: str, default: Any = None) -> Any:
    cur = obj
    for key in path:
        if not isinstance(cur, dict):
            return default
        cur = cur.get(key)
        if cur is None:
            return default
    return cur


# --------------------------------------------------------------------------- request building


@dataclass(frozen=True)
class Profile:
    sdk: int = 33
    cpu: str = DEFAULT_CPU

    def label(self) -> str:
        return f"sdk{self.sdk}/{self.cpu.split(',')[0]}"


def build_properties(profile: Profile) -> dict[str, Any]:
    return {
        "language": LANGUAGE,
        "clientVersionCode": CLIENT_VERSION_CODE,
        "androidClientInfo": {"sdkVersion": profile.sdk, "cpu": profile.cpu},
        "clientVersion": CLIENT_VERSION,
        "isKidsEnabled": False,
    }


def build_details_body(package: str, profile: Profile) -> dict[str, Any]:
    return {
        "properties": build_properties(profile),
        "singleRequest": {"appDetailsV2Request": {"packageName": package}},
    }


def build_download_info_body(package: str, profile: Profile) -> dict[str, Any]:
    return {
        "properties": build_properties(profile),
        "singleRequest": {
            "appDownloadInfoRequest": {
                "downloadStatus": 1,
                "packageName": package,
                "referrers": [],
            }
        },
    }


# --------------------------------------------------------------------------- transport


@dataclass
class ApiResponse:
    request: str
    http_status: int | None
    data: dict | None
    error: str  # "" when usable; else network:<Exc>, http_<n>, bad_json, api_status_<code>, no_reply
    elapsed: float
    headers: dict[str, str] = field(default_factory=dict)
    status_code: Any = None  # properties.statusCode from the body, when present
    body_snippet: str = ""  # first bytes of a non-200 body, for diagnosis
    detail: str = ""  # message of the exception behind a "network:<Name>" error

    @property
    def reply(self) -> dict | None:
        r = _get(self.data, "singleReply")
        return r if isinstance(r, dict) else None

    @property
    def ok(self) -> bool:
        return self.http_status == 200 and not self.error

    @property
    def retry_after(self) -> str | None:
        return self.headers.get("retry-after")


class BazaarClient:
    def __init__(
        self,
        user_agent: str,
        base_url: str = DEFAULT_BASE_URL,
        timeout: tuple[float, float] = (10.0, 30.0),
        session: requests.Session | None = None,
    ) -> None:
        self.base_url = base_url if base_url.endswith("/") else base_url + "/"
        self.timeout = timeout
        self.session = session or requests.Session()
        self.session.headers.update({"User-Agent": user_agent, "Accept": "application/json"})

    def _post(self, request_name: str, body: dict[str, Any]) -> ApiResponse:
        url = self.base_url + request_name
        t0 = time.monotonic()
        try:
            r = self.session.post(url, json=body, timeout=self.timeout)
        except requests.RequestException as exc:
            return ApiResponse(request_name, None, None, f"network:{type(exc).__name__}", time.monotonic() - t0,
                               detail=str(exc)[:300])
        elapsed = time.monotonic() - t0
        headers = {k.lower(): v for k, v in r.headers.items()}
        if r.status_code != 200:
            return ApiResponse(request_name, r.status_code, None, f"http_{r.status_code}", elapsed, headers,
                               body_snippet=r.text[:300])
        try:
            data = r.json()
        except ValueError:
            return ApiResponse(request_name, r.status_code, None, "bad_json", elapsed, headers)
        if not isinstance(data, dict):
            return ApiResponse(request_name, r.status_code, None, "bad_json", elapsed, headers)
        code = _get(data, "properties", "statusCode")
        error = ""
        if not isinstance(data.get("singleReply"), dict):
            error = f"api_status_{code}" if code is not None else "no_reply"
        return ApiResponse(request_name, r.status_code, data, error, elapsed, headers, code)

    def reset(self) -> None:
        """Drop pooled connections (a reused keep-alive connection the server already closed is a classic cause of
        sporadic ConnectionError); the next request opens a fresh one."""
        self.session.close()

    def fetch_details(self, package: str, profile: Profile) -> ApiResponse:
        return self._post(DETAILS_REQUEST, build_details_body(package, profile))

    def fetch_download_info(self, package: str, profile: Profile) -> ApiResponse:
        return self._post(DOWNLOAD_INFO_REQUEST, build_download_info_body(package, profile))


# --------------------------------------------------------------------------- parsing


@dataclass
class DetailsInfo:
    reply_present: bool
    version_code: int = 0
    size: int = 0
    signatures: list[str] = field(default_factory=list)
    permissions: list[Any] = field(default_factory=list)
    is_incompatible: bool = False
    last_updated_raw: str = ""  # Jalali text, deliberately not parsed
    price_raw: Any = None
    price_value: int | None = None
    category: str = ""
    author: str = ""
    install_range_raw: str = ""
    neighbors: list[str] = field(default_factory=list)
    bazaar_id: int | None = None  # package.id (numeric)
    version_name: str = ""
    minimum_sdk: str = ""
    name: str = ""  # meta.name (display name, usually Persian for Iranian apps)

    @property
    def is_paid(self) -> bool:
        return self.price_value is not None and self.price_value > 0

    @property
    def is_downloadable(self) -> bool:
        """Free, compatible, real versionCode. (Same rule the Phase 1 'unavailable' status uses.)"""
        return self.reply_present and self.version_code > 0 and not self.is_incompatible and not self.is_paid


def extract_neighbors(reply: dict | None, exclude: str | None = None) -> list[str]:
    """Ordered, de-duplicated package names from every *ExtraContentPageBodyInfo block.

    Path: <block>.pageBody.rows[].simpleAppList.apps[].info.packageName
    Block names are matched by suffix so a renamed 'afterInstallTapBelow...' block still counts.
    """
    out: list[str] = []
    seen: set[str] = set()
    if not isinstance(reply, dict):
        return out
    for key, block in reply.items():
        if not key.lower().endswith("extracontentpagebodyinfo") or not isinstance(block, dict):
            continue
        rows = _get(block, "pageBody", "rows", default=[])
        if not isinstance(rows, list):
            continue
        for row in rows:
            apps = _get(row, "simpleAppList", "apps", default=[])
            if not isinstance(apps, list):
                continue
            for app in apps:
                name = _get(app, "info", "packageName")
                if isinstance(name, str) and name and name != exclude and name not in seen:
                    seen.add(name)
                    out.append(name)
    return out


def parse_details(data: dict | None, package: str | None = None) -> DetailsInfo:
    reply = _get(data, "singleReply", "appDetailsV2Reply")
    if not isinstance(reply, dict):
        return DetailsInfo(reply_present=False)
    pkg = reply.get("package") if isinstance(reply.get("package"), dict) else {}
    meta = reply.get("meta") if isinstance(reply.get("meta"), dict) else None
    if meta is None:  # shape note says ".meta" without a parent; accept either location
        meta = pkg.get("meta") if isinstance(pkg.get("meta"), dict) else {}
    price_raw = _get(meta, "payment", "price")
    sigs = pkg.get("signatures")
    perms = pkg.get("permissions")
    return DetailsInfo(
        reply_present=True,
        version_code=to_int(pkg.get("versionCode")) or 0,
        size=to_int(pkg.get("size")) or 0,
        signatures=[str(s) for s in sigs] if isinstance(sigs, list) else [],
        permissions=perms if isinstance(perms, list) else [],
        is_incompatible=bool(_get(pkg, "incompatibilityInfo", "isIncompatible", default=False)),
        last_updated_raw=str(pkg.get("lastUpdated") or ""),
        price_raw=price_raw,
        price_value=_price_to_int(price_raw),
        category=normalise_slug(_get(meta, "category", "slug")),
        author=normalise_slug(_get(meta, "author", "slug")),
        install_range_raw=normalise_digits(str(_get(meta, "installCount", "range", default=""))),
        neighbors=extract_neighbors(reply, exclude=package),
        bazaar_id=to_int(pkg.get("id")),
        version_name=normalise_digits(str(pkg.get("versionName") or "")),
        minimum_sdk=str(pkg.get("minimumSDKVersion") or ""),
        name=str(meta.get("name") or ""),
    )


@dataclass
class DownloadInfo:
    reply_present: bool
    version_code: int = 0
    package_size: int = 0
    hash_code: str = ""
    urls: list[str] = field(default_factory=list)  # fullPathUrls, mirror order preserved
    has_splits: bool = False
    splits: list[Any] = field(default_factory=list)
    has_additional_files: bool = False
    additional_files: list[Any] = field(default_factory=list)
    app_name: str = ""  # appDownloadInfoReply.appName (when present)


def parse_download_info(data: dict | None) -> DownloadInfo:
    reply = _get(data, "singleReply", "appDownloadInfoReply")
    if not isinstance(reply, dict):
        return DownloadInfo(reply_present=False)
    urls = reply.get("fullPathUrls")
    splits = reply.get("splits")
    extra = reply.get("additionalFiles")
    return DownloadInfo(
        reply_present=True,
        version_code=to_int(reply.get("versionCode")) or 0,
        package_size=to_int(reply.get("packageSize")) or 0,
        hash_code=str(reply.get("hashCode") or "").strip().lower(),
        urls=[u for u in urls if isinstance(u, str)] if isinstance(urls, list) else [],
        has_splits=bool(reply.get("hasSplits")),
        splits=splits if isinstance(splits, list) else [],
        has_additional_files=bool(reply.get("hasAdditionalFiles")),
        additional_files=extra if isinstance(extra, list) else [],
        app_name=str(reply.get("appName") or ""),
    )


# --------------------------------------------------------------------------- generic helpers


def iter_urls(obj: Any) -> Iterator[str]:
    """Every http(s) string anywhere in a JSON value (used to find split/OBB links)."""
    if isinstance(obj, str):
        if obj.startswith(("http://", "https://")):
            yield obj
    elif isinstance(obj, dict):
        for v in obj.values():
            yield from iter_urls(v)
    elif isinstance(obj, list):
        for v in obj:
            yield from iter_urls(v)


_EXPIRY_KEYS = ("exp", "expire", "expires", "expiry", "validto", "valid_to")  # Phase 0: expire= / expires=


def redact_url(url: str) -> str:
    """host + path + query key names; only expiry-looking values are kept (tokens are dropped)."""
    p = urlparse(url)
    parts = []
    for k, v in parse_qsl(p.query, keep_blank_values=True):
        parts.append(f"{k}={v}" if k.lower() in _EXPIRY_KEYS else f"{k}=<redacted>")
    q = ("?" + "&".join(parts)) if parts else ""
    return f"{p.scheme}://{p.netloc}{p.path}{q}"


def redact_urls_in_text(text: str) -> str:
    return re.sub(r"https?://[^\s\"'<>\\]+", lambda m: redact_url(m.group(0)), text)


# --------------------------------------------------------------------------- download plan


class UnsupportedShape(Exception):
    """splits[]/additionalFiles[] looked different from anything verified in Phase 0."""


@dataclass
class RemotePart:
    role: str  # "base" | "split" | "additional"
    name: str  # file name to use inside the version folder
    urls: list[str]  # mirrors, in API order
    size: int
    sha1: str | None
    source_path: str = ""  # relativePath as given by the API (kept in the manifest)


def _safe_name(raw: str, fallback: str) -> str:
    base = re.split(r"[\\/]", raw.strip())[-1] if raw else ""
    base = re.sub(r"[^A-Za-z0-9._-]", "_", base).lstrip(".")
    return base or fallback


def _entry_to_part(entry: Any, role: str, index: int) -> RemotePart:
    if not isinstance(entry, dict):
        raise UnsupportedShape(f"{role}[{index}] is not an object")
    urls = entry.get("fullPathUrls")
    if not isinstance(urls, list) or not [u for u in urls if isinstance(u, str)]:
        raise UnsupportedShape(f"{role}[{index}] has no fullPathUrls (keys: {sorted(entry)})")
    rel = str(entry.get("relativePath") or entry.get("name") or entry.get("fileName") or "")
    sha1 = entry.get("sha1hash") or entry.get("hashCode") or entry.get("sha1")
    default = f"{role}_{index:02d}.apk"
    name = f"{role}_{index:02d}_{_safe_name(rel, 'file')}" if rel else default
    if role == "split" and not name.lower().endswith(".apk"):
        name += ".apk"
    return RemotePart(role, name, [u for u in urls if isinstance(u, str)], to_int(entry.get("size")) or 0,
                      str(sha1).lower() if sha1 else None, rel)


def build_parts(info: DownloadInfo) -> list[RemotePart]:
    """Base APK first, then splits, then additional files.

    Verified in Phase 0: top-level packageSize/hashCode/fullPathUrls describe the BASE apk only;
    each splits[] entry carries its own size, sha1hash and fullPathUrls (never use its cdnPrefix).
    additionalFiles[] was never observed non-empty: anything unreadable raises UnsupportedShape
    so the caller records the problem instead of silently skipping files.
    """
    if not info.urls:
        raise UnsupportedShape("download-info has no fullPathUrls")
    parts = [RemotePart("base", "base.apk", info.urls, info.package_size, info.hash_code or None)]
    if info.has_splits and not info.splits:
        raise UnsupportedShape("hasSplits is true but splits[] is empty")
    if info.has_additional_files and not info.additional_files:
        raise UnsupportedShape("hasAdditionalFiles is true but additionalFiles[] is empty")
    for i, e in enumerate(info.splits):
        parts.append(_entry_to_part(e, "split", i))
    for i, e in enumerate(info.additional_files):
        parts.append(_entry_to_part(e, "additional", i))
    seen: set[str] = set()
    for part in parts:
        n = part.name
        while n in seen:
            n = "dup_" + n
        seen.add(n)
        part.name = n
    return parts
