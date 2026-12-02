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
from src.services.menu_service import MenuReadUnresolved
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


def _clear_pre_save_checks(meta: dict[str, Any]) -> None:
    meta["pre_save_checks"] = {}


def _pre_save_checks_completed(meta: dict[str, Any]) -> bool:
    checks = _workflow_pre_save_checks(meta)
    anomaly = checks.get("anomaly_review")
    sheet_review = checks.get("sheet_review")
    return bool(
        isinstance(anomaly, dict)
        and isinstance(sheet_review, dict)
        and anomaly.get("confirmed")
        and sheet_review.get("confirmed")
    )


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


def _normalize_quad_px(value: object) -> list[list[float]] | None:
    if not isinstance(value, list) or len(value) != 4:
        return None
    normalized: list[list[float]] = []
    for point in value:
        if not isinstance(point, list | tuple) or len(point) != 2:
            return None
        try:
            x = float(point[0])
            y = float(point[1])
        except (TypeError, ValueError):
            return None
        if x < 0 or y < 0:
            return None
        normalized.append([round(x, 2), round(y, 2)])
    return normalized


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


def _workflow_meta_has_resolved_template(meta: dict[str, Any]) -> bool:
    return bool(_normalize_id(meta.get("template_version_id")))


def _workflow_v2_projection_context_error(meta: dict[str, Any]) -> str | None:
    if not _workflow_meta_has_confirmed_context(meta):
        return "context_not_confirmed"
    if not _workflow_meta_has_resolved_template(meta):
        return "template_version_required"
    return None


def workflow_has_confirmed_ocr_context(workflow: dict[str, Any] | None) -> bool:
    if not isinstance(workflow, dict):
        return False
    meta = {
        "facility_id": workflow.get("facility_id"),
        "week_start": workflow.get("week_start"),
        "week_end": workflow.get("week_end"),
        "template_version_id": workflow.get("template_version_id"),
    }
    return _workflow_meta_has_confirmed_context(meta) and _workflow_meta_has_resolved_template(meta)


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


def _ocr_prerequisite_headline(error: str) -> str:
    if error in {"menu_entries_missing", "monthly_menu_object_missing", "monthly_menu_lookup_failed"}:
        return "対象週の月次メニューが未登録です。メニューを登録してからOCRを実行してください"
    if error == "monthly_menu_facility_scope_missing":
        return "対象施設の月次メニュー差分が未登録です。メニュー設定を確認してください"
    if error == "week_unresolved":
        return "週次が未確定です。Step1で週次を確定してください"
    return "OCR前提条件が未解決です。Step1の施設・週次・メニュー設定を確認してください"


def _hakodate_weekly_menu_base_sheet_error(session: Any, order: Order) -> str | None:
    try:
        order_service = _get_order_service_module()
        captured = capture_reparse_read_input(session, order)
        sheet, error = order_service._build_hakodate_weekly_menu_base_sheet(order.id, processing_read_input=captured)
    except ValueError as exc:
        return str(exc).strip() or "ocr_prerequisite_check_failed"
    except Exception:
        return "ocr_prerequisite_check_failed"
    if error:
        return str(error).strip() or "weekly_menu_sheet_missing"
    if not isinstance(sheet, dict):
        return "weekly_menu_sheet_missing"
    return None


def _is_prerequisite_failure_job(job: OcrJob | None) -> bool:
    if job is None:
        return False
    error_message = _normalize_id(job.error_message)
    metrics = job.metrics if isinstance(job.metrics, dict) else {}
    metric_error = _normalize_id(metrics.get("error"))
    haystack = f"{error_message} {metric_error}"
    if "hakodate_best_method_draft_sheet_missing" in haystack:
        return True
    return any(code in haystack for code in _OCR_PREREQUISITE_BLOCKERS)


def _refresh_ocr_prerequisite_state(
    session: Any,
    order: Order,
    row: OrderWorkflowState,
) -> str | None:
    meta = _workflow_meta(row)
    if not _workflow_meta_has_confirmed_context(meta) or not _workflow_meta_has_resolved_template(meta):
        return
    if row.primary_action not in {"run_ocr", "wait_ocr"} and row.state not in {
        "context_confirmed",
        "ocr_blocked",
        "ocr_failed",
    }:
        return
    if row.state == "ocr_running" or row.primary_action == "wait_ocr":
        return

    blocker = _hakodate_weekly_menu_base_sheet_error(session, order)
    current_blockers = [
        _normalize_id(item)
        for item in (row.blockers_json or [])
        if _normalize_id(item)
    ]
    ocr_job_id = _normalize_id(meta.get("ocr_job_id"))
    ocr_job = session.get(OcrJob, ocr_job_id) if ocr_job_id else None
    if blocker:
        row.state = "ocr_blocked"
        row.headline = _ocr_prerequisite_headline(blocker)
        row.primary_action = "run_ocr"
        row.blockers_json = [blocker]
        row.warnings_json = []
        row.last_transition_at = _now()
        return blocker

    if row.state == "ocr_blocked" or any(item in _OCR_PREREQUISITE_BLOCKERS for item in current_blockers) or (
        row.state == "ocr_failed" and _is_prerequisite_failure_job(ocr_job)
    ):
        row.state = "context_confirmed"
        row.headline = "施設・週次・テンプレートが確定しました"
        row.primary_action = "run_ocr"
        row.blockers_json = [
            item
            for item in current_blockers
            if item not in _OCR_PREREQUISITE_BLOCKERS and item != "hakodate_live_rerun_failed"
        ]
        row.warnings_json = []
        row.last_transition_at = _now()


@workflow_command
def ensure_ocr_prerequisites(order_id: str) -> tuple[dict[str, Any] | None, str | None]:
    with session_scope() as session:
        order, error = _get_order_or_error(session, order_id)
        if error:
            return None, error
        existing_workflow = _get_workflow(session, order.id)
        row = existing_workflow or _get_or_create_workflow(session, order.id)
        meta = _workflow_meta(row)
        if not _workflow_meta_has_confirmed_context(meta):
            return None, "context_not_confirmed"
        if not _workflow_meta_has_resolved_template(meta):
            _apply_template_lineage_blocker(row, "template_version_required")
            return _serialize_workflow(row), "template_version_required"
        _, template_error = _require_workflow_template_version_from_context(
            session, order=order, workflow=row, meta=meta,
        )
        if template_error:
            _apply_template_lineage_blocker(row, template_error)
            return _serialize_workflow(row), template_error
        prerequisite_error = _refresh_ocr_prerequisite_state(session, order, row)
        revision_error = _finalize_workflow_mutation(session, row)
        if revision_error:
            return _serialize_workflow(row), revision_error
        blockers = [
            _normalize_id(item)
            for item in (row.blockers_json or [])
            if _normalize_id(item)
        ]
        ocr_job_id = _normalize_id(meta.get("ocr_job_id"))
        ocr_job = session.get(OcrJob, ocr_job_id) if ocr_job_id else None
        prerequisite_blocker = prerequisite_error or next(
            (item for item in blockers if item in _OCR_PREREQUISITE_BLOCKERS),
            None,
        )
        if prerequisite_blocker:
            return _serialize_workflow(row, ocr_job=ocr_job), prerequisite_blocker
        return _serialize_workflow(row, ocr_job=ocr_job), None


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


def _require_workflow_template_version_from_context(
    session: Any,
    *,
    order: Order,
    workflow: OrderWorkflowState,
    meta: dict[str, Any],
) -> tuple[str | None, str | None]:
    from src.services.initial_saved_import_service import get_binding
    imported = get_binding(session, order.id)
    if imported is not None:
        if imported["snapshot"]["template"] is None:
            return None, "template_version_required"
        return imported["snapshot"]["template"]["id"], None
    template_version_id, identity_error = _workflow_template_version_identity(workflow, meta)
    if identity_error == "template_version_mismatch":
        return None, identity_error
    if template_version_id:
        template_version_id, error = _require_existing_workflow_template_version(
            session, order=order, workflow=workflow, meta=meta,
        )
        if error:
            return None, error
        return template_version_id, None
    if not _workflow_meta_has_confirmed_context(meta):
        return None, "context_not_confirmed"
    if not _workflow_meta_has_resolved_template(meta):
        return None, "template_version_required"
    facility_id = _normalize_id(meta.get("facility_id")) or _normalize_id(order.facility_code)
    if not facility_id:
        return None, "facility_missing"
    return None, "template_version_required"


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


def _ensure_ocr_job_lineage(
    job: OcrJob | None,
    *,
    order_id: str,
    template_version_id: str,
) -> str | None:
    if job is None:
        return "ocr_job_not_found"
    normalized_order_id = _normalize_id(order_id)
    normalized_template_version_id = _normalize_id(template_version_id)
    if not normalized_template_version_id:
        return "template_version_required"
    job_order_id = _normalize_id(job.order_id)
    if job_order_id and job_order_id != normalized_order_id:
        return "ocr_job_order_mismatch"
    job_template_version_id = _normalize_id(job.template_version_id)
    if job_template_version_id and job_template_version_id != normalized_template_version_id:
        return "template_version_mismatch"
    job.order_id = normalized_order_id
    job.template_version_id = normalized_template_version_id
    return None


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


def _apply_template_lineage_blocker(
    workflow: OrderWorkflowState, error: str | None, *, invalidate_sources: bool = True,
) -> None:
    normalized_error = _normalize_id(error)
    if not normalized_error:
        return
    if normalized_error == "facility_template_unresolved":
        workflow.state = "facility_template_unresolved"
        workflow.headline = "施設テンプレートが未登録または無効です"
        workflow.primary_action = "register_facility_template"
    elif normalized_error == "template_version_required":
        workflow.state = "template_version_required"
        workflow.headline = "施設テンプレートの版が未確定です。Step1で施設テンプレートを確定してください"
        workflow.primary_action = "confirm_context"
    elif normalized_error == "template_version_mismatch":
        workflow.state = "template_version_mismatch"
        workflow.headline = "施設テンプレートが変更されています。OCRを再実行してください"
        workflow.primary_action = "run_ocr"
    elif normalized_error == "ocr_job_not_found":
        workflow.state = "ocr_job_not_found"
        workflow.headline = "OCRジョブが見つかりません。Step1から再実行してください"
        workflow.primary_action = "run_ocr"
    elif normalized_error == "ocr_job_order_mismatch":
        workflow.state = "ocr_job_order_mismatch"
        workflow.headline = "OCRジョブの注文紐づけが一致しません。Step1から再実行してください"
        workflow.primary_action = "run_ocr"
    elif normalized_error == "legacy_ocr_evidence_not_selectable":
        workflow.state = "legacy_ocr_evidence_not_selectable"
        workflow.headline = "旧キャッシュ由来のOCR結果は正解にできません。OCRを再実行してください"
        workflow.primary_action = "run_ocr"
    elif normalized_error == "facility_template_ambiguous":
        workflow.state = "facility_template_ambiguous"
        workflow.headline = "施設テンプレートが複数有効です。管理画面で一つに確定してください"
        workflow.primary_action = "register_facility_template"
    else:
        workflow.state = normalized_error
        workflow.headline = normalized_error
        workflow.primary_action = "confirm_context"
    if invalidate_sources:
        workflow.evidence_run_id = None
        workflow.draft_id = None
        workflow.confirmed_snapshot_id = None
    workflow.blockers_json = [normalized_error]
    workflow.warnings_json = []
    workflow.last_transition_at = _now()


def _finalize_workflow_blocker(
    session: Any,
    workflow: OrderWorkflowState,
    blocker: str,
) -> str | None:
    """Persist a canonical blocker transition with its own CAS revision."""
    _apply_template_lineage_blocker(workflow, blocker)
    _write_workflow_meta(workflow, _workflow_meta(workflow))
    return _finalize_workflow_mutation(session, workflow)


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


def _canonical_workflow_v2_state(row: OrderWorkflowState, meta: dict[str, Any] | None = None) -> str:
    state = _normalize_id(row.state)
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


def _workflow_has_downstream_lineage(row: OrderWorkflowState) -> bool:
    meta = _workflow_meta(row)
    return bool(
        row.evidence_run_id
        or row.draft_id
        or row.confirmed_snapshot_id
        or _normalize_id(meta.get("latest_ocr_result_id"))
        or _normalize_id(meta.get("bagging_result_id"))
        or _normalize_id(meta.get("output_bundle_id"))
        or isinstance(meta.get("bagging_result"), dict)
        or isinstance(meta.get("output_bundle"), dict)
    )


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
        draft = session.get(OrderSheetDraft, workflow.draft_id)
        if draft is None or draft.order_id != order.id:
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
        from src.services import menu_service
        facility_id, names, captured_defaults = menu_defaults
        if captured_defaults != menu_service.resolve_menu_defaults_in_session(session, names, facility_id)[0]:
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
    imported = get_binding(session, order.id, template_version_id=order.template_version_id)
    if imported is not None:
        return {"status": "preserved", "source": "initial_saved_import/v1", "affected_lines": []}
    if workflow is None:
        return menu_amount_resolution(order)
    template_error = _selected_workflow_template_error(session, order, workflow)
    if template_error:
        return {"status": "unresolved", "blocker": template_error, "message": template_error, "affected_lines": []}
    if not workflow.draft_id:
        return menu_amount_resolution(order)
    draft = session.get(OrderSheetDraft, workflow.draft_id)
    error = None
    if draft is None or draft.order_id != order.id:
        error = "saved_sheet_missing"
    else:
        version, error = _require_existing_workflow_template_version(
            session, order=order, workflow=workflow, meta=_workflow_meta(workflow),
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


def get_workflow_readonly(order_id: str) -> tuple[dict[str, Any] | None, str | None]:
    with session_scope() as session, session.no_autoflush:
        order, error = _get_order_or_error(session, order_id)
        if error:
            return None, error
        return _workflow_read_projection(session, order, _get_workflow_readonly(session, order.id)), None


def get_workflow(order_id: str) -> tuple[dict[str, Any] | None, str | None]:
    return get_workflow_readonly(order_id)


def get_ocr_progress(order_id: str) -> tuple[dict[str, Any] | None, str | None]:
    """Return only the recorded OCR job identity and progress for one workflow."""
    with session_scope() as session, session.no_autoflush:
        order, error = _get_order_or_error(session, order_id)
        if error:
            return None, error
        workflow = _get_workflow_readonly(session, order.id)
        if workflow is None:
            return {
                "order_id": order.id,
                "workflow_revision": 0,
                "state": "not_initialized",
                "ocr_job": None,
                "common_job_status": None,
                "validation_state": "references_only",
            }, None
        from src.services.workflow_display_read_service import _job_summary
        job, error, common = _job_summary(session, order, workflow, _workflow_meta(workflow, copy_meta=False))
        if error:
            return None, error
        if job is not None and common is None:
            return None, "ocr_job_ownership_mismatch"
        return {
            "order_id": order.id,
            "workflow_revision": _workflow_revision(workflow),
            "state": workflow.state,
            "ocr_job": job,
            "common_job_status": common,
            "validation_state": "references_only",
        }, None


def get_quad_review(order_id: str, *, document_id: str | None = None) -> tuple[dict[str, Any] | None, str | None]:
    with session_scope() as session:
        order, error = _get_order_or_error(session, order_id)
        if error:
            return None, error
        workflow = _get_workflow_readonly(session, order.id)
        if workflow is None:
            return None, "workflow_not_initialized"
        meta = _workflow_meta(workflow)
        document_uri = _normalize_id(order.document_uri)
        ocr_job_id = _normalize_id(meta.get("ocr_job_id"))
        ocr_job = session.get(OcrJob, ocr_job_id) if ocr_job_id else None
        serialized_ocr_job = _serialize_ocr_job(ocr_job)
        saved_override = meta.get("quad_override") if isinstance(meta.get("quad_override"), dict) else None
        saved_override_error = None
        try:
            document_uri, selection = _get_order_service_module()._resolve_order_document_selection(session, order, document_id)
            if selection.get("error"):
                return None, selection["error"]
            selected_version = selection.get("selected_version_input")
            pdf_receipt = capture_selected_pdf_receipt(session, order, selected_version)
            start_input = capture_reparse_read_input(session, order)
            geometry_digest = _get_order_service_module().geometry_source_digest(pdf_receipt, start_input["configured_input"], {key: start_input["order"].get(key) for key in ("facility_code", "week_code")}, physical_entries=start_input["physical_menu_entries"])
            if saved_override is not None:
                try:
                    _get_order_service_module()._normalize_operator_quad_override(saved_override, selected_pdf_receipt=pdf_receipt, configured_input=start_input["configured_input"], order_input_identity={key: start_input["order"].get(key) for key in ("facility_code", "week_code")}, session=session)
                except ValueError:
                    saved_override = None
                    saved_override_error = "quad_source_input_changed"
        except ValueError as exc:
            return None, str(exc)
    if not document_uri:
        return None, "document_missing"

    try:
        from src.services.storage_service import load_selected_pdf_bytes
        pdf_bytes = load_selected_pdf_bytes(document_uri, pdf_receipt)
    except Exception as exc:  # noqa: BLE001
        return {
            "order_id": order_id,
            "error": "document_load_failed",
            "error_detail": str(exc),
        }, None

    from src.services.hakodate_fixed_quad_registration_service import (
        estimate_edge_locked_quad_from_pdf,
        render_pdf_page_to_bgr,
    )

    render_width = HAKODATE_LIVE_RENDER_WIDTH
    with tempfile.TemporaryDirectory(prefix="sawa_quad_review_") as tmp_dir:
        pdf_path = Path(tmp_dir) / f"{order_id}.pdf"
        pdf_path.write_bytes(pdf_bytes)
        selected_page = _get_order_service_module()._authored_geometry_page(start_input["configured_input"])
        estimate = estimate_edge_locked_quad_from_pdf(pdf_path, render_width=render_width, page=selected_page)
        image_bgr = render_pdf_page_to_bgr(str(pdf_path), width=render_width, page=selected_page)
    try:
        import cv2  # type: ignore

        ok, encoded = cv2.imencode(".png", image_bgr)
        image_png_base64 = base64.b64encode(encoded.tobytes()).decode("ascii") if ok else None
    except Exception as exc:  # noqa: BLE001
        image_png_base64 = None
        estimate = {
            **estimate,
            "render_warning": f"preview_encode_failed:{exc}",
        }

    return {
        "order_id": order_id,
        "status": "ready",
        "source_receipt": {
            "geometry_source_digest": geometry_digest,
            "physical_menu_entries": copy.deepcopy(start_input["physical_menu_entries"]),
            "selected_pdf_receipt": pdf_receipt,
            "selected_version_input": json.loads(json.dumps(selected_version, default=lambda value: value.isoformat())),
            "input_digest": _stable_json_hash(start_input),
            "configured_input_digest": _stable_json_hash(start_input["configured_input"]),
            "order_input_identity": {key: start_input["order"].get(key) for key in ("facility_code", "week_code")},
            "workflow_revision": start_input["workflow_revision"],
            "suggested_quad_px": _normalize_quad_px(estimate.get("refined_quad_px")),
        },
        "image_png_base64": image_png_base64,
        "image_size": estimate.get("image_size"),
        "estimate": estimate,
        "suggested_quad_px": _normalize_quad_px(estimate.get("refined_quad_px")),
        "saved_override": saved_override,
        "saved_override_error": saved_override_error,
        "ocr_job": serialized_ocr_job,
        "tolerance_policy": {
            "hit_rate_min": 0.78,
            "mean_abs_offset_px_ok_max": 4.5,
            "mean_abs_offset_px_hard_ng": 8.0,
            "gap_max_px_est_max": 140,
            "max_abs_offset_px_borderline_max": 24,
        },
        "coordinate_space": {"mode": "render_width", "width": render_width},
        "source": "workflow_v2_quad_review",
    }, None


@workflow_command
def save_quad_review_decision(
    order_id: str,
    *,
    decision: str,
    quad_px: object,
    source_receipt: dict[str, Any] | None = None,
    rotation_degrees: int = 0,
) -> tuple[dict[str, Any] | None, str | None]:
    if type(rotation_degrees) is not int or rotation_degrees not in (0, 180):
        return None, "quad_rotation_invalid"
    normalized_decision = _normalize_id(decision).lower()
    if normalized_decision not in {"approved_estimate", "manual_override"}:
        return None, "quad_decision_invalid"
    normalized_quad = _normalize_quad_px(quad_px)
    if normalized_quad is None:
        return None, "quad_px_invalid"
    if not isinstance(source_receipt, dict):
        return None, "quad_source_receipt_required"
    with session_scope() as session:
        order, error = _get_order_or_error(session, order_id)
        if error:
            return None, error
        workflow = _get_workflow(session, order.id)
        if workflow is None:
            return None, "workflow_not_initialized"
        if source_receipt.get("workflow_revision") != _workflow_revision(workflow):
            return None, WORKFLOW_REVISION_CONFLICT
        try:
            current_input = capture_reparse_read_input(session, order)
            if source_receipt.get("input_digest") != _stable_json_hash(current_input):
                return None, "quad_source_input_changed"
            if source_receipt.get("configured_input_digest") != _stable_json_hash(current_input["configured_input"]):
                return None, "quad_source_input_changed"
            if source_receipt.get("order_input_identity") != {key: current_input["order"].get(key) for key in ("facility_code", "week_code")}:
                return None, "quad_source_input_changed"
            selected = source_receipt.get("selected_version_input")
            if selected is not None and not lock_selected_version_input(session, order.id, selected):
                return None, "quad_source_input_changed"
            if source_receipt.get("selected_pdf_receipt") != capture_selected_pdf_receipt(session, order, selected):
                return None, "quad_source_input_changed"
            if not verify_selected_pdf_receipt(session, source_receipt.get("selected_pdf_receipt")):
                return None, "quad_source_input_changed"
            _get_order_service_module()._validate_geometry_source(source_receipt, source_receipt["selected_pdf_receipt"], current_input["configured_input"], source_receipt["order_input_identity"], session=session)
        except ValueError as exc:
            return None, str(exc)
        if normalized_decision == "approved_estimate" and normalized_quad != source_receipt.get("suggested_quad_px"):
            return None, "quad_estimate_mismatch"
        meta = _workflow_meta(workflow)
        source = "operator_approved_estimate" if normalized_decision == "approved_estimate" else "operator_manual"
        replacement = {
            # Map raw bottom corners to template top corners; the PDF stays intact.
            "quad_px": normalized_quad[2:] + normalized_quad[:2] if rotation_degrees == 180 else normalized_quad,
            "rotation_degrees": rotation_degrees,
            "quad_source": source,
            "decision": normalized_decision,
            "coordinate_space": {"mode": "render_width", "width": HAKODATE_LIVE_RENDER_WIDTH},
            "created_at": _now().isoformat(),
            "source_receipt": copy.deepcopy(source_receipt),
        }
        had_recognition_override = isinstance(meta.get("recognition_override"), dict)
        try:
            _save_geometry_override(meta, kind="quad", replacement=replacement)
        except ValueError as exc:
            return None, str(exc)
        meta["latest_ocr_error"] = None
        _write_workflow_meta(workflow, meta)
        if had_recognition_override or (workflow.state == "ocr_failed" and "quad_estimation_failed" in (workflow.blockers_json or [])):
            workflow.state = "context_confirmed"
            workflow.headline = "4点補正を保存しました。OCRを再実行できます"
            workflow.primary_action = "run_ocr"
            workflow.blockers_json = []
            workflow.warnings_json = []
            workflow.last_transition_at = _now()
        ocr_job_id = _normalize_id(meta.get("ocr_job_id"))
        ocr_job = session.get(OcrJob, ocr_job_id) if ocr_job_id else None
        revision_error = _finalize_workflow_mutation(session, workflow)
        if revision_error:
            return _serialize_workflow(workflow, ocr_job=ocr_job), revision_error
        return _serialize_workflow(workflow, ocr_job=ocr_job), None


def _axis_source_receipt(session, order, workflow, document_id=None):
    service = _get_order_service_module()
    uri, selection = service._resolve_order_document_selection(session, order, document_id)
    if selection.get("error"):
        raise ValueError(selection["error"])
    selected = selection.get("selected_version_input")
    captured = capture_reparse_read_input(session, order)
    receipt = {"selected_pdf_receipt": capture_selected_pdf_receipt(session, order, selected), "selected_version_input": json.loads(json.dumps(selected, default=lambda value: value.isoformat())), "input_digest": _stable_json_hash(captured), "configured_input_digest": _stable_json_hash(captured["configured_input"]), "order_input_identity": {key: captured["order"].get(key) for key in ("facility_code", "week_code")}, "workflow_revision": _workflow_revision(workflow)}
    receipt["physical_menu_entries"] = copy.deepcopy(captured["physical_menu_entries"])
    receipt["geometry_source_digest"] = service.geometry_source_digest(receipt["selected_pdf_receipt"], captured["configured_input"], receipt["order_input_identity"], physical_entries=captured["physical_menu_entries"])
    return receipt, captured


def _geometry_override_signature(kind: str, override: dict[str, Any] | None) -> dict[str, Any] | None:
    """Compare authored geometry and its canonical inputs, excluding save versions."""
    if not isinstance(override, dict):
        return None
    fields_by_kind = {
        "quad": ("quad_px", "coordinate_space"),
        "header_axis": ("corrected_xs", "coordinate_space"),
        "row_axis": ("corrected_ys", "body_day_boundary_indexes", "day_labels", "coordinate_space"),
    }
    fields = fields_by_kind.get(kind)
    if fields is None:
        raise ValueError("geometry_override_kind_invalid")
    receipt = override.get("source_receipt")
    source_fields = (
        "geometry_source_digest", "selected_pdf_receipt", "order_input_identity",
        "configured_input_digest", "physical_menu_entries",
    )
    source_identity = (
        {field: copy.deepcopy(receipt.get(field)) for field in source_fields}
        if isinstance(receipt, dict) else None
    )
    return {
        "kind": kind,
        **{field: copy.deepcopy(override.get(field)) for field in fields},
        "source_identity": source_identity,
    }


def _validate_recognition_override_archive(meta: dict[str, Any]) -> list:
    archive = meta.get("invalidated_recognition_overrides", [])
    if not isinstance(archive, list) or any(
        not isinstance(entry, dict)
        or not isinstance(entry.get("recognition_override"), dict)
        or entry.get("reason") != "recognition_checkpoint_geometry_changed"
        or entry.get("geometry_kind") not in {"quad", "header_axis", "row_axis"}
        or not isinstance(entry.get("invalidated_at"), str)
        or not entry["invalidated_at"].strip()
        for entry in archive
    ):
        raise ValueError("recognition_override_archive_invalid")
    return archive


def _invalidate_recognition_checkpoint_for_geometry_change(
    meta: dict[str, Any], *, kind: str, replacement: dict[str, Any],
) -> bool:
    """Expire a checkpoint only when its authored geometry actually changes."""
    archive = _validate_recognition_override_archive(meta)
    meta_key = {"quad": "quad_override", "header_axis": "header_axis_override", "row_axis": "row_axis_override"}[kind]
    if _geometry_override_signature(kind, meta.get(meta_key)) == _geometry_override_signature(kind, replacement):
        return False
    recognition_override = meta.get("recognition_override")
    if not isinstance(recognition_override, dict):
        return False
    meta["invalidated_recognition_overrides"] = archive
    archive.append({
        "recognition_override": copy.deepcopy(recognition_override),
        "reason": "recognition_checkpoint_geometry_changed",
        "geometry_kind": kind,
        "invalidated_at": _now().isoformat(),
    })
    meta.pop("recognition_override", None)
    meta["recognition_override_invalidation"] = {
        "reason": "recognition_checkpoint_geometry_changed",
        "geometry_kind": kind,
        "invalidated_at": _now().isoformat(),
    }
    return True


def _save_geometry_override(meta: dict[str, Any], *, kind: str, replacement: dict[str, Any]) -> None:
    _invalidate_recognition_checkpoint_for_geometry_change(meta, kind=kind, replacement=replacement)
    key = f"{kind}_override"
    # Checkpoints hash the whole dictionary, including receipt and creation time.
    if _geometry_override_signature(kind, meta.get(key)) != _geometry_override_signature(kind, replacement):
        meta[key] = copy.deepcopy(replacement)


def _validate_axis_receipt(session, order, workflow, source_receipt):
    if not isinstance(source_receipt, dict):
        return "axis_source_receipt_required"
    if source_receipt.get("workflow_revision") != _workflow_revision(workflow):
        return WORKFLOW_REVISION_CONFLICT
    current = capture_reparse_read_input(session, order)
    if source_receipt.get("input_digest") != _stable_json_hash(current) or source_receipt.get("configured_input_digest") != _stable_json_hash(current["configured_input"]):
        return "axis_source_input_changed"
    selected = source_receipt.get("selected_version_input")
    if selected is not None and not lock_selected_version_input(session, order.id, selected):
        return "axis_source_input_changed"
    if source_receipt.get("order_input_identity") != {key: current["order"].get(key) for key in ("facility_code", "week_code")} or source_receipt.get("selected_pdf_receipt") != capture_selected_pdf_receipt(session, order, selected) or not verify_selected_pdf_receipt(session, source_receipt.get("selected_pdf_receipt")):
        return "axis_source_input_changed"
    try:
        _get_order_service_module()._validate_geometry_source(source_receipt, source_receipt["selected_pdf_receipt"], current["configured_input"], source_receipt["order_input_identity"], session=session)
    except ValueError as exc:
        return str(exc)
    return None


def get_header_axis_review(order_id: str, *, document_id: str | None = None) -> tuple[dict[str, Any] | None, str | None]:
    with session_scope() as session:
        order, error = _get_order_or_error(session, order_id)
        if error:
            return None, error
        workflow = _get_workflow_readonly(session, order.id)
        if workflow is None:
            return None, "workflow_not_initialized"
        try:
            receipt, captured = _axis_source_receipt(session, order, workflow, document_id)
        except ValueError as exc:
            return None, str(exc)
    try:
        result = _get_order_service_module().build_hakodate_header_axis_review(order_id, source_receipt=receipt, start_input=captured)
        result["source_receipt"] = receipt
        return result, None
    except ValueError as exc:
        from src.services.ocr_row_recovery_service import failure_details
        details = failure_details(str(exc))
        if details and details["recovery_action"] == "review_or_edit_quad":
            return {"order_id": order_id, "status": "needs_correction", "source_receipt": receipt,
                    "error_detail": str(exc), "prerequisite_action": details["recovery_action"],
                    "guidance": {"message": details["error_user_message"]}}, None
        return None, str(exc)
    except Exception as exc:  # noqa: BLE001
        return {
            "order_id": order_id,
            "status": "error",
            "error": "header_axis_review_failed",
            "error_detail": str(exc),
        }, None


@workflow_command
def save_header_axis_review_decision(
    order_id: str,
    *,
    corrected_xs: object,
    coordinate_space: object,
    source_receipt: dict | None = None,
) -> tuple[dict[str, Any] | None, str | None]:
    if not isinstance(source_receipt, dict):
        return None, "axis_source_receipt_required"
    if not isinstance(corrected_xs, list) or len(corrected_xs) < 2:
        return None, "header_axis_xs_invalid"
    if not isinstance(coordinate_space, dict):
        return None, "header_axis_coordinate_space_invalid"
    try:
        width = int(coordinate_space.get("width"))
        height = int(coordinate_space.get("height"))
    except (TypeError, ValueError):
        return None, "header_axis_coordinate_space_invalid"
    normalized_xs: list[float] = []
    for raw in corrected_xs:
        try:
            x = float(raw)
        except (TypeError, ValueError):
            return None, "header_axis_xs_invalid"
        if not math.isfinite(x) or x < 0 or x > float(width):
            return None, "header_axis_xs_invalid"
        normalized_xs.append(x)
    if any(b <= a for a, b in zip(normalized_xs, normalized_xs[1:])):
        return None, "header_axis_xs_not_monotonic"
    with session_scope() as session:
        order, error = _get_order_or_error(session, order_id)
        if error:
            return None, error
        workflow = _get_or_create_workflow(session, order.id)
        receipt_error = _validate_axis_receipt(session, order, workflow, source_receipt)
        if receipt_error:
            return None, receipt_error
        meta = _workflow_meta(workflow)
        replacement = {
            "source_receipt": copy.deepcopy(source_receipt),
            "corrected_xs": normalized_xs,
            "coordinate_space": {"mode": "template_canvas", "width": width, "height": height},
            "source": "operator_header_axis_override",
            "created_at": _now().isoformat(),
        }
        try:
            _save_geometry_override(meta, kind="header_axis", replacement=replacement)
        except ValueError as exc:
            return None, str(exc)
        meta["latest_ocr_error"] = None
        _write_workflow_meta(workflow, meta)
        workflow.state = "context_confirmed"
        workflow.headline = "ヘッダー交点補正を保存しました。OCRを再実行できます"
        workflow.primary_action = "run_ocr"
        workflow.blockers_json = []
        workflow.warnings_json = []
        workflow.last_transition_at = _now()
        ocr_job_id = _normalize_id(meta.get("ocr_job_id"))
        ocr_job = session.get(OcrJob, ocr_job_id) if ocr_job_id else None
        revision_error = _finalize_workflow_mutation(session, workflow)
        if revision_error:
            return _serialize_workflow(workflow, ocr_job=ocr_job), revision_error
        return _serialize_workflow(workflow, ocr_job=ocr_job), None


def get_row_axis_review(order_id: str, *, document_id: str | None = None) -> tuple[dict[str, Any] | None, str | None]:
    with session_scope() as session:
        order, error = _get_order_or_error(session, order_id)
        if error:
            return None, error
        workflow = _get_workflow_readonly(session, order.id)
        if workflow is None:
            return None, "workflow_not_initialized"
        try:
            receipt, captured = _axis_source_receipt(session, order, workflow, document_id)
        except ValueError as exc:
            return None, str(exc)
    try:
        result = _get_order_service_module().build_hakodate_row_axis_review(order_id, source_receipt=receipt, start_input=captured)
        result["source_receipt"] = receipt
        return result, None
    except ValueError as exc:
        from src.services.ocr_row_recovery_service import failure_details
        details = failure_details(str(exc))
        if details and details["recovery_action"] == "review_or_edit_quad":
            return {"order_id": order_id, "status": "needs_correction", "source_receipt": receipt,
                    "error_detail": str(exc), "prerequisite_action": details["recovery_action"],
                    "guidance": {"message": details["error_user_message"]}}, None
        return None, str(exc)
    except Exception as exc:  # noqa: BLE001
        return {
            "order_id": order_id,
            "status": "error",
            "error": "row_axis_review_failed",
            "error_detail": str(exc),
        }, None


@workflow_command
def save_row_axis_review_decision(
    order_id: str,
    *,
    corrected_ys: object,
    coordinate_space: object,
    source_receipt: dict | None = None,
    body_day_boundary_indexes: object = None,
    day_labels: object = None,
) -> tuple[dict[str, Any] | None, str | None]:
    if not isinstance(source_receipt, dict):
        return None, "axis_source_receipt_required"
    from src.services import ocr_row_recovery_service as recovery
    authored = {"corrected_ys": corrected_ys, "coordinate_space": coordinate_space,
                "body_day_boundary_indexes": body_day_boundary_indexes, "day_labels": day_labels}
    try:
        recovery.coordinates(authored)
    except ValueError as exc:
        return None, str(exc)
    review, review_error = get_row_axis_review(
        order_id, document_id=(source_receipt.get("selected_pdf_receipt") or {}).get("document_id")
    )
    if review_error or not review or not review.get("calendar_days"):
        return None, review_error or "row_axis_calendar_source_unresolved"
    if coordinate_space != review.get("coordinate_space"):
        return None, "row_axis_canvas_changed"
    try:
        recovery.validate_days(authored, days=review["calendar_days"],
                               body_count=len(corrected_ys) - review["header_band_count"] - 1)
    except ValueError as exc:
        return None, str(exc)
    if not isinstance(corrected_ys, list) or len(corrected_ys) < 2:
        return None, "row_axis_ys_invalid"
    if not isinstance(coordinate_space, dict):
        return None, "row_axis_coordinate_space_invalid"
    try:
        width = int(coordinate_space.get("width"))
        height = int(coordinate_space.get("height"))
    except (TypeError, ValueError):
        return None, "row_axis_coordinate_space_invalid"
    normalized_ys: list[float] = []
    for raw in corrected_ys:
        try:
            y = float(raw)
        except (TypeError, ValueError):
            return None, "row_axis_ys_invalid"
        if y < 0 or y > float(height):
            return None, "row_axis_ys_invalid"
        normalized_ys.append(y)
    if any(b <= a for a, b in zip(normalized_ys, normalized_ys[1:])):
        return None, "row_axis_ys_not_monotonic"
    with session_scope() as session:
        order, error = _get_order_or_error(session, order_id)
        if error:
            return None, error
        workflow = _get_or_create_workflow(session, order.id)
        receipt_error = _validate_axis_receipt(session, order, workflow, source_receipt)
        if receipt_error:
            return None, receipt_error
        meta = _workflow_meta(workflow)
        replacement = {
            "source_receipt": copy.deepcopy(source_receipt),
            "corrected_ys": normalized_ys,
            "body_day_boundary_indexes": copy.deepcopy(body_day_boundary_indexes),
            "day_labels": copy.deepcopy(day_labels),
            "coordinate_space": {"mode": "template_canvas", "width": width, "height": height,
                "ruling_slant_version": review.get("coordinate_space", {}).get("ruling_slant_version")},
            "source": "operator_row_axis_override",
            "created_at": _now().isoformat(),
        }
        try:
            _save_geometry_override(meta, kind="row_axis", replacement=replacement)
        except ValueError as exc:
            return None, str(exc)
        meta["latest_ocr_error"] = None
        _write_workflow_meta(workflow, meta)
        workflow.state = "context_confirmed"
        workflow.headline = "行推定補正を保存しました。OCRを再実行できます"
        workflow.primary_action = "run_ocr"
        workflow.blockers_json = []
        workflow.warnings_json = []
        workflow.last_transition_at = _now()
        ocr_job_id = _normalize_id(meta.get("ocr_job_id"))
        ocr_job = session.get(OcrJob, ocr_job_id) if ocr_job_id else None
        revision_error = _finalize_workflow_mutation(session, workflow)
        if revision_error:
            return _serialize_workflow(workflow, ocr_job=ocr_job), revision_error
        return _serialize_workflow(workflow, ocr_job=ocr_job), None


@workflow_command
def record_context_suggestion(
    *,
    order_id: str,
    suggestion: dict[str, Any],
) -> tuple[dict[str, Any] | None, str | None]:
    normalized = _normalize_context_suggestion(suggestion)
    if normalized is None:
        return None, "context_suggestion_empty"
    with session_scope() as session:
        order, error = _get_order_or_error(session, order_id)
        if error:
            return None, error
        execution = current_nonworkflow_execution()
        if execution is not None and not lock_actual_write_ownership(
            session, job_id=execution.get("job_id"), order_id=order.id,
            workflow_attempt_id=None, expected_workflow_revision=None,
        ):
            return None, "ocr_execution_owner_changed"
        row = _get_or_create_workflow(session, order.id)
        meta = _workflow_meta(row)
        meta["context_suggestion"] = normalized
        _write_workflow_meta(row, meta)
        if row.state in {"uploaded", "", None}:
            row.state = "uploaded"
            row.headline = "PDFから施設・週次候補を推定しました。確認して確定してください"
            row.primary_action = "confirm_context"
            row.last_transition_at = _now()
        ocr_job_id = _normalize_id(meta.get("ocr_job_id"))
        ocr_job = session.get(OcrJob, ocr_job_id) if ocr_job_id else None
        revision_error = _finalize_workflow_mutation(session, row)
        if revision_error:
            return _serialize_workflow(row, ocr_job=ocr_job), revision_error
        if execution is not None:
            advance_nonworkflow_order_input(session, execution, order)
        return _serialize_workflow(row, ocr_job=ocr_job), None


def _apply_context_selection(session, order, row, template_version, facility_id, week_start, week_end):
    current_meta = _workflow_meta(row)
    expanded = _normalize_expanded_cell_copy_mode(current_meta.get("expanded_cell_copy_mode"))
    order.facility_code = facility_id
    order.week_code = _format_week_code_from_range(week_start, week_end)
    row.state = "context_confirmed"
    row.headline = "施設・週次・テンプレートが確定しました"
    row.primary_action = "run_ocr"
    row.template_version_id = template_version.id
    row.evidence_run_id = None
    row.draft_id = None
    row.confirmed_snapshot_id = None
    order.template_version_id = template_version.id
    row.blockers_json = []
    row.warnings_json = []
    row.last_transition_at = _now()
    _write_workflow_meta(row, {
        "facility_id": facility_id, "week_start": week_start, "week_end": week_end,
        "week_code": order.week_code, "effective_facility_config_date": week_start,
        "template_id": _normalize_id(template_version.template_id) or None,
        "template_version_id": template_version.id, "template_version_digest": template_version.template_digest,
        "template_source": "facility_template_version", "expanded_cell_copy_mode": expanded,
        "bagging_result_id": None, "output_bundle_id": None,
    })
    return _finalize_workflow_mutation(session, row)


def _ingest_has_selected_downstream(row, meta):
    return bool(row.evidence_run_id or row.draft_id or row.confirmed_snapshot_id
        or any(meta.get(key) for key in ("bagging_result_id", "output_bundle_id", "bagging_result", "output_bundle")))


def initialize_ingest_context(session, order, selection, job_id):
    """Apply the operator's recorded JSON selection before the OCR snapshot."""
    from src.services.ingest_facility_selection_service import require_order_selection
    from src.services.ingest_job_service import current_ingest_lease, lock_ingest_lease
    from src.services.sheet_week_service import parse_sheet_week_value
    lease = current_ingest_lease()
    if not isinstance(lease, dict) or not lock_ingest_lease(session, lease):
        raise ValueError("ingest_attempt_changed")
    if lease.get("payload", {}).get("intake_protocol") != "native_ingest_v2":
        raise ValueError("intake_protocol_mismatch")
    if lock_order_execution_input(session, order.id) is None:
        raise ValueError("ingest_context_owner_changed")
    require_order_selection(session, order, selection)
    job = session.get(OcrJob, job_id, populate_existing=True, with_for_update=True)
    from src.models.document import OrderDocument
    document = session.get(OrderDocument, order.current_document_id)
    if (job is None or job.order_id not in (None, order.id)
            or (job.metrics or {}).get("ingest_lease") != lease
            or job.status != "running"
            or document is None or document.source_email_id != lease["id"]
            or document.storage_uri != job.input_reference
            or job.order_document_id not in (None, document.id)
            or (job.metrics or {}).get("ingest_ocr_mode") != "hakodate"
            or (job.metrics or {}).get("workflow_attempt_id") is not None):
        raise ValueError("ingest_context_job_changed")
    job.order_id = order.id
    job.order_document_id = document.id
    _, start, end = parse_sheet_week_value(order.week_code)
    version = session.get(FacilityTemplateVersion, order.template_version_id)
    if version is None:
        raise ValueError("ingest_order_facility_projection_missing")
    if not facility_template_version_service.template_version_applies_on(version, start):
        raise ValueError("ingest_context_template_period_mismatch")
    row = _get_workflow_readonly(session, order.id)
    meta = _workflow_meta(row) if row is not None else {}
    original_meta = copy.deepcopy(meta)
    if row is not None and _workflow_meta_has_confirmed_context(meta):
        if (meta.get("facility_id") != order.facility_code or meta.get("week_code") != order.week_code
                or row.template_version_id != order.template_version_id):
            raise ValueError("ingest_context_changed")
        if _ingest_has_selected_downstream(row, meta):
            raise ValueError("ingest_context_in_use")
        previous_id = meta.get("ocr_job_id")
        if previous_id and previous_id != job_id:
            previous = session.get(OcrJob, previous_id, populate_existing=True, with_for_update=True)
            same_source = previous is not None and previous.order_document_id == job.order_document_id and previous.input_artifact_digest == job.input_artifact_digest
            transition = (job.metrics or {}).get("ingest_document_transition")
            transition_valid = False
            if isinstance(transition, dict) and previous is not None:
                from src.models.order_version import OrderVersion
                from src.services.workflow_attempt_guard_service import _json_snapshot
                old_version = session.get(OrderVersion, (transition.get("old_version") or {}).get("id"))
                source = transition.get("old_source") or {}
                transition_valid = (old_version is not None and transition.get("order_id") == order.id
                    and transition.get("business_generation") == lease["generation"]
                    and transition.get("new_document_id") == document.id
                    and transition.get("new_message_id") == document.source_email_id
                    and transition.get("new_storage_uri") == document.storage_uri
                    and transition.get("new_sha256") == job.input_artifact_digest
                    and source.get("document_id") == previous.order_document_id
                    and source.get("sha256") == previous.input_artifact_digest
                    and old_version.order_id == order.id and old_version.document_id == previous.order_document_id
                    and not old_version.is_current
                    and _json_snapshot({column.key: getattr(old_version, column.key) for column in old_version.__table__.columns if column.key != "is_current"})
                        == {key: value for key, value in transition["old_version"].items() if key != "is_current"})
            if (previous is None or previous.status not in {"failed", "done"}
                    or previous.order_id != order.id or not (same_source or transition_valid)):
                raise ValueError("ingest_context_foreign_job")
        token = _expected_workflow_revision.set(_workflow_revision(row))
        try:
            meta["ocr_job_id"] = job_id
            meta.pop("ocr_job_attempt_id", None)
            _write_workflow_meta(row, meta)
            error = _finalize_workflow_mutation(session, row)
            if error:
                raise ValueError(error)
        finally:
            _expected_workflow_revision.reset(token)
        return
    if row is not None and (row.state != "uploaded" or _ingest_has_selected_downstream(row, meta)
            or set(meta) - {"context_suggestion", "expanded_cell_copy_mode"}):
        raise ValueError("ingest_context_not_initial")
    token = _expected_workflow_revision.set(_workflow_revision(row) if row is not None else 0)
    try:
        row = _get_or_create_workflow(session, order.id)
        error = _apply_context_selection(session, order, row, version, order.facility_code,
            start.isoformat(), end.isoformat())
        if error:
            raise ValueError(error)
        meta = _workflow_meta(row)
        if "context_suggestion" in original_meta:
            meta["context_suggestion"] = copy.deepcopy(original_meta["context_suggestion"])
        meta["ocr_job_id"] = job_id
        _write_workflow_meta(row, meta)
    finally:
        _expected_workflow_revision.reset(token)


def complete_native_ingest_context(session, order_id, job_id, evidence_id, error):
    """Publish the actual native candidate, without selecting or adopting it."""
    execution = current_nonworkflow_execution()
    if (not isinstance(execution, dict) or execution.get("ingest_ocr_mode") != "hakodate"
            or execution.get("job_id") != job_id or execution.get("order_id") != order_id
            or not lock_actual_write_ownership(session, job_id=job_id, order_id=order_id,
                workflow_attempt_id=None, expected_workflow_revision=None)):
        raise ValueError("native_ingest_workflow_owner_changed")
    row = _get_workflow_readonly(session, order_id)
    original = execution["orders"][order_id]
    meta = _workflow_meta(row) if row is not None else {}
    if (row is None or _workflow_revision(row) != original["workflow_revision"]
            or meta.get("ocr_job_id") != job_id or meta.get("ocr_job_attempt_id") is not None
            or row.template_version_id != original["order"]["template_version_id"]
            or _ingest_has_selected_downstream(row, meta)):
        raise ValueError("native_ingest_workflow_changed")
    token = _expected_workflow_revision.set(original["workflow_revision"])
    try:
        from src.services.ocr_row_recovery_service import failure_details
        geometry_review = failure_details(error or "")
        row.state = "ocr_failed" if error else "ocr_completed"
        row.headline = geometry_review["error_user_message"] if geometry_review else "OCR停止: " + error if error else "OCR結果が作成されました。正解OCRを一つ選択してください"
        row.primary_action = geometry_review["recovery_action"] if geometry_review else "run_ocr" if error else "select_ocr"
        row.blockers_json = [error] if error else []
        row.last_transition_at = _now()
        meta["latest_ocr_result_id"] = evidence_id
        meta["latest_ocr_error"] = error
        _write_workflow_meta(row, meta)
        mutation_error = _finalize_workflow_mutation(session, row)
        if mutation_error:
            raise ValueError(mutation_error)
    finally:
        _expected_workflow_revision.reset(token)


@workflow_command
def confirm_context(
    *,
    order_id: str,
    facility_id: str,
    week_start: str,
    week_end: str,
    template_id: str | None = None,
) -> tuple[dict[str, Any] | None, str | None]:
    normalized_facility_id = _normalize_id(facility_id)
    normalized_week_start = _normalize_id(week_start)
    normalized_week_end = _normalize_id(week_end)
    if not normalized_facility_id:
        return None, "facility_id_required"
    if not normalized_week_start or not normalized_week_end:
        return None, "week_range_required"
    normalized_week_code = _format_week_code_from_range(normalized_week_start, normalized_week_end)
    if not normalized_week_code:
        return None, "week_range_invalid"
    requested_template_id = _normalize_id(template_id)
    with session_scope() as session:
        order, error = _get_order_or_error(session, order_id)
        if error:
            return None, error
        existing_workflow = _get_workflow(session, order.id)
        if existing_workflow is None and _expected_workflow_revision.get() != 0:
            raise _WorkflowRevisionError(WORKFLOW_REVISION_CONFLICT)

        selection, template_version, template_error = facility_template_version_service.resolve_facility_config_for_date(
            session,
            facility_id=normalized_facility_id,
            effective_date=normalized_week_start,
        )
        if template_error:
            return None, template_error
        if requested_template_id and _normalize_id(template_version.template_id) != requested_template_id:
            return None, "template_version_mismatch"

        # Materialize the selected receipt while the locked session is still clean.
        try:
            _, template_version = facility_template_version_service.materialize_facility_version_lineage(session, selection)
        except CanonicalStoreError as exc:
            session.rollback()
            return None, exc.detail["error"]

        row = existing_workflow or _get_or_create_workflow(session, order.id)
        if existing_workflow is not None and _workflow_has_downstream_lineage(existing_workflow):
            _invalidate_ocr_selection_after_template_change(session, order.id)
        revision_error = _apply_context_selection(session, order, row, template_version,
            normalized_facility_id, normalized_week_start, normalized_week_end)
        if revision_error:
            return _serialize_workflow(row), revision_error
        return _serialize_workflow(row), None


@workflow_command
def mark_ocr_run_queued(
    order_id: str,
    job_id: str,
    *,
    input_reference: str | None = None,
    request_mode: str | None = None,
    job_metrics: dict[str, Any] | None = None,
    delivery_selected_document_id: str | None = None,
    stale_action: str = "retry",
    force: bool = False,
) -> tuple[dict[str, Any] | None, str | None]:
    normalized_job_id = _normalize_id(job_id)
    if not normalized_job_id:
        return None, "ocr_job_id_required"

    if not isinstance(input_reference, str) or not input_reference:
        return None, "workflow_ocr_delivery_input_reference_required"

    with session_scope() as session:
        order, error = _get_order_or_error(session, order_id)
        if error:
            return None, error
        workflow = _get_or_create_workflow(session, order.id)
        if not lock_current_workflow_revision(
            session,
            order_id=order.id,
            expected_workflow_revision=_expected_workflow_revision.get(),
        ):
            return _serialize_workflow(workflow), WORKFLOW_REVISION_CONFLICT
        from src.services.initial_saved_import_service import prepare_new_ocr_selection
        try:
            prepare_new_ocr_selection(session, order, workflow)
        except ValueError as exc:
            session.rollback()
            return None, str(exc)
        meta = _workflow_meta(workflow)

        def finalize_queue_blocker(blocker: str, job: OcrJob | None = None, *, prerequisite: bool = False, invalidate_sources: bool = True) -> tuple[dict[str, Any], str | None]:
            if prerequisite:
                workflow.state = "ocr_blocked"
            else:
                _apply_template_lineage_blocker(workflow, blocker, invalidate_sources=invalidate_sources)
            _write_workflow_meta(workflow, meta)
            revision_error = _finalize_workflow_mutation(session, workflow)
            if revision_error:
                return _serialize_workflow(workflow, ocr_job=job), revision_error
            if job is not None:
                terminal_metrics = dict(job.metrics or {})
                terminal_metrics["workflow_completion_revision"] = _workflow_revision(workflow)
                terminal_metrics["workflow_result_revision"] = _workflow_revision(workflow)
                terminal_metrics["workflow_blocker"] = blocker
                job.metrics = terminal_metrics
                job.status = "failed"
                job.error_message = blocker
                session.flush()
            return _serialize_workflow(workflow, ocr_job=job), blocker

        ocr_job, owner_error = ocr_job_service.lock_workflow_reparse_job(
            session, job_id=normalized_job_id, order_id=order.id,
        )
        if owner_error:
            return finalize_queue_blocker(owner_error, invalidate_sources=False)

        if not _workflow_meta_has_confirmed_context(meta):
            return None, "context_not_confirmed"
        if not _workflow_meta_has_resolved_template(meta):
            return finalize_queue_blocker("template_version_required")
        template_version_id, template_error = _require_workflow_template_version_from_context(
            session,
            order=order,
            workflow=workflow,
            meta=meta,
        )
        if template_error:
            return finalize_queue_blocker(template_error)
        template_version = session.get(FacilityTemplateVersion, template_version_id) if template_version_id else None
        if template_version is None:
            return finalize_queue_blocker("facility_template_unresolved")
        prerequisite_error = _refresh_ocr_prerequisite_state(session, order, workflow)
        blockers = [
            _normalize_id(item)
            for item in (workflow.blockers_json or [])
            if _normalize_id(item)
        ]
        prerequisite_blocker = prerequisite_error or next(
            (item for item in blockers if item in _OCR_PREREQUISITE_BLOCKERS),
            None,
        )
        if prerequisite_blocker:
            return finalize_queue_blocker(prerequisite_blocker, prerequisite=True)
        workflow_attempt_id = _new_id("OCA") if input_reference is not None else None
        delivery_request_identity: dict[str, Any] | None = None
        if input_reference is not None:
            reservation_metrics = dict(job_metrics or {})
            try:
                reservation_metrics["reparse_read_input"] = capture_reparse_read_input(session, order)
            except ValueError as exc:
                return finalize_queue_blocker(str(exc))
            captured_order = reservation_metrics["reparse_read_input"].get("order") or {}
            if _normalize_id(captured_order.get("template_version_id")) != template_version_id:
                return finalize_queue_blocker("template_version_mismatch")
            selected_input = reservation_metrics.get("selected_version_input")
            if delivery_selected_document_id and selected_input is None:
                return finalize_queue_blocker("selected_document_input_missing")
            if selected_input is not None and (
                selected_input.get("storage_uri") != input_reference
                or not lock_selected_version_input(session, order.id, selected_input)
            ):
                return finalize_queue_blocker("selected_document_input_changed")
            try:
                reservation_metrics["selected_pdf_receipt"] = capture_selected_pdf_receipt(session, order, selected_input, input_reference)
            except ValueError as exc:
                return finalize_queue_blocker(str(exc))
            captured_document_id = reservation_metrics["selected_pdf_receipt"]["document_id"]
            if any(value is not None and value != captured_document_id for value in (
                reservation_metrics.get("selected_document_id"), delivery_selected_document_id,
            )):
                return finalize_queue_blocker("selected_document_input_changed")
            reservation_metrics["selected_document_id"] = captured_document_id
            reservation_metrics["job_id"] = normalized_job_id
            if request_mode not in {"ocr_reparse", "llm_reparse", "ocr_rerun"}:
                raise ValueError("workflow_ocr_delivery_request_mode_unknown")
            reservation_metrics["request_mode"] = request_mode
            reservation_metrics["status"] = "running"
            reservation_metrics["workflow_attempt_id"] = workflow_attempt_id
            selected_evidence = session.get(OrderOcrEvidenceRun, workflow.evidence_run_id) if workflow.evidence_run_id else None
            reservation_metrics["first_pass_source"] = (
                captured_evidence_source(order.id, {column.key: getattr(selected_evidence, column.key) for column in selected_evidence.__table__.columns})
                if selected_evidence is not None else None
            )
            delivery_request_identity = {
                "reparse_read_input": reservation_metrics["reparse_read_input"],
                "selected_version_input": selected_input,
                "selected_document_id": delivery_selected_document_id,
                "first_pass_source": reservation_metrics["first_pass_source"],
                "request_parameters": {
                    **({"fax_rotation_degrees": reservation_metrics["fax_rotation_degrees"]}
                       if "fax_rotation_degrees" in reservation_metrics else {}),
                    "request_mode": reservation_metrics["request_mode"],
                    "reparse_ocr_prompt": reservation_metrics.get("reparse_ocr_prompt"),
                    "reparse_prompt_preset": reservation_metrics.get("reparse_prompt_preset"),
                    "reparse_requested_provider": reservation_metrics.get("reparse_requested_provider"),
                    "reparse_ocr_model": reservation_metrics.get("reparse_ocr_model"),
                    "reparse_llm_assist": reservation_metrics.get("reparse_llm_assist"),
                },
            }
            ocr_job, reservation_error = ocr_job_service.reserve_workflow_reparse_job(
                session,
                job_id=normalized_job_id,
                order_id=order.id,
                input_reference=input_reference,
                template_version_id=template_version.id,
                metrics=reservation_metrics,
                stale_action=stale_action,
                force=force,
            )
            if reservation_error:
                return _serialize_workflow(workflow, ocr_job=ocr_job), reservation_error
        lineage_error = _ensure_ocr_job_lineage(
            ocr_job,
            order_id=order.id,
            template_version_id=template_version.id,
        )
        if lineage_error:
            return finalize_queue_blocker(lineage_error, ocr_job)
        # A rerun creates a candidate. Existing operator work is not replaced
        # until the operator explicitly selects the new evidence.
        workflow.template_version_id = template_version.id
        session.flush()
        workflow.state = "ocr_running"
        workflow.headline = "OCR処理を実行中です"
        workflow.primary_action = "wait_ocr"
        workflow.blockers_json = []
        workflow.warnings_json = []
        workflow.last_transition_at = _now()
        meta["ocr_job_id"] = normalized_job_id
        if workflow_attempt_id is not None:
            meta["ocr_job_attempt_id"] = workflow_attempt_id
        meta["template_version_id"] = template_version.id
        meta["template_version_digest"] = template_version.template_digest
        _write_workflow_meta(workflow, meta)
        revision_error = _finalize_workflow_mutation(session, workflow)
        if revision_error:
            return _serialize_workflow(workflow, ocr_job=ocr_job), revision_error
        delivery_payload = None
        if input_reference is not None and ocr_job is not None:
            # The workflow may have flushed while clearing old evidence/drafts.
            # Persist the actual final CAS revision without touching workflow again.
            queued_metrics = dict(ocr_job.metrics or {})
            queued_metrics["workflow_completion_revision"] = _workflow_revision(workflow)
            from src.services.initial_saved_import_service import capture_queued_processing_input
            try:
                queued_metrics["reparse_read_input"] = capture_queued_processing_input(
                    session, order.id, queued_metrics["reparse_read_input"],
                )
            except ValueError as exc:
                session.rollback()
                return None, str(exc)
            delivery_request_identity["reparse_read_input"] = queued_metrics["reparse_read_input"]
            ocr_job.metrics = queued_metrics
            session.flush()
            delivery = workflow_ocr_delivery_service.create_intent_in_session(
                session,
                order_id=order.id,
                job_id=normalized_job_id,
                workflow_attempt_id=workflow_attempt_id or "",
                workflow_revision=_workflow_revision(workflow),
                request_mode=queued_metrics.get("request_mode") or "",
                selected_pdf_receipt=queued_metrics.get("selected_pdf_receipt") or {},
                request_identity=delivery_request_identity or {},
            )
            delivery_payload = {
                "id": delivery.id,
                "generation": delivery.delivery_generation,
            }
        return {
            "workflow": _serialize_workflow(workflow, ocr_job=ocr_job),
            "ocr_job": _serialize_ocr_job(ocr_job),
            "delivery": delivery_payload,
        }, None


@workflow_command
def mark_ocr_run_completed(
    order_id: str,
    *,
    job_id: str,
    evidence_run_id: str | None = None,
    error: str | None = None,
    workflow_attempt_id: str | None = None,
    write_session: Any = None,
) -> tuple[dict[str, Any] | None, str | None]:
    normalized_job_id = _normalize_id(job_id)
    if not normalized_job_id:
        return None, "ocr_job_id_required"
    normalized_evidence_run_id = _normalize_id(evidence_run_id)
    normalized_error = _normalize_id(error)

    with (nullcontext(write_session) if write_session is not None else session_scope()) as session:
        order, order_error = _get_order_or_error(session, order_id)
        if order_error:
            return None, order_error
        workflow = _get_or_create_workflow(session, order.id)
        meta = _workflow_meta(workflow)
        if not workflow_attempt_id or meta.get("ocr_job_attempt_id") != workflow_attempt_id:
            return _serialize_workflow(workflow), WORKFLOW_REVISION_CONFLICT
        ocr_job = session.get(OcrJob, normalized_job_id)
        if ocr_job is None:
            return _serialize_workflow(workflow), "ocr_job_not_found"
        if not lock_current_workflow_attempt(
            session,
            job_id=normalized_job_id,
            workflow_attempt_id=workflow_attempt_id,
            order_id=order.id,
            expected_workflow_revision=_expected_workflow_revision.get(),
            source_failure=normalized_error,
        ):
            return _serialize_workflow(workflow, ocr_job=ocr_job), WORKFLOW_REVISION_CONFLICT

        def stop_with_blocker(blocker: str) -> tuple[dict[str, Any], str | None]:
            _apply_template_lineage_blocker(workflow, blocker)
            _write_workflow_meta(workflow, meta)
            revision_error = _finalize_workflow_mutation(session, workflow)
            if revision_error:
                return _serialize_workflow(workflow, ocr_job=ocr_job), revision_error
            completion_metrics = dict(ocr_job.metrics or {})
            completion_metrics["workflow_completion_revision"] = _workflow_revision(workflow)
            completion_metrics["workflow_result_revision"] = _workflow_revision(workflow)
            completion_metrics["workflow_blocker"] = blocker
            ocr_job.metrics = completion_metrics
            ocr_job.status = "failed"
            ocr_job.error_message = blocker
            session.flush()
            return _serialize_workflow(workflow, ocr_job=ocr_job), blocker

        if not _workflow_meta_has_confirmed_context(meta):
            return stop_with_blocker("context_not_confirmed")
        if not _workflow_meta_has_resolved_template(meta):
            return stop_with_blocker("template_version_required")
        workflow_template_version_id, template_error = _require_workflow_template_version_from_context(
            session,
            order=order,
            workflow=workflow,
            meta=meta,
        )
        if template_error:
            return stop_with_blocker(template_error)
        if not isinstance(ocr_job.metrics, dict) or ocr_job.metrics.get("workflow_attempt_id") != workflow_attempt_id:
            return _serialize_workflow(workflow), WORKFLOW_REVISION_CONFLICT
        lineage_error = _ensure_ocr_job_lineage(
            ocr_job,
            order_id=order.id,
            template_version_id=workflow_template_version_id or "",
        )
        if lineage_error:
            return stop_with_blocker(lineage_error)
        if not normalized_error and not normalized_evidence_run_id:
            return stop_with_blocker("ocr_result_required")
        if normalized_evidence_run_id:
            evidence = session.get(OrderOcrEvidenceRun, normalized_evidence_run_id)
            if evidence is None or evidence.order_id != order.id:
                return stop_with_blocker("template_version_mismatch")
            execution = (evidence.payload_json or {}).get("_ocr_execution")
            if (
                not isinstance(execution, dict)
                or execution.get("job_id") != normalized_job_id
                or execution.get("workflow_attempt_id") != workflow_attempt_id
                or execution.get("workflow_revision") != _expected_workflow_revision.get()
                or execution.get("evidence_run_id") != evidence.id
            ):
                return stop_with_blocker("ocr_result_execution_lineage_mismatch")
            selection_blocker = _evidence_selection_blocker(evidence)
            if not normalized_error and selection_blocker:
                return stop_with_blocker(selection_blocker)
            _evidence_template_version_id, template_error = _resolve_evidence_template_version(
                evidence,
                workflow,
                meta,
                required_template_version_id=workflow_template_version_id,
            )
            if template_error:
                return stop_with_blocker(template_error)
        if normalized_error:
            from src.services.ocr_row_recovery_service import failure_details
            geometry_review = failure_details(normalized_error)
            workflow.state = "ocr_failed"
            detail = _normalize_id((ocr_job.metrics or {}).get("error_detail")) or normalized_error
            workflow.headline = geometry_review["error_user_message"] if geometry_review else f"OCR停止: {detail}"
            workflow.primary_action = geometry_review["recovery_action"] if geometry_review else "run_ocr"
            workflow.blockers_json = [normalized_error]
            workflow.warnings_json = []
        else:
            workflow.state = "ocr_completed"
            workflow.headline = "OCR結果が作成されました。正解OCRを一つ選択してください"
            workflow.primary_action = "select_ocr"
            workflow.blockers_json = []
            workflow.warnings_json = []
        workflow.template_version_id = workflow_template_version_id or workflow.template_version_id
        workflow.last_transition_at = _now()
        meta["ocr_job_id"] = normalized_job_id
        meta["latest_ocr_result_id"] = normalized_evidence_run_id or None
        meta["latest_ocr_error"] = normalized_error or None
        _write_workflow_meta(workflow, meta)
        revision_error = _finalize_workflow_mutation(session, workflow)
        if revision_error:
            return _serialize_workflow(workflow, ocr_job=ocr_job), revision_error
        completion_metrics = dict(ocr_job.metrics or {})
        completion_metrics["workflow_completion_revision"] = _workflow_revision(workflow)
        completion_metrics["workflow_result_revision"] = _workflow_revision(workflow)
        ocr_job.metrics = completion_metrics
        ocr_job.status = "failed" if normalized_error else "done"
        ocr_job.error_message = normalized_error or None
        session.flush()
        return _serialize_workflow(workflow, ocr_job=ocr_job), None


def _serialize_ocr_result(row: OrderOcrEvidenceRun, *, selected: bool, _analysis=None, include_execution_details: bool = True, _read_operation=None) -> dict[str, Any]:
    from src.services.recognition_acceptance_service import KEY
    payload = row.payload_json if isinstance(row.payload_json, dict) else {}
    manifest = row.artifact_manifest_json if isinstance(row.artifact_manifest_json, dict) else {}
    hakodate_overlay = payload.get("hakodate_overlay") if isinstance(payload.get("hakodate_overlay"), dict) else {}
    overlay_uri = _normalize_id(hakodate_overlay.get("uri") or hakodate_overlay.get("overlay_uri"))
    overlay_url = _normalize_id(hakodate_overlay.get("url") or hakodate_overlay.get("overlay_url"))
    sheet_review_base_uri = _normalize_id(hakodate_overlay.get("sheet_review_base_uri"))
    sheet_review_base_url = _normalize_id(hakodate_overlay.get("sheet_review_base_url"))
    if overlay_uri and not overlay_url:
        signed_url = _inspection_call("sign_url", getattr(_get_order_service_module(), "_signed_url_from_uri", lambda _uri: None), overlay_uri)
        overlay_url = _normalize_id(signed_url)
    if sheet_review_base_uri and not sheet_review_base_url:
        signed_url = _inspection_call("sign_url", getattr(_get_order_service_module(), "_signed_url_from_uri", lambda _uri: None), sheet_review_base_uri)
        sheet_review_base_url = _normalize_id(signed_url)
    overlay_status = "ready" if overlay_url else "missing"
    selectable = _inspection_call("selectability", ocr_evidence_service.evidence_run_is_selectable, row,
                                  _analysis=_analysis, _read_operation=_read_operation)
    execution = payload.get("_ocr_execution")
    if not include_execution_details and isinstance(execution, dict):
        execution = {key: execution[key] for key in (
            "order_id", "evidence_run_id", "job_id", "workflow_attempt_id", "workflow_revision",
            "execution_id", "nonworkflow_execution_id", "disposition", "producer_version",
        ) if key in execution}
    return {
        "ocr_result_id": row.id,
        "order_id": row.order_id,
        "template_version_id": row.template_version_id,
        "schema_version": row.schema_version,
        "producer_version": row.producer_version,
        "source": row.source,
        "status": row.status,
        "selected": selected,
        "execution_lineage": copy.deepcopy(execution),
        **({"execution_details_state": "not_loaded"} if not include_execution_details else {}),
        "result_disposition": payload["_ocr_execution"].get("disposition") if isinstance(payload.get("_ocr_execution"), dict) else None,
        "selectable": selectable,
        "recognition_review": copy.deepcopy(payload.get("hakodate_recognition_review")),
        "recognition_acceptance": copy.deepcopy(manifest.get(KEY)) if selectable else None,
        "artifact_manifest": manifest,
        "artifact_digest": row.artifact_digest,
        "pipeline_version": payload.get("pipeline_version") or row.producer_version,
        "overlay_url": overlay_url or None,
        "overlay_uri": overlay_uri or None,
        "sheet_review_base_url": sheet_review_base_url or None,
        "sheet_review_base_uri": sheet_review_base_uri or None,
        "overlay_status": overlay_status,
        "overlay_message": None if overlay_url else "このOCR結果には表示可能なoverlay成果物がありません。",
        "created_at": _serialize_datetime(row.created_at),
    }


def _compact_target_cell_map_for_sheet(
    *,
    target_cells: list[Any],
    fields: list[str],
    row_count: int,
) -> list[dict[str, Any]]:
    field_index = {str(field or "").strip(): idx for idx, field in enumerate(fields) if str(field or "").strip()}
    compact: list[dict[str, Any]] = []
    def _sheet_field(value: object) -> str:
        token = str(value or "").strip()
        return "remarks" if token == "note" else token

    for target in target_cells:
        if not isinstance(target, dict):
            continue
        metadata = target.get("metadata") if isinstance(target.get("metadata"), dict) else {}
        truth = metadata.get("truth") if isinstance(metadata.get("truth"), dict) else {}
        field = ""
        logical_targets = target.get("logical_targets") if isinstance(target.get("logical_targets"), list) else []
        candidates = [
            target.get("semantic_field"),
            target.get("field"),
            *[
                candidate
                for logical_target in logical_targets
                if isinstance(logical_target, dict)
                for candidate in (logical_target.get("semantic_field"), logical_target.get("field"))
            ],
            truth.get("field"),
        ]
        for candidate in candidates:
            candidate_field = _sheet_field(candidate)
            if candidate_field and candidate_field in field_index:
                field = candidate_field
                break
        col_index = field_index.get(field)
        try:
            row_index = int(truth.get("row_index"))
        except (TypeError, ValueError):
            row_index = -1
        bbox = target.get("bbox") if isinstance(target.get("bbox"), list) else None
        center = target.get("center") if isinstance(target.get("center"), list) else None
        if row_index < 0 or row_index >= row_count or col_index is None or not bbox or len(bbox) != 4:
            continue
        compact.append(
            {
                "target_row_index": row_index,
                "target_col_index": col_index,
                "field": field,
                "sheet_cell": target.get("sheet_cell") or target.get("target_cell_id"),
                "target_cell_id": target.get("target_cell_id"),
                "bbox": [float(value) for value in bbox],
                "center": [float(value) for value in center[:2]] if center and len(center) >= 2 else None,
            }
        )
    return compact


def _align_hakodate_sheet_payload_for_workflow(
    order_service_module: Any,
    sheet: dict[str, Any],
    target_cells: list[Any],
) -> dict[str, Any]:
    aligner = getattr(order_service_module, "_align_hakodate_sheet_payload_to_target_cells", None)
    if not callable(aligner):
        return sheet
    aligned = aligner(sheet, target_cells)
    return aligned if isinstance(aligned, dict) else sheet


def list_ocr_results(order_id: str) -> tuple[dict[str, Any] | None, str | None]:
    with session_scope() as session, session.no_autoflush, retain_read_models(session), \
            ocr_evidence_service._EvidenceReadOperation(session) as read_operation:
        order, error = _get_order_or_error(session, order_id)
        if error:
            return None, error
        workflow = _get_workflow_readonly(session, order.id)
        return _project_ocr_candidates(session, order=order, workflow=workflow, _read_operation=read_operation)


def _project_ocr_candidates(session, *, order, workflow, rows=None, serialized_rows=None, _analysis=None, checked_workflow=None, _read_operation=None):
    from src.services.canonical_ocr_artifact_service import _EvidenceAnalysis
    if _analysis is None:
        _analysis = _EvidenceAnalysis()
    workflow_meta = _workflow_meta(workflow) if workflow is not None else {}
    workflow_template_version_id = (
        _effective_workflow_template_version_id(workflow, workflow_meta)
        if workflow is not None
        else None
    )
    if workflow is not None and workflow_template_version_id:
        workflow_template_version_id, _template_error = _require_existing_workflow_template_version(
            session, order=order, workflow=workflow, meta=workflow_meta,
        )
    if rows is None:
        rows = read_history(session, order.id)
    visible_rows = rows
    hidden_template_mismatch_result_count = 0
    if workflow is not None:
        visible_rows = []
        for row in rows:
            row_template_version_id = _normalize_id(row.template_version_id)
            if workflow_template_version_id and row_template_version_id == workflow_template_version_id:
                visible_rows.append(row)
            else:
                hidden_template_mismatch_result_count += 1
    selected_ocr_result_id = workflow.evidence_run_id if workflow is not None else None
    if serialized_rows is None:
        from src.services.recognition_acceptance_service import KEY
        canonical_rows = []
        for row in visible_rows:
            if ((row.id == selected_ocr_result_id or KEY in (row.artifact_manifest_json or {}))
                    and not isinstance(row, OrderOcrEvidenceRun)):
                canonical = session.get(OrderOcrEvidenceRun, row.id)
                if canonical is None or canonical.order_id != order.id:
                    return None, "ocr_result_not_found"
                row = canonical
            canonical_rows.append(row)
        visible_rows = canonical_rows
    if checked_workflow is None and workflow is not None:
        checked_workflow = _serialize_workflow_checked(
            session, order=order, workflow=workflow, _analysis=_analysis,
            _read_operation=_read_operation,
            _read_context=(order, workflow) if _read_operation is not None else None,
        )
    return {
        "order_id": order.id,
        "selected_ocr_result_id": selected_ocr_result_id,
        "workflow_state": checked_workflow["state"] if checked_workflow is not None else "not_initialized",
        "blockers": checked_workflow["blockers"] if checked_workflow is not None else ["workflow_not_initialized"],
        "candidate_template_version_id": workflow_template_version_id,
        "hidden_template_mismatch_result_count": hidden_template_mismatch_result_count,
        "results": [
            serialized_rows[row.id] if serialized_rows is not None else _serialize_ocr_result(
                row, selected=row.id == selected_ocr_result_id,
                _analysis=_analysis if row.id == selected_ocr_result_id else _EvidenceAnalysis(),
                _read_operation=_read_operation if row.id == selected_ocr_result_id else None,
            )
            for row in visible_rows
        ],
    }, None


def get_ocr_result(order_id: str, ocr_result_id: str) -> tuple[dict[str, Any] | None, str | None]:
    """Return one current-template OCR candidate with its exact persisted payload."""
    normalized_result_id = _normalize_id(ocr_result_id)
    if not normalized_result_id:
        return None, "ocr_result_not_found"
    with session_scope() as session, session.no_autoflush:
        order, error = _get_order_or_error(session, order_id)
        if error:
            return None, error
        workflow = _get_workflow_readonly(session, order.id)
        if workflow is None:
            return None, "workflow_not_initialized"
        workflow_meta = _workflow_meta(workflow)
        workflow_template_version_id = _effective_workflow_template_version_id(workflow, workflow_meta)
        if not workflow_template_version_id:
            return None, "template_unresolved"
        workflow_template_version_id, template_error = _require_existing_workflow_template_version(
            session, order=order, workflow=workflow, meta=workflow_meta,
        )
        if template_error:
            return None, template_error
        row = (
            session.query(OrderOcrEvidenceRun)
            .filter(
                OrderOcrEvidenceRun.id == normalized_result_id,
                OrderOcrEvidenceRun.order_id == order.id,
                OrderOcrEvidenceRun.template_version_id == workflow_template_version_id,
            )
            .one_or_none()
        )
        if row is None:
            return None, "ocr_result_not_found"
        return ocr_evidence_service._serialize_evidence_run(row, include_payload=True), None


def _clear_downstream_references_before_delete(
    session: Any,
    order_id: str,
    *,
    clear_evidence: bool,
) -> None:
    workflow = session.get(OrderWorkflowState, order_id)
    if workflow is not None:
        if clear_evidence:
            workflow.evidence_run_id = None
        workflow.draft_id = None
        workflow.confirmed_snapshot_id = None
        meta = _workflow_meta(workflow)
        _clear_step4_meta_references(meta)
        _write_workflow_meta(workflow, meta)
    current_state = session.get(OrderCurrentState, order_id)
    if current_state is not None:
        current_state.draft_id = None
        if clear_evidence:
            current_state.evidence_run_id = None
            current_state.template_version_id = None
    order = session.get(Order, order_id)
    if order is not None and _normalize_id(order.status) == "確定":
        order.status = "要確認"
    session.flush()


def _delete_materialized_downstream_rows_for_order(session: Any, order_id: str) -> None:
    workflow = session.get(OrderWorkflowState, order_id)
    meta = _workflow_meta(workflow) if workflow is not None else {}
    snapshot_ids = [
        _normalize_id(row[0])
        for row in session.query(OrderConfirmedSnapshot.id)
        .filter(OrderConfirmedSnapshot.order_id == order_id)
        .all()
        if _normalize_id(row[0])
    ]
    output_bundle_ids = {
        _normalize_id(meta.get("output_bundle_id")),
    }
    output_bundle = meta.get("output_bundle") if isinstance(meta.get("output_bundle"), dict) else None
    if output_bundle is not None:
        output_bundle_ids.add(_normalize_id(output_bundle.get("output_bundle_id")))
    output_bundle_ids = {item for item in output_bundle_ids if item}

    session.query(LabelRow).filter(LabelRow.order_id == order_id).delete(synchronize_session=False)
    session.query(Bag).filter(Bag.order_id == order_id).delete(synchronize_session=False)
    session.query(DeliveryNote).filter(DeliveryNote.order_id == order_id).delete(synchronize_session=False)
    aggregate_query = session.query(ManufacturingAggregateRow)
    aggregate_filters = []
    if snapshot_ids:
        aggregate_filters.append(ManufacturingAggregateRow.confirmed_snapshot_id.in_(snapshot_ids))
    if output_bundle_ids:
        aggregate_filters.append(ManufacturingAggregateRow.output_bundle_id.in_(sorted(output_bundle_ids)))
    if aggregate_filters:
        aggregate_query.filter(or_(*aggregate_filters)).delete(synchronize_session=False)
    session.query(OrderLine).filter(OrderLine.order_id == order_id).delete(synchronize_session=False)
    session.flush()


def _delete_downstream_after_ocr_change(session: Any, order_id: str, *, preserve_saved: bool = False) -> None:
    _delete_materialized_downstream_rows_for_order(session, order_id)
    _clear_downstream_references_before_delete(session, order_id, clear_evidence=True)
    session.query(OrderConfirmedSnapshot).filter(OrderConfirmedSnapshot.order_id == order_id).delete(synchronize_session=False)
    order_output_artifact_service.delete_artifacts_for_order(session, order_id)
    session.flush()
    if not preserve_saved:
        session.query(OrderSheetDraft).filter(OrderSheetDraft.order_id == order_id).delete(synchronize_session=False)


def _invalidate_ocr_selection_after_template_change(session: Any, order_id: str) -> None:
    _delete_materialized_downstream_rows_for_order(session, order_id)
    _clear_downstream_references_before_delete(session, order_id, clear_evidence=True)


@workflow_command
def set_expanded_cell_copy_mode(order_id: str, mode: str) -> tuple[dict[str, Any] | None, str | None]:
    normalized_mode = _normalize_expanded_cell_copy_mode(mode)
    if normalized_mode != str(mode or "").strip().lower():
        return None, "expanded_cell_copy_mode_invalid"

    with session_scope() as session:
        order, error = _get_order_or_error(session, order_id)
        if error:
            return None, error
        workflow = _get_or_create_workflow(session, order.id)
        meta = _workflow_meta(workflow)
        template_error = _selected_workflow_template_error(session, order, workflow)
        if template_error:
            return None, template_error
        previous_mode = _normalize_expanded_cell_copy_mode(meta.get("expanded_cell_copy_mode"))
        if previous_mode == normalized_mode:
            error = _finalize_workflow_mutation(session, workflow, unchanged=True)
            return _serialize_workflow(workflow), error
        prior_proof = meta.get("bagging_input_proof")
        if not isinstance(prior_proof, dict) or prior_proof.get("bagging_result_id") != meta.get("bagging_result_id"):
            prior_proof = None
        meta["expanded_cell_copy_mode"] = normalized_mode
        # Retire current output acceptance, not the operator's canonical input or
        # immutable output history. Readers require these exact current refs/proof.
        _clear_step4_meta_references(meta)
        meta.pop("bagging_input_proof", None)
        workflow.confirmed_snapshot_id = None
        if _normalize_id(order.status) == "確定":
            order.status = "要確認"
        if workflow.draft_id:
            workflow.state = "sheet_saved"
            workflow.headline = "拡大セル設定を変更しました。保存済みシートを保持しています。出力を再確認してください"
            workflow.primary_action = "run_bagging"
        elif workflow.evidence_run_id:
            workflow.state = "ocr_selected"
            workflow.headline = "拡大セル設定を変更しました。選択OCRからシートを作成できます"
            workflow.primary_action = "edit_sheet"
        elif _workflow_meta_has_confirmed_context(meta) and _workflow_meta_has_resolved_template(meta):
            workflow.state = "context_confirmed"
            workflow.headline = "拡大セル設定を変更しました。OCRを実行してください"
            workflow.primary_action = "run_ocr"
        else:
            workflow.state = "uploaded"
            workflow.headline = "PDFと施設・週次を確認してください"
            workflow.primary_action = "confirm_context"
        workflow.last_transition_at = _now()
        _write_workflow_meta(workflow, meta)
        revision_error = _finalize_workflow_mutation(session, workflow, retired_bagging_proof=prior_proof)
        if revision_error:
            return _serialize_workflow(workflow), revision_error
        return _serialize_workflow(workflow), None


@workflow_command
def select_ocr_result(
    order_id: str, ocr_result_id: str
) -> tuple[dict[str, Any] | None, str | None]:
    from src.services.canonical_ocr_artifact_service import _EvidenceAnalysis
    analysis = _EvidenceAnalysis()
    normalized_ocr_result_id = _normalize_id(ocr_result_id)
    if not normalized_ocr_result_id:
        return None, "ocr_result_id_required"

    with session_scope() as session:
        order, error = _get_order_or_error(session, order_id)
        if error:
            return None, error
        ocr_result = session.get(OrderOcrEvidenceRun, normalized_ocr_result_id)
        if ocr_result is None or ocr_result.order_id != order.id:
            return None, "ocr_result_not_found"
        selection_blocker = _evidence_selection_blocker(ocr_result, _analysis=analysis)
        if selection_blocker:
            workflow = _get_or_create_workflow(session, order.id)
            return _serialize_workflow(workflow), selection_blocker
        workflow = _get_or_create_workflow(session, order.id)
        context_error = _workflow_v2_projection_context_error(_workflow_meta(workflow))
        if context_error:
            return None, context_error
        meta = _workflow_meta(workflow)
        workflow_template_version_id, template_error = _require_workflow_template_version_from_context(
            session,
            order=order,
            workflow=workflow,
            meta=meta,
        )
        if template_error:
            revision_error = _finalize_workflow_blocker(session, workflow, template_error)
            return _serialize_workflow(workflow), revision_error or template_error
        evidence_template_version_id, template_error = _resolve_evidence_template_version(
            ocr_result,
            workflow,
            meta,
            required_template_version_id=workflow_template_version_id,
        )
        if template_error:
            # Refusing a candidate must not invalidate the current selection.
            return _serialize_workflow(workflow), template_error
        from src.services.recognition_acceptance_service import KEY
        if KEY in (ocr_result.artifact_manifest_json or {}):
            if (meta.get("latest_ocr_result_id") != ocr_result.id
                    or meta.get("ocr_job_id") != (ocr_result.payload_json or {}).get("_ocr_execution", {}).get("job_id")):
                return None, "recognition_review_result_changed"
            if workflow.draft_id and workflow.evidence_run_id != ocr_result.id:
                return None, "recognition_acceptance_saved_draft_conflict"
            try:
                captured = capture_reparse_read_input(session, order)
                captured["selected_pdf_receipt"] = capture_selected_pdf_receipt(session, order)
                if not verify_selected_pdf_receipt(session, captured["selected_pdf_receipt"]):
                    return None, "selected_pdf_input_mismatch"
                _get_order_service_module()._validate_selected_hakodate_artifacts(
                    ocr_evidence_service._serialize_evidence_run(ocr_result, include_payload=True, _analysis=analysis),
                    captured, _analysis=analysis)
            except ValueError as exc:
                return None, str(exc)
        selected_draft = None
        mismatched_saved_template = False
        if workflow.evidence_run_id == normalized_ocr_result_id and workflow.draft_id:
            draft = session.get(OrderSheetDraft, workflow.draft_id)
            if draft is None or draft.order_id != order.id or draft.base_evidence_run_id != ocr_result.id:
                return None, "saved_sheet_evidence_lineage_mismatch"
            if _normalize_id(draft.template_version_id) == workflow_template_version_id:
                selected_draft = draft
            else:
                mismatched_saved_template = True
        if selected_draft is not None:
            # Preserve valid operator edits, not a mismatched current selection.
            draft = selected_draft
            if workflow.state == "ocr_failed" and KEY in (ocr_result.artifact_manifest_json or {}):
                # Reconcile only the reviewed OCR failure, using existing lineage
                # and saved-sheet readiness. Unrelated blockers remain visible.
                previous_state = workflow.state
                workflow.state = "draft_ready"
                next_state = _canonical_workflow_v2_state(workflow, meta)
                workflow.state = previous_state
                next_headline, next_action = _WORKFLOW_STATE_UI.get(next_state, (workflow.headline, workflow.primary_action))
                review_blockers = {"evidence_unusable", "ocr_result_execution_lineage_mismatch", "hakodate_ocr_quantity_unresolved"}
                remaining = [item for item in (workflow.blockers_json or []) if item not in review_blockers]
                remaining.extend(item for item in (draft.blockers_json or []) if item not in remaining)
                remaining.extend(item for item in (draft.draft_sheet_json or {}).get("blockers", []) if item not in remaining)
                checked = _serialize_workflow_checked(session, order=order, workflow=workflow)
                remaining.extend(item for item in checked.get("blockers", []) if item not in review_blockers and item not in remaining)
                resolution = _workflow_menu_amount_resolution(session, order, workflow)
                if resolution.get("status") == "unresolved" and resolution.get("blocker") not in remaining:
                    remaining.append(resolution["blocker"])
                # Source capture may refresh this identity-map row. Publish the
                # transition only after all shared readiness reads have finished.
                workflow.state = next_state
                workflow.headline = next_headline
                workflow.primary_action = next_action
                workflow.blockers_json = remaining
                if remaining:
                    workflow.primary_action = "edit_sheet"
            workflow.last_transition_at = _now()
            revision_error = _finalize_workflow_mutation(session, workflow)
            return _serialize_workflow(workflow), revision_error
        if workflow.evidence_run_id != normalized_ocr_result_id or mismatched_saved_template:
            workflow.draft_id = None
            workflow.confirmed_snapshot_id = None
            session.flush()
            _delete_downstream_after_ocr_change(session, order.id, preserve_saved=True)
        workflow.template_version_id = evidence_template_version_id or workflow_template_version_id or None
        workflow.evidence_run_id = normalized_ocr_result_id
        workflow.draft_id = None
        workflow.confirmed_snapshot_id = None
        workflow.state = "ocr_selected"
        workflow.headline = "正解OCRが選択されました"
        workflow.primary_action = "edit_sheet"
        workflow.blockers_json = []
        workflow.warnings_json = []
        workflow.last_transition_at = _now()
        meta = _workflow_meta(workflow)
        meta["template_version_id"] = _normalize_id(workflow.template_version_id) or None
        meta["bagging_result_id"] = None
        meta["output_bundle_id"] = None
        _write_workflow_meta(workflow, meta)
        revision_error = _finalize_workflow_mutation(session, workflow)
        if revision_error:
            return _serialize_workflow(workflow), revision_error
        return _serialize_workflow(workflow), None


@workflow_command
def reset_ocr_selection(order_id: str, *, actor: str) -> tuple[dict[str, Any] | None, str | None]:
    """Retire current input/output references, preserving every immutable history row."""
    with session_scope() as session:
        order, error = _get_order_or_error(session, order_id)
        if error:
            return None, error
        workflow = _get_or_create_workflow(session, order.id)
        active = session.query(OcrJob.id).filter(
            OcrJob.order_id == order.id,
            or_(OcrJob.status.is_(None), OcrJob.status.notin_(
                ("done", "completed", "success", "failed", "error", "cancelled", "canceled", "stopped"))),
        ).first()
        if active or workflow.state == "ocr_running":
            return None, "ocr_reset_execution_active"
        meta = _workflow_meta(workflow)
        if (meta.get("ocr_reset") and not _workflow_has_downstream_lineage(workflow)
                and not meta.get("ocr_job_id")):
            return _serialize_workflow(workflow), None
        audit_id, reset_at = "AUD" + uuid4().hex, _now()
        current = session.get(OrderCurrentState, order.id)
        previous = {
            "revision": _workflow_revision(workflow), "state": workflow.state,
            "evidence_run_id": workflow.evidence_run_id, "draft_id": workflow.draft_id,
            "confirmed_snapshot_id": workflow.confirmed_snapshot_id,
            "ocr_job_id": meta.get("ocr_job_id"), "ocr_job_attempt_id": meta.get("ocr_job_attempt_id"),
            "latest_ocr_result_id": meta.get("latest_ocr_result_id"),
            "bagging_result_id": meta.get("bagging_result_id"), "output_bundle_id": meta.get("output_bundle_id"),
            "current_draft_id": current.draft_id if current else None,
            "current_evidence_run_id": current.evidence_run_id if current else None,
        }
        from src.services.workflow_attempt_guard_service import _json_snapshot
        previous['workflow'] = _json_snapshot({column.key:copy.deepcopy(getattr(workflow,column.key))
            for column in workflow.__table__.columns})
        previous['order_status'] = order.status
        session.add(AuditLog(id=audit_id, actor=actor, action="workflow_ocr_selection_reset",
            target=order.id, fac=order.facility_code, wek=order.week_code,
            metadata_json={"previous": previous, "history_preserved": True}, created_at=reset_at))
        for key in ("ocr_job_id", "ocr_job_attempt_id", "latest_ocr_result_id", "bagging_input_proof",
                    "pre_save_checks", "pre_save_status"):
            meta.pop(key, None)
        _clear_step4_meta_references(meta)
        meta["ocr_reset"] = {"audit_id": audit_id, "at": reset_at.isoformat(),
                             "retained_sheet_id": workflow.draft_id}
        workflow.evidence_run_id = None
        workflow.draft_id = None
        workflow.confirmed_snapshot_id = None
        workflow.state = "context_confirmed" if _workflow_meta_has_confirmed_context(meta) else "uploaded"
        workflow.headline = "履歴を保持してOCR選択を解除しました。OCRを再実行してください"
        workflow.primary_action = "run_ocr" if workflow.state == "context_confirmed" else "confirm_context"
        workflow.blockers_json = []
        workflow.warnings_json = []
        workflow.confidence_band = None
        workflow.last_transition_at = reset_at
        order.status = "要確認"
        if current is not None:
            # Preserve cached content too; its old revision receipt is no longer executable.
            current.draft_id = None
            current.evidence_run_id = None
        _write_workflow_meta(workflow, meta)
        revision_error = _finalize_workflow_mutation(session, workflow)
        return _serialize_workflow(workflow), revision_error


@workflow_command
def restore_ocr_selection(order_id: str, *, actor: str) -> tuple[dict[str, Any] | None, str | None]:
    """Restore audited retained references only while the reset still owns the current revision."""
    with session_scope() as session:
        order, error = _get_order_or_error(session, order_id)
        if error:
            return None, error
        workflow = _get_or_create_workflow(session, order.id)
        meta = _workflow_meta(workflow)
        reset = meta.get('ocr_reset')
        audit = session.get(AuditLog, reset.get('audit_id')) if isinstance(reset, dict) else None
        previous = (audit.metadata_json or {}).get('previous') if audit is not None else None
        if (audit is None or audit.target != order.id or audit.action != 'workflow_ocr_selection_reset'
                or not isinstance(previous, dict) or previous.get('revision') != _workflow_revision(workflow)-1
                or _workflow_has_downstream_lineage(workflow) or meta.get('ocr_job_id')):
            return None, 'ocr_reset_restore_conflict'
        active = session.query(OcrJob.id).filter(OcrJob.order_id==order.id,
            or_(OcrJob.status.is_(None),OcrJob.status.notin_(('done','completed','success','failed','error','cancelled','canceled','stopped')))).first()
        if active:
            return None, 'ocr_reset_execution_active'
        retained = {}
        for key, model in (('evidence_run_id',OrderOcrEvidenceRun),('draft_id',OrderSheetDraft),
                ('confirmed_snapshot_id',OrderConfirmedSnapshot),('bagging_result_id',OrderBaggingResult),
                ('output_bundle_id',OrderOutputBundle)):
            identity = previous.get(key)
            row = session.get(model, identity) if identity else None
            if identity and (row is None or row.order_id != order.id):
                return None, 'ocr_reset_restore_conflict'
            retained[key] = row
        draft, confirmed = retained['draft_id'], retained['confirmed_snapshot_id']
        if draft is not None and draft.base_evidence_run_id != previous.get('evidence_run_id'):
            return None, 'ocr_reset_restore_conflict'
        if confirmed is not None and (confirmed.draft_id not in (None,previous.get('draft_id'))
                or confirmed.saved_sheet_id not in (None,previous.get('draft_id'))
                or confirmed.bagging_result_id != previous.get('bagging_result_id')
                or confirmed.output_bundle_id != previous.get('output_bundle_id')):
            return None, 'ocr_reset_restore_conflict'
        snapshot = previous.get('workflow')
        if isinstance(snapshot, dict):
            if snapshot.get('order_id') != order.id or snapshot.get('template_version_id') != workflow.template_version_id:
                return None, 'ocr_reset_restore_conflict'
            for key in ('state','headline','primary_action','secondary_actions_json','blockers_json','warnings_json','confidence_band'):
                setattr(workflow,key,copy.deepcopy(snapshot[key]))
            meta = _workflow_meta(workflow)
            order.status = previous['order_status']
        else:
            # Version-one audits can restore a frozen confirmed snapshot, not
            # invent the missing approval/editor state of an unfinished order.
            if previous.get('state') != 'confirmed' or confirmed is None or draft is None:
                return None, 'ocr_reset_restore_conflict'
            workflow.state, workflow.headline, workflow.primary_action = 'confirmed','注文が確定されました',None
            workflow.blockers_json, workflow.warnings_json = [], []
            order.status = '確定'
        for key in ('ocr_job_id','ocr_job_attempt_id','latest_ocr_result_id','bagging_result_id','output_bundle_id'):
            meta[key] = previous.get(key)
        meta['bagging_result'] = meta['output_bundle'] = None
        meta.pop('ocr_reset',None)
        meta.pop('bagging_input_proof',None)
        _clear_pre_save_checks(meta)
        workflow.evidence_run_id = previous.get('evidence_run_id')
        workflow.draft_id = previous.get('draft_id')
        workflow.confirmed_snapshot_id = previous.get('confirmed_snapshot_id')
        workflow.last_transition_at = _now()
        current = session.get(OrderCurrentState,order.id)
        if current is not None:
            current.draft_id = previous.get('current_draft_id')
            current.evidence_run_id = previous.get('current_evidence_run_id')
        _write_workflow_meta(workflow,meta)
        error = _finalize_workflow_mutation(session,workflow)
        if error:
            return None,error
        from src.services.initial_saved_import_service import reopen_reset_binding
        reopen_reset_binding(session,order.id,audit)
        session.add(AuditLog(id='AUD'+uuid4().hex,actor=actor,action='workflow_ocr_selection_restored',
            target=order.id,fac=order.facility_code,wek=order.week_code,
            metadata_json={'reset_audit_id':audit.id,'restored_revision':_workflow_revision(workflow)},created_at=_now()))
        return _serialize_workflow(workflow),None


@workflow_command
def delete_ocr_result(order_id: str, ocr_result_id: str) -> tuple[dict[str, Any] | None, str | None]:
    normalized_ocr_result_id = _normalize_id(ocr_result_id)
    if not normalized_ocr_result_id:
        return None, "ocr_result_id_required"

    with session_scope() as session:
        order, error = _get_order_or_error(session, order_id)
        if error:
            return None, error
        ocr_result = session.get(OrderOcrEvidenceRun, normalized_ocr_result_id)
        if ocr_result is None or ocr_result.order_id != order.id:
            return None, "ocr_result_not_found"
        has_history = session.query(or_(*(
            session.query(model.id).filter(source == normalized_ocr_result_id).exists()
            for model, source in (
                (OrderSheetDraft, OrderSheetDraft.base_evidence_run_id),
                (OrderSheetPatchCandidate, OrderSheetPatchCandidate.base_evidence_run_id),
                (OrderBaggingResult, OrderBaggingResult.source_ocr_result_id),
                (OrderOutputBundle, OrderOutputBundle.source_ocr_result_id),
            )
        ))).scalar()
        if has_history:
            return None, "ocr_result_saved_history_conflict"
        workflow = _get_or_create_workflow(session, order.id)
        if workflow.evidence_run_id == normalized_ocr_result_id:
            workflow.draft_id = None
            workflow.confirmed_snapshot_id = None
            session.flush()
            _delete_downstream_after_ocr_change(session, order.id)
            workflow.evidence_run_id = None
            workflow.draft_id = None
            workflow.confirmed_snapshot_id = None
            meta = _workflow_meta(workflow)
            workflow.state = (
                "context_confirmed"
                if _workflow_meta_has_confirmed_context(meta) and _workflow_meta_has_resolved_template(meta)
                else "uploaded"
            )
            workflow.headline = "正解OCRが削除されました。OCRを再実行してください"
            workflow.primary_action = "run_ocr"
            workflow.blockers_json = []
            workflow.warnings_json = []
            meta["bagging_result_id"] = None
            meta["output_bundle_id"] = None
            _write_workflow_meta(workflow, meta)
        session.delete(ocr_result)
        workflow.last_transition_at = _now()
        revision_error = _finalize_workflow_mutation(session, workflow)
        if revision_error:
            return _serialize_workflow(workflow), revision_error
        return _serialize_workflow(workflow), None


@workflow_command
def save_facility_template_columns(
    order_id: str,
    columns: list[dict[str, Any]] | None,
) -> tuple[dict[str, Any] | None, str | None]:
    with session_scope() as session:
        order, order_error = _get_order_or_error(session, order_id)
        if order_error:
            return None, order_error
        result, error = facility_template_version_service.save_columns_for_order(
            session,
            order=order,
            columns=columns,
            actor="workflow-v2-facility-template-columns",
        )
        return result, error


@workflow_command
def save_sheet(
    *,
    order_id: str,
    sheet: dict[str, Any],
    edited_by: str | None = None,
    require_pre_save_checks: bool = False,
) -> tuple[dict[str, Any] | None, str | None]:
    if not isinstance(sheet, dict):
        return None, "sheet_required"
    from src.services.sheet_quantity_value_service import editable_sheet
    sheet = editable_sheet(sheet)
    sheet_hash = _stable_json_hash(sheet)

    with session_scope() as session:
        order, error = _get_order_or_error(session, order_id)
        if error:
            return None, error
        workflow = _get_or_create_workflow(session, order.id)
        if not workflow.evidence_run_id:
            return None, "selected_ocr_required"
        evidence = session.get(OrderOcrEvidenceRun, workflow.evidence_run_id)
        if evidence is None or evidence.order_id != order.id:
            return None, "selected_ocr_missing"
        workflow_meta = _workflow_meta(workflow)
        if require_pre_save_checks and not _pre_save_checks_completed(workflow_meta):
            return None, "sheet_pre_save_checks_required"
        from src.services.initial_saved_import_service import get_binding
        imported = get_binding(session, order.id)
        context_error = None if imported is not None else _workflow_v2_projection_context_error(workflow_meta)
        if context_error:
            revision_error = _finalize_workflow_blocker(session, workflow, context_error)
            return _serialize_workflow(workflow), revision_error or context_error
        workflow_template_version_id, template_error = _require_workflow_template_version_from_context(
            session,
            order=order,
            workflow=workflow,
            meta=workflow_meta,
        )
        if template_error:
            revision_error = _finalize_workflow_blocker(session, workflow, template_error)
            return _serialize_workflow(workflow), revision_error or template_error
        evidence_template_version_id, template_error = _resolve_evidence_template_version(
            evidence,
            workflow,
            workflow_meta,
            required_template_version_id=workflow_template_version_id,
        )
        if template_error:
            revision_error = _finalize_workflow_blocker(session, workflow, template_error)
            return _serialize_workflow(workflow), revision_error or template_error
        resolved_template_version_id = evidence_template_version_id or workflow_template_version_id or None
        workflow.draft_id = None
        workflow.confirmed_snapshot_id = None
        session.flush()
        _delete_downstream_after_sheet_change(session, order.id)
        draft = OrderSheetDraft(
            id=_new_id("ODS"),
            order_id=order.id,
            template_version_id=resolved_template_version_id,
            base_evidence_run_id=evidence.id,
            base_template_resolution_id=workflow_meta.get("template_id"),
            base_menu_snapshot_id=None,
            draft_sheet_json=dict(sheet),
            draft_state="saved",
            blockers_json=[],
            warnings_json=[],
            latest_patch_candidate_id=None,
            edited_by=_normalize_id(edited_by) or None,
            edited_at=_now(),
            created_at=_now(),
        )
        session.add(draft)
        workflow.draft_id = draft.id
        workflow.template_version_id = draft.template_version_id
        workflow.confirmed_snapshot_id = None
        workflow.state = "sheet_saved"
        workflow.headline = "シートが保存されました"
        workflow.primary_action = "run_bagging"
        workflow.blockers_json = []
        workflow.warnings_json = []
        workflow.last_transition_at = _now()
        meta = _workflow_meta(workflow)
        meta["template_version_id"] = draft.template_version_id
        meta["bagging_result_id"] = None
        meta["output_bundle_id"] = None
        _clear_pre_save_checks(meta)
        _write_workflow_meta(workflow, meta)
        revision_error = _finalize_workflow_mutation(session, workflow)
        if revision_error:
            return _serialize_workflow(workflow), revision_error
        return {
            "workflow": _serialize_workflow(workflow),
            "saved_sheet": _serialize_saved_sheet(draft),
            "pre_save_status": _pre_save_status_for_sheet(meta, sheet_hash),
        }, None


@workflow_command
def confirm_sheet_review(
    *,
    order_id: str,
    sheet: dict[str, Any],
) -> tuple[dict[str, Any] | None, str | None]:
    if not isinstance(sheet, dict):
        return None, "sheet_required"
    from src.services.sheet_quantity_value_service import editable_sheet
    sheet = editable_sheet(sheet)
    sheet_hash = _stable_json_hash(sheet)
    with session_scope() as session:
        order, error = _get_order_or_error(session, order_id)
        if error:
            return None, error
        workflow = _get_or_create_workflow(session, order.id)
        if not workflow.evidence_run_id:
            return None, "selected_ocr_required"
        meta = _workflow_meta(workflow)
        _, template_error = _require_existing_workflow_template_version(
            session, order=order, workflow=workflow, meta=meta,
        )
        if template_error:
            return None, template_error
        _set_pre_save_check(meta, "sheet_review", sheet_hash=sheet_hash)
        _write_workflow_meta(workflow, meta)
        revision_error = _finalize_workflow_mutation(session, workflow)
        if revision_error:
            return {"workflow": _serialize_workflow(workflow)}, revision_error
        return {
            "workflow": _serialize_workflow(workflow),
            "pre_save_checks": _workflow_pre_save_checks(meta),
            "pre_save_status": _pre_save_status_for_sheet(meta, sheet_hash),
        }, None


def get_sheet_pre_save_status(
    *,
    order_id: str,
    sheet: dict[str, Any],
) -> tuple[dict[str, Any] | None, str | None]:
    if not isinstance(sheet, dict):
        return None, "sheet_required"
    sheet_hash = _stable_json_hash(sheet)
    with session_scope() as session, session.no_autoflush:
        order, error = _get_order_or_error(session, order_id)
        if error:
            return None, error
        workflow = _get_workflow_readonly(session, order.id)
        if workflow is None:
            return {
                "workflow": _serialize_uninitialized_workflow(order),
                "pre_save_checks": {},
                "pre_save_status": _pre_save_status_for_sheet({}, sheet_hash),
            }, None
        meta = _workflow_meta(workflow)
        template_error = _selected_workflow_template_error(session, order, workflow)
        if template_error:
            return None, template_error
        service = _get_order_service_module()
        try:
            configured = service._capture_selected_order_config(session, order, read_only=True)
            quantity_issues = service._materialization_quantity_cell_issues(
                fields=sheet.get("fields"), rows_payload=sheet.get("rows"),
                template=configured["facility"]["fax_template"],
            )
            materialization = {"quantity_ready": not quantity_issues, "cell_issues": quantity_issues}
        except ValueError as exc:
            materialization = {"quantity_ready": False, "cell_issues": [], "error": str(exc)}
        return {
            "workflow": _serialize_workflow(workflow),
            "pre_save_checks": _workflow_pre_save_checks(meta),
            "pre_save_status": _pre_save_status_for_sheet(meta, sheet_hash),
            "materialization": materialization,
        }, None


def propose_sheet_auto_edit(
    *,
    order_id: str,
    sheet: dict[str, Any] | None = None,
    model: str | None = None,
    use_llm: bool = True,
    expected_revision: int | None = None,
    start_input: dict[str, Any] | None = None,
) -> tuple[dict[str, Any] | None, str | None]:
    if type(expected_revision) is not int or expected_revision < 0:
        return None, WORKFLOW_REVISION_REQUIRED
    with session_scope() as session:
        workflow = _get_workflow_readonly(session, order_id)
        if workflow is None:
            return None, "workflow_not_initialized"
        if _workflow_revision(workflow) != expected_revision:
            return None, WORKFLOW_REVISION_CONFLICT
        order, error = _get_order_or_error(session, order_id)
        if error:
            return None, error
        _, template_error = _require_existing_workflow_template_version(
            session, order=order, workflow=workflow, meta=_workflow_meta(workflow),
        )
        if template_error:
            return None, template_error
    service = _get_order_service_module()
    if start_input is None:
        try:
            start_input = service._capture_synchronous_cache_write_input(order_id)
        except ValueError as exc:
            return None, str(exc)
    if not isinstance(start_input, dict):
        return None, "sheet_auto_edit_start_input_missing"
    if start_input.get("workflow_revision") != expected_revision:
        return None, WORKFLOW_REVISION_CONFLICT
    with session_scope() as session:
        if not service._synchronous_cache_write_fence(session, order_id, start_input):
            return None, WORKFLOW_REVISION_CONFLICT
        order, error = _get_order_or_error(session, order_id)
        if error:
            return None, error
        workflow = _get_workflow(session, order.id)
        review_sheet = sheet if isinstance(sheet, dict) else None
        if review_sheet is None and workflow is not None and workflow.draft_id:
            draft = session.get(OrderSheetDraft, workflow.draft_id)
            if draft is not None and draft.order_id == order.id and isinstance(draft.draft_sheet_json, dict):
                review_sheet = dict(draft.draft_sheet_json)
        if review_sheet is None:
            return None, "sheet_required"
        document_uri = str(order.document_uri or "").strip()
    fax_image_png_base64, fax_image_meta = _render_order_fax_page_for_ai(
        document_uri, selected_pdf_receipt=start_input["selected_pdf_receipt"],
    )
    if fax_image_meta.get("status") != "attached":
        return None, str(fax_image_meta.get("error") or "document_render_failed")
    result = workflow_v2_sheet_review_service.propose_auto_sheet_edits(
        sheet=review_sheet,
        evidence_payload=None,
        model=model,
        use_llm=use_llm,
        fax_image_png_base64=fax_image_png_base64,
        fax_image_meta=fax_image_meta,
    )
    with session_scope() as session:
        if not service._synchronous_cache_write_fence(session, order_id, start_input):
            return None, WORKFLOW_REVISION_CONFLICT
    return result, None


@workflow_command
def start_sheet_auto_edit_job(
    *,
    order_id: str,
    sheet: dict[str, Any] | None = None,
    model: str | None = None,
    use_llm: bool = True,
) -> tuple[dict[str, Any] | None, str | None]:
    if not isinstance(sheet, dict):
        return None, "sheet_required"
    with session_scope() as session:
        workflow = _get_workflow_readonly(session, order_id)
        if workflow is None:
            return None, "workflow_not_initialized"
        if _workflow_revision(workflow) != _expected_workflow_revision.get():
            return None, WORKFLOW_REVISION_CONFLICT
        order, error = _get_order_or_error(session, order_id)
        if error:
            return None, error
        _, template_error = _require_existing_workflow_template_version(
            session, order=order, workflow=workflow, meta=_workflow_meta(workflow),
        )
        if template_error:
            return None, template_error
    service = _get_order_service_module()
    try:
        start_input = service._capture_synchronous_cache_write_input(order_id)
    except ValueError as exc:
        return None, str(exc)
    if not isinstance(start_input, dict):
        return None, "sheet_auto_edit_start_input_missing"
    job_id = _new_id("SAE")
    now = _now().isoformat()
    sheet_hash = _stable_json_hash(sheet)
    job = {
        "job_id": job_id,
        "order_id": order_id,
        "status": "running",
        "started_at": now,
        "updated_at": now,
        "finished_at": None,
        "error": None,
        "request": {
            "model": model,
            "use_llm": bool(use_llm),
            "sheet_hash": sheet_hash,
        },
        "result": None,
    }
    with session_scope() as session:
        if not service._synchronous_cache_write_fence(session, order_id, start_input):
            return None, WORKFLOW_REVISION_CONFLICT
        order, error = _get_order_or_error(session, order_id)
        if error:
            return None, error
        workflow = _get_workflow(session, order.id)
        if workflow is None:
            return None, "workflow_not_found"
        meta = _workflow_meta(workflow)
        job["workflow_completion_revision"] = _workflow_revision(workflow) + 1
        start_input["workflow_revision"] = job["workflow_completion_revision"]
        job["start_input"] = json.loads(json.dumps({
            key: value.isoformat() if isinstance(value, datetime) else value
            for key, value in start_input.items() if key not in {"evidence", "draft"}
        }, default=lambda value: value.isoformat()))
        meta[SHEET_AUTO_EDIT_JOB_META_KEY] = job
        _write_workflow_meta(workflow, meta)
        revision_error = _finalize_workflow_mutation(session, workflow)
        if revision_error:
            return {"workflow": _serialize_workflow(workflow)}, revision_error
        return {
            "workflow": _serialize_workflow(workflow),
            "job": _serialize_sheet_auto_edit_job(job),
        }, None


def run_sheet_auto_edit_job(
    *,
    order_id: str,
    job_id: str,
    sheet: dict[str, Any] | None = None,
    model: str | None = None,
    use_llm: bool = True,
    expected_revision: int | None,
) -> None:
    with session_scope() as session:
        workflow = _get_workflow(session, order_id)
        existing = _workflow_meta(workflow).get(SHEET_AUTO_EDIT_JOB_META_KEY) if workflow else None
        if not isinstance(existing, dict) or existing.get("job_id") != job_id:
            return
        start_input = copy.deepcopy(existing.get("start_input"))
        request = existing.get("request")
        if not isinstance(request, dict) or request.get("sheet_hash") != _stable_json_hash(sheet) or request.get("model") != model or request.get("use_llm") != bool(use_llm):
            return
    if not isinstance(start_input, dict) or start_input.get("workflow_revision") != expected_revision:
        return
    for key in ("order_lines_updated_at", "cache_updated_at"):
        if isinstance(start_input.get(key), str):
            start_input[key] = datetime.fromisoformat(start_input[key])
    def _write_job_patch(patch: dict[str, Any]) -> None:
        with session_scope() as session:
            source_failure = patch.get("error") if patch.get("status") == "failed" and patch.get("result") is None else None
            if not _get_order_service_module()._synchronous_cache_write_fence(session, order_id, start_input, source_failure=source_failure):
                return
            order, error = _get_order_or_error(session, order_id)
            if error:
                return
            workflow = _get_workflow(session, order.id)
            if workflow is None:
                return
            revision_error = _require_workflow_revision(session, workflow, expected_revision)
            if revision_error:
                return
            meta = _workflow_meta(workflow)
            existing = meta.get(SHEET_AUTO_EDIT_JOB_META_KEY)
            if not isinstance(existing, dict) or existing.get("job_id") != job_id:
                return
            next_job = dict(existing)
            next_job.update(patch)
            next_job["updated_at"] = _now().isoformat()
            next_job["workflow_result_revision"] = _workflow_revision(workflow) + 1
            meta[SHEET_AUTO_EDIT_JOB_META_KEY] = next_job
            _write_workflow_meta(workflow, meta)
            _finalize_workflow_mutation(session, workflow)

    try:
        result, error = propose_sheet_auto_edit(
            order_id=order_id,
            sheet=sheet,
            model=model,
            use_llm=use_llm,
            expected_revision=expected_revision,
            start_input=start_input,
        )
        if error:
            _write_job_patch(
                {
                    "status": "failed",
                    "finished_at": _now().isoformat(),
                    "error": error,
                    "result": None,
                }
            )
            return
        _write_job_patch(
            {
                "status": "done",
                "finished_at": _now().isoformat(),
                "error": None,
                "result": result if isinstance(result, dict) else {},
            }
        )
    except BaseException as exc:  # noqa: BLE001
        _write_job_patch(
            {
                "status": "failed",
                "finished_at": _now().isoformat(),
                "error": str(exc),
                "result": None,
            }
        )


def get_sheet_auto_edit_job(
    *,
    order_id: str,
    job_id: str | None = None,
) -> tuple[dict[str, Any] | None, str | None]:
    with session_scope() as session, session.no_autoflush:
        order, error = _get_order_or_error(session, order_id)
        if error:
            return None, error
        workflow = _get_workflow_readonly(session, order.id)
        if workflow is None:
            return None, "workflow_not_found"
        template_error = _selected_workflow_template_error(session, order, workflow)
        if template_error:
            return None, template_error
        meta = _workflow_meta(workflow)
        job = meta.get(SHEET_AUTO_EDIT_JOB_META_KEY)
        if not isinstance(job, dict):
            return None, "sheet_auto_edit_job_not_found"
        if job_id and job.get("job_id") != job_id:
            return None, "sheet_auto_edit_job_not_found"
        terminal = job.get("status") in {"done", "failed"}
        expected_revision = (
            job.get("workflow_result_revision") if terminal else job.get("workflow_completion_revision")
        )
        if not isinstance(expected_revision, int) or expected_revision != _workflow_revision(workflow):
            return {
                "job": _serialize_sheet_auto_edit_job(job),
                "diagnostic": {"error": WORKFLOW_REVISION_CONFLICT},
            }, None
        return {
            "job": _serialize_sheet_auto_edit_job(job),
            "result": job.get("result") if isinstance(job.get("result"), dict) else None,
        }, None


def _serialize_sheet_auto_edit_job(job: dict[str, Any]) -> dict[str, Any]:
    return {
        "job_id": job.get("job_id"),
        "order_id": job.get("order_id"),
        "status": job.get("status"),
        "started_at": job.get("started_at"),
        "updated_at": job.get("updated_at"),
        "finished_at": job.get("finished_at"),
        "error": job.get("error"),
        "workflow_completion_revision": job.get("workflow_completion_revision"),
        "workflow_result_revision": job.get("workflow_result_revision"),
        "request": job.get("request") if isinstance(job.get("request"), dict) else {},
    }


def _render_order_fax_page_for_ai(document_uri: str, *, selected_pdf_receipt: dict[str, Any]) -> tuple[str | None, dict[str, Any]]:
    document_uri = str(document_uri or "").strip()
    if not document_uri:
        return None, {"status": "missing_document_uri"}
    try:
        dpi = max(96, min(int(_runtime_setting("WORKFLOW_V2_AI_FAX_DPI", "140")), 220))
    except ValueError:
        dpi = 140
    try:
        max_pixels = max(1_000_000, int(_runtime_setting("WORKFLOW_V2_AI_FAX_MAX_PIXELS", "4500000")))
    except ValueError:
        max_pixels = 4_500_000
    try:
        from src.services.storage_service import load_selected_pdf_bytes
        pdf_bytes = load_selected_pdf_bytes(document_uri, selected_pdf_receipt)
        png_bytes = render_pdf_to_png_bytes(pdf_bytes=pdf_bytes, dpi=dpi, page=1, max_pixels=max_pixels)
    except Exception as exc:  # noqa: BLE001
        return None, {
            "status": "render_failed",
            "document_uri": document_uri,
            "error": str(exc),
        }
    return base64.b64encode(png_bytes).decode("ascii"), {
        "status": "attached",
        "document_uri": document_uri,
        "dpi": dpi,
        "max_pixels": max_pixels,
        "bytes": len(png_bytes),
    }


def _delete_downstream_after_sheet_change(session: Any, order_id: str) -> None:
    _delete_materialized_downstream_rows_for_order(session, order_id)
    _clear_downstream_references_before_delete(session, order_id, clear_evidence=False)
    session.query(OrderConfirmedSnapshot).filter(OrderConfirmedSnapshot.order_id == order_id).delete(synchronize_session=False)
    order_output_artifact_service.delete_artifacts_for_order(session, order_id)
    session.flush()


def _anomaly_review_for_sheet(meta: dict[str, Any], sheet: dict[str, Any] | None):
    from src.services.sheet_quantity_value_service import editable_sheet
    review = meta.get('anomaly_review')
    if not isinstance(review, dict):
        return None
    if sheet is None:
        return copy.deepcopy(review) if (review.get('source') == 'unsaved_sheet'
            and review.get('quantity_value_version') == 1 and review.get('sheet_hash')) else None
    if review.get('sheet_hash') != _stable_json_hash(editable_sheet(sheet)):
        return None
    return copy.deepcopy(review)


def _serialize_saved_sheet(row: OrderSheetDraft) -> dict[str, Any]:
    from src.services.sheet_quantity_value_service import editable_sheet
    return {
        "saved_sheet_id": row.id,
        "order_id": row.order_id,
        "template_version_id": row.template_version_id,
        "source_ocr_result_id": row.base_evidence_run_id,
        "sheet": editable_sheet(row.draft_sheet_json) if isinstance(row.draft_sheet_json, dict) else {},
        "state": row.draft_state,
        "edited_by": row.edited_by,
        "edited_at": _serialize_datetime(row.edited_at),
        "created_at": _serialize_datetime(row.created_at),
    }


def _saved_sheet_with_target_cell_map(
    *,
    order: Order,
    workflow: OrderWorkflowState,
    saved_sheet: OrderSheetDraft,
    evidence_payload: dict[str, Any] | None,
) -> dict[str, Any]:
    serialized = _serialize_saved_sheet(saved_sheet)
    sheet = serialized.get("sheet") if isinstance(serialized.get("sheet"), dict) else {}
    if isinstance(sheet.get("target_cell_map"), list) and sheet.get("target_cell_map"):
        return serialized

    if not isinstance(evidence_payload, dict):
        return serialized

    fields = [str(field or "").strip() for field in (sheet.get("fields") or [])]
    row_count = len(sheet.get("rows") or [])
    if not fields or row_count <= 0:
        return serialized

    meta = _workflow_meta(workflow)
    facility_id = _normalize_id(meta.get("facility_id") or order.facility_code)
    template_id = _normalize_id(meta.get("template_id"))
    if not facility_id:
        return serialized

    source_input = sheet.get("synchronous_write_input")
    if not isinstance(source_input, dict) or not isinstance(source_input.get("configured_input"), dict):
        serialized["projection_error"] = "saved_sheet_source_receipt_missing"
        return serialized
    if source_input.get("evidence_run_id") != saved_sheet.base_evidence_run_id or (source_input.get("evidence") or {}).get("payload_json") != evidence_payload:
        serialized["projection_error"] = "saved_sheet_evidence_lineage_mismatch"
        return serialized
    try:
        _get_order_service_module()._validate_selected_hakodate_artifacts(source_input["evidence"], source_input)
        from src.services.recognition_acceptance_service import payload_for_evidence
        reviewed_payload = payload_for_evidence(source_input["evidence"])
        assignment = _get_order_service_module()._build_hakodate_evidence_assignment_from_payload(  # noqa: SLF001
            order_id=order.id,
            facility_id=facility_id,
            template_id=template_id or None,
            payload=reviewed_payload,
            facility_config=source_input["configured_input"]["facility"],
        )
    except (ValueError, KeyError, TypeError) as exc:
        serialized["projection_error"] = str(exc)
        return serialized
    if not isinstance(assignment, dict):
        return serialized

    target_cells = list(assignment.get("target_cells") or [])
    aligned_sheet = _align_hakodate_sheet_payload_for_workflow(
        _get_order_service_module(),
        sheet,
        target_cells,
    )
    if aligned_sheet is not sheet:
        sheet = aligned_sheet
        fields = [str(field or "").strip() for field in (sheet.get("fields") or [])]
        row_count = len(sheet.get("rows") or [])

    target_cell_map = _compact_target_cell_map_for_sheet(
        target_cells=target_cells,
        fields=fields,
        row_count=row_count,
    )
    if target_cell_map:
        enriched_sheet = dict(sheet)
        enriched_sheet["target_cell_map"] = target_cell_map
        serialized["sheet"] = enriched_sheet
    return serialized


def _numeric_value(value: object) -> float | None:
    if value is None:
        return None
    text = str(value).strip().translate(str.maketrans("０１２３４５６７８９．", "0123456789."))
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
        return None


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
    from src.services import output_builder, menu_service
    if captured.get("initial_saved_import") is not None:
        session.info["materialization_initial_saved_input"] = captured
        original_meta = {"entries": [{"date": entry["menu_date"], "daypart": entry["daypart_key"],
                                      "menu_name": entry["menu_name"], "source": "monthly_menu"}
                                     for entry in captured["physical_menu_entries"]]}
    else:
        session.info.pop("materialization_initial_saved_input", None)
        lines = captured["order_lines"] if captured.get("read_projection_only") else captured["input_versions"]["order_lines"]
        original_meta = output_builder._build_ocr_menu_meta(_build_order_payload_for_outputs(order=order, lines=lines), configured["facility"], parsed_input=captured["evidence"]["payload_json"])
    names = list(dict.fromkeys(str(entry.get("menu_name") or "").strip() for entry in original_meta.get("entries", [])))
    captured["output_ocr_menu_entries"] = copy.deepcopy(original_meta.get("entries", []))
    captured["output_ocr_menu_defaults"] = menu_service.resolve_menu_defaults_in_session(session, names, order.facility_code)[0] if names else {}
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


def _canonical_payload_json(payload: object) -> str:
    def supported_date(value):
        if type(value) in (date, datetime):
            return value.isoformat()
        raise TypeError(f"Unsupported canonical payload type: {type(value).__name__}")

    return json.dumps(payload, ensure_ascii=False, sort_keys=True, default=supported_date, allow_nan=False)


def _canonical_payload_digest(payload: object) -> str:
    return hashlib.sha256(_canonical_payload_json(payload).encode("utf-8")).hexdigest()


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


class BaggingOutputUnresolved(ValueError):
    pass


def _build_bag_rows_for_candidate(*, order: Order, lines: list[dict[str, Any]], materialization_candidate: dict[str, Any]) -> list[dict[str, Any]]:
    order_payload = _build_order_payload_for_outputs(order=order, lines=lines)
    try:
        from src.services import output_builder  # noqa: PLC0415

        producer_input = {**materialization_candidate, "lines": copy.deepcopy(lines)}
        enriched_lines = output_builder.build_order_lines_for_outputs(order_payload, producer_candidate=producer_input)
        materialization_candidate["output_lines"] = copy.deepcopy(enriched_lines)
        materialization_candidate["output_menu_entries"] = copy.deepcopy(producer_input["output_menu_entries"])
        materialization_candidate["output_source_snapshot"] = copy.deepcopy(producer_input["output_source_snapshot"])
        configured = materialization_candidate["configured_input"]
        label_comparison = output_builder.capture_missing_label_comparison(configured, order.facility_code, enriched_lines)
        if label_comparison is not None:
            materialization_candidate["label_comparison"] = label_comparison
        bag_rows = output_builder.build_bag_payload_for_materialization(
            order_payload, order_lines=enriched_lines, configured_input=configured, label_comparison=label_comparison,
        )
        if not isinstance(bag_rows, list):
            raise BaggingOutputUnresolved("bagging_output_invalid")
        return bag_rows
    except Exception as exc:
        if isinstance(exc, BaggingOutputUnresolved):
            raise
        code = (
            MENU_AMOUNT_UNRESOLVED
            if isinstance(exc, MenuReadUnresolved)
            or (isinstance(exc, ValueError) and str(exc) == "derived_accessory_amount_unresolved")
            else "bagging_output_enrichment_failed"
        )
        import re
        reason = str(exc)
        safe_reason = reason if re.fullmatch(r"[a-z][a-z0-9_]{0,95}", reason) else "non_symbolic_error"
        logger.warning("Bagging output rejected: cause={} class={}", safe_reason,type(exc).__name__)
        raise BaggingOutputUnresolved(code) from exc


def _build_bagging_result_payload(
    *,
    order: Order,
    saved_sheet: OrderSheetDraft,
    materialization_candidate: dict[str, Any],
    processing_input: dict[str, Any] | None = None,
) -> dict[str, Any]:
    if not isinstance(processing_input, dict) or not isinstance(processing_input.get("evidence", {}).get("payload_json"), dict):
        raise BaggingOutputUnresolved("bagging_original_evidence_required")
    if not isinstance(processing_input.get("output_ocr_menu_entries"), list) or not isinstance(processing_input.get("output_ocr_menu_defaults"), dict):
        raise BaggingOutputUnresolved("bagging_original_menu_receipt_required")
    materialization_candidate["output_ocr_menu_entries"] = copy.deepcopy(processing_input["output_ocr_menu_entries"])
    materialization_candidate["output_ocr_menu_defaults"] = copy.deepcopy(processing_input["output_ocr_menu_defaults"])
    lines = [
        line
        for line in (materialization_candidate.get("lines") or [])
        if isinstance(line, dict) and not _is_excluded_aggregation_diet(line.get("diet_type"))
    ]
    quantity_cells = []
    total_quantity = 0.0
    for line_idx, line in enumerate(lines):
        numeric = _numeric_value(line.get("quantity_corrected"))
        if numeric is None:
            numeric = _numeric_value(line.get("quantity_original"))
        if numeric is None:
            continue
        total_quantity += numeric
        quantity_cells.append(
            {
                "line_index": line_idx,
                "source_row_index": line.get("source_row_index"),
                "date": line.get("date"),
                "daypart": line.get("daypart"),
                "menu_name": line.get("menu_name") or "",
                "diet_type": line.get("diet_type"),
                "area_id": line.get("area_id"),
                "quantity": numeric,
            }
        )
    bag_rows = _build_bag_rows_for_candidate(order=order, lines=lines, materialization_candidate=materialization_candidate)
    materialization_digest = _canonical_payload_digest(materialization_candidate)
    return json.loads(_canonical_payload_json({
        "bagging_result_id": _new_id("OBG"),
        "order_id": order.id,
        "source_saved_sheet_id": saved_sheet.id,
        "source_ocr_result_id": saved_sheet.base_evidence_run_id,
        "template_version_id": saved_sheet.template_version_id,
        "status": "ready",
        "materialization_candidate": materialization_candidate,
        "materialization_digest": materialization_digest,
        "summary": {
            "line_count": len(lines),
            "quantity_line_count": len(quantity_cells),
            "total_quantity": total_quantity,
            "bag_row_count": len(bag_rows),
        },
        "quantity_cells": quantity_cells,
        "bag_rows": bag_rows,
        "created_at": _now().isoformat(),
    }))


def _is_excluded_aggregation_diet(diet_type: object) -> bool:
    normalized = str(diet_type or "").strip().lower()
    return normalized in {"placeholder", "unknown"}


def _materialization_candidate_has_excluded_lines(candidate: object) -> bool:
    if not isinstance(candidate, dict):
        return False
    for line in candidate.get("lines") or []:
        if isinstance(line, dict) and _is_excluded_aggregation_diet(line.get("diet_type")):
            return True
    return False


def _bagging_result_has_excluded_materialization_lines(bagging_result: object) -> bool:
    if not isinstance(bagging_result, dict):
        return False
    return _materialization_candidate_has_excluded_lines(bagging_result.get("materialization_candidate"))


def _build_output_bundle_payload(*, order: Order, bagging_result: dict[str, Any]) -> dict[str, Any]:
    materialization_digest = order_output_artifact_service.validate_bagging_receipt(bagging_result)
    return {
        "output_bundle_id": _new_id("OOB"),
        "order_id": order.id,
        "source_bagging_result_id": bagging_result.get("bagging_result_id"),
        "source_saved_sheet_id": bagging_result.get("source_saved_sheet_id"),
        "source_ocr_result_id": bagging_result.get("source_ocr_result_id"),
        "template_version_id": bagging_result.get("template_version_id"),
        "materialization_digest": materialization_digest,
        "status": "review_ready",
        "artifacts": [],
        "created_at": _now().isoformat(),
    }


def _order_line_digest(line: OrderLine) -> str:
    payload = {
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
    return hashlib.sha256(json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()


def _serialize_materialized_order_line(line: OrderLine) -> dict[str, Any]:
    return {
        "id": line.id,
        "line_id": line.line_id,
        "date": line.date.isoformat() if line.date else None,
        "daypart": line.daypart,
        "menu_name": line.menu_name,
        "diet_type": line.diet_type,
        "area_id": line.area_id,
        "bag_type": line.bag_type,
        "quantity_original": line.quantity_original,
        "quantity_corrected": line.quantity_corrected,
        "change_note": line.change_note,
        "line_digest": line.line_digest,
    }


def _current_bagging_result(session: Any, row: OrderWorkflowState) -> dict[str, Any] | None:
    meta = _workflow_meta_with_step4_artifacts(session, row)
    result = meta.get("bagging_result")
    return dict(result) if isinstance(result, dict) else None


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


def get_saved_sheet(order_id: str) -> tuple[dict[str, Any] | None, str | None]:
    from src.services.sheet_quantity_value_service import editable_sheet
    with session_scope() as session, session.no_autoflush:
        order, error = _get_order_or_error(session, order_id)
        if error:
            return None, error
        from src.services.initial_saved_import_service import get_binding
        imported = get_binding(session, order_id)
        if imported is not None and imported["snapshot"]["evidence"] is None:
            draft = imported["snapshot"]["draft"]
            return {"saved_sheet_id": draft["id"], "order_id": draft["order_id"],
                    "template_version_id": draft["template_version_id"],
                    "source_ocr_result_id": draft["base_evidence_run_id"],
                    "sheet": editable_sheet(draft["draft_sheet_json"]), "state": draft["draft_state"],
                    "edited_by": draft["edited_by"], "edited_at": draft["edited_at"],
                    "created_at": draft["created_at"]}, None
        workflow = _get_workflow_readonly(session, order.id)
        if workflow is None:
            return None, "workflow_not_initialized"
        if not workflow.draft_id:
            return None, "saved_sheet_missing"
        draft = session.get(OrderSheetDraft, workflow.draft_id)
        if draft is None or draft.order_id != order.id:
            return None, "saved_sheet_missing"
        workflow_template_version_id, template_error = _require_existing_workflow_template_version(
            session, order=order, workflow=workflow, meta=_workflow_meta(workflow),
        )
        if template_error:
            return None, template_error
        draft_template_version_id = _normalize_id(draft.template_version_id)
        if workflow_template_version_id and draft_template_version_id != workflow_template_version_id:
            return None, "saved_sheet_template_mismatch"
        return _serialize_saved_sheet(draft), None


def build_sheet_from_selected_ocr(order_id: str, *, include_legacy_quantity_basis: bool = False) -> tuple[dict[str, Any] | None, str | None]:
    return build_sheet_from_ocr_evidence(order_id, include_legacy_quantity_basis=include_legacy_quantity_basis)


def build_sheet_from_ocr_evidence(
    order_id: str, *, evidence_run_override: dict[str, Any] | None = None,
    synchronous_write_input: dict[str, Any] | None = None,
    include_legacy_quantity_basis: bool = False,
) -> tuple[dict[str, Any] | None, str | None]:
    """Project a stored selected/candidate result without selecting or persisting it."""
    try:
        return _build_sheet_from_selected_ocr(
            order_id, evidence_run_override=evidence_run_override,
            synchronous_write_input=synchronous_write_input,
            include_legacy_quantity_basis=include_legacy_quantity_basis,
        )
    except (ValueError, CanonicalStoreError) as exc:
        return None, str(exc)


def _build_sheet_from_selected_ocr(
    order_id: str, *, evidence_run_override: dict[str, Any] | None = None,
    synchronous_write_input: dict[str, Any] | None = None,
    include_legacy_quantity_basis: bool = False,
) -> tuple[dict[str, Any] | None, str | None]:
    from src.services.initial_saved_import_service import get_binding
    from src.services.initial_saved_source_service import current_sheet_payload
    with session_scope() as session:
        imported = get_binding(session, order_id)
        if imported is not None:
            snapshot = imported["snapshot"]
            if snapshot["evidence"] is None:
                return None, "selected_ocr_required"
            if evidence_run_override is not None and evidence_run_override.get("id") != snapshot["evidence"]["id"]:
                return None, "initial_saved_import_candidate_not_selected"
            return {"order_id": order_id, "selected_ocr_result_id": snapshot["evidence"]["id"],
                    "sheet": current_sheet_payload(snapshot), "source": "initial_saved_import/v1"}, None
    from src.services.workflow_attempt_guard_service import (
        capture_current_sheet_input, bind_current_sheet_input, validate_current_sheet_input, snapshots_equal,
    )
    publication_input = capture_current_sheet_input(order_id)
    with session_scope() as session:
        order, error = _get_order_or_error(session, order_id)
        if error:
            return None, error
        workflow = _get_workflow_readonly(session, order.id)
        if workflow is None:
            return None, "workflow_not_initialized"
        if not workflow.evidence_run_id:
            return None, "selected_ocr_required"
        evidence_id = (
            _normalize_id(evidence_run_override.get("id"))
            if isinstance(evidence_run_override, dict) else workflow.evidence_run_id
        )
        evidence = session.get(OrderOcrEvidenceRun, evidence_id) if evidence_id else None
        if evidence is None or evidence.order_id != order.id:
            return None, "selected_ocr_missing"
        serialized = ocr_evidence_service._serialize_evidence_run(evidence, include_payload=True)
        if evidence_run_override is not None and not snapshots_equal(evidence_run_override, serialized):
            return None, "candidate_evidence_changed"
        evidence_snapshot = copy.deepcopy({column.key: getattr(evidence, column.key) for column in evidence.__table__.columns if column.computed is None})
        from src.services.recognition_acceptance_service import payload_for_evidence
        payload = payload_for_evidence(evidence)
        meta = _workflow_meta(workflow)
        context_error = _workflow_v2_projection_context_error(meta)
        if context_error:
            return None, context_error
        workflow_template_version_id, template_error = _require_existing_workflow_template_version(
            session,
            order=order,
            workflow=workflow,
            meta=meta,
        )
        if template_error:
            return None, template_error
        template_version_id, template_error = _resolve_evidence_template_version(
            evidence,
            workflow,
            meta,
            required_template_version_id=workflow_template_version_id,
        )
        if template_error:
            return None, template_error
        facility_id = _normalize_id(meta.get("facility_id"))
        template_id = _normalize_id(meta.get("template_id"))
        selected_ocr_result_id = evidence.id
        captured = _get_order_service_module()._capture_synchronous_cache_write_input(order.id, write_session=session)
        if not isinstance(captured, dict) or captured.get("evidence_run_id") != workflow.evidence_run_id:
            return None, "synchronous_input_missing"
        if synchronous_write_input is not None and any(
            not snapshots_equal(value, synchronous_write_input.get(key)) for key, value in captured.items()
        ):
            return None, "synchronous_input_conflict"
        rejection = ocr_evidence_service.evidence_run_selectability_error(evidence)
        if rejection:
            return None, rejection
    if not isinstance(payload, dict):
        return None, "selected_ocr_payload_missing"
    if not facility_id:
        return None, "facility_id_required"

    order_service_module = _get_order_service_module()
    try:
        order_service_module._validate_selected_hakodate_artifacts(serialized, captured)
    except ValueError as exc:
        return None, str(exc)
    assignment = order_service_module._build_hakodate_evidence_assignment_from_payload(  # noqa: SLF001
        order_id=order_id,
        facility_id=facility_id,
        template_id=template_id or None,
        payload=payload,
        facility_config=captured["configured_input"]["facility"],
    )
    if not isinstance(assignment, dict):
        return None, "assignment_unavailable"
    base_sheet, sheet_error = order_service_module._build_hakodate_weekly_menu_base_sheet(order_id, synchronous_write_input=captured)  # noqa: SLF001
    if sheet_error:
        return None, sheet_error
    if not isinstance(base_sheet, dict):
        return None, "sheet_unavailable"
    target_cells = list(assignment.get("target_cells") or [])
    base_sheet = _align_hakodate_sheet_payload_for_workflow(
        order_service_module,
        base_sheet,
        target_cells,
    )
    projected = order_service_module._apply_hakodate_sheet_output_to_sheet_payload(  # noqa: SLF001
        base_sheet=base_sheet,
        assignment=assignment,
        facility_config=_facility_config_with_expanded_cell_mode(
            captured["configured_input"]["facility"],
            meta.get("expanded_cell_copy_mode"),
        ),
        week_sheet_name=None,
        project_editable_quantities=False,
    )
    projected["source"] = "workflow_v2_selected_ocr_projection"
    projected["base_evidence_run_id"] = selected_ocr_result_id
    projected["template_version_id"] = template_version_id or None
    projected["selected_ocr_result_id"] = selected_ocr_result_id
    projected["template_id"] = template_id or projected.get("template_id")
    projected["expanded_cell_copy_mode"] = _normalize_expanded_cell_copy_mode(meta.get("expanded_cell_copy_mode"))
    target_cell_map = _compact_target_cell_map_for_sheet(
        target_cells=target_cells,
        fields=[str(field or "").strip() for field in (projected.get("fields") or [])],
        row_count=len(projected.get("rows") or []),
    )
    projected["target_cell_map"] = target_cell_map
    from src.services.sheet_quantity_value_service import editable_sheet
    legacy_quantity_basis = projected
    projected = editable_sheet(projected)
    # A candidate is not part of the selected-input receipt: re-read it as well.
    with session_scope() as session:
        validate_current_sheet_input(session, order_id, bind_current_sheet_input(
            {"order_id": order_id, "sheet": projected}, publication_input,
        ))
        current = session.get(OrderOcrEvidenceRun, selected_ocr_result_id, populate_existing=True)
        if current is None or not snapshots_equal(
            evidence_snapshot, {column.key: getattr(current, column.key) for column in current.__table__.columns if column.computed is None},
        ):
            return None, "candidate_evidence_changed"
        if not verify_selected_pdf_receipt(session, captured["selected_pdf_receipt"], read_only=True):
            return None, "selected_pdf_input_mismatch"
        order_service_module._validate_selected_hakodate_artifacts(serialized, captured)
    return {
        "order_id": order_id,
        "selected_ocr_result_id": selected_ocr_result_id,
        "sheet": projected,
        "target_cell_map": target_cell_map,
        "assignment_summary": assignment.get("metrics") if isinstance(assignment.get("metrics"), dict) else {},
        "blockers": list(projected.get("blockers") or []),
        "warnings": list(projected.get("warnings") or []),
        "source": "workflow_v2_selected_ocr_projection",
        **({"legacy_quantity_basis": legacy_quantity_basis} if include_legacy_quantity_basis else {}),
    }, None


@workflow_command
def run_bagging(order_id: str) -> tuple[dict[str, Any] | None, str | None]:
    with session_scope() as session:
        order, error = _get_order_or_error(session, order_id)
        if error:
            return None, error
        workflow = _get_workflow(session, order.id)
        if workflow is None or not workflow.draft_id:
            return None, "saved_sheet_required"
        draft = session.get(OrderSheetDraft, workflow.draft_id)
        if draft is None or draft.order_id != order.id:
            return None, "saved_sheet_missing"
        workflow_template_version_id, template_error = _require_existing_workflow_template_version(
            session, order=order, workflow=workflow, meta=_workflow_meta(workflow),
        )
        if template_error:
            return None, template_error
        draft_template_version_id = _normalize_id(draft.template_version_id)
        if workflow_template_version_id and draft_template_version_id != workflow_template_version_id:
            return None, "saved_sheet_template_mismatch"
        materialization_candidate = _build_materialization_candidate_for_saved_sheet(session=session, order=order, saved_sheet=draft)
        if not isinstance(materialization_candidate, dict):
            return None, "saved_sheet_materialization_failed"
        materialization_error = _normalize_id(materialization_candidate.get("error"))
        if materialization_error:
            return None, materialization_error
        if not materialization_candidate.get("lines"):
            return None, "draft_lines_empty"
        if candidate_menu_amount_resolution(order, materialization_candidate)["status"] == "unresolved":
            return None, MENU_AMOUNT_UNRESOLVED
        bagging_start_input = materialization_candidate.pop("synchronous_write_input")
        try:
            bagging_result = _build_bagging_result_payload(
                order=order,
                saved_sheet=draft,
                materialization_candidate=materialization_candidate,
                processing_input=bagging_start_input,
            )
            output_bundle = _build_output_bundle_payload(order=order, bagging_result=bagging_result)
        except (BaggingOutputUnresolved, order_output_artifact_service.BaggingReceiptInvalid) as exc:
            return None, str(exc)
        from src.services import output_builder
        try:
            output_builder._validate_output_sources(materialization_candidate["output_source_snapshot"])
            if materialization_candidate.get("label_comparison") is not None:
                output_builder.validate_output_label_comparison(materialization_candidate["label_comparison"])
        except ValueError as exc:
            return None, str(exc)
        order_output_artifact_service.save_bagging_result_artifact(session, payload=bagging_result)
        order_output_artifact_service.save_output_bundle_artifact(session, payload=output_bundle)
        meta = _workflow_meta(workflow)
        meta["bagging_input_proof"] = {
            "bagging_result_id": bagging_result["bagging_result_id"],
            "materialization_digest": bagging_result["materialization_digest"],
            "owned_revision": _workflow_revision(workflow),
            "start_input": json.loads(json.dumps({key: value for key, value in bagging_start_input.items() if key not in {"evidence", "draft"}}, default=lambda value: value.isoformat())),
        }
        meta["bagging_result_id"] = bagging_result["bagging_result_id"]
        meta["bagging_result"] = None
        meta["anomaly_review_id"] = None
        meta["anomaly_review"] = None
        meta["output_bundle_id"] = output_bundle["output_bundle_id"]
        meta["output_bundle"] = None
        _write_workflow_meta(workflow, meta)
        workflow.state = "output_review"
        workflow.headline = "袋分け結果と出力内容を確認してください"
        workflow.primary_action = "final_confirm"
        workflow.blockers_json = []
        workflow.warnings_json = []
        workflow.last_transition_at = _now()
        revision_error = _finalize_workflow_mutation(session, workflow)
        if revision_error:
            return {"workflow": _serialize_workflow(workflow)}, revision_error
        return {
            "workflow": _serialize_workflow(workflow),
            "bagging_result": bagging_result,
            "output_bundle": output_bundle,
        }, None


@workflow_command
def run_sheet_anomaly_review(
    order_id: str,
    *,
    sheet: dict[str, Any] | None = None,
    model: str | None = None,
    use_llm: bool | None = None,
) -> tuple[dict[str, Any] | None, str | None]:
    with session_scope() as session:
        order, error = _get_order_or_error(session, order_id)
        if error:
            return None, error
        workflow = _get_or_create_workflow(session, order.id)
        template_error = _selected_workflow_template_error(session, order, workflow)
        if template_error:
            return None, template_error
        review_sheet = sheet if isinstance(sheet, dict) else None
        if review_sheet is None and not workflow.draft_id:
            return None, "saved_sheet_required"
        draft = session.get(OrderSheetDraft, workflow.draft_id) if workflow.draft_id else None
        source_saved_sheet_id = None
        if review_sheet is None:
            if draft is None or draft.order_id != order.id:
                return None, "saved_sheet_missing"
            workflow_template_version_id, template_error = _require_existing_workflow_template_version(
                session, order=order, workflow=workflow, meta=_workflow_meta(workflow),
            )
            if template_error:
                return None, template_error
            draft_template_version_id = _normalize_id(draft.template_version_id)
            if workflow_template_version_id and draft_template_version_id != workflow_template_version_id:
                return None, "saved_sheet_template_mismatch"
            review_sheet = draft.draft_sheet_json if isinstance(draft.draft_sheet_json, dict) else {}
            source_saved_sheet_id = draft.id
        from src.services.sheet_quantity_value_service import editable_sheet
        review_sheet = editable_sheet(review_sheet)
        anomaly_review = workflow_v2_sheet_review_service.build_sheet_anomaly_report(
            sheet=review_sheet,
            evidence_payload=None,
            model=model,
            use_llm=use_llm,
        )
        sheet_hash = _stable_json_hash(review_sheet)
        anomaly_review_id = _new_id("OAR")
        anomaly_review["anomaly_review_id"] = anomaly_review_id
        anomaly_review["source_saved_sheet_id"] = source_saved_sheet_id
        anomaly_review["source"] = "unsaved_sheet" if sheet is not None else "saved_sheet"
        anomaly_review["source_bagging_result_id"] = None
        anomaly_review["sheet_hash"] = sheet_hash
        anomaly_review['quantity_value_version'] = 1
        meta = _workflow_meta(workflow)
        if sheet is None:
            meta["anomaly_review_id"] = anomaly_review_id
            meta["anomaly_review"] = anomaly_review
        else:
            meta["anomaly_review_id"] = anomaly_review_id
            meta["anomaly_review"] = anomaly_review
        _set_pre_save_check(
            meta,
            "anomaly_review",
            sheet_hash=sheet_hash,
            payload={"anomaly_review_id": anomaly_review_id},
        )
        _write_workflow_meta(workflow, meta)
        revision_error = _finalize_workflow_mutation(session, workflow)
        if revision_error:
            return {"workflow": _serialize_workflow(workflow)}, revision_error
        return {
            "workflow": _serialize_workflow(workflow),
            "anomaly_review": anomaly_review,
            "pre_save_checks": _workflow_pre_save_checks(meta),
            "pre_save_status": _pre_save_status_for_sheet(meta, sheet_hash),
        }, None


@workflow_command
def dismiss_sheet_anomaly_warning(
    *,
    order_id: str,
    sheet: dict[str, Any],
    warning: dict[str, Any],
) -> tuple[dict[str, Any] | None, str | None]:
    if not isinstance(sheet, dict):
        return None, "sheet_required"
    if not isinstance(warning, dict):
        return None, "anomaly_warning_required"
    from src.services.sheet_quantity_value_service import editable_sheet
    sheet = editable_sheet(sheet)
    sheet_hash = _stable_json_hash(sheet)
    with session_scope() as session:
        order, error = _get_order_or_error(session, order_id)
        if error:
            return None, error
        workflow = _get_or_create_workflow(session, order.id)
        if not workflow.evidence_run_id:
            return None, "selected_ocr_required"
        meta = _workflow_meta(workflow)
        anomaly_review = meta.get("anomaly_review")
        if not isinstance(anomaly_review, dict):
            return None, "anomaly_review_required"
        review_hash = _normalize_id(anomaly_review.get("sheet_hash"))
        warnings = anomaly_review.get("warnings")
        if not isinstance(warnings, list):
            return None, "anomaly_review_warnings_missing"
        next_warnings, removed = _remove_first_matching_sheet_anomaly_warning(warnings, warning)
        if not removed:
            return None, "anomaly_warning_not_found"
        dismissed = anomaly_review.get("dismissed_warnings")
        dismissed_warnings = [item for item in dismissed if isinstance(item, dict)] if isinstance(dismissed, list) else []
        next_review = dict(anomaly_review)
        next_review["warnings"] = next_warnings
        next_review["dismissed_warnings"] = dismissed_warnings + [
            {
                "warning": dict(warning),
                "dismissed_at": _now().isoformat(),
            }
        ]
        next_review["summary"] = {
            **(next_review.get("summary") if isinstance(next_review.get("summary"), dict) else {}),
            "warning_count": len(next_warnings),
            "dismissed_warning_count": len(next_review["dismissed_warnings"]),
        }
        next_review["sheet_hash"] = review_hash or sheet_hash
        anomaly_review_id = _normalize_id(next_review.get("anomaly_review_id")) or _new_id("OAR")
        next_review["anomaly_review_id"] = anomaly_review_id
        meta["anomaly_review_id"] = anomaly_review_id
        meta["anomaly_review"] = next_review
        _set_pre_save_check(
            meta,
            "anomaly_review",
            sheet_hash=sheet_hash,
            payload={"anomaly_review_id": anomaly_review_id},
        )
        _write_workflow_meta(workflow, meta)
        revision_error = _finalize_workflow_mutation(session, workflow)
        if revision_error:
            return {"workflow": _serialize_workflow(workflow)}, revision_error
        return {
            "workflow": _serialize_workflow(workflow),
            "anomaly_review": next_review,
            "pre_save_checks": _workflow_pre_save_checks(meta),
            "pre_save_status": _pre_save_status_for_sheet(meta, sheet_hash),
        }, None


def _prepare_output_review(order_id: str) -> tuple[dict[str, Any] | None, str | None]:
    with session_scope() as session:
        order, error = _get_order_or_error(session, order_id)
        if error:
            return None, error
        workflow = _get_or_create_workflow(session, order.id)
        bagging_result = _current_bagging_result(session, workflow)
        if not bagging_result:
            return None, "bagging_result_required"
        if _bagging_result_has_excluded_materialization_lines(bagging_result):
            return None, "bagging_result_stale_template_columns"
        workflow_template_version_id, template_error = _require_existing_workflow_template_version(
            session, order=order, workflow=workflow, meta=_workflow_meta(workflow),
        )
        if template_error:
            return None, template_error
        bagging_template_version_id = _normalize_id(bagging_result.get("template_version_id"))
        if workflow_template_version_id and bagging_template_version_id != workflow_template_version_id:
            return None, "bagging_result_template_mismatch"
        output_bundle = _build_output_bundle_payload(order=order, bagging_result=bagging_result)
        order_output_artifact_service.save_output_bundle_artifact(session, payload=output_bundle)
        meta = _workflow_meta(workflow)
        meta["output_bundle_id"] = output_bundle["output_bundle_id"]
        meta["output_bundle"] = None
        _write_workflow_meta(workflow, meta)
        workflow.state = "output_review"
        workflow.headline = "出力内容を確認してください"
        workflow.primary_action = "final_confirm"
        workflow.blockers_json = []
        workflow.warnings_json = []
        workflow.last_transition_at = _now()
        revision_error = _finalize_workflow_mutation(session, workflow)
        if revision_error:
            return {"workflow": _serialize_workflow(workflow)}, revision_error
        return {
            "workflow": _serialize_workflow(workflow),
            "bagging_result": bagging_result,
            "output_bundle": output_bundle,
        }, None


@workflow_command
def confirm_bagging(order_id: str) -> tuple[dict[str, Any] | None, str | None]:
    return _prepare_output_review(order_id)


@workflow_command
def prepare_output_review(order_id: str) -> tuple[dict[str, Any] | None, str | None]:
    return _prepare_output_review(order_id)


@workflow_command
def final_confirm(
    order_id: str, *, confirmed_by: str | None = None
) -> tuple[dict[str, Any] | None, str | None]:
    with session_scope() as session:
        order, error = _get_order_or_error(session, order_id)
        if error:
            return None, error
        workflow = _get_workflow(session, order.id)
        if workflow is None:
            return None, "output_review_required"
        meta = _workflow_meta_with_step4_artifacts(session, workflow)
        output_bundle = meta.get("output_bundle") if isinstance(meta.get("output_bundle"), dict) else None
        bagging_result = meta.get("bagging_result") if isinstance(meta.get("bagging_result"), dict) else None
        if not output_bundle:
            return None, "output_review_required"
        if _bagging_result_has_excluded_materialization_lines(bagging_result):
            return None, "bagging_result_stale_template_columns"
        if not workflow.draft_id:
            return None, "saved_sheet_required"
        draft = session.get(OrderSheetDraft, workflow.draft_id)
        if draft is None or draft.order_id != order.id:
            return None, "saved_sheet_missing"
        workflow_template_version_id, template_error = _require_existing_workflow_template_version(
            session, order=order, workflow=workflow, meta=meta,
        )
        if template_error:
            return None, template_error
        draft_template_version_id = _normalize_id(draft.template_version_id)
        if workflow_template_version_id and draft_template_version_id != workflow_template_version_id:
            return None, "saved_sheet_template_mismatch"
        bagging_template_version_id = _normalize_id(bagging_result.get("template_version_id")) if isinstance(bagging_result, dict) else None
        output_template_version_id = _normalize_id(output_bundle.get("template_version_id")) if isinstance(output_bundle, dict) else None
        output_source_bagging_result_id = _normalize_id(output_bundle.get("source_bagging_result_id")) if isinstance(output_bundle, dict) else None
        bagging_result_id = _normalize_id(bagging_result.get("bagging_result_id")) if isinstance(bagging_result, dict) else None
        output_source_saved_sheet_id = _normalize_id(output_bundle.get("source_saved_sheet_id")) if isinstance(output_bundle, dict) else None
        bagging_source_saved_sheet_id = _normalize_id(bagging_result.get("source_saved_sheet_id")) if isinstance(bagging_result, dict) else None
        if workflow_template_version_id and bagging_template_version_id != workflow_template_version_id:
            return None, "bagging_result_template_mismatch"
        if workflow_template_version_id and output_template_version_id != workflow_template_version_id:
            return None, "output_bundle_template_mismatch"
        if not bagging_result_id or output_source_bagging_result_id != bagging_result_id:
            return None, "output_bundle_source_mismatch"
        if output_source_saved_sheet_id and output_source_saved_sheet_id != draft.id:
            return None, "output_bundle_source_mismatch"
        if bagging_source_saved_sheet_id and bagging_source_saved_sheet_id != draft.id:
            return None, "bagging_result_source_mismatch"
        materialization_candidate = bagging_result.get("materialization_candidate") if isinstance(bagging_result, dict) else None
        if not isinstance(materialization_candidate, dict):
            return None, "output_bundle_materialization_missing"
        output_materialization_digest = _normalize_id(output_bundle.get("materialization_digest"))
        if output_materialization_digest:
            actual_materialization_digest = _canonical_payload_digest(materialization_candidate)
            if actual_materialization_digest != output_materialization_digest:
                return None, "output_bundle_materialization_mismatch"
        materialization_error = _normalize_id(materialization_candidate.get("error"))
        if materialization_error:
            return None, materialization_error
        if not materialization_candidate.get("lines"):
            return None, "draft_lines_empty"
        if candidate_menu_amount_resolution(order, materialization_candidate)["status"] == "unresolved":
            return None, MENU_AMOUNT_UNRESOLVED
        order_service_module = _get_order_service_module()
        proof = meta.get("bagging_input_proof")
        captured = _restore_bagging_write_input(proof, _workflow_revision(workflow))
        if captured is None or proof.get("bagging_result_id") != bagging_result_id or proof.get("materialization_digest") != _canonical_payload_digest(materialization_candidate):
            return None, "bagging_input_proof_missing"
        materialization_candidate = copy.deepcopy(materialization_candidate)
        materialization_candidate["synchronous_write_input"] = captured
        try:
            order_service_module._materialize_confirmed_lines_from_candidate(  # noqa: SLF001
                session,
                order,
                materialization_candidate,
            )
        except Exception as exc:  # noqa: BLE001
            session.rollback()
            return None, f"saved_sheet_materialization_failed:{exc}"
        session.flush()
        materialized_lines = (
            session.query(OrderLine)
            .filter(OrderLine.order_id == order.id)
            .order_by(OrderLine.date, OrderLine.daypart, OrderLine.menu_name, OrderLine.id)
            .all()
        )
        for line in materialized_lines:
            line.line_digest = _order_line_digest(line)
        order.status = "確定"
        invalidate_orders_cache = getattr(order_service_module, "_invalidate_orders_cache", None)
        if callable(invalidate_orders_cache):
            invalidate_orders_cache()
        snapshot_json = {
            "source": "workflow_v2",
            "order_id": order.id,
            "template_version_id": draft_template_version_id or workflow_template_version_id or None,
            "selected_ocr_result_id": workflow.evidence_run_id,
            "saved_sheet_id": draft.id,
            "saved_sheet": draft.draft_sheet_json if isinstance(draft.draft_sheet_json, dict) else {},
            "bagging_result": bagging_result,
            "output_bundle": output_bundle,
            "materialization_candidate": materialization_candidate,
            "order_lines": [_serialize_materialized_order_line(line) for line in materialized_lines],
        }
        digest = hashlib.sha256(
            json.dumps(snapshot_json, ensure_ascii=False, sort_keys=True).encode("utf-8")
        ).hexdigest()
        snapshot = OrderConfirmedSnapshot(
            id=_new_id("OCS"),
            order_id=order.id,
            template_version_id=draft_template_version_id or workflow_template_version_id or None,
            draft_id=draft.id,
            saved_sheet_id=draft.id,
            bagging_result_id=bagging_result_id,
            output_bundle_id=_normalize_id(output_bundle.get("output_bundle_id")),
            snapshot_digest=digest,
            snapshot_json=snapshot_json,
            confirmed_by=_normalize_id(confirmed_by) or None,
            confirmed_at=_now(),
            created_at=_now(),
        )
        session.add(snapshot)
        session.flush()
        for line in materialized_lines:
            line.confirmed_snapshot_id = snapshot.id
        output_bundle = {**output_bundle, "confirmed_snapshot_id": snapshot.id}
        order_output_artifact_service.replace_output_bundle_payload(
            session,
            artifact_id=_normalize_id(output_bundle.get("output_bundle_id")) or "",
            payload=output_bundle,
            expected_order_id=order.id,
        )
        meta.pop("bagging_input_proof", None)
        meta["output_bundle"] = None
        _write_workflow_meta(workflow, meta)
        workflow.confirmed_snapshot_id = snapshot.id
        workflow.state = "confirmed"
        workflow.headline = "注文が確定されました"
        workflow.primary_action = None
        workflow.blockers_json = []
        workflow.warnings_json = []
        workflow.last_transition_at = _now()
        revision_error = _finalize_workflow_mutation(session, workflow)
        if revision_error:
            return _serialize_workflow(workflow), revision_error
        return {
            "workflow": _serialize_workflow(workflow),
            "confirmed_snapshot_id": snapshot.id,
            "snapshot_digest": digest,
        }, None


@_measure_inspection
def get_inspection(order_id: str, *, include_ocr_results: bool = False, history_details: bool = True, include_order_header: bool = False) -> tuple[dict[str, Any] | None, str | None]:
    from src.services.canonical_ocr_artifact_service import _EvidenceAnalysis
    analysis = _EvidenceAnalysis()
    with session_scope() as session, session.no_autoflush, retain_read_models(session), \
            ocr_evidence_service._EvidenceReadOperation(session) as read_operation:
        _inspection_next("order")
        order, error = _get_order_or_error(session, order_id)
        if error:
            return None, error
        _inspection_next("workflow_template")
        workflow = _get_workflow_readonly(session, order.id)
        if workflow is not None:
            template_error = _selected_workflow_template_error(session, order, workflow)
            if template_error:
                return None, template_error
        _inspection_next("history_query")
        ocr_results = read_history(session, order.id) if history_details else read_history_summary(session, order.id)
        selected_evidence = None
        from src.services.recognition_acceptance_service import KEY
        for index, row in enumerate(ocr_results):
            selected = workflow is not None and row.id == workflow.evidence_run_id
            accepted = history_details and KEY in (getattr(row, "artifact_manifest_json", None) or {})
            if selected or accepted:
                canonical = session.get(OrderOcrEvidenceRun, row.id)
                if canonical is None or canonical.order_id != order.id:
                    return None, "ocr_result_not_found"
                ocr_results[index] = canonical
                if selected:
                    selected_evidence = canonical
        _inspection_next("saved_sheet", count=len(ocr_results))
        saved_sheet = None
        saved_sheet_hash = ""
        if workflow is not None and workflow.draft_id:
            draft = session.get(OrderSheetDraft, workflow.draft_id)
            if draft is not None and draft.order_id == order.id:
                evidence_payload = None
                evidence_id = _normalize_id(draft.base_evidence_run_id)
                if evidence_id:
                    evidence = session.get(OrderOcrEvidenceRun, evidence_id)
                    if evidence is not None and evidence.order_id == order.id and isinstance(evidence.payload_json, dict):
                        evidence_payload = evidence.payload_json
                saved_sheet = _saved_sheet_with_target_cell_map(
                    order=order,
                    workflow=workflow,
                    saved_sheet=draft,
                    evidence_payload=evidence_payload,
                )
                saved_sheet_payload = saved_sheet.get("sheet") if isinstance(saved_sheet, dict) else None
                saved_sheet_hash = _stable_json_hash(saved_sheet_payload) if isinstance(saved_sheet_payload, dict) else ""
        _inspection_next("artifacts")
        inspection_meta = (
            _recover_confirmed_artifacts_from_snapshot(
                order=order,
                workflow=workflow,
                meta=_workflow_meta_with_step4_artifacts(session, workflow),
                session=session,
                saved_sheet=draft if workflow is not None and workflow.draft_id else None,
            )
            if workflow is not None
            else {}
        )
        _inspection_next("response_serialization")
        current_anomaly_review = _anomaly_review_for_sheet(
            _workflow_meta(workflow), draft.draft_sheet_json if workflow.draft_id and draft is not None else None,
        ) if workflow is not None else None
        if workflow is not None:
            checked_workflow = _inspection_call(
                "workflow_serialize", _serialize_workflow_checked, session,
                order=order, workflow=workflow,
                _analysis=analysis,
                _read_context=(order, workflow),
                _read_operation=read_operation,
            )
        else:
            checked_workflow = _inspection_call(
                "workflow_serialize", _serialize_uninitialized_workflow, order,
            )
        result = {
            "order_id": order.id,
            "source": "workflow_v2_inspection",
            "workflow": _workflow_read_projection(
                session, order, workflow,
                _analysis=analysis, _checked_workflow=checked_workflow,
                _read_operation=read_operation,
            ),
            "ocr_results": [
                _inspection_call(
                    "ocr_row_serialize", _serialize_ocr_result, row, selected=row.id == (workflow.evidence_run_id if workflow is not None else None),
                    _analysis=analysis if workflow is not None and row.id == workflow.evidence_run_id else _EvidenceAnalysis(),
                    include_execution_details=history_details,
                    _read_operation=read_operation if workflow is not None and row.id == workflow.evidence_run_id else None,
                )
                if history_details or (workflow is not None and row.id == workflow.evidence_run_id)
                else {
                    "ocr_result_id": row.id,
                    "order_id": row.order_id,
                    "template_version_id": row.template_version_id,
                    "schema_version": row.schema_version,
                    "producer_version": row.producer_version,
                    "source": row.source,
                    "status": row.status,
                    "selected": False,
                    "artifact_digest": row.artifact_digest,
                    "created_at": _serialize_datetime(row.created_at),
                    "detail_state": "not_loaded",
                }
                for row in ocr_results
            ],
            "saved_sheet": saved_sheet,
            "artifact_lineage": {
                "selected_ocr_result_id": workflow.evidence_run_id if workflow is not None else None,
                "saved_sheet_id": workflow.draft_id if workflow is not None else None,
                "confirmed_snapshot_id": workflow.confirmed_snapshot_id if workflow is not None else None,
                "bagging_result_id": (
                    inspection_meta.get("bagging_result_id") if workflow is not None else None
                ),
                "anomaly_review_id": (
                    _workflow_meta(workflow).get("anomaly_review_id") if workflow is not None else None
                ),
                "output_bundle_id": (
                    inspection_meta.get("output_bundle_id") if workflow is not None else None
                ),
            },
            "bagging_result": inspection_meta.get("bagging_result") if workflow is not None else None,
            "anomaly_review": current_anomaly_review,
            "pre_save_checks": _workflow_pre_save_checks(_workflow_meta(workflow)) if workflow is not None else {},
            "pre_save_status": (
                _pre_save_status_for_sheet(_workflow_meta(workflow), saved_sheet_hash)
                if workflow is not None and saved_sheet_hash
                else None
            ),
            "output_bundle": inspection_meta.get("output_bundle") if workflow is not None else None,
        }
        if include_order_header:
            from src.services.order_serialization_service import serialize_workflow_order_header
            result["order_header"] = serialize_workflow_order_header(order)
        if include_ocr_results:
            _inspection_next("candidate_projection")
            serialized_rows = {row.id: serialized for row, serialized in zip(ocr_results, result["ocr_results"])}
            candidates, error = _project_ocr_candidates(
                session, order=order, workflow=workflow, rows=ocr_results, serialized_rows=serialized_rows,
                _analysis=analysis, checked_workflow=checked_workflow if workflow is not None else None,
                _read_operation=read_operation,
            )
            if error:
                return None, error
            result["ocr_candidates"] = candidates
        _inspection_next("session_exit")
        return result, None


def get_inspection_detail(order_id: str, evidence_id: str) -> tuple[dict[str, Any] | None, str | None]:
    with session_scope() as session, session.no_autoflush, retain_read_models(session):
        order, error = _get_order_or_error(session, order_id)
        if error:
            return None, error
        workflow = _get_workflow_readonly(session, order.id)
        if workflow is not None:
            template_error = _selected_workflow_template_error(session, order, workflow)
            if template_error:
                return None, template_error
        row = session.query(OrderOcrEvidenceRun).filter(
            OrderOcrEvidenceRun.order_id == order.id, OrderOcrEvidenceRun.id == evidence_id,
        ).one_or_none()
        if row is None:
            return None, "ocr_result_not_found"
        result = _serialize_ocr_result(
            row, selected=workflow is not None and row.id == workflow.evidence_run_id,
        )
        result["workflow_revision"] = _workflow_revision(workflow) if workflow is not None else 0
        return result, None
