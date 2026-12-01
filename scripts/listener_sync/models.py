"""ORM models for the ``monitoring`` schema in ``bali_bot``."""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import BigInteger, Boolean, DateTime, Integer, MetaData, Text, func
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from scripts.listener_sync.config import SCHEMA


class Base(DeclarativeBase):
    metadata = MetaData(schema=SCHEMA)


class ListenerChat(Base):
    """A chat known to the Lead Hunter monitor."""

    __tablename__ = "listener_chats"

    chat_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    title: Mapped[str | None] = mapped_column(Text)
    chat_type: Mapped[str | None] = mapped_column(Text)
    listener_name: Mapped[str | None] = mapped_column(Text, index=True)
    is_muted: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    in_partition: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    in_known_chats: Mapped[bool] = mapped_column(
        Boolean, default=False, nullable=False
    )
    is_present: Mapped[bool] = mapped_column(
        Boolean, default=True, nullable=False, index=True
    )
    first_seen: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class ListenerAccount(Base):
    """A Telegram account used as a listen-only monitor client.

    Session strings and proxy credentials stay in the JSON file on purpose.
    """

    __tablename__ = "listener_accounts"

    session_name: Mapped[str] = mapped_column(Text, primary_key=True)
    role: Mapped[str | None] = mapped_column(Text)
    note: Mapped[str | None] = mapped_column(Text)
    proxy_host: Mapped[str | None] = mapped_column(Text)
    is_primary: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    in_accounts_file: Mapped[bool] = mapped_column(
        Boolean, default=False, nullable=False
    )
    in_partition: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    chats_assigned: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    is_present: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class ListenerMembership(Base):
    """Which listener account is a member of which chat (refreshed on monitor start)."""

    __tablename__ = "listener_memberships"

    listener_name: Mapped[str] = mapped_column(Text, primary_key=True)
    chat_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    is_muted: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class LeadEvent(Base):
    """A classified lead and what happened to it, written by the monitor."""

    __tablename__ = "lead_events"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False, index=True
    )
    message_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    latency_ms: Mapped[int | None] = mapped_column(Integer)
    chat_id: Mapped[int | None] = mapped_column(BigInteger, index=True)
    chat_title: Mapped[str | None] = mapped_column(Text)
    listener_name: Mapped[str | None] = mapped_column(Text, index=True)
    niches: Mapped[list[str] | None] = mapped_column(ARRAY(Text))
    country: Mapped[str | None] = mapped_column(Text)
    message_type: Mapped[str | None] = mapped_column(Text)
    confidence: Mapped[int | None] = mapped_column(Integer)
    subscribers_matched: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    delivered: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    outcome: Mapped[str] = mapped_column(Text, nullable=False)
    message_hash: Mapped[str | None] = mapped_column(Text)
    sender_id: Mapped[int | None] = mapped_column(BigInteger)


class ListenerSyncRun(Base):
    """Audit row for every sync attempt."""

    __tablename__ = "listener_sync_runs"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    status: Mapped[str] = mapped_column(Text, nullable=False)
    error: Mapped[str | None] = mapped_column(Text)
    partition_updated_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True)
    )
    chats_listened: Mapped[int | None] = mapped_column(Integer)
    chats_muted: Mapped[int | None] = mapped_column(Integer)
    chats_known: Mapped[int | None] = mapped_column(Integer)
    chats_total: Mapped[int | None] = mapped_column(Integer)
    listeners_live: Mapped[int | None] = mapped_column(Integer)
    accounts_total: Mapped[int | None] = mapped_column(Integer)
