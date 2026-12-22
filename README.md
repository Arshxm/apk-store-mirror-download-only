# apk-store-mirror

Unattended Python 3.11+ downloader and mirror for free Android APKs from Cafe Bazaar. It discovers packages from related-app recommendations, stores state in SQLite WAL (`mirror.db`), writes crash-safe per-version files and metadata sidecars, and never re-downloads a `(package, versionCode)` already recorded in the database.

## Features

- Decoupled discovery/check and download loop backed by SQLite WAL (`apps`, `versions`, and `anomalies` tables).
- Version skip rule: checks `(package, version_code)` in `versions` before requesting download links; if a known version's size, signature, or SHA-1 hash changes on the server, logs and records an anomaly without silently re-downloading.
- Resumable HTTP `Range` downloads with per-mirror retries, exponential backoff, fallback across CDN mirrors, and size + SHA-1 verification.
- Multi-part support: stores split APKs and additional files in a per-version folder with `manifest.json`.
- Crash-safe atomic commits, startup `reconcile` (re-queues interrupted downloads, removes stale `.part`/`.partdir` files, relocates moved files, adopts valid uncommitted files, quarantines untrusted files to `downloads/_orphans/`), and `consolidate` (moves downloaded APKs/folders into `downloads/all/` while keeping `.json` sidecars in package folders).
- Single-instance lock (`logs/mirror.lock`), `logs/heartbeat.txt` for Docker health checks, periodic `SUMMARY` logs, `status.txt`, and a watchdog thread.

## Quick Start (Windows cmd)

```cmd
py -3 -m pip install -r requirements.txt
copy config.example.yaml config.yaml
```

Edit `config.yaml` (set `user_agent` contact, `seeds.txt`, and paths), then run:

```cmd
py -3 mirror.py run --max-downloads 5
py -3 mirror.py stats
py -3 mirror.py add com.example.app
py -3 mirror.py reconcile
py -3 mirror.py consolidate --dry-run
```

## Quick Start (Docker)

```sh
docker compose up -d --build
docker compose exec mirror mirror stats
docker compose logs -f
```

On first start, the container copies `docker/config.docker.yaml` to `./data/config.yaml` and `seeds.txt` to `./data/seeds.txt`. Edit `./data/config.yaml` and restart with `docker compose restart`. SQLite state is stored in the `mirror-state` volume at `/state/mirror.db`; downloads and logs live under `./data`.

## Configuration Keys (`config.example.yaml`)

Unknown keys in `config.yaml` are rejected with a `ConfigError`. Only `store: "bazaar"` is supported.

| Key | Default | Description |
| --- | --- | --- |
| `store` | `"bazaar"` | Store backend (must be `"bazaar"`) |
| `api_base_url` | `""` | Override API base URL (empty uses the Cafe Bazaar default) |
| `user_agent` | `APKMirror/0.1 (... contact: you@example.com)` | HTTP `User-Agent` |
| `profile.sdk` / `profile.cpu` | `33` / `"arm64-v8a,armeabi-v7a,armeabi"` | Cafe Bazaar device profile |
| `paths.*` | see `config.example.yaml` | Paths resolved relative to `config.yaml` directory |
| `naming.pattern` | `"{app_name}_{version_name}"` | Placeholders: `{app_name}`, `{version_name}`, `{version_code}`, `{package}` |
| `naming.app_name_max_length` | `60` | Maximum rendered app name length |
| `naming.ascii_only` | `false` | Strip non-ASCII characters from file names |
| `rate.requests_per_second` | `1.0` | Global API rate limit in `(0, 20]` |
| `rate.jitter` / `rate.max_backoff_seconds` | `0.3` / `300` | Request jitter and max backoff on 429/5xx/network errors |
| `download.*` | see `config.example.yaml` | Per-mirror retries, backoff, chunk size, timeouts |
| `min_free_space_gb` | `5.0` | Free disk space reserve that pauses downloads when low |
| `store_raw_details` | `false` | Save raw details JSON responses under `paths.raw_details` |
| `download_enabled` | `true` | Set `false` for discovery/metadata checking only |
| `recheck.*` | see `config.example.yaml` | Exponential recheck and failure backoff intervals |
| `summary_interval_seconds` | `300` | Interval in seconds between `SUMMARY` log lines |

Downloads are never deleted automatically. Managing disk space is the user's responsibility; `min_free_space_gb` only pauses new downloads when free space drops below the configured reserve plus expected file size.

## Project Layout

```text
README.md               LICENSE                 .gitignore
.gitattributes          .dockerignore           requirements.txt
config.example.yaml     seeds.txt               Dockerfile
docker-compose.yml      docker-entrypoint.sh    docker/
config.py               db.py                   downloader.py
engine.py               healthcheck.py          mirror.py
naming.py               storage.py              stores/
tests/
```

## Running Tests

All unit tests run offline using local HTTP mock servers and synthetic fixtures:

```cmd
py -3 -m pip install -r requirements.txt
py -3 -m unittest discover -s tests -t .
```

## Technical Limitations

Based on the current implementation and test suite:

- **Undocumented REST API**: The Cafe Bazaar client targets an undocumented private HTTP API (`https://api.cafebazaar.ir/rest-v1/process/`), which may change, break, or be disallowed at any time without notice.
- **Paid-app price parsing (`stores/bazaar_api.py`)**: Price parsing handles int, float, string, and dict shapes defensively because test fixtures only exercise integer `0` and positive integer prices.
- **Additional non-APK assets (`stores/bazaar_api.py`)**: Unrecognized `additionalFiles` shapes raise `UnsupportedShape` and write a diagnostic `*.dlinfo.unsupported.json` file; real-world handling beyond `fullPathUrls` shapes is unverified.
- **Server rate limits**: Server-side HTTP 429 thresholds are undocumented and unverified; the default `1.0` rps is conservative.
- **Docker**: Container definitions target Linux hosts and were not built or executed in an environment without Docker installed.

## Responsible Use

- Use this software only where Cafe Bazaar's terms of service and applicable laws permit.
- Respect server rate limits; keep `rate.requests_per_second` conservative and do not attempt to bypass throttling or access controls.
- Do not redistribute downloaded APKs or other copyrighted application files.
- The Cafe Bazaar API client relies on an undocumented private HTTP API that may change, break, or be disallowed by the store operator at any time.
- The user is solely responsible for how this software is operated and for managing local disk usage (downloads are never deleted automatically).
