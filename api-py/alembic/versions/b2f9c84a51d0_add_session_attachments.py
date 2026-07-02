"""add session_attachments table

Revision ID: b2f9c84a51d0
Revises: af21de4179c8
Create Date: 2026-06-08 15:15:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "b2f9c84a51d0"
down_revision: Union[str, Sequence[str], None] = "af21de4179c8"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "session_attachments",
        sa.Column("id", sa.String(length=40), nullable=False),
        sa.Column("session_id", sa.String(length=40), nullable=False),
        sa.Column("user_id", sa.String(length=128), nullable=False),
        sa.Column("name", sa.String(length=255), nullable=False),
        sa.Column("mime_type", sa.String(length=128), nullable=False),
        sa.Column("size_bytes", sa.BigInteger(), nullable=False),
        sa.Column("sha256", sa.String(length=64), nullable=False),
        sa.Column("blob_container", sa.String(length=128), nullable=False),
        sa.Column("blob_key", sa.String(length=512), nullable=False),
        sa.Column("redacted_fields", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(["session_id"], ["sessions.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    with op.batch_alter_table("session_attachments", schema=None) as batch_op:
        batch_op.create_index(
            "ix_session_attachments_session", ["session_id", "created_at"], unique=False
        )
        batch_op.create_index(
            "ix_session_attachments_user", ["user_id"], unique=False
        )


def downgrade() -> None:
    with op.batch_alter_table("session_attachments", schema=None) as batch_op:
        batch_op.drop_index("ix_session_attachments_user")
        batch_op.drop_index("ix_session_attachments_session")
    op.drop_table("session_attachments")
