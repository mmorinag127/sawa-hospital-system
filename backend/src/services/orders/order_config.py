"""Authored facility configuration, templates, and week resolution."""

from typing import Any
from copy import deepcopy
from loguru import logger
from datetime import date
from src.db import session_scope
from src.models.order import Order
from src.services import config_service, week_candidate_service
from src.services.ingest_policy import require_explicit_ingest_week
from src.services.workflow_attempt_guard_service import (
    current_nonworkflow_execution,
)
from .primitives import (
    _format_sheet_week_label,
    _normalize_sheet_week_value,
    _parse_sheet_week_value,
    _shift_sheet_month_id,
    _to_sheet_month_id,
)


def _resolve_preferred_template_ids(facility_config: dict[str, Any] | None) -> tuple[str | None, list[str]]:
    if not isinstance(facility_config, dict):
        return None, []
    authored = config_service._validate_authored_facility_config(facility_config, None)
    template_id = authored["fax_template"].get("template_id")
    return (template_id, [template_id]) if template_id else (None, [])


def _load_facility_config_with_master_fallback(
    facility_id: str | None,
    *,
    log_context: str,
) -> dict[str, Any] | None:
    normalized_facility_id = str(facility_id or "").strip()
    if not normalized_facility_id:
        return None
    facility_config = None
    try:
        facility_config = config_service.get_facility_config(normalized_facility_id)
    except Exception as exc:  # noqa: BLE001
        logger.warning(log_context, facility_id=normalized_facility_id, error=str(exc))
    if isinstance(facility_config, dict):
        return facility_config
    return None


def _materialize_facility_template_for_template_id(
    facility_config: dict[str, Any], template_id: str | None,
) -> dict[str, Any] | None:
    if not isinstance(facility_config, dict):
        return None
    try:
        authored = config_service._validate_authored_facility_config(facility_config, template_id)
    except ValueError:
        return None
    return deepcopy(authored["fax_template"])


def _read_order_authored_facility_config(order_id: str, facility_id: str | None = None, *, include_context: bool = False) -> dict[str, Any]:
    from src.services import canonical_facility_lineage as lineage
    from src.services.canonical_facility_store import CanonicalStoreError
    from src.services.workflow_attempt_guard_service import current_workflow_execution

    try:
        configured_execution = current_nonworkflow_execution() is not None or current_workflow_execution() is not None
        if include_context and configured_execution:
            raise ValueError("order_facility_read_execution_context_invalid")
        if configured_execution and facility_id is not None:
            return config_service.get_authored_facility_config(facility_id)
        with session_scope() as session, session.no_autoflush:
            order = session.get(Order, order_id)
            if order is None:
                raise ValueError("order_not_found")
            owner = str(order.facility_code or "").strip()
            if not owner:
                raise ValueError("facility_missing")
            if facility_id is not None and owner != facility_id:
                raise ValueError("configured_execution_facility_mismatch")
            if configured_execution:
                return config_service.get_authored_facility_config(owner)
            selected_id = str(order.template_version_id or "").strip()
            from src.services.initial_saved_import_service import get_binding
            imported = get_binding(session, order.id, template_version_id=order.template_version_id)
            if imported is not None:
                config = deepcopy(imported["facility"])
            else:
                projection = lineage.read_projection(session, selected_id) if selected_id else None
                if projection is None:
                    raise ValueError("original_template_projection_missing")
                receipt = lineage.verify_projection(projection)
                if receipt["facility_id"] != owner:
                    raise ValueError("original_template_configured_source_mismatch")
                config = config_service.validate_selected_authored_facility_config(owner, receipt["authored_version"])
            if include_context:
                _, start, end = _parse_sheet_week_value(order.week_code)
                if start is None or end is None:
                    raise ValueError("week_range_required")
                return {"order_id": order.id, "facility_id": owner, "template_version_id": selected_id,
                        "week_start": start.isoformat(), "week_end": end.isoformat(),
                        "source": "canonical_json", "config": config}
            return config
    except CanonicalStoreError as exc:
        raise ValueError(str(exc)) from exc


def get_order_facility_config(order_id: str) -> dict[str, Any]:
    return _read_order_authored_facility_config(order_id, include_context=True)


def _resolve_effective_sheet_template(
    *,
    order_id: str | None,
    facility_id: str | None,
    facility_config: dict[str, Any] | None = None,
    ocr_payload: dict[str, Any] | None = None,
    draft_template_id: str | None = None,
    allow_workflow_resolution: bool = True,
    log_context: str = "",
) -> tuple[dict[str, Any] | None, dict[str, Any] | None, str | None, str | None]:
    # Historical OCR/draft arguments never select the authoritative template.
    normalized_facility_id = str(facility_id or "").strip() or None
    if not normalized_facility_id:
        return None, None, None, "facility_missing"
    resolved_facility_config = facility_config
    try:
        if resolved_facility_config is None:
            resolved_facility_config = (
                _read_order_authored_facility_config(order_id, normalized_facility_id)
                if order_id else config_service.get_authored_facility_config(normalized_facility_id)
            )
        if not isinstance(resolved_facility_config, dict):
            return None, None, None, "facility_not_found"
        if resolved_facility_config.get("facility_id") != normalized_facility_id:
            return resolved_facility_config, None, None, "configured_execution_facility_mismatch"
        authored = config_service._validate_authored_facility_config(resolved_facility_config, None)
    except ValueError as exc:
        return resolved_facility_config, None, None, str(exc)
    template = deepcopy(authored["fax_template"])
    return resolved_facility_config, template, template.get("template_id"), None


def _resolve_reparse_own_week(*, captured_week, received_at, lines, own_payload):
    try:
        return require_explicit_ingest_week(captured_week)
    except ValueError:
        return None


def _resolve_order_current_week_selection(order: Order | dict[str, Any] | None) -> dict[str, Any]:
    if isinstance(order, dict):
        stored_week_value = (
            order.get("stored_week_value")
            or order.get("persisted_week_value")
            or order.get("week_code")
            or order.get("week_value")
            or order.get("week")
        )
        received_at = order.get("received_at")
        facility_id = order.get("facility")
    else:
        stored_week_value = getattr(order, "week_code", None)
        received_at = getattr(order, "received_at", None)
        facility_id = getattr(order, "facility_code", None)
    return week_candidate_service.resolve_current_week_selection(
        stored_week_value,
        received_at=received_at,
        facility_id=str(facility_id or "").strip() or None,
    )


def _resolve_order_current_sheet_week_value(order: Order | dict[str, Any] | None) -> str | None:
    selection = _resolve_order_current_week_selection(order)
    return str(selection.get("resolved_week_value") or "").strip() or None


def get_order_week_options(order_id: str) -> tuple[list[dict[str, Any]] | None, str | None]:
    with session_scope() as session:
        order = session.get(Order, order_id)
        if not order:
            return None, "order_not_found"
        facility_id = (order.facility_code or "").strip() or None
        current_week_selection = _resolve_order_current_week_selection(order)
        current_week_value = current_week_selection.get("stored_week_value")
        current_week_id = current_week_selection.get("month_id")
        selected_week_value = current_week_selection.get("resolved_week_value")
        if not (isinstance(selected_week_value, str) and "@" in selected_week_value):
            selected_week_value = None

    candidate_months: list[str] = []

    def _append(value: object) -> None:
        month_id = _to_sheet_month_id(value)
        if month_id and month_id not in candidate_months:
            candidate_months.append(month_id)

    anchor_month = _to_sheet_month_id(selected_week_value) or current_week_id
    if not anchor_month:
        return [], None

    for delta in (-2, -1, 0, 1, 2):
        _append(_shift_sheet_month_id(anchor_month, delta))

    options: list[dict[str, Any]] = []
    seen_week_values: set[str] = set()
    for month_id in candidate_months:
        for item in week_candidate_service.build_week_option_entries(month_id, facility_id):
            week_value = str(item.get("week_id") or "").strip()
            raw_start_date = str(item.get("date_from") or "").strip()
            raw_end_date = str(item.get("date_to") or "").strip()
            if not week_value or not raw_start_date or not raw_end_date:
                continue
            if week_value in seen_week_values:
                continue
            try:
                start_date = date.fromisoformat(raw_start_date)
                end_date = date.fromisoformat(raw_end_date)
            except Exception:
                continue
            selected = week_value == selected_week_value
            options.append(
                {
                    "week_id": week_value,
                    "label": str(item.get("label") or week_value),
                    "date_from": raw_start_date,
                    "date_to": raw_end_date,
                    "selected": selected,
                }
            )
            seen_week_values.add(week_value)
    if selected_week_value and not any(
        str(item.get("week_id") or "").strip() == selected_week_value for item in options
    ):
        selected_month_id, selected_week_start, selected_week_end = _parse_sheet_week_value(selected_week_value)
        if selected_month_id and isinstance(selected_week_start, date) and isinstance(selected_week_end, date):
            for item in options:
                item["selected"] = False
            options.insert(
                0,
                {
                    "week_id": selected_week_value,
                    "label": _format_sheet_week_label(selected_week_value),
                    "date_from": selected_week_start.isoformat(),
                    "date_to": selected_week_end.isoformat(),
                    "selected": True,
                },
            )
    return options, None


def _resolve_order_fax_template(order_id: str) -> dict[str, Any] | None:
    try:
        return _read_order_authored_facility_config(order_id)["fax_template"]
    except ValueError:
        return None


def _week_selection_conflict_detail(
    *,
    order: Order,
    expected_value: str | None,
    desired_value: str | None,
) -> dict[str, Any] | None:
    expected = str(expected_value or "").strip()
    desired = str(desired_value or "").strip()
    if not expected:
        return None
    selection = _resolve_order_current_week_selection(order)
    canonical_current = str(selection.get("resolved_week_value") or "").strip() or None
    raw_current = _normalize_sheet_week_value(order.week_code) or _to_sheet_month_id(order.week_code) or str(order.week_code or "").strip() or None
    current_candidates = {
        str(item).strip()
        for item in (
            canonical_current,
            raw_current,
            selection.get("month_id"),
        )
        if str(item or "").strip()
    }
    if expected in current_candidates or desired in current_candidates:
        return None
    return {
        "error": "stale_week_conflict",
        "expected_week": expected or None,
        "current_week": canonical_current or raw_current,
        "desired_week": desired or None,
    }
