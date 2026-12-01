"""Postgres backend for Lead Hunter listener chat state (``monitoring`` schema).

Enabled with ``LISTENER_STATE_BACKEND=postgres``. JSON files keep being written
in parallel, so switching back to ``json`` loses nothing. Every public method
swallows and logs its own errors: the monitor must keep listening even when
Postgres is unavailable.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
from datetime import datetime
from typing import Any

import asyncpg

logger = logging.getLogger(__name__)

BACKEND = os.getenv("LISTENER_STATE_BACKEND", "json").strip().lower()
SCHEMA = os.getenv("LISTENER_STATE_SCHEMA", "monitoring").strip()
MUTED_LABEL = "__muted__"
PRIMARY_LABEL = "primary_monitor_session"

if not re.fullmatch(r"[a-z_][a-z0-9_]*", SCHEMA):
    raise ValueError(f"Invalid LISTENER_STATE_SCHEMA: {SCHEMA!r}")


def enabled() -> bool:
    """Whether the Postgres backend is switched on."""
    return BACKEND == "postgres"


class ListenerStatePG:
    """Reads and writes listener chat state in ``<SCHEMA>.listener_*`` tables."""

    def __init__(self, dsn: str) -> None:
        self._dsn = dsn
        self._pool: asyncpg.Pool | None = None
        self._tasks: set[asyncio.Task] = set()

    async def connect(self) -> bool:
        """Open a small pool and verify the tables exist.

        Returns:
            True when the backend is usable.
        """
        try:
            self._pool = await asyncpg.create_pool(
                dsn=self._dsn, min_size=1, max_size=2, command_timeout=30
            )
            await self._pool.fetchval(
                f"SELECT count(*) FROM {SCHEMA}.listener_chats LIMIT 1"
            )
            return True
        except Exception as e:
            logger.error("[ListenerStatePG] connect failed, using JSON only: %s", e)
            await self.close()
            return False

    async def close(self) -> None:
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
        if self._pool is not None:
            try:
                await self._pool.close()
            except Exception:
                pass
            self._pool = None

    async def merge_known_chats(
        self, known_chats: dict[str, dict], monitored_chats: list[str]
    ) -> None:
        """Load known chats from Postgres into the in-memory structures.

        Chats present only in JSON are kept and backfilled into Postgres, so
        the merged set is never smaller than either source.

        Args:
            known_chats: In-memory ``known_chats`` dict, updated in place.
            monitored_chats: In-memory list of chat ids, updated in place.
        """
        if self._pool is None:
            return
        try:
            rows = await self._pool.fetch(
                f"SELECT chat_id, title, chat_type, first_seen "
                f"FROM {SCHEMA}.listener_chats WHERE in_known_chats"
            )
        except Exception as e:
            logger.error("[ListenerStatePG] load known chats failed: %s", e)
            return

        pg_ids = {str(r["chat_id"]) for r in rows}
        json_only = [cid for cid in known_chats if cid not in pg_ids]
        pg_count = len(rows)
        for r in rows:
            cid = str(r["chat_id"])
            if cid not in known_chats:
                known_chats[cid] = {
                    "title": r["title"],
                    "type": r["chat_type"] or "Private",
                    "first_seen": str(r["first_seen"]) if r["first_seen"] else None,
                }
        existing = set(monitored_chats)
        monitored_chats.extend(cid for cid in known_chats if cid not in existing)

        if json_only:
            await self._upsert_known(
                [
                    (
                        int(cid),
                        known_chats[cid].get("title"),
                        known_chats[cid].get("type"),
                        _parse_dt(known_chats[cid].get("first_seen")),
                    )
                    for cid in json_only
                    if cid.isdigit()
                ]
            )
        logger.info(
            "[ListenerStatePG] known chats: postgres=%s json_only_backfilled=%s total=%s",
            pg_count,
            len(json_only),
            len(known_chats),
        )

    async def save_partition(
        self, owners: dict[str, str], listener_chats: dict[str, set[str]]
    ) -> None:
        """Replace chat ownership and listener load with the fresh partition.

        Args:
            owners: chat_id -> listener label (``__muted__`` for muted chats).
            listener_chats: listener label -> exclusive chat ids.
        """
        if self._pool is None:
            return
        chat_rows = [
            (int(cid), label, label == MUTED_LABEL)
            for cid, label in owners.items()
            if str(cid).isdigit()
        ]
        account_rows = [
            (label, len(chats), label == PRIMARY_LABEL)
            for label, chats in listener_chats.items()
        ]
        try:
            async with self._pool.acquire() as conn:
                async with conn.transaction():
                    await conn.execute(
                        f"UPDATE {SCHEMA}.listener_chats "
                        f"SET in_partition = false, listener_name = NULL, "
                        f"is_muted = false, updated_at = now() "
                        f"WHERE in_partition OR is_muted OR listener_name IS NOT NULL"
                    )
                    await conn.executemany(
                        f"INSERT INTO {SCHEMA}.listener_chats "
                        f"(chat_id, listener_name, is_muted, in_partition, is_present) "
                        f"VALUES ($1, $2, $3, true, true) "
                        f"ON CONFLICT (chat_id) DO UPDATE SET "
                        f"listener_name = EXCLUDED.listener_name, "
                        f"is_muted = EXCLUDED.is_muted, in_partition = true, "
                        f"is_present = true, updated_at = now()",
                        chat_rows,
                    )
                    await conn.execute(
                        f"UPDATE {SCHEMA}.listener_accounts "
                        f"SET in_partition = false, chats_assigned = 0, updated_at = now()"
                    )
                    await conn.executemany(
                        f"INSERT INTO {SCHEMA}.listener_accounts "
                        f"(session_name, in_partition, chats_assigned, is_primary, is_present) "
                        f"VALUES ($1, true, $2, $3, true) "
                        f"ON CONFLICT (session_name) DO UPDATE SET "
                        f"in_partition = true, chats_assigned = EXCLUDED.chats_assigned, "
                        f"is_present = true, updated_at = now()",
                        account_rows,
                    )
            logger.info(
                "[ListenerStatePG] partition saved: chats=%s listeners=%s",
                len(chat_rows),
                len(account_rows),
            )
        except Exception as e:
            logger.error("[ListenerStatePG] save partition failed: %s", e)

    def record_known_chat(
        self, chat_id: str, title: str | None, chat_type: str, first_seen: Any
    ) -> None:
        """Persist a newly seen chat in the background."""
        if self._pool is None or not str(chat_id).isdigit():
            return
        row = (int(chat_id), title, chat_type, _parse_dt(first_seen))
        self._spawn(self._upsert_known([row]))

    def record_owner(self, chat_id: str, label: str) -> None:
        """Persist the owner of a chat claimed after the startup partition."""
        if self._pool is None or not str(chat_id).isdigit():
            return
        self._spawn(self._upsert_owner(int(chat_id), label))

    async def _upsert_known(self, rows: list[tuple]) -> None:
        if not rows or self._pool is None:
            return
        try:
            await self._pool.executemany(
                f"INSERT INTO {SCHEMA}.listener_chats "
                f"(chat_id, title, chat_type, first_seen, in_known_chats, is_present) "
                f"VALUES ($1, $2, $3, $4, true, true) "
                f"ON CONFLICT (chat_id) DO UPDATE SET "
                f"title = COALESCE(EXCLUDED.title, {SCHEMA}.listener_chats.title), "
                f"chat_type = COALESCE(EXCLUDED.chat_type, {SCHEMA}.listener_chats.chat_type), "
                f"first_seen = COALESCE({SCHEMA}.listener_chats.first_seen, EXCLUDED.first_seen), "
                f"in_known_chats = true, is_present = true, updated_at = now()",
                rows,
            )
        except Exception as e:
            logger.warning("[ListenerStatePG] upsert known chat failed: %s", e)

    async def _upsert_owner(self, chat_id: int, label: str) -> None:
        if self._pool is None:
            return
        try:
            await self._pool.execute(
                f"INSERT INTO {SCHEMA}.listener_chats "
                f"(chat_id, listener_name, is_muted, in_partition, is_present) "
                f"VALUES ($1, $2, $3, true, true) "
                f"ON CONFLICT (chat_id) DO UPDATE SET "
                f"listener_name = EXCLUDED.listener_name, is_muted = EXCLUDED.is_muted, "
                f"in_partition = true, is_present = true, updated_at = now()",
                chat_id,
                label,
                label == MUTED_LABEL,
            )
        except Exception as e:
            logger.warning("[ListenerStatePG] upsert owner failed: %s", e)

    def _spawn(self, coro) -> None:
        task = asyncio.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)


def _parse_dt(value: Any) -> datetime | None:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
