"""chat_messages: saved Ask conversations

Revision ID: 0003
Revises: 0002
"""

import sqlalchemy as sa
from alembic import op

import cloudragx.db.base

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "chat_messages",
        sa.Column("id", sa.String(32), primary_key=True),
        sa.Column("org_id", sa.String(32), sa.ForeignKey("organizations.id"), nullable=False),
        sa.Column("env_id", sa.String(32), sa.ForeignKey("environments.id"), nullable=False),
        sa.Column("user_id", sa.String(32), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("conversation_id", sa.String(32), nullable=False),
        sa.Column("role", sa.String(20), nullable=False),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("reply", sa.JSON(), nullable=True),
        sa.Column("created_at", cloudragx.db.base.UTCDateTime(timezone=True), nullable=False),
    )
    for col in ("org_id", "env_id", "user_id", "conversation_id"):
        op.create_index(f"ix_chat_messages_{col}", "chat_messages", [col])


def downgrade() -> None:
    op.drop_table("chat_messages")
