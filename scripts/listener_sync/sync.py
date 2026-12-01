"""Sync Lead Hunter listener JSON state into ``monitoring.*`` tables.

The monitor keeps reading and writing its JSON files; this job only reads them.

Usage (from the ``mvp2105`` directory):
    scripts/listener_sync/.venv/bin/python -m scripts.listener_sync.sync [--dry-run]
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from dataclasses import asdict
from datetime import datetime, timezone
from typing import Any, Sequence

from loguru import logger
from sqlalchemy import and_, func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from scripts.listener_sync.config import Settings, get_settings
from scripts.listener_sync.models import ListenerAccount, ListenerChat, ListenerSyncRun
from scripts.listener_sync.sources import Snapshot, build_snapshot

BATCH_SIZE = 1000


class SnapshotGuardError(RuntimeError):
    """Raised when a snapshot looks truncated compared to the stored state."""


def setup_logging(settings: Settings) -> None:
    """Configure loguru for console and a rotating file.

    Args:
        settings: Sync settings with the log path.
    """
    logger.remove()
    logger.add(sys.stderr, level="INFO")
    settings.log_path.parent.mkdir(parents=True, exist_ok=True)
    logger.add(
        settings.log_path,
        level="INFO",
        rotation="10 MB",
        retention=5,
        backtrace=True,
        diagnose=False,
    )


def _batches(rows: Sequence[dict[str, Any]]) -> list[Sequence[dict[str, Any]]]:
    return [rows[i : i + BATCH_SIZE] for i in range(0, len(rows), BATCH_SIZE)]


async def _stored_listened(session: AsyncSession) -> int:
    stmt = select(func.count()).where(
        and_(
            ListenerChat.is_present.is_(True),
            ListenerChat.in_partition.is_(True),
            ListenerChat.listener_name.is_not(None),
            ListenerChat.is_muted.is_(False),
        )
    )
    return int((await session.execute(stmt)).scalar_one())


async def _db_chat_counts(session: AsyncSession) -> dict[str, int]:
    present = ListenerChat.is_present.is_(True)
    stmt = select(
        func.count().filter(
            and_(
                present,
                ListenerChat.in_partition.is_(True),
                ListenerChat.listener_name.is_not(None),
                ListenerChat.is_muted.is_(False),
            )
        ),
        func.count().filter(and_(present, ListenerChat.is_muted.is_(True))),
        func.count().filter(and_(present, ListenerChat.in_known_chats.is_(True))),
        func.count().filter(present),
    )
    listened, muted, known, total = (await session.execute(stmt)).one()
    return {
        "chats_listened": listened,
        "chats_muted": muted,
        "chats_known": known,
        "chats_total": total,
    }


async def _upsert_chats(session: AsyncSession, snapshot: Snapshot, now: datetime) -> None:
    await session.execute(update(ListenerChat).values(is_present=False))
    rows = [{**asdict(c), "is_present": True, "updated_at": now} for c in snapshot.chats]
    for batch in _batches(rows):
        stmt = insert(ListenerChat).values(list(batch))
        stmt = stmt.on_conflict_do_update(
            index_elements=[ListenerChat.chat_id],
            set_={
                "title": func.coalesce(stmt.excluded.title, ListenerChat.title),
                "chat_type": func.coalesce(stmt.excluded.chat_type, ListenerChat.chat_type),
                "listener_name": stmt.excluded.listener_name,
                "is_muted": stmt.excluded.is_muted,
                "in_partition": stmt.excluded.in_partition,
                "in_known_chats": stmt.excluded.in_known_chats,
                "first_seen": func.coalesce(
                    ListenerChat.first_seen, stmt.excluded.first_seen
                ),
                "is_present": True,
                "updated_at": now,
            },
        )
        await session.execute(stmt)


async def _upsert_accounts(
    session: AsyncSession, snapshot: Snapshot, now: datetime
) -> None:
    await session.execute(update(ListenerAccount).values(is_present=False))
    rows = [
        {**asdict(a), "is_present": True, "updated_at": now} for a in snapshot.accounts
    ]
    stmt = insert(ListenerAccount).values(rows)
    stmt = stmt.on_conflict_do_update(
        index_elements=[ListenerAccount.session_name],
        set_={
            "role": stmt.excluded.role,
            "note": stmt.excluded.note,
            "proxy_host": stmt.excluded.proxy_host,
            "is_primary": stmt.excluded.is_primary,
            "in_accounts_file": stmt.excluded.in_accounts_file,
            "in_partition": stmt.excluded.in_partition,
            "chats_assigned": stmt.excluded.chats_assigned,
            "is_present": True,
            "updated_at": now,
        },
    )
    await session.execute(stmt)


def _run_row(
    snapshot: Snapshot | None,
    started_at: datetime,
    status: str,
    error: str | None = None,
) -> ListenerSyncRun:
    return ListenerSyncRun(
        started_at=started_at,
        finished_at=datetime.now(timezone.utc),
        status=status,
        error=error,
        partition_updated_at=snapshot.partition_updated_at if snapshot else None,
        chats_listened=snapshot.chats_listened if snapshot else None,
        chats_muted=snapshot.chats_muted if snapshot else None,
        chats_known=snapshot.chats_known if snapshot else None,
        chats_total=len(snapshot.chats) if snapshot else None,
        listeners_live=snapshot.listeners_live if snapshot else None,
        accounts_total=len(snapshot.accounts) if snapshot else None,
    )


def _log_snapshot(snapshot: Snapshot) -> None:
    logger.info(
        "action=snapshot partition_updated_at={} listened={} muted={} known={} "
        "total={} listeners_live={} accounts={}",
        snapshot.partition_updated_at,
        snapshot.chats_listened,
        snapshot.chats_muted,
        snapshot.chats_known,
        len(snapshot.chats),
        snapshot.listeners_live,
        len(snapshot.accounts),
    )


async def run_sync(settings: Settings, dry_run: bool, force: bool) -> int:
    """Read JSON state and apply it to Postgres in one transaction.

    Args:
        settings: Sync settings.
        dry_run: Only parse and log counts, never touch the database.
        force: Skip the truncated-snapshot guard.

    Returns:
        Process exit code.
    """
    started_at = datetime.now(timezone.utc)
    snapshot: Snapshot | None = None
    try:
        snapshot = build_snapshot(
            settings.partition_path, settings.accounts_path, settings.known_chats_path
        )
    except Exception:
        logger.exception("action=build_snapshot failed")
        if dry_run:
            return 1

    if snapshot is not None:
        _log_snapshot(snapshot)
    if dry_run:
        return 0

    engine = create_async_engine(settings.database_url, pool_pre_ping=True)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    try:
        if snapshot is None:
            async with sessions.begin() as session:
                session.add(_run_row(None, started_at, "error", "snapshot unreadable"))
            return 1
        try:
            async with sessions.begin() as session:
                stored = await _stored_listened(session)
                now = datetime.now(timezone.utc)
                if settings.sync_chats:
                    floor = stored * settings.min_keep_ratio
                    if not force and stored and snapshot.chats_listened < floor:
                        raise SnapshotGuardError(
                            f"listened chats dropped {stored} -> {snapshot.chats_listened}"
                        )
                    await _upsert_chats(session, snapshot, now)
                await _upsert_accounts(session, snapshot, now)
                run = _run_row(snapshot, started_at, "ok")
                if not settings.sync_chats:
                    for key, value in (await _db_chat_counts(session)).items():
                        setattr(run, key, value)
                session.add(run)
            logger.info(
                "action=sync status=ok mode={} previous_listened={}",
                "chats+accounts" if settings.sync_chats else "accounts-only",
                stored,
            )
            return 0
        except Exception as exc:
            logger.exception("action=sync status=error")
            async with sessions.begin() as session:
                session.add(_run_row(snapshot, started_at, "error", str(exc)[:500]))
            return 1
    finally:
        await engine.dispose()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--force", action="store_true")
    args = parser.parse_args()
    settings = get_settings()
    setup_logging(settings)
    sys.exit(asyncio.run(run_sync(settings, args.dry_run, args.force)))


if __name__ == "__main__":
    main()
