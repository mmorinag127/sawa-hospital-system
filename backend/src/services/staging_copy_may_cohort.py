"""Identify the exact May 19 migration cohort, without mutating the source."""

import hashlib
import json

from psycopg2 import sql


_ARCHIVE_IDENTITIES = {
    "orders": (29, "b25d431515b58590f48351f7e704c6faf7e3a75407adc762d59c96aa8bd18b35"),
    "ingest_jobs": (29, "e53caf3d460755fb08efdd3f110c59982c4943e22f804cfcce44a4693150cdd5"),
    "uploaded_pdfs": (29, "a359c078ddea3a5076f758d59aa70dcab9af3b52688f843619979874fe3187d2"),
    "order_documents": (108, "0fbf0b04188d37d5844b80f0575b4bc20ff1d0ad5d9a0d9e4231499953fc4d06"),
    "unlinked_ocr_jobs": (15, "a1608c6284e247a079d417e576fae2b646a69e03be0e19cb468e49bbdc4b6d29"),
}
_REQUIRED_ORDERS = {"ORDa89e0356", "ORD485f9824"}
_LEGACY_BUCKET_PATTERN = "gs://sawahospitalsystem-stg-raw/%"


def _require_archive_identity(table, values):
    digest = hashlib.sha256(json.dumps(sorted(values), separators=(",", ":")).encode()).hexdigest()
    if (len(values), digest) != _ARCHIVE_IDENTITIES[table]:
        raise ValueError("refresh_may_cohort_identity_changed:" + table)


def read_may_cohort(connection):
    """Read the pinned ID sets in the same snapshot used for the replay."""
    with connection.cursor() as cursor:
        cursor.execute("SHOW transaction_read_only")
        if cursor.fetchone() != ("on",):
            raise ValueError("refresh_may_cohort_requires_read_only")
        cursor.execute(
            """SELECT id, current_order_id FROM public.uploaded_pdfs
               WHERE storage_uri LIKE %s AND source_kind = 'manual_upload'
                 AND created_at >= DATE '2026-05-02' AND created_at < DATE '2026-05-14'""",
            (_LEGACY_BUCKET_PATTERN,),
        )
        uploads = cursor.fetchall()
        upload_ids = {row[0] for row in uploads}
        order_ids = {row[1] for row in uploads if row[1]}
        _require_archive_identity("uploaded_pdfs", upload_ids)
        _require_archive_identity("orders", order_ids)
        cursor.execute(
            """SELECT id FROM public.ingest_jobs
               WHERE payload->>'pdf_uri' LIKE %s AND payload->>'source_kind' = 'manual_upload'
                 AND created_at >= DATE '2026-05-02' AND created_at < DATE '2026-05-14'""",
            (_LEGACY_BUCKET_PATTERN,),
        )
        ingest_ids = {row[0] for row in cursor.fetchall()}
        _require_archive_identity("ingest_jobs", ingest_ids)
        cursor.execute(
            """SELECT id, current_document_id, superseded_document_ids FROM public.orders
               WHERE id = ANY(%s) OR id = ANY(%s)""",
            (sorted(order_ids), sorted(_REQUIRED_ORDERS)),
        )
        orders = cursor.fetchall()
        if {row[0] for row in orders} != order_ids | _REQUIRED_ORDERS or order_ids & _REQUIRED_ORDERS:
            raise ValueError("refresh_may_cohort_protected_order_missing")
        document_ids = {doc for order, current, previous in orders if order in order_ids
                        for doc in [current, *(previous or [])] if doc}
        _require_archive_identity("order_documents", document_ids)
        cursor.execute(
            """SELECT EXISTS (
                   SELECT 1 FROM public.orders WHERE NOT (id = ANY(%s))
                   AND (current_document_id = ANY(%s) OR EXISTS (
                       SELECT 1 FROM json_array_elements_text(
                           CASE WHEN json_typeof(superseded_document_ids::json) = 'array'
                                THEN superseded_document_ids::json ELSE '[]'::json END
                       ) AS previous(id) WHERE previous.id = ANY(%s)
                   ))
               )""",
            (sorted(order_ids), sorted(document_ids), sorted(document_ids)),
        )
        if cursor.fetchone() != (False,):
            raise ValueError("refresh_may_cohort_shared_document")
    return {"orders": order_ids, "ingest_jobs": ingest_ids,
            "uploaded_pdfs": upload_ids, "order_documents": document_ids}


def _read_unlinked_ocr_jobs(cursor):
    cursor.execute(
        """SELECT id, input_reference, output_reference, status FROM public.ocr_jobs
           WHERE id LIKE 'OCR-upload%%'
             AND created_at >= DATE '2026-04-15' AND created_at < DATE '2026-04-16'
             AND order_id IS NULL AND uploaded_pdf_id IS NULL AND order_document_id IS NULL
             AND status IN ('done', 'failed')
             AND input_reference LIKE %s AND output_reference LIKE %s""",
        ("gs://sawahospitalsystem-stg-raw/input/%", "gs://sawahospitalsystem-stg-raw/output/%"),
    )
    rows = cursor.fetchall()
    _require_archive_identity("unlinked_ocr_jobs", rows)
    return {row[0] for row in rows}


def _require_unlinked_ocr_jobs_are_unreferenced(cursor, columns, ids):
    for table, column in [*columns, ("audit_logs", "target")]:
        statement = sql.SQL("SELECT EXISTS (SELECT 1 FROM public.{} WHERE {} = ANY(%s))")
        cursor.execute(statement.format(sql.Identifier(table), sql.Identifier(column)), (sorted(ids),))
        if cursor.fetchone() != (False,):
            raise ValueError("refresh_may_cohort_unlinked_job_referenced:" + table)


def read_exclusion_predicates(connection):
    cohort = read_may_cohort(connection)
    with connection.cursor() as cursor:
        cursor.execute("SELECT id FROM public.ocr_jobs WHERE order_id = ANY(%s)", (sorted(cohort["orders"]),))
        cohort["ocr_jobs"] = {row[0] for row in cursor.fetchall()}
        unlinked = _read_unlinked_ocr_jobs(cursor)
        cursor.execute("""SELECT c.table_name, c.column_name FROM information_schema.columns c
            JOIN information_schema.tables t USING (table_schema, table_name)
            WHERE c.table_schema='public' AND t.table_type='BASE TABLE'
            AND c.column_name IN ('order_id', 'uploaded_pdf_id', 'job_id', 'predecessor_job_id', 'ocr_job_id')""")
        columns = cursor.fetchall()
        _require_unlinked_ocr_jobs_are_unreferenced(
            cursor, [(table, column) for table, column in columns
                     if column in {"job_id", "predecessor_job_id", "ocr_job_id"}], unlinked,
        )
        cohort["ocr_jobs"].update(unlinked)
    selectors = {table: [("id", ids)] for table, ids in cohort.items()}
    selectors["audit_logs"] = [("target", set.union(*cohort.values()))]
    for table, column in columns:
        if column == "order_id":
            ids = cohort["orders"]
        elif table == "uploaded_pdf_attempts" and column == "uploaded_pdf_id":
            ids = cohort["uploaded_pdfs"]
        elif table == "ingest_delivery_successors":
            ids = cohort["ocr_jobs"]
        else:
            continue
        selectors.setdefault(table, []).append((column, ids))
    return {
        ("public", table): sql.SQL(" OR ").join(
            sql.SQL("COALESCE({} = ANY({}), FALSE)").format(sql.Identifier(column), sql.Literal(sorted(ids)))
            for column, ids in parts if ids
        )
        for table, parts in selectors.items() if any(ids for _, ids in parts)
    }
