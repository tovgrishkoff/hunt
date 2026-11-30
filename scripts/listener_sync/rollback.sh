#!/usr/bin/env bash
# Undo the listener_sync rollout. The monitor never depends on these objects,
# so this does not touch bali-user-monitor or its JSON files.
#
#   rollback.sh                 drop cron entry + monitoring schema
#   rollback.sh --restore-db DIR  additionally restore bali_bot from DIR/bali_bot.dump
#   rollback.sh --ops-admin DIR   additionally restart Ops Admin from the tagged image in DIR
set -euo pipefail

RESTORE_DIR=""
OPS_DIR=""
while [[ $# -gt 0 ]]; do
  case "$1" in
    --restore-db) RESTORE_DIR="$2"; shift 2 ;;
    --ops-admin) OPS_DIR="$2"; shift 2 ;;
    *) echo "unknown arg: $1" >&2; exit 2 ;;
  esac
done

echo "[1/3] removing listener_sync cron entry"
crontab -l 2>/dev/null | grep -v 'scripts/listener_sync/run_sync.sh' | crontab -

echo "[2/3] dropping schema monitoring"
docker exec bali-postgres psql -U grishkoff -d bali_bot -v ON_ERROR_STOP=1 \
  -c "DROP SCHEMA IF EXISTS monitoring CASCADE;"

if [[ -n "$RESTORE_DIR" ]]; then
  echo "[3/3] restoring bali_bot from $RESTORE_DIR/bali_bot.dump"
  docker exec -i bali-postgres pg_restore -U grishkoff -d bali_bot --clean --if-exists \
    < "$RESTORE_DIR/bali_bot.dump"
fi

if [[ -n "$OPS_DIR" ]]; then
  TAG="$(cat "$OPS_DIR/ops_admin_image_tag.txt")"
  echo "recreating internal-ops-admin from $TAG"
  /home/tovgrishkoff/internal-ops-admin/scripts/run_container.sh "$TAG"
fi

echo "done"
