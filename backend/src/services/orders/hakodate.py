"""Hakodate artifact validation, recognition geometry, and evidence projection."""

from src.services.hakodate_template_input import captured_fax_template
from src.services.hakodate_physical_menu_row_service import resolve_fax_menu_row_indexes
from typing import Any
from pathlib import Path
from copy import deepcopy
import base64
import io
import json
import hashlib
import math
import re
import tempfile
from loguru import logger
from uuid import uuid4
from datetime import datetime
from sqlalchemy import select
from src.db import session_scope
from src.models.order import Order, OrderLine, OrderMenuSnapshot
from src.models.order_ocr_cache import OrderOcrCache
from src.models.order_workflow_state import OrderWorkflowState  # noqa: F401
from src.models.ocr_job import OcrJob
from src.services import config_service
from src.services import hakodate_physical_menu_row_service
from src.services import (
    ocr_evidence_service,
    hakodate_assignment_service,
    hakodate_ocr_evidence_service,
)
from src.services import workflow_state_service
from src.services import master_order_form_template_service
from src.services.workbook_pdf_renderer import render_workbook_path_to_pdf
from src.services.order_serialization_service import serialize_order
from src.services.workflow_attempt_guard_service import (
    current_nonworkflow_execution,
    processing_start_pdf_receipt,
    processing_start_configured_input,
    processing_start_read_input,
    _json_snapshot,
    canonical_snapshot_json,
    snapshots_equal,
)
from .geometry import (
    _authored_geometry_page,
    _normalize_operator_header_axis_override,
    _normalize_operator_quad_override,
    _normalize_operator_row_axis_override,
    _validate_geometry_source,
)
from .primitives import (
    _build_sheet_fields_and_indexes,
    _field_label,
    _is_hakodate_spacer_sheet_field,
    _make_line_id,
    _make_order_id,
    _normalize_daypart_key,
    _normalize_entry_date,
    _normalize_hakodate_sheet_field,
    _normalize_menu_text,
    _row_fields_from_template,
    _sheet_header_from_template,
    _week_sheet_name_from_week_value,
)
from .runtime import (
    _invalidate_orders_cache,
    _update_reparse_job_progress,
    _workflow_ocr_attempt_id,
    _workflow_ocr_job_id,
    _workflow_ocr_revision,
)
from .sheet_cells import _build_rows_from_menu_entries, _validate_sheet_template_fields


HAKODATE_EVIDENCE_PROJECTION_VERSION = "hakodate_projection_truth_v2"


HAKODATE_CANONICAL_PIPELINE_VERSION = "hakodate_best_method_canonical_v2"


def _payload_has_hakodate_target_cells(payload: dict[str, Any]) -> bool:
    return bool(_extract_hakodate_target_cells_from_payload(payload))


def _payload_has_hakodate_evidence_records(payload: dict[str, Any], *, order_id: str) -> bool:
    return bool(_extract_hakodate_ocr_evidence_records_from_payload(payload, order_id=order_id))


def _hakodate_owned_source(configured_input, pdf_receipt, synchronous_write_input=None, *, original_input=None, _analysis=None):
    from src.services import hakodate_cell_ocr_batch_service

    execution = current_nonworkflow_execution() or {}
    start = original_input if original_input is not None else synchronous_write_input if synchronous_write_input is not None else processing_start_read_input()
    entries = start.get("physical_menu_entries")
    order = (start.get("input_versions") or {}).get("order") if "input_versions" in start else start.get("order")
    if not isinstance(order, dict) or not snapshots_equal(start.get("configured_input"), configured_input) or not isinstance(entries, list) or not entries:
        raise ValueError("hakodate_original_expectation_required")
    from src.services.hakodate_step_review_pipeline_service import canonical_target_semantics
    plan = hakodate_cell_ocr_batch_service.capture_original_target_plan(configured_input=configured_input, physical_menu_entries=entries, week_code=order["week_code"], _analysis=_analysis)
    expected = hakodate_cell_ocr_batch_service.expected_sheet_cells_from_target_regions(plan)
    semantics = _json_snapshot(canonical_target_semantics(plan))
    if "expected_sheet_cells" in start or "expected_target_semantics" in start:
        if not snapshots_equal(start.get("expected_sheet_cells"), expected) or not snapshots_equal(start.get("expected_target_semantics"), semantics) or not snapshots_equal(start.get("selected_pdf_receipt"), pdf_receipt):
            raise ValueError("hakodate_original_expectation_changed")
    return {"selected_pdf_receipt": _json_snapshot(pdf_receipt), "page": _authored_geometry_page(configured_input), "configured_input_digest": hashlib.sha256(canonical_snapshot_json(configured_input).encode()).hexdigest(), "physical_menu_digest": hashlib.sha256(canonical_snapshot_json(entries).encode()).hexdigest(), "expected_sheet_cells": expected, "expected_target_semantics": semantics, "job_id": _workflow_ocr_job_id.get() or execution.get("job_id"), "execution_id": execution.get("execution_id"), "workflow_attempt_id": _workflow_ocr_attempt_id.get(), "workflow_revision": (synchronous_write_input or {}).get("workflow_revision", _workflow_ocr_revision.get()), "evidence_run_id": (synchronous_write_input or {}).get("evidence_run_id")}


def _validate_hakodate_target_identities(targets):
    from openpyxl.utils.cell import coordinate_from_string, column_index_from_string
    for target in targets:
        try:
            column, row = coordinate_from_string(target["sheet_cell"])
        except (KeyError, TypeError, ValueError):
            raise ValueError("hakodate_target_identity_invalid")
        if type(target.get("worksheet_row")) is not int or type(target.get("worksheet_col")) is not int or target["worksheet_row"] != row or target["worksheet_col"] != column_index_from_string(column):
            raise ValueError("hakodate_target_identity_invalid")
        bbox = target.get("bbox")
        if not isinstance(bbox, list) or len(bbox) != 4 or any(type(value) not in {int, float} or not math.isfinite(value) for value in bbox):
            raise ValueError("hakodate_target_geometry_invalid")


def _validate_hakodate_recognition_review(payload, records, verified_inputs):
    from io import BytesIO
    from PIL import Image
    from src.services.hakodate_recognizer_input_evidence import contact_crop_evidence
    originals = json.loads(verified_inputs["records"])
    if not isinstance(originals, list) or any(not isinstance(row, dict) for row in originals):
        raise ValueError("hakodate_recognizer_input_evidence_invalid")
    if "hakodate_recognition_review" in payload:
        review = payload["hakodate_recognition_review"]
        if not isinstance(review, dict) or type(review.get("count")) is not int or not isinstance(review.get("cells"), list):
            raise ValueError("hakodate_recognition_review_invalid")
    has_input = any("recognizer_input_evidence" in row for row in originals)
    has_payload_input = any("recognizer_input_evidence" in (row.get("engine_metadata", {}).get("recognizer_output") or {}) for row in records)
    if not has_input and not has_payload_input:
        # Older artifacts do not establish pixel evidence.
        if "hakodate_recognition_review" in payload and payload["hakodate_recognition_review"] != {"cells": [], "count": 0}:
            raise ValueError("hakodate_recognition_review_invalid")
        return
    by_cell = {row.get("sheet_cell"): row for row in originals}
    if len(by_cell) != len(originals) or len(originals) != len(records):
        raise ValueError("hakodate_recognizer_input_evidence_invalid")
    contact_bytes = verified_inputs["contact_sheet"]
    with Image.open(BytesIO(contact_bytes)) as contact:
        for record in records:
            metadata = record.get("engine_metadata") or {}
            original = by_cell.get(metadata.get("sheet_cell"))
            if not isinstance(original, dict):
                raise ValueError("hakodate_recognizer_input_evidence_invalid")
            if metadata.get("source") == "operator":
                if metadata.get("operator_output") != original:
                    raise ValueError("recognition_operator_record_mismatch")
                continue
            if metadata.get("recognizer_output") != original:
                raise ValueError("hakodate_recognizer_input_evidence_changed")
            if record.get("raw_text") != original.get("recognizer_raw_text", original.get("raw_text")):
                raise ValueError("hakodate_recognizer_input_evidence_changed")
            evidence = original.get("recognizer_input_evidence")
            hakodate_ocr_evidence_service.validate_recognizer_input_geometry(original)
            if not isinstance(evidence, dict):
                raise ValueError("hakodate_recognizer_input_evidence_invalid")
            x0, y0, x1, y1 = evidence["bbox"]
            observed = contact_crop_evidence(contact, [[x0, y0], [x1, y0], [x1, y1], [x0, y1]])
            if evidence != observed or original.get("ocr_contact_crop_box") != evidence["bbox"]:
                raise ValueError("hakodate_recognizer_input_evidence_changed")
            if "resolution_state" in original:
                state = original["resolution_state"]
                if state not in {"resolved", "review_required"} or record.get("resolution_state") != state:
                    raise ValueError("hakodate_ocr_quantity_source_conflict")
            if original.get("resolution_state") == "review_required":
                if (not original.get("quantity_source_issue")
                        or any(original.get(key) is not None for key in ("resolved_value", "ocr_text", "ocr_normalized", "pred_digits"))
                        or record.get("normalized_value") is not None):
                    raise ValueError("hakodate_ocr_quantity_source_conflict")
    expected = hakodate_ocr_evidence_service.recognition_review(records)
    if payload.get("hakodate_recognition_review") != expected:
        raise ValueError("hakodate_recognition_review_invalid")


def _validate_hakodate_owned_artifacts(payload, expected_source, *, allow_review=False, _analysis=None, _accepted_values=None):
    from src.services.recognition_acceptance_service import accepted_values
    # Only the same read-only selectability call supplies a validated result.
    accepted = _accepted_values
    if accepted is None:
        accepted = accepted_values(payload) if _analysis is None else _analysis.accepted_values(payload)
    source = payload.get("hakodate_repair_source_receipt") if isinstance(payload, dict) else None
    if not isinstance(source, dict) or not snapshots_equal(source, expected_source):
        raise ValueError("hakodate_artifact_source_mismatch")
    pipeline = payload.get("hakodate_canonical_pipeline") or {}
    review_outcome = hakodate_ocr_evidence_service.quantity_content_rejection_only(payload)
    if not isinstance(pipeline, dict) or (pipeline.get("status") != "ready" and not review_outcome) or pipeline.get("version") != HAKODATE_CANONICAL_PIPELINE_VERSION:
        raise ValueError("hakodate_canonical_outcome_required")
    expected = pipeline.get("expected_sheet_cells")
    if not snapshots_equal(expected_source.get("expected_sheet_cells"), expected):
        raise ValueError("hakodate_expected_cells_changed")
    if not isinstance(expected, list) or not expected or any(not isinstance(cell, str) or not cell for cell in expected) or len(set(expected)) != len(expected):
        raise ValueError("hakodate_expected_cells_missing")
    from src.services import canonical_ocr_artifact_service
    if _analysis is None:
        _analysis = canonical_ocr_artifact_service._current_analysis.get()
    # Only the in-memory structural checks are reusable. Reopen every live
    # artifact and check the review against its current bytes below.
    binding = record_binding = None
    if type(_analysis) is canonical_ocr_artifact_service._EvidenceAnalysis and type(payload) is dict:
        # Review depends on the records, not on the shape of the source receipt.
        # Bind records separately so a second receipt can reuse the same review.
        bind = canonical_ocr_artifact_service._analysis_input_bytes
        fields = ("hakodate_preprocessing", "hakodate_target_cell_map", "hakodate_ocr_evidence_records")
        evidence = payload.get("hakodate_ocr_evidence")
        if type(evidence) is dict and "records" in evidence:
            record_binding = bind(evidence["records"])
            structure = bind([expected_source, {k: payload[k] for k in fields if k in payload}])
            if record_binding is not None and structure is not None:
                binding = (structure, record_binding)
    if binding is not None and binding == _analysis.structure:
        records = payload["hakodate_ocr_evidence"]["records"]
    else:
        records = _validate_owned_structure(payload, expected_source, source, expected, _analysis)
        if binding is not None:
            _analysis.structure = binding
    verified_inputs = canonical_ocr_artifact_service.validate_payload(payload, _analysis=_analysis)
    review_inputs = None
    if _analysis is not None and type(payload) is dict:
        binding = canonical_ocr_artifact_service._analysis_input_bytes([
            {key: payload[key] for key in ("hakodate_recognition_review",) if key in payload},
            records if record_binding is None else None,
        ])
        if binding is not None and canonical_ocr_artifact_service._verified_input_types(verified_inputs):
            review_inputs = (record_binding, binding, verified_inputs)
    if review_inputs is None or _analysis.recognition_review != review_inputs:
        _validate_hakodate_recognition_review(payload, records, verified_inputs)
        if review_inputs is not None:
            _analysis.recognition_review = deepcopy(review_inputs)


def _validate_owned_structure(payload, expected_source, source, expected, _analysis):
    targets = (_extract_hakodate_target_cells_from_payload(payload, copy_records=False) if _analysis is None
               else _analysis.target_cells(payload, copy_records=False))
    _validate_hakodate_target_identities(targets)
    from src.services.hakodate_step_review_pipeline_service import canonical_target_semantics
    if any(not isinstance(cell.get("metadata"), dict) for cell in targets):
        raise ValueError("hakodate_target_semantics_changed")
    regions = [{**cell.get("metadata", {}), "sheet_cell": cell.get("sheet_cell"), "worksheet_row": cell.get("worksheet_row"), "worksheet_col": cell.get("worksheet_col"), "field": cell.get("semantic_field")} for cell in targets]
    if not expected_source.get("expected_target_semantics") or not snapshots_equal(canonical_target_semantics(regions), expected_source["expected_target_semantics"]):
        raise ValueError("hakodate_target_semantics_changed")
    preprocessing = payload.get("hakodate_preprocessing") or {}
    if not isinstance(preprocessing, dict):
        raise ValueError("hakodate_own_artifact_invalid")
    evidence_container = payload.get("hakodate_ocr_evidence") or {}
    if not isinstance(evidence_container, dict):
        raise ValueError("hakodate_own_artifact_invalid")
    raw_records = _first_hakodate_payload_list(payload, [("hakodate_ocr_evidence", "records"), ("hakodate_ocr_evidence_records",)], copy_records=False)
    record_evidence_ids = [record.get("evidence_id") for record in raw_records]
    if any(not isinstance(identity, str) or not identity for identity in record_evidence_ids) or len(set(record_evidence_ids)) != len(record_evidence_ids):
        raise ValueError("hakodate_own_record_identity_missing")
    records = (_extract_hakodate_ocr_evidence_records_from_payload(payload, order_id=expected_source["selected_pdf_receipt"]["order_id"], copy_records=False)
               if _analysis is None else _analysis.evidence_records(payload, order_id=expected_source["selected_pdf_receipt"]["order_id"], copy_records=False))
    recognizer_regions = []
    for record in records:
        metadata = record.get("engine_metadata") or {}
        if metadata.get("source") == "operator":
            authored = metadata.get("operator_output")
            if (not metadata.get("edited_by") or not isinstance(authored, dict)
                    or authored.get("recognition_source") != "operator"
                    or authored.get("operator_value") != record.get("raw_text")):
                raise ValueError("recognition_operator_record_mismatch")
            recognizer_regions.append(authored)
        else:
            recognizer_regions.append(metadata.get("recognizer_output"))
    if not snapshots_equal(canonical_target_semantics(recognizer_regions), expected_source["expected_target_semantics"]):
        raise ValueError("hakodate_record_semantics_changed")
    target_ids = [cell.get("sheet_cell") for cell in targets]
    record_ids = [(record.get("engine_metadata") or {}).get("sheet_cell") for record in records]
    if len(target_ids) != len(expected) or len(record_ids) != len(expected) or set(target_ids) != set(expected) or set(record_ids) != set(expected):
        raise ValueError("hakodate_own_artifacts_incomplete")
    from src.services.hakodate_source_receipt import validate_receipts
    validate_receipts(
        [cell.get("source_receipt") for cell in targets]
        + [(record.get("engine_metadata") or {}).get("source_receipt") for record in records],
        source,
    )
    return records


def _validate_selected_hakodate_artifacts(evidence, captured, *, allow_review=False, _analysis=None):
    """Validate an explicitly selected persisted result, not the new command's job."""
    from src.services.recognition_acceptance_service import payload_for_evidence
    from src.services.canonical_ocr_artifact_service import _EvidenceAnalysis
    if _analysis is None:
        _analysis = _EvidenceAnalysis()
    payload = payload_for_evidence(evidence, copy_payload=False) if isinstance(evidence, dict) else None
    source = (payload or {}).get("hakodate_repair_source_receipt")
    execution = (payload or {}).get("_ocr_execution")
    if not isinstance(source, dict) or not isinstance(execution, dict) or execution.get("evidence_run_id") != evidence.get("id"):
        raise ValueError("hakodate_selected_evidence_lineage_missing")
    manifest = evidence.get("artifact_manifest_json") or {}
    from src.services.recognition_acceptance_service import KEY
    if allow_review or KEY in manifest or hakodate_ocr_evidence_service.quantity_content_rejection_only(payload):
        original_source = _original_hakodate_execution_source(payload, _analysis=_analysis)
        if KEY in manifest and manifest[KEY].get("original_hakodate_source") != original_source:
            raise ValueError("recognition_acceptance_changed")
        if "original_hakodate_source" in manifest and manifest["original_hakodate_source"] != original_source:
            raise ValueError("hakodate_original_expectation_changed")
    else:
        original_source = manifest.get("original_hakodate_source")
    if not isinstance(original_source, dict):
        raise ValueError("hakodate_original_expectation_required")
    _validate_hakodate_owned_artifacts(payload, original_source, allow_review=allow_review, _analysis=_analysis)
    original = execution.get("processing_start_input")
    if not isinstance(original, dict) or not snapshots_equal(original.get("physical_menu_entries"), captured.get("physical_menu_entries")):
        raise ValueError("hakodate_original_expectation_required")
    expected = _hakodate_owned_source(captured["configured_input"], captured["selected_pdf_receipt"], original_input=original, _analysis=_analysis)
    for key in ("selected_pdf_receipt", "page", "configured_input_digest", "physical_menu_digest", "expected_sheet_cells", "expected_target_semantics"):
        if not snapshots_equal(source.get(key), expected[key]):
            raise ValueError("hakodate_artifact_source_mismatch")
    for source_key, execution_key in (("job_id", "job_id"), ("execution_id", "nonworkflow_execution_id"), ("workflow_attempt_id", "workflow_attempt_id"), ("workflow_revision", "workflow_revision")):
        if not snapshots_equal(source.get(source_key), execution.get(execution_key)):
            raise ValueError("hakodate_selected_evidence_lineage_mismatch")
    if not source.get("job_id") or not (source.get("execution_id") or source.get("workflow_attempt_id")):
        raise ValueError("hakodate_selected_evidence_lineage_missing")
    _validate_hakodate_owned_artifacts(payload, {**source, "physical_menu_digest": expected["physical_menu_digest"], "expected_sheet_cells": expected["expected_sheet_cells"]}, allow_review=allow_review, _analysis=_analysis)


def _original_hakodate_execution_source(payload, *, _analysis=None):
    execution = payload.get("_ocr_execution") if isinstance(payload, dict) else None
    start = execution.get("processing_start_input") if isinstance(execution, dict) else None
    if not isinstance(start, dict) or not isinstance(start.get("configured_input"), dict) or not execution.get("job_id"):
        raise ValueError("hakodate_original_expectation_required")
    expected = _hakodate_owned_source(start["configured_input"], execution.get("selected_pdf_receipt"), original_input=start, _analysis=_analysis)
    expected.update(job_id=execution["job_id"], execution_id=execution.get("nonworkflow_execution_id"), workflow_attempt_id=execution.get("workflow_attempt_id"), workflow_revision=execution.get("workflow_revision"), evidence_run_id=start.get("evidence_run_id"))
    return expected


def _validate_hakodate_original_execution(payload, *, allow_review=False, _analysis=None, _accepted_values=None):
    expected = _original_hakodate_execution_source(payload, _analysis=_analysis)
    _validate_hakodate_owned_artifacts(payload, expected, allow_review=allow_review, _analysis=_analysis, _accepted_values=_accepted_values)
    return expected


def _classify_owned_evidence_payload(payload):
    expected = None
    if isinstance(payload, dict) and isinstance(payload.get("hakodate_canonical_pipeline"), dict) and payload.get("_ocr_execution") is None:
        expected = _hakodate_owned_source(processing_start_configured_input(), processing_start_pdf_receipt())
    return ocr_evidence_service.classify_evidence_payload(payload, expected_hakodate_source=expected)


def _payload_has_current_hakodate_canonical_pipeline(payload: dict[str, Any] | None) -> bool:
    if not isinstance(payload, dict):
        return False
    pipeline = payload.get("hakodate_canonical_pipeline")
    if not isinstance(pipeline, dict):
        return False
    version = str(pipeline.get("version") or "").strip()
    return version == HAKODATE_CANONICAL_PIPELINE_VERSION


def _hakodate_version_matches_current(value: object) -> bool:
    version = str(value or "").strip()
    return version == HAKODATE_CANONICAL_PIPELINE_VERSION


def _payload_has_hakodate_output_content(payload: dict[str, Any] | None, *, order_id: str) -> bool:
    if not isinstance(payload, dict):
        return False
    if _payload_has_hakodate_target_cells(payload):
        return True
    if _payload_has_hakodate_evidence_records(payload, order_id=order_id):
        return True
    return isinstance(payload.get("hakodate_overlay"), dict)


def _hakodate_document_context(order_id: str) -> dict[str, Any] | None:
    try:
        with session_scope() as session:
            order = session.get(Order, order_id)
            if not order:
                return None
            document_uri = str(order.document_uri or "").strip()
            if not document_uri:
                return None
            return {
                "document_uri": document_uri,
                "facility_id": str(order.facility_code or "").strip() or None,
                "week_id": str(order.week_code or "").strip() or None,
            }
    except Exception as exc:  # noqa: BLE001
        logger.warning("Hakodate document context lookup failed", order_id=order_id, error=str(exc))
        return None


def save_order_hakodate_canonical_manifest_item(
    order_id: str,
    item: dict[str, Any],
) -> tuple[dict[str, Any] | None, str | None]:
    _ = item
    return {
        "order_id": order_id,
        "deprecated": True,
        "replacement": "live_order_facility_source_workbook",
    }, "hakodate_manifest_deprecated"


def _hakodate_best_method_draft_sheet(order_id: str, *, synchronous_write_input: dict[str, Any] | None = None) -> dict[str, Any] | None:
    processing_input = processing_start_read_input() if synchronous_write_input is None else None
    if synchronous_write_input is not None and "hakodate_base_sheet" in synchronous_write_input:
        base_sheet, error = deepcopy(synchronous_write_input["hakodate_base_sheet"]), None
    else:
        base_sheet, error = _build_hakodate_weekly_menu_base_sheet(order_id, synchronous_write_input=synchronous_write_input, processing_read_input=processing_input)
    if error:
        logger.warning("Hakodate best method draft fallback failed", order_id=order_id, error=error)
    if not isinstance(base_sheet, dict):
        return None
    # Recognition input is the authored physical menu, not saved order quantities.
    return deepcopy(base_sheet)


def _estimate_hakodate_template_bbox_from_rendered_image(image: Any) -> list[float]:
    import cv2
    import numpy as np

    height, width = image.shape[:2]
    gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
    binary = cv2.threshold(gray, 180, 255, cv2.THRESH_BINARY_INV)[1]
    horizontal = cv2.morphologyEx(
        binary,
        cv2.MORPH_OPEN,
        cv2.getStructuringElement(cv2.MORPH_RECT, (80, 1)),
    )
    vertical = cv2.morphologyEx(
        binary,
        cv2.MORPH_OPEN,
        cv2.getStructuringElement(cv2.MORPH_RECT, (1, 80)),
    )
    combined = cv2.bitwise_or(horizontal, vertical)
    count, labels, stats, _centroids = cv2.connectedComponentsWithStats(combined, 8)
    best_bbox: list[float] | None = None
    best_score = 0.0
    for label in range(1, count):
        x, y, w, h, area = [int(value) for value in stats[label]]
        if w < width * 0.35 or h < height * 0.35:
            continue
        score = float(area) * float(w) * float(h)
        if score > best_score:
            best_score = score
            best_bbox = [float(x), float(y), float(x + w), float(y + h)]
    if best_bbox is None:
        raise ValueError("hakodate_template_bbox_not_found")
    return best_bbox


def _build_live_hakodate_manifest_item(
    *,
    order_id: str,
    facility_id: str,
    output_dir: Path,
    render_width: int = 1864,
    document_uri_override: str | None = None,
    pdf_bytes_override: bytes | None = None,
    configured_input: dict[str, Any] | None = None,
    synchronous_write_input: dict[str, Any] | None = None,
    review_start_input: dict[str, Any] | None = None,
    page_read: bool = False,
) -> dict[str, Any]:
    from src.services import hakodate_cell_ocr_batch_service

    if review_start_input is None and synchronous_write_input is None and (current_nonworkflow_execution() is not None or _workflow_ocr_job_id.get()):
        review_start_input = processing_start_read_input()
    if synchronous_write_input is None and review_start_input is None:
        raise ValueError("geometry_start_input_required")
    with session_scope() as session:
        order = session.get(Order, order_id)
        if not order:
            raise ValueError("order_not_found")
        original_input = synchronous_write_input or review_start_input
        original_pdf = original_input.get("selected_pdf_receipt") or (original_input.get("input_versions") or {}).get("selected_pdf_receipt")
        if original_pdf is None and (current_nonworkflow_execution() is not None or _workflow_ocr_job_id.get()):
            original_pdf = processing_start_pdf_receipt()
        if original_pdf is None and pdf_bytes_override is not None:
            from src.services.storage_service import verify_selected_pdf_bytes
            original_pdf = verify_selected_pdf_bytes(pdf_bytes_override).selected_pdf_receipt
        if not isinstance(original_pdf, dict):
            raise ValueError("selected_pdf_source_required")
        document_uri = original_pdf["storage_uri"]
        if document_uri_override is not None and document_uri_override != document_uri:
            raise ValueError("selected_pdf_input_mismatch")
        if pdf_bytes_override is None:
            from src.services.storage_service import load_selected_pdf_bytes

            if current_nonworkflow_execution() is not None or _workflow_ocr_job_id.get():
                receipt = processing_start_pdf_receipt()
            else:
                receipt = original_pdf
            pdf_bytes_override = load_selected_pdf_bytes(document_uri, receipt)
        week_code = str(order.week_code or "").strip()
        workflow = session.get(OrderWorkflowState, order_id)
        workflow_meta = {}
        if workflow is not None and isinstance(workflow.secondary_actions_json, dict):
            raw_meta = workflow.secondary_actions_json.get("workflow_v2")
            workflow_meta = dict(raw_meta) if isinstance(raw_meta, dict) else {}
        selected_template_id = str(workflow_meta.get("template_id") or "").strip() or None
        if review_start_input is not None:
            week_code = review_start_input["order"]["week_code"]
            raw_meta = ((review_start_input["workflow"] or {}).get("secondary_actions_json") or {}).get("workflow_v2")
            workflow_meta = deepcopy(raw_meta) if isinstance(raw_meta, dict) else {}
            selected_template_id = str(workflow_meta.get("template_id") or "").strip() or None
        if synchronous_write_input is not None:
            original_order = synchronous_write_input["input_versions"]["order"]
            week_code = original_order["week_code"]
            raw_meta = synchronous_write_input["workflow_meta"].get("workflow_v2")
            workflow_meta = deepcopy(raw_meta) if isinstance(raw_meta, dict) else {}
            selected_template_id = str(workflow_meta.get("template_id") or "").strip() or None
        from src.services.storage_service import verify_selected_pdf_bytes
        verified_input = verify_selected_pdf_bytes(pdf_bytes_override)
        if configured_input is not None:
            quad_configured_input = deepcopy(configured_input)
        elif current_nonworkflow_execution() is not None or _workflow_ocr_job_id.get():
            from src.services.workflow_attempt_guard_service import processing_start_configured_input
            quad_configured_input = processing_start_configured_input()
        else:
            quad_configured_input = deepcopy(original_input["configured_input"])
        quad_override_px, quad_override_source = _normalize_operator_quad_override(
            workflow_meta.get("quad_override"),
            render_width=render_width,
            selected_pdf_receipt=verified_input.selected_pdf_receipt,
            configured_input=quad_configured_input,
            order_input_identity={"facility_code": facility_id, "week_code": week_code},
            session=session,
        )
        from src.services.workflow_attempt_guard_service import current_workflow_execution
        owner = current_workflow_execution() or {}
        if not owner and 'fax_rotation_degrees' in (current_nonworkflow_execution() or {}):
            owner = current_nonworkflow_execution()
        fax_rotation = owner.get("fax_rotation_degrees")
        if fax_rotation is None and review_start_input is not None:
            review_job = session.get(OcrJob, workflow_meta.get("ocr_job_id")) if workflow_meta.get("ocr_job_id") else None
            review_metrics = (review_job.metrics or {}) if review_job is not None else {}
            if review_metrics.get("selected_pdf_receipt") == verified_input.selected_pdf_receipt:
                fax_rotation = review_metrics.get("fax_rotation_degrees")
        if fax_rotation is None:
            fax_rotation = (workflow_meta.get("quad_override") or {}).get("rotation_degrees", 0)
        if fax_rotation is not None:
            if type(fax_rotation) is not int or fax_rotation not in (0, 180):
                raise ValueError("fax_rotation_invalid")
            if owner and owner.get("selected_pdf_receipt") != verified_input.selected_pdf_receipt:
                raise ValueError("selected_document_input_changed")
            saved_quad = workflow_meta.get("quad_override") or {}
            if quad_override_px and saved_quad.get("rotation_degrees") == 180:
                quad_override_px = quad_override_px[2:] + quad_override_px[:2]
            if fax_rotation != (saved_quad.get("rotation_degrees") or 0):
                # Keep saved corrections, but never reuse axes from the opposite orientation.
                workflow_meta = {**workflow_meta, "header_axis_override": None, "row_axis_override": None}
        axis_source = {"selected_pdf_receipt": verified_input.selected_pdf_receipt, "configured_input": quad_configured_input, "order_input_identity": {"facility_code": facility_id, "week_code": week_code}, "session": session}
        header_axis_override = _normalize_operator_header_axis_override(workflow_meta.get("header_axis_override"), **axis_source)
        row_axis_override = _normalize_operator_row_axis_override(workflow_meta.get("row_axis_override"), **axis_source)
    if not document_uri:
        raise ValueError("document_missing")
    week_sheet_name = _week_sheet_name_from_week_value(week_code) or week_code
    if not week_sheet_name:
        raise ValueError("week_unresolved")

    from src.services import gemini_fax
    if page_read and gemini_fax.verification_route(verified_input.selected_pdf_receipt):
        config_service._validate_authored_facility_config(quad_configured_input["facility"], selected_template_id)
        return {"_verified_pdf_bytes": pdf_bytes_override, "selected_pdf_receipt": verified_input.selected_pdf_receipt,
                "configured_input": quad_configured_input, "week_sheet_name": week_sheet_name,
                "rotation": fax_rotation, "quad": quad_override_px, "render_width": render_width,
                "header_axis": header_axis_override, "row_axis": row_axis_override,
                "source": "gemini_fax_page"}
    if page_read and gemini_fax.staging_worker():
        raise ValueError("fax_inference_outside_staging")
    structure_dir = output_dir / "_structure_template"
    structure_dir.mkdir(parents=True, exist_ok=True)
    from src.services.storage_service import verify_selected_pdf_bytes

    verify_selected_pdf_bytes(pdf_bytes_override)
    materialized_fax_pdf = structure_dir / f"{order_id}_fax.pdf"
    materialized_fax_pdf.write_bytes(pdf_bytes_override)
    fax_pdf_for_registration = str(materialized_fax_pdf)
    facility_config = deepcopy(quad_configured_input["facility"])
    config_service._validate_authored_facility_config(facility_config, selected_template_id)
    if not isinstance(facility_config, dict):
        raise ValueError("facility_config_missing")
    from src.services import ocr_structure_template
    from src.services.hakodate_fixed_quad_registration_service import (
        build_fixed_quad_template_registration,
        registration_template_axes_from_workbook,
        render_pdf_page_to_bgr,
    )

    structure_xlsx = structure_dir / f"{facility_id}_{order_id}_master_facility_template.xlsx"
    structure_pdf = structure_xlsx.with_suffix(".pdf")
    template_sheet_name = master_order_form_template_service.FACILITY_TEMPLATE_SHEET_NAME
    accepted_canvas_width, accepted_canvas_height = 2362, 4273
    entries = (synchronous_write_input or review_start_input)["physical_menu_entries"]

    def build_template():
        master_order_form_template_service.build_facility_template_xlsx(
            facility_config=facility_config, output_path=structure_xlsx,
            week_value=week_code, week_menu_entries=deepcopy(entries),
        )
        render_workbook_path_to_pdf(structure_xlsx, output_path=structure_pdf, sheet_name=template_sheet_name)
        image = render_pdf_page_to_bgr(str(structure_pdf), width=accepted_canvas_width)
        bbox = _estimate_hakodate_template_bbox_from_rendered_image(image)
        x, y = registration_template_axes_from_workbook(
            structure_xlsx, sheet_name=template_sheet_name, canvas_width=accepted_canvas_width,
            canvas_height=accepted_canvas_height, table_bbox=bbox,
        )
        return bbox, x, y

    template_bbox, template_axes_x, template_axes_y = ocr_structure_template.prepare(
        structure_xlsx, structure_pdf, facility_config, week_code, entries, template_sheet_name,
        accepted_canvas_width, accepted_canvas_height, build_template,
    )
    registration_dir = structure_dir / f"{facility_id}_{order_id}_fixed_quad"
    verify_selected_pdf_bytes(pdf_bytes_override)
    registration, _images = build_fixed_quad_template_registration(
        facility_code=facility_id,
        order_id=order_id,
        fax_pdf=fax_pdf_for_registration,
        template_pdf=str(structure_pdf),
        quad_px=quad_override_px,
        manifest_template_bbox=template_bbox,
        canvas_width=accepted_canvas_width,
        canvas_height=accepted_canvas_height,
        render_width=render_width,
        quad_source=quad_override_source,
        rotation_degrees=fax_rotation or 0,
        output_dir=registration_dir,
        template_axes_x=template_axes_x,
        template_axes_y=template_axes_y,
        template_workbook_path=structure_xlsx,
        template_sheet_name=template_sheet_name,
        page=_authored_geometry_page(quad_configured_input),
    )
    step2_png = Path(registration.outputs["step2"])
    from src.services.hakodate_step_review_pipeline_service import canonical_target_semantics
    original_plan = hakodate_cell_ocr_batch_service.capture_original_target_plan(configured_input=quad_configured_input, physical_menu_entries=original_input["physical_menu_entries"], week_code=week_code)
    return {
        "order_id": order_id,
        "facility_code": facility_id,
        "facility_id": facility_id,
        "fax_pdf": fax_pdf_for_registration,
        "week_code": week_code,
        "_verified_pdf_bytes": pdf_bytes_override,
        "configured_input": deepcopy(quad_configured_input),
        "original_physical_draft": hakodate_cell_ocr_batch_service.original_physical_draft(physical_menu_entries=original_input["physical_menu_entries"], week_code=week_code),
        "original_expected_sheet_cells": hakodate_cell_ocr_batch_service.expected_sheet_cells_from_target_regions(original_plan),
        "original_target_semantics": _json_snapshot(canonical_target_semantics(original_plan)),
        "selected_page": _authored_geometry_page(quad_configured_input),
        "selected_pdf_receipt": deepcopy(verified_input.selected_pdf_receipt),
        "template_xlsx": str(structure_xlsx),
        "template_pdf": str(structure_pdf),
        "template_sheet_name": template_sheet_name,
        "fax_template_id": selected_template_id,
        "template_id": selected_template_id,
        "step2_png": str(step2_png),
        "template_bbox": template_bbox,
        "template_axes_x": template_axes_x,
        "template_axes_y": template_axes_y,
        "quad_px": registration.quad_px,
        "quad_source": registration.quad_source,
        "fax_rotation_degrees": fax_rotation or 0,
        "quad_override": deepcopy(workflow_meta.get("quad_override")),
        "header_axis_override": header_axis_override,
        "row_axis_override": row_axis_override,
        "week_sheet_name": week_sheet_name,
        "source": "live_order_master_facility_template",
    }


def _geometry_review_canvas(item):
    from src.services.hakodate_fixed_quad_registration_service import render_pdf_page_to_bgr, rectify_fax_to_template_grid
    from src.services.hakodate_step_review_pipeline_service import prepare_rectified_ruling_canvas
    import cv2
    canvas = cv2.imread(item["step2_png"])
    if canvas is None:
        raise ValueError("geometry_review_canvas_missing")
    height, width = canvas.shape[:2]
    table_bbox = [item["template_axes_x"][0], item["template_axes_y"][0], item["template_axes_x"][-1], item["template_axes_y"][-1]]
    raw = rectify_fax_to_template_grid(
        render_pdf_page_to_bgr(item["fax_pdf"], width=1864, page=item["selected_page"]),
        quad_px=item["quad_px"],
        table_bbox=table_bbox,
        canvas_width=width, canvas_height=height,
    )
    corrected, evidence = prepare_rectified_ruling_canvas(
        raw, table_bbox=table_bbox, row_axis_override=item.get("row_axis_override"),
    )
    item["ruling_slant_before_detection"] = evidence
    return corrected


def build_hakodate_header_axis_review(order_id: str, *, source_receipt: dict, start_input: dict) -> dict[str, Any]:
    from src.services import hakodate_cell_ocr_batch_service
    from src.services import ocr_row_recovery_service
    from PIL import Image

    with session_scope() as session:
        order = session.get(Order, order_id)
        if not order:
            raise ValueError("order_not_found")
        facility_id = str(source_receipt["order_input_identity"]["facility_code"] or "").strip()
    if not facility_id:
        raise ValueError("facility_missing")
    _validate_geometry_source(source_receipt, source_receipt["selected_pdf_receipt"], start_input["configured_input"], source_receipt["order_input_identity"])
    with tempfile.TemporaryDirectory(prefix=f"hakodate_header_review_{order_id}_") as tmp:
        output_dir = Path(tmp)
        runtime_item = _build_live_hakodate_manifest_item(
            order_id=order_id,
            facility_id=facility_id,
            output_dir=output_dir,
            render_width=1864,
            document_uri_override=source_receipt["selected_pdf_receipt"]["storage_uri"],
            pdf_bytes_override=_load_axis_review_pdf(source_receipt),
            configured_input=start_input["configured_input"],
            review_start_input=start_input,
        )
        rectified_fax = _geometry_review_canvas(runtime_item)
        if rectified_fax is None:
            raise ValueError("header_axis_review_rectified_canvas_missing")
        template_xs = [int(value) for value in runtime_item.get("template_axes_x") or []]
        template_ys = [int(value) for value in runtime_item.get("template_axes_y") or []]
        week_sheet_name = str(runtime_item.get("week_sheet_name") or "").strip() or hakodate_cell_ocr_batch_service.WEEK_SHEET_NAME
        worksheet = hakodate_assignment_service._worksheet_for_manifest_structure_template(  # noqa: SLF001
            item=runtime_item,
            facility_id=facility_id,
            week_sheet_name=week_sheet_name,
        )
        fax_template = captured_fax_template(runtime_item, facility_id)  # noqa: SLF001
        aligned_xs, aligned_ys, axis_evidence, _axis_match_image = hakodate_cell_ocr_batch_service._align_axes(  # noqa: SLF001
            rectified_fax=rectified_fax,
            template_xs=template_xs,
            template_ys=template_ys,
            worksheet=worksheet,
            fax_template=fax_template,
            header_axis_override=runtime_item.get("header_axis_override")
            if isinstance(runtime_item.get("header_axis_override"), dict)
            else None,
            row_axis_override=runtime_item.get("row_axis_override")
            if isinstance(runtime_item.get("row_axis_override"), dict)
            else None,
            diagnostic_only=True,
        )
        image = Image.fromarray(hakodate_cell_ocr_batch_service.cv2.cvtColor(rectified_fax, hakodate_cell_ocr_batch_service.cv2.COLOR_BGR2RGB))
        match = axis_evidence.get("header_intersection_x_match") if isinstance(axis_evidence, dict) else {}
        if not isinstance(match, dict):
            match = {}
        header_roi = match.get("header_roi")
        if not isinstance(header_roi, list) or len(header_roi) != 4:
            table_bbox = runtime_item.get("template_bbox") or [0, 0, image.width, min(image.height, 360)]
            x0, y0, x1, y1 = [int(round(float(value))) for value in table_bbox]
            header_roi = [x0, max(0, y0 - 24), x1, min(image.height, y0 + 260)]
        x0, y0, x1, y1 = [int(round(float(value))) for value in header_roi]
        pad = 36
        crop_box = [
            max(0, x0 - pad),
            max(0, y0 - pad),
            min(image.width, x1 + pad),
            min(image.height, y1 + pad),
        ]
        crop = image.crop(tuple(crop_box))
        buf = io.BytesIO()
        crop.save(buf, format="PNG")
        corrected_xs = (match.get("corrected_xs") if runtime_item.get("header_axis_override")
                        else ocr_row_recovery_service.header_candidates(match))
        if not isinstance(corrected_xs, list):
            corrected_xs = []
        xs: list[float] = []
        for raw in corrected_xs:
            if type(raw) in (int, float) and math.isfinite(raw):
                xs.append(float(raw))
        y_clusters = match.get("fax_y_clusters")
        y_levels: list[float] = []
        if isinstance(y_clusters, list):
            for cluster in y_clusters:
                if not isinstance(cluster, dict):
                    continue
                try:
                    y_levels.append(round(float(cluster.get("value")), 3))
                except (TypeError, ValueError):
                    continue
        _validate_geometry_source(source_receipt, source_receipt["selected_pdf_receipt"], start_input["configured_input"], source_receipt["order_input_identity"])
        return {
            "order_id": order_id,
            "status": "ready" if match.get("used") else "needs_correction",
            "error_detail": None if match.get("used") else match.get("reason"),
            "guidance": ocr_row_recovery_service.review_guidance(match.get("reason"), axis="header", match=match),
            "column_labels": [" / ".join(dict.fromkeys(str(worksheet.cell(row=row, column=column).value)
                for row in range(7, 11) if worksheet.cell(row=row, column=column).value is not None))
                for column in range(1, worksheet.max_column + 1)],
            "image_png_base64": base64.b64encode(buf.getvalue()).decode("ascii"),
            "image_size": [crop.width, crop.height],
            "crop_box": crop_box,
            "canvas_size": [image.width, image.height],
            "x_positions": xs,
            "y_levels": y_levels,
            "axis_evidence": match,
            "saved_override": runtime_item.get("header_axis_override"),
            "coordinate_space": {"mode": "template_canvas", "width": image.width, "height": image.height,
                "ruling_slant_version": runtime_item.get("ruling_slant_before_detection", {}).get("coordinate_version")},
            "source": "hakodate_header_axis_review",
        }


def _load_axis_review_pdf(source_receipt):
    from src.services.storage_service import load_selected_pdf_bytes
    receipt = source_receipt["selected_pdf_receipt"]
    return load_selected_pdf_bytes(receipt["storage_uri"], receipt)


def build_hakodate_row_axis_review(order_id: str, *, source_receipt: dict, start_input: dict) -> dict[str, Any]:
    from src.services import hakodate_cell_ocr_batch_service
    from PIL import Image

    with session_scope() as session:
        order = session.get(Order, order_id)
        if not order:
            raise ValueError("order_not_found")
        facility_id = str(source_receipt["order_input_identity"]["facility_code"] or "").strip()
    if not facility_id:
        raise ValueError("facility_missing")
    _validate_geometry_source(source_receipt, source_receipt["selected_pdf_receipt"], start_input["configured_input"], source_receipt["order_input_identity"])
    with tempfile.TemporaryDirectory(prefix=f"hakodate_row_review_{order_id}_") as tmp:
        output_dir = Path(tmp)
        runtime_item = _build_live_hakodate_manifest_item(
            order_id=order_id,
            facility_id=facility_id,
            output_dir=output_dir,
            render_width=1864,
            document_uri_override=source_receipt["selected_pdf_receipt"]["storage_uri"],
            pdf_bytes_override=_load_axis_review_pdf(source_receipt),
            configured_input=start_input["configured_input"],
            review_start_input=start_input,
        )
        rectified_fax = _geometry_review_canvas(runtime_item)
        if rectified_fax is None:
            raise ValueError("row_axis_review_rectified_canvas_missing")
        template_xs = [int(value) for value in runtime_item.get("template_axes_x") or []]
        template_ys = [int(value) for value in runtime_item.get("template_axes_y") or []]
        week_sheet_name = str(runtime_item.get("week_sheet_name") or "").strip() or hakodate_cell_ocr_batch_service.WEEK_SHEET_NAME
        worksheet = hakodate_assignment_service._worksheet_for_manifest_structure_template(  # noqa: SLF001
            item=runtime_item,
            facility_id=facility_id,
            week_sheet_name=week_sheet_name,
        )
        fax_template = captured_fax_template(runtime_item, facility_id)  # noqa: SLF001
        aligned_xs, aligned_ys, axis_evidence, _axis_match_image = hakodate_cell_ocr_batch_service._align_axes(  # noqa: SLF001
            rectified_fax=rectified_fax,
            template_xs=template_xs,
            template_ys=template_ys,
            worksheet=worksheet,
            fax_template=fax_template,
            header_axis_override=runtime_item.get("header_axis_override")
            if isinstance(runtime_item.get("header_axis_override"), dict)
            else None,
            row_axis_override=runtime_item.get("row_axis_override")
            if isinstance(runtime_item.get("row_axis_override"), dict)
            else None,
            diagnostic_only=True,
        )
        image = Image.fromarray(hakodate_cell_ocr_batch_service.cv2.cvtColor(rectified_fax, hakodate_cell_ocr_batch_service.cv2.COLOR_BGR2RGB))
        match = axis_evidence["row_intersection_y_match"]
        diagnostic_error = match.get("reason") if match.get("diagnostic_only") else None
        header_match = axis_evidence.get("header_intersection_x_match") or {}
        if not header_match.get("used"):
            diagnostic_error = "header_axis_unresolved"
        if diagnostic_error is None:
            try:
                resolve_fax_menu_row_indexes(runtime_item["original_physical_draft"], match)
            except ValueError as exc:
                diagnostic_error = str(exc)
        from src.services import ocr_row_recovery_service, master_order_form_template_service
        days = ocr_row_recovery_service.calendar_contract(
            master_order_form_template_service.validated_body_row_plan(worksheet),
            week_value=master_order_form_template_service.validated_body_week_value(worksheet),
        )
        structural = match.get("structural_match") or {}
        day_source = match.get("canonical_day_source") or structural.get("canonical_day_source") or {}
        buf = io.BytesIO()
        image.save(buf, format="PNG")
        match = axis_evidence.get("row_intersection_y_match") if isinstance(axis_evidence, dict) else {}
        if not isinstance(match, dict):
            match = {}
        corrected_ys = match.get("corrected_ys")
        if not isinstance(corrected_ys, list) or len(corrected_ys) < 2:
            corrected_ys = [cluster["value"] for cluster in match.get("raw_fax_y_clusters", [])]
        ys: list[float] = []
        for raw in corrected_ys:
            try:
                ys.append(round(float(raw), 3))
            except (TypeError, ValueError):
                continue
        _validate_geometry_source(source_receipt, source_receipt["selected_pdf_receipt"], start_input["configured_input"], source_receipt["order_input_identity"])
        return {
            "order_id": order_id,
            "status": "needs_correction" if diagnostic_error else "ready",
            "error_detail": diagnostic_error,
            "guidance": ocr_row_recovery_service.review_guidance(diagnostic_error, axis="row", match=match),
            "prerequisite_action": None if header_match.get("used") else "review_header_boundaries",
            "calendar_days": days,
            "boundary_diagnostics": {
                "expected": day_source.get("canonical_date_column_boundary_indexes"),
                "actual": day_source.get("observed_date_column_boundary_indexes"),
                "missing": match.get("missing_date_column_boundary_indexes"),
                "extra": match.get("extra_date_column_boundary_indexes"),
            },
            "body_day_boundary_indexes": ocr_row_recovery_service.observed_day_candidates(days, match),
            "header_band_count": len(master_order_form_template_service.TEMPLATE_HEADER_EDGE_ROWS),
            "image_png_base64": base64.b64encode(buf.getvalue()).decode("ascii"),
            "image_size": [image.width, image.height],
            "canvas_size": [image.width, image.height],
            "y_positions": ys,
            "x_levels": [round(float(value), 3) for value in aligned_xs],
            "axis_evidence": match,
            "row_height_quality": match.get("row_height_quality") if isinstance(match.get("row_height_quality"), dict) else None,
            "saved_override": runtime_item.get("row_axis_override"),
            "coordinate_space": {"mode": "template_canvas", "width": image.width, "height": image.height,
                "ruling_slant_version": runtime_item.get("ruling_slant_before_detection", {}).get("coordinate_version")},
            "source": "hakodate_row_axis_review",
        }


def _hakodate_overlay_fingerprint(
    *,
    target_cells: list[dict[str, Any]],
    assignments: list[dict[str, Any]],
) -> str:
    return hashlib.sha256(
        json.dumps(
            {
                "target_cells": [
                    {
                        "target_cell_id": item.get("target_cell_id"),
                        "sheet_cell": item.get("sheet_cell"),
                        "bbox": item.get("bbox"),
                        "center": item.get("center"),
                    }
                    for item in target_cells
                    if isinstance(item, dict)
                ],
                "assignments": [
                    {
                        "target_cell_id": item.get("target_cell_id"),
                        "sheet_cell": item.get("sheet_cell"),
                        "assigned_value": item.get("assigned_value"),
                    }
                    for item in assignments
                    if isinstance(item, dict)
                ],
            },
            ensure_ascii=False,
            sort_keys=True,
            default=str,
        ).encode("utf-8")
    ).hexdigest()


def _persist_hakodate_recognition_checkpoint(**kwargs):
    from src.services.hakodate_ocr_checkpoint_service import persist_recognizer_checkpoint

    execution = current_nonworkflow_execution()
    job_id = execution["job_id"] if execution is not None else _workflow_ocr_job_id.get()
    if not job_id:
        raise ValueError("recognition_checkpoint_job_required")
    checkpoint = persist_recognizer_checkpoint(**kwargs)
    updated = _update_reparse_job_progress(
        job_id, processing_stage="recognition", result_state="processing",
        metrics_patch={"recognition_checkpoint": checkpoint, "recovery_action": "review_recognition_cells"},
    )
    if updated is None:
        raise ValueError("recognition_checkpoint_job_ownership_changed")
    return checkpoint


def _hakodate_canonical_payload_from_manifest_item(
    *,
    order_id: str,
    facility_id: str | None,
    item: dict[str, Any],
    document_uri_override: str | None = None,
    pdf_bytes_override: bytes | None = None,
    configured_input: dict[str, Any] | None = None,
    synchronous_write_input: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    from src.services import hakodate_cell_ocr_batch_service

    draft_sheet = _hakodate_best_method_draft_sheet(order_id, synchronous_write_input=synchronous_write_input)
    if not isinstance(draft_sheet, dict):
        raise ValueError("hakodate_best_method_draft_sheet_missing")
    captured = synchronous_write_input if synchronous_write_input is not None else processing_start_read_input()
    if synchronous_write_input is not None:
        captured = {
            **captured,
            "order": captured["input_versions"]["order"],
            "workflow": {"secondary_actions_json": captured["workflow_meta"]},
        }
    meta = ((captured.get("workflow") or {}).get("secondary_actions_json") or {}).get("workflow_v2") or {}
    recognition_override = meta.get("recognition_override")
    resume_options = {}
    retained_evidence = {}
    with tempfile.TemporaryDirectory(prefix=f"hakodate_canonical_{order_id}_") as tmp:
        output_dir = Path(tmp)
        runtime_item = dict(item)
        if recognition_override is not None:
            from src.services import ocr_recognition_recovery_service as recovery
            from src.services.storage_service import load_selected_pdf_bytes
            if (not isinstance(recognition_override, dict)
                    or recognition_override.get("source") != "operator"
                    or not recognition_override.get("edited_by")):
                raise ValueError("recognition_operator_identity_required")
            recovery.require_resume_source_receipt(recognition_override)
            receipt = (captured["input_versions"]["selected_pdf_receipt"]
                       if synchronous_write_input is not None else processing_start_pdf_receipt())
            if not isinstance(receipt, dict):
                raise ValueError("selected_pdf_source_required")
            runtime_item = recovery.current_item(
                recognition_override["checkpoint"], captured,
                {"selected_pdf_receipt": receipt}, order_id,
            )
            if document_uri_override is not None and document_uri_override != receipt["storage_uri"]:
                raise ValueError("selected_pdf_input_mismatch")
            runtime_item["_verified_pdf_bytes"] = (
                pdf_bytes_override if pdf_bytes_override is not None
                else load_selected_pdf_bytes(receipt["storage_uri"], receipt)
            )
            mode = recognition_override.get("mode")
            source_receipt = recognition_override.get("source_receipt") or {}
            if mode == recovery.DIAGNOSTIC_SUBSET:
                records, original_evidence = recovery.resume_diagnostic_source(recognition_override, item=runtime_item, captured=captured)
                required_cells = source_receipt["recognition_review_cells"]
                resume_options["recognized_records"] = records
                retained_evidence = {(row.get("engine_metadata") or {})["sheet_cell"]: row for row in original_evidence}
            elif ((mode == recovery.FULL_MANUAL and source_receipt.get("recognition_mode") == mode)
                  or (mode is None and "recognition_mode" not in source_receipt)):
                # Stored pre-mode overrides have the original complete-manual contract.
                recovery.validate_manual_resume(recognition_override, item=runtime_item)
                required_cells = runtime_item["original_expected_sheet_cells"]
            else:
                raise ValueError("recognition_recovery_mode_changed")
            resume_options.update(recognition_checkpoint=recognition_override["checkpoint"],
                operator_values=recovery.operator_values(recognition_override.get("values"), required_cells))
        elif not all(str(runtime_item.get(key) or "").strip() for key in ("fax_pdf", "template_pdf", "step2_png")):
            if not facility_id:
                raise ValueError("facility_missing")
            runtime_item = _build_live_hakodate_manifest_item(
                order_id=order_id,
                facility_id=facility_id,
                output_dir=output_dir,
                render_width=1864,
                document_uri_override=document_uri_override,
                pdf_bytes_override=pdf_bytes_override,
                page_read=True,
                configured_input=configured_input,
                synchronous_write_input=synchronous_write_input,
            )
        else:
            raise ValueError("hakodate_manifest_selected_pdf_receipt_required")
        from src.services.storage_service import verify_selected_pdf_bytes
        verify_selected_pdf_bytes(runtime_item["_verified_pdf_bytes"], runtime_item["selected_pdf_receipt"])
        original_source = _hakodate_owned_source(runtime_item["configured_input"], runtime_item["selected_pdf_receipt"], synchronous_write_input)
        runtime_item["original_expected_sheet_cells"] = deepcopy(original_source["expected_sheet_cells"])
        runtime_item["original_target_semantics"] = deepcopy(original_source["expected_target_semantics"])
        from src.services import gemini_fax
        direct = recognition_override is None and runtime_item.get("source") == "gemini_fax_page"
        if direct:
            result = gemini_fax.build_result(
                pdf=runtime_item["_verified_pdf_bytes"],
                captured={**captured, "fax_order_id": order_id, "fax_resume": gemini_fax.resume_reference(meta), "selected_pdf_receipt": runtime_item["selected_pdf_receipt"]},
                plan=original_source["expected_target_semantics"], sheet=draft_sheet, layout=runtime_item,
                output_dir=output_dir, page=original_source["page"])
        else:
            # Normal orders and historical checkpoints retain their existing reader.
            result, _review_page = hakodate_cell_ocr_batch_service.build_hakodate_best_method_for_manifest_item(
                item=runtime_item,
                page=_authored_geometry_page(runtime_item["configured_input"]),
                draft_sheet=draft_sheet,
                output_dir=output_dir,
                render_width=1864,
                checkpoint_callback=_persist_hakodate_recognition_checkpoint if synchronous_write_input is None else None,
                **resume_options,
            )
        runtime_metrics_raw = getattr(result, "metrics", None)
        runtime_metrics = dict(runtime_metrics_raw) if isinstance(runtime_metrics_raw, dict) else {}
        expected_cells = list(result.expected_sheet_cells)
        if not expected_cells or expected_cells != original_source["expected_sheet_cells"] or runtime_metrics.get("expected_sheet_cells") != expected_cells:
            raise ValueError("hakodate_expected_cells_changed")
        outputs = dict(result.outputs or {})
        regions_path = outputs.get("ocr_regions")
        records_path = outputs.get("records")
        if not regions_path:
            raise ValueError("hakodate_canonical_regions_missing")
        regions = json.loads(Path(regions_path).read_text(encoding="utf-8"))
        if not isinstance(regions, list):
            raise ValueError("hakodate_canonical_representation_invalid")
        if any(not isinstance(region, dict) for region in regions):
            raise ValueError("hakodate_canonical_representation_invalid")
        _validate_hakodate_target_identities(regions)
        digit_records: list[dict[str, Any]] = []
        if records_path and Path(records_path).exists():
            loaded_records = json.loads(Path(records_path).read_text(encoding="utf-8"))
            if isinstance(loaded_records, list):
                if any(not isinstance(item, dict) for item in loaded_records):
                    raise ValueError("hakodate_canonical_representation_invalid")
                digit_records = loaded_records
        canonical_regions: list[dict[str, Any]] = []
        raw_evidence_records: list[dict[str, Any]] = []
        for index, region in enumerate(regions):
            if not isinstance(region, dict):
                continue
            copied = dict(region)
            corrected = recognition_override is not None and region.get("sheet_cell") in resume_options["operator_values"]
            copied["source"] = "operator" if corrected else "hakodate_best_method_pipeline"
            canonical_regions.append(copied)
        if not digit_records:
            raise ValueError("hakodate_own_recognizer_records_missing")
        owned_source = _hakodate_owned_source(runtime_item["configured_input"], runtime_item["selected_pdf_receipt"], synchronous_write_input)
        owned_source["expected_sheet_cells"] = deepcopy(expected_cells)
        from src.services.hakodate_source_receipt import source_reference
        cell_source = source_reference(owned_source)
        from src.services import canonical_ocr_artifact_service
        artifact_packet = canonical_ocr_artifact_service.persist_outputs(
            order_id=order_id, outputs=outputs, source_receipt=owned_source,
            expected_sheet_cells=expected_cells, producer_version=HAKODATE_CANONICAL_PIPELINE_VERSION,
            workspace=output_dir,
            contract=canonical_ocr_artifact_service.FAX_CONTRACT if direct else canonical_ocr_artifact_service.CONTRACT,
        )
        outputs = {key: receipt["uri"] for key, receipt in artifact_packet["outputs"].items()}
        evidence_source_records = digit_records
        for index, region in enumerate(evidence_source_records):
            accepted_candidate = region.get("recognizer_accepted_candidate")
            accepted_candidate = accepted_candidate if isinstance(accepted_candidate, dict) else {}
            corrected = recognition_override is not None and region.get("sheet_cell") in resume_options["operator_values"]
            if corrected:
                cell = region.get("sheet_cell")
                values = resume_options["operator_values"]
                if (cell not in values or region.get("recognition_source") != "operator"
                        or region.get("operator_value") != values[cell]):
                    raise ValueError("recognition_operator_record_mismatch")
                raw_value = values[cell]
            elif "recognizer_raw_text" in region:
                raw_value = region["recognizer_raw_text"]
            elif "raw_text" in region:
                raw_value = region["raw_text"]
            else:
                raw_value = region.get("ocr_text")
            raw_text = str(raw_value if raw_value is not None else "")
            confidence_source = (
                accepted_candidate.get("score")
                if str(region.get("recognizer_decision_source") or "").strip() == "topk_digits"
                else region.get("recognizer_score")
            )
            box = region.get("bbox")
            center = None
            if isinstance(box, list) and len(box) == 4:
                try:
                    center = [(float(box[0]) + float(box[2])) / 2.0, (float(box[1]) + float(box[3])) / 2.0]
                except Exception:
                    center = None
            raw_evidence_records.append(
                {
                    "text": raw_text,
                    "normalized_value": None if region.get("resolution_state") == "review_required" else raw_text,
                    "bbox": box,
                    "center": center,
                    "confidence": confidence_source,
                    "evidence_id": f"hakodate-cell-{index}",
                    "engine_metadata": {
                        "source_region_id": region.get("region_id"),
                        "source_receipt": dict(cell_source),
                        "sheet_cell": region.get("sheet_cell"),
                        "ocr_contact_slot_index": region.get("ocr_contact_slot_index"),
                        "source_artifact": "best_method_records",
                        "recognizer_output": deepcopy(region),
                        "recognizer_score": region.get("recognizer_score"),
                        "recognizer_decision_source": region.get("recognizer_decision_source"),
                        "recognizer_accepted_candidate": accepted_candidate or None,
                    },
                }
            )
            if corrected:
                raw_evidence_records[-1]["engine_metadata"] = {
                    "source": "operator", "edited_by": recognition_override["edited_by"],
                    "created_at": recognition_override["created_at"],
                    "source_receipt": dict(cell_source), "sheet_cell": region["sheet_cell"],
                    "source_artifact": "best_method_records", "operator_output": deepcopy(region),
                }
        target_cells = hakodate_ocr_evidence_service.target_cells_from_regions(canonical_regions)
        for cell in target_cells:
            corrected = recognition_override is not None and cell.get("sheet_cell") in resume_options["operator_values"]
            cell["source"] = "operator" if corrected else "hakodate_best_method_pipeline"
            cell["source_receipt"] = dict(cell_source)
        evidence_records = hakodate_ocr_evidence_service.evidence_from_records(
            raw_evidence_records,
            run_id=f"{order_id}:hakodate-best-method",
            engine=result.ocr_engine,
            source_scope="gemini_fax_page" if direct else ("operator_cell_review" if recognition_override is not None else "hakodate_cell_crop_batch"),
            raw_payload_ref=outputs["records"],
            retain_empty_records=True,
        )
        for index, record in enumerate(evidence_records):
            cell = record["engine_metadata"]["sheet_cell"]
            if recognition_override is not None and cell in resume_options["operator_values"]:
                record["engine"] = "operator"
            if cell in retained_evidence and cell not in resume_options["operator_values"]:
                # Only the new artifact/ownership envelope changes, not recognized content.
                retained = deepcopy(retained_evidence[cell])
                retained["raw_payload_ref"] = outputs["records"]
                retained["engine_metadata"]["source_receipt"] = dict(cell_source)
                evidence_records[index] = retained
        recognition_review = hakodate_ocr_evidence_service.recognition_review(evidence_records)
        _validate_hakodate_owned_artifacts(
            {
                "hakodate_recognition_review": recognition_review,
                "hakodate_repair_source_receipt": owned_source,
                "hakodate_canonical_pipeline": {
                    "status": "ready", "version": HAKODATE_CANONICAL_PIPELINE_VERSION,
                    "expected_sheet_cells": expected_cells, "requested_order_id": order_id,
                    "outputs": outputs, "artifact_packet": artifact_packet,
                },
                "hakodate_overlay": {"uri": outputs["overlay"], "sheet_review_base_uri": outputs["sheet_review_base"]},
                "hakodate_preprocessing": {"target_cell_map": target_cells},
                "hakodate_ocr_evidence": {"records": evidence_records},
                "hakodate_ocr_evidence_records": evidence_records,
            },
            _hakodate_owned_source(runtime_item["configured_input"], runtime_item["selected_pdf_receipt"], synchronous_write_input),
            allow_review=True,
        )
        canonical_blockers: list[str] = []
        if not target_cells:
            canonical_blockers.append("hakodate_target_cell_map_missing")
        if not evidence_records:
            canonical_blockers.append("hakodate_ocr_evidence_missing")
        assignment_result = (
            hakodate_ocr_evidence_service.assign_evidence_to_target_cells(
                evidence_records=evidence_records,
                target_cells=target_cells,
            )
            if target_cells and evidence_records
            else {
                "assignments": [],
                "blockers": [],
                "summary": {"assigned_target_count": 0},
            }
        )
        canonical_blockers.extend(
            str(item).strip()
            for item in (assignment_result.get("blockers") or [])
            if str(item).strip()
        )
        assigned_target_count = int((assignment_result.get("summary") or {}).get("assigned_target_count") or 0)
        if assigned_target_count <= 0 and not hakodate_ocr_evidence_service.has_resolved_blank_targets(assignment_result):
            canonical_blockers.append("hakodate_assignment_missing")
        canonical_blockers = list(dict.fromkeys(item for item in canonical_blockers if item))
        overlay_fingerprint = _hakodate_overlay_fingerprint(
            target_cells=target_cells,
            assignments=[
                item
                for item in (assignment_result.get("assignments") or [])
                if isinstance(item, dict)
            ],
        )
        overlay_uri = outputs["overlay"]
        sheet_review_base_uri = outputs["sheet_review_base"]
        return {
            "hakodate_recognition_review": recognition_review,
            "hakodate_repair_source_receipt": owned_source,
            "hakodate_preprocessing": {
                "target_cell_map": target_cells,
                "source": "hakodate_best_method_pipeline",
                "quality_gate": {
                    "ok": not canonical_blockers,
                    "target_cell_count": len(target_cells),
                    "evidence_record_count": len(evidence_records),
                    "assigned_target_count": assigned_target_count,
                    "blockers": canonical_blockers,
                },
            },
            "hakodate_ocr_evidence_records": evidence_records,
            "hakodate_ocr_evidence": {"records": deepcopy(evidence_records)},
            "hakodate_overlay": {
                "uri": overlay_uri,
                **({"fax_notes": result.fax_notes, "fax_headers": result.fax_headers} if direct else {}),
                "sheet_review_base_uri": sheet_review_base_uri,
                "fingerprint": overlay_fingerprint,
                "producer": "hakodate_best_method_pipeline",
                "version": HAKODATE_CANONICAL_PIPELINE_VERSION,
                "generated_at": datetime.utcnow().isoformat(),
                "content_type": "image/png",
            }
            if overlay_uri
            else None,
            "hakodate_canonical_pipeline": {
                "producer": "gemini_fax.build_result" if direct else "hakodate_cell_ocr_batch_service.build_hakodate_best_method_for_manifest_item",
                "version": HAKODATE_CANONICAL_PIPELINE_VERSION,
                "expected_sheet_cells": expected_cells,
                "status": "ready" if not canonical_blockers else "blocked",
                "blockers": canonical_blockers,
                "source": str(runtime_item.get("source") or "live_order_facility_source_workbook"),
                "manifest_path": None,
                "manifest_order_id": None,
                "manifest_facility_code": None,
                "requested_order_id": order_id,
                "requested_facility_id": facility_id,
                "draft_sheet_source": "processing_start_physical_menu",
                "week_sheet_name": runtime_item.get("week_sheet_name"),
                "template_bbox": runtime_item.get("template_bbox"),
                "target_cell_count": len(target_cells),
                "evidence_record_count": len(evidence_records),
                "assigned_target_count": assigned_target_count,
                "metrics": runtime_metrics,
                "outputs": outputs,
                "artifact_packet": artifact_packet,
            },
            "metrics": runtime_metrics,
        }


def _augment_hakodate_ocr_payload_artifacts(
    *,
    order_id: str,
    payload: dict[str, Any],
    template: dict[str, Any] | None,
    force_hakodate: bool = False,
    selected_pdf_receipt: dict[str, Any] | None = None,
    configured_input: dict[str, Any] | None = None,
    synchronous_write_input: dict[str, Any] | None = None,
) -> dict[str, Any]:
    if not isinstance(template, dict):
        return payload
    if (
        not force_hakodate
        and hakodate_assignment_service.resolve_quantity_assignment_strategy(template) != "hakodate"
    ):
        return payload
    next_payload = dict(payload)
    pipeline = next_payload.get("hakodate_canonical_pipeline")
    if not force_hakodate and isinstance(pipeline, dict) and pipeline.get("version") != HAKODATE_CANONICAL_PIPELINE_VERSION:
        next_payload["hakodate_canonical_pipeline"] = {"status": "blocked", "blockers": ["hakodate_canonical_version_required"]}
        return next_payload
    try:
        if (
            not force_hakodate
            and _payload_has_current_hakodate_canonical_pipeline(next_payload)
            and _payload_has_hakodate_target_cells(next_payload)
            and _payload_has_hakodate_evidence_records(
                next_payload,
                order_id=order_id,
            )
        ):
            receipt = selected_pdf_receipt if selected_pdf_receipt is not None else processing_start_pdf_receipt()
            _validate_hakodate_owned_artifacts(next_payload, _hakodate_owned_source(configured_input, receipt, synchronous_write_input))
            return next_payload
    except ValueError as exc:
        next_payload["hakodate_canonical_pipeline"] = {"status": "blocked", "blockers": [str(exc)]}
        return next_payload
    try:
        original_order = synchronous_write_input["input_versions"]["order"] if synchronous_write_input is not None else processing_start_read_input()["order"]
        facility_id = str(original_order.get("facility_code") or "").strip() or None
        from src.services.storage_service import load_selected_pdf_bytes
        receipt = selected_pdf_receipt if selected_pdf_receipt is not None else processing_start_pdf_receipt()
        own_pdf_bytes = load_selected_pdf_bytes(receipt["storage_uri"], receipt)
        canonical_payload = _hakodate_canonical_payload_from_manifest_item(
            order_id=order_id,
            facility_id=facility_id,
            item={"source": "live_order_facility_source_workbook"},
            document_uri_override=receipt["storage_uri"],
            pdf_bytes_override=own_pdf_bytes,
            configured_input=configured_input,
            synchronous_write_input=synchronous_write_input,
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("Hakodate canonical live pipeline failed", order_id=order_id, error=str(exc))
        next_payload["hakodate_canonical_pipeline"] = {
            "producer": _hakodate_canonical_payload_from_manifest_item.__name__,
            "status": "blocked",
            "blockers": ["hakodate_canonical_pipeline_failed"],
            "source": "live_order_facility_source_workbook",
            "manifest_path": None,
            "error": str(exc),
        }
        return next_payload
    if not isinstance(canonical_payload, dict):
        next_payload["hakodate_canonical_pipeline"] = {
            "producer": _hakodate_canonical_payload_from_manifest_item.__name__,
            "status": "blocked",
            "blockers": ["hakodate_canonical_pipeline_failed"],
            "source": "live_order_facility_source_workbook",
            "manifest_path": None,
        }
        return next_payload
    for key in ("hakodate_preprocessing", "hakodate_target_cell_map", "hakodate_ocr_evidence", "hakodate_ocr_evidence_records"):
        next_payload.pop(key, None)
    try:
        if not _payload_has_hakodate_target_cells(canonical_payload) or not _payload_has_hakodate_evidence_records(canonical_payload, order_id=order_id):
            next_payload["hakodate_canonical_pipeline"] = {"status": "blocked", "blockers": ["hakodate_own_artifacts_incomplete"]}
            return next_payload
        _validate_hakodate_owned_artifacts(canonical_payload, _hakodate_owned_source(configured_input, receipt, synchronous_write_input), allow_review=True)
    except ValueError as exc:
        next_payload["hakodate_canonical_pipeline"] = {"status": "blocked", "blockers": [str(exc)]}
        return next_payload
    for key, value in canonical_payload.items():
        if value is not None:
            next_payload[key] = value
    return next_payload


def _empty_ocr_numeric_cell_summary() -> dict[str, int]:
    return {
        "raw_ocr_numeric_count": 0,
        "accepted_count": 0,
        "deterministic_candidate_count": 0,
        "weak_candidate_count": 0,
        "unresolved_count": 0,
    }


def _hakodate_ocr_confidence_tier(confidence: object) -> str:
    score = hakodate_ocr_evidence_service.normalize_ocr_confidence(confidence)
    if score is None:
        return ""
    if score >= 0.90:
        return "high"
    if score >= 0.15:
        return "medium"
    if score >= 0.05:
        return "low"
    return ""


def _hakodate_ocr_classification_for_confidence(confidence: object) -> str:
    tier = _hakodate_ocr_confidence_tier(confidence)
    if tier == "high":
        return "accepted"
    if tier == "medium":
        return "deterministic_candidate"
    if tier == "low":
        return "weak_candidate"
    return "unresolved"


def _hakodate_ocr_placement_basis_for_confidence(confidence: object) -> str:
    classification = _hakodate_ocr_classification_for_confidence(confidence)
    if classification == "accepted":
        return "hakodate_ocr_strict_threshold"
    if classification == "deterministic_candidate":
        return "hakodate_ocr_assisted_threshold"
    if classification == "weak_candidate":
        return "hakodate_ocr_suggestion_threshold"
    return "hakodate_ocr_below_threshold"


def _build_ocr_numeric_cell_item(
    *,
    classification: str,
    value: str,
    confidence_tier: str,
    placement_basis: str,
    read_basis: str,
    source_row_index: int,
    source_col_index: int,
    target_row_index: int | None = None,
    target_col_index: int | None = None,
    date_key: str = "",
    daypart_key: str = "",
    menu_key: str = "",
    reason: str | None = None,
) -> dict[str, Any]:
    item: dict[str, Any] = {
        "classification": str(classification or "").strip(),
        "value": str(value or "").strip(),
        "confidence_tier": str(confidence_tier or "").strip(),
        "placement_basis": str(placement_basis or "").strip(),
        "read_basis": str(read_basis or "").strip(),
        "source_row_index": int(source_row_index),
        "source_col_index": int(source_col_index),
        "date_key": str(date_key or "").strip(),
        "daypart_key": str(daypart_key or "").strip(),
        "menu_key": str(menu_key or "").strip(),
    }
    if target_row_index is not None:
        item["target_row_index"] = int(target_row_index)
    if target_col_index is not None:
        item["target_col_index"] = int(target_col_index)
    if reason:
        item["reason"] = str(reason).strip()
    return item


def _hakodate_skeleton_rows_from_baseline(baseline: dict[str, Any] | None) -> list[dict[str, Any]]:
    if not isinstance(baseline, dict):
        return []
    fields = [str(field).strip() for field in (baseline.get("fields") or []) if str(field).strip()]
    rows = [list(row) for row in (baseline.get("rows") or []) if isinstance(row, list)]
    row_ids = [str(item).strip() for item in (baseline.get("row_ids") or []) if str(item).strip()]
    if not fields or not rows:
        return []

    def _index(*candidates: str) -> int | None:
        for candidate in candidates:
            if candidate in fields:
                return fields.index(candidate)
        return None

    date_idx = _index("date", "date_mmdd")
    daypart_idx = _index("daypart")
    menu_idx = _index("menu_name", "menu")
    skeleton: list[dict[str, Any]] = []
    for row_index, row in enumerate(rows):
        row_id = row_ids[row_index] if row_index < len(row_ids) else f"row-{row_index + 1}"

        def _cell(idx: int | None) -> str:
            if idx is None or idx >= len(row):
                return ""
            return str(row[idx] or "").strip()

        skeleton.append(
            {
                "row_id": row_id,
                "date": _cell(date_idx),
                "daypart": _cell(daypart_idx),
                "menu_name": _cell(menu_idx),
            }
        )
    return skeleton


def _first_hakodate_payload_list(payload: dict[str, Any], paths: list[tuple[str, ...]], *, copy_records: bool = True) -> list[dict[str, Any]]:
    if not any(path[0] in payload for path in paths):
        return []
    canonical = None
    for index, path in enumerate(paths):
        current: Any = payload
        for key in path:
            if not isinstance(current, dict) or key not in current:
                current = ...
                break
            current = current[key]
        if current is ...:
            if index == 0:
                raise ValueError("hakodate_canonical_representation_missing")
            continue
        if not isinstance(current, list) or any(not isinstance(item, dict) for item in current):
            raise ValueError("hakodate_canonical_representation_invalid")
        if index == 0:
            canonical = current
        elif not snapshots_equal(current, canonical):
            raise ValueError("hakodate_own_artifact_representations_conflict")
    return deepcopy(canonical) if copy_records else canonical


def _extract_hakodate_target_cells_from_payload(payload: dict[str, Any] | None, *, copy_records: bool = True) -> list[dict[str, Any]]:
    if not isinstance(payload, dict):
        return []
    raw_cells = _first_hakodate_payload_list(
        payload,
        [
            ("hakodate_preprocessing", "target_cell_map"),
            ("hakodate_preprocessing", "target_cells"),
            ("hakodate_target_cell_map",),
        ],
        copy_records=copy_records,
    )
    cells: list[dict[str, Any]] = []
    for cell in raw_cells:
        source = str(cell.get("source") or "").strip()
        if source == "order_document_grid":
            raise ValueError("hakodate_target_source_invalid")
        cells.append(cell)
    return cells


def _hakodate_evidence_source_allowed(record: dict[str, Any]) -> bool:
    return ocr_evidence_service.hakodate_evidence_record_allowed(record)


def _extract_hakodate_ocr_evidence_records_from_payload(
    payload: dict[str, Any] | None,
    *,
    order_id: str,
    copy_records: bool = True,
) -> list[dict[str, Any]]:
    if not isinstance(payload, dict):
        return []
    raw_records = _first_hakodate_payload_list(
        payload,
        [
            ("hakodate_ocr_evidence", "records"),
            ("hakodate_ocr_evidence_records",),
        ],
        copy_records=copy_records,
    )
    if not raw_records:
        return []
    if any(not _hakodate_evidence_source_allowed(item) for item in raw_records):
        raise ValueError("hakodate_evidence_source_invalid")
    if any(not isinstance(item.get("evidence_id"), str) or not item["evidence_id"].strip() for item in raw_records):
        raise ValueError("hakodate_own_record_identity_missing")
    return raw_records


def _build_hakodate_evidence_assignment_from_payload(
    *,
    order_id: str,
    facility_id: str | None,
    template_id: str | None,
    payload: dict[str, Any] | None,
    facility_config: dict[str, Any],
) -> dict[str, Any]:
    from src.services.recognition_acceptance_service import accepted_values
    target_cells = _extract_hakodate_target_cells_from_payload(payload)
    evidence_records = _extract_hakodate_ocr_evidence_records_from_payload(payload, order_id=order_id)
    blockers: list[str] = []
    pipeline = (payload or {}).get("hakodate_canonical_pipeline")
    if isinstance(pipeline, dict) and pipeline.get("version") != HAKODATE_CANONICAL_PIPELINE_VERSION:
        blockers.append("hakodate_canonical_version_required")
    if not target_cells:
        blockers.append("hakodate_target_cell_map_missing")
    if not evidence_records:
        blockers.append("hakodate_ocr_evidence_missing")
    allowed_fields: set[str] = set()
    if facility_id:
        try:
            config_service._validate_authored_facility_config(facility_config, template_id)
        except ValueError as exc:
            blockers.append(str(exc))
            facility_config = None
        fax_template = facility_config.get("fax_template") if isinstance(facility_config, dict) else None
        if isinstance(fax_template, dict):
            allowed_fields = {
                str(field or "").strip()
                for field in _row_fields_from_template(fax_template)
                if str(field or "").strip()
            }
    else:
        blockers.append("facility_unresolved")
    if allowed_fields and target_cells:
        target_fields = {
            field
            for cell in target_cells
            for field in _hakodate_target_cell_field_candidates(cell)
            if field
        }
        unmapped_fields = sorted(field for field in target_fields if field not in allowed_fields)
        if unmapped_fields:
            blockers.append("hakodate_target_field_unmapped")

    assignment_result = (
        hakodate_ocr_evidence_service.assign_evidence_to_target_cells(
            evidence_records=evidence_records,
            target_cells=target_cells,
            accepted_values=accepted_values(payload or {}),
        )
        if target_cells and evidence_records and not blockers
        else {
            "assignments": [],
            "unassigned_evidence": [],
            "blockers": [],
            "summary": {
                "target_cell_count": len(target_cells),
                "evidence_count": len(evidence_records),
                "assigned_target_count": 0,
                "conflict_target_count": 0,
                "unassigned_evidence_count": 0,
                "blocker_count": 0,
            },
        }
    )
    sheet_output = hakodate_ocr_evidence_service.sheet_output_from_assigned_results(
        assignments=list(assignment_result.get("assignments") or []),
        blockers=list(blockers) + list(assignment_result.get("blockers") or []),
        unassigned_evidence=list(assignment_result.get("unassigned_evidence") or []),
    )
    output_blockers = list(sheet_output.get("blockers") or [])
    assigned_count = int((assignment_result.get("summary") or {}).get("assigned_target_count") or 0)
    resolved = assigned_count > 0 or hakodate_ocr_evidence_service.has_resolved_blank_targets(assignment_result)
    status = "auto_assignable" if resolved and not output_blockers else "blocked"
    if assigned_count > 0 and output_blockers:
        status = "review_required"
    return {
        "version": "2",
        "strategy": "hakodate",
        "assignment_mode": "ocr_evidence",
        "status": status,
        "blockers": output_blockers,
        "warnings": ["hakodate_ocr_evidence_assignment"],
        "order_id": order_id,
        "facility_id": facility_id,
        "template_id": template_id,
        "target_cells": target_cells,
        "evidence_records": evidence_records,
        "assignments": list(assignment_result.get("assignments") or []),
        "unassigned_evidence": list(assignment_result.get("unassigned_evidence") or []),
        "fax_headers": ((payload or {}).get("hakodate_overlay") or {}).get("fax_headers", {}),
        "sheet_output": sheet_output,
        "metrics": {
            **dict(assignment_result.get("summary") or {}),
            "target_cell_count": len(target_cells),
            "evidence_count": len(evidence_records),
            "sheet_cell_count": int((sheet_output.get("summary") or {}).get("cell_count") or 0),
            "sheet_blocker_count": len(output_blockers),
        },
    }


def _hakodate_sheet_identity(date_value: object, daypart: object, menu_name: object) -> tuple[str, str, str]:
    parsed_date = _normalize_entry_date(date_value)
    date_key = f"{parsed_date.month:02d}/{parsed_date.day:02d}" if parsed_date else ""
    return date_key, _normalize_daypart_key(daypart), _normalize_menu_text(str(menu_name or ""))


def _hakodate_target_cell_field_candidates(cell: dict[str, Any]) -> list[str]:
    metadata = cell.get("metadata") if isinstance(cell.get("metadata"), dict) else {}
    truth = metadata.get("truth") if isinstance(metadata.get("truth"), dict) else {}
    logical_targets = cell.get("logical_targets") if isinstance(cell.get("logical_targets"), list) else []
    candidates: list[str] = []
    for candidate in (
        cell.get("semantic_field"),
        cell.get("field"),
    ):
        field = _normalize_hakodate_sheet_field(candidate)
        if field:
            candidates.append(field)
    for target in logical_targets:
        if not isinstance(target, dict):
            continue
        for candidate in (
            target.get("semantic_field"),
            target.get("field"),
        ):
            field = _normalize_hakodate_sheet_field(candidate)
            if field:
                candidates.append(field)
    truth_field = _normalize_hakodate_sheet_field(truth.get("field"))
    if truth_field:
        candidates.append(truth_field)
    deduped: list[str] = []
    for field in candidates:
        if field and field not in deduped:
            deduped.append(field)
    return deduped


def _hakodate_projection_field_for_cell(
    cell: dict[str, Any],
    *,
    field_index: dict[str, int],
) -> str:
    for field in _hakodate_target_cell_field_candidates(cell):
        if field in field_index:
            return field
        if _is_hakodate_spacer_sheet_field(field):
            for placeholder_field in ("qty.unknown_x", "qty.placeholder_x"):
                if placeholder_field in field_index:
                    return placeholder_field
    return ""


def _hakodate_projection_row_for_cell(
    cell: dict[str, Any],
    *,
    row_count: int | None = None,
) -> int | None:
    sheet_cell = str(cell.get("sheet_cell") or cell.get("target_cell_id") or "").strip()
    match = re.fullmatch(r"[A-Z]+([0-9]+)", sheet_cell)
    if match:
        row_index = int(match.group(1)) - 11
        if row_index < 0:
            return None
        if row_count is None or row_index < row_count:
            return row_index
        return None
    metadata = cell.get("metadata") if isinstance(cell.get("metadata"), dict) else {}
    truth = metadata.get("truth") if isinstance(metadata.get("truth"), dict) else {}
    try:
        truth_row_index = int(truth.get("row_index"))
    except Exception:
        truth_row_index = -1
    if truth_row_index >= 0:
        if row_count is None or truth_row_index < row_count:
            return truth_row_index
        return None
    return None


def _hakodate_base_row_identity_index(
    *,
    fields: list[str],
    rows: list[list[Any]],
) -> tuple[dict[tuple[str, str, str], int], dict[tuple[str, str], int | None]]:
    field_index = {str(field or "").strip(): idx for idx, field in enumerate(fields) if str(field or "").strip()}
    date_idx = field_index.get("date_mmdd", field_index.get("date"))
    daypart_idx = field_index.get("daypart")
    menu_idx = field_index.get("menu_name", field_index.get("menu"))
    if date_idx is None or daypart_idx is None or menu_idx is None:
        return {}, {}
    result: dict[tuple[str, str, str], int] = {}
    partial: dict[tuple[str, str], int | None] = {}
    for row_index, row in enumerate(rows):
        identity = _hakodate_sheet_identity(
            row[date_idx] if date_idx < len(row) else "",
            row[daypart_idx] if daypart_idx < len(row) else "",
            row[menu_idx] if menu_idx < len(row) else "",
        )
        if all(identity) and identity not in result:
            result[identity] = row_index
            partial_key = (identity[0], identity[2])
            if partial_key in partial:
                partial[partial_key] = None
            else:
                partial[partial_key] = row_index
    return result, partial


def _hakodate_projection_row_from_logical_identity(
    cell: dict[str, Any],
    *,
    row_identity_index: dict[tuple[str, str, str], int],
    partial_row_identity_index: dict[tuple[str, str], int | None],
) -> tuple[int | None, bool]:
    candidates: list[dict[str, Any]] = [cell]
    metadata = cell.get("metadata") if isinstance(cell.get("metadata"), dict) else {}
    logical_targets = metadata.get("logical_targets") if isinstance(metadata.get("logical_targets"), list) else []
    candidates.extend(item for item in logical_targets if isinstance(item, dict))
    saw_partial_identity = False
    for candidate in candidates:
        identity = _hakodate_sheet_identity(
            candidate.get("date"),
            candidate.get("daypart"),
            candidate.get("menu_name"),
        )
        if not any(identity):
            continue
        if identity[0] and identity[2] and not identity[1]:
            partial_match = partial_row_identity_index.get((identity[0], identity[2]))
            if partial_match is not None:
                return partial_match, True
            saw_partial_identity = True
            continue
        if not all(identity):
            saw_partial_identity = True
            continue
        return row_identity_index.get(identity), True
    return None, saw_partial_identity


def _hakodate_target_field_label(cell: dict[str, Any], field: str) -> str:
    metadata = cell.get("metadata") if isinstance(cell.get("metadata"), dict) else {}
    for source in (cell, metadata):
        label = str(source.get("field_label") or "").strip()
        if label:
            return label
    logical_targets = cell.get("logical_targets") if isinstance(cell.get("logical_targets"), list) else []
    for target in logical_targets:
        if not isinstance(target, dict):
            continue
        label = str(target.get("field_label") or "").strip()
        if label:
            return label
    return _field_label(field)


def _hakodate_physical_post_menu_fields(target_cells: list[Any]) -> list[tuple[str, str]]:
    by_col: dict[int, tuple[str, str]] = {}
    for cell in target_cells:
        if not isinstance(cell, dict):
            continue
        try:
            worksheet_col = int(cell.get("worksheet_col") or 0)
        except Exception:
            worksheet_col = 0
        if worksheet_col <= 0 or worksheet_col in by_col:
            continue
        field = ""
        for candidate in _hakodate_target_cell_field_candidates(cell):
            if candidate:
                field = candidate
                break
        if not field:
            continue
        by_col[worksheet_col] = (field, _hakodate_target_field_label(cell, field))
    fields: list[tuple[str, str]] = []
    seen: set[str] = set()
    for _worksheet_col, (field, label) in sorted(by_col.items()):
        if field in seen:
            continue
        seen.add(field)
        fields.append((field, label))
    return fields


def _align_hakodate_sheet_payload_to_target_cells(
    sheet: dict[str, Any],
    target_cells: list[Any],
) -> dict[str, Any]:
    physical_fields = _hakodate_physical_post_menu_fields(target_cells)
    if not physical_fields or not any(_is_hakodate_spacer_sheet_field(field) for field, _label in physical_fields):
        return sheet
    fields = [str(field or "").strip() for field in (sheet.get("fields") or [])]
    if not fields:
        return sheet
    menu_index = fields.index("menu") if "menu" in fields else (fields.index("menu_name") if "menu_name" in fields else -1)
    if menu_index < 0:
        return sheet
    header = [str(value or "") for value in (sheet.get("header") or [])]
    old_header_by_field = {
        field: header[idx] if idx < len(header) and str(header[idx] or "").strip() else _field_label(field)
        for idx, field in enumerate(fields)
    }
    labels_by_field = {field: label for field, label in physical_fields if field}
    prefix = fields[: menu_index + 1]
    existing_after_menu = fields[menu_index + 1 :]
    next_after_menu: list[str] = []
    for field, _label in physical_fields:
        if field and field not in prefix and field not in next_after_menu:
            next_after_menu.append(field)
    for field in existing_after_menu:
        if field and field not in next_after_menu:
            next_after_menu.append(field)
    next_fields = prefix + next_after_menu
    if next_fields == fields:
        return sheet

    old_index = {field: idx for idx, field in enumerate(fields)}
    next_rows: list[list[str]] = []
    for row in (sheet.get("rows") or []):
        if not isinstance(row, list):
            continue
        next_row: list[str] = []
        for field in next_fields:
            source_index = old_index.get(field)
            next_row.append(str(row[source_index] if source_index is not None and source_index < len(row) else ""))
        next_rows.append(next_row)

    aligned = dict(sheet)
    aligned["fields"] = next_fields
    aligned["header"] = [
        labels_by_field.get(field)
        or old_header_by_field.get(field)
        or _field_label(field)
        for field in next_fields
    ]
    aligned["rows"] = next_rows
    warnings = list(aligned.get("warnings") or [])
    if "hakodate_spacer_columns_preserved" not in warnings:
        warnings.append("hakodate_spacer_columns_preserved")
    aligned["warnings"] = warnings
    return aligned


def _apply_hakodate_sheet_output_to_sheet_payload(
    *,
    base_sheet: dict[str, Any],
    assignment: dict[str, Any],
    facility_config: dict[str, Any] | None = None,
    week_sheet_name: str | None = None,
    project_editable_quantities: bool = True,
) -> dict[str, Any]:
    projected = deepcopy(base_sheet)
    if assignment.get("fax_headers"):
        projected["header"] = [assignment["fax_headers"].get(field, label)
                               for field, label in zip(projected["fields"], projected["header"], strict=True)]
    fields = [str(field or "").strip() for field in (projected.get("fields") or [])]
    rows = [list(row) for row in (projected.get("rows") or []) if isinstance(row, list)]
    column_count = max(len(fields), max((len(row) for row in rows), default=0), 1)
    cell_confidence_rows = [
        ["" for _ in range(column_count)]
        for _ in range(len(rows))
    ]
    cell_score_rows = [
        ["" for _ in range(column_count)]
        for _ in range(len(rows))
    ]
    cell_provenance_rows = [
        ["" for _ in range(column_count)]
        for _ in range(len(rows))
    ]
    field_index = {field: idx for idx, field in enumerate(fields) if field}
    row_identity_index, partial_row_identity_index = _hakodate_base_row_identity_index(fields=fields, rows=rows)
    sheet_output = assignment.get("sheet_output") if isinstance(assignment.get("sheet_output"), dict) else {}
    cells = sheet_output.get("cells") if isinstance(sheet_output, dict) else {}
    target_cells = assignment.get("target_cells") if isinstance(assignment.get("target_cells"), list) else []
    target_by_sheet_cell = {
        str(target.get("sheet_cell") or target.get("target_cell_id") or "").strip(): target
        for target in target_cells
        if isinstance(target, dict) and str(target.get("sheet_cell") or target.get("target_cell_id") or "").strip()
    }
    cleared: list[dict[str, Any]] = []
    if target_cells:
        cleared_slots: set[tuple[int, int]] = set()
        for target in target_cells:
            if not isinstance(target, dict):
                continue
            logical_targets = target.get("logical_targets") if isinstance(target.get("logical_targets"), list) else []
            identity_sources = [target, *[item for item in logical_targets if isinstance(item, dict)]]
            for identity_source in identity_sources:
                source_for_field = dict(identity_source)
                source_for_field.setdefault("semantic_field", target.get("semantic_field") or target.get("field"))
                source_for_field.setdefault("worksheet_col", target.get("worksheet_col"))
                field = _hakodate_projection_field_for_cell(
                    source_for_field,
                    field_index=field_index,
                )
                col_index = field_index.get(field)
                if col_index is None:
                    continue
                source_for_row = dict(identity_source)
                source_for_row.setdefault("sheet_cell", target.get("sheet_cell") or target.get("target_cell_id"))
                source_for_row.setdefault("worksheet_row", target.get("worksheet_row"))
                row_index = _hakodate_projection_row_for_cell(
                    source_for_row,
                    row_count=len(rows),
                )
                if row_index is None or (row_index, col_index) in cleared_slots:
                    continue
                cleared_slots.add((row_index, col_index))
                while len(rows[row_index]) < len(fields):
                    rows[row_index].append("")
                previous = rows[row_index][col_index]
                rows[row_index][col_index] = ""
                if str(previous or "").strip():
                    cleared.append(
                        {
                            "row_index": row_index,
                            "field": field,
                            "previous": previous,
                            "reason": "hakodate_target_cell_reset",
                        }
                )
    applied: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    deferred: list[dict[str, Any]] = []
    ignored: list[dict[str, Any]] = []
    ocr_numeric_cell_items: list[dict[str, Any]] = []
    ocr_numeric_cell_summary = _empty_ocr_numeric_cell_summary()
    for sheet_cell, cell in sorted((cells or {}).items()):
        if not isinstance(cell, dict):
            continue
        cell = dict(cell)
        cell.setdefault("sheet_cell", sheet_cell)
        source_target = target_by_sheet_cell.get(str(sheet_cell or "").strip())
        if isinstance(source_target, dict):
            merged_cell = dict(cell)
            merged_cell.setdefault("sheet_cell", sheet_cell)
            for key in ("date", "daypart", "menu_name", "semantic_field", "field", "worksheet_row", "worksheet_col"):
                if not str(merged_cell.get(key) or "").strip() and source_target.get(key) is not None:
                    merged_cell[key] = source_target.get(key)
            if isinstance(source_target.get("metadata"), dict) and not isinstance(merged_cell.get("metadata"), dict):
                    merged_cell["metadata"] = dict(source_target.get("metadata") or {})
            cell = merged_cell
        raw_value = cell.get("value_normalized")
        if raw_value is None:
            raw_value = cell.get("value_text")
        value = str(raw_value if raw_value is not None else "")
        if cell.get("assignment_state") not in {"assigned", "blank", "blank_evidence"}:
            skipped.append({**cell, "skip_reason": "assignment_state_unresolved", "value": value})
            continue
        try:
            value = hakodate_ocr_evidence_service.validate_assigned_ocr_value(cell)
            role = hakodate_ocr_evidence_service.authored_cell_role(cell)
        except ValueError as exc:
            skipped.append({**cell, "skip_reason": str(exc), "value": value})
            continue
        logical_row_index, has_logical_identity = _hakodate_projection_row_from_logical_identity(
            cell,
            row_identity_index=row_identity_index,
            partial_row_identity_index=partial_row_identity_index,
        )
        if not has_logical_identity:
            skipped.append({**cell, "skip_reason": "logical_row_identity_missing", "value": value})
            continue
        if logical_row_index is None:
            skipped.append({**cell, "skip_reason": "logical_row_identity_not_found", "value": value})
            continue
        field = _hakodate_projection_field_for_cell(
            cell,
            field_index=field_index,
        )
        col_index = field_index.get(field)
        if col_index is None:
            skipped.append({**cell, "skip_reason": "field_not_found", "value": value})
            continue
        row_index = logical_row_index
        while len(rows[row_index]) < len(fields):
            rows[row_index].append("")
        while len(cell_confidence_rows) <= row_index:
            cell_confidence_rows.append(["" for _ in range(column_count)])
            cell_score_rows.append(["" for _ in range(column_count)])
            cell_provenance_rows.append(["" for _ in range(column_count)])
        while len(cell_confidence_rows[row_index]) < column_count:
            cell_confidence_rows[row_index].append("")
            cell_score_rows[row_index].append("")
            cell_provenance_rows[row_index].append("")
        previous = rows[row_index][col_index]
        confidence = cell.get("assignment_confidence")
        operator_reviewed = bool(cell.get("operator_values"))
        # A known cell's contents remain editable; confidence is not a
        # placement failure for quantities or operator notes.
        classification = ("accepted" if role in {"quantity", "note"} or operator_reviewed
                          else _hakodate_ocr_classification_for_confidence(confidence))
        confidence_tier = "operator" if operator_reviewed else _hakodate_ocr_confidence_tier(confidence)
        placement_basis = "operator_review" if operator_reviewed else _hakodate_ocr_placement_basis_for_confidence(confidence)
        if value and role == "quantity":
            if operator_reviewed:
                ocr_numeric_cell_summary["operator_reviewed_numeric_count"] = ocr_numeric_cell_summary.get("operator_reviewed_numeric_count", 0) + 1
            if not operator_reviewed or any(re.fullmatch(r"[0-9]+", hakodate_ocr_evidence_service.normalize_ocr_value(raw))
                                           for raw in cell.get("raw_texts", [])):
                ocr_numeric_cell_summary["raw_ocr_numeric_count"] += 1
            summary_key = (
                "accepted_count"
                if classification == "accepted"
                else "deterministic_candidate_count"
                if classification == "deterministic_candidate"
                else "weak_candidate_count"
                if classification == "weak_candidate"
                else "unresolved_count"
            )
            if not operator_reviewed:
                ocr_numeric_cell_summary[summary_key] += 1
            ocr_numeric_cell_items.append(
                _build_ocr_numeric_cell_item(
                    classification=classification,
                    value=value,
                    confidence_tier=confidence_tier or "low",
                    placement_basis=placement_basis,
                    read_basis="operator_recognition_review" if operator_reviewed else "hakodate_cell_ocr_confidence_threshold",
                    source_row_index=row_index,
                    source_col_index=col_index,
                    target_row_index=row_index if classification != "unresolved" else None,
                    target_col_index=col_index if classification != "unresolved" else None,
                    date_key=str(cell.get("date") or ""),
                    daypart_key=str(cell.get("daypart") or ""),
                    menu_key=str(cell.get("menu_name") or ""),
                    reason=None if classification != "unresolved" else "below_suggestion_threshold",
                )
            )
        if classification == "accepted":
            rows[row_index][col_index] = value
            if col_index < len(cell_confidence_rows[row_index]):
                cell_confidence_rows[row_index][col_index] = confidence_tier
                cell_score_rows[row_index][col_index] = None if operator_reviewed else confidence
                cell_provenance_rows[row_index][col_index] = ("operator_recognition_review" if operator_reviewed
                    else "hakodate_ocr_raw_note" if role == "note" else "hakodate_ocr_strict_threshold")
            applied.append(
                {
                    "sheet_cell": sheet_cell,
                    "row_index": row_index,
                    "field": field,
                    "previous": previous,
                    "value": value,
                    "confidence_tier": confidence_tier,
                    "classification": classification,
                    # The evidence run owns crop geometry, candidates and pixel
                    # statistics. Keep the cell linkage and decision in the sheet.
                    "assignment_cell": {k: v for k, v in cell.items() if k != "metadata"},
                }
            )
            continue
        deferred.append(
            {
                **cell,
                "defer_reason": "hakodate_ocr_confidence_below_strict_threshold",
                "row_index": row_index,
                "field": field,
                "value": value,
                "confidence_tier": confidence_tier,
                "classification": classification,
            }
        )
    if facility_config is None:
        raise ValueError("hakodate_projection_config_required")
    # Explicit logical targets have already been expanded by the evidence service.
    projected["rows"] = rows
    projected["fields"] = fields
    projected["cell_confidence_rows"] = cell_confidence_rows
    projected["cell_score_rows"] = cell_score_rows
    projected["cell_provenance_rows"] = cell_provenance_rows
    projected["ocr_numeric_cell_items"] = ocr_numeric_cell_items
    projected["ocr_numeric_cell_summary"] = ocr_numeric_cell_summary
    projected["source"] = "hakodate_ocr_evidence_sheet"
    projected["quantity_assignment_strategy"] = "hakodate"
    projected["hakodate_projection_version"] = HAKODATE_EVIDENCE_PROJECTION_VERSION
    projected["hakodate_assignment_status"] = assignment.get("status")
    projected["hakodate_assignment_mode"] = assignment.get("assignment_mode")
    projected["hakodate_evidence_projection"] = {
        "version": HAKODATE_EVIDENCE_PROJECTION_VERSION,
        "applied": applied,
        "skipped": skipped,
        "deferred": deferred,
        "ignored": ignored,
        "cleared": cleared,
        "metrics": {
            "assignment_count": len(cells or {}),
            "applied_count": len(applied),
            "skipped_count": len(skipped),
            "deferred_count": len(deferred),
            "ignored_count": len(ignored),
            "cleared_legacy_cell_count": len(cleared),
            "expanded_cell_same_daypart_filled_count": 0,
        },
    }
    blockers = list(assignment.get("blockers") or [])
    if skipped or any(item["value"] != "" for item in deferred):
        blockers.append("hakodate_sheet_projection_incomplete")
    projected["blockers"] = sorted(set(str(item) for item in blockers if str(item).strip()))
    projected["warnings"] = sorted(
        set(
            [
                *(str(item) for item in (projected.get("warnings") or []) if str(item).strip()),
                *(str(item) for item in (assignment.get("warnings") or []) if str(item).strip()),
            ]
        )
    )
    projected["review_state"] = "blocked" if projected["blockers"] else str(assignment.get("status") or "review_required")
    from src.services.sheet_quantity_value_service import editable_sheet
    return editable_sheet(projected) if project_editable_quantities else projected


def _build_hakodate_weekly_menu_base_sheet(order_id: str, *, synchronous_write_input: dict[str, Any] | None = None, processing_read_input: dict[str, Any] | None = None) -> tuple[dict[str, Any] | None, str | None]:
    original_input = synchronous_write_input if synchronous_write_input is not None else processing_read_input
    if not isinstance(original_input, dict):
        return None, "hakodate_captured_config_required"
    if synchronous_write_input is not None:
        input_versions = original_input.get("input_versions")
        original_order = input_versions.get("order") if isinstance(input_versions, dict) else None
    else:
        original_order = original_input.get("order")
    if not isinstance(original_order, dict):
        return None, "hakodate_captured_config_required"
    if original_order.get("id") != order_id:
        return None, "hakodate_original_expectation_required"
    facility_id, week_id, received_at = original_order.get("facility_code"), original_order.get("week_code"), original_order.get("received_at")
    if not facility_id:
        return None, "facility_missing"
    if not week_id:
        return None, "week_unresolved"
    if isinstance(received_at, str):
        try:
            received_at = datetime.fromisoformat(received_at)
        except ValueError:
            return None, "processing_start_received_at_invalid"
    if not isinstance(received_at, datetime):
        return None, "processing_start_received_at_required"
    facility_config = deepcopy(((original_input or {}).get("configured_input") or {}).get("facility"))
    if not isinstance(facility_config, dict) or facility_config.get("facility_id") != facility_id:
        return None, "hakodate_captured_config_required"
    template = facility_config.get("fax_template")
    if not isinstance(template, dict):
        return None, "template_unresolved"
    effective_template_id = template.get("template_id")
    try:
        config_service._validate_authored_facility_config(facility_config, effective_template_id)
    except ValueError as exc:
        return None, str(exc)
    fields, field_index = _build_sheet_fields_and_indexes(template)
    field_error = _validate_sheet_template_fields(fields, template=template)
    if field_error:
        return None, field_error
    header = _sheet_header_from_template(fields, template)
    if not isinstance(original_input, dict) or not isinstance(original_input.get("physical_menu_entries"), list):
        return None, "physical_menu_start_input_missing"
    entries = deepcopy(original_input["physical_menu_entries"])
    if not entries:
        return None, "menu_entries_missing"
    row_items, source = _build_rows_from_menu_entries(
        entries=entries,
        fields=fields,
        field_index=field_index,
        header=header,
        line_dates=set(),
        source="weekly_menu",
        payload_dates=set(),
        payload_row_count=0,
        scope_anchor_date=received_at.date(),
    )
    rows = [
        list(item.get("values") or [])
        for item in row_items
        if isinstance(item, dict) and isinstance(item.get("values"), list)
    ]
    if not rows:
        return None, "menu_entries_missing"
    original_physical_ids = hakodate_physical_menu_row_service.physical_row_ids_from_entries(entries)
    physical_row_ids = [item["physical_menu_row_id"] for item in row_items]
    if len(physical_row_ids) != len(original_physical_ids) or set(physical_row_ids) != set(original_physical_ids):
        return None, "physical_menu_rows_unresolved"
    physical_row_count = len(physical_row_ids)
    if physical_row_count <= 0:
        return None, "physical_menu_rows_unresolved"
    return {
        "order_id": order_id,
        "facility_id": facility_id,
        "week_id": week_id,
        "template_id": effective_template_id or str(template.get("template_id") or "").strip() or None,
        "fields": fields,
        "header": header,
        "rows": rows,
        "row_ids": [item["row_id"] for item in row_items],
        "physical_menu_row_ids": physical_row_ids,
        "physical_menu_row_count": physical_row_count,
        "source": f"hakodate_{source}_template",
        "warnings": [],
        "blockers": [],
        "review_state": "review_required",
    }, None


def approve_order_hakodate_template_candidate(
    order_id: str,
) -> tuple[dict[str, Any] | None, str | None]:
    _ = order_id
    return None, "legacy_hakodate_template_candidate_approval_removed"


def clone_order_for_hakodate_audit(
    order_id: str,
) -> tuple[dict[str, Any] | None, str | None]:
    source_id = str(order_id or "").strip()
    if not source_id:
        return None, "order_not_found"
    created_order: dict[str, Any] | None = None
    clone_id = _make_order_id()
    with session_scope() as session:
        source = session.get(Order, source_id)
        if not source:
            return None, "order_not_found"
        while session.get(Order, clone_id):
            clone_id = _make_order_id()
        now = datetime.utcnow()
        clone = Order(
            id=clone_id,
            facility_code=source.facility_code,
            week_code=source.week_code,
            status="要確認",
            current_document_id=source.current_document_id,
            superseded_document_ids=[],
            document_uri=source.document_uri,
            message_id=f"HKD-AUDIT:{source.id}:{now.strftime('%Y%m%d%H%M%S')}:{uuid4().hex[:6]}",
            received_at=source.received_at or now,
            lines_updated_at=source.lines_updated_at,
            archived_at=None,
            archived_by=None,
        )
        session.add(clone)
        for line in source.lines or []:
            session.add(
                OrderLine(
                    id=_make_line_id(),
                    order_id=clone_id,
                    line_id=line.line_id,
                    date=line.date,
                    daypart=line.daypart,
                    menu_name=line.menu_name,
                    diet_type=line.diet_type,
                    area_id=line.area_id,
                    bag_type=line.bag_type,
                    quantity_original=line.quantity_original,
                    quantity_corrected=line.quantity_corrected,
                    change_note=line.change_note,
                )
            )
        snapshot = session.execute(
            select(OrderMenuSnapshot).where(OrderMenuSnapshot.order_id == source_id)
        ).scalar_one_or_none()
        if snapshot:
            session.add(
                OrderMenuSnapshot(
                    id=f"OMS{uuid4().hex[:10]}",
                    order_id=clone_id,
                    snapshot_json=deepcopy(snapshot.snapshot_json),
                    created_at=now,
                )
            )
        cache = session.get(OrderOcrCache, source_id)
        if cache and isinstance(cache.payload, dict):
            payload = deepcopy(cache.payload)
            audit_meta = dict(payload.get("hakodate_audit") or {})
            audit_meta.update(
                {
                    "source_order_id": source_id,
                    "cloned_order_id": clone_id,
                    "cloned_at": now.isoformat(),
                    "purpose": "hakodate_non_destructive_comparison",
                }
            )
            payload["hakodate_audit"] = audit_meta
            session.add(
                OrderOcrCache(
                    order_id=clone_id,
                    payload=payload,
                    updated_at=now,
                )
            )
        session.flush()
        session.refresh(clone)
        created_order = serialize_order(clone, allow_unresolved_menu_amount=True)
    _invalidate_orders_cache()
    try:
        workflow = workflow_state_service.refresh_workflow_state(clone_id)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Workflow state refresh failed after Hakodate audit clone", order_id=clone_id, error=str(exc))
        workflow = None
    return {
        "source_order_id": source_id,
        "cloned_order_id": clone_id,
        "order": created_order,
        "workflow_state": workflow,
        "copied": {
            "order": True,
            "lines": True,
            "ocr_cache": True,
            "drafts": False,
            "evidence_runs": False,
            "current_state": False,
        },
    }, None


def _summarize_sheet_quantity_payload(payload: dict[str, Any] | None) -> dict[str, Any]:
    if not isinstance(payload, dict):
        return {
            "available": False,
            "fields_count": 0,
            "rows_count": 0,
            "quantity_column_count": 0,
            "quantity_cell_count": 0,
        }
    fields = [str(field or "") for field in (payload.get("fields") or [])]
    rows = payload.get("rows") if isinstance(payload.get("rows"), list) else []
    quantity_indexes = [
        idx
        for idx, field in enumerate(fields)
        if field.startswith("qty.") or field.startswith("quantity")
    ]
    quantity_cell_count = 0
    for row in rows:
        if not isinstance(row, list):
            continue
        for idx in quantity_indexes:
            if idx < len(row) and str(row[idx] or "").strip():
                quantity_cell_count += 1
    return {
        "available": True,
        "source": payload.get("source"),
        "review_state": payload.get("review_state"),
        "can_apply": payload.get("can_apply"),
        "can_confirm": payload.get("can_confirm"),
        "warnings": list(payload.get("warnings") or []),
        "apply_blockers": list(payload.get("apply_blockers") or []),
        "confirm_blockers": list(payload.get("confirm_blockers") or []),
        "fields_count": len(fields),
        "rows_count": len(rows),
        "quantity_column_count": len(quantity_indexes),
        "quantity_cell_count": quantity_cell_count,
    }


def _summarize_hakodate_assignment_payload(payload: dict[str, Any] | None) -> dict[str, Any]:
    if not isinstance(payload, dict):
        return {"available": False}
    assignments = payload.get("assignments") if isinstance(payload.get("assignments"), list) else []
    review_candidates = payload.get("review_candidates") if isinstance(payload.get("review_candidates"), list) else []
    rejected_candidates = payload.get("rejected_candidates") if isinstance(payload.get("rejected_candidates"), list) else []
    return {
        "available": True,
        "status": payload.get("status"),
        "strategy": payload.get("strategy"),
        "quantity_assignment_strategy": payload.get("quantity_assignment_strategy"),
        "blockers": list(payload.get("blockers") or []),
        "warnings": list(payload.get("warnings") or []),
        "template_signature": (
            payload.get("template_signature")
            if isinstance(payload.get("template_signature"), dict)
            else None
        ),
        "metrics": payload.get("metrics") if isinstance(payload.get("metrics"), dict) else {},
        "assignments_count": len(assignments),
        "review_candidates_count": len(review_candidates),
        "rejected_candidates_count": len(rejected_candidates),
        "assignment_sample": assignments[:20],
        "review_candidate_sample": review_candidates[:20],
    }
