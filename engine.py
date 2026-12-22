"""Cafe Bazaar mirror engine.

Decoupled via apps.status:
    discovered --check--> unavailable | queued (new versionCode, free, compatible) | downloaded/checked
    queued --download--> downloading --> downloaded | failed | unavailable

Skip rule: (package, versionCode) is checked in `versions` BEFORE any download-info call.
Store-specific protocol parsing is delegated to `stores/bazaar_api.py`.
"""
from __future__ import annotations

import json
import logging
import random
import threading
import time
from collections import Counter
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable

import requests

import storage
from config import Config
from db import Database, iso, utcnow
from downloader import (
    ChecksumMismatch,
    DownloadError,
    DownloadInterrupted,
    LinkExpired,
    LowDiskSpace,
    PartResult,
    download_part,
    ensure_space,
)
from stores import bazaar_api as bz

log = logging.getLogger("mirror")


def _fmt_bytes(n: int) -> str:
    val = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if val < 1024 or unit == "TB":
            return f"{val:.2f} {unit}" if unit != "B" else f"{int(val)} B"
        val /= 1024
    return f"{val:.2f} PB"


_human_bytes = _fmt_bytes


class RateLimiter:
    """Global gap between API calls (with jitter) plus exponential backoff on 429/5xx/network errors."""

    def __init__(self, rps: float, jitter: float, max_backoff: float, sleep: Callable[[float], Any],
                 clock: Callable[[], float] = time.monotonic, rng: random.Random | None = None) -> None:
        self.gap = 1.0 / rps if rps > 0 else 0.0
        self.jitter = jitter
        self.max_backoff = max_backoff
        self.sleep = sleep
        self.clock = clock
        self.rng = rng or random.Random()
        self.penalty = 0.0
        self._last = -1e9

    def wait(self) -> None:
        want = self._last + self.gap * (1 + self.rng.uniform(0, self.jitter)) + self.penalty
        delay = want - self.clock()
        if delay > 0:
            self.sleep(delay)
        self._last = self.clock()

    def success(self) -> None:
        self.penalty = 0.0

    def penalize(self, retry_after: float | None = None) -> None:
        self.penalty = min(self.max_backoff, max(retry_after or 0.0, self.penalty * 2, 5.0))


def classify(resp: Any) -> str:
    """ok | transient | not_found | version_not_found | unauthorized | forbidden | bad_reply | client_error"""
    if resp.http_status is None:
        return "transient"
    err = getattr(resp, "error", "")
    if err == "not_found" or resp.http_status == 404:
        return "not_found"
    if err == "version_not_found":
        return "version_not_found"
    if err == "unauthorized" or resp.http_status == 401:
        return "unauthorized"
    if resp.http_status == 403:
        return "forbidden"
    if resp.http_status == 429 or resp.http_status >= 500:
        return "transient"
    if resp.http_status != 200:
        return "client_error"
    return "ok" if not err else "bad_reply"


def read_seeds(path: Path) -> list[str]:
    if not path.is_file():
        return []
    out = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.split("#", 1)[0].strip()
        if line:
            out.append(line)
    return out


class Engine:
    def __init__(self, cfg: Config, db: Database, api: Any, session: requests.Session | None = None, *,
                 sleep: Callable[[float], Any] | None = None, now: Callable[[], datetime] = utcnow,
                 rng: random.Random | None = None) -> None:
        self.cfg = cfg
        self.store = getattr(cfg, "store", "bazaar")
        self.db = db
        self.api = api
        self.session = session or requests.Session()
        self.session.headers.setdefault("User-Agent", cfg.user_agent)
        self.stop = threading.Event()
        self._sleep = sleep or (lambda s: self.stop.wait(s))
        self.now = now
        self.rng = rng or random.Random()
        self.limiter = RateLimiter(cfg.rps, cfg.jitter, cfg.max_backoff_s, self._sleep, rng=self.rng)
        self.stats: Counter[str] = Counter()
        self.failures: Counter[str] = Counter()
        self.started = time.monotonic()
        self._last_summary = time.monotonic()
        self._last_beat = 0.0
        self.heartbeat_path = cfg.log_dir / "heartbeat.txt"
        self._current_step_desc: str = "idle"
        self._current_step_start: float = time.monotonic()
        self._last_error: str = ""

    def set_activity(self, desc: str) -> None:
        self._current_step_desc = desc
        self._current_step_start = time.monotonic()

    def beat(self, force: bool = False) -> None:
        """heartbeat.txt = last sign of life (used by Docker healthcheck). At most every 30 s unless forced."""
        if not force and time.monotonic() - self._last_beat < 30:
            return
        self._last_beat = time.monotonic()
        try:
            self.heartbeat_path.parent.mkdir(parents=True, exist_ok=True)
            self.heartbeat_path.write_text(
                f"{iso(self.now())} downloads={self.stats['downloads']} details={self.stats['details_calls']}\n",
                encoding="utf-8")
        except OSError:
            pass
        self.maybe_summary()

    def tick(self) -> None:
        """Called per downloaded chunk: abort cleanly on stop, else keep heartbeat fresh."""
        if self.stop.is_set():
            raise DownloadInterrupted()
        self.beat()

    # ------------------------------------------------------------------ seeds

    def seed(self, packages: list[str], source: str = "seed") -> int:
        good = [p for p in packages if storage.valid_package_name(p)]
        for bad in set(packages) - set(good):
            log.warning("ignoring invalid package name %r", bad)
        added = self.db.add_discovered(good, source, self.now())
        self.stats["discovered_added"] += added
        return added

    # ------------------------------------------------------------------ API plumbing

    NETWORK_RETRIES = 2

    def _call(self, kind: str, pkg: str, version_code: int = 0) -> tuple[Any, str]:
        attempt = 0
        while True:
            self.limiter.wait()
            if kind == "details":
                resp = self.api.fetch_details(pkg, self.cfg.profile)
                self.stats["details_calls"] += 1
            else:
                resp = self.api.fetch_download_info(pkg, self.cfg.profile)
                self.stats["dlinfo_calls"] += 1
            verdict = classify(resp)
            attempt += 1
            if verdict == "transient" and resp.http_status is None and attempt <= self.NETWORK_RETRIES \
                    and not self.stop.is_set():
                log.info("%s %s: %s (%s); retrying on a fresh connection (%d/%d)", kind, pkg, resp.error,
                         resp.detail[:160], attempt, self.NETWORK_RETRIES)
                reset = getattr(self.api, "reset", None)
                if reset:
                    reset()
                self._sleep(attempt)
                continue
            break
        if verdict == "transient":
            retry_after = None
            try:
                retry_after = float(resp.retry_after) if resp.retry_after else None
            except ValueError:
                pass
            self.limiter.penalize(retry_after)
            log.warning("%s %s: %s %s (backing off %.0fs)", kind, pkg, resp.error or resp.http_status,
                        resp.detail[:160], self.limiter.penalty)
        elif verdict == "unauthorized":
            self.limiter.penalize(10.0)
            log.error("Authentication rejected for %s: %s", pkg, resp.detail)
        elif verdict == "ok":
            self.limiter.success()
        return resp, verdict

    # ------------------------------------------------------------------ scheduling helpers

    def _recheck_delay(self, unchanged: int) -> timedelta:
        hours = min(self.cfg.recheck_base_h * (self.cfg.recheck_growth ** unchanged), self.cfg.recheck_max_days * 24)
        return timedelta(hours=hours * self.rng.uniform(0.9, 1.1))

    def _failure_delay(self, attempts: int) -> timedelta:
        minutes = min(self.cfg.failure_max_h * 60, self.cfg.failure_base_min * (2 ** max(0, attempts - 1)))
        return timedelta(minutes=minutes * self.rng.uniform(0.9, 1.1))

    def _record_failure(self, pkg: str, error: str) -> None:
        self._last_error = f"{pkg}: {error[:200]}"
        app = self.db.get_app(pkg)
        attempts = (app["attempts"] if app else 0) + 1
        keep = app is not None and app["status"] == "downloaded"
        self.db.update_app(pkg, status="downloaded" if keep else "failed", attempts=attempts, last_error=error[:300],
                           next_check=iso(self.now() + self._failure_delay(attempts)))
        self.failures[error.split(":", 1)[0]] += 1
        log.warning("failure %s: %s (attempt %d)", pkg, error[:200], attempts)

    def _set_unavailable(self, pkg: str, reason: str, meta: dict | None = None) -> None:
        now = self.now()
        fields: dict[str, Any] = dict(
            status="unavailable", last_error=reason, last_checked=iso(now), attempts=0,
            next_check=iso(now + timedelta(days=self.cfg.unavailable_days * self.rng.uniform(0.9, 1.1))))
        if meta is not None:
            fields["meta_json"] = json.dumps(meta, ensure_ascii=False)
            fields["bazaar_id"] = meta.get("bazaar_id")
        self.db.update_app(pkg, **fields)
        self.stats["unavailable_marked"] += 1
        log.info("unavailable %s: %s", pkg, reason)

    def _ensure_row(self, pkg: str) -> None:
        if self.db.get_app(pkg) is None:
            self.db.add_discovered([pkg], None, self.now())

    # ------------------------------------------------------------------ stage 1: check

    def check_package(self, pkg: str) -> str:
        self._ensure_row(pkg)
        if not storage.valid_package_name(pkg):
            self._set_unavailable(pkg, "bad_package_name")
            return "unavailable"
        resp, verdict = self._call("details", pkg)
        if verdict == "not_found":
            self._set_unavailable(pkg, "not_found")
            return "unavailable"
        if verdict != "ok":
            self._record_failure(pkg, f"details_{verdict}:{resp.error or resp.http_status} {resp.detail[:120]}".rstrip())
            app = self.db.get_app(pkg)
            return app["status"] if app else "failed"

        info = bz.parse_details(resp.data, pkg)
        if not info.reply_present:
            self._record_failure(pkg, "details_bad_reply:no appDetailsV2Reply")
            return "failed"
        now = self.now()
        good = [n for n in info.neighbors if storage.valid_package_name(n)]
        self.stats["invalid_names_ignored"] += len(info.neighbors) - len(good)
        self.stats["discovered_added"] += self.db.add_discovered(good, pkg, now)
        meta = {
            "version_code": info.version_code, "version_name": info.version_name, "size": info.size,
            "signatures": info.signatures, "permissions": info.permissions, "category": info.category,
            "author": info.author, "last_updated_raw": info.last_updated_raw, "price": info.price_raw,
            "install_range": info.install_range_raw, "bazaar_id": info.bazaar_id,
            "minimum_sdk": info.minimum_sdk, "name": info.name, "checked_at": iso(now),
        }
        extra_id = {"bazaar_id": info.bazaar_id}

        if self.cfg.store_raw_details:
            self.cfg.raw_dir.mkdir(parents=True, exist_ok=True)
            (self.cfg.raw_dir / f"{pkg}.json").write_text(json.dumps(resp.data, ensure_ascii=False), encoding="utf-8")

        if info.is_incompatible or info.version_code <= 0:
            self._set_unavailable(pkg, "incompatible", meta)
            return "unavailable"
        if info.is_paid:
            self._set_unavailable(pkg, "paid", meta)
            return "unavailable"

        app = self.db.get_app(pkg)
        known = self.db.get_version(pkg, info.version_code)
        common: dict[str, Any] = dict(last_checked=iso(now), meta_json=json.dumps(meta, ensure_ascii=False),
                                      attempts=0, last_error=None, **extra_id)
        if known is not None:
            anomaly = self._verify_known(pkg, info, known)
            unchanged = (app["unchanged_checks"] if app else 0) + 1
            self.db.update_app(pkg, status="downloaded", unchanged_checks=unchanged,
                               next_check=iso(now + self._recheck_delay(unchanged)),
                               **{**common, "last_error": anomaly or None})
            self.stats["skipped_known_version"] += 1
            return "downloaded"
        if self.cfg.download_enabled:
            self.db.update_app(pkg, status="queued", unchanged_checks=0, next_check=iso(now), **common)
            return "queued"
        self.db.update_app(pkg, status="checked", unchanged_checks=0,
                           next_check=iso(now + self._recheck_delay(0)), **common)
        return "checked"

    def _verify_known(self, pkg: str, info: Any, known: Any) -> str:
        problems = []
        if storage._signature_text(info.signatures) != (known["signature"] or ""):
            problems.append("signature_changed")
        if info.size and known["size"] and info.size != known["size"]:
            problems.append("size_changed")
        if not problems:
            return ""
        detail = (f"stored size={known['size']} sig={known['signature']!r}; "
                  f"now size={info.size} sig={storage._signature_text(info.signatures)!r}")
        resp, verdict = self._call("dlinfo", pkg)
        if verdict == "ok":
            dl = bz.parse_download_info(resp.data)
            if dl.version_code == known["version_code"] and dl.hash_code and known["sha1"]:
                problems.append("hash_changed" if dl.hash_code != known["sha1"] else "hash_same")
                detail += f"; sha1 stored={known['sha1']} now={dl.hash_code}"
        kind = "+".join(problems)
        if not self.db.anomaly_exists(pkg, known["version_code"], kind, detail):
            self.db.add_anomaly(pkg, known["version_code"], kind, detail, self.now())
            self.stats["anomalies"] += 1
            log.warning("ANOMALY %s versionCode %s: %s (%s); not re-downloading, flagged",
                        pkg, known["version_code"], kind, detail)
        return f"anomaly: {kind}"

    # ------------------------------------------------------------------ stage 2: download

    def download_package(self, pkg: str) -> str:
        self._ensure_row(pkg)
        app = self.db.get_app(pkg)
        meta = json.loads(app["meta_json"] or "{}") if app else {}
        vc = int(meta.get("version_code") or 0)
        now = self.now()

        try:
            ensure_space(self.cfg.downloads_dir, int(meta.get("size") or 0), self.cfg.min_free_gb)
        except LowDiskSpace as exc:
            self.db.update_app(pkg, next_check=iso(now + timedelta(minutes=10)), last_error=f"low_disk: {exc}"[:300])
            self.stats["deferred_low_disk"] += 1
            log.error("low disk space, deferring %s: %s", pkg, exc)
            return "deferred"

        self.db.update_app(pkg, status="downloading", last_error=None)
        for attempt in (1, 2):
            resp, verdict = self._call("dlinfo", pkg, vc)
            if verdict == "version_not_found":
                self._set_unavailable(pkg, "version_not_found", meta)
                return "unavailable"
            if verdict == "forbidden":
                self._set_unavailable(pkg, "download_forbidden", meta or None)
                return "unavailable"
            if verdict != "ok":
                self._record_failure(pkg, f"dlinfo_{verdict}:{resp.error or resp.http_status} {resp.detail[:120]}".rstrip())
                return "failed"

            info = bz.parse_download_info(resp.data)
            if not info.reply_present or info.version_code <= 0:
                self._record_failure(pkg, "dlinfo_bad_reply:no appDownloadInfoReply/versionCode")
                return "failed"
            if self.db.get_version(pkg, info.version_code):
                self.db.update_app(pkg, status="downloaded")
                return "downloaded"
            try:
                parts = bz.build_parts(info)
            except bz.UnsupportedShape as exc:
                self._dump_diagnostic(pkg, info.version_code, resp.data)
                self._record_failure(pkg, f"unsupported_shape:{exc}")
                return "failed"
            if parts[0].size <= 0:
                self._record_failure(pkg, "dlinfo_bad_reply:packageSize is 0")
                return "failed"

            try:
                self._download_and_commit(pkg, info, parts, meta)
                return "downloaded"
            except DownloadInterrupted:
                self.db.update_app(pkg, status="queued", last_error=None)
                log.info("download of %s interrupted by shutdown; it stays queued", pkg)
                return "interrupted"
            except LinkExpired as exc:
                if attempt == 1:
                    log.warning("stale links for %s, re-resolving once: %s", pkg, exc)
                    continue
                self._record_failure(pkg, f"download_link_expired:{exc}")
            except LowDiskSpace as exc:
                self.db.update_app(pkg, status="queued", next_check=iso(self.now() + timedelta(minutes=10)),
                                   last_error=f"low_disk: {exc}"[:300])
                return "deferred"
            except storage.CollisionError as exc:
                self.db.add_anomaly(pkg, info.version_code, "collision", str(exc), self.now())
                self._record_failure(pkg, f"collision:{exc}")
            except (DownloadError, OSError) as exc:
                self._record_failure(pkg, f"download:{exc}")
            return "failed"
        return "failed"

    def _dump_diagnostic(self, pkg: str, version_code: int, data: Any) -> None:
        d = storage.package_dir(self.cfg, pkg)
        d.mkdir(parents=True, exist_ok=True)
        (d / f"{version_code}.dlinfo.unsupported.json").write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")

    def _download_and_commit(self, pkg: str, info: Any, parts: list[Any], meta: dict) -> None:
        vc = info.version_code
        multi = len(parts) > 1
        kw = dict(retries=self.cfg.retries_per_mirror, backoff_base=self.cfg.backoff_base_s, chunk=self.cfg.chunk_bytes,
                  timeout=(self.cfg.connect_timeout, self.cfg.read_timeout), sleep=self._sleep,
                  log=lambda m: log.info("%s %s", pkg, m), tick=self.tick)
        total_expected = sum(p.size for p in parts)
        ensure_space(self.cfg.downloads_dir, total_expected, self.cfg.min_free_gb)
        t_start = time.monotonic()

        details_match = meta.get("version_code") == vc
        app_name = info.app_name or meta.get("name")
        version_name = meta.get("version_name") if details_match else ""

        stem = storage.choose_stem(self.cfg, pkg, vc, app_name, version_name)
        checksum_anomalies: list[ChecksumMismatch] = []

        def _fetch(part_spec: Any, p_path: Path) -> PartResult:
            try:
                return download_part(self.session, part_spec, p_path, **kw)
            except ChecksumMismatch as exc:
                checksum_anomalies.append(exc)
                return exc.part_result

        if multi:
            final, staging = storage.multi_paths(self.cfg, pkg, stem)
            staging.mkdir(parents=True, exist_ok=True)
            results = [_fetch(p, staging / (p.name + ".part")) for p in parts]
        else:
            final, _, part_path = storage.single_paths(self.cfg, pkg, stem)
            results = [_fetch(parts[0], part_path)]

        seconds = max(time.monotonic() - t_start, 1e-6)
        now = self.now()
        app = self.db.get_app(pkg)
        base = results[0]
        had_older = self.db.max_version(pkg) is not None

        for anom in checksum_anomalies:
            detail = (f"announced={anom.announced_md5} computed={anom.computed_md5} "
                      f"size={anom.part_result.size} mirrors={','.join(anom.mirrors)}")
            self.db.add_anomaly(pkg, vc, "checksum_mismatch", detail, now)
            log.warning("checksum_mismatch for %s vc=%s: %s", pkg, vc, detail)

        record: dict[str, Any] = {
            "package": pkg, "versionCode": vc, "versionName": meta.get("version_name", ""),
            "appName": app_name or "", "displayName": meta.get("name", ""),
            "size": sum(r.size for r in results), "sha256": base.sha256, "sha1": base.sha1,
            "signatures": meta.get("signatures", []), "permissions": meta.get("permissions", []),
            "category": meta.get("category", ""), "author": meta.get("author", ""),
            "mirror": base.mirror_host, "profile": {"sdk": self.cfg.sdk, "cpu": self.cfg.cpu},
            "bazaar_id": meta.get("bazaar_id"), "last_updated_raw": meta.get("last_updated_raw", ""),
            "details_version_code": meta.get("version_code"), "details_checked_at": meta.get("checked_at"),
            "first_seen": app["first_seen"] if app else None, "downloaded_at": iso(now),
        }

        fields = dict(status="downloaded", attempts=0, last_error=None, unchanged_checks=0,
                      next_check=iso(now + self._recheck_delay(0)))
        if multi:
            record["parts"] = [{"name": r.name, "role": r.role, "size": r.size, "sha1": r.sha1, "sha256": r.sha256,
                                "mirror": r.mirror_host, "source_path": p.source_path} for r, p in zip(results, parts)]
            storage.commit_multi(self.db, self.cfg, pkg, vc, stem, staging, results, record, fields, now)
        else:
            storage.commit_single(self.db, self.cfg, pkg, vc, stem, results[0], record, fields, now)

        self.stats["downloads"] += 1
        self.stats["bytes"] += record["size"]
        if had_older:
            self.stats["new_versions"] += 1
        log.info("downloaded %s versionCode=%s as %s %.1f MB in %.1fs (%.1f MB/s) via %s%s",
                 pkg, vc, stem, record["size"] / 1e6, seconds, record["size"] / 1e6 / seconds,
                 base.mirror_host, f" ({len(parts)} parts)" if multi else "")

    # ------------------------------------------------------------------ main loop

    def step(self) -> str:
        now = self.now()
        if self.cfg.download_enabled:
            pkg = self.db.pick_download(now)
            if pkg:
                self.set_activity(f"downloading {pkg}")
                self.download_package(pkg)
                return "download"
        pkg = None
        if self.rng.random() < self.cfg.recheck_share:
            pkg = self.db.pick_recheck(now)
        pkg = pkg or self.db.pick_new() or self.db.pick_recheck(now)
        if pkg is None:
            self.set_activity("idle (waiting for next scheduled check)")
            return "idle"
        self.set_activity(f"checking {pkg}")
        self.check_package(pkg)
        return "check"

    def summary(self) -> str:
        c = self.db.status_counts()
        vers, pkgs, nbytes = self.db.version_totals()
        hours = max((time.monotonic() - self.started) / 3600, 1e-9)
        fails = dict(self.failures) or "none"
        return (f"SUMMARY versions_downloaded_total={vers} apps_with_versions={pkgs} bytes_total={nbytes} "
                f"| this_run: downloads={self.stats['downloads']} new_versions={self.stats['new_versions']} "
                f"bytes={self.stats['bytes']} rate={self.stats['downloads'] / hours:.1f}/h details={self.stats['details_calls']} "
                f"| apps: discovered={c['discovered']} queued={c['queued']} checked={c['checked']} "
                f"downloaded={c['downloaded']} unavailable={c['unavailable']} failed={c['failed']} "
                f"| anomalies={self.stats['anomalies']} failures={fails}")

    def status_report(self) -> str:
        c = self.db.status_counts()
        vers, pkgs, nbytes = self.db.version_totals()
        elapsed_s = max(time.monotonic() - self.started, 0.0)
        hours = max(elapsed_s / 3600, 1e-9)
        m, s = divmod(int(elapsed_s), 60)
        h, m = divmod(m, 60)
        uptime = f"{h}h {m:02d}m {s:02d}s"
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        rate = self.stats["downloads"] / hours
        active_s = int(time.monotonic() - self._current_step_start)
        stall_marker = " [STALLED!]" if active_s > 900 else ""
        banner = "APK MIRROR STATUS"
        lines = [
            "=" * 78,
            f"                     {banner} - {now_str}",
            "=" * 78,
            f"  Status: {'RUNNING' if not self.stop.is_set() else 'STOPPED'} | Runtime: {uptime}",
            f"  Current Activity: {self._current_step_desc} (active for {active_s}s){stall_marker}",
        ]
        if self._last_error:
            lines.append(f"  Last Error: {self._last_error}")
        lines.extend([
            "",
            "  APPS BY STAGE:",
            f"    - Discovered       : {c['discovered']}",
            f"    - Queued           : {c['queued']}",
            f"    - Checked          : {c['checked']}",
            f"    - Downloading      : {c['downloading']}",
            f"    - Downloaded       : {c['downloaded']}",
            f"    - Unavailable      : {c['unavailable']}",
            f"    - Failed           : {c['failed']}",
            f"    - Total Tracked    : {sum(c.values())}",
            "",
            "  DOWNLOAD TOTALS:",
            f"    - Versions on Disk : {vers}",
            f"    - Apps with Vers.  : {pkgs}",
            f"    - Total Size (Disk): {_human_bytes(nbytes)} ({nbytes:,} bytes)",
            f"    - Current Run DLs  : {self.stats['downloads']} ({_human_bytes(self.stats['bytes'])})",
            f"    - Download Rate    : {rate:.1f} apps/hour",
            f"    - Details Calls    : {self.stats['details_calls']}",
            f"    - Anomalies Flagged: {self.stats['anomalies']}",
            "=" * 78,
            "",
        ])
        return "\n".join(lines)

    def write_status_file(self) -> None:
        try:
            text = self.status_report()
            self.cfg.log_dir.mkdir(parents=True, exist_ok=True)
            (self.cfg.log_dir / "status.txt").write_text(text, encoding="utf-8")
            if self.cfg.base_dir != self.cfg.log_dir:
                try:
                    (self.cfg.base_dir / "status.txt").write_text(text, encoding="utf-8")
                except OSError:
                    pass
        except OSError:
            pass

    def maybe_summary(self, force: bool = False) -> None:
        if force or (time.monotonic() - self._last_summary >= self.cfg.summary_interval_s):
            log.info(self.summary())
            self.write_status_file()
            self._last_summary = time.monotonic()

    def run(self, once: bool = False, max_steps: int | None = None, max_downloads: int | None = None) -> None:
        steps = 0
        self.beat(force=True)
        self.write_status_file()
        watchdog_stop = threading.Event()
        watchdog = Watchdog(self, stop_evt=watchdog_stop)
        watchdog.start()
        try:
            while not self.stop.is_set():
                kind = self.step()
                self.beat()
                self.maybe_summary()
                if kind == "idle":
                    if once:
                        break
                    self._sleep(30)
                else:
                    steps += 1
                    if max_steps is not None and steps >= max_steps:
                        break
                if max_downloads is not None and self.stats["downloads"] >= max_downloads:
                    break
        finally:
            watchdog_stop.set()
            watchdog.join(timeout=1.0)
            self.set_activity("stopped")
            log.info(self.summary())
            self.write_status_file()


class Watchdog(threading.Thread):
    def __init__(self, engine: Engine, stop_evt: threading.Event, check_interval_s: float = 30.0,
                 stall_warn_s: float = 900.0) -> None:
        super().__init__(daemon=True, name="MirrorWatchdog")
        self.engine = engine
        self.stop_evt = stop_evt
        self.check_interval_s = check_interval_s
        self.stall_warn_s = stall_warn_s
        self._last_warned_step: tuple[str, float] | None = None

    def run(self) -> None:
        while not self.stop_evt.is_set() and not self.engine.stop.is_set():
            if self.stop_evt.wait(self.check_interval_s):
                break
            try:
                self.engine.beat(force=True)
                step_desc = self.engine._current_step_desc
                step_start = self.engine._current_step_start
                active_s = time.monotonic() - step_start
                if active_s > self.stall_warn_s:
                    last_desc, last_warn_time = self._last_warned_step or ("", 0.0)
                    if last_desc != step_desc or (time.monotonic() - last_warn_time >= 300.0):
                        log.warning("WATCHDOG WARNING: step %r has been running for %.0f seconds (> %.0f threshold)",
                                    step_desc, active_s, self.stall_warn_s)
                        self._last_warned_step = (step_desc, time.monotonic())
                self.engine.write_status_file()
            except Exception as exc:
                log.debug("watchdog tick error: %s", exc)
