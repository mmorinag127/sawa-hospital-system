"""Transaction-bound versions for large source rows, including direct SQL writes."""
from alembic import op
import sqlalchemy as sa

revision = "0041"
down_revision = "0040"
branch_labels = depends_on = None

# Keep these independent from the workflow's optimistic lock and approval history.
SOURCES = (("order_ocr_cache", "order_id"), ("order_ocr_evidence_runs", "id"),
           ("order_sheet_drafts", "id"), ("order_documents", "id"))


def upgrade():
    conn = op.get_bind()
    dialect = conn.dialect.name
    if dialect not in ("sqlite", "postgresql"):
        raise RuntimeError("unsupported_projection_version_dialect")
    op.create_table("projection_input_versions",
                    sa.Column("source", sa.String(), primary_key=True),
                    sa.Column("row_id", sa.String(), primary_key=True),
                    sa.Column("token", sa.String(32), nullable=False))
    token = "lower(hex(randomblob(16)))" if dialect == "sqlite" else "replace(gen_random_uuid()::text,'-','')"
    for table, pk in SOURCES:
        name = f"version_{table}"
        conn.exec_driver_sql(f"INSERT INTO projection_input_versions SELECT '{table}', {pk}, {token} FROM {table}")
        remove = f"DELETE FROM projection_input_versions WHERE source='{table}' AND row_id=OLD.{pk};"
        put = (f"INSERT INTO projection_input_versions VALUES ('{table}', NEW.{pk}, {token}) "
               "ON CONFLICT(source,row_id) DO UPDATE SET token=excluded.token;")
        if dialect == "sqlite":
            columns = sa.inspect(conn).get_columns(table)
            changed = " OR ".join(f"OLD.{c['name']} IS NOT NEW.{c['name']}" for c in columns if not c.get("computed"))
            for action, guard, body in (("insert", "", put), ("delete", "", remove),
                                        ("update", "WHEN " + changed, remove + put)):
                conn.exec_driver_sql(f"CREATE TRIGGER {name}_{action} AFTER {action} ON {table} "
                                     f"FOR EACH ROW {guard} BEGIN {body} END")
        else:
            conn.exec_driver_sql(f"""
                CREATE FUNCTION {name}() RETURNS trigger LANGUAGE plpgsql AS $$
                BEGIN
                    IF TG_OP = 'UPDATE' THEN
                        IF row_to_json(OLD)::text = row_to_json(NEW)::text THEN RETURN NEW; END IF;
                    END IF;
                    IF TG_OP <> 'INSERT' THEN {remove} END IF;
                    IF TG_OP <> 'DELETE' THEN {put} END IF;
                    RETURN NULL;
                END; $$""")
            conn.exec_driver_sql(f"CREATE TRIGGER {name} AFTER INSERT OR UPDATE OR DELETE ON {table} "
                                 f"FOR EACH ROW EXECUTE FUNCTION {name}()")


def downgrade():
    conn = op.get_bind()
    for table, _ in SOURCES:
        if conn.dialect.name == "sqlite":
            for action in ("insert", "delete", "update"):
                conn.exec_driver_sql(f"DROP TRIGGER version_{table}_{action}")
        else:
            conn.exec_driver_sql(f"DROP TRIGGER version_{table} ON {table}")
            conn.exec_driver_sql(f"DROP FUNCTION version_{table}()")
    op.drop_table("projection_input_versions")
