"""Human-readable file names for downloaded versions.

Default pattern: "{app_name}_{version_name}"  ->  Example_App_1.0.apk
Placeholders: {app_name} {version_name} {version_code} {package}. Set the pattern to "{app_name}" for bare
names; a second version of the same name then gets "_<versionCode>" appended (never an overwrite).

Names are made safe for Windows, Linux and macOS: forbidden characters and bidi control marks removed,
whitespace -> "_", no trailing dots/spaces, reserved device names (CON, NUL, ...) prefixed, length capped.
Persian text is kept as-is (NFC normalised) unless ascii_only is set.
"""
from __future__ import annotations

import re
import unicodedata

ALLOWED_FIELDS = ("app_name", "version_name", "version_code", "package")
_RESERVED = {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}
_BAD = re.compile(r'[<>:"/\\|?*\x00-\x1f\u200e\u200f\u202a-\u202e\u2066-\u2069]')
MAX_STEM = 110  # keeps "<downloads>\<package>\<stem>.apk" well inside Windows' 260-character limit


class NamingError(ValueError):
    pass


def sanitize(text: str | None, max_len: int = 60, ascii_only: bool = False) -> str:
    s = unicodedata.normalize("NFC", text or "")
    if ascii_only:
        s = s.encode("ascii", "ignore").decode("ascii")
    s = _BAD.sub(" ", s)
    s = re.sub(r"\s+", "_", s.strip())
    s = re.sub(r"_+", "_", s).strip("._ ")
    if len(s) > max_len:
        s = s[:max_len].rstrip("._ ")
    if s.split(".")[0].upper() in _RESERVED:
        s = "_" + s
    return s


def validate_pattern(pattern: str) -> None:
    try:
        pattern.format_map({k: "x" for k in ALLOWED_FIELDS})
    except (KeyError, IndexError, ValueError) as exc:
        raise NamingError(f"bad naming.pattern {pattern!r}: use only {ALLOWED_FIELDS} ({exc})") from exc


def render_stem(pattern: str, *, app_name: str | None, version_name: str | None, version_code: int,
                package: str, max_len: int = 60, ascii_only: bool = False) -> str:
    values = {
        "app_name": sanitize(app_name, max_len, ascii_only) or package,
        "version_name": sanitize(version_name, 30, ascii_only) or str(version_code),
        "version_code": str(version_code),
        "package": package,
    }
    stem = pattern.format_map(values)
    stem = re.sub(r"_+", "_", stem).strip("._ ")
    if len(stem) > MAX_STEM:
        stem = stem[:MAX_STEM].rstrip("._ ")
    return stem or f"{package}_{version_code}"
