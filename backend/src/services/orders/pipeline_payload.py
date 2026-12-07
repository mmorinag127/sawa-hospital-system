"""OCR pipeline payload contracts and source reads."""

from src.staging_data import order_runtime_setting as _runtime_setting
from typing import Any, Optional
from pathlib import Path
from copy import deepcopy
import json
import os
import re
import time
from loguru import logger
from src.db import session_scope
from src.models.order import Order
from src.models.order_ocr_evidence_run import OrderOcrEvidenceRun  # noqa: F401
from src.models.ocr_job import OcrJob
from src.services import (
    evidence_manifest_service,
    template_resolution_service,
    ocr_evidence_service,
    position_column_mapping_service,
)
from src.services.fax_extractor import rows_from_markdown
from src.services.template_field_schema_service import (
    build_template_field_schema_contract,
)
from src.services.storage_service import load_bytes_from_uri
from src.services.ocr_job_service import (
    get_job as get_ocr_job,
    own_pipeline_delivery_matches,
    validate_own_pipeline_result,
    OwnPipelineLineageError,
)
from src.services.ocr_pipeline_service import is_ocr_pipeline_output_pending
from src.services.workflow_attempt_guard_service import (
    captured_evidence_source,
    current_nonworkflow_execution,
)
from .menu_position import _source_uses_weekly_menu_shell
from .primitives import (
    _field_from_header,
    _get_row_fields,
    _normalize_table_raw_text,
    _parse_strict_numeric_cell,
    _resolve_structural_row_field_indexes,
)
from .runtime import (
    _workflow_attempt_write_fence,
    _workflow_ocr_attempt_id,
    _workflow_ocr_job_id,
    _workflow_ocr_order_id,
    _workflow_ocr_revision,
)
from .sheet_cells import _extract_sheet_rows_from_payload


def _load_cached_ocr(message_id: Optional[str]) -> Optional[dict]:
    if not message_id:
        return None
    candidates = []
    dump_dir = os.getenv("OCR_DEBUG_DUMP_DIR")
    if dump_dir:
        candidates.append(Path(dump_dir))
    candidates.append(Path(__file__).resolve().parents[2] / "tmp")
    for base in candidates:
        path = base / f"ocr_{message_id}.json"
        if path.exists():
            try:
                return json.loads(path.read_text(encoding="utf-8"))
            except Exception:  # noqa: BLE001
                return None
    return None


def _load_pipeline_raw_text(order_id: str, message_id: Optional[str]) -> Optional[str]:
    _ = message_id
    execution = current_nonworkflow_execution() or {}
    job_id = _workflow_ocr_job_id.get() or execution.get("job_id")
    captured_order_id = _workflow_ocr_order_id.get() or execution.get("order_id")
    if not job_id or captured_order_id != order_id:
        return None
    job = get_ocr_job(job_id)
    if not job:
        return None
    output_ref = job.get("output_reference")
    if not output_ref:
        return None
    try:
        payload = load_bytes_from_uri(output_ref)
        parsed = json.loads(payload.decode("utf-8"))
        validate_own_pipeline_result(parsed, output_ref)
    except Exception:  # noqa: BLE001
        return None
    table_raw = parsed.get("table_raw")
    if isinstance(table_raw, str) and table_raw.strip():
        return table_raw
    try:
        return json.dumps(parsed, ensure_ascii=False, indent=2)
    except TypeError:
        return None


def _get_template_resolution(payload: dict[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(payload, dict):
        return None
    resolution = payload.get("template_resolution")
    if not isinstance(resolution, dict):
        return None
    normalized = template_resolution_service.normalize_template_resolution_state(resolution)
    return normalized if isinstance(normalized, dict) else resolution


def _ocr_evidence_missing_artifacts(payload: dict[str, Any] | None) -> list[str]:
    return evidence_manifest_service.evidence_missing_artifacts(payload)


def _sheet_payload_mapping_block_reason(
    *,
    source: str,
    ocr_payload: dict[str, Any] | None,
    template: dict[str, Any] | None,
    evidence_missing: list[str] | None,
    template_blockers: list[str] | None,
) -> str | None:
    if not _source_uses_weekly_menu_shell(source):
        return None
    template_resolution = _get_template_resolution(ocr_payload)
    column_mapping_resolution = (
        ocr_payload.get("column_mapping_resolution")
        if isinstance(ocr_payload, dict)
        else None
    )
    strict_evidence_context = _sheet_uses_strict_evidence_context(ocr_payload)
    position_fallback_semantics_ready = position_column_mapping_service.payload_uses_ready_position_fallback(
        ocr_payload,
        template=template,
    )
    position_fallback_partial = position_column_mapping_service.payload_uses_partial_position_fallback(
        ocr_payload
    )
    position_fallback_requires_choice = position_column_mapping_service.payload_position_fallback_requires_choice(
        ocr_payload
    )
    position_fallback_current_sheet_ready = (
        position_fallback_semantics_ready or position_fallback_partial
    )
    position_fallback_decision_source = bool(
        isinstance(column_mapping_resolution, dict)
        and str(column_mapping_resolution.get("decision_source") or "").strip() == "position_fallback"
    )
    if position_fallback_requires_choice or position_fallback_decision_source:
        return "unresolved_template"
    if any(str(item or "").strip() for item in (template_blockers or [])):
        return "unresolved_template"
    missing = {str(item or "").strip() for item in (evidence_missing or []) if str(item or "").strip()}
    if strict_evidence_context and "template_resolution" in missing and not position_fallback_current_sheet_ready:
        return "unresolved_template"
    has_structured_table_rows = bool(
        isinstance(ocr_payload, dict)
        and (
            (isinstance(ocr_payload.get("table_rows"), list) and bool(ocr_payload.get("table_rows")))
            or (isinstance(ocr_payload.get("tables"), list) and bool(ocr_payload.get("tables")))
        )
    )
    reusable_template_semantics = _payload_has_reusable_semantic_quantity_rows(
        ocr_payload,
        template,
    )
    if not isinstance(template_resolution, dict):
        if position_fallback_current_sheet_ready or reusable_template_semantics:
            if ocr_evidence_service.payload_has_high_risk_numeric_issues(ocr_payload):
                return "numeric_review_required"
            return None
        if (
            isinstance(ocr_payload, dict)
            and str(ocr_payload.get("table_raw") or "").strip()
            and not has_structured_table_rows
            and not _raw_table_has_strong_template_quantity_semantics(ocr_payload, template)
        ):
            return "unresolved_template"
        return None
    # Weekly-menu rescue can only be trusted when quantity-column semantics are known.
    # Full row-edge metadata is useful for overlays, but Step2 quantity mapping only needs a
    # resolved template plus stable quantity column boundaries.
    if (
        not ocr_evidence_service.payload_has_quantity_column_semantics(ocr_payload)
        and not position_fallback_current_sheet_ready
        and not reusable_template_semantics
    ):
        return "unresolved_template"
    if ocr_evidence_service.payload_has_high_risk_numeric_issues(ocr_payload):
        return "numeric_review_required"
    return None


def _is_markdown_separator_cells(cells: list[str]) -> bool:
    if not cells:
        return False
    for cell in cells:
        token = str(cell or "").strip()
        if not token:
            continue
        if not re.fullmatch(r":?-{3,}:?", token):
            return False
    return True


def _extract_markdown_header_cells(markdown: str) -> list[str]:
    normalized = _normalize_table_raw_text(markdown)
    for raw_line in normalized.splitlines():
        line = str(raw_line or "").strip()
        if not line.startswith("|") or "|" not in line[1:]:
            continue
        cells = [str(cell or "").strip() for cell in line.strip("|").split("|")]
        if _is_markdown_separator_cells(cells):
            continue
        return cells
    return []


def _raw_table_has_strong_template_quantity_semantics(
    payload: dict[str, Any] | None,
    template: dict[str, Any] | None,
) -> bool:
    if not isinstance(payload, dict) or not isinstance(template, dict):
        return False
    table_raw = str(payload.get("table_raw") or "").strip()
    if not table_raw:
        return False
    parsed_rows = rows_from_markdown(table_raw, template) or []
    if not parsed_rows:
        return False
    fields = _get_row_fields(template)
    if not fields:
        return False
    quantity_fields = [field for field in fields if field.startswith("qty.")]
    if not quantity_fields:
        return False
    header_cells = _extract_markdown_header_cells(table_raw)
    if not header_cells:
        return False
    mapped_fields = {
        mapped
        for mapped in (_field_from_header(cell, set(fields)) for cell in header_cells)
        if isinstance(mapped, str) and mapped.strip()
    }
    structural_fields = {
        field for field in mapped_fields if field in {"date_mmdd", "date", "daypart", "menu", "menu_name"}
    }
    quantity_indexes = [idx for idx, field in enumerate(fields) if field.startswith("qty.")]
    populated_quantity_indexes = {
        idx
        for row in parsed_rows
        if isinstance(row, list)
        for idx in quantity_indexes
        if idx < len(row) and _parse_strict_numeric_cell(row[idx]) is not None
    }
    required_quantity_columns = 1 if len(quantity_fields) == 1 else 2
    return len(structural_fields) >= 3 and len(populated_quantity_indexes) >= required_quantity_columns


def _payload_has_reusable_semantic_quantity_rows(
    payload: dict[str, Any] | None,
    template: dict[str, Any] | None,
) -> bool:
    if not isinstance(payload, dict) or not isinstance(template, dict):
        return False
    fields = _get_row_fields(template)
    if not fields:
        return False
    rows = _extract_sheet_rows_from_payload(payload, template)
    if not rows:
        return False
    date_idx, daypart_idx, menu_idx, quantity_indexes = _resolve_structural_row_field_indexes(fields)
    if date_idx is None or daypart_idx is None or menu_idx is None or not quantity_indexes:
        return False
    structural_rows = 0
    quantity_rows = 0
    for row in rows:
        if not isinstance(row, list):
            continue
        if (
            date_idx < len(row)
            and daypart_idx < len(row)
            and menu_idx < len(row)
            and str(row[date_idx] or "").strip()
            and str(row[daypart_idx] or "").strip()
            and str(row[menu_idx] or "").strip()
        ):
            structural_rows += 1
        if any(
            quantity_idx < len(row) and _parse_strict_numeric_cell(row[quantity_idx]) is not None
            for quantity_idx in quantity_indexes
        ):
            quantity_rows += 1
    return structural_rows > 0 and quantity_rows > 0


def _sheet_uses_strict_evidence_context(payload: dict[str, Any] | None) -> bool:
    return bool(
        isinstance(payload, dict)
        and (
            "page_correction_artifacts" in payload
            or "page_correction" in payload
            or "template_resolution" in payload
            or "quantity_subgrid_passes" in payload
        )
    )


_RECOVERABLE_OCR_SHEET_ERRORS = {
    "week_unresolved",
    "menu_entries_missing",
    "sheet_fields_not_found",
    "sheet_fields_duplicate",
    "sheet_template_field_invalid",
    "sheet_quantity_columns_missing",
    "sheet_quantity_column_unmapped",
    "sheet_week_dates_incomplete",
    "week_menu_date_mismatch",
    "sheet_date_mismatch",
    "sheet_canonical_mismatch",
    "sheet_suspicious_blank_row",
    "ocr_evidence_recovery_required",
    "template_resolution_blocked",
    "template_unresolved",
}


def _load_pipeline_output_with_retry(
    output_ref: str | None,
    *,
    wait_seconds_override: float | None = None,
) -> Optional[dict]:
    if not output_ref:
        return None
    if wait_seconds_override is None:
        try:
            wait_seconds = float(_runtime_setting("OCR_REPARSE_OUTPUT_WAIT_SECONDS", "90"))
        except ValueError:
            wait_seconds = 15.0
    else:
        wait_seconds = float(wait_seconds_override)
    try:
        poll_seconds = float(_runtime_setting("OCR_REPARSE_OUTPUT_POLL_SECONDS", "1.5"))
    except ValueError:
        poll_seconds = 1.5
    deadline = time.monotonic() + max(wait_seconds, 0.0)
    last_error = None
    while True:
        try:
            payload = load_bytes_from_uri(output_ref)
            parsed = json.loads(payload.decode("utf-8"))
            validate_own_pipeline_result(parsed, output_ref)
            if _output_is_pending(parsed):
                last_error = RuntimeError("ocr_output_pending")
                if time.monotonic() >= deadline:
                    break
                time.sleep(max(poll_seconds, 0.1))
                continue
            return parsed
        except OwnPipelineLineageError:
            raise
        except Exception as exc:  # noqa: BLE001
            last_error = exc
            if time.monotonic() >= deadline:
                break
            time.sleep(max(poll_seconds, 0.1))
    logger.warning("OCR output not ready after wait", output_reference=output_ref, error=str(last_error))
    return None


def _load_pipeline_output_once(output_ref: str | None) -> Optional[dict]:
    if not output_ref:
        return None
    try:
        payload = load_bytes_from_uri(output_ref)
        parsed = json.loads(payload.decode("utf-8"))
        validate_own_pipeline_result(parsed, output_ref)
    except OwnPipelineLineageError:
        raise
    except Exception as exc:  # noqa: BLE001
        logger.debug("OCR output single read failed", output_reference=output_ref, error=str(exc))
        return None
    return parsed if isinstance(parsed, dict) else None


def _extract_first_pass_payload_row_width(payload: dict[str, Any] | None) -> int | None:
    if not isinstance(payload, dict):
        return None
    candidate_widths: list[int] = []
    for key in ("rows", "table_rows"):
        rows = payload.get(key)
        if not isinstance(rows, list):
            continue
        for row in rows:
            if isinstance(row, list) and row:
                candidate_widths.append(len(row))
    tables = payload.get("tables")
    if isinstance(tables, list):
        for table in tables:
            if not isinstance(table, dict):
                continue
            rows = table.get("rows")
            if not isinstance(rows, list):
                continue
            for row in rows:
                if isinstance(row, list) and row:
                    candidate_widths.append(len(row))
    table_raw = str(payload.get("table_raw") or "").strip()
    if table_raw:
        header_cells = _extract_markdown_header_cells(table_raw)
        if header_cells:
            candidate_widths.append(len(header_cells))
    if not candidate_widths:
        return None
    return max(candidate_widths)


def _payload_schema_contract_fingerprint(payload: dict[str, Any] | None) -> str | None:
    if not isinstance(payload, dict):
        return None
    contract = payload.get("_template_field_schema")
    if not isinstance(contract, dict):
        return None
    fingerprint = str(contract.get("fingerprint") or "").strip()
    return fingerprint or None


def _payload_first_pass_schema_matches_template(
    payload: dict[str, Any] | None,
    template: dict[str, Any] | None,
) -> bool:
    if not isinstance(payload, dict) or not isinstance(template, dict):
        return True
    expected_contract = build_template_field_schema_contract(template)
    if not expected_contract:
        return True
    payload_fingerprint = _payload_schema_contract_fingerprint(payload)
    expected_fingerprint = str(expected_contract.get("fingerprint") or "").strip()
    if payload_fingerprint and expected_fingerprint:
        return payload_fingerprint == expected_fingerprint
    payload_fields = [
        str(field or "").strip()
        for field in (payload.get("fields") or [])
        if str(field or "").strip()
    ]
    if payload_fields:
        return payload_fields == list(expected_contract.get("fields") or [])
    observed_width = _extract_first_pass_payload_row_width(payload)
    if observed_width is None:
        return True
    return observed_width == int(expected_contract.get("field_count") or 0)


def _annotate_payload_with_template_field_schema(
    payload: dict[str, Any] | None,
    template: dict[str, Any] | None,
) -> dict[str, Any] | None:
    if not isinstance(payload, dict) or not isinstance(template, dict):
        return payload
    if not _payload_first_pass_schema_matches_template(payload, template):
        return payload
    contract = build_template_field_schema_contract(template)
    if not contract:
        return payload
    enriched = dict(payload)
    enriched["_template_field_schema"] = contract
    return enriched


def _resolve_own_resume_first_pass(order_id, job_id, payload, template, *, output_reference=None, selected_input_reference=None):
    if not isinstance(payload, dict) or not _payload_has_first_pass_ocr_content(payload):
        return None, "own_first_pass_missing"
    with session_scope() as session:
        if not _workflow_attempt_write_fence(session, job_id, order_id):
            return None, "workflow_attempt_superseded"
        if selected_input_reference is not None:
            selected_job = session.get(OcrJob, job_id)
            if selected_job is None or selected_job.input_reference != selected_input_reference:
                return None, "own_first_pass_document_conflict"
        execution = payload.get("_ocr_execution")
        boundary = current_nonworkflow_execution()
        if isinstance(boundary, dict) and boundary.get("ingest_successor_id"):
            from src.services.ingest_delivery_successor_service import validate_resume
            if not validate_resume(session, boundary, payload, output_reference=output_reference):
                return None, "own_first_pass_successor_lineage_mismatch"
        elif isinstance(execution, dict):
            boundary = current_nonworkflow_execution()
            if (
                execution.get("job_id") != job_id
                or execution.get("workflow_attempt_id") != _workflow_ocr_attempt_id.get()
                or execution.get("workflow_revision") != _workflow_ocr_revision.get()
                or execution.get("nonworkflow_execution_id") != (boundary or {}).get("execution_id")
                or not execution.get("evidence_run_id")
            ):
                return None, "own_first_pass_lineage_mismatch"
            evidence = session.get(OrderOcrEvidenceRun, execution["evidence_run_id"])
            if evidence is None or evidence.order_id != order_id or evidence.payload_json != payload:
                return None, "own_first_pass_lineage_mismatch"
        else:
            job = session.get(OcrJob, job_id)
            if not output_reference or job is None or job.output_reference != output_reference or job.order_id != order_id:
                return None, "own_first_pass_lineage_missing"
            delivery = (job.metrics or {}).get("pipeline_delivery_receipt")
            if not isinstance(delivery, dict) or not own_pipeline_delivery_matches(job, delivery.get("input_reference"), output_reference):
                return None, "own_first_pass_delivery_mismatch"
            try:
                validate_own_pipeline_result(payload, output_reference, write_session=session)
            except OwnPipelineLineageError:
                return None, "own_first_pass_delivery_mismatch"
    if not _payload_first_pass_schema_matches_template(payload, template):
        return None, "own_first_pass_schema_incompatible"
    return _annotate_payload_with_template_field_schema(deepcopy(payload), template), None


def _load_existing_first_pass_payload_for_reparse(
    order_id: str,
    *,
    template: dict[str, Any] | None = None,
) -> tuple[dict[str, Any] | None, str | None]:
    job_id = _workflow_ocr_job_id.get()
    with session_scope() as session:
        if not job_id or not _workflow_attempt_write_fence(session, job_id, order_id):
            return None, "workflow_attempt_superseded"
        boundary = current_nonworkflow_execution()
        if boundary is not None:
            source = boundary.get("first_pass_source")
        else:
            job = session.get(OcrJob, job_id)
            source = (job.metrics or {}).get("first_pass_source") if job is not None else None
        if not isinstance(source, dict) or source.get("order_id") != order_id or not source.get("evidence_run_id"):
            return None, "first_pass_selected_input_missing"
        evidence = session.get(OrderOcrEvidenceRun, source["evidence_run_id"])
        if evidence is None or evidence.order_id != order_id:
            return None, "first_pass_selected_input_mismatch"
        values = {column.key: getattr(evidence, column.key) for column in evidence.__table__.columns}
        if captured_evidence_source(order_id, values) != source or not ocr_evidence_service.evidence_run_is_selectable(evidence):
            return None, "first_pass_selected_input_mismatch"
        payload = deepcopy(evidence.payload_json)
    if not _payload_has_first_pass_ocr_content(payload):
        return None, "first_pass_selected_input_missing"
    if not _payload_first_pass_schema_matches_template(payload, template):
        return None, "first_pass_selected_schema_incompatible"
    return _annotate_payload_with_template_field_schema(payload, template), None


def get_ocr_raw_text(order_id: str):
    with session_scope() as session:
        order = session.get(Order, order_id)
        if not order:
            return None, "order_not_found"
        message_id = order.message_id
    if _workflow_ocr_job_id.get() or current_nonworkflow_execution() is not None:
        raw_text = _load_pipeline_raw_text(order_id, message_id)
    else:
        # Operator projection reads its explicitly selected evidence, not a job
        # discovered from current/latest output filenames.
        selected = ocr_evidence_service.get_selected_evidence_run(order_id)
        payload = selected.get("payload_json") if isinstance(selected, dict) else None
        if not isinstance(payload, dict):
            return None, "ocr_raw_not_found"
        raw_text = payload.get("table_raw")
        if not isinstance(raw_text, str) or not raw_text.strip():
            raw_text = json.dumps(payload, ensure_ascii=False, indent=2)
    if not raw_text:
        return None, "ocr_raw_not_found"
    return {"order_id": order_id, "raw_text": raw_text}, None


def _job_is_pending(job: dict | None) -> bool:
    if not job:
        return False
    status = str(job.get("status") or "").lower()
    if status in {"running", "pending", "queued", "awaiting_output", "recovering"}:
        return True
    error = job.get("error_message")
    if isinstance(error, str) and (
        "read operation timed out" in error.lower()
        or "ocr pipeline output not found" in error.lower()
    ):
        return True
    return False


def _output_is_pending(parsed: dict | None) -> bool:
    return is_ocr_pipeline_output_pending(parsed)


def _payload_has_first_pass_ocr_content(payload: dict | None) -> bool:
    if not isinstance(payload, dict):
        return False
    table_raw = payload.get("table_raw")
    if isinstance(table_raw, str) and table_raw.strip():
        return True
    for key in ("pages", "rows", "table_rows", "tables"):
        value = payload.get(key)
        if isinstance(value, list) and value:
            return True
    return False


def _payload_has_page_artifacts(payload: dict | None) -> bool:
    if not isinstance(payload, dict):
        return False
    pages = payload.get("pages")
    return isinstance(pages, list) and bool(pages)
