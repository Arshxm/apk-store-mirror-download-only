"""config.yaml loading and validation for Cafe Bazaar mirror.

Every key has a conservative default; unknown keys are rejected so typos show up immediately.
Paths are resolved relative to the folder containing the config file.
"""
from __future__ import annotations

import copy
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import naming
from stores import bazaar_api as bz

VALID_STORES = ("bazaar",)

DEFAULTS: dict[str, Any] = {
    "store": "bazaar",
    "api_base_url": "",           # empty = store default (only override for tests / local stand-ins)
    "user_agent": "APKMirror/0.1 (research mirror; contact: you@example.com)",
    "profile": {"sdk": 33, "cpu": bz.DEFAULT_CPU},  # Cafe Bazaar device profile
    "paths": {
        "downloads": "downloads",
        "db": "mirror.db",
        "seeds": "seeds.txt",
        "logs": "logs",
        "raw_details": "raw_details",
        "all_folder": "all",
    },
    "naming": {
        "pattern": "{app_name}_{version_name}",  # {app_name} {version_name} {version_code} {package}
        "app_name_max_length": 60,
        "ascii_only": False,
    },
    "rate": {
        "requests_per_second": 1.0,
        "jitter": 0.3,
        "max_backoff_seconds": 300,
    },
    "download": {
        "retries_per_mirror": 3,
        "backoff_base_seconds": 2.0,
        "chunk_kb": 256,
        "connect_timeout_seconds": 10,
        "read_timeout_seconds": 60,
    },
    "min_free_space_gb": 5.0,
    "store_raw_details": False,
    "download_enabled": True,  # false = discovery/metadata only
    "recheck": {
        "base_interval_hours": 24,
        "growth": 2.0,
        "max_interval_days": 30,
        "unavailable_interval_days": 7,
        "failure_base_minutes": 15,
        "failure_max_hours": 24,
        "share": 0.2,
    },
    "summary_interval_seconds": 300,
}


class ConfigError(ValueError):
    pass


@dataclass
class Config:
    store: str
    api_base_url: str
    user_agent: str
    sdk: int
    cpu: str
    base_dir: Path
    downloads_dir: Path
    db_path: Path
    seeds_path: Path
    log_dir: Path
    raw_dir: Path
    all_dir: Path
    name_pattern: str
    name_max_len: int
    name_ascii_only: bool
    rps: float
    jitter: float
    max_backoff_s: float
    retries_per_mirror: int
    backoff_base_s: float
    chunk_bytes: int
    connect_timeout: float
    read_timeout: float
    min_free_gb: float
    store_raw_details: bool
    download_enabled: bool
    recheck_base_h: float
    recheck_growth: float
    recheck_max_days: float
    unavailable_days: float
    failure_base_min: float
    failure_max_h: float
    recheck_share: float
    summary_interval_s: float

    @property
    def profile(self) -> bz.Profile:
        return bz.Profile(sdk=self.sdk, cpu=self.cpu)


def _merge(base: dict, over: dict, path: str = "") -> dict:
    out = copy.deepcopy(base)
    for k, v in over.items():
        if k not in base:
            raise ConfigError(f"unknown config key: {path}{k}")
        if isinstance(base[k], dict):
            if not isinstance(v, dict):
                raise ConfigError(f"config key {path}{k} must be a mapping")
            out[k] = _merge(base[k], v, f"{path}{k}.")
        else:
            out[k] = copy.deepcopy(v)
    return out


def from_dict(raw: dict[str, Any], base_dir: Path) -> Config:
    c = _merge(DEFAULTS, raw or {})

    store = str(c["store"]).strip().lower()
    if store not in VALID_STORES:
        raise ConfigError(f"store must be one of {VALID_STORES}, got {store!r}")

    def p(x: str) -> Path:
        q = Path(x)
        return q if q.is_absolute() else (base_dir / q)

    if not (0 < float(c["rate"]["requests_per_second"]) <= 20):
        raise ConfigError("rate.requests_per_second must be in (0, 20]")
    folder = str(c["paths"]["all_folder"])
    if not folder or "." in folder or "/" in folder or "\\" in folder or folder.startswith("_"):
        raise ConfigError("paths.all_folder must be a plain folder name without dots or slashes (e.g. 'all')")
    naming.validate_pattern(str(c["naming"]["pattern"]))

    api_base_url = str(c["api_base_url"]).strip() or bz.DEFAULT_BASE_URL
    user_agent = str(c["user_agent"]).strip()

    return Config(
        store=store,
        api_base_url=api_base_url,
        user_agent=user_agent,
        sdk=int(c["profile"]["sdk"]),
        cpu=str(c["profile"]["cpu"]),
        base_dir=base_dir,
        downloads_dir=p(c["paths"]["downloads"]),
        db_path=p(c["paths"]["db"]),
        seeds_path=p(c["paths"]["seeds"]),
        log_dir=p(c["paths"]["logs"]),
        raw_dir=p(c["paths"]["raw_details"]),
        all_dir=(p(c["paths"]["downloads"]) / folder),
        name_pattern=str(c["naming"]["pattern"]),
        name_max_len=int(c["naming"]["app_name_max_length"]),
        name_ascii_only=bool(c["naming"]["ascii_only"]),
        rps=float(c["rate"]["requests_per_second"]),
        jitter=float(c["rate"]["jitter"]),
        max_backoff_s=float(c["rate"]["max_backoff_seconds"]),
        retries_per_mirror=int(c["download"]["retries_per_mirror"]),
        backoff_base_s=float(c["download"]["backoff_base_seconds"]),
        chunk_bytes=int(c["download"]["chunk_kb"]) * 1024,
        connect_timeout=float(c["download"]["connect_timeout_seconds"]),
        read_timeout=float(c["download"]["read_timeout_seconds"]),
        min_free_gb=float(c["min_free_space_gb"]),
        store_raw_details=bool(c["store_raw_details"]),
        download_enabled=bool(c["download_enabled"]),
        recheck_base_h=float(c["recheck"]["base_interval_hours"]),
        recheck_growth=float(c["recheck"]["growth"]),
        recheck_max_days=float(c["recheck"]["max_interval_days"]),
        unavailable_days=float(c["recheck"]["unavailable_interval_days"]),
        failure_base_min=float(c["recheck"]["failure_base_minutes"]),
        failure_max_h=float(c["recheck"]["failure_max_hours"]),
        recheck_share=float(c["recheck"]["share"]),
        summary_interval_s=float(c["summary_interval_seconds"]),
    )


def load_config(path: str | Path | None = None) -> Config:
    if path is None:
        return from_dict({}, Path.cwd())
    p = Path(path).resolve()
    if not p.is_file():
        raise ConfigError(f"config file not found: {p}")
    try:
        import yaml
    except ImportError as exc:  # pragma: no cover
        raise SystemExit("PyYAML is required for config.yaml: py -3 -m pip install pyyaml") from exc
    raw = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
    if not isinstance(raw, dict):
        raise ConfigError("config.yaml must contain a mapping at the top level")
    return from_dict(raw, p.parent)
