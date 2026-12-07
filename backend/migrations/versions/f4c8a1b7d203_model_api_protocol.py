"""Add an explicit text API protocol; auto preserves existing routing.

Revision ID: f4c8a1b7d203
Revises: a8d5c2e7f901
Create Date: 2026-12-03
"""

from alembic import op
import sqlalchemy as sa

revision = "f4c8a1b7d203"
down_revision = "a8d5c2e7f901"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("model_configs", sa.Column("api_protocol", sa.String(), nullable=False, server_default="auto"))


def downgrade() -> None:
    with op.batch_alter_table("model_configs") as batch_op:
        batch_op.drop_column("api_protocol")
