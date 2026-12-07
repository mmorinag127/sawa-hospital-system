"""Order facility, week, status, and operator decisions."""

from typing import Any
from loguru import logger
from src.db import session_scope
from src.models.order import Order
from src.services.notification_service import record_event
from src.services import order_current_state_service
from src.services import workflow_state_service, critical_decision_service
from .current_sheet import _rebuild_current_sheet_for_facility_schema
from .order_config import _week_selection_conflict_detail
from .primitives import _normalize_auto_week_value_for_order, _normalize_sheet_week_value
from .repository import _resolve_active_ocr_evidence_run
from .revisions import _selection_conflict_detail
from .runtime import _invalidate_orders_cache


def set_facility(
    order_id: str,
    facility_code: str,
    *,
    expected_current_facility: str | None = None,
    enforce_conflict_guard: bool = False,
    refresh_current_sheet: bool = False,
) -> bool | tuple[bool, str | None]:
    with session_scope() as session:
        order = session.get(Order, order_id)
        if not order:
            return (False, "order_not_found") if enforce_conflict_guard else False
        if enforce_conflict_guard:
            conflict = _selection_conflict_detail(
                field="facility",
                current_value=order.facility_code,
                expected_value=expected_current_facility,
                desired_value=facility_code,
            )
            if conflict is not None:
                return False, conflict["error"]
        if str(order.facility_code or "").strip() == str(facility_code or "").strip():
            return (True, None) if enforce_conflict_guard else True
        order.facility_code = facility_code
        logger.info("Order facility set", order_id=order_id, facility_code=facility_code)
        record_event(
            "order_facility_set",
            actor="system",
            target=order_id,
            fac=facility_code,
            wek=order.week_code,
        )
    _invalidate_orders_cache()
    order_current_state_service.delete_current_state(order_id)
    if refresh_current_sheet:
        try:
            _rebuild_current_sheet_for_facility_schema(
                order_id,
                edited_by="facility-selection-refresh",
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("Current sheet rebuild failed after facility update", order_id=order_id, error=str(exc))
    try:
        workflow_state_service.refresh_workflow_state(order_id)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Workflow state refresh failed after facility update", order_id=order_id, error=str(exc))
    return (True, None) if enforce_conflict_guard else True


def set_week(
    order_id: str,
    week_code: str,
    *,
    expected_current_week: str | None = None,
    enforce_conflict_guard: bool = False,
    allow_non_calendar_exception: bool = False,
) -> bool | tuple[bool, str | None]:
    normalized_week = _normalize_sheet_week_value(week_code)
    if not normalized_week:
        raise ValueError("week_code_invalid")
    is_explicit_exception_range = "@" in normalized_week
    normalized_expected_week = (
        _normalize_sheet_week_value(expected_current_week)
        or str(expected_current_week or "").strip()
        or None
    )
    with session_scope() as session:
        order = session.get(Order, order_id)
        if not order:
            return (False, "order_not_found") if enforce_conflict_guard else False
        if not allow_non_calendar_exception and not is_explicit_exception_range:
            normalized_week = _normalize_auto_week_value_for_order(order, normalized_week) or normalized_week
        if enforce_conflict_guard:
            conflict = _week_selection_conflict_detail(
                order=order,
                expected_value=normalized_expected_week,
                desired_value=normalized_week,
            )
            if conflict is not None:
                return False, conflict["error"]
        if (_normalize_sheet_week_value(order.week_code) or order.week_code or "") == normalized_week:
            return (True, None) if enforce_conflict_guard else True
        order.week_code = normalized_week
        logger.info("Order week set", order_id=order_id, week_code=normalized_week)
        record_event(
            "order_week_set",
            actor="system",
            target=order_id,
            fac=order.facility_code,
            wek=normalized_week,
        )
    _invalidate_orders_cache()
    order_current_state_service.delete_current_state(order_id)
    try:
        workflow_state_service.refresh_workflow_state(order_id)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Workflow state refresh failed after week update", order_id=order_id, error=str(exc))
    return (True, None) if enforce_conflict_guard else True


def choose_critical_decision(
    order_id: str,
    decision_type: str,
    selected_value: str,
    *,
    selected_by: str | None = None,
) -> tuple[dict[str, Any] | None, str | None]:
    latest_evidence = _resolve_active_ocr_evidence_run(order_id)
    if not isinstance(latest_evidence, dict):
        return None, "selected_ocr_evidence_missing"
    current_evidence_run_id = str((latest_evidence or {}).get("id") or "").strip() or None
    current_decision = critical_decision_service.get_latest_decision(order_id, decision_type)
    if isinstance(current_decision, dict):
        base_evidence_run_id = str(current_decision.get("base_evidence_run_id") or "").strip() or None
        if base_evidence_run_id and current_evidence_run_id and base_evidence_run_id != current_evidence_run_id:
            return None, "decision_stale"
    chosen = critical_decision_service.choose_decision(
        order_id,
        decision_type,
        selected_value,
        selected_by=selected_by,
        current_evidence_run_id=current_evidence_run_id,
    )
    if not isinstance(chosen, dict):
        return None, "decision_not_found"
    normalized_type = str(decision_type or "").strip().lower()
    if normalized_type == "facility":
        result = set_facility(order_id, selected_value)
        if result is False or result == (False, None):
            return None, "facility_update_failed"
    elif normalized_type == "week":
        try:
            result = set_week(order_id, selected_value)
        except ValueError:
            return None, "week_invalid"
        if result is False or result == (False, None):
            return None, "week_update_failed"
    order_current_state_service.delete_current_state(order_id)
    try:
        workflow = workflow_state_service.refresh_workflow_state(order_id)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Workflow state refresh failed after critical choice", order_id=order_id, error=str(exc))
        workflow = None
    return {
        "decision": chosen,
        "workflow_state": workflow,
    }, None


def save_order_facility_template_columns(
    order_id: str,
    columns: list[dict[str, Any]] | None,
) -> tuple[dict[str, Any] | None, str | None]:
    _ = order_id, columns
    return None, "legacy_facility_template_columns_removed"


def set_status(order_id: str, status: str) -> bool:
    with session_scope() as session:
        order = session.get(Order, order_id)
        if not order:
            return False
        order.status = status
        logger.info("Order status set", order_id=order_id, status=status)
        return True
