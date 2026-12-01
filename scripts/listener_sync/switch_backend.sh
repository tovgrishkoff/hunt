#!/usr/bin/env bash
# Switch the Lead Hunter monitor between listener-state backends.
#
#   switch_backend.sh postgres        monitor reads/writes chats in Postgres (+ JSON mirror)
#   switch_backend.sh json            back to JSON only (fast rollback, same code)
#   switch_backend.sh restore DIR     restore user_monitor_bot.py + docker-compose.yml
#                                     + .env.monitor.docker from a backup DIR
#
# Each mode recreates only bali-user-monitor (~3 min until listeners are back).
set -euo pipefail

MVP_DIR=/home/tovgrishkoff/mvp2105
MON_ENV="$MVP_DIR/.env.monitor.docker"
SYNC_ENV="$MVP_DIR/scripts/listener_sync/.env"
WAIT_SEC=420

set_kv() {
  local file="$1" key="$2" value="$3"
  if grep -q "^${key}=" "$file"; then
    sed -i "s|^${key}=.*|${key}=${value}|" "$file"
  else
    printf '%s=%s\n' "$key" "$value" >> "$file"
  fi
}

recreate_and_wait() {
  local since
  since="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
  (cd "$MVP_DIR" && docker-compose up -d --no-deps user-monitor)
  echo "waiting for ingress workers (up to ${WAIT_SEC}s)..."
  for _ in $(seq 1 $((WAIT_SEC / 10))); do
    sleep 10
    if docker logs --since "$since" bali-user-monitor 2>&1 | grep -q 'Ingress worker#1 started'; then
      docker logs --since "$since" bali-user-monitor 2>&1 \
        | grep -E 'Listener state backend|ListenerStatePG|Total live listeners|Chat partition done|Ingress worker#1' \
        | cut -c1-200
      echo "monitor is listening"
      return 0
    fi
    if ! docker ps --format '{{.Names}}' | grep -qx bali-user-monitor; then
      echo "bali-user-monitor is not running" >&2
      docker logs --tail 40 bali-user-monitor >&2 || true
      return 1
    fi
  done
  echo "timeout: workers did not start, check: docker logs bali-user-monitor" >&2
  return 1
}

case "${1:-}" in
  postgres)
    set_kv "$MON_ENV" LISTENER_STATE_BACKEND postgres
    set_kv "$SYNC_ENV" LISTENER_SYNC_CHATS 0
    recreate_and_wait
    ;;
  json)
    set_kv "$MON_ENV" LISTENER_STATE_BACKEND json
    set_kv "$SYNC_ENV" LISTENER_SYNC_CHATS 1
    recreate_and_wait
    ;;
  restore)
    DIR="${2:?usage: switch_backend.sh restore BACKUP_DIR}"
    cp -p "$DIR/user_monitor_bot.py" "$MVP_DIR/backup_working_version/user_monitor_bot.py"
    cp -p "$DIR/docker-compose.yml" "$MVP_DIR/docker-compose.yml"
    cp -p "$DIR/.env.monitor.docker" "$MON_ENV"
    set_kv "$SYNC_ENV" LISTENER_SYNC_CHATS 1
    recreate_and_wait
    ;;
  *)
    echo "usage: $0 postgres|json|restore BACKUP_DIR" >&2
    exit 2
    ;;
esac
