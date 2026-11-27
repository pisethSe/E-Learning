"""Store oversized files as ordered Cloudinary parts.

Revision ID: 202605270002
Revises: 202605270001
Create Date: 2026-05-27
"""

from alembic import op
import sqlalchemy as sa


revision = "202605270002"
down_revision = "202605270001"
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if inspector.has_table("resource_chunks"):
        return

    op.create_table(
        "resource_chunks",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "resource_id",
            sa.Integer(),
            sa.ForeignKey("resources.id", ondelete="CASCADE"),
            nullable=False,
            index=True,
        ),
        sa.Column("part_index", sa.Integer(), nullable=False),
        sa.Column("cloudinary_public_id", sa.String(length=500), nullable=False),
        sa.Column("byte_size", sa.Integer(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
        ),
    )
    op.create_index(
        "ix_resource_chunks_resource_id",
        "resource_chunks",
        ["resource_id"],
    )


def downgrade():
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if not inspector.has_table("resource_chunks"):
        return

    op.drop_index("ix_resource_chunks_resource_id", table_name="resource_chunks")
    op.drop_table("resource_chunks")