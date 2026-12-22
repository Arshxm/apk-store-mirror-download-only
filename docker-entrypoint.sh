#!/bin/sh
# First start: create config.yaml and seeds.txt in /data, fix ownership, then run the mirror.
set -eu
APP_DIR="${APP_DIR:-/app}"
DATA_DIR="${DATA_DIR:-/data}"
STATE_DIR="${STATE_DIR:-/state}"
PUID="${PUID:-1000}"
PGID="${PGID:-1000}"

mkdir -p "$DATA_DIR" "$STATE_DIR"
as_user() {
  if [ "$(id -u)" = "0" ] && [ "$PUID" != "0" ]; then
    setpriv --reuid="$PUID" --regid="$PGID" --clear-groups "$@"
  else
    "$@"
  fi
}
if [ "$(id -u)" = "0" ] && [ "$PUID" != "0" ]; then
  chown "$PUID:$PGID" "$DATA_DIR" 2>/dev/null || true
  chown -R "$PUID:$PGID" "$STATE_DIR" 2>/dev/null || true
fi
if [ ! -f "$DATA_DIR/config.yaml" ]; then
  as_user cp "$APP_DIR/docker/config.docker.yaml" "$DATA_DIR/config.yaml"
  echo "Created $DATA_DIR/config.yaml - review store, user_agent, and paths, then restart."
fi
if [ ! -f "$DATA_DIR/seeds.txt" ]; then
  as_user cp "$APP_DIR/seeds.txt" "$DATA_DIR/seeds.txt"
fi
exec sh "$APP_DIR/docker/mirror-cli" "$@"
