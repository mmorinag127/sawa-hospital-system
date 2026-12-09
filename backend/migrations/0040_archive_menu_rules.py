"""Keep deleted menu rules separate from inactive, editable rules."""
from alembic import op
import sqlalchemy as sa

revision = "0040"
down_revision = "0039"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("menu_rules", sa.Column("deleted_at", sa.DateTime(), nullable=True))


def downgrade():
    if op.get_bind().execute(sa.text("SELECT 1 FROM menu_rules WHERE deleted_at IS NOT NULL LIMIT 1")).first():
        raise RuntimeError("Archived menu rules cannot be represented by the previous schema")
    op.drop_column("menu_rules", "deleted_at")
