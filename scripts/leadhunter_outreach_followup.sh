#!/usr/bin/env bash
# Lead Hunter AI-диалог: если человек ответил — живой ответ + прогрев к боту.
# Host cron is UTC; fire during UTC 01–12 (= Asia/Makassar 09–20).
#   */30 1-12 * * * TZ=Asia/Makassar .../leadhunter_outreach_followup.sh

set -euo pipefail
export TZ="${TZ:-Asia/Makassar}"

ROOT="/home/tovgrishkoff/PIAR/telegram_promotion_system_bali"
cd "$ROOT"
PY="$ROOT/.venv/bin/python3"
LOG="$ROOT/logs/leadhunter_outreach_followup.log"
FLAG="$ROOT/config/EMERGENCY_FARM_FREEZE.flag"
LIMIT="${FOLLOWUP_LIMIT:-10}"

mkdir -p "$ROOT/logs"

# EMERGENCY 2026-12-11: hard stop while freeze flag exists (Kevin PeerFlood from 30m dialog spam)
if [[ -f "$FLAG" ]] && grep -q '^ENABLED=1' "$FLAG"; then
  echo "$(date -Is) EMERGENCY_FARM_FREEZE: skip followup" >>"$LOG"
  exit 0
fi

hour="$(date +%H)"
hour=$((10#$hour))
if (( hour < 9 || hour >= 21 )); then
  exit 0
fi

# Lock is inside leadhunter_outreach.py (outreach_run_lock).
{
  echo "===== LH AI DIALOG $(date) ====="
  "$PY" scripts/leadhunter_outreach.py followup --live --limit "$LIMIT"
  echo "===== DONE $(date) ====="
} >>"$LOG" 2>&1
