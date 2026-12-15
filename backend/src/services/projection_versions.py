"""Small, transactionally maintained identities for selected projection inputs."""
from sqlalchemy import inspect, text


def source_versions(session, order_id):
    # Unmigrated test/legacy stores have no fast path. Never assume zero means fresh.
    connection = session.connection()
    if not inspect(connection).has_table("projection_input_versions"):
        return None
    rows = session.execute(text("""
        SELECT v.source, v.row_id, v.token
          FROM projection_input_versions v
         WHERE (v.source='order_ocr_cache' AND v.row_id=:oid AND EXISTS (SELECT 1 FROM order_ocr_cache WHERE order_id=:oid))
            OR (v.source='order_ocr_evidence_runs' AND v.row_id=(
                SELECT evidence_run_id FROM order_workflow_states WHERE order_id=:oid))
            OR (v.source='order_sheet_drafts' AND v.row_id=(
                SELECT draft_id FROM order_workflow_states WHERE order_id=:oid))
            OR (v.source='order_documents' AND v.row_id=(
                SELECT current_document_id FROM orders WHERE id=:oid))
    """), {"oid": order_id})
    versions = {source: {"id": row_id, "token": token} for source, row_id, token in rows}
    if not {"order_ocr_evidence_runs", "order_documents"} <= versions.keys():
        return None
    return versions


def cache_version(session, order_id, *, lock):
    if not inspect(session.connection()).has_table("projection_input_versions"):
        return None
    query = """SELECT v.token FROM order_ocr_cache c
               JOIN projection_input_versions v ON v.source='order_ocr_cache' AND v.row_id=c.order_id
               WHERE c.order_id=:oid"""
    if lock and session.get_bind().dialect.name == "postgresql":
        query += " FOR UPDATE OF c, v"
    token = session.execute(text(query), {"oid": order_id}).scalar_one_or_none()
    return {"order_id": order_id, "cache_version_v1": token} if token else None
