"""Resolve the template exclusively from the captured facility and policy."""
from typing import Any

from src.services.processing_rules import ProcessingRules


def captured_fax_template(item: dict[str, Any], facility_code: str) -> dict[str, Any]:
    template_id = (
        str(
            item.get("fax_template_id")
            or item.get("template_id")
            or item.get("resolved_template_id")
            or ""
        ).strip()
        or None
    )
    rules = ProcessingRules.captured(item.get("configured_input"), error="hakodate_captured_config_required")
    return rules.fax_template(facility_code, template_id)


def header_row_count(template: dict[str, Any]) -> int:
    for key in ("hakodate_header_rows", "grid_header_rows", "header_rows"):
        if template.get(key) is not None:
            count = int(template[key])
            return count if count > 0 else 2
    return 2


def data_row_count(
    template: dict[str, Any],
    skeleton_rows: list[dict[str, Any]] | None = None,
) -> int | None:
    for key in ("hakodate_data_row_count", "data_row_count", "grid_data_row_count"):
        try:
            value = int(template.get(key))
        except Exception:
            value = 0
        if value > 0:
            return value
    if isinstance(skeleton_rows, list) and skeleton_rows:
        return len(skeleton_rows)
    row_edges = template.get("grid_row_edges") or template.get("row_edges")
    if isinstance(row_edges, list) and len(row_edges) >= 2:
        return max(0, len(row_edges) - 1 - header_row_count(template))
    return None


def slot_columns(template):
    columns = template.get("columns")
    if not isinstance(columns, list) or not columns:
        columns = template.get("grid_columns")
    return columns if isinstance(columns, list) else []
