"""Draft materialization and order confirmation."""

from typing import Any
from copy import deepcopy
import json
import hashlib
from loguru import logger
from uuid import uuid4
from datetime import date, datetime
from sqlalchemy import select, delete
from src.db import session_scope
from src.models.order import Order, OrderLine, OrderMenuSnapshot
from src.models.order_sheet_draft import OrderSheetDraft  # noqa: F401
from src.models.order_confirmed_snapshot import OrderConfirmedSnapshot  # noqa: F401
from src.services.notification_service import record_event
from src.services import config_service
from src.services import draft_sheet_service
from src.services.ingest_policy import month_id_from_dates
from src.services.template_field_schema_service import (
    authored_quantity_identity,
    resolve_quantity_field_identities,
    QuantitySchemaError,
)
from src.services.order_serialization_service import serialize_order
from src.services.workflow_attempt_guard_service import snapshots_equal
from .drafts import get_latest_sheet_draft
from .primitives import (
    _apply_system_managed_order_week_code,
    _draft_fields_look_generic,
    _make_line_id,
    _normalize_auto_week_value_for_order,
    _normalize_sheet_week_value,
    _parse_date_value,
    _resolve_structural_row_field_indexes,
)
from .projection import (
    _apply_change_override_priority_to_lines,
    _apply_change_override_priority_to_quantity_summary,
    _build_materialization_lines_from_sheet_rows,
    _build_sheet_quantity_index,
    _materialization_identity_rows,
    _materialization_quantity_cell_issues,
    _normalize_materialization_row_values,
    _parse_materialization_quantity_cell,
)
from .repository import (
    _build_menu_snapshot,
    _build_menu_snapshot_from_lines,
    _ensure_unique_line_ids,
    _invalidate_current_sheet_state_after_order_lines_write,
    _line_digest,
)
from .revisions import _lines_timestamp_conflict_detail
from .runtime import (
    _capture_synchronous_cache_write_input,
    _invalidate_orders_cache,
    _synchronous_cache_write_fence,
    _synchronous_draft_input_matches,
)
from .sheet_cells import (
    _EXCLUDED_AGGREGATION_DIETS as _EXCLUDED_AGGREGATION_DIETS,
    _is_excluded_aggregation_diet,
)
from .workflow import _acknowledge_current_candidate_after_authoritative_action


def get_latest_confirmed_snapshot(order_id: str) -> dict[str, Any] | None:
    normalized_order_id = str(order_id or "").strip()
    if not normalized_order_id:
        return None
    with session_scope() as session:
        snapshot = (
            session.query(OrderConfirmedSnapshot)
            .filter(OrderConfirmedSnapshot.order_id == normalized_order_id)
            .order_by(OrderConfirmedSnapshot.confirmed_at.desc(), OrderConfirmedSnapshot.id.desc())
            .first()
        )
        if not snapshot:
            return None
        return {
            "id": snapshot.id,
            "order_id": snapshot.order_id,
            "draft_id": snapshot.draft_id,
            "snapshot_digest": snapshot.snapshot_digest,
            "snapshot_json": snapshot.snapshot_json if isinstance(snapshot.snapshot_json, dict) else {},
            "confirmed_by": snapshot.confirmed_by,
            "confirmed_at": snapshot.confirmed_at.isoformat() if isinstance(snapshot.confirmed_at, datetime) else None,
            "created_at": snapshot.created_at.isoformat() if isinstance(snapshot.created_at, datetime) else None,
        }


def _register_training_sample_after_confirm(order_id: str) -> None:
    try:
        from src.services import ocr_training_dataset_service

        _, error = ocr_training_dataset_service.register_order_sample(
            order_id,
            source="confirm",
            note="registered on order confirm",
        )
        if error:
            logger.warning(
                "OCR training sample registration skipped",
                order_id=order_id,
                error=error,
            )
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "OCR training sample registration failed",
            order_id=order_id,
            error=str(exc),
        )


def _serialize_snapshot_lines(lines: list[dict[str, Any]]) -> list[dict[str, Any]]:
    serialized: list[dict[str, Any]] = []
    for line in lines or []:
        if not isinstance(line, dict):
            continue
        line_date = line.get("date")
        serialized.append(
            {
                "id": str(line.get("id") or "").strip() or None,
                "line_id": str(line.get("line_id") or "").strip() or None,
                "date": line_date.isoformat() if isinstance(line_date, date) else None,
                "daypart": line.get("daypart"),
                "menu_name": line.get("menu_name"),
                "diet_type": line.get("diet_type"),
                "area_id": line.get("area_id"),
                "bag_type": line.get("bag_type"),
                "quantity_original": line.get("quantity_original"),
                "quantity_corrected": line.get("quantity_corrected"),
                "change_note": line.get("change_note"),
                "source_row_index": line.get("source_row_index"),
                "source_col_index": line.get("source_col_index"),
                "source_field": line.get("source_field"),
                "value_source": line.get("value_source"),
                "was_user_edited": line.get("was_user_edited"),
                "ocr_confidence": line.get("ocr_confidence"),
                "ocr_confidence_tier": line.get("ocr_confidence_tier"),
                "cell_image_ref": line.get("cell_image_ref"),
            }
        )
    return serialized


class ConfirmMaterializationError(Exception):
    def __init__(self, code: str, message: str | None = None):
        super().__init__(message or code)
        self.code = str(code or "").strip() or "confirm_materialization_failed"
        self.message = str(message or "").strip() or self.code


def _is_aggregating_materialization_line(line: dict[str, Any] | None) -> bool:
    if not isinstance(line, dict):
        return False
    return not _is_excluded_aggregation_diet(line.get("diet_type"))


def _filter_aggregating_materialization_lines(lines: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    return [line for line in (lines or []) if _is_aggregating_materialization_line(line)]


def _build_materialization_candidate_from_draft_record(
    order_id: str,
    *,
    draft_record: dict[str, Any] | None,
    facility_id: str | None,
    existing_week_code: str | None,
    received_at: datetime | None,
    configured_input: dict[str, Any],
    synchronous_write_input: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    if not isinstance(draft_record, dict):
        return {
            "source": "draft_sheet",
            "draft_id": None,
            "error": "draft_missing",
            "line_count": 0,
            "lines": [],
        }
    draft_sheet = draft_record.get("draft_sheet_json")
    if not isinstance(draft_sheet, dict):
        return None
    from src.services.sheet_quantity_value_service import pending_cells
    pending = pending_cells(draft_sheet)
    if pending:
        return {"source":"draft_sheet", "draft_id":draft_record.get("id"),
            "error":"sheet_quantity_review_required", "line_count":0, "lines":[],
            "cell_issues": [{
                "row_index": item["row_index"], "column_index": item["col_index"],
                "field": item["field"], "raw": item["raw_text"], "value": item["raw_text"],
                "issue_code": "review_required", "severity": "warning", "source": "draft_sheet",
            } for item in pending]}
    rows_payload = draft_sheet.get("rows")
    if not isinstance(rows_payload, list) or not rows_payload:
        return {
            "source": "draft_sheet",
            "draft_id": draft_record.get("id"),
            "error": "draft_rows_empty",
            "line_count": 0,
            "lines": [],
        }
    if not isinstance(configured_input, dict) or not isinstance(configured_input.get("facility"), dict) or not isinstance(configured_input.get("policy"), dict):
        return {"source": "draft_sheet", "error": "materialization_start_input_missing", "lines": [], "line_count": 0}
    if isinstance(synchronous_write_input, dict) and synchronous_write_input.get("physical_menu_entries") == []:
        return {"source": "draft_sheet", "draft_id": draft_record.get("id"),
                "error": "menu_entries_missing", "lines": [], "line_count": 0}
    facility_config = deepcopy(configured_input["facility"])
    if facility_config.get("facility_id") != facility_id:
        return {"source": "draft_sheet", "error": "materialization_facility_input_mismatch", "lines": [], "line_count": 0}
    template = facility_config.get("fax_template")
    if not facility_config:
        return {
            "source": "draft_sheet",
            "draft_id": draft_record.get("id"),
            "error": "facility_not_found",
            "line_count": 0,
            "lines": [],
        }
    if not isinstance(template, dict):
        return {
            "source": "draft_sheet",
            "draft_id": draft_record.get("id"),
            "error": "template_unresolved",
            "line_count": 0,
            "lines": [],
        }
    # Materialization and its guard must use the original saved quantities.
    effective_rows_payload = rows_payload
    try:
        quantity_issues = _materialization_quantity_cell_issues(
            fields=draft_sheet.get("fields"), rows_payload=rows_payload, template=template,
        )
    except QuantitySchemaError as exc:
        return {
            "source": "draft_sheet", "draft_id": draft_record.get("id"),
            "error": str(exc), "line_count": 0, "lines": [],
        }
    if quantity_issues:
        return {
            "source": "draft_sheet", "draft_id": draft_record.get("id"),
            "error": "sheet_ocr_review_required", "cell_issues": quantity_issues,
            "line_count": 0, "lines": [],
        }
    policy = deepcopy(configured_input["policy"])
    effective_received_at = received_at or datetime.utcnow()
    _, identity_issues = _materialization_identity_rows(
        fields=draft_sheet.get("fields"),
        rows_payload=effective_rows_payload,
        template=template, existing_week_code=existing_week_code,
    )
    if identity_issues:
        return {"source": "draft_sheet", "draft_id": draft_record.get("id"),
                "error": "sheet_identity_review_required", "cell_issues": identity_issues,
                "line_count": 0, "lines": []}
    candidate_lines = _build_materialization_lines_from_sheet_rows(
        fields=draft_sheet.get("fields"),
        rows_payload=effective_rows_payload,
        cell_confidence_rows=draft_sheet.get("cell_confidence_rows"),
        cell_score_rows=draft_sheet.get("cell_score_rows"),
        cell_provenance_rows=draft_sheet.get("cell_provenance_rows"),
        received_at=effective_received_at,
        date_policy=policy,
        template=template, existing_week_code=existing_week_code,
    )
    if not candidate_lines:
        return {
            "source": "draft_sheet",
            "draft_id": draft_record.get("id"),
            "error": "draft_lines_empty",
            "line_count": 0,
            "lines": [],
        }
    candidate_lines = _filter_aggregating_materialization_lines(
        _apply_change_override_priority_to_lines(candidate_lines)
    )
    if not candidate_lines:
        return {
            "source": "draft_sheet",
            "draft_id": draft_record.get("id"),
            "error": "draft_lines_empty",
            "line_count": 0,
            "lines": [],
        }

    week_resolution_lines: list[dict[str, Any]] = []
    for line in candidate_lines:
        if not isinstance(line, dict):
            continue
        normalized = dict(line)
        normalized["date"] = _parse_date_value(normalized.get("date"))
        week_resolution_lines.append(normalized)
    line_dates = [
        line.get("date")
        for line in week_resolution_lines
        if isinstance(line.get("date"), date)
    ]
    derived_week_id = (
        month_id_from_dates(line_dates, effective_received_at, policy, explicit_week=existing_week_code) if line_dates else None
    )
    draft_week_id = str(
        draft_sheet.get("resolved_week_id") or draft_sheet.get("week_id") or ""
    ).strip() or None
    week_id = _normalize_sheet_week_value(existing_week_code)
    if not week_id or (draft_week_id and draft_week_id != week_id):
        return {"source": "draft_sheet", "error": "materialization_week_input_mismatch", "lines": [], "line_count": 0}
    materialization_guard = _build_materialization_quantity_guard_detail(
        fields=draft_sheet.get("fields"),
        rows_payload=effective_rows_payload,
        candidate_lines=candidate_lines,
        template=template,
    )
    if isinstance(materialization_guard, dict):
        logger.error(
            "Draft sheet materialization guard rejected candidate lines",
            order_id=order_id,
            facility_id=facility_id,
            draft_id=draft_record.get("id"),
            mismatch_count=materialization_guard.get("mismatch_count"),
            mismatches=materialization_guard.get("mismatches"),
        )
        return {
            "source": "draft_sheet",
            "draft_id": draft_record.get("id"),
            "draft_state": draft_record.get("draft_state"),
            "line_count": 0,
            "lines": [],
            "derived_week_code": week_id or derived_week_id or existing_week_code,
            "error": "draft_materialization_mismatch",
            "materialization_guard": materialization_guard,
        }

    serialized_lines = _serialize_snapshot_lines(candidate_lines)
    return {
        "synchronous_write_input": synchronous_write_input,
        "configured_input": deepcopy(configured_input),
        "source": "draft_sheet",
        "draft_id": draft_record.get("id"),
        "draft_state": draft_record.get("draft_state"),
        "line_count": len(serialized_lines),
        "lines": serialized_lines,
        "derived_week_code": week_id or derived_week_id or existing_week_code,
        "error": None if serialized_lines else "draft_lines_empty",
    }


def _draft_sheet_supports_direct_materialization(
    *,
    fields: object,
    rows_payload: object,
    template: dict[str, Any] | None = None,
) -> bool:
    if not isinstance(fields, list) or not isinstance(rows_payload, list) or not rows_payload:
        return False
    normalized_fields = [str(field or "").strip() for field in fields if str(field or "").strip()]
    if not normalized_fields or _draft_fields_look_generic(normalized_fields):
        return False
    _, _, menu_idx, _ = _resolve_structural_row_field_indexes(normalized_fields)
    quantity_index = _build_sheet_quantity_index(normalized_fields, template=template, include_excluded=False)
    return menu_idx is not None and bool(quantity_index)


def _build_sheet_source_row_quantity_summary(
    *,
    fields: object,
    rows_payload: object,
    template: dict[str, Any] | None = None,
) -> dict[tuple[int, str, str | None], float]:
    if not isinstance(fields, list) or not isinstance(rows_payload, list):
        return {}
    normalized_fields = [str(field or "").strip() for field in fields if str(field or "").strip()]
    if not normalized_fields or _draft_fields_look_generic(normalized_fields):
        return {}
    quantity_index = _build_sheet_quantity_index(normalized_fields, template=template, include_excluded=False)
    if not quantity_index:
        return {}

    summary: dict[tuple[int, str, str | None], float] = {}
    for row_index, row in enumerate(rows_payload):
        values = _normalize_materialization_row_values(fields=normalized_fields, row=row)
        if not values:
            continue
        for (diet_key, area_key), col_idx in quantity_index.items():
            if col_idx < 0 or col_idx >= len(values):
                continue
            qty = _parse_materialization_quantity_cell(values[col_idx])
            if qty is None:
                continue
            key = (row_index, diet_key, area_key)
            summary[key] = summary.get(key, 0.0) + float(qty)
    return summary


def _build_materialized_source_row_quantity_summary(
    lines: list[dict[str, Any]] | None,
    *, template: dict[str, Any] | None = None,
) -> dict[tuple[int, str, str | None], float]:
    identities = set(resolve_quantity_field_identities(template).values())
    # Existing change-column priority materializes the selected change as regular.
    identities.update(("regular", area) for diet, area in tuple(identities)
                      if diet in {"change_1", "change_2"})
    summary: dict[tuple[int, str, str | None], float] = {}
    for line in lines or []:
        if not isinstance(line, dict):
            continue
        source_row_raw = line.get("source_row_index")
        try:
            source_row_index = int(source_row_raw) if source_row_raw is not None else None
        except Exception:
            source_row_index = None
        if source_row_index is None or source_row_index < 0:
            continue
        diet_key, area_key = authored_quantity_identity(line.get("diet_type"), line.get("area_id"))
        if (diet_key, area_key) not in identities:
            raise ValueError("quantity_template_identity_unknown")
        if _is_excluded_aggregation_diet(diet_key):
            continue
        qty = line.get("quantity_corrected")
        if qty is None:
            qty = line.get("quantity_original")
        try:
            qty_value = float(qty)
        except Exception:
            continue
        key = (source_row_index, diet_key, area_key)
        summary[key] = summary.get(key, 0.0) + qty_value
    return summary


def _build_materialization_quantity_guard_detail(
    *,
    fields: object,
    rows_payload: object,
    candidate_lines: list[dict[str, Any]] | None,
    template: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    quantity_issues = _materialization_quantity_cell_issues(fields=fields, rows_payload=rows_payload, template=template)
    if quantity_issues:
        return {
            "error": "sheet_ocr_review_required", "cell_issues": quantity_issues,
            "mismatch_count": len(quantity_issues), "mismatches": quantity_issues,
        }
    expected = _apply_change_override_priority_to_quantity_summary(
        _build_sheet_source_row_quantity_summary(fields=fields, rows_payload=rows_payload, template=template)
    )
    if not expected:
        return None
    actual = _apply_change_override_priority_to_quantity_summary(
        _build_materialized_source_row_quantity_summary(candidate_lines, template=template)
    )

    mismatches: list[dict[str, Any]] = []
    for row_index, diet_key, area_key in sorted(
        set(expected) | set(actual), key=lambda key: (key[0], key[1], key[2] is not None, key[2] or ""),
    ):
        expected_qty = expected.get((row_index, diet_key, area_key), 0.0)
        actual_qty = actual.get((row_index, diet_key, area_key), 0.0)
        if abs(expected_qty - actual_qty) <= 1e-6:
            continue
        mismatches.append(
            {
                "source_row_index": row_index,
                "diet_type": diet_key,
                "area_id": area_key,
                "expected_quantity": expected_qty,
                "actual_quantity": actual_qty,
            }
        )
    if not mismatches:
        return None
    return {
        "actual_summary_missing": not actual,
        "mismatch_count": len(mismatches),
        "mismatches": mismatches[:40],
    }


def _build_confirm_materialization_candidate_from_draft(
    order_id: str,
    *,
    facility_id: str | None,
    existing_week_code: str | None,
    received_at: datetime | None,
    configured_input: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    captured = _capture_synchronous_cache_write_input(order_id)
    if captured is None:
        return {"error": "synchronous_input_missing", "lines": []}
    if configured_input is not None and not snapshots_equal(configured_input, captured["configured_input"]):
        return {"error": "materialization_configured_input_changed", "lines": []}
    configured_input = captured["configured_input"]
    latest_draft = captured["draft"]
    captured_order = captured["input_versions"]["order"]
    return _build_materialization_candidate_from_draft_record(
        order_id,
        draft_record=latest_draft,
        configured_input=configured_input,
        synchronous_write_input=captured,
        facility_id=captured_order["facility_code"],
        existing_week_code=captured_order["week_code"],
        received_at=captured_order["received_at"],
    )


def build_confirm_materialization_candidate(order_id: str) -> dict[str, Any] | None:
    with session_scope() as session:
        order = session.get(Order, order_id)
        if not order:
            return None
        return _build_confirm_materialization_candidate_from_draft(
            order_id,
            facility_id=order.facility_code,
            existing_week_code=order.week_code,
            received_at=order.received_at or datetime.utcnow(),
        )


def _persist_confirmed_snapshot(
    order_id: str,
    *,
    confirmed_by: str | None = None,
    materialization_candidate: dict[str, Any] | None = None,
    materialized_lines: list[dict[str, Any]] | None = None,
) -> str | None:
    with session_scope() as session:
        order = session.get(Order, order_id)
        if not order:
            return None
        resolved_candidate = materialization_candidate or _build_confirm_materialization_candidate_from_draft(
            order_id,
            facility_id=order.facility_code,
            existing_week_code=order.week_code,
            received_at=order.received_at or datetime.utcnow(),
        )
        snapshot_lines = (
            _serialize_snapshot_lines(materialized_lines)
            if isinstance(materialized_lines, list)
            else _serialize_snapshot_lines(
                [
                    dict(
                        id=line.id,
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
                    for line in (order.lines or [])
                ]
            )
        )
        snapshot_json = {
            "order_id": order.id,
            "facility": order.facility_code,
            "week": order.week_code,
            "status": order.status,
            "lines_updated_at": order.lines_updated_at.isoformat() if isinstance(order.lines_updated_at, datetime) else None,
            "lines": snapshot_lines,
            "materialization_candidate": resolved_candidate,
        }
        snapshot_digest = hashlib.sha256(json.dumps(snapshot_json, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()
        snapshot = OrderConfirmedSnapshot(
            id=f"OCS{uuid4().hex[:12]}",
            order_id=order.id,
            draft_id=(get_latest_sheet_draft(order_id, backfill_from_revision=False) or {}).get("id"),
            snapshot_digest=snapshot_digest,
            snapshot_json=snapshot_json,
            confirmed_by=str(confirmed_by or "").strip() or None,
        )
        session.add(snapshot)
        session.flush()
        return snapshot.id


def _materialize_confirmed_lines_from_candidate(
    session,
    order: Order,
    candidate: dict[str, Any] | None,
) -> bool:
    if not isinstance(candidate, dict):
        raise ConfirmMaterializationError(
            "draft_missing",
            "latest draft is required before confirm",
        )
    candidate_error = str(candidate.get("error") or "").strip()
    if candidate_error:
        raise ConfirmMaterializationError(
            candidate_error,
            f"latest draft cannot be confirmed: {candidate_error}",
        )
    configured = candidate.get("configured_input")
    write_input = candidate.get("synchronous_write_input")
    from src.services.initial_saved_import_service import processing_configuration_matches
    def configuration_matches():
        if isinstance(write_input, dict) and write_input.get("initial_saved_import") is not None:
            return (snapshots_equal(configured, write_input.get("configured_input"))
                    and processing_configuration_matches(session, order.id, write_input))
        return config_service.captured_processing_config_matches(order.facility_code, configured)
    if not configuration_matches():
        raise ConfirmMaterializationError("materialization_configured_input_changed", "captured authored configuration changed before adoption")
    if not isinstance(write_input, dict) or not _synchronous_cache_write_fence(session, order.id, write_input):
        raise ConfirmMaterializationError("synchronous_input_conflict", "captured materialization input changed before adoption")
    serialized_lines = candidate.get("lines")
    if not isinstance(serialized_lines, list) or not serialized_lines:
        raise ConfirmMaterializationError(
            "draft_lines_empty",
            "latest draft does not contain any materializable lines",
        )

    materialized_lines: list[dict[str, Any]] = []
    for line in serialized_lines:
        if not isinstance(line, dict):
            continue
        if _is_excluded_aggregation_diet(line.get("diet_type")):
            continue
        materialized_lines.append(
            {
                "id": str(line.get("id") or "").strip() or None,
                "line_id": str(line.get("line_id") or "").strip() or None,
                "date": _parse_date_value(line.get("date")),
                "daypart": line.get("daypart"),
                "menu_name": line.get("menu_name"),
                "diet_type": line.get("diet_type"),
                "area_id": line.get("area_id"),
                "bag_type": line.get("bag_type"),
                "quantity_original": line.get("quantity_original"),
                "quantity_corrected": line.get("quantity_corrected"),
                "change_note": line.get("change_note"),
            }
        )
    if not materialized_lines:
        raise ConfirmMaterializationError(
            "draft_lines_empty",
            "latest draft does not contain any materializable lines",
        )

    normalized_lines = _ensure_unique_line_ids(materialized_lines, exclude_order_id=order.id)
    if not configuration_matches() or not _synchronous_cache_write_fence(session, order.id, write_input):
        raise ConfirmMaterializationError("synchronous_input_conflict", "captured materialization input changed before adoption")
    session.execute(delete(OrderLine).where(OrderLine.order_id == order.id))
    for line in normalized_lines:
        session.add(
            OrderLine(
                id=line.get("id") or _make_line_id(),
                order_id=order.id,
                line_id=line.get("line_id"),
                date=_parse_date_value(line.get("date")),
                daypart=line.get("daypart"),
                menu_name=line.get("menu_name"),
                diet_type=line.get("diet_type"),
                area_id=line.get("area_id"),
                bag_type=line.get("bag_type"),
                quantity_original=line.get("quantity_original"),
                quantity_corrected=line.get("quantity_corrected"),
                change_note=line.get("change_note"),
            )
        )
    derived_week_code = _normalize_auto_week_value_for_order(order, candidate.get("derived_week_code")) or str(
        candidate.get("derived_week_code") or ""
    ).strip()
    if derived_week_code:
        _apply_system_managed_order_week_code(order, derived_week_code)
    order.lines_updated_at = datetime.utcnow()
    candidate["materialization_input_receipt"] = {
        key: deepcopy(write_input.get(key)) for key in (
            "workflow_revision", "evidence_run_id", "draft_id", "selected_pdf_receipt",
        )
    }
    candidate.pop("synchronous_write_input", None)
    return True


def _serialize_order_lines_for_digest(lines: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        {
            "date": (
                line.get("date").isoformat()
                if isinstance(line.get("date"), date)
                else line.get("date")
            ),
            "daypart": line.get("daypart"),
            "menu_name": line.get("menu_name"),
            "diet_type": line.get("diet_type"),
            "area_id": line.get("area_id"),
            "bag_type": line.get("bag_type"),
            "quantity_original": line.get("quantity_original"),
            "quantity_corrected": line.get("quantity_corrected"),
            "change_note": line.get("change_note"),
        }
        for line in lines
        if isinstance(line, dict)
    ]


def apply_latest_draft(
    order_id: str,
    *,
    draft_record: dict[str, Any] | None = None,
    source: str = "draft_sheet",
    expected_lines_updated_at: str | None = None,
    enforce_lines_guard: bool = False,
    synchronous_write_input: dict[str, Any] | None = None,
) -> tuple[dict[str, Any] | None, str | None]:
    if synchronous_write_input is None:
        synchronous_write_input = _capture_synchronous_cache_write_input(order_id)
    if not isinstance(synchronous_write_input, dict):
        return None, "synchronous_input_missing"
    if draft_record is None:
        draft_record = synchronous_write_input.get("draft")
    own_draft = synchronous_write_input.get("written_draft")
    if not _synchronous_draft_input_matches(synchronous_write_input, draft_record) and draft_record != own_draft:
        return None, "synchronous_input_conflict"
    if not isinstance(draft_record, dict):
        return None, "draft_missing"
    serialized_order: dict[str, Any] | None = None
    materialization_candidate: dict[str, Any] | None = None
    before_count = 0
    after_count = 0
    before_digest = ""
    after_digest = ""
    facility_code: str | None = None
    week_code: str | None = None

    with session_scope() as session:
        if not _synchronous_cache_write_fence(session, order_id, synchronous_write_input):
            return None, "synchronous_input_conflict"
        actual_draft = session.get(OrderSheetDraft, draft_record.get("id"))
        if actual_draft is None or draft_sheet_service._serialize_draft(actual_draft) != draft_record:
            return None, "synchronous_input_conflict"
        order = session.get(Order, order_id)
        if not order:
            return None, "order_not_found"
        if enforce_lines_guard:
            lines_conflict = _lines_timestamp_conflict_detail(
                current_lines_updated_at=order.lines_updated_at,
                expected_lines_updated_at=expected_lines_updated_at,
            )
            if lines_conflict is not None:
                return None, lines_conflict["error"]
        existing_lines = session.execute(
            select(OrderLine).where(OrderLine.order_id == order_id)
        ).scalars().all()
        before_count = len(existing_lines)
        before_digest = _line_digest(
            [
                {
                    "date": line.date.isoformat() if line.date else None,
                    "daypart": line.daypart,
                    "menu_name": line.menu_name,
                    "diet_type": line.diet_type,
                    "area_id": line.area_id,
                    "bag_type": line.bag_type,
                    "quantity_original": line.quantity_original,
                    "quantity_corrected": line.quantity_corrected,
                    "change_note": line.change_note,
                }
                for line in existing_lines
            ]
        )
        materialization_candidate = (
            _build_materialization_candidate_from_draft_record(
                order_id,
                configured_input=synchronous_write_input["configured_input"],
                synchronous_write_input=synchronous_write_input,
                draft_record=draft_record,
                facility_id=order.facility_code,
                existing_week_code=order.week_code,
                received_at=order.received_at or datetime.utcnow(),
            )
            if isinstance(draft_record, dict)
            else _build_confirm_materialization_candidate_from_draft(
                order_id,
                configured_input=synchronous_write_input["configured_input"],
                facility_id=order.facility_code,
                existing_week_code=order.week_code,
                received_at=order.received_at or datetime.utcnow(),
            )
        )
        try:
            _materialize_confirmed_lines_from_candidate(session, order, materialization_candidate)
        except ConfirmMaterializationError as exc:
            return None, exc.code
        session.flush()
        session.expire(order, ["lines"])
        materialized_lines = [
            {
                "id": line.id,
                "line_id": line.line_id,
                "date": line.date,
                "daypart": line.daypart,
                "menu_name": line.menu_name,
                "diet_type": line.diet_type,
                "area_id": line.area_id,
                "bag_type": line.bag_type,
                "quantity_original": line.quantity_original,
                "quantity_corrected": line.quantity_corrected,
                "change_note": line.change_note,
            }
            for line in (order.lines or [])
        ]
        after_count = len(materialized_lines)
        after_digest = _line_digest(_serialize_order_lines_for_digest(materialized_lines))
        session.refresh(order)
        facility_code = order.facility_code
        week_code = order.week_code
        serialized_order = serialize_order(order, allow_unresolved_menu_amount=True)

    record_event(
        "order_reparse",
        actor="system",
        target=order_id,
        fac=facility_code,
        wek=week_code,
        metadata={"line_count": after_count, "source": source, "mode": "apply_latest_draft"},
    )
    if isinstance(serialized_order, dict):
        serialized_order["reparse"] = {
            "before_count": before_count,
            "after_count": after_count,
            "before_digest": before_digest,
            "after_digest": after_digest,
            "provider": source,
            "materialized_source": "draft_sheet",
            "changed": before_digest != after_digest,
        }
        selected_execution = ((synchronous_write_input.get("evidence") or {}).get("payload_json") or {}).get("_ocr_execution")
        if isinstance(selected_execution, dict) and selected_execution.get("job_id"):
            serialized_order["ocr_job_id"] = selected_execution["job_id"]
    _invalidate_current_sheet_state_after_order_lines_write(order_id)
    try:
        _acknowledge_current_candidate_after_authoritative_action(
            order_id,
            selected_by="apply-latest-draft",
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("Workflow state refresh failed after draft apply", order_id=order_id, error=str(exc))
    return serialized_order, None


def finalize_confirmed_order(postprocess_payload: dict[str, Any] | None) -> None:
    if not isinstance(postprocess_payload, dict):
        return
    order_id = str(postprocess_payload.get("order_id") or "").strip()
    if not order_id:
        return
    materialization_candidate = (
        postprocess_payload.get("materialization_candidate")
        if isinstance(postprocess_payload.get("materialization_candidate"), dict)
        else None
    )
    materialized_lines_payload = (
        postprocess_payload.get("materialized_lines_payload")
        if isinstance(postprocess_payload.get("materialized_lines_payload"), list)
        else None
    )
    confirmed_facility = str(postprocess_payload.get("confirmed_facility") or "").strip() or None
    confirmed_week = str(postprocess_payload.get("confirmed_week") or "").strip() or None

    logger.info("Order confirmed", order_id=order_id)
    record_event(
        "order_confirm",
        actor="system",
        target=order_id,
        fac=confirmed_facility,
        wek=confirmed_week,
    )
    _persist_confirmed_snapshot(
        order_id,
        confirmed_by="system",
        materialization_candidate=materialization_candidate,
        materialized_lines=materialized_lines_payload,
    )
    _invalidate_orders_cache()
    _invalidate_current_sheet_state_after_order_lines_write(order_id)
    try:
        _acknowledge_current_candidate_after_authoritative_action(
            order_id,
            selected_by="confirm-order",
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("Workflow state refresh failed after confirm", order_id=order_id, error=str(exc))
    _register_training_sample_after_confirm(order_id)


def confirm_order_authoritatively(order_id: str) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    serialized_order: dict | None = None
    materialization_candidate: dict[str, Any] | None = None
    materialized_lines_payload: list[dict[str, Any]] | None = None
    confirmed_facility: str | None = None
    confirmed_week: str | None = None
    with session_scope() as session:
        order = session.get(Order, order_id)
        if not order:
            return None, None
        materialization_candidate = _build_confirm_materialization_candidate_from_draft(
            order_id,
            facility_id=order.facility_code,
            existing_week_code=order.week_code,
            received_at=order.received_at or datetime.utcnow(),
        )
        _materialize_confirmed_lines_from_candidate(session, order, materialization_candidate)
        session.flush()
        session.expire(order, ["lines"])
        materialized_lines_payload = _serialize_snapshot_lines(
            [
                dict(
                    id=line.id,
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
                for line in (order.lines or [])
            ]
        )
        snapshot_payload = (
            _build_menu_snapshot_from_lines(
                facility_code=order.facility_code,
                week_code=order.week_code,
                lines=materialized_lines_payload,
                session=session,
            )
            if materialized_lines_payload
            else _build_menu_snapshot(order, session=session)
        )
        existing_snapshot = (
            session.execute(
                select(OrderMenuSnapshot).where(OrderMenuSnapshot.order_id == order_id)
            )
            .scalars()
            .first()
        )
        if existing_snapshot:
            existing_snapshot.snapshot_json = snapshot_payload
        else:
            session.add(
                OrderMenuSnapshot(
                    id=f"OMS{uuid4().hex[:8]}",
                    order_id=order_id,
                    snapshot_json=snapshot_payload,
                )
            )
        order.status = "確定"
        session.flush()
        session.refresh(order)
        confirmed_facility = order.facility_code
        confirmed_week = order.week_code
        serialized_order = serialize_order(order)
    if not isinstance(serialized_order, dict):
        return None, None
    return serialized_order, {
        "order_id": order_id,
        "materialization_candidate": materialization_candidate,
        "materialized_lines_payload": materialized_lines_payload,
        "confirmed_facility": confirmed_facility,
        "confirmed_week": confirmed_week,
    }


def confirm_order(order_id: str):
    serialized_order, postprocess_payload = confirm_order_authoritatively(order_id)
    if not isinstance(serialized_order, dict):
        return None
    finalize_confirmed_order(postprocess_payload)
    return serialized_order
