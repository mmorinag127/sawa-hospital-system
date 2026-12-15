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
         WHERE (v.source='order_ocr_cache' AND v.row_id=:oid)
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
