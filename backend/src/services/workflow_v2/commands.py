"""Commands implementation for order_workflow_v2_service."""
from __future__ import annotations

from src.staging_data import order_runtime_setting as _runtime_setting


import base64


import copy


import hashlib


import json


import math


import tempfile


from time import perf_counter


from contextvars import ContextVar


from contextlib import nullcontext


from functools import wraps


from datetime import date, datetime


from pathlib import Path


from typing import Any


from uuid import uuid4


from sqlalchemy import event, or_


from sqlalchemy.engine import Engine


from sqlalchemy.orm.exc import StaleDataError


from sqlalchemy.exc import IntegrityError


from loguru import logger


from src.db import retain_read_models, session_scope


from src.models.facility_template_version import FacilityTemplateVersion


from src.models.order import Order, OrderLine


from src.models.order_confirmed_snapshot import OrderConfirmedSnapshot


from src.models.order_current_state import OrderCurrentState


from src.models.order_ocr_evidence_run import OrderOcrEvidenceRun


from src.models.order_sheet_draft import OrderSheetDraft


from src.models.order_sheet_patch_candidate import OrderSheetPatchCandidate


from src.models.order_output_artifact import OrderBaggingResult, OrderOutputBundle


from src.models.order_workflow_state import OrderWorkflowState


from src.services import workflow_ocr_delivery_service


from src.services.ocr_history_read import read_history, read_history_summary


from src.models.output import Bag, DeliveryNote, LabelRow, ManufacturingAggregateRow


from src.models.ocr_job import OcrJob


from src.models.user import AuditLog


from src.services import config_service, facility_template_version_service, ocr_job_service, sheet_week_service, workflow_v2_sheet_review_service


from src.services import order_output_artifact_service, ocr_evidence_service


from src.services.canonical_facility_store import CanonicalStoreError


from src.services.order_serialization_service import menu_amount_resolution, candidate_menu_amount_resolution, MENU_AMOUNT_UNRESOLVED


from src.services.recorded_hospital_job_status import _recorded_hospital_job_status


from src.services.menu.reads import MenuReadUnresolved


from src.services.pdf_render import render_pdf_to_png_bytes


from src.services.workflow_attempt_guard_service import (
    SelectedPdfReceiptError,
    lock_current_workflow_attempt, lock_current_workflow_revision, lock_order_execution_input,
    current_nonworkflow_execution, lock_actual_write_ownership,
    advance_nonworkflow_order_input,
    captured_evidence_source,
    lock_selected_version_input,
    capture_reparse_read_input,
    capture_selected_pdf_receipt,
    verify_selected_pdf_receipt,
)


_inspection_timing: ContextVar[dict | None] = ContextVar("inspection_timing", default=None)


WORKFLOW_V2_META_KEY = "workflow_v2"


WORKFLOW_REVISION_REQUIRED = "workflow_revision_required"


WORKFLOW_REVISION_CONFLICT = "workflow_revision_conflict"


WORKFLOW_REVISION_INVALID = "workflow_revision_invalid"


SHEET_AUTO_EDIT_JOB_META_KEY = "sheet_auto_edit_job"


HAKODATE_LIVE_RENDER_WIDTH = 1864


EXPANDED_CELL_COPY_MODES = {"auto", "enabled", "disabled"}


_WORKFLOW_V2_CANONICAL_STATES = {
    "uploaded",
    "context_confirmed",
    "ocr_blocked",
    "ocr_running",
    "ocr_failed",
    "ocr_completed",
    "ocr_selected",
    "sheet_saved",
    "bagging_ready",
    "output_review",
    "confirmed",
    "facility_template_unresolved",
    "facility_template_ambiguous",
    "template_version_required",
    "template_version_mismatch",
    "saved_sheet_template_mismatch",
    "bagging_result_template_mismatch",
    "bagging_result_source_mismatch",
    "output_bundle_template_mismatch",
    "output_bundle_source_mismatch",
    "confirmed_snapshot_template_mismatch",
    "ocr_job_not_found",
    "ocr_job_order_mismatch",
    "legacy_ocr_evidence_not_selectable",
}


_expected_workflow_revision: ContextVar[int | None] = ContextVar("expected_workflow_revision", default=None)


_workflow_command_identity: ContextVar[dict | None] = ContextVar("workflow_command_identity", default=None)


_WORKFLOW_V2_LEGACY_STATES = {
    "apply_ready",
    "draft_ready",
    "draft_blocked",
    "review_required",
    "evidence_ready",
    "semantic_shell_only",
    "identity_choice_required",
    "layout_choice_required",
    "recovery_required",
    "rerun_in_progress",
    "rerun_failed_keep_current",
}


_WORKFLOW_STATE_UI: dict[str, tuple[str | None, str | None]] = {
    "uploaded": ("PDFから施設・週次を確認してください", "confirm_context"),
    "context_confirmed": ("施設・週次・テンプレートが確定しました", "run_ocr"),
    "ocr_completed": ("OCR結果が作成されました。正解OCRを一つ選択してください", "select_ocr"),
    "ocr_selected": ("正解OCRが選択されました", "edit_sheet"),
    "sheet_saved": ("シートが保存されました", "run_bagging"),
    "bagging_ready": ("袋分け結果を確認してください", "confirm_bagging"),
    "output_review": ("出力内容を確認してください", "final_confirm"),
    "confirmed": ("注文が確定されました", None),
}


_OCR_PROGRESS_STEPS: dict[str, tuple[int, str]] = {
    "queued": (1, "OCR準備中"),
    "document_load": (2, "PDF読込"),
    "ocr_pipeline": (3, "OCR処理"),
    "quad_estimation": (3, "4点推定"),
    "template_resolution": (3, "テンプレート解決"),
    "hakodate_live_pipeline": (3, "位置合わせ/OCR"),
    "inference": (3, "OCR推論"),
    "persist_evidence": (4, "OCR結果保存"),
    "project_hakodate_sheet": (5, "シート候補作成"),
    "evidence_ready": (6, "OCR完了"),
    "draft_blocked": (6, "OCR完了/要確認"),
}


_OCR_PROGRESS_TOTAL = 6


_OCR_PREREQUISITE_BLOCKERS = {
    "facility_missing",
    "facility_not_found",
    "week_unresolved",
    "menu_entries_missing",
    "monthly_menu_object_missing",
    "monthly_menu_facility_scope_missing",
    "monthly_menu_lookup_failed",
    "sheet_fields_not_found",
    "sheet_fields_duplicate",
    "sheet_template_field_invalid",
    "sheet_quantity_columns_missing",
    "sheet_quantity_column_unmapped",
    "sheet_week_dates_incomplete",
    "week_menu_date_mismatch",
    "sheet_date_mismatch",
    "sheet_canonical_mismatch",
    "template_unresolved",
    "weekly_menu_sheet_missing",
    "ocr_prerequisite_check_failed",
}




def _inspection_record(name, elapsed, count=1):
    timing = _inspection_timing.get()
    if timing is not None:
        metric = timing["metrics"].setdefault(name, {"seconds": 0.0, "count": 0})
        metric["seconds"] += elapsed
        metric["count"] += count



def _inspection_next(name, count=1):
    timing = _inspection_timing.get()
    if timing is not None:
        now = perf_counter()
        _inspection_record(timing["phase"], now - timing["started"], count)
        timing["phase"], timing["started"] = name, now



def _inspection_call(name, function, *args, **kwargs):
    if _inspection_timing.get() is None:
        return function(*args, **kwargs)
    started = perf_counter()
    try:
        return function(*args, **kwargs)
    finally:
        _inspection_record(name, perf_counter() - started)



@event.listens_for(Engine, "before_cursor_execute")
def _inspection_sql_started(_connection, _cursor, _statement, _parameters, context, _many):
    if _inspection_timing.get() is not None:
        context._sawa_inspection_started = perf_counter()



def _inspection_sql_finished(context):
    started = getattr(context, "_sawa_inspection_started", None)
    if started is not None:
        del context._sawa_inspection_started
        _inspection_record("database_execute", perf_counter() - started)



@event.listens_for(Engine, "after_cursor_execute")
def _inspection_sql_succeeded(_connection, _cursor, _statement, _parameters, context, _many):
    _inspection_sql_finished(context)



@event.listens_for(Engine, "handle_error")
def _inspection_sql_failed(context):
    if context.execution_context is not None:
        _inspection_sql_finished(context.execution_context)



def _measure_inspection(function):
    @wraps(function)
    def measured(*args, **kwargs):
        timing = {"phase": "session", "started": perf_counter(), "metrics": {}}
        token = _inspection_timing.set(timing)
        try:
            return function(*args, **kwargs)
        finally:
            _inspection_next("finished")
            _inspection_timing.reset(token)
            # Fixed phase names and numeric metrics only, including on exceptions.
            # Logging failure must not replace the original return or exception.
            try:
                logger.info("inspection_timing {}", json.dumps(timing["metrics"], sort_keys=True))
            except Exception:
                pass
    return measured



class _WorkflowRevisionError(Exception):
    def __init__(self, error: str):
        self.error = error



def workflow_command(func):
    """Apply the API revision contract to every mutating workflow command."""
    @wraps(func)
    def wrapped(*args, **kwargs):
        expected_revision = kwargs.pop("expected_revision", None)
        order_id = str(kwargs.get("order_id") or (args[0] if args else ""))
        if expected_revision is None:
            return None, WORKFLOW_REVISION_REQUIRED
        if type(expected_revision) is not int or expected_revision < 0:
            return None, WORKFLOW_REVISION_INVALID
        token = _expected_workflow_revision.set(expected_revision)
        command_token = _workflow_command_identity.set({"order_id": order_id, "command": func.__name__, "token": uuid4().hex})
        conflict_error = None
        try:
            if kwargs.get("write_session") is None:
                # Already stale requests must not acquire SQLite's write lock.
                # The command still repeats CAS under its original lock.
                with session_scope() as session, session.no_autoflush:
                    current = session.get(OrderWorkflowState, order_id)
                    if current is not None:
                        _assert_command_revision(current)
                    elif expected_revision != 0 and session.get(Order, order_id) is not None:
                        raise _WorkflowRevisionError(WORKFLOW_REVISION_CONFLICT)
            result = func(*args, **kwargs)
        except _WorkflowRevisionError as exc:
            conflict_error = exc.error
        except StaleDataError:
            conflict_error = WORKFLOW_REVISION_CONFLICT
        except CanonicalStoreError as exc:
            return None, exc.detail["error"]
        except SelectedPdfReceiptError as exc:
            return None, str(exc)
        finally:
            _expected_workflow_revision.reset(token)
            _workflow_command_identity.reset(command_token)
        if conflict_error:
            if kwargs.get("write_session") is not None:
                return None, conflict_error
            try:
                current, _ = get_workflow_readonly(order_id)
            except CanonicalStoreError:
                # The rejected command keeps its conflict even if the current
                # source cannot be read; no stale workflow becomes executable.
                current = None
            return current or {}, conflict_error
        payload, error = result
        if error:
            return payload, error
        return payload, None
    return wrapped



def _now() -> datetime:
    return datetime.utcnow()



def _stable_json_hash(payload: Any) -> str:
    return hashlib.sha256(json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str).encode("utf-8")).hexdigest()



def _workflow_pre_save_checks(meta: dict[str, Any]) -> dict[str, Any]:
    checks = meta.get("pre_save_checks")
    return checks if isinstance(checks, dict) else {}



def _set_pre_save_check(meta: dict[str, Any], key: str, *, sheet_hash: str, payload: dict[str, Any] | None = None) -> None:
    checks = _workflow_pre_save_checks(meta)
    entry = {
        "confirmed": True,
        "sheet_hash": sheet_hash,
        "confirmed_at": _now().isoformat(),
    }
    if payload:
        entry.update(payload)
    checks[key] = entry
    meta["pre_save_checks"] = checks



def _set_step(workflow: OrderWorkflowState, step: str, headline: str | None, action: str | None) -> None:
    workflow.state = step
    workflow.headline = headline
    workflow.primary_action = action


def _publish_completed_step(workflow: OrderWorkflowState, step: str, *, headline: str | None = None) -> None:
    default, action = ("OCR処理を実行中です", "wait_ocr") if step == "ocr_running" else _WORKFLOW_STATE_UI[step]
    _set_step(workflow, step, headline if headline is not None else default, action)
    workflow.blockers_json = []
    workflow.warnings_json = []
    workflow.last_transition_at = _now()


def _publish_ocr_result(workflow: OrderWorkflowState, error: str | None, detail: str | None, review: dict | None) -> None:
    if error:
        _set_step(workflow, "ocr_failed", review["error_user_message"] if review else f"OCR停止: {detail}",
                  review["recovery_action"] if review else "run_ocr")
    else:
        _set_step(workflow, "ocr_completed", *_WORKFLOW_STATE_UI["ocr_completed"])
    workflow.blockers_json = [error] if error else []


def _retire_sheet_outputs(workflow: OrderWorkflowState, *, template_version_id: str | None, clear_checks: bool) -> dict[str, Any]:
    meta = _workflow_meta(workflow)
    meta["template_version_id"] = template_version_id
    meta["bagging_result_id"] = None
    meta["output_bundle_id"] = None
    if clear_checks:
        _clear_pre_save_checks(meta)
    _write_workflow_meta(workflow, meta)
    return meta


def _clear_pre_save_checks(meta: dict[str, Any]) -> None:
    meta["pre_save_checks"] = {}



def _pre_save_checks_completed(meta: dict[str, Any]) -> bool:
    return _pre_save_status_for_sheet(meta, "")["ready"]


def _pre_save_status_for_sheet(meta: dict[str, Any], sheet_hash: str) -> dict[str, Any]:
    checks = _workflow_pre_save_checks(meta)
    anomaly = checks.get("anomaly_review")
    sheet_review = checks.get("sheet_review")
    anomaly_confirmed = bool(
        isinstance(anomaly, dict)
        and anomaly.get("confirmed")
    )
    sheet_review_confirmed = bool(
        isinstance(sheet_review, dict)
        and sheet_review.get("confirmed")
    )
    return {
        "sheet_hash": sheet_hash,
        "anomaly_review_confirmed": anomaly_confirmed,
        "sheet_review_confirmed": sheet_review_confirmed,
        "ready": anomaly_confirmed and sheet_review_confirmed,
    }



def _sheet_anomaly_warning_matches(left: dict[str, Any], right: dict[str, Any]) -> bool:
    row_left = left.get("row_index")
    row_right = right.get("row_index")
    col_left = left.get("col_index")
    col_right = right.get("col_index")
    try:
        same_cell = int(row_left) == int(row_right) and int(col_left) == int(col_right)
    except (TypeError, ValueError):
        same_cell = False
    has_cell_reference = (
        row_left is not None
        or row_right is not None
        or col_left is not None
        or col_right is not None
    )
    if has_cell_reference and not same_cell:
        return False
    comparable_keys = (
        "type",
        "severity",
        "field",
        "label",
        "value",
        "suggested_value",
        "message",
        "date",
        "daypart",
        "menu",
        "context_label",
    )
    return all(_normalize_id(left.get(key)) == _normalize_id(right.get(key)) for key in comparable_keys)



def _remove_first_matching_sheet_anomaly_warning(
    warnings: list[Any],
    warning: dict[str, Any],
) -> tuple[list[dict[str, Any]], bool]:
    removed = False
    next_warnings: list[dict[str, Any]] = []
    for item in warnings:
        if not isinstance(item, dict):
            continue
        if not removed and _sheet_anomaly_warning_matches(item, warning):
            removed = True
            continue
        next_warnings.append(item)
    return next_warnings, removed



def _normalize_id(value: object) -> str:
    return str(value or "").strip()



def _normalize_expanded_cell_copy_mode(value: object) -> str:
    normalized = str(value or "").strip().lower()
    return normalized if normalized in EXPANDED_CELL_COPY_MODES else "auto"



def _facility_config_with_expanded_cell_mode(
    facility_config: dict[str, Any] | None,
    mode: object,
) -> dict[str, Any] | None:
    normalized_mode = _normalize_expanded_cell_copy_mode(mode)
    if normalized_mode == "auto":
        return facility_config
    next_config = dict(facility_config or {})
    next_config["expanded_cell_same_daypart_copy_enabled"] = normalized_mode == "enabled"
    return next_config



def _new_id(prefix: str) -> str:
    return f"{prefix}{uuid4().hex[:16]}"



def _format_week_code_from_range(week_start: str, week_end: str) -> str | None:
    try:
        start_date = date.fromisoformat(week_start)
        end_date = date.fromisoformat(week_end)
    except ValueError:
        return None
    if end_date < start_date:
        return None
    return f"{start_date.strftime('%Y-%m')}@{start_date.isoformat()}~{end_date.isoformat()}"



def _effective_facility_config_date_from_meta(meta: dict[str, Any], order: Order | None = None) -> date | None:
    _month_id, start_date, end_date = sheet_week_service.parse_sheet_week_value(order.week_code if order is not None else None)
    if start_date is None or end_date is None:
        raise ValueError("week_range_required")
    for key, expected_date in (
        ("week_start", start_date),
        ("week_end", end_date),
        ("effective_facility_config_date", start_date),
    ):
        value = _normalize_id(meta.get(key))
        if not value:
            continue
        try:
            actual_date = date.fromisoformat(value)
        except ValueError as exc:
            raise ValueError("week_range_invalid") from exc
        if actual_date != expected_date:
            raise ValueError("template_version_mismatch")
    week_code = _normalize_id(meta.get("week_code"))
    if week_code:
        _meta_month, meta_start, meta_end = sheet_week_service.parse_sheet_week_value(week_code)
        if (meta_start, meta_end) != (start_date, end_date):
            raise ValueError("template_version_mismatch")
    return start_date



def _week_range_from_week_code(week_code: object) -> tuple[str | None, str | None]:
    _month_id, start_date, end_date = sheet_week_service.parse_sheet_week_value(week_code)
    if isinstance(start_date, date) and isinstance(end_date, date):
        return start_date.isoformat(), end_date.isoformat()
    return None, None



def _workflow_meta(row: OrderWorkflowState | None, *, copy_meta: bool = True) -> dict[str, Any]:
    if row is None or not isinstance(row.secondary_actions_json, dict):
        return {}
    meta = row.secondary_actions_json.get(WORKFLOW_V2_META_KEY)
    if not isinstance(meta, dict):
        return {}
    return copy.deepcopy(meta) if copy_meta else meta



def _write_workflow_meta(row: OrderWorkflowState, meta: dict[str, Any]) -> None:
    existing = copy.deepcopy(row.secondary_actions_json) if isinstance(row.secondary_actions_json, dict) else {}
    existing[WORKFLOW_V2_META_KEY] = copy.deepcopy(meta)
    row.secondary_actions_json = existing



def _workflow_meta_with_step4_artifacts(session: Any, row: OrderWorkflowState | None) -> dict[str, Any]:
    meta = _workflow_meta(row)
    if row is None:
        return meta
    return order_output_artifact_service.enrich_workflow_meta_with_artifacts(session, meta, expected_order_id=row.order_id)



def _clear_step4_meta_references(meta: dict[str, Any]) -> None:
    meta["confirmed_snapshot_id"] = None
    meta["bagging_result_id"] = None
    meta["bagging_result"] = None
    meta["output_bundle_id"] = None
    meta["output_bundle"] = None



def _normalize_context_suggestion(suggestion: dict[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(suggestion, dict):
        return None
    facility_id = _normalize_id(suggestion.get("facility_id"))
    facility_name = _normalize_id(suggestion.get("facility_name"))
    week_code = (
        sheet_week_service.normalize_sheet_week_value(suggestion.get("week_code"))
        or sheet_week_service.normalize_sheet_week_value(suggestion.get("week_hint"))
        or _normalize_id(suggestion.get("week_code"))
        or _normalize_id(suggestion.get("week_hint"))
    )
    week_start = _normalize_id(suggestion.get("week_start"))
    week_end = _normalize_id(suggestion.get("week_end"))
    if week_code and (not week_start or not week_end):
        parsed_start, parsed_end = _week_range_from_week_code(week_code)
        week_start = week_start or _normalize_id(parsed_start)
        week_end = week_end or _normalize_id(parsed_end)
    candidates = [
        item
        for item in (suggestion.get("facility_candidates") or [])
        if isinstance(item, dict)
    ]
    normalized: dict[str, Any] = {
        "source": _normalize_id(suggestion.get("source")) or "ocr_context_suggestion",
        "facility_id": facility_id or None,
        "facility_name": facility_name or None,
        "facility_candidates": candidates[:5],
        "week_code": week_code or None,
        "week_start": week_start or None,
        "week_end": week_end or None,
        "week_label": sheet_week_service.format_sheet_week_label(week_code) if week_code else None,
        "date_hints": [
            str(item).strip()
            for item in (suggestion.get("date_hints") or [])
            if str(item).strip()
        ][:20],
        "confidence": _normalize_id(suggestion.get("confidence")) or ("medium" if facility_id or week_code else None),
        "created_at": _normalize_id(suggestion.get("created_at")) or None,
    }
    if not normalized["facility_id"] and not normalized["week_code"] and not normalized["facility_candidates"]:
        return None
    return normalized



def _order_context_suggestion(order: Order) -> dict[str, Any] | None:
    facility_id = _normalize_id(order.facility_code)
    week_code = sheet_week_service.normalize_sheet_week_value(order.week_code) or _normalize_id(order.week_code)
    if not facility_id and not week_code:
        return None
    facility_name = None
    if facility_id:
        try:
            facility = config_service.get_facility_config(facility_id)
            if isinstance(facility, dict):
                facility_name = _normalize_id(facility.get("facility_name"))
        except Exception:
            facility_name = None
    return _normalize_context_suggestion(
        {
            "source": "order_ingest_context",
            "facility_id": facility_id or None,
            "facility_name": facility_name,
            "week_code": week_code or None,
            "confidence": "medium",
        }
    )



def _ocr_progress_payload(job: OcrJob | None, metrics: dict[str, Any]) -> dict[str, Any]:
    stage = _normalize_id(metrics.get("processing_stage")).lower()
    result_state = _normalize_id(metrics.get("result_state")).lower()
    status = _normalize_id(job.status if job is not None else None).lower()
    if status in {"done", "failed"} or result_state in {"done", "hard_failed", "draft_ready_blocked"}:
        step, label = _OCR_PROGRESS_STEPS.get(stage, (_OCR_PROGRESS_TOTAL, "OCR完了" if status == "done" else "OCR停止"))
    else:
        step, label = _OCR_PROGRESS_STEPS.get(stage, (1, "OCR処理中"))
    return {
        "progress_step": step,
        "progress_total": _OCR_PROGRESS_TOTAL,
        "progress_label": label,
    }



def _workflow_meta_has_confirmed_context(meta: dict[str, Any]) -> bool:
    return bool(
        _normalize_id(meta.get("facility_id"))
        and _normalize_id(meta.get("week_start"))
        and _normalize_id(meta.get("week_end"))
    )



def _serialize_datetime(value: object) -> str | None:
    return value.isoformat() if isinstance(value, datetime) else None



def _coerce_datetime(value: object) -> datetime | None:
    if isinstance(value, datetime):
        return value
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).replace(tzinfo=None)
    except ValueError:
        return None



def _coerce_float(value: object) -> float | None:
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None



def _get_order_service_module() -> Any:
    from src.services import order_service  # noqa: PLC0415

    return order_service



def _serialize_ocr_job(job: OcrJob | None, *, session: Any = None, _analysis=None, _read_operation=None) -> dict[str, Any] | None:
    if job is None:
        return None
    metrics = job.metrics if isinstance(job.metrics, dict) else {}
    from src.services.ocr_row_recovery_service import failure_details
    geometry_review = failure_details(job.error_message or "") if job.status == "failed" else None
    if geometry_review:
        metrics = {**metrics, **geometry_review}
    diagnostics = {}
    quantity_content_editable = False
    evidence_id = _normalize_id(metrics.get("evidence_run_id"))
    from src.services.ocr_failure_diagnostics import RECOGNITION_REJECTIONS
    review_failure = (job.status == "failed" and job.error_message in RECOGNITION_REJECTIONS
            and metrics.get("result_state") == "review_required"
            and metrics.get("recovery_action") == "review_recognition_cells")
    if session is not None and evidence_id and review_failure:
        evidence = session.get(OrderOcrEvidenceRun, evidence_id)
        payload = evidence.payload_json if evidence is not None and isinstance(evidence.payload_json, dict) else {}
        execution = payload.get("_ocr_execution")
        if (evidence is not None and evidence.order_id == job.order_id
                and isinstance(execution, dict) and execution.get("job_id") == job.id
                and execution.get("evidence_run_id") == evidence.id and execution.get("disposition") == "rejected"):
            from src.services.ocr_failure_diagnostics import recognition_failure_details
            diagnostics = recognition_failure_details(payload, evidence_run_id=evidence.id)
            quantity_content_editable = ocr_evidence_service.evidence_run_is_selectable(
                evidence, _analysis=_analysis, _read_operation=_read_operation)
    elapsed_seconds = _coerce_float(metrics.get("ocr_elapsed_seconds") or metrics.get("elapsed_seconds"))
    started_at = _coerce_datetime(metrics.get("ocr_started_at") or metrics.get("run_started_at"))
    finished_at = _coerce_datetime(
        metrics.get("ocr_finished_at")
        or metrics.get("run_finished_at")
        or (metrics.get("stage_updated_at") if job.status in {"done", "failed"} else None)
    )
    if elapsed_seconds is None and isinstance(started_at, datetime) and isinstance(finished_at, datetime):
        elapsed_seconds = max((finished_at - started_at).total_seconds(), 0.0)
    progress = _ocr_progress_payload(job, metrics)
    error_code = _normalize_id(metrics.get("error")) or None
    error_message = _normalize_id(job.error_message) or None
    error_detail = _normalize_id(metrics.get("error_detail")) or None
    error_user_message = _normalize_id(metrics.get("error_user_message")) or None
    recovery_action = _normalize_id(metrics.get("recovery_action")) or None
    if session is not None and review_failure and not diagnostics:
        review_failure = False
    if recovery_action == "review_recognition_cells" and not review_failure and not metrics.get("recognition_checkpoint"):
        recovery_action = None
        error_user_message = None
    return {
        "ocr_job_id": job.id,
        "order_id": job.order_id,
        "uploaded_pdf_id": job.uploaded_pdf_id,
        "order_document_id": job.order_document_id,
        "input_artifact_digest": job.input_artifact_digest,
        "status": job.status,
        "fax_rotation_degrees": metrics.get("fax_rotation_degrees"),
        "selected_document_id": metrics.get("selected_document_id"),
        "quantity_content_editable": quantity_content_editable,
        "template_version_id": job.template_version_id,
        "created_at": _serialize_datetime(job.created_at),
        "updated_at": _serialize_datetime(job.updated_at),
        "started_at": _serialize_datetime(started_at),
        "finished_at": _serialize_datetime(finished_at),
        "elapsed_seconds": round(elapsed_seconds, 3) if elapsed_seconds is not None else None,
        "processing_stage": metrics.get("processing_stage"),
        "result_state": metrics.get("result_state"),
        "workflow_attempt_id": metrics.get("workflow_attempt_id"),
        "workflow_completion_revision": metrics.get("workflow_completion_revision"),
        "error_message": error_message,
        "error": error_code,
        "error_detail": error_detail,
        "error_user_message": error_user_message,
        "recovery_action": recovery_action,
        "evidence_run_id": evidence_id or None,
        "recognition_review": copy.deepcopy(metrics.get("recognition_review")) if review_failure else None,
        **({"native_ingest": {
            "mode": "hakodate", "execution_id": metrics["nonworkflow_execution"]["execution_id"],
            "intake_protocol": metrics["nonworkflow_execution"].get("intake_protocol"),
            "terminal_receipt": copy.deepcopy(metrics.get("rerun_terminal_receipt")),
        }} if isinstance(metrics.get("nonworkflow_execution"), dict)
            and metrics["nonworkflow_execution"].get("ingest_ocr_mode") == "hakodate" else {}),
        **progress,
        **diagnostics,
    }



def _effective_workflow_template_id(meta: dict[str, Any]) -> str | None:
    return _normalize_id(meta.get("template_id")) or None



def _effective_workflow_template_version_id(row: OrderWorkflowState, meta: dict[str, Any]) -> str | None:
    template_version_id, _error = _workflow_template_version_identity(row, meta)
    return template_version_id



def _workflow_template_version_identity(row: OrderWorkflowState, meta: dict[str, Any]) -> tuple[str | None, str | None]:
    template_version_id = _normalize_id(row.template_version_id)
    if not template_version_id:
        return None, "template_version_required"
    cached_id = _normalize_id(meta.get("template_version_id"))
    if cached_id and cached_id != template_version_id:
        return None, "template_version_mismatch"
    return template_version_id, None



def _canonical_workflow_template_version(session, template_version_id, facility_id, *, master=None):
    from src.services import canonical_facility_lineage as lineage
    from src.services.canonical_facility_store import CanonicalStoreError

    version = lineage.read_projection(session, template_version_id)
    if version is None:
        return None, "template_version_mismatch"
    try:
        receipt = lineage.verify_projection(version)
    except CanonicalStoreError:
        return None, "template_version_mismatch"
    if facility_id and _normalize_id(version.facility_id) != facility_id:
        return None, "template_version_mismatch"
    validation = facility_template_version_service.validate_template_columns(list(version.columns_json or []))
    if validation.get("errors"):
        return None, "facility_template_unresolved"
    try:
        config_service.validate_selected_authored_facility_config(facility_id, receipt["authored_version"], master=master)
    except (CanonicalStoreError, ValueError, OSError):
        return None, "template_version_mismatch"
    return version, None



def _resolve_evidence_template_version(
    evidence: OrderOcrEvidenceRun,
    workflow: OrderWorkflowState,
    meta: dict[str, Any],
    *,
    required_template_version_id: str | None = None,
) -> tuple[str | None, str | None]:
    workflow_template_version_id, identity_error = _workflow_template_version_identity(workflow, meta)
    if identity_error:
        return None, identity_error
    required_id = _normalize_id(required_template_version_id)
    if required_id and required_id != workflow_template_version_id:
        return None, "template_version_mismatch"
    evidence_template_version_id = _normalize_id(evidence.template_version_id)
    if workflow_template_version_id and not evidence_template_version_id:
        return None, "template_version_mismatch"
    if workflow_template_version_id and evidence_template_version_id != workflow_template_version_id:
        return None, "template_version_mismatch"
    if evidence_template_version_id and not workflow_template_version_id:
        return None, "template_version_mismatch"
    return workflow_template_version_id, None



def _evidence_selection_blocker(row: OrderOcrEvidenceRun, *, _analysis=None, _read_operation=None) -> str | None:
    from src.services.recognition_acceptance_service import KEY
    if row.status == "diagnostic_only" and KEY not in (row.artifact_manifest_json or {}):
        # Shared selectability also permits historic quantity-content rejections
        # after validating the original artifacts and target identities.
        error = ocr_evidence_service.evidence_run_selectability_error(row, _analysis=_analysis, _read_operation=_read_operation)
        return "ocr_diagnostic_result_not_selectable" if error else None
    if row.status == "repair_blocked" or row.source in {"legacy-cache-backfill", "legacy-cache-mirror"} or row.producer_version == "legacy-cache-mirror/v1":
        return "legacy_ocr_evidence_not_selectable"
    if not ocr_evidence_service.evidence_run_is_selectable(row, _analysis=_analysis, _read_operation=_read_operation):
        return "ocr_result_execution_lineage_mismatch"
    return None



def _recorded_workflow_job_status(
    row: OrderWorkflowState, meta: dict[str, Any], job: OcrJob | None,
    *, _described_state: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    if job is None or not job.id or not row.order_id:
        return None
    if meta.get("ocr_job_id") != job.id or job.order_id != row.order_id:
        return None
    if job.metrics is not None and not isinstance(job.metrics, dict):
        return None
    metrics = job.metrics if isinstance(job.metrics, dict) else {}
    expected_attempt = meta.get("ocr_job_attempt_id")
    recorded_attempt = metrics.get("workflow_attempt_id")
    if type(expected_attempt) is not type(recorded_attempt) or expected_attempt != recorded_attempt:
        return None
    record = ocr_job_service._job_to_dict(job)
    described = ocr_job_service.describe_job_state(record) if _described_state is None else _described_state
    return _recorded_hospital_job_status(record, described)



def _serialize_workflow(
    row: OrderWorkflowState,
    *,
    ocr_job: OcrJob | None = None,
    meta_override: dict[str, Any] | None = None,
    session: Any = None,
    _analysis=None,
    _read_operation=None,
) -> dict[str, Any]:
    meta = meta_override if isinstance(meta_override, dict) else _workflow_meta(row)
    effective_template_id = _effective_workflow_template_id(meta)
    template_version_id = _effective_workflow_template_version_id(row, meta)
    quad_override = meta.get("quad_override")
    row_axis_override = meta.get("row_axis_override")
    output_bundle = meta.get("output_bundle") if isinstance(meta.get("output_bundle"), dict) else None
    confirmed_snapshot_id = row.confirmed_snapshot_id or (
        _normalize_id(output_bundle.get("confirmed_snapshot_id")) if output_bundle else None
    )
    return {
        "order_id": row.order_id,
        "revision": _workflow_revision(row),
        "state": row.state,
        "headline": row.headline,
        "primary_action": row.primary_action,
        "selected_ocr_result_id": row.evidence_run_id,
        "saved_sheet_id": row.draft_id,
        "ocr_reset": copy.deepcopy(meta.get("ocr_reset")),
        "confirmed_snapshot_id": confirmed_snapshot_id,
        "facility_id": meta.get("facility_id"),
        "week_start": meta.get("week_start"),
        "week_end": meta.get("week_end"),
        "template_id": effective_template_id,
        "template_version_id": template_version_id,
        "template_source": meta.get("template_source") or ("facility_resolved_template" if effective_template_id else None),
        "expanded_cell_copy_mode": _normalize_expanded_cell_copy_mode(meta.get("expanded_cell_copy_mode")),
        "context_suggestion": _normalize_context_suggestion(meta.get("context_suggestion"))
        or None,
        "quad_override": quad_override if isinstance(quad_override, dict) else None,
        "row_axis_override": row_axis_override if isinstance(row_axis_override, dict) else None,
        "recognition_override_invalidation": copy.deepcopy(meta.get("recognition_override_invalidation")),
        "bagging_result_id": meta.get("bagging_result_id"),
        "output_bundle_id": meta.get("output_bundle_id"),
        "pre_save_checks": _workflow_pre_save_checks(meta),
        "ocr_job": _serialize_ocr_job(ocr_job, session=session, _analysis=_analysis, _read_operation=_read_operation),
        "ocr_job_binding_error": None,
        "common_job_status": _recorded_workflow_job_status(row, meta, ocr_job),
        "blockers": list(row.blockers_json or []),
        "warnings": list(row.warnings_json or []),
        "updated_at": _serialize_datetime(row.last_transition_at),
        "source": "workflow_v2",
    }



def _workflow_v2_meta_exists(row: OrderWorkflowState) -> bool:
    if not isinstance(row.secondary_actions_json, dict):
        return False
    return isinstance(row.secondary_actions_json.get(WORKFLOW_V2_META_KEY), dict)



def _confirmed_snapshot_id_from_meta(meta: dict[str, Any]) -> str | None:
    output_bundle = meta.get("output_bundle") if isinstance(meta.get("output_bundle"), dict) else None
    return _normalize_id(meta.get("confirmed_snapshot_id")) or (
        _normalize_id(output_bundle.get("confirmed_snapshot_id")) if output_bundle else None
    )



def _has_confirmed_output_lineage(meta: dict[str, Any]) -> bool:
    return bool(_normalize_id(meta.get("bagging_result_id")) and _normalize_id(meta.get("output_bundle_id")))



def _workflow_v2_meta_or_recovered_lineage_exists(row: OrderWorkflowState, meta: dict[str, Any]) -> bool:
    return bool(
        _workflow_v2_meta_exists(row)
        or row.confirmed_snapshot_id
        or _confirmed_snapshot_id_from_meta(meta)
        or _normalize_id(meta.get("bagging_result_id"))
        or _normalize_id(meta.get("output_bundle_id"))
        or isinstance(meta.get("bagging_result"), dict)
        or isinstance(meta.get("output_bundle"), dict)
    )



def _canonical_workflow_v2_state(row: OrderWorkflowState, meta: dict[str, Any] | None = None, *, projected_from: str | None = None) -> str:
    state = _normalize_id(row.state if projected_from is None else projected_from)
    if state in _WORKFLOW_V2_CANONICAL_STATES:
        return state
    if state and state not in _WORKFLOW_V2_LEGACY_STATES:
        return state
    workflow_meta = meta if isinstance(meta, dict) else _workflow_meta(row)
    if not _workflow_v2_meta_or_recovered_lineage_exists(row, workflow_meta):
        return state
    if row.confirmed_snapshot_id:
        return "confirmed"
    if _confirmed_snapshot_id_from_meta(workflow_meta):
        return "confirmed"
    if _normalize_id(workflow_meta.get("output_bundle_id")) and isinstance(workflow_meta.get("output_bundle"), dict):
        return "output_review"
    if _normalize_id(workflow_meta.get("bagging_result_id")) and isinstance(workflow_meta.get("bagging_result"), dict):
        return "bagging_ready"
    if row.draft_id:
        return "sheet_saved"
    if row.evidence_run_id:
        return "ocr_selected"
    if _workflow_meta_has_confirmed_context(workflow_meta):
        return "context_confirmed"
    return state or "uploaded"



def _apply_canonical_workflow_state_projection(
    payload: dict[str, Any],
    *,
    row: OrderWorkflowState,
    meta: dict[str, Any],
    state: str,
) -> dict[str, Any]:
    current_state = _normalize_id(payload.get("state"))
    if not _workflow_v2_meta_or_recovered_lineage_exists(row, meta) or not state or state == current_state:
        return payload
    projected = dict(payload)
    projected["state"] = state
    headline, primary_action = _WORKFLOW_STATE_UI.get(state, (projected.get("headline"), projected.get("primary_action")))
    projected["headline"] = headline
    projected["primary_action"] = primary_action
    projected["blockers"] = []
    projected["warnings"] = []
    projected["legacy_state"] = current_state or None
    projected["source"] = "workflow_v2_lineage_projection"
    return projected



def _workflow_blocker_projection(serialized: dict[str, Any], error: str) -> dict[str, Any]:
    normalized_error = _normalize_id(error)
    projected = dict(serialized)
    projected["blockers"] = [normalized_error]
    projected["warnings"] = []
    if normalized_error == "template_version_required":
        projected["state"] = "template_version_required"
        projected["headline"] = "施設テンプレートの版が未確定です。Step1で施設テンプレートを確定してください"
        projected["primary_action"] = "confirm_context"
    elif normalized_error == "template_version_mismatch":
        projected["state"] = "template_version_mismatch"
        projected["headline"] = "施設テンプレートが変更されています。OCRを再実行してください"
        projected["primary_action"] = "run_ocr"
    elif normalized_error == "saved_sheet_template_mismatch":
        projected["state"] = "saved_sheet_template_mismatch"
        projected["headline"] = "保存済みシートが現在の施設テンプレートと一致しません。選択OCRからシートを再生成してください"
        projected["primary_action"] = "edit_sheet"
    elif normalized_error == "bagging_result_template_mismatch":
        projected["state"] = "bagging_result_template_mismatch"
        projected["headline"] = "袋分け結果が現在の施設テンプレートと一致しません。袋分けを再作成してください"
        projected["primary_action"] = "run_bagging"
    elif normalized_error == "bagging_result_source_mismatch":
        projected["state"] = "bagging_result_source_mismatch"
        projected["headline"] = "袋分け結果が現在の保存済みシートから作られていません。袋分けを再作成してください"
        projected["primary_action"] = "run_bagging"
    elif normalized_error == "output_bundle_template_mismatch":
        projected["state"] = "output_bundle_template_mismatch"
        projected["headline"] = "出力確認が現在の施設テンプレートと一致しません。出力確認を再作成してください"
        projected["primary_action"] = "final_confirm"
    elif normalized_error == "output_bundle_source_mismatch":
        projected["state"] = "output_bundle_source_mismatch"
        projected["headline"] = "出力確認が現在の袋分け結果から作られていません。出力確認を再作成してください"
        projected["primary_action"] = "final_confirm"
    elif normalized_error == "confirmed_snapshot_template_mismatch":
        projected["state"] = "confirmed_snapshot_template_mismatch"
        projected["headline"] = "確定snapshotが現在の施設テンプレートと一致しません。出力確認から確定し直してください"
        projected["primary_action"] = "final_confirm"
    elif normalized_error == "facility_template_unresolved":
        projected["state"] = "facility_template_unresolved"
        projected["headline"] = "施設テンプレートが未解決です。施設区分列を確認してください"
        projected["primary_action"] = "register_facility_template"
    elif normalized_error == "context_not_confirmed":
        projected["state"] = "context_not_confirmed"
        projected["headline"] = "施設と週が未確定です。Step1で施設と週を保存してください"
        projected["primary_action"] = "confirm_context"
    elif normalized_error == "legacy_ocr_evidence_not_selectable":
        projected["state"] = "legacy_ocr_evidence_not_selectable"
        projected["headline"] = "旧キャッシュ由来のOCR結果は正解にできません。OCRを再実行してください"
        projected["primary_action"] = "run_ocr"
    elif normalized_error in {"selected_ocr_required", "selected_ocr_missing"}:
        projected["state"] = normalized_error
        projected["headline"] = "選択OCRが現在の施設テンプレートと一致しません。OCRを再実行してください"
        projected["primary_action"] = "run_ocr"
    elif normalized_error in {"saved_sheet_required", "saved_sheet_missing"}:
        projected["state"] = normalized_error
        projected["headline"] = "保存済みシートがありません。Step3でシートを作成して保存してください"
        projected["primary_action"] = "edit_sheet"
    elif normalized_error == "bagging_result_required":
        projected["state"] = "bagging_result_required"
        projected["headline"] = "袋分け結果がありません。Step4で袋分けを作成してください"
        projected["primary_action"] = "run_bagging"
    elif normalized_error == "bagging_result_artifact_missing":
        projected["state"] = "bagging_result_artifact_missing"
        projected["headline"] = "袋分け成果物が見つかりません。出力確認を再作成してください"
        projected["primary_action"] = "run_bagging"
    elif normalized_error == "output_review_required":
        projected["state"] = "output_review_required"
        projected["headline"] = "出力確認がありません。Step4の出力確認を作成してください"
        projected["primary_action"] = "final_confirm"
    elif normalized_error == "output_bundle_artifact_missing":
        projected["state"] = "output_bundle_artifact_missing"
        projected["headline"] = "出力確認成果物が見つかりません。出力確認を再作成してください"
        projected["primary_action"] = "run_bagging"
    elif normalized_error == "output_bundle_materialization_missing":
        projected["state"] = "output_bundle_materialization_missing"
        projected["headline"] = "出力確認成果物に確定対象がありません。出力確認を再作成してください"
        projected["primary_action"] = "run_bagging"
    elif normalized_error == "confirmed_snapshot_required":
        projected["state"] = "confirmed_snapshot_required"
        projected["headline"] = "確定snapshotがありません。出力確認から確定し直してください"
        projected["primary_action"] = "final_confirm"
    else:
        projected["state"] = normalized_error
        projected["headline"] = normalized_error
        projected["primary_action"] = "confirm_context"
    return projected



def _workflow_state_requires_selected_ocr(state: str) -> bool:
    return state in {
        "ocr_selected",
        "sheet_saved",
        "bagging_ready",
        "output_review",
        "confirmed",
    }



def _workflow_state_requires_saved_sheet(state: str) -> bool:
    return state in {
        "sheet_saved",
        "bagging_ready",
        "output_review",
    }



def _workflow_state_requires_bagging(state: str) -> bool:
    return state in {"bagging_ready", "output_review"}



def _workflow_state_requires_output_review(state: str) -> bool:
    return state in {"output_review"}



def _workflow_lineage_error(
    session: Any,
    *,
    order: Order,
    workflow: OrderWorkflowState,
    meta_override: dict[str, Any] | None = None,
    _analysis=None,
    _read_operation=None,
) -> str | None:
    meta = meta_override if isinstance(meta_override, dict) else _workflow_meta(workflow)
    from src.services.initial_saved_import_service import get_binding
    imported = get_binding(session, order.id, template_version_id=order.template_version_id)
    if imported is not None:
        return None
    state = _canonical_workflow_v2_state(workflow, meta)
    if _workflow_template_selection_pending(workflow, meta):
        return None

    if _workflow_state_requires_selected_ocr(state) or _workflow_state_requires_saved_sheet(state):
        if not _workflow_meta_has_confirmed_context(meta):
            return "context_not_confirmed"

    template_version_id, error = _require_existing_workflow_template_version(
        session, order=order, workflow=workflow, meta=meta,
    )
    if error:
        return error

    if _workflow_state_requires_selected_ocr(state):
        if not workflow.evidence_run_id:
            return "selected_ocr_required"
        evidence = session.get(OrderOcrEvidenceRun, workflow.evidence_run_id)
        if evidence is None or evidence.order_id != order.id:
            return "selected_ocr_missing"
        selection_blocker = _evidence_selection_blocker(evidence, _analysis=_analysis, _read_operation=_read_operation)
        if selection_blocker:
            return selection_blocker
        _evidence_template_version_id, template_error = _resolve_evidence_template_version(
            evidence,
            workflow,
            meta,
            required_template_version_id=template_version_id,
        )
        if template_error:
            return template_error

    if _workflow_state_requires_saved_sheet(state):
        if not workflow.draft_id:
            return "saved_sheet_required"
        draft = _selected_draft(session, order, workflow)
        if draft is None:
            return "saved_sheet_missing"
        if template_version_id and _normalize_id(draft.template_version_id) != template_version_id:
            return "saved_sheet_template_mismatch"

    bagging_result = meta.get("bagging_result") if isinstance(meta.get("bagging_result"), dict) else None
    if _workflow_state_requires_bagging(state):
        if not bagging_result:
            if _normalize_id(meta.get("bagging_result_id")):
                return "bagging_result_artifact_missing"
            return "bagging_result_required"
        if template_version_id and _normalize_id(bagging_result.get("template_version_id")) != template_version_id:
            return "bagging_result_template_mismatch"
        if workflow.draft_id and _normalize_id(bagging_result.get("source_saved_sheet_id")) != _normalize_id(workflow.draft_id):
            return "bagging_result_source_mismatch"

    output_bundle = meta.get("output_bundle") if isinstance(meta.get("output_bundle"), dict) else None
    if _workflow_state_requires_output_review(state):
        if not output_bundle:
            if _normalize_id(meta.get("output_bundle_id")):
                return "output_bundle_artifact_missing"
            return "output_review_required"
        if template_version_id and _normalize_id(output_bundle.get("template_version_id")) != template_version_id:
            return "output_bundle_template_mismatch"
        if workflow.draft_id and _normalize_id(output_bundle.get("source_saved_sheet_id")) != _normalize_id(workflow.draft_id):
            return "output_bundle_source_mismatch"
        bagging_result_id = _normalize_id(bagging_result.get("bagging_result_id")) if isinstance(bagging_result, dict) else None
        if bagging_result_id and _normalize_id(output_bundle.get("source_bagging_result_id")) != bagging_result_id:
            return "output_bundle_source_mismatch"

    if state == "confirmed":
        confirmed_snapshot_id = workflow.confirmed_snapshot_id or _confirmed_snapshot_id_from_meta(meta)
        if not confirmed_snapshot_id:
            return "confirmed_snapshot_required"
        snapshot = session.get(OrderConfirmedSnapshot, confirmed_snapshot_id)
        if snapshot is None or snapshot.order_id != order.id:
            return "confirmed_snapshot_required"
        if (
            workflow.draft_id
            and _normalize_id(snapshot.draft_id) != _normalize_id(workflow.draft_id)
        ):
            return "confirmed_snapshot_required"
        if template_version_id and _normalize_id(snapshot.template_version_id) != template_version_id:
            return "confirmed_snapshot_template_mismatch"
        snapshot_json = snapshot.snapshot_json if isinstance(snapshot.snapshot_json, dict) else {}
        snapshot_bagging = snapshot_json.get("bagging_result")
        snapshot_output = snapshot_json.get("output_bundle")
        if not isinstance(snapshot_bagging, dict) or not isinstance(snapshot_output, dict):
            return "confirmed_snapshot_artifacts_missing"
        if order_output_artifact_service.confirmed_snapshot_artifact_payloads(
            session, snapshot, expected_order_id=order.id,
        ) is None:
            return "confirmed_snapshot_lineage_mismatch"
        if not _has_confirmed_output_lineage(meta):
            return "confirmed_snapshot_lineage_missing"
        if snapshot.bagging_result_id != _normalize_id(meta.get("bagging_result_id")) or snapshot.output_bundle_id != _normalize_id(meta.get("output_bundle_id")):
            return "confirmed_snapshot_lineage_mismatch"
        meta_confirmed_snapshot_id = _normalize_id(meta.get("confirmed_snapshot_id"))
        if meta_confirmed_snapshot_id and meta_confirmed_snapshot_id != confirmed_snapshot_id:
            return "confirmed_snapshot_lineage_mismatch"
    return None



def _serialize_workflow_checked(
    session: Any,
    *,
    order: Order,
    workflow: OrderWorkflowState,
    ocr_job: OcrJob | None = None,
    _analysis=None,
    _read_context=None,
    _read_operation=None,
) -> dict[str, Any]:
    meta = _workflow_meta_with_step4_artifacts(session, workflow)
    meta = _recover_confirmed_artifacts_from_snapshot(
        order=order,
        workflow=workflow,
        meta=meta,
        session=session,
    )
    loaded_jobs = {}
    job_binding = ocr_job_service.get_recorded_order_job_bindings(
        [order.id], read_session=session, _loaded_jobs=loaded_jobs,
        _read_context=_read_context,
    ).get(order.id) or {}
    ocr_job = loaded_jobs.get(job_binding["job_id"]) if job_binding.get("job") is not None else None
    serialized = _serialize_workflow(workflow, ocr_job=ocr_job, meta_override=meta, session=session,
                                     _analysis=_analysis, _read_operation=_read_operation)
    if job_binding.get("error"):
        serialized["ocr_job_binding_error"] = job_binding["error"]
        serialized["common_job_status"] = None
    canonical_state = _canonical_workflow_v2_state(workflow, meta)
    lineage_error = _workflow_lineage_error(session, order=order, workflow=workflow, meta_override=meta,
                                           _analysis=_analysis, _read_operation=_read_operation)
    if lineage_error:
        return _workflow_blocker_projection(serialized, lineage_error)
    serialized = _apply_canonical_workflow_state_projection(
        serialized,
        row=workflow,
        meta=meta,
        state=canonical_state,
    )
    return serialized



def _selected_draft(session, order: Order, workflow: OrderWorkflowState) -> OrderSheetDraft | None:
    """Only the workflow pointer selects a draft. Never substitute order history."""
    if not workflow.draft_id:
        return None
    draft = session.get(OrderSheetDraft, workflow.draft_id)
    return draft if draft is not None and draft.order_id == order.id else None


def _get_order_or_error(session: Any, order_id: str) -> tuple[Order | None, str | None]:
    normalized_order_id = _normalize_id(order_id)
    if not normalized_order_id:
        return None, "order_id_required"
    order = session.get(Order, normalized_order_id)
    if order is None:
        return None, "order_not_found"
    return order, None



def _get_or_create_workflow(session: Any, order_id: str) -> OrderWorkflowState:
    if lock_order_execution_input(session, order_id) is None:
        raise _WorkflowRevisionError(WORKFLOW_REVISION_CONFLICT)
    row = session.get(OrderWorkflowState, order_id)
    if row is not None:
        _assert_command_revision(row)
        _begin_initial_saved_command(session, row)
        return row
    expected_revision = _expected_workflow_revision.get()
    if expected_revision is not None and expected_revision != 0:
        raise _WorkflowRevisionError(WORKFLOW_REVISION_CONFLICT)
    row = OrderWorkflowState(
        order_id=order_id,
        revision=1,
        state="uploaded",
        headline="PDFと施設・週次を確認してください",
        primary_action="confirm_context",
        secondary_actions_json={WORKFLOW_V2_META_KEY: {}},
        blockers_json=[],
        warnings_json=[],
        confidence_band=None,
        last_transition_at=_now(),
    )
    session.add(row)
    try:
        session.flush()
    except IntegrityError as exc:
        # Only the bootstrap primary-key race maps to command conflict.
        session.rollback()
        message = str(exc).lower()
        sqlite_duplicate = "unique constraint failed: order_workflow_states.order_id" in message
        postgres_duplicate = (
            'unique constraint "order_workflow_states_pkey"' in message
            and "key (order_id)=" in message
        )
        if sqlite_duplicate or postgres_duplicate:
            raise _WorkflowRevisionError(WORKFLOW_REVISION_CONFLICT) from exc
        raise
    return row



def _get_workflow(session: Any, order_id: str) -> OrderWorkflowState | None:
    if lock_order_execution_input(session, order_id) is None:
        return None
    row = session.get(OrderWorkflowState, order_id)
    if row is not None:
        _assert_command_revision(row)
        _begin_initial_saved_command(session, row)
    return row



def _begin_initial_saved_command(session, workflow):
    from src.services.initial_saved_import_service import begin_owned_import, _owner
    if _owner(workflow.order_id) is not None:
        begin_owned_import(session, workflow.order_id, expected_revision=_workflow_revision(workflow))



def _get_workflow_readonly(session: Any, order_id: str) -> OrderWorkflowState | None:
    return session.get(OrderWorkflowState, order_id)



def _assert_command_revision(workflow: OrderWorkflowState) -> None:
    expected_revision = _expected_workflow_revision.get()
    if expected_revision is None:
        return
    if expected_revision != _workflow_revision(workflow):
        raise _WorkflowRevisionError(WORKFLOW_REVISION_CONFLICT)



def _workflow_revision(workflow: OrderWorkflowState) -> int:
    revision = getattr(workflow, "revision", None)
    if not isinstance(revision, int) or revision < 1:
        raise RuntimeError("workflow_revision_missing")
    return revision



def _require_workflow_revision(
    session: Any,
    workflow: OrderWorkflowState,
    expected_revision: int | None,
    *,
    created: bool = False,
) -> str | None:
    if expected_revision is None:
        return WORKFLOW_REVISION_REQUIRED
    if type(expected_revision) is not int or expected_revision < 0:
        return WORKFLOW_REVISION_INVALID
    actual_revision = _workflow_revision(workflow)
    if created and expected_revision == 0:
        return None
    if expected_revision != actual_revision:
        return WORKFLOW_REVISION_CONFLICT
    return None



def _finalize_workflow_mutation(
    session: Any, workflow: OrderWorkflowState, *, unchanged: bool = False,
    retired_bagging_proof: dict[str, Any] | None = None,
) -> str | None:
    meta = _workflow_meta(workflow)
    proof = retired_bagging_proof if retired_bagging_proof is not None else meta.get("bagging_input_proof")
    if isinstance(proof, dict) and (retired_bagging_proof is not None or proof.get("bagging_result_id") == meta.get("bagging_result_id")):
        captured = _restore_bagging_write_input(proof, _workflow_revision(workflow))
        pending_values = {column.key: copy.deepcopy(getattr(workflow, column.key)) for column in workflow.__table__.columns}
        if captured is not None and (workflow.evidence_run_id != captured.get("evidence_run_id") or workflow.draft_id != captured.get("draft_id")):
            session.rollback()
            return "bagging_input_conflict"
        with session.no_autoflush:
            valid = captured is not None and _get_order_service_module()._synchronous_cache_write_fence(session, workflow.order_id, captured)
        if not valid:
            session.rollback()
            return "bagging_input_conflict"
        for key, value in pending_values.items():
            setattr(workflow, key, value)
        if not unchanged and retired_bagging_proof is None:
            proof = copy.deepcopy(proof)
            proof["owned_revision"] = _workflow_revision(workflow) + 1
            meta["bagging_input_proof"] = proof
            _write_workflow_meta(workflow, meta)
    configured = session.info.get("materialization_configured_input")
    if configured is not None:
        facility_id, captured = configured
        imported_input = session.info.get("materialization_initial_saved_input")
        from src.services.initial_saved_import_service import processing_configuration_matches
        matches = (processing_configuration_matches(session, workflow.order_id, imported_input)
                   if imported_input is not None else config_service.captured_processing_config_matches(facility_id, captured))
        if not matches:
            session.rollback()
            return "materialization_configured_input_changed"
    menu_defaults = session.info.get("materialization_menu_defaults")
    if menu_defaults is not None:
        from src.services.menu import master_resolution
        facility_id, names, captured_defaults = menu_defaults
        if captured_defaults != master_resolution.resolve_menu_defaults_in_session(session, names, facility_id)[0]:
            session.rollback()
            return "materialization_menu_defaults_changed"
    if unchanged:
        # Unchanged imported commands are verified at commit against their exact
        # begin snapshot, then cleared by the existing transaction-end hook.
        return None
    workflow.revision = _workflow_revision(workflow) + 1
    try:
        session.flush()
    except StaleDataError:
        session.rollback()
        return WORKFLOW_REVISION_CONFLICT
    from src.services.initial_saved_import_service import finish_owned_import
    finish_owned_import(session, workflow.order_id, expected_revision=_workflow_revision(workflow))
    return None



def _serialize_uninitialized_workflow(order: Order) -> dict[str, Any]:
    return {
        "order_id": order.id,
        "revision": 0,
        "state": "not_initialized",
        "headline": "Step1で施設・週次を確定してください",
        "primary_action": "confirm_context",
        "selected_ocr_result_id": None,
        "saved_sheet_id": None,
        "confirmed_snapshot_id": None,
        "facility_id": None,
        "week_start": None,
        "week_end": None,
        "template_id": None,
        "template_version_id": None,
        "template_source": None,
        "expanded_cell_copy_mode": "auto",
        "context_suggestion": _order_context_suggestion(order),
        "bagging_result_id": None,
        "output_bundle_id": None,
        "ocr_job": None,
        "ocr_job_binding_error": None,
        "blockers": ["workflow_not_initialized"],
        "warnings": [],
        "updated_at": None,
        "source": "workflow_v2_projection",
    }



def _require_existing_workflow_template_version(
    session: Any,
    *,
    order: Order,
    workflow: OrderWorkflowState,
    meta: dict[str, Any],
    master: dict | None = None,
) -> tuple[str | None, str | None]:
    from src.services.initial_saved_import_service import get_binding
    from src.services.facility_master_service import get_snapshot
    if master is None:
        master = _inspection_call("facility_master_snapshot", get_snapshot).master
    imported = get_binding(session, order.id, template_version_id=order.template_version_id, master=master)
    if imported is not None:
        if imported["snapshot"]["template"] is None:
            return None, "template_version_required"
        return imported["snapshot"]["template"]["id"], None
    return _require_authored_template_version(session, order=order, workflow=workflow, meta=meta, master=master)


def _require_authored_template_version(session, *, order, workflow, meta, master):
    """Validate a normal order after excluding initial imports from this same master."""
    with session.no_autoflush:
        template_version_id, error = _workflow_template_version_identity(workflow, meta)
        if error:
            return None, error
        order_template_version_id = _normalize_id(order.template_version_id)
        if not order_template_version_id:
            return None, "template_version_required"
        if order_template_version_id != template_version_id:
            return None, "template_version_mismatch"
        facility_id = _normalize_id(order.facility_code)
        if not facility_id:
            return None, "facility_missing"
        context_facility_id = _normalize_id(meta.get("facility_id"))
        if context_facility_id and context_facility_id != facility_id:
            return None, "template_version_mismatch"
        version, error = _canonical_workflow_template_version(session, template_version_id, facility_id, master=master)
        if error:
            return None, error
        try:
            effective_date = _effective_facility_config_date_from_meta(meta, order)
        except ValueError as exc:
            return None, str(exc)
        if not facility_template_version_service.template_version_applies_on(version, effective_date):
            return None, "template_version_mismatch"
        return template_version_id, None



def _workflow_template_selection_pending(workflow: OrderWorkflowState, meta: dict[str, Any]) -> bool:
    state = _canonical_workflow_v2_state(workflow, meta)
    return not state or state in {
        "uploaded", "not_initialized", "facility_template_unresolved",
        "template_version_required", "template_version_mismatch",
    } or (state == "ocr_failed" and not _workflow_meta_has_confirmed_context(meta))



def _selected_workflow_template_error(session, order, workflow):
    meta = _workflow_meta(workflow)
    if _workflow_template_selection_pending(workflow, meta):
        return None
    _, error = _require_existing_workflow_template_version(
        session, order=order, workflow=workflow, meta=meta,
    )
    return error



def _workflow_menu_amount_resolution(session, order, workflow, *, _analysis=None, _read_operation=None):
    from src.services.initial_saved_import_service import get_binding
    from src.services.facility_master_service import get_snapshot
    master = _inspection_call("facility_master_snapshot", get_snapshot).master
    imported = get_binding(session, order.id, template_version_id=order.template_version_id, master=master)
    if imported is not None:
        return {"status": "preserved", "source": "initial_saved_import/v1", "affected_lines": []}
    if workflow is None:
        return menu_amount_resolution(order)
    meta = _workflow_meta(workflow, copy_meta=False)
    pending = _workflow_template_selection_pending(workflow, meta)
    if not pending:
        version, error = _require_authored_template_version(
            session, order=order, workflow=workflow, meta=meta, master=master,
        )
        if error:
            return {"status": "unresolved", "blocker": error, "message": error, "affected_lines": []}
    if not workflow.draft_id:
        return menu_amount_resolution(order)
    draft = _selected_draft(session, order, workflow)
    if draft is None:
        error = "saved_sheet_missing"
    else:
        # For a pending context a missing draft takes precedence over a version error.
        if pending:
            version, error = _require_authored_template_version(
                session, order=order, workflow=workflow, meta=meta, master=master,
            )
        if error is None and _normalize_id(draft.template_version_id) != version:
            error = "saved_sheet_template_mismatch"
    if error is None:
        try:
            candidate = _build_materialization_candidate_for_saved_sheet(session=session, order=order, saved_sheet=draft,
                _analysis=_analysis, _for_read_projection=True, _read_operation=_read_operation)
        except SelectedPdfReceiptError as exc:
            error = str(exc)
        else:
            if not isinstance(candidate, dict):
                error = "saved_sheet_materialization_failed"
            else:
                error = _normalize_id(candidate.get("error"))
                if not error and not candidate.get("lines"):
                    error = "draft_lines_empty"
                if not error:
                    return candidate_menu_amount_resolution(order, candidate)
    return {"status": "unresolved", "blocker": error, "message": error, "affected_lines": []}



def _workflow_read_projection(session: Any, order: Order, workflow: OrderWorkflowState | None, *, _analysis=None, _checked_workflow=None, _read_operation=None) -> dict[str, Any]:
    from src.services.canonical_ocr_artifact_service import _EvidenceAnalysis

    if _analysis is None:
        _analysis = _EvidenceAnalysis()
    with (nullcontext(_read_operation) if _read_operation is not None
          else ocr_evidence_service._EvidenceReadOperation(session)) as read_operation, retain_read_models(session):
        if _checked_workflow is not None:
            serialized = copy.deepcopy(_checked_workflow)
        elif workflow is None:
            serialized = _serialize_uninitialized_workflow(order)
        else:
            serialized = _serialize_workflow_checked(
                session, order=order, workflow=workflow, _analysis=_analysis,
                _read_context=(order, workflow),
                _read_operation=read_operation,
            )
        resolution = _workflow_menu_amount_resolution(session, order, workflow, _analysis=_analysis,
                                                      _read_operation=read_operation)
        serialized["menu_amount_resolution"] = resolution
        if resolution["status"] == "unresolved" and resolution["blocker"] not in serialized.get("blockers", []):
            serialized["blockers"] = list(serialized.get("blockers") or []) + [resolution["blocker"]]
        if not serialized.get("context_suggestion"):
            serialized["context_suggestion"] = _order_context_suggestion(order)
        return serialized



def get_workflow_readonly(order_id: str, *, identity_only: bool = False) -> tuple[dict[str, Any] | None, str | None]:
    with session_scope() as session, session.no_autoflush:
        order, error = _get_order_or_error(session, order_id)
        if error:
            return None, error
        workflow = _get_workflow_readonly(session, order.id)
        if identity_only:
            if workflow is None:
                return None, "workflow_not_initialized"
            with ocr_evidence_service._EvidenceReadOperation(session) as operation, retain_read_models(session):
                checked = _serialize_workflow_checked(
                    session, order=order, workflow=workflow, _read_context=(order, workflow),
                    _read_operation=operation,
                )
            return {key: checked.get(key) for key in ("revision", "state", "confirmed_snapshot_id")}, None
        return _workflow_read_projection(session, order, workflow), None



def _draft_record_from_saved_sheet(saved_sheet: OrderSheetDraft) -> dict[str, Any]:
    return {
        "id": saved_sheet.id,
        "order_id": saved_sheet.order_id,
        "base_evidence_run_id": saved_sheet.base_evidence_run_id,
        "base_template_resolution_id": saved_sheet.base_template_resolution_id,
        "base_menu_snapshot_id": saved_sheet.base_menu_snapshot_id,
        "draft_sheet_json": saved_sheet.draft_sheet_json if isinstance(saved_sheet.draft_sheet_json, dict) else {},
        "draft_state": str(saved_sheet.draft_state or "saved").strip() or "saved",
        "blockers_json": list(saved_sheet.blockers_json or []),
        "warnings_json": list(saved_sheet.warnings_json or []),
    }



def _build_materialization_candidate_for_saved_sheet(
    *,
    session: Any,
    order: Order,
    saved_sheet: OrderSheetDraft,
    _analysis=None,
    _for_read_projection: bool = False,
    _read_operation=None,
) -> dict[str, Any]:
    from src.services.sheet_quantity_value_service import pending_cells
    if pending_cells(saved_sheet.draft_sheet_json or {}):
        return {"error": "sheet_quantity_review_required", "lines": []}
    workflow = _get_workflow_readonly(session, order.id)
    if workflow is None:
        return {"error": "workflow_not_initialized", "lines": []}
    version, template_error = _require_existing_workflow_template_version(
        session, order=order, workflow=workflow, meta=_workflow_meta(workflow),
    )
    if template_error:
        return {"error": template_error, "lines": []}
    if _normalize_id(saved_sheet.template_version_id) != version:
        return {"error": "saved_sheet_template_mismatch", "lines": []}
    order_service_module = _get_order_service_module()
    try:
        captured = order_service_module._capture_synchronous_cache_write_input(order.id, write_session=session,
            for_materialization=True, _analysis=_analysis, _for_read_projection=_for_read_projection,
            _read_operation=_read_operation)
    except SelectedPdfReceiptError:
        raise
    except ValueError as exc:
        return {"error": str(exc), "lines": []}
    if not isinstance(captured, dict) or captured.get("draft_id") != saved_sheet.id:
        return {"error": "synchronous_input_conflict", "lines": []}
    configured = copy.deepcopy(captured["configured_input"])
    session.info["materialization_configured_input"] = (order.facility_code, copy.deepcopy(configured))
    from src.services.output import delivery
    from src.services.menu import master_resolution
    if captured.get("initial_saved_import") is not None:
        session.info["materialization_initial_saved_input"] = captured
        original_meta = {"entries": [{"date": entry["menu_date"], "daypart": entry["daypart_key"],
                                      "menu_name": entry["menu_name"], "source": "monthly_menu"}
                                     for entry in captured["physical_menu_entries"]]}
    else:
        session.info.pop("materialization_initial_saved_input", None)
        lines = captured["order_lines"] if captured.get("read_projection_only") else captured["input_versions"]["order_lines"]
        original_meta = delivery._build_ocr_menu_meta(_build_order_payload_for_outputs(order=order, lines=lines), configured["facility"], parsed_input=captured["evidence"]["payload_json"])
    names = list(dict.fromkeys(str(entry.get("menu_name") or "").strip() for entry in original_meta.get("entries", [])))
    captured["output_ocr_menu_entries"] = copy.deepcopy(original_meta.get("entries", []))
    captured["output_ocr_menu_defaults"] = master_resolution.resolve_menu_defaults_in_session(session, names, order.facility_code)[0] if names else {}
    session.info["materialization_menu_defaults"] = (order.facility_code, names, copy.deepcopy(captured["output_ocr_menu_defaults"]))
    return order_service_module._build_materialization_candidate_from_draft_record(  # noqa: SLF001
        order.id,
        draft_record=_draft_record_from_saved_sheet(saved_sheet),
        configured_input=configured,
        synchronous_write_input=captured,
        facility_id=order.facility_code,
        existing_week_code=order.week_code,
        received_at=order.received_at,
    )



def _restore_bagging_write_input(proof: object, revision: int) -> dict[str, Any] | None:
    if not isinstance(proof, dict) or proof.get("owned_revision") != revision or not isinstance(proof.get("start_input"), dict):
        return None
    captured = copy.deepcopy(proof["start_input"])
    captured["workflow_revision"] = revision
    for key in ("order_lines_updated_at", "cache_updated_at"):
        if isinstance(captured.get(key), str):
            captured[key] = datetime.fromisoformat(captured[key])
    return captured



def _build_order_payload_for_outputs(*, order: Order, lines: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "id": order.id,
        "facility": order.facility_code,
        "facility_code": order.facility_code,
        "week": order.week_code,
        "week_code": order.week_code,
        "stored_week_value": order.week_code,
        "received_at": order.received_at.isoformat() if order.received_at else None,
        "lines": lines,
    }



def _recover_confirmed_artifacts_from_snapshot(
    *,
    order: Order,
    workflow: OrderWorkflowState,
    meta: dict[str, Any],
    session: Any,
    saved_sheet: OrderSheetDraft | None = None,
) -> dict[str, Any]:
    return order_output_artifact_service.enrich_workflow_meta_with_artifacts(
        session, meta, expected_order_id=order.id,
    )
