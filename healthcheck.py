"""Docker health check: healthy while heartbeat.txt (written by the engine every <=30 s, also during downloads)
is fresh. HEALTH_MAX_AGE_SECONDS (default 1800) is deliberately generous: a long API backoff or a slow 1 GB
download must not look like a hang."""
import os
import sys
import time
from pathlib import Path

DATA_DIR = os.environ.get("DATA_DIR", "/data")
MAX_AGE = float(os.environ.get("HEALTH_MAX_AGE_SECONDS", "1800"))


def heartbeat_path() -> Path:
    try:
        from config import load_config
        return load_config(os.environ.get("CONFIG", f"{DATA_DIR}/config.yaml")).log_dir / "heartbeat.txt"
    except Exception:  # config unreadable: fall back to the default location
        return Path(DATA_DIR) / "logs" / "heartbeat.txt"


def main() -> int:
    p = heartbeat_path()
    try:
        age = time.time() - p.stat().st_mtime
    except OSError:
        print(f"unhealthy: {p} does not exist")
        return 1
    if age > MAX_AGE:
        print(f"unhealthy: heartbeat is {age:.0f}s old (limit {MAX_AGE:.0f}s)")
        return 1
    print(f"healthy: heartbeat {age:.0f}s old")
    return 0


if __name__ == "__main__":
    sys.exit(main())
