"""Authored geometry receipts and operator override validation."""

from typing import Any
from copy import deepcopy
import hashlib
from src.services import hakodate_physical_menu_row_service
from src.services.workflow_attempt_guard_service import (
    canonical_snapshot_json,
    snapshots_equal,
)
from .menu_position import _build_position_menu_entries_safe


def _authored_geometry_page(configured_input):
    template = (configured_input.get("facility") or {}).get("fax_template") if isinstance(configured_input, dict) else None
    page = template.get("page") if isinstance(template, dict) else None
    if type(page) is not int or page <= 0:
        raise ValueError("geometry_template_page_required")
    return page


def geometry_source_digest(selected_pdf_receipt, configured_input, order_input_identity, *, physical_entries=None, session=None):
    if not isinstance(selected_pdf_receipt, dict) or not isinstance(configured_input, dict) or not isinstance(order_input_identity, dict):
        raise ValueError("geometry_source_proof_required")
    layout = (configured_input.get("facility") or {}).get("fax_template")
    if not isinstance(layout, dict) or not layout or not selected_pdf_receipt.get("sha256"):
        raise ValueError("geometry_source_proof_required")
    page = _authored_geometry_page(configured_input)
    facility = order_input_identity.get("facility_code")
    week = order_input_identity.get("week_code")
    if not facility or not week:
        raise ValueError("geometry_source_identity_missing")
    if physical_entries is not None:
        entries = deepcopy(physical_entries)
    elif session is not None:
        entries = _build_position_menu_entries_safe(week, facility, session=session)
    else:
        entries = _build_position_menu_entries_safe(week, facility)
    if not entries:
        raise ValueError("geometry_physical_menu_missing")
    physical_keys = hakodate_physical_menu_row_service.physical_row_keys_from_entries(entries)
    physical_rows = ["__".join(key) for key in physical_keys]
    inputs = {"selected_pdf_receipt": selected_pdf_receipt, "configured_input": configured_input, "order_input_identity": order_input_identity, "page": page, "layout": layout, "physical_menu_entries": entries, "physical_menu_row_ids": physical_rows}
    return hashlib.sha256(canonical_snapshot_json(inputs).encode()).hexdigest()


def _validate_geometry_source(source, selected_pdf_receipt, configured_input, order_input_identity, *, session=None):
    if not isinstance(source, dict) or not source.get("geometry_source_digest") or not isinstance(source.get("physical_menu_entries"), list):
        raise ValueError("geometry_source_proof_required")
    if source["geometry_source_digest"] != geometry_source_digest(selected_pdf_receipt, configured_input, order_input_identity, physical_entries=source["physical_menu_entries"]):
        raise ValueError("geometry_source_input_changed")
    session_kwargs = {"session": session} if session is not None else {}
    if source["geometry_source_digest"] != geometry_source_digest(selected_pdf_receipt, configured_input, order_input_identity, **session_kwargs):
        raise ValueError("geometry_source_input_changed")


def _normalize_operator_quad_override(
    value: object,
    *,
    render_width: int | None = None,
    selected_pdf_receipt: dict[str, Any] | None = None,
    configured_input: dict[str, Any] | None = None,
    order_input_identity: dict[str, Any] | None = None,
    session: Any = None,
) -> tuple[list[list[float]] | None, str | None]:
    if not isinstance(value, dict):
        return None, None
    source = value.get("source_receipt")
    configured_digest = hashlib.sha256(canonical_snapshot_json(configured_input).encode("utf-8")).hexdigest()
    if not isinstance(source, dict) or selected_pdf_receipt is None or not snapshots_equal(source.get("selected_pdf_receipt"), selected_pdf_receipt) or configured_input is None or source.get("configured_input_digest") != configured_digest:
        raise ValueError("quad_source_input_changed")
    if order_input_identity is None or not snapshots_equal(source.get("order_input_identity"), order_input_identity):
        raise ValueError("quad_source_input_changed")
    session_kwargs = {"session": session} if session is not None else {}
    _validate_geometry_source(source, selected_pdf_receipt, configured_input, order_input_identity, **session_kwargs)
    coordinate_space = value.get("coordinate_space")
    if render_width is not None and isinstance(coordinate_space, dict):
        mode = str(coordinate_space.get("mode") or "").strip()
        width = coordinate_space.get("width")
        try:
            width_value = int(width)
        except (TypeError, ValueError):
            return None, None
        if mode != "render_width" or width_value != int(render_width):
            return None, None
    quad = value.get("quad_px")
    if not isinstance(quad, list) or len(quad) != 4:
        return None, None
    normalized: list[list[float]] = []
    for point in quad:
        if not isinstance(point, list | tuple) or len(point) != 2:
            return None, None
        try:
            x = float(point[0])
            y = float(point[1])
        except (TypeError, ValueError):
            return None, None
        if x < 0 or y < 0:
            return None, None
        if render_width is not None and x > float(render_width) + 1.0:
            return None, None
        normalized.append([round(x, 2), round(y, 2)])
    source = str(value.get("quad_source") or "operator_manual").strip() or "operator_manual"
    if not any(token in source.lower() for token in ("operator", "manual", "user_adjusted", "quad_override")):
        source = f"operator_{source}"
    return normalized, source


def _validate_axis_source(value, selected_pdf_receipt, configured_input, order_input_identity, *, session=None):
    source = value.get("source_receipt")
    digest = hashlib.sha256(canonical_snapshot_json(configured_input).encode()).hexdigest()
    if not isinstance(source, dict) or selected_pdf_receipt is None or configured_input is None or not snapshots_equal(source.get("selected_pdf_receipt"), selected_pdf_receipt) or source.get("configured_input_digest") != digest or not snapshots_equal(source.get("order_input_identity"), order_input_identity):
        raise ValueError("axis_source_input_changed")
    session_kwargs = {"session": session} if session is not None else {}
    _validate_geometry_source(source, selected_pdf_receipt, configured_input, order_input_identity, **session_kwargs)


def _normalize_operator_header_axis_override(value: object, *, selected_pdf_receipt=None, configured_input=None, order_input_identity=None, session=None) -> dict[str, Any] | None:
    if not isinstance(value, dict):
        return None
    session_kwargs = {"session": session} if session is not None else {}
    _validate_axis_source(value, selected_pdf_receipt, configured_input, order_input_identity, **session_kwargs)
    return deepcopy(value)


def _normalize_operator_row_axis_override(value: object, *, selected_pdf_receipt=None, configured_input=None, order_input_identity=None, session=None) -> dict[str, Any] | None:
    if not isinstance(value, dict):
        return None
    session_kwargs = {"session": session} if session is not None else {}
    _validate_axis_source(value, selected_pdf_receipt, configured_input, order_input_identity, **session_kwargs)
    # Validate geometry in the shared pipeline; never silently replace saved input
    # with automatic estimation, including older edits lacking day boundaries.
    return deepcopy(value)
