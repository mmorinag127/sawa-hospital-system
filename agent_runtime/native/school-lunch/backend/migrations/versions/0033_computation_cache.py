"""Versioned derived results. No changes to business rows."""
from alembic import op
import sqlalchemy as sa

revision = "0033_computation_cache"
down_revision = "0032_route_source_references"
branch_labels = depends_on = None


def upgrade():
    op.create_table("computation_cache",
        sa.Column("slot", sa.String(255), primary_key=True),
        sa.Column("version", sa.String(64), nullable=False),
        sa.Column("body", sa.LargeBinary(), nullable=False),
        sa.Column("checksum", sa.String(64), nullable=False))


def downgrade():
    op.drop_table("computation_cache")
