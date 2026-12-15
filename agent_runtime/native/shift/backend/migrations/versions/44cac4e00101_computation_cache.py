"""Versioned derived results. No changes to business rows."""
from alembic import op
import sqlalchemy as sa

revision = "44cac4e00101"
down_revision = "a8c31e4f902d"
branch_labels = depends_on = None


def upgrade():
    op.create_table("computation_cache",
        sa.Column("slot", sa.String(255), primary_key=True),
        sa.Column("version", sa.String(64), nullable=False),
        sa.Column("body", sa.LargeBinary(), nullable=False),
        sa.Column("checksum", sa.String(64), nullable=False))
    conn = op.get_bind()
    for table in ("assignments", "candidate_staff_statuses"):
        name = "invalidate_" + table
        for action in ("insert", "update", "delete"):
            ids = ["OLD.candidate_id"] if action != "insert" else []
            if action != "delete":
                ids.append("NEW.candidate_id")
            slots = ",".join("'candidate/v1/' || " + value for value in ids)
            remove = f"DELETE FROM computation_cache WHERE slot IN ({slots});"
            trigger = name + "_" + action
            if conn.dialect.name == "sqlite":
                conn.exec_driver_sql(f"CREATE TRIGGER {trigger} AFTER {action} ON {table} BEGIN {remove} END")
            else:
                conn.exec_driver_sql(f"CREATE FUNCTION {trigger}() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN {remove} RETURN NULL; END; $$")
                conn.exec_driver_sql(f"CREATE TRIGGER {trigger} AFTER {action} ON {table} FOR EACH ROW EXECUTE FUNCTION {trigger}()")
        if conn.dialect.name == "postgresql":
            conn.exec_driver_sql(f"CREATE FUNCTION {name}_truncate() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN DELETE FROM computation_cache WHERE slot LIKE 'candidate/v1/%%'; RETURN NULL; END; $$")
            conn.exec_driver_sql(f"CREATE TRIGGER {name}_truncate AFTER TRUNCATE ON {table} EXECUTE FUNCTION {name}_truncate()")


def downgrade():
    conn = op.get_bind()
    for table in ("assignments", "candidate_staff_statuses"):
        for action in ("insert", "update", "delete", "truncate"):
            trigger = "invalidate_" + table + "_" + action
            if conn.dialect.name == "sqlite":
                if action != "truncate":
                    conn.exec_driver_sql(f"DROP TRIGGER {trigger}")
            else:
                conn.exec_driver_sql(f"DROP TRIGGER {trigger} ON {table}")
                conn.exec_driver_sql(f"DROP FUNCTION {trigger}()")
    op.drop_table("computation_cache")
