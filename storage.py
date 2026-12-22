"""Disk layout, crash-safe commits, startup reconciliation and consolidation.

    downloads/<package>/<stem>.apk            single-APK apps, e.g.  com.example.app/Example_App_1.0.apk
    downloads/<package>/<stem>.json           sidecar (written BEFORE the .apk appears; names the file it describes)
    downloads/<package>/<stem>/               apps with splits / additional files: base.apk, split_*.apk, manifest.json
    downloads/<package>/<stem>.apk.part       in-flight single download   (*.partdir/ for multi-part)
    downloads/all/                            target of `mirror.py consolidate` (APKs moved out of the package folders)
    downloads/_orphans/                       files reconcile would not trust (never deleted)

<stem> comes from naming.py (default "{app_name}_{version_name}"). Older versions are never overwritten: a name
that is taken gets "_<versionCode>" appended, and if that is taken too the commit refuses (CollisionError).
Commit = DB insert + file renames inside ONE transaction; the sidecar/manifest is placed first, the data last,
so after a crash reconcile() can always tell what a data file is and verify it before adopting it.
Files are identified by the package/versionCode/file recorded INSIDE the sidecar or manifest, never by file name.
"""
from __future__ import annotations

import json
import os
import re
import shutil
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

import naming
from config import Config
from db import Database, iso
from downloader import PartResult, hash_file

# Android applicationIds have at least two dot-separated segments; requiring a dot also keeps package names
# from ever colliding with the reserved folders "all" and "_orphans".
PACKAGE_RE = re.compile(r"^[A-Za-z0-9_]+(\.[A-Za-z0-9_]+)+$")


class CollisionError(Exception):
    pass


def valid_package_name(name: str) -> bool:
    """Package names become folder names: reject anything that could escape or confuse the filesystem."""
    return bool(PACKAGE_RE.match(name)) and len(name) <= 150


def package_dir(cfg: Config, package: str) -> Path:
    if not valid_package_name(package):
        raise ValueError(f"unsafe package name: {package!r}")
    return cfg.downloads_dir / package


def _taken(d: Path, stem: str) -> bool:
    return (d / f"{stem}.apk").exists() or (d / f"{stem}.json").exists() or (d / stem).exists()


def choose_stem(cfg: Config, package: str, version_code: int, app_name: str | None, version_name: str | None) -> str:
    """Pick the file stem for a new version. Deterministic for the same inputs and disk state."""
    d = package_dir(cfg, package)
    base = naming.render_stem(cfg.name_pattern, app_name=app_name, version_name=version_name,
                              version_code=version_code, package=package, max_len=cfg.name_max_len,
                              ascii_only=cfg.name_ascii_only)
    for cand in (base, f"{base}_{version_code}"):
        if not _taken(d, cand):
            return cand
    raise CollisionError(f"{d / base}.apk and the _{version_code} variant already exist; refusing to overwrite")


def single_paths(cfg: Config, package: str, stem: str) -> tuple[Path, Path, Path]:
    d = package_dir(cfg, package)
    return d / f"{stem}.apk", d / f"{stem}.json", d / f"{stem}.apk.part"


def multi_paths(cfg: Config, package: str, stem: str) -> tuple[Path, Path]:
    d = package_dir(cfg, package)
    return d / stem, d / f"{stem}.partdir"


def rel_path(cfg: Config, path: Path) -> str:
    return path.relative_to(cfg.downloads_dir).as_posix() + ("/" if path.is_dir() else "")


def _write_json(path: Path, obj: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as fh:
        json.dump(obj, fh, ensure_ascii=False, indent=1)
        fh.flush()
        os.fsync(fh.fileno())


def _load_json(path: Path) -> dict | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (ValueError, OSError):
        return None


def _signature_text(signatures: list[str]) -> str:
    return ",".join(sorted(signatures))


# --------------------------------------------------------------------------- commits


def commit_single(db: Database, cfg: Config, package: str, version_code: int, stem: str, result: PartResult,
                  sidecar: dict[str, Any], app_fields: dict[str, Any], now: datetime) -> Path:
    final, side, _ = single_paths(cfg, package, stem)
    if final.exists() or side.exists():
        raise CollisionError(f"{final} already exists; refusing to overwrite")
    sidecar = {**sidecar, "stem": stem, "file": final.name}
    tmp_side = side.with_name(side.name + ".tmp")
    _write_json(tmp_side, sidecar)
    placed: list[Path] = []
    try:
        with db.transaction():
            db.insert_version({
                "package": package, "version_code": version_code, "size": result.size, "sha256": result.sha256,
                "md5": result.md5 or None, "sha1": result.sha1, "signature": _signature_text(sidecar.get("signatures", [])),
                "mirror": result.mirror_host, "path": rel_path(cfg, final), "downloaded_at": iso(now)})
            db.update_app(package, **app_fields)
            os.replace(tmp_side, side)
            placed.append(side)
            os.replace(result.path, final)
            placed.append(final)
    except BaseException:
        if final in placed:
            try:
                os.replace(final, result.path)  # keep the verified bytes so a retry costs nothing
            except OSError:
                final.unlink(missing_ok=True)
        if side in placed:
            side.unlink(missing_ok=True)
        tmp_side.unlink(missing_ok=True)
        raise
    return final


def commit_multi(db: Database, cfg: Config, package: str, version_code: int, stem: str, staging: Path,
                 results: list[PartResult], manifest: dict[str, Any], app_fields: dict[str, Any],
                 now: datetime) -> Path:
    final, _ = multi_paths(cfg, package, stem)
    if final.exists() or (final.parent / f"{stem}.json").exists():
        raise CollisionError(f"{final} already exists; refusing to overwrite")
    manifest = {**manifest, "stem": stem, "file": stem + "/"}
    for r in results:  # staging is invisible to readers, so renaming inside it is safe
        target = staging / r.name
        os.replace(r.path, target)
        r.path = target
    _write_json(staging / "manifest.json", manifest)
    base = next(r for r in results if r.role == "base")
    try:
        with db.transaction():
            db.insert_version({
                "package": package, "version_code": version_code, "size": sum(r.size for r in results),
                "sha256": base.sha256, "md5": base.md5 or None, "sha1": base.sha1,
                "signature": _signature_text(manifest.get("signatures", [])), "mirror": base.mirror_host,
                "path": rel_path(cfg, final) + "/", "downloaded_at": iso(now)})
            db.update_app(package, **app_fields)
            os.replace(staging, final)  # atomic directory rename
    except BaseException:
        if not staging.exists() and final.exists():  # rename happened but the commit did not: undo it
            try:
                os.replace(final, staging)
            except OSError:
                pass
        raise
    return final


# --------------------------------------------------------------------------- helpers shared by reconcile/consolidate


def _quarantine(cfg: Config, path: Path) -> Path:
    dest_dir = cfg.downloads_dir / "_orphans"
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / f"{path.parent.name}__{path.name}"
    n = 1
    while dest.exists():
        dest = dest_dir / f"{path.parent.name}__{n}__{path.name}"
        n += 1
    shutil.move(str(path), str(dest))
    return dest


def _all_prefix(cfg: Config) -> str:
    return cfg.all_dir.relative_to(cfg.downloads_dir).as_posix()


def _flat_candidates(name: str, is_dir: bool, package: str, version_code: int) -> list[str]:
    """Names a version may have inside the flat folder, in the order consolidate() tries them."""
    if is_dir or not name.lower().endswith(".apk"):
        stem, suffix = name, ""
    else:
        stem, suffix = name[:-4], name[-4:]
    return [name, f"{stem}__{package}{suffix}", f"{stem}__{package}_{version_code}{suffix}"]


def _multi_ok(folder: Path, parts: list[dict]) -> bool:
    return bool(parts) and all((folder / p["name"]).is_file() and (folder / p["name"]).stat().st_size == p["size"]
                               for p in parts)


def _row_files_ok(cfg: Config, row: Any) -> bool:
    path = cfg.downloads_dir / row["path"].rstrip("/")
    if row["path"].endswith("/"):
        rec = _load_json(path / "manifest.json") if path.is_dir() else None
        return bool(rec) and _multi_ok(path, rec.get("parts", []))
    return path.is_file() and path.stat().st_size == row["size"]


def _find_moved(cfg: Config, row: Any) -> str | None:
    """A row whose file is missing may simply have been moved into the flat folder (e.g. crash mid-consolidate)."""
    is_dir = row["path"].endswith("/")
    name = Path(row["path"].rstrip("/")).name
    for cand in _flat_candidates(name, is_dir, row["package"], row["version_code"]):
        p = cfg.all_dir / cand
        if is_dir and p.is_dir():
            rec = _load_json(p / "manifest.json")
            if rec and rec.get("versionCode") == row["version_code"] and _multi_ok(p, rec.get("parts", [])):
                return f"{_all_prefix(cfg)}/{cand}/"
        elif not is_dir and p.is_file() and p.stat().st_size == row["size"]:
            if not row["sha1"] or hash_file(p)[0] == row["sha1"]:
                return f"{_all_prefix(cfg)}/{cand}"
    return None


# --------------------------------------------------------------------------- reconcile


def reconcile(db: Database, cfg: Config, now: datetime | None = None, log: Callable[[str], None] = lambda m: None) -> dict[str, int]:
    if now is None:
        from db import utcnow
        now = utcnow()
    """Make DB and disk agree after a crash. Nothing is deleted silently; every fix is logged."""
    st = {"requeued_downloading": 0, "stale_part_removed": 0, "parts_removed": 0, "rows_dropped": 0, "missing_on_disk": 0, "relocated": 0, "adopted": 0,
          "orphans_moved": 0, "unreferenced_in_all": 0}
    st["requeued_downloading"] = db.reset_downloading()
    root = cfg.downloads_dir
    root.mkdir(parents=True, exist_ok=True)

    for p in list(root.rglob("*.part")):
        p.unlink(missing_ok=True)
        st["stale_part_removed"] += 1
        st["parts_removed"] += 1
    for p in list(root.rglob("*.partdir")):
        if p.is_dir():
            shutil.rmtree(p, ignore_errors=True)
            st["stale_part_removed"] += 1
        st["parts_removed"] += 1
    for p in list(root.rglob("*.json.tmp")):
        p.unlink(missing_ok=True)

    # 1. rows whose files are missing or the wrong size: relocate if they were moved, else drop + re-queue.
    for row in db.list_versions():
        if _row_files_ok(cfg, row):
            continue
        moved = _find_moved(cfg, row)
        if moved:
            db.update_version_path(row["package"], row["version_code"], moved)
            st["relocated"] += 1
            log(f"reconcile: {row['package']} {row['version_code']} was moved; DB path repaired -> {moved}")
            continue
        log(f"reconcile: DB row {row['package']} {row['version_code']} has missing/bad files; dropping row and re-queueing")
        path = root / row["path"].rstrip("/")
        if path.exists():
            _quarantine(cfg, path)
            st["orphans_moved"] += 1
        db.delete_version(row["package"], row["version_code"])
        db.add_anomaly(row["package"], row["version_code"], "reconcile_missing_files", row["path"], now)
        db.update_app(row["package"], status="queued", next_check=None, last_error="files missing after restart")
        st["rows_dropped"] += 1
        st["missing_on_disk"] += 1

    # 2. files on disk that have no DB row
    rows_by_pkg: dict[str, set[str]] = {}
    for row in db.list_versions():
        rows_by_pkg.setdefault(row["package"], set()).add(Path(row["path"].rstrip("/")).name)
    pkg_dirs = [p for p in sorted(root.iterdir()) if p.is_dir() and p != cfg.all_dir and p.name != "_orphans"]
    for pdir in pkg_dirs:
        claimed = set(rows_by_pkg.get(pdir.name, ()))
        for entry in sorted(pdir.iterdir()):
            if entry.is_file() and entry.name.endswith(".json") and not entry.name.endswith(".dlinfo.unsupported.json"):
                rec = _load_json(entry)
                if not _valid_record(rec, pdir.name):
                    _quarantine(cfg, entry)
                    st["orphans_moved"] += 1
                    log(f"reconcile: unreadable sidecar {entry} moved to _orphans")
                    continue
                claimed.add(rec["file"].rstrip("/"))
                if db.get_version(pdir.name, rec["versionCode"]):
                    continue  # healthy (its APK may have been moved to the flat folder)
                data = pdir / rec["file"]
                if data.is_file() and _adopt_single(db, cfg, rec, data, now, log):
                    st["adopted"] += 1
                else:
                    had_data = data.is_file()
                    if had_data:
                        _quarantine(cfg, data)
                    _quarantine(cfg, entry)
                    st["orphans_moved"] += 2 if had_data else 1
                    log(f"reconcile: sidecar {entry.name} has no verifiable data; moved to _orphans")
            elif entry.is_dir() and (entry / "manifest.json").is_file():
                rec = _load_json(entry / "manifest.json")
                if _valid_record(rec, pdir.name):
                    claimed.add(entry.name)
                    if db.get_version(pdir.name, rec["versionCode"]):
                        continue
                    if _adopt_multi(db, cfg, rec, entry, now, log):
                        st["adopted"] += 1
                        continue
                _quarantine(cfg, entry)
                st["orphans_moved"] += 1
                log(f"reconcile: unverifiable {entry} moved to _orphans")
        for entry in sorted(pdir.iterdir()):  # APKs that nothing (row or sidecar) vouches for
            if entry.is_file() and entry.suffix == ".apk" and entry.name not in claimed:
                _quarantine(cfg, entry)
                st["orphans_moved"] += 1
                log(f"reconcile: {entry} has no sidecar or DB row; moved to _orphans")

    if cfg.all_dir.is_dir():
        known = {Path(r["path"].rstrip("/")).name for r in db.list_versions() if r["path"].startswith(_all_prefix(cfg) + "/")}
        st["unreferenced_in_all"] = sum(1 for e in cfg.all_dir.iterdir() if e.name not in known)
        if st["unreferenced_in_all"]:
            log(f"reconcile: {st['unreferenced_in_all']} entries in {cfg.all_dir.name}/ are not in the database (left alone)")

    return st


def _valid_record(rec: dict | None, package: str) -> bool:
    return bool(rec) and rec.get("package") == package and isinstance(rec.get("versionCode"), int) \
        and isinstance(rec.get("file"), str) and bool(rec["file"])


def _ensure_app(db: Database, package: str, now: datetime) -> None:
    if db.get_app(package) is None:
        db.add_discovered([package], "reconcile", now)
    db.update_app(package, status="downloaded")


def _adopt_single(db: Database, cfg: Config, rec: dict, apk: Path, now: datetime, log: Callable[[str], None]) -> bool:
    try:
        sha1, sha256 = hash_file(apk)
        if apk.stat().st_size != rec["size"] or sha1 != rec["sha1"]:
            return False
        with db.transaction():
            db.insert_version({"package": rec["package"], "version_code": rec["versionCode"], "size": rec["size"],
                               "sha256": sha256, "sha1": sha1, "signature": _signature_text(rec.get("signatures", [])),
                               "mirror": rec.get("mirror", ""), "path": rel_path(cfg, apk),
                               "downloaded_at": rec.get("downloaded_at", iso(now))})
            _ensure_app(db, rec["package"], now)
        log(f"reconcile: adopted {rec['package']} {rec['versionCode']} (renamed but not committed before the crash)")
        return True
    except (KeyError, OSError):
        return False


def _adopt_multi(db: Database, cfg: Config, rec: dict, folder: Path, now: datetime, log: Callable[[str], None]) -> bool:
    try:
        total = 0
        base_sha1 = base_sha256 = ""
        for part in rec["parts"]:
            f = folder / part["name"]
            sha1, sha256 = hash_file(f)
            if f.stat().st_size != part["size"] or sha1 != part["sha1"]:
                return False
            total += part["size"]
            if part["role"] == "base":
                base_sha1, base_sha256 = sha1, sha256
        with db.transaction():
            db.insert_version({"package": rec["package"], "version_code": rec["versionCode"], "size": total,
                               "sha256": base_sha256, "sha1": base_sha1,
                               "signature": _signature_text(rec.get("signatures", [])), "mirror": rec.get("mirror", ""),
                               "path": rel_path(cfg, folder), "downloaded_at": rec.get("downloaded_at", iso(now))})
            _ensure_app(db, rec["package"], now)
        log(f"reconcile: adopted {rec['package']} {rec['versionCode']} (multi-part)")
        return True
    except (KeyError, OSError):
        return False


# --------------------------------------------------------------------------- consolidate


def consolidate(db: Database, cfg: Config, *, dry_run: bool = False,
                log: Callable[[str], None] = lambda m: None) -> dict[str, int]:
    """Cut every downloaded APK (or multi-part version folder) out of its package folder into the flat folder.

    * The DB path of each version is updated in the same transaction as the move, so the skip rule keeps working.
    * Sidecar .json files stay in the package folders (they are the metadata); only the APKs move.
    * A name already taken in the flat folder gets "__<package>" (then "__<package>_<versionCode>") appended.
    * Safe to re-run; versions already in the flat folder are left alone. Newer downloads land in their package
      folder as usual and are picked up by the next run.
    """
    st = {"moved": 0, "already_in_flat": 0, "renamed_for_collision": 0, "missing": 0, "failed": 0}
    prefix = _all_prefix(cfg)
    root = cfg.downloads_dir
    for row in db.list_versions():
        rel = row["path"]
        if rel.startswith(prefix + "/"):
            st["already_in_flat"] += 1
            continue
        src = root / rel.rstrip("/")
        if not src.exists():
            log(f"consolidate: {rel} is missing on disk; skipped (run `reconcile`)")
            st["missing"] += 1
            continue
        is_dir = rel.endswith("/")
        chosen = None
        for i, cand in enumerate(_flat_candidates(src.name, is_dir, row["package"], row["version_code"])):
            if not (cfg.all_dir / cand).exists():
                chosen = (i, cand)
                break
        if chosen is None:
            log(f"consolidate: no free name in {prefix}/ for {rel}; skipped")
            st["failed"] += 1
            continue
        i, cand = chosen
        new_rel = f"{prefix}/{cand}" + ("/" if is_dir else "")
        if dry_run:
            log(f"consolidate (dry run): {rel} -> {new_rel}")
        else:
            cfg.all_dir.mkdir(parents=True, exist_ok=True)
            try:
                with db.transaction():
                    db.update_version_path(row["package"], row["version_code"], new_rel)
                    shutil.move(str(src), str(cfg.all_dir / cand))  # os.rename (atomic) when on one volume
            except (OSError, shutil.Error) as exc:
                log(f"consolidate: could not move {rel}: {exc}")
                st["failed"] += 1
                continue
            try:
                src.parent.rmdir()  # only succeeds when the package folder is now empty
            except OSError:
                pass
        st["moved"] += 1
        if i:
            st["renamed_for_collision"] += 1
    return st
