#!/usr/bin/env bash
# Lead Hunter: разбор очереди лидов → first_touch ЛС.
# Host cron is UTC; fire during UTC 01–12 (= Asia/Makassar 09–20).
# Script also guards local work hours + flock.
#
# Example crontab:
#   15,45 1-12 * * * TZ=Asia/Makassar /home/tovgrishkoff/PIAR/telegram_promotion_system_bali/scripts/leadhunter_outreach_send.sh

set -euo pipefail
export TZ="${TZ:-Asia/Makassar}"

ROOT="/home/tovgrishkoff/PIAR/telegram_promotion_system_bali"
cd "$ROOT"
PY="$ROOT/.venv/bin/python3"
LOG="$ROOT/logs/leadhunter_outreach_send.log"
FLAG="$ROOT/config/EMERGENCY_FARM_FREEZE.flag"
# Soft: config still caps max_dm_per_run / per-account daily
# Load: default 4/run (~6 runs → ~24/day); override with SEND_LIMIT=N
LIMIT="${SEND_LIMIT:-4}"

mkdir -p "$ROOT/logs"

# EMERGENCY 2026-12-11: hard stop while freeze flag exists
if [[ -f "$FLAG" ]] && grep -q '^ENABLED=1' "$FLAG"; then
  echo "$(date -Is) EMERGENCY_FARM_FREEZE: skip send" >>"$LOG"
  exit 0
fi

hour="$(date +%H)"
hour=$((10#$hour))
if (( hour < 9 || hour >= 21 )); then
  exit 0
fi

# Lock is inside leadhunter_outreach.py (outreach_run_lock) so manual
# `python … send --live` cannot race this cron wrapper.
{
  echo "===== LH SEND $(date) ====="
  "$PY" scripts/leadhunter_outreach.py send --live --limit "$LIMIT"
  echo "===== DONE $(date) ====="
} >>"$LOG" 2>&1
