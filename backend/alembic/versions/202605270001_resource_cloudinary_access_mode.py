"""Track Cloudinary access mode per resource.

Revision ID: 202605270001
Revises: 202605220002
Create Date: 2026-05-27
"""

from alembic import op
import sqlalchemy as sa


revision = "202605270001"
down_revision = "202605220002"
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    columns = {column["name"] for column in inspector.get_columns("resources")}

    if "cloudinary_access_mode" not in columns:
        op.add_column(
            "resources",
            sa.Column("cloudinary_access_mode", sa.String(length=20), nullable=True),
        )


def downgrade():
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    columns = {column["name"] for column in inspector.get_columns("resources")}

    if "cloudinary_access_mode" in columns:
        op.drop_column("resources", "cloudinary_access_mode")