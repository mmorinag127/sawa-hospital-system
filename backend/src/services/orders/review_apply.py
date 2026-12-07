"""Order review, submitted sheet adoption, and exact saves."""

from typing import Any
from copy import deepcopy
from loguru import logger
from datetime import datetime
from sqlalchemy import select, func
from src.db import session_scope
from src.models.order import Order, OrderLine
from src.services.notification_service import record_event
from src.services import ocr_revision_store
from src.services import apply_gate_service, draft_sheet_service
from src.services.fax_extractor import rows_from_markdown
from src.services.ocr_job_service import (
    get_recorded_order_job_bindings,
    describe_job_state as describe_ocr_job_state,
)
from .confirmation import apply_latest_draft
from .current_sheet import (
    _current_sheet_revision_id,
    _draft_record_is_authoritative_current_sheet,
    _sheet_revision_conflict_detail,
    get_ocr_sheet,
)
from .drafts import _dedupe_str_tokens, persist_sheet_draft
from .primitives import (
    _coerce_table_cell,
    _draft_fields_look_generic,
    _field_from_header,
    _field_label,
    _get_row_fields,
    _parse_revision_datetime,
    _read_reparse_bool_env,
    _read_reparse_int_env,
    _row_fields_from_template,
)
from .repository import _load_order_ocr_cache
from .revisions import (
    _append_edited_ocr_revision,
    _current_sheet_revision_id_from_payload,
    _lines_timestamp_conflict_detail,
    _normalize_sheet_revision_snapshot,
    _select_order_sheet_revision,
    _sheet_digest,
)
from .runtime import _capture_synchronous_cache_write_input
from .sheet_cells import _CanonicalOcrProjectionError
from .sheet_review import _REVIEW_REASON_MESSAGES as _REVIEW_REASON_MESSAGES, _review_reason_details
from .workflow import _acknowledge_current_candidate_after_authoritative_action


def _extract_order_draft_state(
    order_id: str,
    payload: dict[str, Any] | None,
    *,
    lines_updated_at: datetime | None = None,
) -> dict[str, Any]:
    latest_draft = draft_sheet_service.get_selected_sheet_draft(order_id)
    if not _draft_record_is_authoritative_current_sheet(latest_draft):
        latest_draft = None
    latest_draft_payload = (
        latest_draft.get("draft_sheet_json")
        if isinstance(latest_draft, dict) and isinstance(latest_draft.get("draft_sheet_json"), dict)
        else latest_draft
        if isinstance(latest_draft, dict)
        else None
    )
    latest_draft_has_rows = bool(
        isinstance(latest_draft_payload, dict)
        and isinstance(latest_draft_payload.get("rows"), list)
        and bool(latest_draft_payload.get("rows"))
    )
    latest_revision = (
        _select_order_sheet_revision(order_id=order_id, payload=payload, exact_only=True)
        if latest_draft_has_rows
        else None
    )
    latest_revision_id = (
        str(latest_revision.get("revision_id") or "").strip()
        if isinstance(latest_revision, dict)
        else ""
    )
    draft_updated_at = (
        str((latest_draft or {}).get("edited_at") or "").strip()
        if isinstance(latest_draft, dict)
        else ""
    )
    draft_updated_at_dt = _parse_revision_datetime(draft_updated_at)
    reparse_debug = payload.get("_reparse_debug") if isinstance(payload, dict) else None
    reject_reasons: list[str] = []
    if isinstance(reparse_debug, dict):
        raw_reject_reasons = reparse_debug.get("reject_reasons")
        if isinstance(raw_reject_reasons, list):
            reject_reasons = [
                str(item).strip()
                for item in raw_reject_reasons
                if str(item).strip()
            ]
        if not reject_reasons:
            error = str(reparse_debug.get("error") or "").strip()
            if error:
                reject_reasons = [error]
    draft_newer_than_lines = bool(
        latest_draft_has_rows
        and draft_updated_at_dt
        and (not lines_updated_at or draft_updated_at_dt > lines_updated_at)
    )
    auto_apply_blocked = bool(latest_draft_has_rows and draft_newer_than_lines and reject_reasons)
    has_saved_draft = bool(latest_draft_has_rows and (draft_newer_than_lines or auto_apply_blocked))
    return {
        "has_saved_draft": has_saved_draft,
        "draft_updated_at": draft_updated_at or None,
        "draft_revision_id": latest_revision_id or None if has_saved_draft else None,
        "draft_newer_than_lines": draft_newer_than_lines,
        "auto_apply_blocked": auto_apply_blocked,
        "reject_reasons": reject_reasons,
        "latest_revision": latest_revision if has_saved_draft and isinstance(latest_revision, dict) else None,
        "latest_draft_payload": latest_draft_payload if has_saved_draft and isinstance(latest_draft_payload, dict) else None,
    }


def _validate_structural_projection_requires_manual_review(
    *,
    llm_quantity_only_active: bool,
    structural_row_projection: dict[str, Any] | None,
) -> tuple[str | None, dict[str, Any] | None]:
    if not llm_quantity_only_active:
        return None, None
    if not _read_reparse_bool_env(
        "OCR_REPARSE_REQUIRE_MANUAL_REVIEW_FOR_STRUCTURAL_PROJECTION",
        True,
    ):
        return None, None
    if not isinstance(structural_row_projection, dict) or not structural_row_projection:
        return None, None
    min_rows = _read_reparse_int_env(
        "OCR_REPARSE_STRUCTURAL_PROJECTION_REVIEW_MIN_ROWS",
        24,
        min_value=1,
    )
    min_cells = _read_reparse_int_env(
        "OCR_REPARSE_STRUCTURAL_PROJECTION_REVIEW_MIN_CELLS",
        48,
        min_value=1,
    )
    try:
        projected_rows = int(structural_row_projection.get("rows_with_projected_quantity") or 0)
    except Exception:
        projected_rows = 0
    try:
        projected_cells = int(structural_row_projection.get("quantity_cells_copied") or 0)
    except Exception:
        projected_cells = 0
    if projected_rows < min_rows or projected_cells < min_cells:
        return None, None
    detail = {
        "quality_issue": "structural_projection_requires_review",
        "projected_row_count": int(structural_row_projection.get("projected_row_count") or 0),
        "rows_with_projected_quantity": projected_rows,
        "quantity_cells_copied": projected_cells,
        "min_rows": int(min_rows),
        "min_cells": int(min_cells),
        "structural_row_projection": dict(structural_row_projection),
    }
    return "sheet_structural_projection_requires_review", detail


def _derive_reparse_status(
    *,
    order_id: str,
    ocr_status: str | None,
    has_saved_draft: bool,
    auto_apply_blocked: bool,
    last_reparse_error: str,
) -> str:
    normalized = str(ocr_status or "").strip().lower()
    if normalized in {"running", "pending", "stalled", "awaiting_output", "recovering"}:
        return "running"
    if auto_apply_blocked and has_saved_draft:
        return "blocked"
    if has_saved_draft:
        return "draft_ready"
    if normalized in {"failed", "error"} or last_reparse_error:
        return "failed"
    return "idle"


def _derive_review_stage(
    *,
    order_status: str | None,
    normalized_ocr_status: str,
    has_saved_draft: bool,
    draft_newer_than_lines: bool,
    auto_apply_blocked: bool,
    reparse_status: str,
    needs_human_review: bool,
) -> str:
    if reparse_status == "running" or normalized_ocr_status in {"running", "pending", "awaiting_output", "recovering"}:
        return "parsing"
    if needs_human_review:
        return "needs_human_review"
    if has_saved_draft and not draft_newer_than_lines and not auto_apply_blocked:
        return "drafting"
    if has_saved_draft or auto_apply_blocked or normalized_ocr_status in {"failed", "stalled"}:
        return "needs_human_review"
    if str(order_status or "").strip() == "確定":
        return "confirmed"
    if normalized_ocr_status in {"done", "success"}:
        return "confirmed"
    return "idle"


def get_order_review_summary(
    order_id: str,
    *,
    lines_updated_at: datetime | None = None,
    ocr_status: str | None = None,
    cached_payload: dict[str, Any] | None = None,
    ocr_metrics: dict[str, Any] | None = None,
    order_status: str | None = None,
    current_sheet_context: dict[str, Any] | None = None,
    sheet_gate: dict[str, Any] | None = None,
    current_sheet_context_supplied: bool = False,
) -> dict[str, Any]:
    payload = cached_payload if isinstance(cached_payload, dict) else _load_order_ocr_cache(order_id)
    draft_state = _extract_order_draft_state(order_id, payload, lines_updated_at=lines_updated_at)
    revision_count = 0
    revision_last_id = str(draft_state.get("draft_revision_id") or "").strip() or None
    edited = payload.get("_edited_ocr") if isinstance(payload, dict) else None
    cached_revisions = edited.get("revisions") if isinstance(edited, dict) else None
    if isinstance(cached_revisions, list):
        revision_count = len([item for item in cached_revisions if isinstance(item, dict)])
    try:
        persisted_revision_summary = ocr_revision_store.get_revision_summary(order_id)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Persisted OCR revision summary lookup failed", order_id=order_id, error=str(exc))
        persisted_revision_summary = {}
    if isinstance(persisted_revision_summary, dict):
        persisted_count = int(persisted_revision_summary.get("count") or 0)
        if persisted_count > 0:
            revision_count = persisted_count
            revision_last_id = str(persisted_revision_summary.get("last_revision_id") or "").strip() or None
    normalized_ocr_status = str(ocr_status or "").strip().lower()
    metrics = ocr_metrics if isinstance(ocr_metrics, dict) else {}
    latest_revision = draft_state.get("latest_revision") if isinstance(draft_state.get("latest_revision"), dict) else None
    latest_rows = latest_revision.get("rows") if isinstance(latest_revision, dict) else None
    latest_draft_payload = (
        draft_state.get("latest_draft_payload")
        if isinstance(draft_state.get("latest_draft_payload"), dict)
        else None
    )
    latest_draft_rows = latest_draft_payload.get("rows") if isinstance(latest_draft_payload, dict) else None
    draft_row_count = (
        len(latest_rows)
        if isinstance(latest_rows, list) and latest_rows
        else len(latest_draft_rows)
        if isinstance(latest_draft_rows, list)
        else 0
    )
    apply_blockers: list[str] = []
    if draft_state["has_saved_draft"] and draft_row_count <= 0:
        apply_blockers.append("draft_rows_empty")
    confirm_blockers: list[str] = []
    confirm_warnings: list[str] = []
    if draft_state["draft_newer_than_lines"]:
        confirm_warnings.append("draft_newer_than_lines")
    if draft_state["auto_apply_blocked"]:
        confirm_warnings.append("auto_apply_blocked")
    reparse_debug = payload.get("_reparse_debug") if isinstance(payload, dict) else None
    last_reparse_error = (
        str(reparse_debug.get("error") or "").strip()
        if isinstance(reparse_debug, dict)
        else ""
    )
    if not last_reparse_error:
        last_reparse_error = str(metrics.get("error") or "").strip()
    processing_stage = str(metrics.get("processing_stage") or "").strip().lower() or None
    result_state = str(metrics.get("result_state") or "").strip().lower() or None
    confirmed_lines_retained = bool(metrics.get("confirmed_lines_retained"))
    if not result_state:
        if draft_state["has_saved_draft"] and draft_state["auto_apply_blocked"]:
            result_state = "draft_ready_blocked"
        elif normalized_ocr_status in {"failed", "empty", "stalled"}:
            result_state = "hard_failed"
        elif normalized_ocr_status in {"done", "success"} and lines_updated_at:
            result_state = "applied"
        elif normalized_ocr_status in {"running", "pending", "awaiting_output", "recovering"}:
            result_state = "processing"
    reparse_status = _derive_reparse_status(
        order_id=order_id,
        ocr_status=ocr_status,
        has_saved_draft=bool(draft_state["has_saved_draft"]),
        auto_apply_blocked=bool(draft_state["auto_apply_blocked"]),
        last_reparse_error=last_reparse_error,
    )
    can_apply_draft = bool(draft_state["has_saved_draft"]) and not apply_blockers
    can_confirm = not confirm_blockers
    review_state = "none"
    review_badges: list[str] = []
    if draft_state["has_saved_draft"]:
        review_state = (
            "draft_ready"
            if draft_state["auto_apply_blocked"] or draft_state["draft_newer_than_lines"]
            else "draft_saved"
        )
        review_badges.append("下書きあり")
        if draft_state["auto_apply_blocked"]:
            review_badges.append("自動反映保留")
        if draft_state["draft_newer_than_lines"]:
            review_badges.append("下書き未反映")
        if confirmed_lines_retained:
            review_badges.append("確定明細保持")
    elif normalized_ocr_status in {"failed", "stalled"}:
        review_state = "processing_failed"
        review_badges.append("OCR失敗")
    elif normalized_ocr_status in {"running", "pending", "awaiting_output", "recovering"}:
        review_state = "processing"
    if processing_stage and normalized_ocr_status in {"running", "pending", "awaiting_output", "recovering"}:
        review_badges.append(f"処理:{processing_stage}")
    review_stage = _derive_review_stage(
        order_status=order_status,
        normalized_ocr_status=normalized_ocr_status,
        has_saved_draft=bool(draft_state["has_saved_draft"]),
        draft_newer_than_lines=bool(draft_state["draft_newer_than_lines"]),
        auto_apply_blocked=bool(draft_state["auto_apply_blocked"]),
        reparse_status=reparse_status,
        needs_human_review=bool(apply_blockers or confirm_blockers or confirm_warnings),
    )
    apply_blocker_details = _review_reason_details(apply_blockers, severity="blocker")
    confirm_blocker_details = _review_reason_details(confirm_blockers, severity="blocker")
    confirm_warning_details = _review_reason_details(confirm_warnings, severity="warning")
    summary = {
        "current_sheet_revision_id": (
            str((current_sheet_context or {}).get("current_sheet_revision_id") or "").strip()
            or (None if current_sheet_context_supplied else _current_sheet_revision_id(order_id=order_id, payload=payload))
        ),
        "ocr_review_state": review_state,
        "ocr_review_stage": review_stage,
        "ocr_review_badges": review_badges,
        "ocr_has_saved_draft": draft_state["has_saved_draft"],
        "ocr_draft_updated_at": draft_state["draft_updated_at"],
        "ocr_draft_revision_id": draft_state["draft_revision_id"],
        "ocr_draft_row_count": draft_row_count,
        "ocr_draft_newer_than_lines": draft_state["draft_newer_than_lines"],
        "ocr_auto_apply_blocked": draft_state["auto_apply_blocked"],
        "ocr_reject_reasons": draft_state["reject_reasons"],
        "ocr_last_reparse_error": last_reparse_error or None,
        "ocr_reparse_status": reparse_status,
        "ocr_reparse_last_error_code": last_reparse_error or None,
        "ocr_can_apply_draft": can_apply_draft,
        "ocr_apply_blockers": apply_blockers,
        "ocr_apply_blocker_details": apply_blocker_details,
        "ocr_can_confirm": can_confirm,
        "ocr_confirm_blockers": confirm_blockers,
        "ocr_confirm_warnings": confirm_warnings,
        "ocr_confirm_blocker_details": confirm_blocker_details,
        "ocr_confirm_warning_details": confirm_warning_details,
        "ocr_processing_stage": processing_stage,
        "ocr_result_state": result_state,
        "ocr_confirmed_lines_retained": confirmed_lines_retained,
        "ocr_revision_count": revision_count,
        "ocr_revision_last_id": revision_last_id,
    }
    return _merge_order_review_summary_with_sheet_context(
        summary,
        order_status=order_status,
        ocr_status=ocr_status,
        current_sheet_context=current_sheet_context,
        sheet_gate=sheet_gate,
    )


def _merge_order_review_summary_with_sheet_context(
    summary: dict[str, Any],
    *,
    order_status: str | None = None,
    ocr_status: str | None = None,
    current_sheet_context: dict[str, Any] | None = None,
    sheet_gate: dict[str, Any] | None = None,
) -> dict[str, Any]:
    context = current_sheet_context if isinstance(current_sheet_context, dict) else {}
    gate = sheet_gate if isinstance(sheet_gate, dict) else {}
    if not context and not gate:
        return summary

    merged = dict(summary)
    order_has_no_applied_lines = context.get("order_payload", {}).get("lines_updated_at") is None if isinstance(context.get("order_payload"), dict) else False
    draft_record = context.get("draft_record") if isinstance(context.get("draft_record"), dict) else None
    resolved_rows = context.get("rows") if isinstance(context.get("rows"), list) else None
    if isinstance(resolved_rows, list):
        merged["ocr_draft_row_count"] = len(resolved_rows)
    if isinstance(draft_record, dict):
        edited_at = draft_record.get("edited_at")
        if edited_at:
            merged["ocr_draft_updated_at"] = edited_at
        draft_id = str(draft_record.get("id") or "").strip()
        if draft_id:
            merged["ocr_draft_revision_id"] = draft_id
    current_sheet_revision_id = str(context.get("current_sheet_revision_id") or "").strip()
    if current_sheet_revision_id:
        merged["current_sheet_revision_id"] = current_sheet_revision_id
    else:
        merged.pop("current_sheet_revision_id", None)
    apply_blockers = _dedupe_str_tokens(
        list(merged.get("ocr_apply_blockers") or [])
        + list(gate.get("apply_blockers") or [])
        + list(context.get("blockers") or [])
    )
    confirm_blockers = _dedupe_str_tokens(
        list(merged.get("ocr_confirm_blockers") or [])
        + list(gate.get("confirm_blockers") or [])
        + list(context.get("blockers") or [])
    )
    confirm_warnings = _dedupe_str_tokens(
        list(merged.get("ocr_confirm_warnings") or [])
        + list(gate.get("confirm_warnings") or [])
    )

    has_saved_draft = bool(merged.get("ocr_has_saved_draft"))
    draft_newer_than_lines = bool(merged.get("ocr_draft_newer_than_lines"))
    auto_apply_blocked = bool(merged.get("ocr_auto_apply_blocked"))
    context_has_pending_draft = bool(context.get("has_persisted_draft")) and (
        draft_newer_than_lines or auto_apply_blocked or order_has_no_applied_lines
    )
    if context_has_pending_draft:
        has_saved_draft = True
        merged["ocr_has_saved_draft"] = True
    normalized_ocr_status = str(ocr_status or "").strip().lower()
    reparse_status = str(merged.get("ocr_reparse_status") or "").strip()
    needs_human_review = bool(apply_blockers or confirm_blockers or confirm_warnings)

    review_state = str(merged.get("ocr_review_state") or "").strip() or "none"
    if has_saved_draft:
        if auto_apply_blocked or draft_newer_than_lines or needs_human_review:
            review_state = "draft_ready"
        else:
            review_state = "draft_saved"
    elif needs_human_review:
        review_state = "review_required"
    elif normalized_ocr_status in {"failed", "stalled"}:
        review_state = "processing_failed"
    elif normalized_ocr_status in {"running", "pending", "awaiting_output", "recovering"}:
        review_state = "processing"

    review_stage = _derive_review_stage(
        order_status=order_status,
        normalized_ocr_status=normalized_ocr_status,
        has_saved_draft=has_saved_draft,
        draft_newer_than_lines=draft_newer_than_lines,
        auto_apply_blocked=auto_apply_blocked,
        reparse_status=reparse_status,
        needs_human_review=needs_human_review,
    )
    if review_state == "review_required":
        review_stage = "needs_human_review"

    merged.update(
        {
            "ocr_review_state": review_state,
            "ocr_review_stage": review_stage,
            "ocr_can_apply_draft": has_saved_draft and not apply_blockers,
            "ocr_apply_blockers": apply_blockers,
            "ocr_apply_blocker_details": _review_reason_details(apply_blockers, severity="blocker"),
            "ocr_can_confirm": not confirm_blockers,
            "ocr_confirm_blockers": confirm_blockers,
            "ocr_confirm_warnings": confirm_warnings,
            "ocr_confirm_blocker_details": _review_reason_details(confirm_blockers, severity="blocker"),
            "ocr_confirm_warning_details": _review_reason_details(confirm_warnings, severity="warning"),
        }
    )
    if not merged.get("ocr_result_state") and has_saved_draft and needs_human_review:
        merged["ocr_result_state"] = "draft_ready_blocked"
    return merged


def _augment_sheet_review_payload(
    *,
    order_id: str,
    payload: dict[str, Any],
    lines_updated_at: datetime | None = None,
    ocr_payload: dict[str, Any] | None = None,
    ocr_metrics: dict[str, Any] | None = None,
    draft_sheet: dict[str, Any] | None = None,
    position_fallback_semantics_ready: bool = False,
) -> dict[str, Any]:
    enriched = dict(payload)
    current_sheet_revision_id = (
        _current_sheet_revision_id_from_payload(payload)
        or _current_sheet_revision_id(order_id=order_id, payload=ocr_payload)
        or _current_sheet_revision_id(order_id=order_id, payload=payload)
    )
    if current_sheet_revision_id:
        enriched["current_sheet_revision_id"] = current_sheet_revision_id
    warnings = [
        str(item).strip()
        for item in (payload.get("warnings") or [])
        if str(item).strip()
    ]
    rows = payload.get("rows") if isinstance(payload.get("rows"), list) else []
    source = str(payload.get("source") or "").strip()
    clean_saved_draft = apply_gate_service.has_clean_saved_draft(draft_sheet)
    authoritative_apply_gate = (
        dict(payload.get("apply_gate"))
        if isinstance(payload.get("apply_gate"), dict)
        else None
    )
    authoritative_workflow_state = (
        dict(payload.get("workflow_state"))
        if isinstance(payload.get("workflow_state"), dict)
        else None
    )
    authoritative_sheet_projection = bool(authoritative_apply_gate and authoritative_workflow_state)
    if authoritative_sheet_projection:
        deduped_warnings: list[str] = []
        for item in warnings:
            if item not in deduped_warnings:
                deduped_warnings.append(item)
        warnings = deduped_warnings
    else:
        warnings = apply_gate_service.filter_stale_issue_tokens(
            warnings,
            source=source,
            clean_saved_draft=clean_saved_draft,
            position_fallback_semantics_ready=position_fallback_semantics_ready,
        )
    enriched["warnings"] = list(warnings)
    draft_state = _extract_order_draft_state(order_id, ocr_payload, lines_updated_at=lines_updated_at)
    binding = get_recorded_order_job_bindings([order_id]).get(order_id) or {}
    job = binding.get("job")
    if binding.get("error"):
        enriched["ocr_job_binding_error"] = binding["error"]
    menu_diagnostics = (
        dict(payload.get("menu_diagnostics") or {})
        if isinstance(payload.get("menu_diagnostics"), dict)
        else {}
    )
    menu_blockers = [
        str(item).strip()
        for item in (menu_diagnostics.get("order_codes") or [])
        if str(item).strip()
    ]
    has_semantic_fields = bool(payload.get("fields")) and not _draft_fields_look_generic(payload.get("fields"))
    if authoritative_sheet_projection:
        sheet_gate = authoritative_apply_gate or {}
        apply_blockers = [
            str(item).strip()
            for item in (
                list(sheet_gate.get("apply_blockers") or [])
                or list(sheet_gate.get("blockers") or [])
            )
            if str(item).strip()
        ]
        confirm_blockers = [
            str(item).strip()
            for item in (
                list(sheet_gate.get("confirm_blockers") or [])
                or list(sheet_gate.get("blockers") or [])
            )
            if str(item).strip()
        ]
        confirm_warnings = [
            str(item).strip()
            for item in (
                list(sheet_gate.get("confirm_warnings") or [])
                or list(sheet_gate.get("warnings") or [])
            )
            if str(item).strip()
        ]
        can_apply = bool(sheet_gate.get("can_apply"))
        can_confirm = bool(sheet_gate.get("can_confirm"))
    else:
        sheet_gate = apply_gate_service.evaluate_sheet_gate(
            rows=rows if isinstance(rows, list) else None,
            source=source,
            has_semantic_fields=has_semantic_fields,
            blockers=menu_blockers,
            warnings=warnings,
            draft_newer_than_lines=bool(draft_state["draft_newer_than_lines"]),
            auto_apply_blocked=bool(draft_state["auto_apply_blocked"]),
            reparse_status=(describe_ocr_job_state(job).get("status") if isinstance(job, dict) else None),
            clean_saved_draft=clean_saved_draft,
            position_fallback_semantics_ready=position_fallback_semantics_ready,
        )
        apply_blockers = list(sheet_gate.get("apply_blockers") or [])
        confirm_blockers = list(sheet_gate.get("confirm_blockers") or [])
        confirm_warnings = list(sheet_gate.get("confirm_warnings") or [])
        can_apply = apply_gate_service.gate_can_apply(
            apply_blockers=apply_blockers,
            confirm_warnings=confirm_warnings,
        )
        can_confirm = apply_gate_service.gate_can_confirm(
            confirm_blockers=confirm_blockers,
            confirm_warnings=confirm_warnings,
        )
    processing_stage = (
        str((ocr_metrics or {}).get("processing_stage") or "").strip().lower()
        if isinstance(ocr_metrics, dict)
        else ""
    )
    result_state = (
        str((ocr_metrics or {}).get("result_state") or "").strip().lower()
        if isinstance(ocr_metrics, dict)
        else ""
    )
    confirmed_lines_retained = bool((ocr_metrics or {}).get("confirmed_lines_retained")) if isinstance(ocr_metrics, dict) else False
    confirmed_line_count = 0
    try:
        with session_scope() as session:
            confirmed_line_count = int(
                session.execute(
                    select(func.count(OrderLine.id)).where(OrderLine.order_id == order_id)
                ).scalar_one()
                or 0
            )
    except Exception as exc:  # noqa: BLE001
        logger.warning("Failed to count confirmed order lines", order_id=order_id, error=str(exc))
    draft_line_count = len(rows)
    line_count_delta = draft_line_count - confirmed_line_count
    line_count_mismatch = line_count_delta != 0

    review_state = (
        str(payload.get("review_state") or "").strip()
        if authoritative_sheet_projection
        else "ready"
    )
    if not review_state:
        review_state = "ready"
        if draft_state["has_saved_draft"] and draft_state["auto_apply_blocked"]:
            review_state = "auto_apply_blocked"
        elif draft_state["has_saved_draft"] and draft_state["draft_newer_than_lines"]:
            review_state = "draft_ready"
        elif draft_state["has_saved_draft"]:
            review_state = "draft_saved"
        elif apply_blockers or confirm_blockers or confirm_warnings:
            review_state = "review_required"
    if (
        authoritative_sheet_projection
        and has_semantic_fields
        and not draft_state["has_saved_draft"]
        and (apply_blockers or confirm_blockers or confirm_warnings)
    ):
        review_state = "review_required"
    reparse_debug = ocr_payload.get("_reparse_debug") if isinstance(ocr_payload, dict) else None
    reparse_error = (
        str(reparse_debug.get("error") or "").strip()
        if isinstance(reparse_debug, dict)
        else ""
    )
    if not reparse_error and isinstance(ocr_metrics, dict):
        reparse_error = str(ocr_metrics.get("error") or "").strip()
    reparse_status = _derive_reparse_status(
        order_id=order_id,
        ocr_status=(ocr_metrics or {}).get("status") if isinstance(ocr_metrics, dict) else None,
        has_saved_draft=bool(draft_state["has_saved_draft"]),
        auto_apply_blocked=bool(draft_state["auto_apply_blocked"]),
        last_reparse_error=reparse_error,
    )
    review_stage = _derive_review_stage(
        order_status=None,
        normalized_ocr_status="done",
        has_saved_draft=bool(draft_state["has_saved_draft"]),
        draft_newer_than_lines=bool(draft_state["draft_newer_than_lines"]),
        auto_apply_blocked=bool(draft_state["auto_apply_blocked"]),
        reparse_status=reparse_status,
        needs_human_review=bool(apply_blockers or confirm_blockers or confirm_warnings),
    )
    if review_state == "review_required":
        review_stage = "needs_human_review"
    apply_blocker_details = _review_reason_details(apply_blockers, severity="blocker")
    confirm_blocker_details = _review_reason_details(confirm_blockers, severity="blocker")
    confirm_warning_details = _review_reason_details(confirm_warnings, severity="warning")

    enriched.update(
        {
            "review_state": review_state,
            "review_stage": review_stage,
            "can_apply": can_apply,
            "can_confirm": can_confirm,
            "apply_blockers": apply_blockers,
            "apply_blocker_details": apply_blocker_details,
            "confirm_blockers": confirm_blockers,
            "confirm_warnings": confirm_warnings,
            "confirm_blocker_details": confirm_blocker_details,
            "confirm_warning_details": confirm_warning_details,
            "has_saved_draft": draft_state["has_saved_draft"],
            "draft_updated_at": draft_state["draft_updated_at"],
            "draft_revision_id": draft_state["draft_revision_id"],
            "draft_newer_than_lines": draft_state["draft_newer_than_lines"],
            "auto_apply_blocked": draft_state["auto_apply_blocked"],
            "reject_reasons": draft_state["reject_reasons"],
            "reparse_status": reparse_status,
            "reparse_error": reparse_error or None,
            "reparse_last_error_code": reparse_error or None,
            "draft_line_count": draft_line_count,
            "confirmed_line_count": confirmed_line_count,
            "line_count_delta": line_count_delta,
            "line_count_mismatch": line_count_mismatch,
            "processing_stage": processing_stage or None,
            "result_state": result_state or None,
            "confirmed_lines_retained": confirmed_lines_retained,
        }
    )
    return enriched


def _normalize_structured_rows(
    *,
    header: object,
    rows_payload: object,
    template: dict[str, Any],
) -> list[list[str]]:
    if not isinstance(rows_payload, list):
        return []

    header_cells: list[str] = []
    if isinstance(header, list):
        header_cells = [_coerce_table_cell(cell) for cell in header]
    expected_fields = _get_row_fields(template)

    normalized_rows: list[list[str]] = []
    for row in rows_payload:
        normalized_row: list[str] = []
        if isinstance(row, list):
            normalized_row = [_coerce_table_cell(cell) for cell in row]
        elif isinstance(row, dict):
            if expected_fields:
                normalized_row = [_coerce_table_cell(row.get(field)) for field in expected_fields]
            elif header_cells:
                normalized_row = [_coerce_table_cell(row.get(col)) for col in header_cells]
            else:
                normalized_row = [_coerce_table_cell(value) for value in row.values()]
        if normalized_row and any(cell.strip() for cell in normalized_row):
            normalized_rows.append(normalized_row)
    if not normalized_rows:
        return []
    if not expected_fields:
        return normalized_rows

    field_count = len(expected_fields)
    if field_count and all(len(row) == field_count for row in normalized_rows):
        return normalized_rows

    mapped_indexes: dict[int, int] = {}
    if header_cells:
        fields_set = set(expected_fields)
        for idx, cell in enumerate(header_cells):
            field = _field_from_header(cell, fields_set)
            if not field:
                continue
            dest_idx = expected_fields.index(field)
            if dest_idx in mapped_indexes.values():
                continue
            mapped_indexes[idx] = dest_idx
    if not mapped_indexes and header_cells and len(header_cells) == field_count:
        mapped_indexes = {idx: idx for idx in range(field_count)}

    if mapped_indexes:
        aligned_rows: list[list[str]] = []
        for row in normalized_rows:
            output_row = [""] * field_count
            for src_idx, dst_idx in mapped_indexes.items():
                if src_idx < len(row):
                    output_row[dst_idx] = row[src_idx]
            if any(cell.strip() for cell in output_row):
                aligned_rows.append(output_row)
        if aligned_rows:
            return aligned_rows

    fallback_rows: list[list[str]] = []
    for row in normalized_rows:
        output_row = row[:field_count]
        if len(output_row) < field_count:
            output_row = output_row + [""] * (field_count - len(output_row))
        if any(cell.strip() for cell in output_row):
            fallback_rows.append(output_row)
    return fallback_rows


def apply_ocr_markdown(order_id: str, markdown: str):
    return apply_ocr_table(order_id, markdown=markdown, header=None, rows=None)


def apply_submitted_ocr_sheet(
    order_id: str,
    *,
    markdown: str | None = None,
    header: object = None,
    rows: object = None,
    ui_mode: str | None = None,
    fields: object = None,
    row_ids: object = None,
    expected_revision_id: str | None = None,
    expected_lines_updated_at: str | None = None,
    enforce_revision_guard: bool = False,
    enforce_lines_guard: bool = False,
    revision_meta: dict[str, Any] | None = None,
):
    synchronous_write_input = _capture_synchronous_cache_write_input(order_id)
    if synchronous_write_input is None:
        return None, "synchronous_input_missing"
    has_markdown = isinstance(markdown, str) and bool(markdown.strip())
    has_rows = isinstance(rows, list) and bool(rows)
    if not has_markdown and not has_rows:
        return None, "markdown_empty"

    captured_cache = synchronous_write_input["input_versions"]["cache"]
    current_payload = deepcopy(captured_cache["payload"]) if captured_cache is not None else None
    if enforce_revision_guard:
        revision_conflict = _sheet_revision_conflict_detail(
            order_id=order_id,
            expected_revision_id=expected_revision_id,
            payload=current_payload,
        )
        if revision_conflict is not None:
            return None, revision_conflict["error"]

    received_at = None
    facility_id = None
    with session_scope() as session:
        order = session.get(Order, order_id)
        if not order:
            return None, "order_not_found"
        if not order.facility_code:
            return None, "facility_missing"
        from pandas import Timestamp
        received_at = order.received_at or Timestamp.utcnow()
        facility_id = order.facility_code

    facility_config = deepcopy(synchronous_write_input["configured_input"]["facility"])
    template = facility_config["fax_template"]

    source = "markdown"
    parsed_rows = _normalize_structured_rows(header=header, rows_payload=rows, template=template)
    if parsed_rows:
        source = "structured_rows"
    elif has_markdown:
        try:
            parsed_rows = rows_from_markdown(markdown or "", template) or []
        except _CanonicalOcrProjectionError as exc:
            return None, str(exc)
    if not parsed_rows:
        return None, "rows_empty"

    revision_fields: list[str] = []
    if isinstance(fields, list):
        revision_fields = [str(field).strip() for field in fields if str(field).strip()]
    if not revision_fields:
        revision_fields = _row_fields_from_template(template)
    max_width = max((len(row) for row in parsed_rows), default=0)
    if isinstance(header, list):
        max_width = max(max_width, len(header))
    if not revision_fields:
        revision_fields = [f"col{idx + 1}" for idx in range(max(max_width, 1))]
    elif len(revision_fields) < max_width:
        revision_fields.extend(
            [f"col{idx + 1}" for idx in range(len(revision_fields), max_width)]
        )

    revision_header: list[str] = []
    if isinstance(header, list):
        revision_header = [_coerce_table_cell(cell) for cell in header]
    if not revision_header:
        revision_header = [_field_label(field) for field in revision_fields]
    if len(revision_header) < len(revision_fields):
        revision_header.extend(
            [_field_label(field) for field in revision_fields[len(revision_header) :]]
        )

    revision_row_ids: list[str] = []
    if isinstance(row_ids, list):
        revision_row_ids = [str(item).strip() for item in row_ids if str(item).strip()]
    revision_row_count = len(rows) if isinstance(rows, list) else len(parsed_rows)
    if len(revision_row_ids) < revision_row_count:
        revision_row_ids.extend(
            [f"row-{idx + 1}" for idx in range(len(revision_row_ids), revision_row_count)]
        )

    revision_ui_mode = str(ui_mode or "").strip().lower()
    if not revision_ui_mode:
        revision_ui_mode = "sheet" if source == "structured_rows" else "legacy"
    save_result, save_error = save_ocr_sheet_exact(
        order_id,
        header=revision_header,
        rows=rows if isinstance(rows, list) else parsed_rows,
        fields=revision_fields,
        row_ids=revision_row_ids,
        ui_mode=revision_ui_mode,
        expected_revision_id=expected_revision_id,
        expected_lines_updated_at=expected_lines_updated_at,
        enforce_revision_guard=enforce_revision_guard,
        enforce_lines_guard=enforce_lines_guard,
        synchronous_write_input=synchronous_write_input,
        return_write_input=True,
    )
    if save_error:
        return None, save_error
    draft_record = save_result.get("draft") if isinstance(save_result, dict) else None
    serialized, apply_error = apply_latest_draft(
        order_id,
        draft_record=draft_record if isinstance(draft_record, dict) else None,
        source=source,
        expected_lines_updated_at=expected_lines_updated_at,
        enforce_lines_guard=enforce_lines_guard,
        synchronous_write_input=save_result["synchronous_write_input"],
    )
    if apply_error:
        return None, apply_error
    if isinstance(serialized, dict):
        revision = save_result.get("revision") if isinstance(save_result, dict) else None
        if isinstance(revision, dict):
            serialized["draft_revision"] = revision
    return serialized, None


def apply_ocr_table(
    order_id: str,
    *,
    markdown: str | None = None,
    header: object = None,
    rows: object = None,
    ui_mode: str | None = None,
    fields: object = None,
    row_ids: object = None,
    expected_revision_id: str | None = None,
    expected_lines_updated_at: str | None = None,
    enforce_revision_guard: bool = False,
    enforce_lines_guard: bool = False,
    revision_meta: dict[str, Any] | None = None,
):
    return apply_submitted_ocr_sheet(
        order_id,
        markdown=markdown,
        header=header,
        rows=rows,
        ui_mode=ui_mode,
        fields=fields,
        row_ids=row_ids,
        expected_revision_id=expected_revision_id,
        expected_lines_updated_at=expected_lines_updated_at,
        enforce_revision_guard=enforce_revision_guard,
        enforce_lines_guard=enforce_lines_guard,
        revision_meta=revision_meta,
    )


def save_ocr_sheet_exact(
    order_id: str,
    *,
    header: object = None,
    rows: object = None,
    fields: object = None,
    row_ids: object = None,
    ui_mode: str | None = None,
    expected_revision_id: str | None = None,
    expected_lines_updated_at: str | None = None,
    enforce_revision_guard: bool = False,
    enforce_lines_guard: bool = False,
    synchronous_write_input: dict[str, Any] | None = None,
    return_write_input: bool = False,
):
    if synchronous_write_input is None:
        synchronous_write_input = _capture_synchronous_cache_write_input(order_id)
    if synchronous_write_input is None:
        return None, "synchronous_input_missing"
    snapshot = _normalize_sheet_revision_snapshot(
        fields=fields,
        header=header,
        rows_payload=rows,
        row_ids=row_ids,
    )
    if not snapshot["rows"]:
        return None, "rows_empty"

    facility_id: str | None = None
    with session_scope() as session:
        order = session.get(Order, order_id)
        if not order:
            return None, "order_not_found"
        facility_id = order.facility_code

    captured_cache = synchronous_write_input["input_versions"]["cache"]
    current_payload = deepcopy(captured_cache["payload"]) if captured_cache is not None else None
    if enforce_revision_guard:
        revision_conflict = _sheet_revision_conflict_detail(
            order_id=order_id,
            expected_revision_id=expected_revision_id,
            payload=current_payload,
        )
        if revision_conflict is not None:
            return None, revision_conflict["error"]
    previous_revision = _select_order_sheet_revision(
        order_id=order_id,
        payload=current_payload,
        exact_only=False,
    )
    if isinstance(previous_revision, dict):
        before_digest = _sheet_digest(
            fields=previous_revision.get("fields"),
            header=previous_revision.get("header"),
            rows_payload=previous_revision.get("rows"),
            row_ids=previous_revision.get("row_ids"),
        )
    else:
        current_sheet, current_error = get_ocr_sheet(
            order_id, evidence_run_override=synchronous_write_input["evidence"],
            synchronous_write_input=synchronous_write_input,
        )
        if current_error or not isinstance(current_sheet, dict):
            before_digest = _sheet_digest(
                fields=snapshot["fields"],
                header=snapshot["header"],
                rows_payload=snapshot["rows"],
                row_ids=snapshot["row_ids"],
            )
        else:
            before_digest = _sheet_digest(
                fields=current_sheet.get("fields"),
                header=current_sheet.get("header"),
                rows_payload=current_sheet.get("rows"),
                row_ids=current_sheet.get("row_ids"),
            )
    after_digest = _sheet_digest(
        fields=snapshot["fields"],
        header=snapshot["header"],
        rows_payload=snapshot["rows"],
        row_ids=snapshot["row_ids"],
    )

    if enforce_lines_guard:
        latest_lines_updated_at: datetime | None = None
        with session_scope() as session:
            latest_order = session.get(Order, order_id)
            if not latest_order:
                return None, "order_not_found"
            latest_lines_updated_at = latest_order.lines_updated_at
        lines_conflict = _lines_timestamp_conflict_detail(
            current_lines_updated_at=latest_lines_updated_at,
            expected_lines_updated_at=expected_lines_updated_at,
        )
        if lines_conflict is not None:
            return None, lines_conflict["error"]

    resolved_ui_mode = str(ui_mode or "").strip().lower() or "sheet"
    captured_draft = synchronous_write_input.get("draft")
    current_draft_payload = (
        captured_draft.get("draft_sheet_json")
        if isinstance(captured_draft, dict)
        and isinstance(captured_draft.get("draft_sheet_json"), dict)
        else None
    )
    persisted_sheet_payload = dict(current_draft_payload) if isinstance(current_draft_payload, dict) else {}
    persisted_sheet_payload.pop("warnings", None)
    persisted_sheet_payload.pop("blockers", None)
    persisted_sheet_payload.pop("repair_mode", None)
    persisted_sheet_payload.pop("repair_metadata", None)
    persisted_sheet_payload.pop("projection_diagnostics", None)
    persisted_sheet_payload.pop("cell_issues", None)
    persisted_sheet_payload.pop("issue_summary", None)
    persisted_sheet_payload.pop("trace", None)
    persisted_sheet_payload.update(
        {
            "fields": snapshot["fields"],
            "header": snapshot["header"],
            "rows": snapshot["rows"],
            "row_ids": snapshot["row_ids"],
            "ui_mode": resolved_ui_mode,
            "source": "edited_sheet_exact",
            "warnings": [],
            "blockers": [],
        }
    )
    with session_scope() as write_session:
        next_write_input = _append_edited_ocr_revision(
            order_id=order_id,
            ui_mode=resolved_ui_mode,
            fields=snapshot["fields"],
            header=snapshot["header"],
            rows_payload=snapshot["rows"],
            row_ids=snapshot["row_ids"],
            before_digest=before_digest,
            after_digest=after_digest,
            revision_meta={
                "sheet_save_only": True,
                "sheet_save_mode": "exact",
                "review_state": "draft_ready",
                "review_blockers": [],
                "review_warnings": [],
            },
            synchronous_write_input=synchronous_write_input,
            write_session=write_session,
        )
        if next_write_input is None:
            write_session.rollback()
            return None, "synchronous_input_conflict"
        persisted_sheet_payload["ocr_revision_id"] = next_write_input["written_revision"]["revision_id"]
        persisted_draft = persist_sheet_draft(
            order_id=order_id,
            draft_sheet_json=persisted_sheet_payload,
            draft_state="draft_ready",
            blockers=[],
            warnings=[],
            evidence_run_id=synchronous_write_input["evidence_run_id"],
            synchronous_write_input=next_write_input,
            write_session=write_session,
        )
        if persisted_draft is None:
            write_session.rollback()
            return None, "synchronous_input_conflict"
    if not return_write_input:
        try:
            _acknowledge_current_candidate_after_authoritative_action(
                order_id,
                selected_by="save-ocr-sheet-exact",
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "Workflow candidate acknowledgement failed after exact sheet save",
                order_id=order_id,
                error=str(exc),
            )
    record_event(
        "ocr_sheet_save",
        actor="system",
        target=order_id,
        fac=facility_id,
        metadata={
            "row_count": len(snapshot["rows"]),
            "changed": before_digest != after_digest,
            "mode": "exact",
        },
    )
    result = {
        "order_id": order_id,
        "revision": next_write_input["written_revision"],
        "draft": persisted_draft if isinstance(persisted_draft, dict) else None,
    }
    if return_write_input:
        next_write_input["written_draft"] = deepcopy(persisted_draft)
        result["synchronous_write_input"] = next_write_input
    return result, None
