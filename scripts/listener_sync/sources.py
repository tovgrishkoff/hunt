"""Read-only parsing of the monitor's JSON state into a secret-free snapshot."""

from __future__ import annotations

import json
import random
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from loguru import logger

PRIMARY_LISTENER = "primary_monitor_session"


@dataclass(frozen=True)
class ChatRow:
    chat_id: int
    title: str | None
    chat_type: str | None
    listener_name: str | None
    is_muted: bool
    in_partition: bool
    in_known_chats: bool
    first_seen: datetime | None


@dataclass(frozen=True)
class AccountRow:
    session_name: str
    role: str | None
    note: str | None
    proxy_host: str | None
    is_primary: bool
    in_accounts_file: bool
    in_partition: bool
    chats_assigned: int


@dataclass
class Snapshot:
    partition_updated_at: datetime | None
    chats: list[ChatRow] = field(default_factory=list)
    accounts: list[AccountRow] = field(default_factory=list)

    @property
    def chats_listened(self) -> int:
        return sum(
            1 for c in self.chats if c.in_partition and c.listener_name and not c.is_muted
        )

    @property
    def chats_muted(self) -> int:
        return sum(1 for c in self.chats if c.is_muted)

    @property
    def chats_known(self) -> int:
        return sum(1 for c in self.chats if c.in_known_chats)

    @property
    def listeners_live(self) -> int:
        return sum(1 for a in self.accounts if a.in_partition)


def read_json(path: Path, attempts: int = 3) -> Any:
    """Read a JSON file, retrying when the monitor is mid-write.

    Args:
        path: File to read.
        attempts: How many parse attempts before giving up.

    Returns:
        Parsed JSON.

    Raises:
        json.JSONDecodeError: If the file stays unparsable.
        FileNotFoundError: If the file does not exist.
    """
    for attempt in range(1, attempts + 1):
        try:
            with path.open("r", encoding="utf-8") as fh:
                return json.load(fh)
        except json.JSONDecodeError:
            if attempt == attempts:
                raise
            delay = random.uniform(1.5, 4.0)
            logger.warning(
                "action=read_json path={} attempt={} decode failed, retry in {:.1f}s",
                path,
                attempt,
                delay,
            )
            time.sleep(delay)
    raise RuntimeError("unreachable")


def _parse_dt(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None


def _proxy_host(proxy: Any) -> str | None:
    if not isinstance(proxy, dict):
        return None
    addr = proxy.get("addr")
    port = proxy.get("port")
    if not addr:
        return None
    return f"{addr}:{port}" if port else str(addr)


def build_snapshot(
    partition_path: Path, accounts_path: Path, known_chats_path: Path
) -> Snapshot:
    """Combine partition, accounts and known chats into one snapshot.

    Args:
        partition_path: ``listener_chat_partition.json``.
        accounts_path: ``listener_accounts.json``.
        known_chats_path: ``known_chats.json``.

    Returns:
        Snapshot with chats and accounts, without session strings or passwords.
    """
    partition = read_json(partition_path)
    accounts_raw = read_json(accounts_path)
    known = read_json(known_chats_path)

    owners: dict[str, str] = {str(k): str(v) for k, v in partition["owners"].items()}
    muted = {str(c) for c in partition.get("muted_chats", [])}
    listeners: dict[str, list[str]] = {
        str(name): [str(c) for c in chats]
        for name, chats in partition.get("listeners", {}).items()
    }

    chat_ids = set(owners) | set(known)
    chats = []
    for raw_id in sorted(chat_ids, key=int):
        meta = known.get(raw_id) or {}
        chats.append(
            ChatRow(
                chat_id=int(raw_id),
                title=meta.get("title"),
                chat_type=meta.get("type"),
                listener_name=owners.get(raw_id),
                is_muted=raw_id in muted,
                in_partition=raw_id in owners,
                in_known_chats=raw_id in known,
                first_seen=_parse_dt(meta.get("first_seen")),
            )
        )

    accounts: list[AccountRow] = [
        AccountRow(
            session_name=PRIMARY_LISTENER,
            role="primary",
            note="file session monitor_session.session",
            proxy_host=None,
            is_primary=True,
            in_accounts_file=False,
            in_partition=PRIMARY_LISTENER in listeners,
            chats_assigned=len(listeners.get(PRIMARY_LISTENER, [])),
        )
    ]
    for row in accounts_raw:
        name = str(row["session_name"])
        accounts.append(
            AccountRow(
                session_name=name,
                role=row.get("role"),
                note=row.get("note"),
                proxy_host=_proxy_host(row.get("proxy")),
                is_primary=False,
                in_accounts_file=True,
                in_partition=name in listeners,
                chats_assigned=len(listeners.get(name, [])),
            )
        )
    seen = {a.session_name for a in accounts}
    for name in sorted(set(listeners) - seen):
        accounts.append(
            AccountRow(
                session_name=name,
                role=None,
                note="present in partition only",
                proxy_host=None,
                is_primary=False,
                in_accounts_file=False,
                in_partition=True,
                chats_assigned=len(listeners[name]),
            )
        )

    return Snapshot(
        partition_updated_at=_parse_dt(partition.get("updated_at")),
        chats=chats,
        accounts=accounts,
    )
