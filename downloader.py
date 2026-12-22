"""Download one file (one part of a version) from a list of mirrors.

Supports Cafe Bazaar SHA-1 verification and optional MD5 + cross-mirror SHA-256 verification.
Flow per part: stream to <name>.part, resume with Range when a .part exists, retry transient errors
with exponential backoff, fall back across mirrors, verify size and declared hash (SHA-1 or MD5),
return PartResult for atomic rename + DB commit by storage.py.
"""
from __future__ import annotations

import hashlib
import os
import random
import re
import shutil
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlparse

import requests


class DownloadError(Exception):
    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class ChecksumMismatch(DownloadError):
    """Raised when announced MD5 mismatches, but SHA-256 is verified identical across 2 mirrors."""

    def __init__(
        self,
        message: str,
        announced_md5: str,
        computed_md5: str,
        sha256: str,
        sha1: str,
        part_result: PartResult,
        mirrors: list[str],
    ) -> None:
        super().__init__(message)
        self.announced_md5 = announced_md5
        self.computed_md5 = computed_md5
        self.sha256 = sha256
        self.sha1 = sha1
        self.part_result = part_result
        self.mirrors = mirrors


class LinkExpired(DownloadError):
    """Every mirror answered 401/403/410: the signed URLs are stale."""


class LowDiskSpace(Exception):
    pass


class DownloadInterrupted(Exception):
    """Raised by the tick hook when a shutdown was requested; not a failure."""


@dataclass
class PartResult:
    name: str
    role: str
    size: int
    sha1: str
    sha256: str
    mirror_host: str
    mirror_index: int
    path: Path  # the verified .part file, not yet renamed
    md5: str = ""


def hash_file(path: Path, chunk: int = 1 << 20) -> tuple[str, str]:
    """Compute (sha1, sha256) in a single pass."""
    h1, h2 = hashlib.sha1(), hashlib.sha256()
    with path.open("rb") as fh:
        for block in iter(lambda: fh.read(chunk), b""):
            h1.update(block)
            h2.update(block)
    return h1.hexdigest(), h2.hexdigest()


def hash_file_all(path: Path, chunk: int = 1 << 20) -> tuple[str, str, str]:
    """Compute (md5, sha256, sha1) in a single pass."""
    hm, h2, h1 = hashlib.md5(), hashlib.sha256(), hashlib.sha1()
    with path.open("rb") as fh:
        for block in iter(lambda: fh.read(chunk), b""):
            hm.update(block)
            h2.update(block)
            h1.update(block)
    return hm.hexdigest(), h2.hexdigest(), h1.hexdigest()


def ensure_space(directory: Path, needed_bytes: int, min_free_gb: float) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    free = shutil.disk_usage(directory).free
    required = needed_bytes + int(min_free_gb * (1 << 30))
    if free < required:
        raise LowDiskSpace(f"free {free} bytes < needed {needed_bytes} + reserve {int(min_free_gb * (1 << 30))}")


_CR = re.compile(r"bytes (\d+)-(\d+)/(\d+|\*)")


def _spec_urls(spec: Any) -> list[str]:
    if hasattr(spec, "urls") and spec.urls:
        return list(spec.urls)
    if hasattr(spec, "full_urls"):
        return list(spec.full_urls())
    return []


def _fetch_into(session: requests.Session, url: str, part: Path, spec: Any,
                timeout: tuple[float, float], chunk: int, tick: Callable[[], None]) -> None:
    have = part.stat().st_size if part.exists() else 0
    if spec.size and have > spec.size:
        part.unlink()
        have = 0
    if spec.size and have == spec.size:
        return  # a complete .part from an earlier attempt; verification decides if it is good
    headers = {"Range": f"bytes={have}-"} if have else {}
    resp = session.get(url, headers=headers, stream=True, timeout=timeout)
    try:
        code = resp.status_code
        if code in (401, 403, 410):
            raise DownloadError(f"http {code}", code)
        if code == 416:
            part.unlink(missing_ok=True)
            raise DownloadError("http 416 (range not satisfiable); restarting from scratch", 416)
        if code == 206:
            m = _CR.match(resp.headers.get("Content-Range", ""))
            if not m or int(m.group(1)) != have:
                part.unlink(missing_ok=True)
                raise DownloadError(f"unexpected Content-Range {resp.headers.get('Content-Range')!r}", 206)
            mode = "ab" if have else "wb"
        elif code == 200:
            mode = "wb"  # server ignored Range (or none sent): start over
        else:
            raise DownloadError(f"http {code}", code)
        with part.open(mode) as fh:
            for block in resp.iter_content(chunk):
                tick()  # shutdown check + heartbeat; may raise DownloadInterrupted
                if block:
                    fh.write(block)
            fh.flush()
            os.fsync(fh.fileno())
    finally:
        resp.close()


def download_part(session: requests.Session, spec: Any, part_path: Path, *, retries: int,
                  backoff_base: float, chunk: int, timeout: tuple[float, float],
                  sleep: Callable[[float], None] = time.sleep,
                  log: Callable[[str], None] = lambda m: None,
                  tick: Callable[[], None] = lambda: None) -> PartResult:
    """Try every mirror in order, `retries` times each (with optional MD5 cross-mirror check).
    Raises DownloadError, LinkExpired, or ChecksumMismatch."""
    urls = _spec_urls(spec)
    if not urls:
        raise DownloadError("no mirrors")
    part_path.parent.mkdir(parents=True, exist_ok=True)
    expected_sha1 = str(getattr(spec, "sha1", "") or "").lower()
    expected_md5 = str(getattr(spec, "md5", "") or "").lower()
    errors: list[str] = []
    statuses: list[int | None] = []
    cand_path = part_path.with_name(part_path.name + ".cand1")
    cand_path.unlink(missing_ok=True)
    first_mismatch: tuple[str, int, str, str, str, int] | None = None

    for m_idx, url in enumerate(urls):
        host = urlparse(url).netloc
        for attempt in range(1, retries + 1):
            try:
                _fetch_into(session, url, part_path, spec, timeout, chunk, tick)
                size = part_path.stat().st_size
                if spec.size and size != spec.size:
                    part_path.unlink(missing_ok=True)
                    raise DownloadError(f"size {size} != expected {spec.size}")
                md5, sha256, sha1 = hash_file_all(part_path)
                if expected_sha1 and sha1 != expected_sha1:
                    part_path.unlink(missing_ok=True)
                    raise DownloadError(f"sha1 {sha1} != expected {expected_sha1}")
                if expected_md5 and md5 != expected_md5:
                    if first_mismatch is None:
                        first_mismatch = (host, m_idx, md5, sha256, sha1, size)
                        if m_idx + 1 < len(urls):
                            os.replace(part_path, cand_path)
                            msg = f"{host} try {attempt}: md5 {md5} != expected {expected_md5}; checking second mirror"
                            errors.append(msg)
                            log(msg)
                            break
                        part_path.unlink(missing_ok=True)
                        raise DownloadError(f"md5 {md5} != expected {expected_md5}")
                    prev_host, _prev_idx, _prev_md5, prev_sha256, _prev_sha1, _prev_size = first_mismatch
                    if sha256 == prev_sha256:
                        cand_path.unlink(missing_ok=True)
                        res = PartResult(spec.name, spec.role, size, sha1, sha256, host, m_idx, part_path, md5=md5)
                        raise ChecksumMismatch(
                            f"md5 {md5} != expected {expected_md5}, but sha256 matched across mirrors {prev_host} and {host}",
                            announced_md5=expected_md5,
                            computed_md5=md5,
                            sha256=sha256,
                            sha1=sha1,
                            part_result=res,
                            mirrors=[prev_host, host],
                        )
                    cand_path.unlink(missing_ok=True)
                    part_path.unlink(missing_ok=True)
                    first_mismatch = None
                    raise DownloadError(f"md5 {md5} != expected {expected_md5} (bytes differed between mirrors)")
                cand_path.unlink(missing_ok=True)
                return PartResult(spec.name, spec.role, size, sha1, sha256, host, m_idx, part_path, md5=md5)
            except ChecksumMismatch:
                raise
            except (requests.RequestException, DownloadError, OSError) as exc:
                status = exc.status if isinstance(exc, DownloadError) else None
                statuses.append(status)
                errors.append(f"{host} try {attempt}: {type(exc).__name__}: {exc}"[:200])
                log(errors[-1])
                if status in (401, 403, 410):
                    break  # retrying the same stale link is pointless; try the other mirror
                if attempt < retries:
                    sleep(backoff_base * (2 ** (attempt - 1)) * (1 + random.uniform(0, 0.25)))
    cand_path.unlink(missing_ok=True)
    detail = "; ".join(errors[-4:])
    if statuses and all(s in (401, 403, 410) for s in statuses):
        raise LinkExpired(f"all mirrors refused the link: {detail}", statuses[-1])
    raise DownloadError(f"all mirrors failed: {detail}")
