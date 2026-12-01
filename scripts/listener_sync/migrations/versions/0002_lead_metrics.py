"""Add listener memberships and lead events.

Revision ID: 0002_lead_metrics
Revises: 0001_listener_tables
Create Date: 2026-12-01
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import ARRAY

revision = "0002_lead_metrics"
down_revision = "0001_listener_tables"
branch_labels = None
depends_on = None

SCHEMA = "monitoring"


def upgrade() -> None:
    op.create_table(
        "listener_memberships",
        sa.Column("listener_name", sa.Text, primary_key=True),
        sa.Column("chat_id", sa.BigInteger, primary_key=True),
        sa.Column("is_muted", sa.Boolean, nullable=False, server_default=sa.false()),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        schema=SCHEMA,
    )
    op.create_index(
        "ix_listener_memberships_chat_id",
        "listener_memberships",
        ["chat_id"],
        schema=SCHEMA,
    )

    op.create_table(
        "lead_events",
        sa.Column("id", sa.BigInteger, primary_key=True, autoincrement=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column("message_at", sa.DateTime(timezone=True)),
        sa.Column("latency_ms", sa.Integer),
        sa.Column("chat_id", sa.BigInteger),
        sa.Column("chat_title", sa.Text),
        sa.Column("listener_name", sa.Text),
        sa.Column("niches", ARRAY(sa.Text)),
        sa.Column("country", sa.Text),
        sa.Column("message_type", sa.Text),
        sa.Column("confidence", sa.Integer),
        sa.Column("subscribers_matched", sa.Integer, nullable=False, server_default="0"),
        sa.Column("delivered", sa.Integer, nullable=False, server_default="0"),
        sa.Column("outcome", sa.Text, nullable=False),
        sa.Column("message_hash", sa.Text),
        sa.Column("sender_id", sa.BigInteger),
        schema=SCHEMA,
    )
    for col in ("created_at", "chat_id", "listener_name"):
        op.create_index(f"ix_lead_events_{col}", "lead_events", [col], schema=SCHEMA)


def downgrade() -> None:
    op.drop_table("lead_events", schema=SCHEMA)
    op.drop_table("listener_memberships", schema=SCHEMA)
