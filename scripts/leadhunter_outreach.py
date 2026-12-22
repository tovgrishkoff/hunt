#!/usr/bin/env python3
"""Lead Hunter → безопасные ЛС (прогрев 1/день).

Команды:
  python3 scripts/leadhunter_outreach.py ingest
  python3 scripts/leadhunter_outreach.py plan [--limit N]
  python3 scripts/leadhunter_outreach.py send [--live] [--limit N]
  python3 scripts/leadhunter_outreach.py followup [--live] [--limit N]
  python3 scripts/leadhunter_outreach.py status

Первый контакт: конкретный запрос человека, без ссылки на бота.
После ответа: сначала квалификация, сервис рекомендуем только если запрос подходит.

Базовые правила:
  - получатели: monitoring и/или manual @username
  - не писать повторно тем, кому уже писали (окно months)
  - send/followup: эксклюзивный flock в Python (/tmp/leadhunter_outreach_*.lock)
  - перед send_message: claim контакта в state (in_flight), чтобы не слать два варианта одному
  - пропускать давно не заходивших
  - паузы с полом min_delay_floor_sec
  - только в рабочие часы timezone
  - {имя} в тексте
  - PeerFlood/ban: writer → join+сторис; пауза с backoff (48h → … → max 7d)
  - после успешного DM: MIX-ROTATION → join+сторис на rest_hours, потом снова в рассылку
  - followup по диалогу можно оставить во время mix-rest (см. mix_rotation.allow_followup)
  - после until паузы: AUTO-RESTORE → убрать из join_accounts, снова в строй writers
  - повторный flood до снятия/сразу после → страйк++; успешный DM сбрасывает страйки
  - текущий run стоп + farm cool-down (recovery.halt_hours_on_complaint)
  - полный halt только если живых writers не осталось
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import fcntl
import json
import logging
import os
import random
import re
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple
from urllib.parse import urlparse

from dotenv import load_dotenv
from telethon import TelegramClient
from telethon.errors import (
    FloodWaitError,
    PeerFloodError,
    UserPrivacyRestrictedError,
    UserBannedInChannelError,
    InputUserDeactivatedError,
    UsernameNotOccupiedError,
    UsernameInvalidError,
)
from telethon.sessions import StringSession
from telethon.tl.types import (
    User,
    UserStatusOffline,
)

PROJECT_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_CFG = PROJECT_ROOT / "config" / "leadhunter_outreach.json"
load_dotenv(PROJECT_ROOT / ".env")

sys.path.insert(0, str(PROJECT_ROOT / "scripts"))
from leadhunter_dialog_ai import (  # noqa: E402
    dialog_cfg,
    dialog_next_action,
    gender_copy_tokens,
    generate_reply,
    is_closed_reply,
    is_opt_out,
    resolve_offer,
    resolve_speaker_gender,
    scripted_dialog_reply,
    text_contains_offer_link,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s",
)
logger = logging.getLogger("leadhunter_outreach")

TERMINAL_DIALOG_STAGES = {
    "won",
    "opt_out",
    "closed",
    "privacy",
    "dead_peer",
    "error_stop",
    "peer_is_bot",
}
ACTIVE_DIALOG_STAGES = {
    None,
    "first_touch",
    "dialog",
    "soft_offer",
    "followup_sent",
}

# Автоответы / меню других ботов в ЛС — не продолжаем диалог.
BOT_INBOUND_RE = re.compile(
    r"("
    r"я\s+(?:бот|robot)|i(?:'m|\s+am)\s+a\s+bot|this\s+is\s+(?:a\s+)?bot|"
    r"botfather|/start\b|нажмите\s+/start|press\s+/start|отправьте\s+/start|"
    r"выберите\s+(?:пункт|команду|действие|из\s+меню)|choose\s+(?:an?\s+)?option|"
    r"главное\s+меню|main\s+menu|inline\s+режим|inline\s+mode|"
    r"автоответ|automatic(?:ally)?\s+reply|autoresponder|"
    r"unsupported\s+(?:message|command)|команда\s+не\s+найдена|"
    r"для\s+начала\s+(?:работы\s+)?нажмите|welcome\s+to\s+.{0,40}bot|"
    r"🤖"
    r")",
    re.IGNORECASE,
)


def _nudge_cfg(cfg: Dict[str, Any]) -> Dict[str, Any]:
    return dict((dialog_cfg(cfg).get("soft_offer_nudge") or {}))


def _daily_nudge_count(state: Dict[str, Any], session: str) -> int:
    day = _day_key()
    return int((((state.get("daily_nudges") or {}).get(day) or {}).get(session) or 0))


def _bump_daily_nudge(state: Dict[str, Any], session: str) -> None:
    day = _day_key()
    bucket = state.setdefault("daily_nudges", {}).setdefault(day, {})
    bucket[session] = int(bucket.get(session) or 0) + 1


def _soft_offer_nudge_text(cfg: Dict[str, Any], lead: Dict[str, Any]) -> Tuple[str, Dict[str, Any]]:
    """One gentle closing pitch — short, no pressure, one link."""
    offer = resolve_offer(cfg, lead)
    if offer["track"] == "jayshambo":
        text = (
            "Если тема ещё жива — вот программа под такой запрос: "
            f"{offer['url']}\n"
            "Если уже не нужно — просто не отвечай, больше не напомню."
        )
    else:
        text = (
            "Если ещё ловите такие заявки — можно не сидеть во всех чатах вручную: "
            f"{offer['url']}\n"
            "Если не актуально — ок, больше не напишу."
        )
    meta = {
        "contains_bot_link": True,
        "contains_offer_link": True,
        "offer_track": offer["track"],
        "offer_url": offer["url"],
        "nudge": True,
        "template": "soft_offer_nudge",
    }
    return text, meta


def _nudge_eligible(
    cfg: Dict[str, Any],
    state: Dict[str, Any],
    row: Dict[str, Any],
    *,
    nudges_this_run: int,
) -> bool:
    ncfg = _nudge_cfg(cfg)
    if not ncfg.get("enabled", False):
        return False
    if nudges_this_run >= int(ncfg.get("max_per_run") or 2):
        return False
    if str(row.get("stage") or "") != str(ncfg.get("require_stage") or "dialog"):
        return False
    if row.get("offer_link_sent") or row.get("bot_link_sent"):
        return False
    if int(row.get("offer_nudge_count") or 0) >= int(ncfg.get("max_per_dialog") or 1):
        return False
    if int(row.get("dialog_replies") or 0) < 1:
        return False
    if ncfg.get("require_prior_inbound", True) and not row.get("last_inbound_at"):
        return False
    lead = dict(row.get("lead") or {})
    uname = lead.get("sender_username")
    if not uname:
        key = str(row.get("contact_key") or "")
        if key.startswith("user:"):
            uname = key.split(":", 1)[1]
    if _username_looks_like_bot(cfg, uname):
        return False

    writer = str(row.get("writer") or "")
    if not writer or _blocks_followup(cfg, state, writer):
        return False
    if _daily_nudge_count(state, writer) >= int(ncfg.get("max_per_day_per_account") or 1):
        return False

    first_touch_at = _parse_ts(row.get("at"))
    last_out = _parse_ts(row.get("last_outbound_at") or row.get("followup_sent_at"))
    now = _now()
    max_days = float(ncfg.get("max_days_since_first_touch") or 10)
    min_hours = float(ncfg.get("min_hours_since_outbound") or 48)
    if not first_touch_at or (now - first_touch_at).total_seconds() > max_days * 86400:
        return False
    if not last_out or (now - last_out).total_seconds() < min_hours * 3600:
        return False
    return True


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _tzinfo(cfg: Dict[str, Any]) -> timezone:
    # Asia/Makassar = UTC+8 fixed; keep stdlib-only.
    name = str(cfg.get("timezone") or "Asia/Makassar")
    if name in {"Asia/Makassar", "Asia/Singapore", "Asia/Hong_Kong"}:
        return timezone(timedelta(hours=8))
    if name in {"Asia/Kolkata", "Asia/Calcutta"}:
        return timezone(timedelta(hours=5, minutes=30))
    return timezone(timedelta(hours=8))


def _rules(cfg: Dict[str, Any]) -> Dict[str, Any]:
    return cfg.get("rules") or {}


def _within_work_hours(cfg: Dict[str, Any], when: Optional[datetime] = None) -> bool:
    rules = _rules(cfg)
    wh = rules.get("work_hours") or {}
    if not wh.get("enabled", True):
        return True
    when = when or _now()
    local = when.astimezone(_tzinfo(cfg))
    start = int(wh.get("start_hour", 9))
    end = int(wh.get("end_hour", 21))
    return start <= local.hour < end


def _clamp_delay_sec(cfg: Dict[str, Any], lo: float, hi: float) -> Tuple[float, float]:
    rules = _rules(cfg)
    floor = float(rules.get("min_delay_floor_sec", 15))
    # Prefer rules defaults if limits missing/too aggressive.
    default_lo = float(rules.get("default_delay_min_sec", 60))
    default_hi = float(rules.get("default_delay_max_sec", 120))
    lo = float(lo if lo is not None else default_lo)
    hi = float(hi if hi is not None else default_hi)
    lo = max(floor, lo)
    hi = max(lo, hi)
    return lo, hi


def _contacted_recently(state: Dict[str, Any], ckey: str, months: float) -> bool:
    row = (state.get("contacted") or {}).get(ckey)
    if not row:
        return False
    at = _parse_ts(row.get("at") if isinstance(row, dict) else None)
    if not at:
        return True
    return (_now() - at) <= timedelta(days=float(months) * 30.4375)


def _prune_contacted(state: Dict[str, Any], months: float) -> None:
    contacted = state.get("contacted") or {}
    keep = {}
    ttl = timedelta(days=float(months) * 30.4375)
    for k, v in contacted.items():
        at = _parse_ts(v.get("at") if isinstance(v, dict) else None)
        if at and (_now() - at) <= ttl:
            keep[k] = v
        elif not at:
            keep[k] = v
    state["contacted"] = keep


def _load_manual_recipients(cfg: Dict[str, Any]) -> List[str]:
    out: List[str] = []
    for u in (cfg.get("recipients") or {}).get("manual_usernames") or []:
        s = str(u).strip().lstrip("@").lower()
        if s:
            out.append(s)
    path = cfg.get("manual_recipients_path")
    if path and Path(path).exists():
        for line in Path(path).read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            out.append(line.lstrip("@").lower())
    # unique preserve order
    seen = set()
    uniq = []
    for u in out:
        if u not in seen:
            seen.add(u)
            uniq.append(u)
    return uniq


def _is_complaint_result(result: str) -> bool:
    return result in {"peer_flood", "banned", "floodwait", "floodwait_stop"}


def _recovery(cfg: Dict[str, Any]) -> Dict[str, Any]:
    return cfg.get("recovery") or {}


def _mix_rotation_cfg(cfg: Dict[str, Any]) -> Dict[str, Any]:
    return dict(cfg.get("mix_rotation") or {})


def _auto_resume_hours(cfg: Dict[str, Any]) -> float:
    return float(_recovery(cfg).get("auto_resume_hours") or 6)


def _peer_flood_pause_hours(cfg: Dict[str, Any]) -> float:
    return float((cfg.get("limits") or {}).get("pause_hours_on_peer_flood") or 12)


def _peer_flood_pause_hours_for(
    cfg: Dict[str, Any], state: Dict[str, Any], session: str
) -> Tuple[float, int]:
    """Escalating pause: base * 2^(strikes-1), capped. Returns (hours, strike_n)."""
    limits = cfg.get("limits") or {}
    base = float(limits.get("pause_hours_on_peer_flood") or 12)
    cap = float(limits.get("pause_hours_on_peer_flood_max") or 72)
    strikes_map = state.setdefault("peer_flood_strikes", {})
    prev = int(strikes_map.get(session) or 0)
    strike_n = prev + 1
    strikes_map[session] = strike_n
    hours = min(cap, base * (2 ** max(0, strike_n - 1)))
    return hours, strike_n


def _clear_peer_flood_strike(state: Dict[str, Any], session: Optional[str]) -> None:
    if not session:
        return
    strikes = state.get("peer_flood_strikes") or {}
    if session in strikes:
        strikes.pop(session, None)
        state["peer_flood_strikes"] = strikes


def _maybe_auto_resume_halt(cfg: Dict[str, Any], state: Dict[str, Any]) -> bool:
    """Снять send_halted после halt/auto_resume hours."""
    halted = state.get("send_halted")
    if not halted:
        return False
    hours = float(
        (halted.get("auto_resume_hours") if isinstance(halted, dict) else None)
        or _recovery(cfg).get("halt_hours_on_complaint")
        or _auto_resume_hours(cfg)
        or 6
    )
    at = _parse_ts(halted.get("at") if isinstance(halted, dict) else None)
    if at is None or (_now() - at) >= timedelta(hours=hours):
        logger.warning(
            "AUTO-RESUME: clearing send_halted after %.1fh (was=%s)",
            hours,
            halted,
        )
        state.pop("send_halted", None)
        state["consecutive_complaints"] = 0
        state["last_auto_resume_at"] = _now().isoformat()
        return True
    return False


def _bali_accounts_config_paths(cfg: Dict[str, Any]) -> List[Path]:
    raw = _recovery(cfg).get("bali_accounts_config_path") or str(
        PROJECT_ROOT / "bali_accounts_config.json"
    )
    root = Path(raw)
    paths = [root, root.parent / "config" / "bali_accounts_config.json"]
    # unique preserve order
    out: List[Path] = []
    for p in paths:
        if p not in out:
            out.append(p)
    return out


def _restart_account_manager() -> None:
    try:
        subprocess.run(
            ["docker-compose", "restart", "account-manager"],
            cwd=str(PROJECT_ROOT),
            timeout=90,
            check=False,
            capture_output=True,
            text=True,
        )
        logger.info("account-manager restart requested after demote→join")
    except Exception as e:
        logger.warning("account-manager restart failed: %s", e)


def _put_writer_into_join_accounts(
    cfg: Dict[str, Any],
    session: str,
    *,
    reason: str,
    hours: float,
    touch_excluded: bool,
) -> bool:
    """Перевести session в join_accounts (+ optional excluded). True если конфиг меняли."""
    changed = False
    for path in _bali_accounts_config_paths(cfg):
        if not path.exists():
            continue
        try:
            data = _load_json(path)
        except Exception as e:
            logger.warning("join-park: cannot read %s: %s", path, e)
            continue
        path_changed = False
        joins = [s for s in (data.get("join_accounts") or []) if s]
        if session not in joins:
            joins.append(session)
            data["join_accounts"] = joins
            path_changed = True
        if touch_excluded:
            excl = [s for s in (data.get("excluded_accounts") or []) if s]
            if session not in excl:
                excl.append(session)
                data["excluded_accounts"] = excl
                path_changed = True
        # Marketer читает только allowed_accounts — убрать оттуда на всякий.
        allowed = [s for s in (data.get("allowed_accounts") or []) if s and s != session]
        if allowed != list(data.get("allowed_accounts") or []):
            data["allowed_accounts"] = allowed
            path_changed = True
        if path_changed:
            _save_json(path, data)
            changed = True
            logger.warning(
                "Parked %s → join+stories in %s (%s, pause %.1fh)",
                session,
                path,
                reason,
                hours,
            )
    return changed


def _mix_rest_hours(cfg: Dict[str, Any]) -> float:
    mix = _mix_rotation_cfg(cfg)
    base = float(mix.get("rest_hours_after_sent") or 24)
    jmin = float(mix.get("jitter_hours_min") or 0)
    jmax = float(mix.get("jitter_hours_max") or 0)
    if jmax < jmin:
        jmin, jmax = jmax, jmin
    jitter = random.uniform(jmin, jmax) if jmax > 0 else 0.0
    return max(1.0, base + jitter)


def _is_mix_resting(state: Dict[str, Any], session: str) -> bool:
    paused = (state.get("paused_accounts") or {}).get(session) or {}
    reason = str(paused.get("reason") or "")
    if reason.startswith("mix_rotation"):
        return True
    demoted = (state.get("demoted_to_join") or {}).get(session) or {}
    return str(demoted.get("reason") or "") == "mix_rotation"


def _blocks_followup(cfg: Dict[str, Any], state: Dict[str, Any], session: str) -> bool:
    """True = writer нельзя использовать для followup/dialog."""
    if not _is_account_paused(state, session):
        return False
    mix = _mix_rotation_cfg(cfg)
    if bool(mix.get("allow_followup_while_resting", True)) and _is_mix_resting(
        state, session
    ):
        return False
    return True


def _park_writer_mix_rotation(
    cfg: Dict[str, Any],
    state: Dict[str, Any],
    session: Optional[str],
) -> bool:
    """После успешного DM: пауза новых ЛС + join/сторис, потом AUTO-RESTORE в рассылку."""
    if not session:
        return False
    mix = _mix_rotation_cfg(cfg)
    if not bool(mix.get("enabled", False)):
        return False
    # Не трогаем уже permanently paused / peer_flood pause длиннее mix-rest.
    existing = (state.get("paused_accounts") or {}).get(session)
    if isinstance(existing, dict) and existing.get("permanent"):
        return False
    hours = _mix_rest_hours(cfg)
    reason = f"mix_rotation ({hours:.1f}h rest after sent)"
    _pause_account(state, session, hours, reason)
    until = _now() + timedelta(hours=hours)
    state.setdefault("demoted_to_join", {})[session] = {
        "at": _now().isoformat(),
        "until": until.isoformat(),
        "reason": "mix_rotation",
        "mode": "join_stories",
        "strike": 0,
        "pause_hours": hours,
    }
    logger.info(
        "MIX-ROTATION: %s → join+stories for %.1fh (no new DMs; followup=%s)",
        session,
        hours,
        "allowed" if bool(mix.get("allow_followup_while_resting", True)) else "blocked",
    )
    if not bool(mix.get("put_in_join_accounts", True)):
        return True
    changed = _put_writer_into_join_accounts(
        cfg,
        session,
        reason="mix_rotation",
        hours=hours,
        touch_excluded=bool(mix.get("touch_excluded_accounts", False)),
    )
    if changed and bool(_recovery(cfg).get("restart_account_manager_on_demote", True)):
        _restart_account_manager()
    return True


def _demote_writer_to_join(
    cfg: Dict[str, Any],
    state: Dict[str, Any],
    session: str,
    reason: str,
) -> None:
    """Пауза writer + перевод в join_accounts (сторис/вступления), без инициации ЛС."""
    if _is_complaint_result(reason) or reason in {
        "peer_flood",
        "banned",
        "floodwait",
        "floodwait_stop",
    }:
        hours, strike_n = _peer_flood_pause_hours_for(cfg, state, session)
    else:
        hours, strike_n = _peer_flood_pause_hours(cfg), 1
    _pause_account(state, session, hours, f"{reason} (strike {strike_n})")
    until = _now() + timedelta(hours=hours)
    state.setdefault("demoted_to_join", {})[session] = {
        "at": _now().isoformat(),
        "until": until.isoformat(),
        "reason": reason,
        "mode": "join_stories",
        "strike": strike_n,
        "pause_hours": hours,
    }
    logger.warning(
        "Writer %s demoted/paused %.1fh (strike=%s reason=%s). PeerFlood often lasts >6h.",
        session,
        hours,
        strike_n,
        reason,
    )
    if not bool(_recovery(cfg).get("demote_to_join_on_complaint", True)):
        return

    changed = _put_writer_into_join_accounts(
        cfg,
        session,
        reason=reason,
        hours=hours,
        touch_excluded=True,
    )
    if changed and bool(_recovery(cfg).get("restart_account_manager_on_demote", True)):
        _restart_account_manager()


def _promote_writer_from_join(cfg: Dict[str, Any], session: str) -> bool:
    """Убрать writer из join_accounts после истечения PeerFlood-паузы.

    excluded_accounts не трогаем: многие writers там намеренно (вне marketer).
    """
    changed = False
    for path in _bali_accounts_config_paths(cfg):
        if not path.exists():
            continue
        try:
            data = _load_json(path)
        except Exception as e:
            logger.warning("restore: cannot read %s: %s", path, e)
            continue
        joins = [s for s in (data.get("join_accounts") or []) if s]
        if session not in joins:
            continue
        data["join_accounts"] = [s for s in joins if s != session]
        _save_json(path, data)
        changed = True
        logger.info("Restored %s ← join_accounts in %s", session, path)
    return changed


def _maybe_restore_expired_demotions(
    cfg: Dict[str, Any], state: Dict[str, Any]
) -> List[str]:
    """Вернуть writers в строй после until паузы/demote.

    - writers с истёкшим until: убрать из join_accounts + очистить state
    - не-writers (suzan/luic/nicegram): join_accounts не трогаем, только чистим
      протухшие записи state
    - активные паузы (until > now) не трогаем
    """
    writers = {str(s) for s in (cfg.get("writers") or []) if s}
    demoted = dict(state.get("demoted_to_join") or {})
    paused = dict(state.get("paused_accounts") or {})
    now = _now()
    restored: List[str] = []
    state_dirty = False
    configs_changed = False

    # Снести протухшие paused_accounts (для всех).
    for session, row in list(paused.items()):
        until = _parse_ts(row.get("until") if isinstance(row, dict) else None)
        if until is not None and until <= now:
            paused.pop(session, None)
            state_dirty = True

    candidates: List[str] = []
    for session, row in list(demoted.items()):
        until = _parse_ts(row.get("until") if isinstance(row, dict) else None)
        still_paused = bool(_is_account_paused({"paused_accounts": paused}, session))
        if still_paused:
            continue
        if until is not None and until > now:
            continue
        candidates.append(session)

    # Writers с протухшей паузой, даже если demoted_to_join уже очищен.
    for session in writers:
        if session in candidates:
            continue
        if session in (state.get("paused_accounts") or {}) and session not in paused:
            # была протухшая пауза — кандидат на restore из join, если ещё там
            candidates.append(session)

    for session in sorted(set(candidates)):
        if session not in writers:
            # Не writer — только state cleanup, join_accounts не трогаем.
            if session in demoted:
                demoted.pop(session, None)
                state_dirty = True
            continue
        was_demoted = session in demoted
        demote_row = demoted.get(session) if was_demoted else None
        demote_reason = (
            str(demote_row.get("reason") or "")
            if isinstance(demote_row, dict)
            else ""
        )
        left_join = _promote_writer_from_join(cfg, session)
        if left_join:
            configs_changed = True
        if was_demoted:
            demoted.pop(session, None)
            state_dirty = True
        if session in paused:
            paused.pop(session, None)
            state_dirty = True
        # Логируем restore только если реально вытащили из join или demoted.
        if not (was_demoted or left_join):
            continue
        restored.append(session)
        logger.warning(
            "AUTO-RESTORE: %s back in writers after %s pause expired",
            session,
            demote_reason or "writer",
        )

    if state_dirty or restored:
        state["demoted_to_join"] = demoted
        state["paused_accounts"] = paused
    if restored:
        state["last_writers_restored_at"] = now.isoformat()
        state["last_writers_restored"] = restored
    if configs_changed and bool(
        _recovery(cfg).get("restart_account_manager_on_demote", True)
    ):
        _restart_account_manager()
    return restored


def _healthy_writers(cfg: Dict[str, Any], state: Dict[str, Any]) -> List[str]:
    accounts = load_accounts(cfg)
    out: List[str] = []
    for session in cfg.get("writers") or []:
        if session not in accounts:
            continue
        if _is_account_paused(state, session):
            continue
        if not accounts[session].get("string_session") or not accounts[session].get("proxy"):
            continue
        out.append(session)
    return out


def _note_send_result(
    state: Dict[str, Any],
    cfg: Dict[str, Any],
    result: str,
    writer: Optional[str] = None,
) -> bool:
    """Обновить streak жалоб.

    True = остановить текущий run.
    - сгоревший writer всегда на паузу (join+stories)
    - короткий farm cool-down (halt_hours_on_complaint), если >0 и есть живые
    - длинный halt только если живых writers не осталось
    """
    if result in {"sent", "dry_run", "privacy", "dead_peer", "peer_is_bot", "waiting_reply"}:
        state["consecutive_complaints"] = 0
        if result == "sent":
            _clear_peer_flood_strike(state, writer)
            _park_writer_mix_rotation(cfg, state, writer)
        return False

    if not _is_complaint_result(result):
        return bool(state.get("send_halted"))

    if writer:
        _demote_writer_to_join(cfg, state, writer, result)

    state["consecutive_complaints"] = int(state.get("consecutive_complaints") or 0) + 1
    healthy = _healthy_writers(cfg, state)
    cool_h = float(_recovery(cfg).get("halt_hours_on_complaint") or 0)

    if not healthy:
        hours = float(_auto_resume_hours(cfg) or 6)
        state["send_halted"] = {
            "at": _now().isoformat(),
            "reason": f"no healthy writers left after {result}",
            "last_result": result,
            "auto_resume_hours": hours,
            "last_writer": writer,
        }
        logger.error(
            "MAILING HALTED %.1fh: no healthy writers (last=%s on %s)",
            hours,
            result,
            writer or "?",
        )
        return True

    if cool_h > 0:
        state["send_halted"] = {
            "at": _now().isoformat(),
            "reason": (
                f"short cool-down after {result} on {writer or '?'} "
                f"({cool_h}h) — protect farm, then resume other writers"
            ),
            "last_result": result,
            "auto_resume_hours": cool_h,
            "last_writer": writer,
            "healthy_left": healthy,
            "kind": "cool_down",
        }
        logger.warning(
            "Cool-down %.1fh after %s on %s; then resume %s healthy writers. "
            "Stopping this run only.",
            cool_h,
            result,
            writer or "?",
            len(healthy),
        )
    else:
        logger.warning(
            "Complaint %s on %s — demoted; stop this run, next cron uses: %s",
            result,
            writer or "?",
            ", ".join(healthy),
        )
    return True


def _user_inactive_too_long(entity: Any, days: int) -> bool:
    """True if Telegram last-seen clearly older than N days."""
    if days <= 0 or not isinstance(entity, User):
        return False
    status = getattr(entity, "status", None)
    if isinstance(status, UserStatusOffline):
        was = getattr(status, "was_online", None)
        if was is None:
            return False
        if was.tzinfo is None:
            was = was.replace(tzinfo=timezone.utc)
        return (_now() - was) > timedelta(days=days)
    return False



def _load_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def _save_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def _parse_ts(raw: Optional[str]) -> Optional[datetime]:
    if not raw:
        return None
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except Exception:
        return None


def _day_key(ts: Optional[datetime] = None) -> str:
    ts = ts or _now()
    # Asia/Makassar operational day
    local = ts.astimezone(timezone(timedelta(hours=8)))
    return local.strftime("%Y-%m-%d")


def _parse_http_proxy(proxy_url: str) -> Tuple[Any, ...]:
    import socks

    u = urlparse(proxy_url)
    if not u.hostname or not u.port:
        raise ValueError(f"bad proxy: {proxy_url}")
    return (
        socks.HTTP,
        u.hostname,
        int(u.port),
        True,
        u.username,
        u.password,
    )


def load_cfg(path: Path = DEFAULT_CFG) -> Dict[str, Any]:
    return _load_json(path)


def load_state(cfg: Dict[str, Any]) -> Dict[str, Any]:
    path = Path(cfg["state_path"])
    if not path.exists():
        return {
            "ingested_ids": {},
            "queue": [],
            "sent": {},
            "contacted": {},
            "paused_accounts": {},
            "daily": {},
            "stats": {},
        }
    return _load_json(path)


def save_state(cfg: Dict[str, Any], state: Dict[str, Any]) -> None:
    _save_json(Path(cfg["state_path"]), state)


def _outreach_lock_path(name: str) -> Path:
    """Shared lock files for send/followup (cron shell + manual python)."""
    safe = re.sub(r"[^a-z0-9_]+", "_", str(name).strip().lower()) or "run"
    return Path(f"/tmp/leadhunter_outreach_{safe}.lock")


@contextlib.contextmanager
def outreach_run_lock(name: str) -> Iterator[bool]:
    """Non-blocking exclusive lock so manual `send` cannot race cron.

    Returns True if this process holds the lock, False if another run is active.
    Lock lives in Python (not only the shell wrapper) because manual
    `python … send --live` used to bypass flock and double-DM the same lead.
    """
    path = _outreach_lock_path(name)
    fh = open(path, "a+", encoding="utf-8")
    acquired = False
    try:
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            acquired = True
        except BlockingIOError:
            logger.warning(
                "skip %s: another outreach process holds %s",
                name,
                path,
            )
            yield False
            return
        fh.seek(0)
        fh.truncate()
        fh.write(f"pid={os.getpid()} at={_now().isoformat()} cmd={name}\n")
        fh.flush()
        yield True
    finally:
        if acquired:
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            except Exception:
                pass
        try:
            fh.close()
        except Exception:
            pass


def _release_contact_claim(
    state: Dict[str, Any], contact_key: str, lead_id: str
) -> None:
    """Drop in-flight claim if send did not finish successfully."""
    contacted = state.get("contacted") or {}
    row = contacted.get(contact_key)
    if not isinstance(row, dict):
        return
    if str(row.get("lead_id") or "") != str(lead_id):
        return
    if str(row.get("result") or "") != "in_flight":
        return
    contacted.pop(contact_key, None)


def _claim_contact_before_send(
    cfg: Dict[str, Any],
    state: Dict[str, Any],
    *,
    contact_key: str,
    lead_id: str,
    writer: str,
) -> bool:
    """Persist contact claim before Telegram send to survive races/crashes.

    Returns False if this contact was already contacted recently (unless this
    process already holds an in_flight claim for the same lead).
    """
    if not contact_key:
        return True
    months = float((_rules(cfg).get("do_not_rewrite_months") or 6))
    disk = load_state(cfg)
    for source in (disk, state):
        if not _contacted_recently(source, contact_key, months):
            continue
        prev = (source.get("contacted") or {}).get(contact_key) or {}
        state.setdefault("contacted", {})[contact_key] = prev
        same_inflight = (
            str(prev.get("lead_id") or "") == str(lead_id)
            and str(prev.get("result") or "") == "in_flight"
        )
        return same_inflight
    state.setdefault("contacted", {})[contact_key] = {
        "at": _now().isoformat(),
        "lead_id": lead_id,
        "writer": writer,
        "result": "in_flight",
    }
    save_state(cfg, state)
    return True


def load_accounts(cfg: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    rows = _load_json(Path(cfg["accounts_config_path"]))
    if isinstance(rows, dict):
        rows = rows.get("accounts") or []
    return {a["session_name"]: a for a in rows if a.get("session_name")}


def _snip(text: str, limit: int = 140) -> str:
    t = re.sub(r"\s+", " ", (text or "").strip())
    if len(t) <= limit:
        return t
    return t[: limit - 1].rstrip() + "…"




_PLACE_LOCATIVE = {
    "сесех": "Сесехе",
    "ченгу": "Ченгу",
    "чангу": "Чангу",
    "кута": "Куте",
    "убуд": "Убуде",
    "будук": "Будуке",
    "переренан": "Переренане",
    "сеими": "Сеими",
    "бо пхут": "Бо Пхуте",
}


def _place_locative(raw: str) -> str:
    key = re.sub(r"\s+", " ", raw.strip().lower())
    return _PLACE_LOCATIVE.get(key, raw.strip().title())

def _first_name(sender_name: Optional[str]) -> str:
    if not sender_name:
        return ""
    # drop emoji-heavy prefixes roughly
    clean = re.sub(r"[^\w\s\-а-яА-ЯёЁ]+", " ", sender_name, flags=re.UNICODE)
    parts = [p for p in clean.split() if p]
    return parts[0] if parts else ""


def _is_offer(lead: Dict[str, Any]) -> bool:
    msg_type = (lead.get("message_type") or "").upper()
    if msg_type == "ПРЕДЛОЖЕНИЕ":
        return True
    if msg_type == "ПОИСК":
        return False
    text = (lead.get("message_text") or "").lower()
    offer_markers = (
        "сдам",
        "сдаётся",
        "сдается",
        "продаю",
        "цена:",
        "млн/мес",
        "$/мес",
        "за сутки",
        "в наличии",
        "предлагаю",
        "услуги",
        "прайс",
    )
    search_markers = (
        "ищу",
        "ищем",
        "нужен",
        "нужна",
        "нужно",
        "подскажите",
        "кто знает",
        "looking for",
        "need ",
        "арендовать",
        "сниму",
    )
    if any(m in text for m in offer_markers) and not any(m in text for m in search_markers):
        return True
    return False


_LEAD_GREETING_RE = re.compile(
    r"^(?:"
    r"(?:hi|hey|hello)(?:\s+everyone)?|"
    r"good\s+(?:morning|afternoon|evening)|"
    r"всем\s+привет|"
    r"привет(?:ик)?|"
    r"здравствуйте|"
    r"добр(?:ый|ое|ого)\s+(?:день|вечер|утро)(?:\s+всем)?|"
    r"доброго\s+времени(?:\s*,?\s*суток)?|"
    r"ребят(?:а)?|"
    r"друзья"
    r")"
    r"(?:\s*[,!.…)]+\s*|\s+|$)",
    re.I,
)

_PLACE_LOCATIVE.update(
    {
        "фукуок": "Фукуоке",
        "фукуоке": "Фукуоке",
        "нячанг": "Нячанге",
        "нячанге": "Нячанге",
        "пхукет": "Пхукете",
        "пхукете": "Пхукете",
        "самуи": "Самуи",
        "ката ной": "Ката Ной",
        "раваи": "Раваи",
        "нуса дуа": "Нуса Дуа",
        "гоа": "Гоа",
    }
)


def _strip_lead_greetings(text: str) -> str:
    """Drop a leading Hello/Привет, and keep the request that follows it."""
    t = (text or "").strip()
    for _ in range(4):
        t = re.sub(r"^[\s)\].,!?:;\-]+", "", t)
        nxt = _LEAD_GREETING_RE.sub("", t, count=1).strip(" \n\t,-)")
        if nxt == t or not nxt:
            break
        t = nxt
    return t.strip(" \n\t,-)")


def _snip_topic(text: str, limit: int = 68) -> str:
    """Cut a topic on a word boundary so the DM does not end mid-word."""
    t = re.sub(r"\s+", " ", (text or "").strip(" \t\n,.;:-"))
    t = t.replace("…", " ").replace("...", " ")
    t = re.sub(r"\s+", " ", t).strip(" ,.;:-")
    if len(t) <= limit:
        cut = t
    else:
        cut = t[: limit + 1].rsplit(" ", 1)[0].strip(" ,.;:-") or t[:limit]
    cut = re.sub(
        r"(?:\s+(?:или|и|а|в|во|на|до|с|со|по|для|от|к|ко))+$",
        "",
        cut,
        flags=re.I,
    ).strip(" ,.;:-")
    return cut or t[:limit]


def _first_sentence(text: str) -> str:
    """First sentence. Dots inside dates like 17.12 stay inside the sentence."""
    t = re.sub(r"\s+", " ", (text or "").strip())
    m = re.search(r"[!?]|(?<!\d)\.(?!\d)", t)
    if not m:
        return t.strip(" ,;-")
    head = t[: m.start()].strip(" ,;-")
    return head or t


def _clean_ask_fillers(text: str) -> str:
    t = (text or "").strip(" ,.;:-)")
    t = re.sub(
        r"^(?:пожалуйста|плиз|пжл|плз|please)[,\s]+",
        "",
        t,
        flags=re.I,
    )
    t = re.sub(r"[,\s]+(?:пожалуйста|плиз|пжл|плз|please)$", "", t, flags=re.I)
    t = re.sub(
        r"[,\s]+(?:никто не сда[её]т|напишите.*|пишите.*)$",
        "",
        t,
        flags=re.I,
    )
    # «нужна квартира» → «квартиру», чтобы шаблон «ищете {topic}» читался по-русски.
    t = re.sub(r"^квартира\b", "квартиру", t, flags=re.I)
    t = re.sub(r"^комната\b", "комнату", t, flags=re.I)
    t = re.sub(r"^вилла\b", "виллу", t, flags=re.I)
    t = re.sub(r"^машина\b", "машину", t, flags=re.I)
    return t.strip(" ,.;:-")


def _clause_from(text: str, start: int = 0) -> str:
    """Take a clause, but do not stop on dots inside dates like 29.12."""
    rest = (text or "")[start:]
    m = re.search(r"[!?\n]|(?<!\d)\.(?!\d)", rest)
    return (rest[: m.start()] if m else rest).strip(" ,;-")


def _unwrap_request(text: str) -> str:
    """Peel question wrappers and leave the thing the person asked for."""
    t = _first_sentence(text)
    t = re.split(r",\s*а\s+то\s+", t, maxsplit=1, flags=re.I)[0]
    for _ in range(3):
        nxt = re.sub(
            r"^(?:"
            r"подскажите|посоветуйте|порекомендуйте|скажите|отзовитесь|"
            r"может\s+кто(?:-то)?\s+знает|"
            r"реально\s+ли|получится\s+ли|есть\s+ли|если\s+ли|"
            r"есть\s+вариант"
            r")[,\s]*",
            "",
            t,
            flags=re.I,
        ).strip(" ,;-")
        nxt = _clean_ask_fillers(nxt)
        if nxt == t:
            break
        t = nxt
    t = re.sub(
        r"^(?:за\s+)?\d+(?:[.,]\d+)?\s*(?:[-–]\s*\d+(?:[.,]\d+)?)?\s*(?:млн|тыс|usd|\$|฿)?\s*",
        "",
        t,
        flags=re.I,
    )
    t = re.sub(r"^снять\s+", "", t, flags=re.I)
    return _clean_ask_fillers(t)


def _place_phrase(low: str) -> str:
    m_place = re.search(
        r"(dubai\s*marina|сесех|ченгу|чангу|кута|убуд|будук|переренан|сеими|"
        r"бо\s*пхут|фукуок\w*|нячанг\w*|пхукет\w*|самуи|ката\s*ной|раваи|"
        r"нуса\s*дуа|гоа|гили(?:\s*траванг\w*)?|хошимин\w*|паттай\w*|бангтао)",
        low,
    )
    if not m_place:
        return ""
    raw_place = re.sub(r"\s+", " ", m_place.group(1))
    if "dubai" in raw_place:
        return " в Dubai Marina"
    return f" в {_place_locative(raw_place)}"


def _topic_from_lead(lead: Dict[str, Any]) -> str:
    """Short concrete request for the first DM, not a greeting or a niche label."""
    original = (lead.get("message_text") or "").strip()
    raw = _strip_lead_greetings(original) or original
    # Drop markdown/noise so patterns see «автомобиль», not **автомобиль**.
    text = re.sub(r"[*_`~]+", " ", raw)
    text = re.sub(r"[🏡🌴📍💵💰🔥✅•|🙏❤️🥺]+", " ", text)
    text = re.sub(r"[:;=]-?[)(]+", " ", text)
    text = re.sub(r"\s+", " ", text).strip(" .,-")
    low = text.lower()
    place = _place_phrase(low)

    # Pattern-based compact topics for common intents.
    if re.search(r"ищ\w*\s+сосед", low):
        if re.search(r"соседк", low) and not re.search(r"сосед/", low):
            return f"соседку на виллу{place}"
        return f"соседа на виллу{place}" if "вилл" in low else f"соседа{place}"
    # «автомобиль» / «машину» — не полагаться на \b после корня (мешает «ь»).
    if re.search(r"(автомоб\w*|машин\w*|\bcar\b|\bauto\b|xenia|avanza|innova|xpander)", low) and re.search(
        r"need|ищу|нужн|арен|rent|сдам|for\s+\d", low
    ):
        return f"аренду машины{place}"
    if re.search(r"байк|scooter|nmax|xmax|scoopy|vario|filano|fazio|pcx", low):
        return f"аренду байка{place}"
    if (
        re.search(r"(сдам|сдаётся|сдается|таунхаус|вилл[аыу]|квартир)", low)
        and _is_offer(lead)
        and not re.search(r"байк|scooter|nmax|xmax|scoopy|vario|машин|автомоб|\bcar\b", low)
    ):
        kind = "жильё"
        if "таунхаус" in low:
            kind = "таунхаус"
        elif "вилл" in low:
            kind = "виллу"
        elif "квартир" in low:
            kind = "квартиру"
        return f"{kind}{place} в аренду"
    if re.search(r"банковск\w*\s+сч[её]т|открыть\s+сч[её]т", low):
        return "как открыть банковский счёт по турвизе"
    if re.search(r"визаран|visa[\s-]*run", low):
        route = ""
        m_route = re.search(
            r"(?:по\s+)?маршрут[уа]?\s+([^.!?\n]{3,48})",
            text,
            flags=re.I,
        )
        if m_route:
            route = " " + re.sub(r"\s+", " ", m_route.group(1)).strip(" .,;")
        return _snip_topic(f"визаран{route}")
    if re.search(r"камер\w*\s+хранен|luggage\s+storage|left\s+luggage", low):
        return f"камеру хранения{place}"
    if re.search(r"видеомонтаж|монтаж[её]р", low):
        return "видеомонтажёра"
    if re.search(r"ищу\s+друз", low):
        return f"компанию{place}"
    m_master = re.search(
        r"мастер(?:а|ов)?\s+(?:по\s+)?([а-яёa-z][а-яёa-z\s-]{2,32})",
        low,
    )
    if m_master and re.search(r"подскаж|посовет|порекоменд|ищу|нужн", low):
        craft = _clean_ask_fillers(m_master.group(1))
        craft = re.split(r"\s+и\s+", craft, maxsplit=1)[0].strip()
        if craft:
            return _snip_topic(f"мастера {craft}")
    if re.search(
        r"где\s+(?:лучше\s+)?(?:остановиться|пожить|снять|жить)|"
        r"(?:реально\s+ли|есть\s+вариант|получится\s+ли).{0,40}снять\s+(?:квартир|жиль|дом)|"
        r"снять\s+жиль",
        low,
    ) and not _is_offer(lead):
        kind = "жильё"
        if re.search(r"квартир", low):
            kind = "квартиру"
        elif re.search(r"комнат", low):
            kind = "комнату"
        elif re.search(r"\bдом", low):
            kind = "дом"
        dur = ""
        m_dur = re.search(
            r"на\s+(?:\d+\s*[-–]?\s*\d*\s*)?(?:ноч\w*|дн\w*|сут\w*|недел\w*|месяц\w*)",
            low,
        )
        if m_dur:
            dur = " " + m_dur.group(0)
        stay_place = place
        if not stay_place:
            m_city = re.search(r"\bв\s+([A-ZА-ЯЁ][A-Za-zА-Яа-яёЁ\-]{2,})", text)
            if m_city:
                stay_place = " в " + m_city.group(1)
        m_area = re.search(
            r"район[еа]?\s+([а-яёa-z\-]+(?:\s+или\s+[а-яёa-z\-]+)?)",
            low,
        )
        if m_area and not stay_place:
            stay_place = " в районе " + m_area.group(1)
        extra = " без тараканов" if "тарак" in low else ""
        return _snip_topic(f"{kind}{dur}{stay_place}{extra}")
    if re.search(r"менеджер|сотрудник|в команду|на процент|sales|hiring|вакан", low) and re.search(
        r"ищу|ищем|нужн|требуется|looking for|need", low
    ):
        return "сотрудников / менеджеров"
    if (
        re.search(r"(?:ищу|ищем|нужн|подскаж|посовет).{0,48}(?:экскурси|тур)\w*", low)
        and "виз" not in low
    ):
        return f"экскурсию{place}"

    m = re.search(
        r"(?:ищу|ищем|нужен|нужна|нужно|нужны|сниму|снимем|"
        r"looking for|i need|\bneed\b)",
        text,
        flags=re.I,
    )
    if m:
        phrase = _clause_from(text, m.start())
        # Drop leading «Нужен/Ищу» so templates like «Искали {topic}» read clean.
        phrase = re.sub(
            r"^(?:ищу|ищем|нужен|нужна|нужно|нужны|сниму|снимем|"
            r"looking for|i need|need)\s+",
            "",
            phrase,
            flags=re.I,
        ).strip(" ,;-")
        phrase = _clean_ask_fillers(phrase)
        # «для родителей квартиру» → «квартиру для родителей»
        m_for = re.match(
            r"^для\s+([^,]{2,40}?)\s+((?:квартир|комнат|жиль|дом|вилл)\w*)(.*)$",
            phrase,
            flags=re.I,
        )
        if m_for:
            phrase = f"{m_for.group(2)} для {m_for.group(1)}{m_for.group(3)}"
        # «на 2 недели жильё» → «жильё на 2 недели»
        m_dur = re.match(
            r"^(на\s+\d+\s+(?:недел\w*|дн\w*|месяц\w*|ноч\w*))\s+((?:квартир|комнат|жиль|дом|вилл)\w*)(.*)$",
            phrase,
            flags=re.I,
        )
        if m_dur:
            phrase = f"{m_dur.group(2)} {m_dur.group(1)}{m_dur.group(3)}"
        pl = phrase.lower()
        if re.search(r"\bcar\b|машин|автомоб", pl):
            return f"аренду машины{place}"
        if re.search(r"bike|scooter|байк", pl):
            return f"аренду байка{place}"
        if phrase:
            return _snip_topic(phrase)

    sentence = _unwrap_request(text)
    if sentence:
        return _snip_topic(sentence)
    niches = [str(n).strip() for n in (lead.get("niches") or []) if str(n).strip()]
    if niches:
        return _snip_topic(niches[0])
    return "ваш запрос"

def _questions_for_lead(lead: Dict[str, Any]) -> Tuple[str, str]:
    niches = " ".join(str(n).lower() for n in (lead.get("niches") or []))
    text = (lead.get("message_text") or "").lower()
    blob = f"{niches} {text}"
    if re.search(r"банковск|счет|счёт|тур\s*виз", blob):
        return ("в каком городе сейчас", "нужен счет для себя или ещё для кого-то")
    if re.search(r"визаран|visa[\s-]*run", blob):
        return ("на какие даты", "уже есть подходящий рейс или пока смотрите варианты")
    if re.search(r"камер\w*\s+хранен|luggage", blob):
        return ("на сколько дней", "в каком районе удобнее забрать")
    if re.search(r"маникюр|депиляц|мастер", blob):
        return ("в каком районе", "на какой день")
    if any(
        k in blob
        for k in (
            "жил",
            "вилл",
            "квартир",
            "аренда",
            "rent",
            "сосед",
            "таунхаус",
            "остановиться",
            "снять",
        )
    ):
        if _is_offer(lead):
            return ("на долгий срок или short stay", "какой портрет жильца вам важнее")
        return ("на какой срок", "какой бюджет примерно")
    if any(k in blob for k in ("байк", "мото", "scooter", "nmax", "xmax")):
        return ("на сколько дней или месяцев", "какой бюджет в сутки")
    if any(k in blob for k in ("монтаж", "фотограф", "видеограф", "дизайн")):
        return ("к какому сроку", "какой бюджет примерно")
    if re.search(r"ищ\w*\s+дом\s+для|в добрые руки|отда[её]м", blob):
        return ("когда можно познакомиться", "есть ли уже опыт с животными")
    if re.search(r"\b(?:работ\w*|вакан\w*|job|hiring)\b|ищу\s+человека", blob):
        return ("какой формат занятости", "какая ставка или бюджет")
    if any(k in blob for k in ("экскур", "ретрит")):
        return ("какие даты", "один или компанией")
    if _is_offer(lead):
        return ("кому нужен отклик в первую очередь", "что для вас важнее: скорость или точность")
    return ("какие сроки", "что важно учесть")


def _format_copy(
    template: str,
    cfg: Dict[str, Any],
    lead: Dict[str, Any],
    *,
    speaker_gender: str = "male",
) -> str:
    name = _first_name(lead.get("sender_name"))
    # Avoid awkward "Привет, IV!" from brand/agency names
    if name and (len(name) <= 2 or name.isupper() or name.lower() in {"iv", "vj", "ok", "hi"}):
        name = ""
    name_part = f", {name}" if name else ""
    chat = lead.get("chat_title") or ""
    chat_part = f" в «{chat}»" if chat else ""
    q1, q2 = _questions_for_lead(lead)
    gender = resolve_speaker_gender(cfg, explicit=speaker_gender)
    values = {
        "name_part": name_part,
        "chat_part": chat_part,
        "topic": _topic_from_lead(lead),
        "snippet": _snip(str(lead.get("message_text") or ""), 90),
        "q1": q1,
        "q2": q2,
        "bot_url": cfg.get("bot_url") or "https://t.me/Lead_Hunbot",
        "niches": ", ".join(lead.get("niches") or []) or "ваша тема",
        "имя": name,
        "name": name,
        **gender_copy_tokens(gender),
    }
    body = str(template)
    # Support literal {имя} without breaking str.format.
    body = body.replace("{имя}", "{имя_placeholder}")
    values["имя_placeholder"] = name
    body = body.format(**values)
    return body.replace("—", " - ").replace("–", "-")


def _first_touch_stage(lead: Dict[str, Any]) -> str:
    return "first_touch_offer" if _is_offer(lead) else "first_touch_search"


def _writer_gender(
    cfg: Dict[str, Any],
    accounts: Dict[str, Dict[str, Any]],
    writer: str,
) -> str:
    return resolve_speaker_gender(
        cfg,
        account=accounts.get(writer),
        session_name=writer,
    )


def render_dm(
    cfg: Dict[str, Any],
    lead: Dict[str, Any],
    variant_id: Optional[str] = None,
    *,
    stage: str = "first_touch",
    speaker_gender: str = "male",
) -> Tuple[str, str]:
    copy_cfg = cfg.get("copy") or {}
    if stage == "first_touch":
        stage = _first_touch_stage(lead)
    variants = copy_cfg.get(stage) or copy_cfg.get("first_touch") or copy_cfg.get("variants") or []
    if not variants:
        raise RuntimeError(f"no copy.{stage} in config")
    if variant_id:
        variant = next((v for v in variants if v.get("id") == variant_id), variants[0])
    else:
        variant = random.choice(variants)
    body = _format_copy(
        str(variant["text"]),
        cfg,
        lead,
        speaker_gender=speaker_gender,
    )
    # First touch must not pitch the bot link.
    if stage.startswith("first_touch"):
        bot_url = str(cfg.get("bot_url") or "")
        bot_user = str(cfg.get("bot_username") or "")
        low = body.lower()
        if bot_url and bot_url.lower() in low:
            raise RuntimeError("first_touch copy contains bot_url")
        if bot_user and bot_user.lower() in low:
            raise RuntimeError("first_touch copy contains bot username")
        if "lead hunter" in low or "leadhunter" in low:
            raise RuntimeError("first_touch copy must not pitch Lead Hunter")
    return str(variant.get("id") or "unknown"), body


def _lead_contact_key(lead: Dict[str, Any]) -> Optional[str]:
    sid = lead.get("sender_id")
    if sid:
        return f"id:{int(sid)}"
    uname = (lead.get("sender_username") or "").strip().lstrip("@").lower()
    if uname:
        return f"user:{uname}"
    return None


def _is_account_paused(state: Dict[str, Any], session: str) -> Optional[str]:
    row = (state.get("paused_accounts") or {}).get(session)
    if not row:
        return None
    until = _parse_ts(row.get("until") if isinstance(row, dict) else None)
    if until and until > _now():
        return str(row.get("reason") or "paused")
    return None


def _daily_count(state: Dict[str, Any], session: str) -> int:
    day = _day_key()
    return int((((state.get("daily") or {}).get(day) or {}).get(session) or 0))


def _bump_daily(state: Dict[str, Any], session: str) -> None:
    day = _day_key()
    daily = state.setdefault("daily", {})
    bucket = daily.setdefault(day, {})
    bucket[session] = int(bucket.get(session) or 0) + 1


def _pause_account(state: Dict[str, Any], session: str, hours: float, reason: str) -> None:
    until = _now() + timedelta(hours=hours)
    state.setdefault("paused_accounts", {})[session] = {
        "until": until.isoformat(),
        "reason": reason,
        "at": _now().isoformat(),
    }


def _anti_bot_cfg(cfg: Dict[str, Any]) -> Dict[str, Any]:
    return dict(cfg.get("anti_bot") or {})


def _username_looks_like_bot(cfg: Dict[str, Any], username: Optional[str]) -> bool:
    uname = (username or "").strip().lstrip("@").lower()
    if not uname:
        return False
    filters = cfg.get("filters") or {}
    for bad in filters.get("deny_username_substrings") or []:
        if bad and bad.lower() in uname:
            return True
    for suf in filters.get("deny_username_suffixes") or ["bot", "_bot"]:
        s = str(suf).lower()
        if s and uname.endswith(s):
            return True
    # Telegram convention: public bots end with "bot".
    if uname.endswith("bot"):
        return True
    return False


def _entity_is_bot(cfg: Dict[str, Any], entity: Any) -> bool:
    anti = _anti_bot_cfg(cfg)
    if anti.get("enabled", True) is False:
        return False
    if anti.get("skip_telegram_bot_flag", True) and isinstance(entity, User):
        if bool(getattr(entity, "bot", False)):
            return True
    uname = getattr(entity, "username", None) if entity is not None else None
    if _username_looks_like_bot(cfg, uname):
        return True
    return False


def _inbound_looks_like_bot(
    cfg: Dict[str, Any], text: str, msg: Optional[Any] = None
) -> bool:
    anti = _anti_bot_cfg(cfg)
    if anti.get("enabled", True) is False:
        return False
    if anti.get("skip_via_bot_messages", True) and msg is not None:
        if getattr(msg, "via_bot_id", None):
            return True
        # Some clients mark service/bot replies oddly; sender bot flag if present.
        sender = getattr(msg, "sender", None)
        if sender is not None and bool(getattr(sender, "bot", False)):
            return True
    if anti.get("skip_bot_inbound_patterns", True) and BOT_INBOUND_RE.search(text or ""):
        return True
    return False


def _mark_peer_is_bot(row: Dict[str, Any], *, reason: str) -> None:
    row["stage"] = "peer_is_bot"
    row["closed_reason"] = reason
    row["peer_is_bot_at"] = _now().isoformat()
    row["followup_skipped"] = "peer_is_bot"


def lead_passes_filters(cfg: Dict[str, Any], lead: Dict[str, Any]) -> Tuple[bool, str]:
    filters = cfg.get("filters") or {}
    if lead.get("manual"):
        if not (lead.get("sender_username") or lead.get("sender_id")):
            return False, "no_contact"
        if _username_looks_like_bot(cfg, lead.get("sender_username")):
            return False, "peer_is_bot"
        return True, "ok"
    text = (lead.get("message_text") or "").strip()
    if len(text) < int(filters.get("min_text_chars") or 25):
        return False, "text_too_short"
    if len(text) > int(filters.get("max_text_chars") or 500):
        return False, "text_too_long"

    uname = (lead.get("sender_username") or "").strip().lstrip("@").lower()
    if _username_looks_like_bot(cfg, uname):
        return False, "peer_is_bot"
    for bad in filters.get("deny_username_substrings") or []:
        if uname and bad.lower() in uname:
            return False, f"denied_username:{bad}"

    if filters.get("require_username_or_id", True):
        if not uname and not lead.get("sender_id"):
            return False, "no_contact"

    if filters.get("require_enriched"):
        # Prefer typed/niche rows, but username-only monitor payloads are contactable.
        if not (
            lead.get("message_type")
            or lead.get("niches")
            or lead.get("sender_id")
            or lead.get("sender_username")
        ):
            return False, "not_enriched"

    allowed_types = [t.upper() for t in (filters.get("allowed_message_types") or [])]
    msg_type = (lead.get("message_type") or "").upper()
    # Old payloads have no message_type — allow them but prefer typed later in scoring
    if allowed_types and msg_type and msg_type not in allowed_types:
        return False, f"type:{msg_type}"

    created = _parse_ts(lead.get("created_at"))
    if not created:
        return False, "no_ts"
    limits = cfg.get("limits") or {}
    age = _now() - created
    if age < timedelta(minutes=float(limits.get("min_lead_age_minutes") or 5)):
        return False, "too_fresh"
    if age > timedelta(hours=float(limits.get("max_lead_age_hours") or 36)):
        return False, "too_old"
    return True, "ok"


def score_lead(lead: Dict[str, Any]) -> float:
    score = 0.0
    msg_type = (lead.get("message_type") or "").upper()
    if msg_type == "ПОИСК":
        score += 3.0
    elif msg_type == "ПРЕДЛОЖЕНИЕ":
        score += 2.5
    if lead.get("sender_username"):
        # Strong boost: username resolve is safer than raw sender_id.
        score += 3.0
    if lead.get("sender_id"):
        score += 1.0
    if lead.get("niches"):
        score += min(2.0, 0.4 * len(lead["niches"]))
    # Thin payloads have no message_type — nudge seekers above rental spam.
    if not msg_type:
        text_l = (lead.get("message_text") or "").lower()
        seek_kw = (
            "ищу",
            "ищем",
            "looking for",
            "need ",
            "нужен",
            "нужна",
            "нужно",
            "сниму",
            "снимем",
            "хочу аренд",
            "кто знает",
            "подскажите",
        )
        offer_kw = (
            "сдам",
            "сдаём",
            "for rent",
            "в наличии",
            "available",
            "прокат",
            "we also provide",
        )
        if any(k in text_l for k in seek_kw):
            score += 2.0
        if any(k in text_l for k in offer_kw):
            score -= 1.5
    # fresher is better within window
    created = _parse_ts(lead.get("created_at"))
    if created:
        hours = max(0.1, (_now() - created).total_seconds() / 3600.0)
        score += max(0.0, 2.0 - hours / 12.0)
    return score


def cmd_ingest(cfg: Dict[str, Any], state: Dict[str, Any]) -> int:
    months = float((_rules(cfg).get("do_not_rewrite_months") or 6))
    _prune_contacted(state, months)

    sources = set(((cfg.get("recipients") or {}).get("sources")) or ["monitoring"])
    entries: Dict[str, Any] = {}
    if "monitoring" in sources:
        path = Path(cfg["lead_payloads_path"])
        data = _load_json(path)
        entries.update(data.get("entries") or {})

    # Manual usernames become lightweight leads if not already queued/contacted.
    if "manual" in sources:
        for uname in _load_manual_recipients(cfg):
            lead_id = f"manual:{uname}"
            if lead_id in entries:
                continue
            entries[lead_id] = {
                "message_text": f"Ручной контакт @{uname}",
                "sender_username": uname,
                "sender_name": uname,
                "message_type": "ПОИСК",
                "niches": ["manual"],
                "created_at": _now().isoformat().replace("+00:00", "Z"),
                "manual": True,
            }

    ingested = state.setdefault("ingested_ids", {})
    contacted = state.get("contacted") or {}
    queue = state.setdefault("queue", [])
    queued_ids = {q.get("lead_id") for q in queue}

    added = 0
    skipped: Dict[str, int] = {}

    def bump(reason: str) -> None:
        skipped[reason] = skipped.get(reason, 0) + 1

    for lead_id, raw in entries.items():
        if lead_id in ingested or lead_id in queued_ids:
            bump("already")
            continue
        lead = dict(raw)
        lead["lead_id"] = lead_id
        ok, reason = lead_passes_filters(cfg, lead)
        if not ok:
            # too_fresh: do not consume id, retry on next ingest
            if reason != "too_fresh":
                ingested[lead_id] = {"at": _now().isoformat(), "skip": reason}
            bump(reason)
            continue
        ckey = _lead_contact_key(lead)
        months = float((_rules(cfg).get("do_not_rewrite_months") or 6))
        if ckey and _contacted_recently(state, ckey, months):
            ingested[lead_id] = {"at": _now().isoformat(), "skip": "already_contacted"}
            bump("already_contacted")
            continue
        # One contact -> one queue slot (different posts by same user share contact_key).
        if ckey and any(
            _lead_contact_key((q.get("lead") or {})) == ckey
            and q.get("status") in {"new", "planned"}
            for q in queue
        ):
            ingested[lead_id] = {"at": _now().isoformat(), "skip": "contact_already_queued"}
            bump("contact_already_queued")
            continue
        item = {
            "lead_id": lead_id,
            "status": "new",
            "score": score_lead(lead),
            "lead": lead,
            "queued_at": _now().isoformat(),
        }
        queue.append(item)
        ingested[lead_id] = {"at": _now().isoformat(), "queued": True}
        added += 1

    queue.sort(key=lambda x: float(x.get("score") or 0), reverse=True)
    state["queue"] = queue
    save_state(cfg, state)
    logger.info("ingest: added=%s queue=%s skips=%s", added, len(queue), skipped)
    return 0


def _writer_day_cap(cfg: Dict[str, Any], session: str) -> int:
    """Per-account DM cap; falls back to global max_dm_per_day_per_account."""
    limits = cfg.get("limits") or {}
    default_cap = int(limits.get("max_dm_per_day_per_account") or 3)
    per_account = limits.get("per_account_max_dm") or {}
    if isinstance(per_account, dict) and session in per_account:
        try:
            return max(0, int(per_account[session]))
        except (TypeError, ValueError):
            return default_cap
    return default_cap


def plan_batch(cfg: Dict[str, Any], state: Dict[str, Any], limit: int) -> List[Dict[str, Any]]:
    accounts = load_accounts(cfg)
    limits = cfg.get("limits") or {}
    run_cap = min(limit, int(limits.get("max_dm_per_run") or 5))
    planned: List[Dict[str, Any]] = []
    writer_load: Dict[str, int] = {}
    reserved_contacts: set[str] = set()

    for item in list(state.get("queue") or []):
        if len(planned) >= run_cap:
            break
        if item.get("status") not in {"new", "planned"}:
            continue
        lead = item.get("lead") or {}
        ok, reason = lead_passes_filters(cfg, lead)
        if not ok:
            item["status"] = "skipped"
            item["skip_reason"] = reason
            continue
        ckey = _lead_contact_key(lead)
        if not ckey:
            item["status"] = "skipped"
            item["skip_reason"] = "no_contact"
            continue
        months = float((_rules(cfg).get("do_not_rewrite_months") or 6))
        if ckey and _contacted_recently(state, ckey, months):
            item["status"] = "skipped"
            item["skip_reason"] = "already_contacted"
            continue
        if ckey in reserved_contacts:
            item["status"] = "skipped"
            item["skip_reason"] = "duplicate_contact_in_batch"
            continue

        # choose writer with remaining daily room including this plan
        chosen = None
        for session in sorted(
            cfg.get("writers") or [],
            key=lambda s: _daily_count(state, s) + writer_load.get(s, 0),
        ):
            if session not in accounts:
                continue
            if _is_account_paused(state, session):
                continue
            day_cap = _writer_day_cap(cfg, session)
            used = _daily_count(state, session) + writer_load.get(session, 0)
            if used >= day_cap:
                continue
            if not accounts[session].get("string_session") or not accounts[session].get("proxy"):
                continue
            chosen = session
            break
        if not chosen:
            break

        writer_gender = _writer_gender(cfg, accounts, chosen)
        variant_id, text = render_dm(cfg, lead, speaker_gender=writer_gender)
        plan = {
            "lead_id": item["lead_id"],
            "writer": chosen,
            "contact_key": ckey,
            "variant_id": variant_id,
            "text": text,
            "lead": lead,
            "speaker_gender": writer_gender,
        }
        item["status"] = "planned"
        item["writer"] = chosen
        item["variant_id"] = variant_id
        item["planned_at"] = _now().isoformat()
        writer_load[chosen] = writer_load.get(chosen, 0) + 1
        if ckey:
            reserved_contacts.add(ckey)
        planned.append(plan)

    save_state(cfg, state)
    return planned


def cmd_plan(cfg: Dict[str, Any], state: Dict[str, Any], limit: int) -> int:
    cmd_ingest(cfg, state)
    state = load_state(cfg)
    planned = plan_batch(cfg, state, limit=limit)
    logger.info("plan: %s message(s)", len(planned))
    for i, row in enumerate(planned, 1):
        lead = row["lead"]
        print(f"\n=== {i}. writer={row['writer']} lead={row['lead_id'][:10]}… ===")
        print(
            f"to=@{lead.get('sender_username') or '-'} id={lead.get('sender_id')} "
            f"type={lead.get('message_type')} niches={lead.get('niches')}"
        )
        print(f"chat={lead.get('chat_title')}")
        print(f"orig={_snip(str(lead.get('message_text') or ''), 180)}")
        print("--- DM ---")
        print(row["text"])
    return 0


def _client(acc: Dict[str, Any]) -> TelegramClient:
    return TelegramClient(
        StringSession(acc["string_session"]),
        int(acc["api_id"]),
        acc["api_hash"],
        proxy=_parse_http_proxy(acc["proxy"]),
    )


async def _resolve_peer(
    client: TelegramClient,
    lead: Dict[str, Any],
    contact_key: Optional[str] = None,
):
    # Prefer username first: raw sender_id often isn't in the local entity cache
    # and repeated get_entity(id) is a common PeerFlood trigger.
    uname = (lead.get("sender_username") or "").strip().lstrip("@")
    key = (contact_key or "").strip()
    if not uname and key.startswith("user:"):
        uname = key.split(":", 1)[1].strip().lstrip("@")
    if uname:
        try:
            return await client.get_entity(uname)
        except Exception as e:
            logger.warning("resolve by username failed: %s", e)

    if lead.get("sender_id"):
        try:
            return await client.get_entity(int(lead["sender_id"]))
        except Exception as e:
            logger.warning("resolve by id failed: %s", e)

    if key.startswith("user:"):
        try:
            return await client.get_entity(key.split(":", 1)[1])
        except Exception as e:
            logger.warning("resolve contact_key username failed: %s", e)
    if key.startswith("id:"):
        try:
            uid = int(key.split(":", 1)[1])
            return await client.get_entity(uid)
        except Exception as e:
            logger.warning("resolve contact_key id failed: %s", e)

    # Last resort: find open private dialog by user id.
    target_id = None
    if lead.get("sender_id"):
        target_id = int(lead["sender_id"])
    elif key.startswith("id:"):
        try:
            target_id = int(key.split(":", 1)[1])
        except ValueError:
            target_id = None
    if target_id:
        async for dialog in client.iter_dialogs(limit=80):
            entity = dialog.entity
            if isinstance(entity, User) and int(entity.id) == target_id:
                return entity
    raise RuntimeError("no resolvable peer")


def _msg_dt(msg: Any) -> datetime:
    msg_date = msg.date
    if msg_date.tzinfo is None:
        return msg_date.replace(tzinfo=timezone.utc)
    return msg_date


async def _load_private_history(
    client: TelegramClient, entity: Any, *, limit: int = 24
) -> Tuple[List[Dict[str, str]], List[Any]]:
    """Newest-last chat history for GPT + raw messages newest-first from Telethon."""
    raw: List[Any] = []
    async for msg in client.iter_messages(entity, limit=limit):
        raw.append(msg)
    chronological = list(reversed(raw))
    history: List[Dict[str, str]] = []
    for msg in chronological:
        text = (msg.message or "").strip()
        if not text:
            continue
        role = "assistant" if bool(getattr(msg, "out", False)) else "user"
        history.append({"role": role, "content": text})
    return history, raw


def _latest_inbound(raw_msgs: List[Any]) -> Optional[Any]:
    for msg in raw_msgs:
        if bool(getattr(msg, "out", False)):
            continue
        if (msg.message or "").strip():
            return msg
    return None


def _has_unanswered_inbound(raw_msgs: List[Any], since: Optional[datetime]) -> Optional[Any]:
    """Return newest inbound text message that is newer than our last outbound (and since)."""
    newest_in: Optional[Any] = None
    for msg in raw_msgs:
        text = (msg.message or "").strip()
        if not text:
            continue
        if bool(getattr(msg, "out", False)):
            # Our message on top means we already answered later traffic.
            if newest_in is None:
                return None
            break
        if newest_in is None:
            newest_in = msg
    if newest_in is None:
        return None
    if since and _msg_dt(newest_in) < since - timedelta(seconds=3):
        return None
    return newest_in


async def _send_one(
    cfg: Dict[str, Any],
    state: Dict[str, Any],
    accounts: Dict[str, Dict[str, Any]],
    plan: Dict[str, Any],
    live: bool,
) -> str:
    writer = plan["writer"]
    lead = plan["lead"]
    lead_id = plan["lead_id"]
    text = plan["text"]

    if not live:
        logger.info("DRY-RUN would send via %s to %s", writer, plan.get("contact_key"))
        return "dry_run"

    acc = accounts[writer]
    client = _client(acc)
    try:
        await client.connect()
        if not await client.is_user_authorized():
            _pause_account(state, writer, 24, "not authorized")
            return "not_authorized"
        entity = await _resolve_peer(client, lead)
        if _entity_is_bot(cfg, entity) or _username_looks_like_bot(
            cfg, lead.get("sender_username")
        ):
            for item in state.get("queue") or []:
                if item.get("lead_id") == lead_id:
                    item["status"] = "skipped"
                    item["skip_reason"] = "peer_is_bot"
                    break
            state.setdefault("contacted", {})[plan["contact_key"]] = {
                "at": _now().isoformat(),
                "lead_id": lead_id,
                "writer": writer,
                "result": "peer_is_bot",
            }
            logger.info("skip peer_is_bot contact=%s", plan.get("contact_key"))
            return "peer_is_bot"

        # Refresh name from Telegram entity for {имя}
        if isinstance(entity, User) and getattr(entity, "first_name", None):
            lead["sender_name"] = entity.first_name
            # re-render with live name if template used placeholders
            try:
                _, text = render_dm(
                    cfg,
                    lead,
                    variant_id=plan.get("variant_id"),
                    speaker_gender=_writer_gender(cfg, accounts, writer),
                )
            except Exception:
                pass

        inactive_days = int((_rules(cfg).get("skip_inactive_days") or 30))
        if _user_inactive_too_long(entity, inactive_days):
            for item in state.get("queue") or []:
                if item.get("lead_id") == lead_id:
                    item["status"] = "skipped"
                    item["skip_reason"] = "inactive"
                    break
            logger.info("skip inactive >%sd: %s", inactive_days, plan.get("contact_key"))
            return "inactive"

        contact_key = str(plan.get("contact_key") or "")
        if not _claim_contact_before_send(
            cfg,
            state,
            contact_key=contact_key,
            lead_id=str(lead_id),
            writer=writer,
        ):
            for item in state.get("queue") or []:
                if item.get("lead_id") == lead_id:
                    item["status"] = "skipped"
                    item["skip_reason"] = "already_contacted"
                    break
            logger.warning(
                "skip duplicate contact at send-time %s lead=%s",
                contact_key,
                lead_id,
            )
            return "duplicate_contact"

        # human-ish pause before send
        await asyncio.sleep(random.uniform(2.3, 6.8))
        try:
            await client.send_message(entity, text)
        except Exception:
            _release_contact_claim(state, contact_key, str(lead_id))
            save_state(cfg, state)
            raise

        state.setdefault("sent", {})[lead_id] = {
            "at": _now().isoformat(),
            "writer": writer,
            "contact_key": plan["contact_key"],
            "variant_id": plan.get("variant_id"),
            "stage": "first_touch",
            "text": text,
            "lead": {
                "sender_id": lead.get("sender_id"),
                "sender_username": lead.get("sender_username"),
                "sender_name": lead.get("sender_name"),
                "message_text": lead.get("message_text"),
                "chat_title": lead.get("chat_title"),
                "niches": lead.get("niches"),
                "message_type": lead.get("message_type"),
            },
        }
        state.setdefault("contacted", {})[plan["contact_key"]] = {
            "at": _now().isoformat(),
            "lead_id": lead_id,
            "writer": writer,
            "result": "sent",
        }
        _bump_daily(state, writer)

        # mark queue item
        for item in state.get("queue") or []:
            if item.get("lead_id") == lead_id:
                item["status"] = "sent"
                item["sent_at"] = _now().isoformat()
                break
        return "sent"
    except FloodWaitError as e:
        # pause+demote сделает _note_send_result наверху
        _pause_account(state, writer, max(1.0, float(e.seconds) / 3600.0) + 1.0, f"FloodWait {e.seconds}s")
        if (cfg.get("limits") or {}).get("stop_on_floodwait", True):
            raise
        return "floodwait"
    except PeerFloodError:
        for item in state.get("queue") or []:
            if item.get("lead_id") == lead_id and item.get("status") == "planned":
                item["status"] = "new"
                item.pop("writer", None)
                item["peer_flood_release_at"] = _now().isoformat()
                break
        return "peer_flood"
    except UserPrivacyRestrictedError:
        state.setdefault("contacted", {})[plan["contact_key"]] = {
            "at": _now().isoformat(),
            "lead_id": lead_id,
            "writer": writer,
            "result": "privacy",
        }
        for item in state.get("queue") or []:
            if item.get("lead_id") == lead_id:
                item["status"] = "privacy"
                break
        return "privacy"
    except (UsernameNotOccupiedError, UsernameInvalidError, InputUserDeactivatedError) as e:
        for item in state.get("queue") or []:
            if item.get("lead_id") == lead_id:
                item["status"] = "dead_peer"
                item["error"] = str(e)
                break
        return "dead_peer"
    except UserBannedInChannelError as e:
        return "banned"
    except (ConnectionError, OSError, asyncio.TimeoutError) as e:
        # Dead proxy / network — do not burn the lead; pause writer briefly.
        logger.warning("proxy/network fail writer=%s lead=%s: %s", writer, lead_id, e)
        _pause_account(state, writer, 3.0, f"proxy/network: {type(e).__name__}")
        for item in state.get("queue") or []:
            if item.get("lead_id") == lead_id:
                item["status"] = "new"
                item.pop("writer", None)
                item["error"] = str(e)
                item["retry_after_proxy"] = _now().isoformat()
                break
        return "proxy_error"
    except Exception as e:
        err_l = str(e).lower()
        if "proxy" in err_l or "connection to telegram failed" in err_l:
            logger.warning("proxy/network fail writer=%s lead=%s: %s", writer, lead_id, e)
            _pause_account(state, writer, 3.0, f"proxy/network: {type(e).__name__}")
            for item in state.get("queue") or []:
                if item.get("lead_id") == lead_id:
                    item["status"] = "new"
                    item.pop("writer", None)
                    item["error"] = str(e)
                    item["retry_after_proxy"] = _now().isoformat()
                    break
            return "proxy_error"
        logger.exception("send failed writer=%s lead=%s: %s", writer, lead_id, e)
        for item in state.get("queue") or []:
            if item.get("lead_id") == lead_id:
                item["status"] = "error"
                item["error"] = str(e)
                break
        return "error"
    finally:
        try:
            await client.disconnect()
        except Exception:
            pass


async def cmd_send_async(cfg: Dict[str, Any], state: Dict[str, Any], limit: int, live: bool) -> int:
    if live and not cfg.get("send_enabled"):
        logger.error("Refusing live send: send_enabled=false in config")
        return 2
    restored = _maybe_restore_expired_demotions(cfg, state)
    if restored or _maybe_auto_resume_halt(cfg, state):
        save_state(cfg, state)
    if state.get("send_halted"):
        halted = state.get("send_halted") or {}
        at = _parse_ts(halted.get("at") if isinstance(halted, dict) else None)
        hours = float(
            (halted.get("auto_resume_hours") if isinstance(halted, dict) else None)
            or _auto_resume_hours(cfg)
        )
        left = ""
        if at is not None:
            remain = timedelta(hours=hours) - (_now() - at)
            left = f", resume_in≈{max(0, int(remain.total_seconds() // 60))}m"
        logger.error("Refusing send: mailing halted (%s)%s", halted, left)
        return 3
    if not _within_work_hours(cfg):
        local = _now().astimezone(_tzinfo(cfg))
        logger.info("Outside work hours (%s). Skip send.", local.strftime("%Y-%m-%d %H:%M %Z"))
        return 0
    if not _healthy_writers(cfg, state):
        logger.error("No healthy writers available; skip send")
        return 0

    cmd_ingest(cfg, state)
    state = load_state(cfg)
    # re-apply resume after reload
    if _maybe_auto_resume_halt(cfg, state):
        save_state(cfg, state)
    planned = plan_batch(cfg, state, limit=limit)
    if not planned:
        logger.info("nothing to send")
        return 0

    accounts = load_accounts(cfg)
    limits = cfg.get("limits") or {}
    results: Dict[str, int] = {}
    lo, hi = _clamp_delay_sec(
        cfg,
        limits.get("min_delay_between_dm_sec"),
        limits.get("max_delay_between_dm_sec"),
    )

    for i, plan in enumerate(planned):
        if state.get("send_halted"):
            results["halted"] = results.get("halted", 0) + 1
            break
        writer = str(plan.get("writer") or "")
        if writer and _is_account_paused(state, writer):
            results["writer_paused"] = results.get("writer_paused", 0) + 1
            continue
        # Hard rule: 1 contact -> 1 account. Re-check after earlier sends in this run.
        ckey = str(plan.get("contact_key") or "")
        months = float((_rules(cfg).get("do_not_rewrite_months") or 6))
        if ckey and _contacted_recently(state, ckey, months):
            prev = (state.get("contacted") or {}).get(ckey) or {}
            if str(prev.get("lead_id") or "") != str(plan.get("lead_id") or ""):
                logger.warning(
                    "skip duplicate contact %s (already by %s)",
                    ckey,
                    prev.get("writer"),
                )
                for item in state.get("queue") or []:
                    if item.get("lead_id") == plan.get("lead_id"):
                        item["status"] = "skipped"
                        item["skip_reason"] = "already_contacted"
                        break
                results["duplicate_contact"] = results.get("duplicate_contact", 0) + 1
                continue
        if i > 0 and live:
            delay = random.uniform(lo, hi)
            logger.info("sleep %.1fs before next DM", delay)
            await asyncio.sleep(delay)
        try:
            result = await _send_one(cfg, state, accounts, plan, live=live)
        except FloodWaitError:
            results["floodwait"] = results.get("floodwait", 0) + 1
            _note_send_result(state, cfg, "floodwait_stop", writer=writer or None)
            results["halted_stop"] = results.get("halted_stop", 0) + 1
            save_state(cfg, state)
            break
        results[result] = results.get(result, 0) + 1
        if _note_send_result(state, cfg, result, writer=writer or None):
            results["halted_stop"] = results.get("halted_stop", 0) + 1
            save_state(cfg, state)
            break
        save_state(cfg, state)

    logger.info("send done live=%s results=%s", live, results)
    return 0


async def cmd_followup_async(
    cfg: Dict[str, Any], state: Dict[str, Any], limit: int, live: bool
) -> int:
    """Continue DM dialog after first_touch: AI replies + soft warm-up to Lead Hunter."""
    if live and not cfg.get("send_enabled"):
        logger.error("Refusing live followup: send_enabled=false in config")
        return 2
    restored = _maybe_restore_expired_demotions(cfg, state)
    if restored:
        save_state(cfg, state)
    if not _within_work_hours(cfg):
        local = _now().astimezone(_tzinfo(cfg))
        logger.info("Outside work hours (%s). Skip followup.", local.strftime("%Y-%m-%d %H:%M %Z"))
        return 0

    dcfg = dialog_cfg(cfg)
    ai_enabled = bool(dcfg.get("enabled", True))
    max_ai = int(dcfg.get("max_ai_replies_per_dialog") or 8)
    run_cap = min(limit, int(dcfg.get("max_dialogs_per_run") or limit or 6))

    accounts = load_accounts(cfg)
    sent = state.setdefault("sent", {})
    candidates: List[Tuple[str, Dict[str, Any]]] = []
    for lead_id, row in sent.items():
        stage = row.get("stage")
        if stage in TERMINAL_DIALOG_STAGES:
            continue
        if stage not in ACTIVE_DIALOG_STAGES:
            continue
        if row.get("followup_skipped") in {"privacy", "missing_writer_account", "dead_peer"}:
            continue
        if not row.get("writer") or not row.get("lead"):
            continue
        if _blocks_followup(cfg, state, str(row["writer"])):
            continue
        if int(row.get("dialog_replies") or 0) >= max_ai:
            row["stage"] = "closed"
            row["closed_reason"] = "max_ai_replies"
            continue
        candidates.append((lead_id, row))

    candidates.sort(
        key=lambda x: str(x[1].get("last_inbound_at") or x[1].get("at") or ""),
        reverse=True,
    )
    # Reply-first, but keep a tiny reserved window for soft nudges so they are not starved.
    nudge_reserve = min(int((_nudge_cfg(cfg).get("max_per_run") or 2)), max(0, run_cap // 3))
    reply_cap = max(1, run_cap - nudge_reserve)
    primary = candidates[:reply_cap]
    primary_ids = {lid for lid, _ in primary}
    nudge_pool = [
        (lid, row)
        for lid, row in candidates
        if lid not in primary_ids
        and _nudge_eligible(cfg, state, row, nudges_this_run=0)
    ]
    nudge_pool.sort(
        key=lambda x: str(x[1].get("last_outbound_at") or x[1].get("at") or ""),
    )
    candidates = primary + nudge_pool[:nudge_reserve]
    if not candidates:
        logger.info("followup/dialog: nothing pending")
        save_state(cfg, state)
        return 0

    results: Dict[str, int] = {}
    processed = 0
    nudges_this_run = 0
    ncfg = _nudge_cfg(cfg)

    async def _maybe_send_soft_nudge(
        *,
        client: TelegramClient,
        entity: Any,
        lead_id: str,
        row: Dict[str, Any],
        lead: Dict[str, Any],
        writer: str,
    ) -> bool:
        """Return True if a soft nudge was sent (or dry-run counted)."""
        nonlocal nudges_this_run, processed
        if not _nudge_eligible(cfg, state, row, nudges_this_run=nudges_this_run):
            return False
        text, meta = _soft_offer_nudge_text(cfg, lead)
        if not live:
            logger.info(
                "DRY-RUN soft_offer_nudge writer=%s lead=%s stage=%s",
                writer,
                lead_id[:12],
                row.get("stage"),
            )
            results["nudge_dry_run"] = results.get("nudge_dry_run", 0) + 1
            nudges_this_run += 1
            return True

        delay_lo = float(ncfg.get("extra_delay_min_sec") or 90)
        delay_hi = float(ncfg.get("extra_delay_max_sec") or 180)
        if delay_hi < delay_lo:
            delay_hi = delay_lo
        await asyncio.sleep(random.uniform(delay_lo, delay_hi))
        await client.send_message(entity, text)

        offer = resolve_offer(cfg, lead)
        row["dialog_replies"] = int(row.get("dialog_replies") or 0) + 1
        row["last_outbound_at"] = _now().isoformat()
        row["last_outbound_text"] = text
        row["last_ai_meta"] = meta
        row["offer_link_sent"] = True
        row["bot_link_sent"] = True
        row["bot_link_sent_at"] = _now().isoformat()
        row["offer_url"] = meta.get("offer_url") or offer["url"]
        row["offer_track"] = offer["track"]
        row["stage"] = "soft_offer"
        row["offer_nudge_count"] = int(row.get("offer_nudge_count") or 0) + 1
        row["offer_nudge_sent_at"] = _now().isoformat()
        _bump_daily_nudge(state, writer)
        nudges_this_run += 1
        processed += 1
        results["soft_offer_nudge"] = results.get("soft_offer_nudge", 0) + 1
        results[f"soft_offer_{offer['track']}"] = (
            results.get(f"soft_offer_{offer['track']}", 0) + 1
        )
        logger.info(
            "soft_offer_nudge writer=%s lead=%s track=%s (gentle, 1x)",
            writer,
            lead_id[:12],
            offer["track"],
        )
        return True

    for i, (lead_id, row) in enumerate(candidates):
        writer = str(row["writer"])
        lead = dict(row.get("lead") or {})
        if writer not in accounts:
            row["followup_skipped"] = "missing_writer_account"
            results["missing_account"] = results.get("missing_account", 0) + 1
            continue

        if not live:
            logger.info(
                "DRY-RUN dialog check writer=%s contact=%s stage=%s ai=%s nudge_ok=%s",
                writer,
                row.get("contact_key"),
                row.get("stage"),
                ai_enabled,
                _nudge_eligible(cfg, state, row, nudges_this_run=nudges_this_run),
            )
            results["dry_run"] = results.get("dry_run", 0) + 1
            continue

        if processed > 0:
            await asyncio.sleep(random.uniform(45.5, 120.7))

        client = _client(accounts[writer])
        try:
            await client.connect()
            if not await client.is_user_authorized():
                _pause_account(state, writer, 24, "not authorized")
                results["not_authorized"] = results.get("not_authorized", 0) + 1
                continue

            entity = await _resolve_peer(client, lead, row.get("contact_key"))
            peer_uname = lead.get("sender_username")
            if not peer_uname:
                ckey = str(row.get("contact_key") or "")
                if ckey.startswith("user:"):
                    peer_uname = ckey.split(":", 1)[1]
            if _entity_is_bot(cfg, entity) or _username_looks_like_bot(cfg, peer_uname):
                _mark_peer_is_bot(row, reason="telegram_bot_entity")
                results["peer_is_bot"] = results.get("peer_is_bot", 0) + 1
                logger.info(
                    "close peer_is_bot writer=%s lead=%s contact=%s",
                    writer,
                    lead_id[:12],
                    row.get("contact_key"),
                )
                continue

            history, raw_msgs = await _load_private_history(client, entity, limit=24)
            first_touch_at = _parse_ts(row.get("at"))
            if first_touch_at:
                history = []
                for msg in reversed(raw_msgs):
                    text_msg = (msg.message or "").strip()
                    if not text_msg:
                        continue
                    if _msg_dt(msg) < first_touch_at - timedelta(seconds=3):
                        continue
                    history.append(
                        {
                            "role": "assistant" if bool(getattr(msg, "out", False)) else "user",
                            "content": text_msg,
                        }
                    )
            inbound = _has_unanswered_inbound(raw_msgs, since=first_touch_at)
            if inbound is None:
                if await _maybe_send_soft_nudge(
                    client=client,
                    entity=entity,
                    lead_id=lead_id,
                    row=row,
                    lead=lead,
                    writer=writer,
                ):
                    continue
                results["waiting_reply"] = results.get("waiting_reply", 0) + 1
                continue

            inbound_text = (inbound.message or "").strip()
            inbound_id = int(getattr(inbound, "id", 0) or 0)
            if inbound_id and inbound_id == int(row.get("last_answered_inbound_id") or 0):
                if await _maybe_send_soft_nudge(
                    client=client,
                    entity=entity,
                    lead_id=lead_id,
                    row=row,
                    lead=lead,
                    writer=writer,
                ):
                    continue
                results["waiting_reply"] = results.get("waiting_reply", 0) + 1
                continue

            row["last_inbound_at"] = _msg_dt(inbound).isoformat()
            row["last_inbound_id"] = inbound_id
            row["last_inbound_text"] = inbound_text[:500]

            if _inbound_looks_like_bot(cfg, inbound_text, inbound):
                # Не спорим с чужим ботом в личке — тихо закрываем.
                _mark_peer_is_bot(row, reason="bot_inbound_pattern")
                row["last_answered_inbound_id"] = inbound_id
                results["peer_is_bot"] = results.get("peer_is_bot", 0) + 1
                logger.info(
                    "close bot-like inbound writer=%s lead=%s text=%r",
                    writer,
                    lead_id[:12],
                    inbound_text[:80],
                )
                continue

            writer_gender = _writer_gender(cfg, accounts, writer)
            gender_tokens = gender_copy_tokens(writer_gender)
            if is_opt_out(inbound_text) or is_closed_reply(inbound_text):
                bye = (
                    f"Ок, {gender_tokens['understood']}, больше не пишу. Хорошего дня."
                    if is_opt_out(inbound_text)
                    else scripted_dialog_reply(
                        cfg,
                        lead=lead,
                        history=history,
                        offer=resolve_offer(cfg, lead),
                        action="close",
                        speaker_gender=writer_gender,
                    )
                )
                await asyncio.sleep(random.uniform(2.5, 6.2))
                await client.send_message(entity, bye)
                row["stage"] = "opt_out" if is_opt_out(inbound_text) else "closed"
                row["opt_out_at"] = _now().isoformat()
                row["last_answered_inbound_id"] = inbound_id
                row["dialog_replies"] = int(row.get("dialog_replies") or 0) + 1
                results["opt_out" if is_opt_out(inbound_text) else "closed"] = (
                    results.get("opt_out" if is_opt_out(inbound_text) else "closed", 0) + 1
                )
                processed += 1
                logger.info(
                    "close reply writer=%s lead=%s opt_out=%s",
                    writer,
                    lead_id[:12],
                    is_opt_out(inbound_text),
                )
                continue

            inbound_count = sum(1 for m in history if m.get("role") == "user")
            our_replies = int(row.get("dialog_replies") or 0)
            offer = resolve_offer(cfg, lead)
            row["offer_track"] = offer["track"]
            offer_link_sent = bool(row.get("offer_link_sent") or row.get("bot_link_sent")) or (
                str(row.get("stage")) in {"soft_offer", "followup_sent"}
            )

            action = dialog_next_action(
                lead=lead,
                history=history,
                offer=offer,
                offer_link_sent=offer_link_sent,
            )
            text = ""
            meta = {
                "contains_bot_link": False,
                "contains_offer_link": False,
                "offer_track": offer["track"],
                "offer_url": offer["url"],
                "speaker_gender": writer_gender,
                "dialog_action": action,
            }
            if ai_enabled and action in {"qualify", "recommend", "continue"}:
                try:
                    text, meta = await generate_reply(
                        cfg,
                        lead=lead,
                        history=history,
                        inbound_count=inbound_count,
                        our_replies=our_replies,
                        bot_link_sent=offer_link_sent,
                        offer_link_sent=offer_link_sent,
                        speaker_account=accounts.get(writer),
                        speaker_session=writer,
                        speaker_gender=writer_gender,
                    )
                    meta["dialog_action"] = action
                except Exception as e:
                    logger.exception("AI reply failed lead=%s: %s", lead_id[:12], e)
                    results["ai_error"] = results.get("ai_error", 0) + 1
                    text = ""
            if not text:
                text = scripted_dialog_reply(
                    cfg,
                    lead=lead,
                    history=history,
                    offer=offer,
                    action=action,
                    speaker_gender=writer_gender,
                )
                meta["fallback"] = True
            has_link = text_contains_offer_link(text, offer, cfg)
            if action != "recommend" and has_link:
                text = scripted_dialog_reply(
                    cfg,
                    lead=lead,
                    history=history,
                    offer=offer,
                    action=action,
                    speaker_gender=writer_gender,
                )
                has_link = False
                meta["fallback"] = True
            if action == "recommend" and not has_link:
                text = (
                    text.rstrip()
                    + "\n\n"
                    + scripted_dialog_reply(
                        cfg,
                        lead=lead,
                        history=history,
                        offer=offer,
                        action="recommend",
                        speaker_gender=writer_gender,
                    )
                )
                has_link = True
            meta["contains_bot_link"] = has_link
            meta["contains_offer_link"] = has_link
            meta["offer_url"] = offer["url"]

            await asyncio.sleep(random.uniform(2.5, 7.2))
            await client.send_message(entity, text)

            our_replies += 1
            row["dialog_replies"] = our_replies
            row["last_outbound_at"] = _now().isoformat()
            row["last_outbound_text"] = text
            row["last_answered_inbound_id"] = inbound_id
            row["last_ai_meta"] = meta
            if not row.get("followup_sent_at"):
                row["followup_sent_at"] = _now().isoformat()

            if action == "close":
                row["stage"] = "closed"
                row["closed_reason"] = "not_qualified"
                results["closed"] = results.get("closed", 0) + 1
            elif meta.get("contains_offer_link") or meta.get("contains_bot_link"):
                row["offer_link_sent"] = True
                row["bot_link_sent"] = True
                row["bot_link_sent_at"] = _now().isoformat()
                row["offer_url"] = meta.get("offer_url") or offer["url"]
                row["stage"] = "soft_offer"
                results[f"soft_offer_{offer['track']}"] = (
                    results.get(f"soft_offer_{offer['track']}", 0) + 1
                )
            else:
                row["stage"] = "dialog"
                results[f"dialog_{offer['track']}"] = (
                    results.get(f"dialog_{offer['track']}", 0) + 1
                )

            processed += 1
            logger.info(
                "dialog reply writer=%s lead=%s stage=%s track=%s link=%s",
                writer,
                lead_id[:12],
                row.get("stage"),
                offer["track"],
                bool(meta.get("contains_offer_link") or meta.get("contains_bot_link")),
            )
        except PeerFloodError:
            _note_send_result(state, cfg, "peer_flood", writer=writer)
            results["peer_flood"] = results.get("peer_flood", 0) + 1
            # бережём остальные акки — стоп followup run + halt рассылки
            break
        except UserPrivacyRestrictedError:
            row["followup_skipped"] = "privacy"
            row["stage"] = "privacy"
            results["privacy"] = results.get("privacy", 0) + 1
        except Exception as e:
            logger.exception("dialog failed lead=%s: %s", lead_id, e)
            row["followup_error"] = str(e)
            results["error"] = results.get("error", 0) + 1
        finally:
            try:
                await client.disconnect()
            except Exception:
                pass
            save_state(cfg, state)

    logger.info("followup/dialog done live=%s results=%s", live, results)
    return 0



def cmd_status(cfg: Dict[str, Any], state: Dict[str, Any]) -> int:
    restored = _maybe_restore_expired_demotions(cfg, state)
    if restored:
        save_state(cfg, state)
    queue = state.get("queue") or []
    by_status: Dict[str, int] = {}
    for item in queue:
        st = str(item.get("status") or "?")
        by_status[st] = by_status.get(st, 0) + 1
    print("send_enabled:", cfg.get("send_enabled"))
    print("send_halted:", state.get("send_halted"))
    print("consecutive_complaints:", state.get("consecutive_complaints") or 0)
    print("recovery:", _recovery(cfg))
    print("mix_rotation:", _mix_rotation_cfg(cfg))
    print("restored_now:", restored)
    print("last_writers_restored:", state.get("last_writers_restored"))
    print("demoted_to_join:", state.get("demoted_to_join") or {})
    print("healthy_writers:", _healthy_writers(cfg, state))
    print(
        "mix_resting:",
        [
            w
            for w in (cfg.get("writers") or [])
            if _is_mix_resting(state, str(w)) and _is_account_paused(state, str(w))
        ],
    )
    print("last_auto_resume_at:", state.get("last_auto_resume_at"))
    print("day:", _day_key())
    print("work_hours_ok:", _within_work_hours(cfg))
    print("rules:", _rules(cfg))
    print("queue_by_status:", by_status)
    sent = state.get("sent") or {}
    print("sent_total:", len(sent))
    print("dialog_enabled:", bool((cfg.get("dialog") or {}).get("enabled", True)))
    stage_counts: Dict[str, int] = {}
    for v in sent.values():
        stg = str(v.get("stage") or "first_touch")
        stage_counts[stg] = stage_counts.get(stg, 0) + 1
    print("dialog_stages:", stage_counts)
    print(
        "followup_sent:",
        sum(1 for v in sent.values() if v.get("followup_sent_at")),
    )
    print(
        "bot_link_sent:",
        sum(1 for v in sent.values() if v.get("bot_link_sent") or v.get("offer_link_sent")),
    )
    offer_tracks: Dict[str, int] = {}
    for v in sent.values():
        tr = str(v.get("offer_track") or "?")
        offer_tracks[tr] = offer_tracks.get(tr, 0) + 1
    print("offer_tracks:", offer_tracks)
    print(
        "active_dialog_candidates:",
        sum(
            1
            for v in sent.values()
            if v.get("stage") in ACTIVE_DIALOG_STAGES
            and v.get("writer")
            and v.get("lead")
            and not _blocks_followup(cfg, state, str(v.get("writer")))
        ),
    )
    print(
        "soft_offer_nudge_ready:",
        sum(1 for v in sent.values() if _nudge_eligible(cfg, state, v, nudges_this_run=0)),
    )
    print("soft_offer_nudge_cfg:", _nudge_cfg(cfg) or {})
    print("daily_nudges:", (state.get("daily_nudges") or {}).get(_day_key()) or {})
    print("contacted_total:", len(state.get("contacted") or {}))
    print("daily:", (state.get("daily") or {}).get(_day_key()) or {})
    print("paused:", state.get("paused_accounts") or {})
    writers = cfg.get("writers") or []
    accounts = load_accounts(cfg)
    for w in writers:
        acc = accounts.get(w)
        print(
            f"writer {w}: session={'yes' if acc and acc.get('string_session') else 'no'} "
            f"proxy={'yes' if acc and acc.get('proxy') else 'no'} "
            f"today={_daily_count(state, w)} "
            f"pause={_is_account_paused(state, w) or '-'}"
        )
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Lead Hunter DM outreach")
    parser.add_argument(
        "command",
        choices=("ingest", "plan", "send", "followup", "status"),
    )
    parser.add_argument("--config", default=str(DEFAULT_CFG))
    parser.add_argument("--limit", type=int, default=2)
    parser.add_argument(
        "--live",
        action="store_true",
        help="Really send (also requires send_enabled=true)",
    )
    args = parser.parse_args()

    cfg = load_cfg(Path(args.config))
    state = load_state(cfg)

    if args.command == "ingest":
        return cmd_ingest(cfg, state)
    if args.command == "plan":
        return cmd_plan(cfg, state, limit=args.limit)
    if args.command == "status":
        return cmd_status(cfg, state)
    if args.command == "send":
        with outreach_run_lock("send") as got_lock:
            if not got_lock:
                return 0
            return asyncio.run(
                cmd_send_async(cfg, state, limit=args.limit, live=args.live)
            )
    if args.command == "followup":
        with outreach_run_lock("followup") as got_lock:
            if not got_lock:
                return 0
            return asyncio.run(
                cmd_followup_async(cfg, state, limit=args.limit, live=args.live)
            )
    return 1


if __name__ == "__main__":
    sys.exit(main())
