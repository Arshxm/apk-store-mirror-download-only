"""Cafe Bazaar APK Mirror CLI.

Commands:
    py -3 mirror.py run
    py -3 mirror.py run --once
    py -3 mirror.py run --max-steps 50
    py -3 mirror.py run --max-downloads 20
    py -3 mirror.py stats / status
    py -3 mirror.py add com.some.pkg
    py -3 mirror.py reconcile
    py -3 mirror.py consolidate [--dry-run]
"""
from __future__ import annotations

import argparse
import logging
import signal
import sys
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any

import storage
from config import Config, load_config
from db import Database, utcnow
from engine import Engine, read_seeds
from stores import bazaar_api as bz


class SingleInstanceLock:
    """Non-blocking cross-platform single-instance file lock (msvcrt on Windows, fcntl on Unix)."""

    def __init__(self, lock_path: Path):
        self.lock_path = lock_path
        self._fh: Any = None

    def acquire(self) -> bool:
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        self._fh = open(self.lock_path, "a+b")
        if sys.platform == "win32":
            import msvcrt
            try:
                self._fh.seek(0)
                msvcrt.locking(self._fh.fileno(), msvcrt.LK_NBLCK, 1)
                return True
            except OSError:
                self._fh.close()
                self._fh = None
                return False
        else:
            import fcntl
            try:
                fcntl.flock(self._fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                return True
            except OSError:
                self._fh.close()
                self._fh = None
                return False

    def release(self) -> None:
        if self._fh is not None:
            if sys.platform == "win32":
                import msvcrt
                try:
                    self._fh.seek(0)
                    msvcrt.locking(self._fh.fileno(), msvcrt.LK_UNLCK, 1)
                except OSError:
                    pass
            else:
                import fcntl
                try:
                    fcntl.flock(self._fh.fileno(), fcntl.LOCK_UN)
                except OSError:
                    pass
            try:
                self._fh.close()
            except OSError:
                pass
            self._fh = None

    def __enter__(self) -> SingleInstanceLock:
        if not self.acquire():
            raise RuntimeError(f"another instance of the mirror is already running (locked {self.lock_path})")
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        self.release()


def setup_logging(cfg: Config) -> None:
    cfg.log_dir.mkdir(parents=True, exist_ok=True)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s")
    root = logging.getLogger("mirror")
    root.setLevel(logging.INFO)
    for h in list(root.handlers):
        try:
            h.close()
        except Exception:
            pass
    root.handlers.clear()
    fh = RotatingFileHandler(cfg.log_dir / "mirror.log", maxBytes=5_000_000, backupCount=5, encoding="utf-8")
    fh.setFormatter(fmt)
    ch = logging.StreamHandler(sys.stdout)
    ch.setFormatter(fmt)
    root.addHandler(fh)
    root.addHandler(ch)


def _build_api(cfg: Config) -> bz.BazaarClient:
    return bz.BazaarClient(cfg.user_agent, base_url=cfg.api_base_url)


def cmd_stats(cfg: Config, db: Database) -> int:
    c = db.status_counts()
    vers, pkgs, nbytes = db.version_totals()
    print(f"store               : {cfg.store}")
    print(f"versions downloaded : {vers}")
    print(f"apps with a version : {pkgs}")
    print(f"bytes on disk (DB)  : {nbytes} ({nbytes / 1e9:.2f} GB)")
    print("apps by status      : " + ", ".join(f"{k}={v}" for k, v in c.items()))
    print(f"apps total          : {sum(c.values())}")
    print(f"anomalies flagged   : {len(db.list_anomalies())}")
    return 0


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")
    ap = argparse.ArgumentParser(description="Cafe Bazaar APK mirror")
    ap.add_argument("--config", default=None, help="path to config.yaml (default: ./config.yaml if present)")
    sub = ap.add_subparsers(dest="cmd")

    r = sub.add_parser("run")
    r.add_argument("--once", action="store_true")
    r.add_argument("--max-steps", type=int, default=None)
    r.add_argument("--max-downloads", type=int, default=None)

    sub.add_parser("stats")
    sub.add_parser("status", help="show mirror statistics and progress")
    sub.add_parser("reconcile")
    c = sub.add_parser("consolidate", help="move every single APK into downloads/<paths.all_folder>/")
    c.add_argument("--dry-run", action="store_true")
    a = sub.add_parser("add")
    a.add_argument("packages", nargs="+")

    args = ap.parse_args(argv)
    cmd = args.cmd or "run"

    cfg_path = args.config or ("config.yaml" if Path("config.yaml").is_file() else None)
    cfg = load_config(cfg_path)
    setup_logging(cfg)
    log = logging.getLogger("mirror")

    db = Database(cfg.db_path)
    try:
        api = _build_api(cfg)
        engine = Engine(cfg, db, api)

        if cmd in ("stats", "status"):
            return cmd_stats(cfg, db)
        if cmd == "add":
            added = engine.seed(args.packages, "manual")
            print(f"Added {added} new package(s) (of {len(args.packages)} given)")
            return 0
        if cmd == "consolidate":
            res = storage.consolidate(db, cfg, dry_run=args.dry_run, log=log.info)
            log.info("consolidate%s: %s", " (dry run)" if args.dry_run else "", res)
            print(f"{'Would move' if args.dry_run else 'Moved'} {res['moved']} APK file(s)")
            return 0

        lock = SingleInstanceLock(cfg.log_dir / "mirror.lock")
        try:
            with lock:
                stats = storage.reconcile(db, cfg, utcnow(), log=log.warning)
                log.info("reconcile: %s", stats)
                if cmd == "reconcile":
                    return 0

                seeds = read_seeds(cfg.seeds_path)
                if seeds:
                    added = engine.seed(seeds, "seed")
                    if added:
                        log.info("seeded %d new packages from %s", added, cfg.seeds_path)

                def _on_signal(signum: int, _frame: Any) -> None:
                    log.info("Shutdown signal (%s) received; finishing in-flight work...", signum)
                    engine.stop.set()

                signal.signal(signal.SIGINT, _on_signal)
                if hasattr(signal, "SIGTERM"):
                    signal.signal(signal.SIGTERM, _on_signal)

                log.info("Starting %s APK mirror (downloads=%s, rps=%.1f)",
                         cfg.store, cfg.downloads_dir, cfg.rps)
                engine.run(once=args.once, max_steps=args.max_steps, max_downloads=args.max_downloads)
        except RuntimeError as exc:
            log.error("%s", exc)
            return 1
        return 0
    finally:
        db.close()


if __name__ == "__main__":
    sys.exit(main())
