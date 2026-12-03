"""Versioned OCR projection SQL, independent of the application database."""

PROGRESS_KEYS = frozenset({
    "processing_stage", "result_state", "stage_updated_at", "progress_step",
    "progress_total", "progress_label", "next_recovery_at", "auto_recovery_count",
    "ocr_slot_wait_started_at", "ocr_slot_acquired_at", "ocr_slot_wait_seconds",
    "awaiting_output_since", "ocr_started_at", "ocr_finished_at", "ocr_elapsed_seconds",
    "elapsed_seconds", "run_started_at", "run_finished_at",
})


JOB_KEYS = (
    "workflow_attempt_id", "workflow_completion_revision", "ocr_started_at", "run_started_at", "ocr_finished_at",
    "run_finished_at", "stage_updated_at", "ocr_elapsed_seconds", "elapsed_seconds", "processing_stage",
    "result_state", "progress_step", "progress_total", "progress_label", "error", "error_detail",
    "error_user_message", "recovery_action", "evidence_run_id", "rerun_terminal_receipt",
    "auto_recovery_count", "next_recovery_at", "selected_pdf_receipt",
)
VERSION_KEYS = (
    "id", "order_id", "version_no", "document_id", "message_id", "storage_uri", "facility_code",
    "week_code", "received_at", "is_current", "created_at",
)


def expression(dialect, *, progress_keys=()):
    if dialect not in {"sqlite", "postgresql"}:
        raise ValueError("Unsupported OCR display projection dialect")
    postgres = dialect == "postgresql"
    kind = "json_typeof" if postgres else "json_type"

    def path(*keys):
        value = "metrics"
        if keys and keys[0] in progress_keys:
            key = keys[0]
            value = "COALESCE((progress_metrics -> '" + key + "'), (metrics -> '" + key + "'))"
            keys = keys[1:]
        for key in keys:
            value = "(" + value + " -> '" + key + "')"
        return value

    def obj(entries):
        if postgres:
            fields = ["'\"" + key + "\":' || COALESCE((" + value + ")::text, 'null')" for key, value in entries]
            return "('{' || " + " || ',' || ".join(fields) + " || '}')"
        return "json_object(" + ", ".join("'" + key + "', json(" + value + ")" for key, value in entries) + ")"

    def version(*prefix):
        raw = path(*prefix)
        values = obj([(key, path(*prefix, key)) for key in VERSION_KEYS])
        return "CASE WHEN " + kind + "(" + raw + ") = 'object' THEN " + values + " ELSE NULL END"

    native_prefix = ("nonworkflow_execution",)
    native = obj([(key, path(*native_prefix, key)) for key in (
        "execution_id", "ingest_ocr_mode", "intake_protocol", "job_id", "order_id", "selected_pdf_receipt",
    )] + [("selected_version_input", version(*native_prefix, "selected_version_input")),
          ("ingest_lease", obj([("generation", path(*native_prefix, "ingest_lease", "generation"))]))])
    native = "CASE WHEN " + kind + "(" + path(*native_prefix) + ") = 'object' THEN " + native + " ELSE NULL END"
    selected = "CASE WHEN (metrics ->> 'workflow_attempt_id') IS NULL THEN " + path(
        *native_prefix, "selected_version_input") + " ELSE " + path("selected_version_input") + " END"
    kinds = ("object", "array", "string", "number", "boolean", "null") if postgres else (
        "object", "array", "text", "integer", "real", "true", "false", "null")
    selected_kind = "CASE " + kind + "(" + selected + ") " + " ".join(
        "WHEN '" + value + "' THEN '\"" + value + "\"'" for value in kinds) + " ELSE NULL END"
    return obj([(key, path(key)) for key in JOB_KEYS] + [
        ("nonworkflow_execution", native),
        ("selected_version_input", version("selected_version_input")),
        ("selected_version_kind", selected_kind),
    ])


FUNCTION = "sawa_ocr_display_projection_v2"


def function_ddl():
    return """CREATE OR REPLACE FUNCTION sawa_json_keys_v1(raw json, keys text[])
RETURNS json LANGUAGE sql IMMUTABLE PARALLEL SAFE AS $keys$
    SELECT CASE WHEN json_typeof(raw) = 'object' THEN
        (SELECT COALESCE(json_object_agg(key, value), '{}'::json)
         FROM json_each(raw) WHERE key = ANY(keys)) ELSE raw END
$keys$;
""" + projection_ddl()


def projection_ddl(*, selective_restore=False):
    body = expression("postgresql", progress_keys=PROGRESS_KEYS)
    def keys(values):
        return "ARRAY[" + ",".join("'" + value + "'" for value in values) + "]::text[]"
    version_keys = keys(VERSION_KEYS)
    native_keys = keys(("execution_id", "ingest_ocr_mode", "intake_protocol", "job_id", "order_id",
                        "selected_pdf_receipt", "selected_version_input", "ingest_lease"))
    fields = (*JOB_KEYS, "selected_version_input", "nonworkflow_execution")
    top_keys = keys(fields)
    metrics_source = f"json_each(raw_metrics) e WHERE e.key = ANY({top_keys})"
    function_name = FUNCTION
    if selective_restore:
        # json_each materializes unused raw OCR JSON. Typed extraction retains
        # the selected values as JSON without spelling or numeric conversion.
        columns = ", ".join(f"{field} json" for field in fields)
        values = ", ".join(
            "COALESCE(r.selected_version_input, raw_metrics -> 'selected_version_input')"
            if field == "selected_version_input" else f"r.{field}"
            for field in fields
        )
        metrics_source = (
            f"json_to_record(raw_metrics) AS r({columns}) "
            f"CROSS JOIN LATERAL unnest({top_keys}, ARRAY[{values}]) AS e(key, value) "
            "WHERE e.value IS NOT NULL"
        )
        function_name = f"public.{FUNCTION}"
    return f"""CREATE OR REPLACE FUNCTION {function_name}(raw_metrics json, raw_progress json)
RETURNS text LANGUAGE plpgsql IMMUTABLE PARALLEL SAFE AS $function$
DECLARE
    metrics json;
    progress_metrics json := raw_progress;
BEGIN
    IF json_typeof(raw_metrics) = 'object' THEN
        SELECT COALESCE(json_object_agg(e.key, CASE
            WHEN e.key = 'selected_version_input' THEN sawa_json_keys_v1(e.value, {version_keys})
            WHEN e.key = 'nonworkflow_execution' AND json_typeof(e.value) = 'object' THEN
                (SELECT COALESCE(json_object_agg(n.key, CASE
                    WHEN n.key = 'selected_version_input' THEN sawa_json_keys_v1(n.value, {version_keys})
                    ELSE n.value END), '{{}}'::json)
                 FROM json_each(e.value) n WHERE n.key = ANY({native_keys}))
            ELSE e.value END), '{{}}'::json)
        INTO metrics FROM {metrics_source};
    ELSE
        metrics := raw_metrics;
    END IF;
    RETURN {body};
END;
$function$"""

