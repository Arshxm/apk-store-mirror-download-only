"""SQLite layer for Cafe Bazaar APK mirror.

One connection, WAL mode, explicit transactions, thread-safe via an RLock.
Columns include legacy-compatible nullable fields:
  apps.bazaar_id   (Cafe Bazaar numeric package.id, nullable)
  apps.market_id   (legacy nullable category column)
  versions.md5     (nullable base APK MD5)
  versions.sha1    (Cafe Bazaar SHA-1 / computed SHA-1, nullable)
  versions.sha256  (computed SHA-256)
"""
from __future__ import annotations

import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

STATUSES = ("discovered", "queued", "checked", "downloading", "downloaded", "failed", "unavailable")

SCHEMA = """
CREATE TABLE IF NOT EXISTS apps(
  package TEXT PRIMARY KEY,
  status TEXT NOT NULL,
  first_seen TEXT NOT NULL,
  source_pkg TEXT,
  last_checked TEXT,
  next_check TEXT,
  attempts INTEGER NOT NULL DEFAULT 0,
  last_error TEXT,
  unchanged_checks INTEGER NOT NULL DEFAULT 0,
  bazaar_id INTEGER,
  market_id TEXT,
  meta_json TEXT
);
CREATE INDEX IF NOT EXISTS idx_apps_status_next ON apps(status, next_check);
CREATE INDEX IF NOT EXISTS idx_apps_last_checked ON apps(last_checked);

CREATE TABLE IF NOT EXISTS versions(
  package TEXT NOT NULL,
  version_code INTEGER NOT NULL,
  size INTEGER,
  sha256 TEXT,
  md5 TEXT,
  sha1 TEXT,
  signature TEXT,
  mirror TEXT,
  path TEXT,
  downloaded_at TEXT,
  PRIMARY KEY(package, version_code)
);

CREATE TABLE IF NOT EXISTS anomalies(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts TEXT NOT NULL,
  package TEXT NOT NULL,
  version_code INTEGER,
  kind TEXT NOT NULL,
  detail TEXT
);
"""

APP_COLUMNS = {
    "status", "source_pkg", "last_checked", "next_check", "attempts",
    "last_error", "unchanged_checks", "bazaar_id", "market_id", "meta_json",
}


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class Database:
    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        if str(self.path) != ":memory:":
            self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self.conn = sqlite3.connect(str(self.path), isolation_level=None, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA synchronous=NORMAL")
        self.conn.execute("PRAGMA busy_timeout=10000")
        self.conn.executescript(SCHEMA)
        self._migrate()

    def _migrate(self) -> None:
        """Idempotent additive migrations for legacy databases."""
        migrations = (
            ("apps", "bazaar_id", "INTEGER"),
            ("apps", "market_id", "TEXT"),
            ("versions", "md5", "TEXT"),
            ("versions", "sha1", "TEXT"),
        )
        with self._lock:
            for table, col, col_type in migrations:
                existing = {r[1] for r in self.conn.execute(f"PRAGMA table_info({table})").fetchall()}
                if existing and col not in existing:
                    self.conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {col_type}")

    def close(self) -> None:
        with self._lock:
            self.conn.close()

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            if self.conn.in_transaction:
                yield self.conn
                return
            self.conn.execute("BEGIN IMMEDIATE")
            try:
                yield self.conn
                self.conn.execute("COMMIT")
            except BaseException:
                if self.conn.in_transaction:
                    self.conn.execute("ROLLBACK")
                raise

    def _q(self, sql: str, params: tuple[Any, ...] = ()) -> list[sqlite3.Row]:
        with self._lock:
            return self.conn.execute(sql, params).fetchall()

    # ---------------------------------------------------------------- apps

    def add_discovered(self, packages: list[str], source_pkg: str | None, now: datetime) -> int:
        if not packages:
            return 0
        ts = iso(now)
        rows = [(p, "discovered", ts, source_pkg) for p in dict.fromkeys(packages)]
        with self.transaction():
            before = self.conn.total_changes
            self.conn.executemany(
                "INSERT OR IGNORE INTO apps(package,status,first_seen,source_pkg) VALUES(?,?,?,?)", rows)
            return self.conn.total_changes - before

    def get_app(self, package: str) -> sqlite3.Row | None:
        rows = self._q("SELECT * FROM apps WHERE package=?", (package,))
        return rows[0] if rows else None

    def upsert_app(self, package: str, now: datetime, **fields: Any) -> None:
        bad = set(fields) - APP_COLUMNS
        if bad:
            raise ValueError(f"unknown app columns: {bad}")
        if "status" in fields and fields["status"] not in STATUSES:
            raise ValueError(f"bad status: {fields['status']}")
        with self.transaction():
            self.conn.execute(
                "INSERT OR IGNORE INTO apps(package,status,first_seen) VALUES(?,?,?)",
                (package, fields.get("status", "discovered"), iso(now)))
            if fields:
                sets = ", ".join(f"{k}=?" for k in fields)
                self.conn.execute(f"UPDATE apps SET {sets} WHERE package=?", (*fields.values(), package))

    def update_app(self, package: str, **fields: Any) -> None:
        bad = set(fields) - APP_COLUMNS
        if bad:
            raise ValueError(f"unknown app columns: {bad}")
        if "status" in fields and fields["status"] not in STATUSES:
            raise ValueError(f"bad status: {fields['status']}")
        sets = ", ".join(f"{k}=?" for k in fields)
        with self._lock:
            cur = self.conn.execute(f"UPDATE apps SET {sets} WHERE package=?", (*fields.values(), package))
            if cur.rowcount == 0:
                raise KeyError(f"unknown app: {package}")

    def pick_download(self, now: datetime) -> str | None:
        ts = iso(now)
        rows = self._q(
            "SELECT package FROM apps WHERE status='queued' AND (next_check IS NULL OR next_check<=?) "
            "ORDER BY COALESCE(last_checked,'') ASC, package ASC LIMIT 1", (ts,))
        return rows[0][0] if rows else None

    def pick_new(self) -> str | None:
        rows = self._q(
            "SELECT package FROM apps WHERE status='discovered' "
            "ORDER BY first_seen ASC, package ASC LIMIT 1")
        return rows[0][0] if rows else None

    def pick_recheck(self, now: datetime) -> str | None:
        ts = iso(now)
        rows = self._q(
            "SELECT package FROM apps WHERE status IN ('checked','downloaded','failed','unavailable') "
            "AND next_check IS NOT NULL AND next_check<=? ORDER BY COALESCE(last_checked,'') ASC, package ASC LIMIT 1", (ts,))
        return rows[0][0] if rows else None

    def reset_downloading(self) -> int:
        with self._lock:
            cur = self.conn.execute("UPDATE apps SET status='queued', next_check=NULL WHERE status='downloading'")
            return cur.rowcount

    def status_counts(self) -> dict[str, int]:
        counts = {s: 0 for s in STATUSES}
        for r in self._q("SELECT status, COUNT(*) FROM apps GROUP BY status"):
            counts[r[0]] = r[1]
        return counts

    def last_error_sample(self) -> str:
        rows = self._q(
            "SELECT package, last_error, last_checked FROM apps "
            "WHERE last_error IS NOT NULL AND last_error != '' "
            "ORDER BY COALESCE(last_checked, first_seen) DESC LIMIT 1")
        if rows:
            return f"{rows[0][0]}: {rows[0][1]}"
        return ""

    # ---------------------------------------------------------------- versions

    def get_version(self, package: str, version_code: int) -> sqlite3.Row | None:
        rows = self._q("SELECT * FROM versions WHERE package=? AND version_code=?", (package, version_code))
        return rows[0] if rows else None

    def list_versions(self, package: str | None = None) -> list[sqlite3.Row]:
        if package is None:
            return self._q("SELECT * FROM versions ORDER BY downloaded_at ASC, package, version_code")
        return self._q("SELECT * FROM versions WHERE package=? ORDER BY version_code ASC", (package,))

    def list_versions_for_app(self, package: str) -> list[dict[str, Any]]:
        return [dict(r) for r in self._q(
            "SELECT * FROM versions WHERE package=? ORDER BY version_code ASC", (package,))]

    def max_version(self, package: str) -> int | None:
        rows = self._q("SELECT MAX(version_code) FROM versions WHERE package=?", (package,))
        return rows[0][0] if rows and rows[0][0] is not None else None

    latest_version = max_version

    def insert_version(self, row: dict[str, Any]) -> None:
        cols = ("package", "version_code", "size", "sha256", "md5", "sha1", "signature", "mirror", "path", "downloaded_at")
        vals = tuple(row.get(c) for c in cols)
        with self._lock:
            self.conn.execute(
                f"INSERT INTO versions({','.join(cols)}) VALUES({','.join('?' * len(cols))})",
                vals)

    def update_version_path(self, package: str, version_code: int, path: str) -> None:
        with self._lock:
            cur = self.conn.execute("UPDATE versions SET path=? WHERE package=? AND version_code=?",
                                    (path, package, version_code))
            if cur.rowcount == 0:
                raise KeyError(f"no versions row for {package} {version_code}")

    def delete_version(self, package: str, version_code: int) -> None:
        with self._lock:
            self.conn.execute("DELETE FROM versions WHERE package=? AND version_code=?", (package, version_code))

    # ---------------------------------------------------------------- anomalies / stats

    def add_anomaly(self, package: str, version_code: int | None, kind: str, detail: str, now: datetime) -> None:
        with self._lock:
            self.conn.execute("INSERT INTO anomalies(ts,package,version_code,kind,detail) VALUES(?,?,?,?,?)",
                              (iso(now), package, version_code, kind, detail))

    def anomaly_exists(self, package: str, version_code: int | None, kind: str, detail: str) -> bool:
        return bool(self._q("SELECT 1 FROM anomalies WHERE package=? AND version_code IS ? AND kind=? AND detail=? LIMIT 1",
                            (package, version_code, kind, detail)))

    def list_anomalies(self) -> list[sqlite3.Row]:
        return self._q("SELECT * FROM anomalies ORDER BY id ASC")

    def version_totals(self) -> tuple[int, int, int]:
        r = self._q("SELECT COUNT(*), COUNT(DISTINCT package), COALESCE(SUM(size),0) FROM versions")[0]
        return r[0], r[1], r[2]
