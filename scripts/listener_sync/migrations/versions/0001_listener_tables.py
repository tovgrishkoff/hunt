"""Create monitoring.listener_* tables.

Revision ID: 0001_listener_tables
Revises:
Create Date: 2026-12-01
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0001_listener_tables"
down_revision = None
branch_labels = None
depends_on = None

SCHEMA = "monitoring"


def _timestamps() -> list[sa.Column]:
    return [
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
    ]


def upgrade() -> None:
    op.create_table(
        "listener_chats",
        sa.Column("chat_id", sa.BigInteger, primary_key=True),
        sa.Column("title", sa.Text),
        sa.Column("chat_type", sa.Text),
        sa.Column("listener_name", sa.Text),
        sa.Column("is_muted", sa.Boolean, nullable=False, server_default=sa.false()),
        sa.Column(
            "in_partition", sa.Boolean, nullable=False, server_default=sa.false()
        ),
        sa.Column(
            "in_known_chats", sa.Boolean, nullable=False, server_default=sa.false()
        ),
        sa.Column("is_present", sa.Boolean, nullable=False, server_default=sa.true()),
        sa.Column("first_seen", sa.DateTime(timezone=True)),
        *_timestamps(),
        schema=SCHEMA,
    )
    op.create_index(
        "ix_listener_chats_listener_name",
        "listener_chats",
        ["listener_name"],
        schema=SCHEMA,
    )
    op.create_index(
        "ix_listener_chats_is_present", "listener_chats", ["is_present"], schema=SCHEMA
    )

    op.create_table(
        "listener_accounts",
        sa.Column("session_name", sa.Text, primary_key=True),
        sa.Column("role", sa.Text),
        sa.Column("note", sa.Text),
        sa.Column("proxy_host", sa.Text),
        sa.Column("is_primary", sa.Boolean, nullable=False, server_default=sa.false()),
        sa.Column(
            "in_accounts_file", sa.Boolean, nullable=False, server_default=sa.false()
        ),
        sa.Column(
            "in_partition", sa.Boolean, nullable=False, server_default=sa.false()
        ),
        sa.Column("chats_assigned", sa.Integer, nullable=False, server_default="0"),
        sa.Column("is_present", sa.Boolean, nullable=False, server_default=sa.true()),
        *_timestamps(),
        schema=SCHEMA,
    )

    op.create_table(
        "listener_sync_runs",
        sa.Column("id", sa.BigInteger, primary_key=True, autoincrement=True),
        sa.Column("started_at", sa.DateTime(timezone=True)),
        sa.Column("finished_at", sa.DateTime(timezone=True)),
        sa.Column("status", sa.Text, nullable=False),
        sa.Column("error", sa.Text),
        sa.Column("partition_updated_at", sa.DateTime(timezone=True)),
        sa.Column("chats_listened", sa.Integer),
        sa.Column("chats_muted", sa.Integer),
        sa.Column("chats_known", sa.Integer),
        sa.Column("chats_total", sa.Integer),
        sa.Column("listeners_live", sa.Integer),
        sa.Column("accounts_total", sa.Integer),
        schema=SCHEMA,
    )
    op.create_index(
        "ix_listener_sync_runs_finished_at",
        "listener_sync_runs",
        ["finished_at"],
        schema=SCHEMA,
    )


def downgrade() -> None:
    op.drop_table("listener_sync_runs", schema=SCHEMA)
    op.drop_table("listener_accounts", schema=SCHEMA)
    op.drop_table("listener_chats", schema=SCHEMA)
