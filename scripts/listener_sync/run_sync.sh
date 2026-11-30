#!/usr/bin/env bash
# Cron entry point: one-way JSON -> Postgres sync of Lead Hunter listener state.
set -euo pipefail

MVP_DIR="$(cd "$(dirname "$0")/../.." && pwd)"
LOCK_FILE="/tmp/listener_sync.lock"

cd "$MVP_DIR"
exec /usr/bin/flock -n "$LOCK_FILE" \
  scripts/listener_sync/.venv/bin/python -m scripts.listener_sync.sync "$@"
