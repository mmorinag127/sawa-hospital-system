"""Sheet projection, quantity mapping, and projection history."""

from typing import Any
from copy import deepcopy
import json
import math
import re
from loguru import logger
from datetime import date, datetime
from sqlalchemy import select, or_
from src.db import session_scope
from src.models.order import Order
from src.models.ocr_job import OcrJob
from src.models.user import AuditLog
from src.services import config_service
from src.services.fax_extractor import structured_cell_issues_from_payload
from src.services.fax_parser import parse_order_lines
from src.services.ingest_policy import (
    parse_date_string,
    require_explicit_ingest_week,
)
from src.services.template_field_schema_service import (
    authored_quantity_identity,
    quantity_field_identities_for_fields,
    normalize_aux_semantic_display_value,
)
from src.services.ocr_job_service import (
    get_recorded_order_job_bindings,
    get_job_request_mode,
    describe_job_state as describe_ocr_job_state,
)
from src.services.workflow_attempt_guard_service import (
    current_nonworkflow_execution,
)
from .hakodate import _build_ocr_numeric_cell_item, _empty_ocr_numeric_cell_summary
from .menu_position import _apply_menu_matching, _source_uses_weekly_menu_shell
from .order_config import _resolve_reparse_own_week
from .primitives import (
    _SHEET_TRANSLATION,
    _build_canonical_menu_key,
    _build_sheet_fields_and_indexes,
    _canonical_daypart_key,
    _coerce_sheet_quantity_upper_bound,
    _coerce_table_cell,
    _draft_fields_look_generic,
    _explicit_sheet_date_parts,
    _field_value_to_str,
    _get_row_fields,
    _is_aux_sheet_field,
    _is_sheet_note_field,
    _normalize_bag_summary_date,
    _normalize_daypart_key,
    _normalize_debug_timestamp,
    _normalize_menu_text,
    _normalize_sheet_date_key,
    _normalize_sheet_diet,
    _normalize_sheet_text,
    _parse_sheet_week_value,
    _parse_strict_numeric_cell,
    _resolve_structural_row_field_indexes,
    _sheet_row_identity,
)
from .revisions import _load_ocr_history_diagnostics, _load_order_sheet_revisions
from .runtime import _captured_reparse_read_input, _workflow_ocr_job_id, _workflow_ocr_order_id
from .sheet_cells import (
    _CanonicalOcrProjectionError as _CanonicalOcrProjectionError,
    _canonicalize_block_helper_display_rows,
    _collect_sheet_dates_from_payload,
    _extract_sheet_rows_from_payload,
    _extract_sheet_rows_from_payload_uncanonicalized,
    _extract_standalone_quantity_candidates,
    _is_excluded_aggregation_diet,
    _resolve_block_helper_column_indexes,
    _resolve_helper_column_semantics,
    _template_quantity_column_indexes,
)


def _parse_materialization_quantity_cell(value: object) -> float | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    normalized = (
        text.replace("<br>", " ")
        .replace("<br/>", " ")
        .replace("<br />", " ")
        .translate(_SHEET_TRANSLATION)
    )
    compact = re.sub(r"[\s　]+", "", normalized)
    compact = compact.replace(",", "").replace("，", "")
    compact = compact.replace("．", ".").replace("。", ".")
    compact = compact.strip("()[]（）")
    if not re.fullmatch(r"-?\d+(?:\.\d+)?", compact):
        return None
    try:
        parsed = float(compact)
    except Exception:
        return None
    if parsed < 0:
        return None
    if not parsed.is_integer():
        return None
    return parsed


def _normalize_materialization_row_values(
    *,
    fields: list[str],
    row: object,
) -> list[str]:
    if isinstance(row, list):
        values = [_coerce_table_cell(cell) for cell in row]
    elif isinstance(row, dict):
        values = [_coerce_table_cell(row.get(field)) for field in fields]
    else:
        return []
    if len(values) < len(fields):
        values = values + [""] * (len(fields) - len(values))
    return values


def _materialization_confidence_score_from_tier(value: object) -> float | None:
    token = str(value or "").strip().lower()
    if not token:
        return None
    # Exact recognizer scores are not persisted in saved sheets. Preserve a stable
    # numeric proxy that matches the tier thresholds used by Hakodate OCR.
    if token in {"strict", "high"}:
        return 0.45
    if token in {"medium", "mid"}:
        return 0.15
    if token in {"low", "weak"}:
        return 0.05
    try:
        parsed = float(token)
    except Exception:
        return None
    return parsed if math.isfinite(parsed) else None


def _materialization_row_metadata_values(
    *,
    rows_payload: object,
    row_index: int,
    fields: list[str],
) -> list[str]:
    if not isinstance(rows_payload, list) or row_index < 0 or row_index >= len(rows_payload):
        return [""] * len(fields)
    values = _normalize_materialization_row_values(fields=fields, row=rows_payload[row_index])
    if not values:
        return [""] * len(fields)
    return values


def _materialization_quantity_cell_issues(
    *, fields: object, rows_payload: object, template: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    if not isinstance(fields, list) or not isinstance(rows_payload, list):
        return []
    normalized_fields = [str(field if field is not None else "").strip() for field in fields]
    identities = quantity_field_identities_for_fields(template, normalized_fields)
    quantity_columns = {}
    for index, field in enumerate(normalized_fields):
        if field in identities:
            quantity_columns[index] = True
    normalized_rows = [
        _normalize_materialization_row_values(fields=normalized_fields, row=row)
        for row in rows_payload
    ]
    issues = []
    for row_index, row in enumerate(normalized_rows):
        for column_index, mapped in quantity_columns.items():
            raw = row[column_index] if column_index < len(row) else ""
            if raw.strip() and (not mapped or _parse_materialization_quantity_cell(raw) is None):
                issues.append({
                    "row_index": row_index, "column_index": column_index,
                    "field": normalized_fields[column_index],
                    "issue_code": "review_required" if mapped else "sheet_template_field_invalid",
                    "severity": "warning",
                    "source": "draft_sheet", "raw": raw, "value": raw,
                })
    return issues


def _materialization_identity_rows(
    *, fields: object, rows_payload: object, template: dict[str, Any] | None,
    existing_week_code: str | None,
) -> tuple[list[tuple[int, date, str, str]], list[dict[str, Any]]]:
    issues: list[dict[str, Any]] = []

    def issue(row_index: int | None, column_index: int | None, raw: object, code: str) -> None:
        issues.append({"row_index": row_index, "column_index": column_index,
                       "field": fields[column_index] if isinstance(fields, list) and column_index is not None else None,
                       "raw": deepcopy(raw), "value": deepcopy(raw), "source": "draft_sheet",
                       "issue_code": code, "severity": "warning"})

    if not isinstance(fields, list) or not isinstance(rows_payload, list) or not isinstance(template, dict):
        issue(None, None, fields, "sheet_template_field_invalid")
        return [], issues
    normalized_fields = [str(field if field is not None else "").strip() for field in fields]
    indexes = _resolve_structural_row_field_indexes(normalized_fields)[:3]
    if (not all(normalized_fields) or len(set(normalized_fields)) != len(normalized_fields)
            or _draft_fields_look_generic(normalized_fields) or any(index is None for index in indexes)
            or not _build_sheet_quantity_index(normalized_fields, template=template, include_excluded=False)):
        issue(None, None, fields, "sheet_template_field_invalid")
        return [], issues
    date_idx, daypart_idx, menu_idx = indexes
    for aliases in ({"daypart", "meal", "time"}, {"menu", "menuname", "menu_name"}):
        if sum(_normalize_sheet_text(field).lower() in aliases for field in normalized_fields) != 1:
            issue(None, None, fields, "sheet_template_field_invalid")
    if sum(field.lower().startswith("date") for field in normalized_fields) != 1:
        issue(None, None, fields, "sheet_template_field_invalid")
    if issues:
        return [], issues
    month_id, start, end = _parse_sheet_week_value(existing_week_code)
    previous: list[Any] | None = None
    resolved = []
    for row_index, row in enumerate(rows_payload):
        if not isinstance(row, (list, dict)):
            issue(row_index, None, row, "sheet_row_identity_invalid")
            previous = None
            continue
        values = _normalize_materialization_row_values(fields=normalized_fields, row=row)
        if not any(value.strip() for value in values):
            continue
        if values[date_idx].strip() and _explicit_sheet_date_parts(values[date_idx]) is None:
            issue(row_index, date_idx, values[date_idx], "sheet_date_identity_unresolved")
            previous = None
            continue
        try:
            copied = _authored_sheet_identity_value_copy(
                values, indexes=indexes, template=template, previous=previous,
            )
        except _CanonicalOcrProjectionError:
            issue(row_index, None, row, "sheet_row_identity_invalid")
            previous = None
            continue
        raw_date = _safe_row_get(copied, date_idx)
        parts = _explicit_sheet_date_parts(raw_date)
        parsed_date = None
        if parts is not None:
            year, month, day, weekday = parts
            years = {year} if year is not None else (
                set(range(start.year, end.year + 1)) if start is not None and end is not None
                else {int(month_id[:4])} if month_id else set()
            )
            dates = []
            for candidate_year in years:
                try:
                    candidate = date(candidate_year, month, day)
                except ValueError:
                    continue
                if not year and len(years) > 1 and not start <= candidate <= end:
                    continue
                dates.append(candidate)
            if len(dates) == 1:
                parsed_date = dates[0]
                if weekday is not None and parsed_date.weekday() != weekday:
                    parsed_date = None
        daypart = _canonical_daypart_key(_safe_row_get(copied, daypart_idx))
        menu_name = _safe_row_get(copied, menu_idx).strip()
        if parsed_date is None:
            issue(row_index, date_idx, values[date_idx], "sheet_date_identity_unresolved")
        if not daypart:
            issue(row_index, daypart_idx, values[daypart_idx], "sheet_daypart_identity_unresolved")
        if not menu_name:
            issue(row_index, menu_idx, values[menu_idx], "sheet_menu_identity_unresolved")
        if parsed_date is None or not daypart or not menu_name:
            previous = None
            continue
        previous = copied
        resolved.append((row_index, parsed_date, daypart, menu_name))
    return resolved, issues


def _build_materialization_lines_from_sheet_rows(
    *,
    fields: object,
    rows_payload: object,
    cell_confidence_rows: object | None = None,
    cell_score_rows: object | None = None,
    cell_provenance_rows: object | None = None,
    received_at: datetime,
    date_policy: dict,
    template: dict[str, Any] | None = None,
    existing_week_code: str | None = None,
) -> list[dict[str, Any]]:
    identities, identity_issues = _materialization_identity_rows(
        fields=fields, rows_payload=rows_payload, template=template, existing_week_code=existing_week_code,
    )
    if identity_issues:
        raise ValueError("sheet_identity_review_required")
    if _materialization_quantity_cell_issues(fields=fields, rows_payload=rows_payload, template=template):
        raise ValueError("sheet_ocr_review_required")
    normalized_fields = [str(field or "").strip() for field in fields if str(field or "").strip()]
    if not normalized_fields or _draft_fields_look_generic(normalized_fields):
        return []

    date_idx, daypart_idx, menu_idx, _ = _resolve_structural_row_field_indexes(normalized_fields)
    quantity_index = _build_sheet_quantity_index(normalized_fields, template=template, include_excluded=False)
    if menu_idx is None or not quantity_index:
        return []

    note_idx = (
        normalized_fields.index("remarks")
        if "remarks" in normalized_fields
        else (normalized_fields.index("note") if "note" in normalized_fields else None)
    )
    materialized_lines: list[dict[str, Any]] = []

    for row_index, parsed_date, daypart, menu_name in identities:
        row = rows_payload[row_index]
        values = _normalize_materialization_row_values(fields=normalized_fields, row=row)
        if not values:
            continue
        confidence_values = _materialization_row_metadata_values(
            rows_payload=cell_confidence_rows,
            row_index=row_index,
            fields=normalized_fields,
        )
        score_values = _materialization_row_metadata_values(
            rows_payload=cell_score_rows,
            row_index=row_index,
            fields=normalized_fields,
        )
        provenance_values = _materialization_row_metadata_values(
            rows_payload=cell_provenance_rows,
            row_index=row_index,
            fields=normalized_fields,
        )

        change_note = str(values[note_idx] or "").strip() if note_idx is not None and note_idx < len(values) else ""

        for (diet_key, area_key), col_idx in quantity_index.items():
            if col_idx < 0 or col_idx >= len(values):
                continue
            qty = _parse_materialization_quantity_cell(values[col_idx])
            if qty is None:
                continue
            confidence_tier = str(confidence_values[col_idx] if col_idx < len(confidence_values) else "").strip()
            confidence_score = str(score_values[col_idx] if col_idx < len(score_values) else "").strip()
            provenance = str(provenance_values[col_idx] if col_idx < len(provenance_values) else "").strip()
            ocr_confidence = _materialization_confidence_score_from_tier(confidence_score)
            if ocr_confidence is None:
                ocr_confidence = _materialization_confidence_score_from_tier(confidence_tier)
            value_source = "ocr" if confidence_tier or provenance.startswith("hakodate_ocr") else None
            materialized_lines.append(
                {
                    "date": parsed_date,
                    "daypart": daypart,
                    "menu_name": menu_name,
                    "diet_type": diet_key,
                    "area_id": area_key,
                    "bag_type": None,
                    "quantity_original": int(qty) if float(qty).is_integer() else qty,
                    "quantity_corrected": None,
                    "change_note": change_note or None,
                    "source_row_index": row_index,
                    "source_col_index": col_idx,
                    "source_field": normalized_fields[col_idx] if col_idx < len(normalized_fields) else None,
                    "value_source": value_source,
                    "was_user_edited": False if value_source == "ocr" else None,
                    "ocr_confidence": ocr_confidence,
                    "ocr_confidence_tier": confidence_tier or None,
                    "cell_image_ref": None,
                }
            )

    return _apply_change_override_priority_to_lines(materialized_lines)


def _build_change_override_group_key(line: dict[str, Any]) -> tuple[object, ...] | None:
    if not isinstance(line, dict):
        return None
    diet_key = line.get("diet_type")
    if diet_key not in {"regular", "change_1", "change_2"}:
        return None
    source_row_raw = line.get("source_row_index")
    try:
        source_row_index = int(source_row_raw) if source_row_raw is not None else None
    except Exception:
        source_row_index = None
    return (
        source_row_index if source_row_index is not None and source_row_index >= 0 else None,
        _normalize_bag_summary_date(line.get("date")),
        _normalize_daypart_key(line.get("daypart")),
        _normalize_sheet_text(line.get("menu_name")),
        authored_quantity_identity(line.get("diet_type"), line.get("area_id"))[1],
        _normalize_sheet_text(line.get("bag_type")).lower(),
    )


def _apply_change_override_priority_to_lines(
    lines: list[dict[str, Any]] | None,
) -> list[dict[str, Any]]:
    if not isinstance(lines, list) or not lines:
        return []

    grouped: dict[tuple[object, ...], list[tuple[int, dict[str, Any]]]] = {}
    ordered_group_keys: list[tuple[object, ...]] = []
    passthrough: list[tuple[int, dict[str, Any]]] = []

    for idx, line in enumerate(lines):
        if not isinstance(line, dict):
            continue
        group_key = _build_change_override_group_key(line)
        if group_key is None:
            passthrough.append((idx, line))
            continue
        bucket = grouped.setdefault(group_key, [])
        if not bucket:
            ordered_group_keys.append(group_key)
        bucket.append((idx, line))

    collapsed: list[tuple[int, dict[str, Any]]] = list(passthrough)
    for group_key in ordered_group_keys:
        entries = grouped.get(group_key) or []
        if not entries:
            continue
        by_diet: dict[str, list[tuple[int, dict[str, Any]]]] = {}
        for idx, line in entries:
            diet_key = _normalize_sheet_diet(line.get("diet_type"))
            if not diet_key:
                continue
            by_diet.setdefault(diet_key, []).append((idx, line))
        # If the same override diet appears multiple times for the same group,
        # the relationship is ambiguous. Keep the original lines untouched.
        if any(len(bucket) > 1 for bucket in by_diet.values()):
            collapsed.extend(entries)
            continue
        selected: tuple[int, dict[str, Any]] | None = None
        for diet_key in ("change_2", "change_1", "regular"):
            bucket = by_diet.get(diet_key) or []
            if bucket:
                selected = bucket[0]
                break
        if selected is None:
            collapsed.extend(entries)
            continue
        _, selected_line = selected
        normalized = dict(selected_line)
        normalized["diet_type"] = "regular"
        collapsed.append((min(idx for idx, _ in entries), normalized))

    collapsed.sort(key=lambda item: item[0])
    return [dict(line) for _, line in collapsed]


def _apply_change_override_priority_to_quantity_summary(
    summary: dict[tuple[int, str, str | None], float],
) -> dict[tuple[int, str, str | None], float]:
    if not summary:
        return {}

    regular_like: dict[tuple[int, str | None], dict[str, float]] = {}
    normalized: dict[tuple[int, str, str | None], float] = {}

    for (row_index, diet_key, area_key), qty in summary.items():
        normalized_diet, normalized_area = authored_quantity_identity(diet_key, area_key)
        if normalized_diet in {"regular", "change_1", "change_2"}:
            bucket = regular_like.setdefault((row_index, normalized_area), {})
            bucket[normalized_diet] = float(qty)
            continue
        normalized[(row_index, normalized_diet, normalized_area)] = float(qty)

    for (row_index, area_key), bucket in regular_like.items():
        effective_qty = (
            bucket.get("change_2")
            if bucket.get("change_2") is not None
            else bucket.get("change_1")
            if bucket.get("change_1") is not None
            else bucket.get("regular")
        )
        if effective_qty is None:
            continue
        normalized[(row_index, "regular", area_key)] = float(effective_qty)

    return normalized


def _build_sheet_quantity_index(
    fields: list[str],
    *,
    template: dict[str, Any] | None = None,
    include_excluded: bool = True,
) -> dict[tuple[str, str | None], int]:
    quantity_index: dict[tuple[str, str | None], int] = {}
    identities = quantity_field_identities_for_fields(template, fields)
    for idx, field in enumerate(fields):
        if field not in identities:
            continue
        diet, area = identities[field]
        if not include_excluded and _is_excluded_aggregation_diet(diet):
            continue
        quantity_index[(diet, area)] = idx
    return quantity_index


def _numeric_string_add(current: str, qty: float) -> str:
    base = 0.0
    if current:
        try:
            base = float(current)
        except Exception:
            base = 0.0
    value = base + qty
    if float(value).is_integer():
        return str(int(value))
    return str(value)


def _collect_dates_from_sheet_rows(
    rows: list[dict[str, Any]],
    *,
    fields: list[str],
    received_at: datetime,
    explicit_week: str | None = None,
) -> set[date]:
    require_explicit_ingest_week(explicit_week)
    if not rows or not fields:
        return set()
    date_idx = next((idx for idx, field in enumerate(fields) if field.startswith("date")), None)
    if date_idx is None:
        return set()
    dates: set[date] = set()
    for row in rows:
        values = row.get("values")
        if not isinstance(values, list) or date_idx >= len(values):
            continue
        raw = values[date_idx]
        parsed = parse_date_string(raw.isoformat() if isinstance(raw, date) else raw,
            received_at, explicit_week=explicit_week)
        if parsed:
            dates.add(parsed)
    return dates


def _collect_sheet_dates_from_rows(
    rows: list[list[Any]] | None, *, received_at: datetime, fields: list[str],
    explicit_week: str | None = None,
) -> set[date]:
    require_explicit_ingest_week(explicit_week)
    dates: set[date] = set()
    date_indexes = [index for index, field in enumerate(fields) if field.startswith("date")]
    for row in rows or []:
        if not isinstance(row, list):
            continue
        for index in date_indexes:
            if index >= len(row):
                continue
            raw = row[index]
            parsed = parse_date_string(raw.isoformat() if isinstance(raw, date) else raw, received_at, explicit_week=explicit_week)
            if parsed:
                dates.add(parsed)
    return dates


def _resolve_semantic_aux_display_value(
    *,
    current_value: object,
    candidate_value: object,
    semantic: str | None,
) -> str:
    normalized_semantic = str(semantic or "").strip().lower()
    if normalized_semantic == "slot_label":
        preserved_value = normalize_aux_semantic_display_value(current_value, normalized_semantic)
        candidate_normalized = normalize_aux_semantic_display_value(candidate_value, normalized_semantic)
        return preserved_value or candidate_normalized
    candidate_text = _field_value_to_str(candidate_value).strip()
    if candidate_text and candidate_text != "-":
        return candidate_text
    return _field_value_to_str(current_value).strip()


def _overlay_payload_aux_cells_onto_sheet_rows(
    *,
    rows: list[dict[str, Any]] | None,
    fields: list[str] | None,
    header: list[str] | None = None,
    payload_rows: list[list[str]] | None,
    raw_payload: dict[str, Any] | None = None,
    template: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    cloned_rows = [deepcopy(item) for item in (rows or []) if isinstance(item, dict)]
    normalized_fields = [str(field or "").strip() for field in (fields or []) if str(field or "").strip()]
    normalized_payload_rows = [
        [_field_value_to_str(cell) for cell in row]
        for row in (payload_rows or [])
        if isinstance(row, list)
    ]
    if not cloned_rows or not normalized_fields or not normalized_payload_rows:
        return cloned_rows
    normalized_payload_rows, _helper_stats = _canonicalize_block_helper_display_rows(
        rows=normalized_payload_rows,
        fields=normalized_fields,
        header=header,
    )
    aux_columns = [
        idx
        for idx, field in enumerate(normalized_fields)
        if _is_aux_sheet_field(field)
    ]
    if not aux_columns:
        return cloned_rows
    helper_semantics = _resolve_helper_column_semantics(fields=normalized_fields, header=header)
    block_total_columns = {
        idx for idx, semantic in helper_semantics.items() if semantic == "block_total"
    }
    row_mapping, _stage_counts, _mapping_stage = _build_payload_row_mapping_by_menu_priority(
        rows=cloned_rows,
        fields=normalized_fields,
        payload_rows=normalized_payload_rows,
        quantity_index=None,
        template=template,
    )
    if not row_mapping:
        return cloned_rows
    for row_idx, payload_idx in row_mapping.items():
        if row_idx < 0 or row_idx >= len(cloned_rows):
            continue
        if payload_idx < 0 or payload_idx >= len(normalized_payload_rows):
            continue
        values = cloned_rows[row_idx].get("values")
        if not isinstance(values, list):
            values = []
        payload_row = normalized_payload_rows[payload_idx]
        for col_idx in aux_columns:
            while len(values) <= col_idx:
                values.append("")
            semantic = helper_semantics.get(col_idx)
            if semantic == "slot_label":
                candidate_value = payload_row[col_idx] if col_idx < len(payload_row) else ""
                values[col_idx] = _resolve_semantic_aux_display_value(
                    current_value=values[col_idx],
                    candidate_value=candidate_value,
                    semantic=semantic,
                )
                continue
            if col_idx >= len(payload_row):
                continue
            aux_value = _field_value_to_str(payload_row[col_idx])
            if col_idx in block_total_columns:
                values[col_idx] = aux_value
                continue
            if not aux_value or aux_value == "-":
                continue
            values[col_idx] = aux_value
        cloned_rows[row_idx]["values"] = values
    return cloned_rows


def _project_payload_display_cells_onto_sheet_row_lists(
    *,
    rows: list[list[str]] | None,
    fields: list[str] | None,
    header: list[str] | None = None,
    payload_rows: list[list[str]] | None,
    raw_payload: dict[str, Any] | None = None,
    template: dict[str, Any] | None = None,
) -> tuple[list[list[str]], dict[str, int]]:
    normalized_rows = [
        [_field_value_to_str(cell) for cell in row]
        for row in (rows or [])
        if isinstance(row, list)
    ]
    normalized_fields = [str(field or "").strip() for field in (fields or []) if str(field or "").strip()]
    normalized_payload_rows = [
        [_field_value_to_str(cell) for cell in row]
        for row in (payload_rows or [])
        if isinstance(row, list)
    ]
    if not normalized_rows or not normalized_fields or not normalized_payload_rows:
        return normalized_rows, {}
    normalized_payload_rows, _helper_stats = _canonicalize_block_helper_display_rows(
        rows=normalized_payload_rows,
        fields=normalized_fields,
        header=header,
    )
    display_columns = [
        idx
        for idx, field in enumerate(normalized_fields)
        if _is_aux_sheet_field(field) or _is_sheet_note_field(field)
    ]
    if not display_columns:
        return normalized_rows, {}
    helper_semantics = _resolve_block_helper_column_indexes(fields=normalized_fields, header=header)
    block_total_columns = {
        idx for idx, semantic in helper_semantics.items() if semantic == "block_total"
    }
    row_mapping, projection_stats, _mapping_stage = _build_canonical_payload_row_mapping(
        rows=[{"values": row} for row in normalized_rows],
        fields=normalized_fields,
        payload_rows=normalized_payload_rows,
        template=template,
    )
    resolved_rows: list[list[str]] = []
    for row_idx, row in enumerate(normalized_rows):
        resolved = list(row)
        payload_idx = row_mapping.get(row_idx)
        values = normalized_payload_rows[payload_idx] if payload_idx is not None else None
        if isinstance(values, list):
            for col_idx in display_columns:
                if col_idx >= len(values):
                    continue
                display_value = _field_value_to_str(values[col_idx])
                if col_idx not in block_total_columns and (not display_value.strip() or display_value == "-"):
                    continue
                while len(resolved) <= col_idx:
                    resolved.append("")
                resolved[col_idx] = display_value
        resolved_rows.append(resolved)
    return resolved_rows, projection_stats


def _resolved_quantity_source_target_pairs(
    payload: dict[str, Any],
    fields: list[str],
    template: dict[str, Any],
) -> list[tuple[int, int]]:
    if fields != _get_row_fields(template):
        raise _CanonicalOcrProjectionError("sheet_canonical_mismatch")
    # Projection has already resolved physical bindings or semantic field names.
    _extract_sheet_rows_from_payload_uncanonicalized(payload, template)
    return [(idx, idx) for idx, field in enumerate(fields) if field.startswith("qty.")]


def _extract_first_pass_rows_from_payload(
    payload: dict[str, Any],
    template: dict[str, Any],
) -> list[list[str]]:
    return _extract_sheet_rows_from_payload(payload, template)


def _resolve_payload_sheet_template(
    payload: dict[str, Any],
    template: dict[str, Any] | None,
    *,
    allow_payload_template_override: bool = True,
) -> dict[str, Any]:
    resolved = template if isinstance(template, dict) else {}
    if not allow_payload_template_override:
        return resolved
    if not isinstance(payload, dict):
        return resolved
    template_id = payload.get("template_id")
    if not isinstance(template_id, str):
        classification = payload.get("classification")
        if isinstance(classification, dict):
            template_id = classification.get("matched_template_id")
    template_id = str(template_id or "").strip()
    if not template_id:
        return resolved
    if resolved.get("template_id") == template_id:
        return resolved
    return resolved


def _canonical_quantity_cell_issues(
    rows: list[list[str]],
    fields: list[str],
) -> list[dict[str, Any]]:
    issues: list[dict[str, Any]] = []
    for row_index, row in enumerate(rows):
        for column_index, field in enumerate(fields):
            if field != "qty" and not field.startswith("qty."):
                continue
            raw = _field_value_to_str(row[column_index]) if column_index < len(row) else ""
            if not raw.strip() or _parse_strict_numeric_cell(raw) is not None:
                continue
            issues.append({
                "row_index": row_index,
                "column_index": column_index,
                "field": field,
                "issue_code": "review_required",
                "severity": "warning",
                "source": "ocr_payload",
                "raw": raw,
                "value": raw,
            })
    return issues


def _collect_raw_payload_cell_issues(
    payload: dict[str, Any] | None,
    template: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    if not isinstance(payload, dict):
        return []
    candidates: list[object] = []
    for key in ("cell_issues", "yomitoku_cell_issues", "roi_cell_issues"):
        value = payload.get(key)
        if isinstance(value, list):
            candidates.extend(value)
    roi_extraction = payload.get("roi_extraction")
    if isinstance(roi_extraction, dict):
        roi_issues = roi_extraction.get("cell_issues")
        if isinstance(roi_issues, list):
            candidates.extend(roi_issues)
    edited = payload.get("_edited_ocr")
    latest = edited.get("latest") if isinstance(edited, dict) else None
    llm_review = latest.get("llm_review") if isinstance(latest, dict) else None
    if isinstance(llm_review, dict):
        for key in ("issues", "rejected_overwrites"):
            value = llm_review.get(key)
            if isinstance(value, list):
                candidates.extend(value)
    if isinstance(payload.get("_reparse_recognizer_result"), dict):
        _extract_sheet_rows_from_payload_uncanonicalized(payload, template or {})
    else:
        candidates.extend(
            structured_cell_issues_from_payload(
                payload,
                template or {},
                allow_payload_template_override=False,
            )
        )
    if template:
        candidates.extend(_canonical_quantity_cell_issues(
            _extract_sheet_rows_from_payload_uncanonicalized(payload, template),
            _get_row_fields(template),
        ))

    collected: list[dict[str, Any]] = []
    seen: set[str] = set()
    for issue in candidates:
        if not isinstance(issue, dict):
            continue
        try:
            dedupe_key = json.dumps(issue, ensure_ascii=False, sort_keys=True)
        except TypeError:
            dedupe_key = str(issue)
        if dedupe_key in seen:
            continue
        seen.add(dedupe_key)
        collected.append(dict(issue))
    return collected


def _sheet_identity_from_values(
    row: list[str],
    *,
    date_idx: int | None,
    daypart_idx: int | None,
    menu_idx: int | None,
) -> tuple[str, str, str]:
    date_value = row[date_idx] if date_idx is not None and date_idx < len(row) else ""
    daypart_value = row[daypart_idx] if daypart_idx is not None and daypart_idx < len(row) else ""
    menu_value = row[menu_idx] if menu_idx is not None and menu_idx < len(row) else ""
    return _sheet_row_identity(date_value, daypart_value, menu_value)


def _extract_payload_cell_issues(
    payload: dict[str, Any] | None,
    template: dict[str, Any] | None,
) -> list[dict[str, Any]]:
    if not isinstance(payload, dict):
        return []
    template = _resolve_payload_sheet_template(
        payload,
        template,
        allow_payload_template_override=False,
    )
    if not isinstance(template, dict) or not template:
        return []

    raw_issues = _collect_raw_payload_cell_issues(payload, template)
    if not raw_issues:
        return []

    fields, field_index = _build_sheet_fields_and_indexes(template)
    if not fields:
        return []
    payload_rows = _extract_first_pass_rows_from_payload(payload, template)
    date_idx = field_index.get("date_mmdd")
    if date_idx is None:
        date_idx = field_index.get("date")
    daypart_idx = field_index.get("daypart")
    menu_idx = field_index.get("menu")
    if menu_idx is None:
        menu_idx = field_index.get("menu_name")

    issues: list[dict[str, Any]] = []
    for issue in raw_issues:
        if not isinstance(issue, dict):
            continue
        field = str(issue.get("field") or "").strip()
        column_index = issue.get("column_index")
        try:
            resolved_column_index = int(column_index) if column_index is not None else None
        except Exception:
            resolved_column_index = None
        if not field:
            col_key = str(issue.get("col") or "").strip()
            if col_key:
                field = f"qty.{col_key}"
        if field:
            resolved_column_index = field_index.get(field, resolved_column_index)
        if resolved_column_index is None:
            try:
                fallback_column_index = int(column_index) if column_index is not None else -1
            except Exception:
                fallback_column_index = -1
            if 0 <= fallback_column_index < len(fields):
                resolved_column_index = fallback_column_index
        if resolved_column_index is None:
            continue
        if not field and 0 <= resolved_column_index < len(fields):
            field = fields[resolved_column_index]
        try:
            source_row_index = int(
                issue.get("source_row_index")
                if issue.get("source_row_index") is not None
                else issue.get("row_index")
                if issue.get("row_index") is not None
                else -1
            )
        except Exception:
            source_row_index = -1
        source_identity = ("", "", "")
        if 0 <= source_row_index < len(payload_rows):
            source_identity = _sheet_identity_from_values(
                payload_rows[source_row_index],
                date_idx=date_idx,
                daypart_idx=daypart_idx,
                menu_idx=menu_idx,
            )
        normalized = {
            "source_row_index": source_row_index,
            "column_index": resolved_column_index,
            "field": field,
            "issue_code": str(issue.get("issue_code") or issue.get("reason") or "review_required").strip(),
            "severity": str(issue.get("severity") or "warning").strip() or "warning",
            "source": str(issue.get("source") or "ocr_payload").strip() or "ocr_payload",
            "route": str(issue.get("route") or "").strip(),
            "row_key": str(issue.get("row_key") or "").strip(),
            "col": str(issue.get("col") or "").strip(),
            "date_key": source_identity[0],
            "daypart_key": source_identity[1],
            "menu_key": source_identity[2],
        }
        for key in (
            "confidence",
            "votes",
            "value",
            "max_allowed",
            "raw",
            "reason",
            "bbox",
            "text",
            "page_index",
            "table_id",
            "row_span",
            "col_span",
        ):
            if key in issue:
                normalized[key] = issue.get(key)
        raw_texts = issue.get("raw_texts")
        if isinstance(raw_texts, list):
            normalized["raw_texts"] = [str(text) for text in raw_texts if str(text).strip()][:5]
        issues.append(normalized)
    return issues


def _extract_payload_unstructured_quantity_candidates(payload: dict[str, Any] | None) -> list[str]:
    if not isinstance(payload, dict):
        return []
    collected: list[str] = []
    seen: set[str] = set()

    def _push(items: list[str]) -> None:
        for item in items:
            token = str(item or "").strip()
            if not token or token in seen:
                continue
            seen.add(token)
            collected.append(token)

    raw_candidates = payload.get("_table_raw_unstructured_qty")
    if isinstance(raw_candidates, list):
        _push([str(item) for item in raw_candidates if str(item).strip()])

    non_table_lines = payload.get("_table_raw_non_table_lines")
    if isinstance(non_table_lines, list):
        _push(_extract_standalone_quantity_candidates([str(item) for item in non_table_lines]))

    scan_texts: list[str] = []
    for key in ("raw_text", "text", "markdown_text"):
        value = payload.get(key)
        if isinstance(value, str) and value.strip():
            scan_texts.append(value)
    pages = payload.get("pages")
    if isinstance(pages, list):
        for page in pages:
            if not isinstance(page, dict):
                continue
            text = page.get("markdown_text")
            if isinstance(text, str) and text.strip():
                scan_texts.append(text)
    if scan_texts:
        lines: list[str] = []
        for text in scan_texts:
            lines.extend(text.splitlines())
        _push(_extract_standalone_quantity_candidates(lines))
    return collected


def _build_sheet_lines_from_ocr_payload(
    *,
    payload: dict[str, Any],
    template: dict[str, Any],
    received_at: datetime,
    week_id: str | None,
    facility_id: str | None,
    quantity_rules: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    explicit_week = require_explicit_ingest_week(week_id)
    sheet_rows = _extract_first_pass_rows_from_payload(payload, template)
    if not sheet_rows:
        sheet_rows = _extract_sheet_rows_from_payload(payload, template)
    if not sheet_rows:
        return []
    policy = config_service.load_ingest_policy()
    effective_quantity_rules = (
        dict(quantity_rules)
        if isinstance(quantity_rules, dict)
        else dict(policy.get("quantity_rules", {}))
    )
    effective_quantity_rules["rows_are_body_only"] = True
    date_candidates = _collect_sheet_dates_from_payload(payload, received_at, template, explicit_week=explicit_week)
    default_date = min(date_candidates) if date_candidates else None
    lines = parse_order_lines(
        sheet_rows,
        template,
        received_at,
        effective_quantity_rules,
        default_date=default_date,
        tokens=[],
        grid=None,
        pdf_bytes=None,
        date_policy=policy,
        explicit_week=explicit_week,
    )
    if not lines:
        return []
    if week_id:
        # Current-sheet quantities may only use OCR/Gemini/user values when the
        # originating OCR row already carries a usable menu identity. Do not
        # rewrite menu/date/daypart by source-row position or weekly-menu slot
        # order here; that reintroduces non-OCR synthetic quantities.
        min_ratio = float(policy.get("menu_match_min_ratio", 0.72))
        lines = _apply_menu_matching(lines, week_id, facility_id, min_ratio)
    return lines


def _resolve_sheet_week_id(
    *,
    current_week_id: str | None,
    received_at: datetime,
    order_lines: list[dict[str, Any]],
    ocr_payload: dict[str, Any] | None,
    facility_id: str | None,
    week_hints: list[str] | None = None,
) -> str | None:
    if _workflow_ocr_job_id.get() or current_nonworkflow_execution() is not None:
        boundary = current_nonworkflow_execution()
        captured_order_id = _workflow_ocr_order_id.get() or (boundary or {}).get("order_id")
        captured = _captured_reparse_read_input(captured_order_id) if captured_order_id else None
        if captured is None:
            return None
        return _resolve_reparse_own_week(
            captured_week=captured["order"].get("week_code"),
            received_at=received_at, lines=order_lines, own_payload=ocr_payload,
        )
    return _resolve_reparse_own_week(
        captured_week=current_week_id, received_at=received_at,
        lines=order_lines, own_payload=ocr_payload,
    )


def _apply_order_line_quantities_to_sheet_rows(
    *,
    rows: list[dict[str, Any]],
    fields: list[str],
    quantity_index: dict[tuple[str, str | None], int],
    order_lines: list[Any],
) -> None:
    def _line_value(line: Any, key: str):
        if isinstance(line, dict):
            return line.get(key)
        return getattr(line, key, None)

    if not rows or not fields:
        return
    has_daypart_field = "daypart" in fields
    note_field = "remarks" if "remarks" in fields else ("note" if "note" in fields else None)
    note_idx = fields.index(note_field) if note_field else None
    lookup_exact: dict[tuple[str, str, str], dict[str, Any]] = {}
    lookup_date_menu: dict[tuple[str, str], dict[str, Any]] = {}
    for row in rows:
        identity = row.get("identity")
        if not isinstance(identity, tuple) or len(identity) != 3:
            continue
        lookup_exact[identity] = row
        lookup_date_menu[(identity[0], identity[2])] = row

    for line in order_lines:
        line_qty_corrected = _line_value(line, "quantity_corrected")
        line_qty_original = _line_value(line, "quantity_original")
        line_diet_type = _line_value(line, "diet_type")
        line_area_id = _line_value(line, "area_id")
        line_date = _line_value(line, "date")
        line_daypart = _line_value(line, "daypart")
        line_menu_name = _line_value(line, "menu_name")
        line_change_note = _line_value(line, "change_note")
        qty = line_qty_corrected if line_qty_corrected is not None else line_qty_original
        if qty is None:
            continue
        try:
            qty_float = float(qty)
        except Exception:
            continue
        diet_key, area_key = authored_quantity_identity(line_diet_type, line_area_id)
        col_idx = _resolve_quantity_column_index(
            quantity_index=quantity_index,
            diet_key=diet_key,
            area_key=area_key,
        )
        if col_idx is None:
            continue
        identity = _sheet_row_identity(line_date, line_daypart, line_menu_name)
        target = lookup_exact.get(identity)
        if not target and not has_daypart_field:
            target = lookup_date_menu.get((identity[0], identity[2]))
        if not target:
            continue
        values = target.get("values")
        if not isinstance(values, list):
            continue
        while len(values) <= col_idx:
            values.append("")
        values[col_idx] = _numeric_string_add(str(values[col_idx] or ""), qty_float)
        if note_idx is not None and line_change_note:
            while len(values) <= note_idx:
                values.append("")
            current_note = str(values[note_idx] or "")
            if line_change_note not in current_note:
                values[note_idx] = (
                    f"{current_note} / {line_change_note}".strip(" /")
                    if current_note
                    else str(line_change_note)
                )


def _count_non_empty_quantity_cells_for_row_indexes(
    *,
    rows: list[dict[str, Any]],
    quantity_index: dict[tuple[str, str | None], int],
    row_indexes: set[int],
) -> int:
    if not rows or not quantity_index or not row_indexes:
        return 0
    quantity_columns = sorted(set(quantity_index.values()))
    count = 0
    for row_idx in sorted(row_indexes):
        if row_idx < 0 or row_idx >= len(rows):
            continue
        values = rows[row_idx].get("values")
        if not isinstance(values, list):
            continue
        for col_idx in quantity_columns:
            if col_idx < len(values) and str(values[col_idx] or "").strip():
                count += 1
    return count


def _count_source_row_alignment_penalty_cells(
    *,
    base_rows: list[dict[str, Any]],
    rows_by_source_index: list[dict[str, Any]],
    fields: list[str],
    quantity_index: dict[tuple[str, str | None], int],
    order_lines: list[Any],
) -> int:
    if not base_rows or not rows_by_source_index or not fields or not quantity_index or not order_lines:
        return 0

    def _line_value(line: Any, key: str):
        if isinstance(line, dict):
            return line.get(key)
        return getattr(line, key, None)

    has_daypart_field = "daypart" in fields
    mismatched_row_indexes: set[int] = set()
    invalid_source_row_penalty = 0
    for line in order_lines:
        qty_corrected = _line_value(line, "quantity_corrected")
        qty_original = _line_value(line, "quantity_original")
        qty = qty_corrected if qty_corrected is not None else qty_original
        if qty is None:
            continue
        try:
            float(qty)
        except Exception:
            continue
        diet_key, area_key = authored_quantity_identity(
            _line_value(line, "diet_type"), _line_value(line, "area_id"),
        )
        if not diet_key:
            continue
        col_idx = _resolve_quantity_column_index(
            quantity_index=quantity_index,
            diet_key=diet_key,
            area_key=area_key,
        )
        if col_idx is None:
            continue
        source_idx_raw = _line_value(line, "source_row_index")
        try:
            source_row_index = int(source_idx_raw) if source_idx_raw is not None else None
        except Exception:
            source_row_index = None
        if source_row_index is None:
            continue
        if source_row_index < 0 or source_row_index >= len(base_rows):
            invalid_source_row_penalty += 1
            continue
        target_identity = base_rows[source_row_index].get("identity")
        if not isinstance(target_identity, tuple) or len(target_identity) != 3:
            continue
        line_identity = _sheet_row_identity(
            _line_value(line, "date"),
            _line_value(line, "daypart"),
            _line_value(line, "menu_name"),
        )
        if not line_identity[0] or not line_identity[2]:
            continue
        if has_daypart_field and not line_identity[1]:
            continue
        same_identity = target_identity == line_identity
        if not same_identity and not has_daypart_field:
            same_identity = target_identity[0] == line_identity[0] and target_identity[2] == line_identity[2]
        if same_identity:
            continue
        mismatched_row_indexes.add(source_row_index)
    return invalid_source_row_penalty + _count_non_empty_quantity_cells_for_row_indexes(
        rows=rows_by_source_index,
        quantity_index=quantity_index,
        row_indexes=mismatched_row_indexes,
    )


def _parse_sheet_fill_decision(value: object) -> bool | None:
    if isinstance(value, bool):
        return bool(value)
    text = str(value or "").strip().lower()
    if not text:
        return None
    if text in {"1", "true", "yes", "allow", "allowed", "approve", "approved", "ok"}:
        return True
    if text in {"0", "false", "no", "deny", "denied", "reject", "rejected"}:
        return False
    return None


def _build_sheet_trace_rows(
    *,
    rows: list[dict[str, Any]],
    fields: list[str],
    quantity_index: dict[tuple[str, str | None], int],
    source: str,
    mapped_mode: str,
    quantity_value_source: str | None = None,
) -> list[list[str]]:
    quantity_columns = set(quantity_index.values())
    source_token = "none"
    if _source_uses_weekly_menu_shell(source):
        source_token = "weekly_menu"
    elif source.startswith("ocr_table"):
        source_token = "ocr_table"

    trace_rows: list[list[str]] = []
    for row in rows:
        values = row.get("values")
        if not isinstance(values, list):
            values = []
        current: list[str] = []
        for col_idx, field in enumerate(fields):
            value = str(values[col_idx] or "").strip() if col_idx < len(values) else ""
            if col_idx in quantity_columns:
                if not value:
                    current.append("none")
                elif mapped_mode == "payload_row":
                    current.append("ocr_payload")
                elif mapped_mode in {"identity", "source_row"} and quantity_value_source in {
                    "order_lines",
                    "ocr_payload",
                }:
                    current.append(str(quantity_value_source))
                else:
                    current.append("unknown")
                continue

            if not value:
                current.append("none")
                continue
            if str(field).startswith("date") or field in {"daypart", "menu", "menu_name"}:
                current.append(source_token)
                continue
            if field in {"remarks", "note"}:
                if mapped_mode == "payload_row":
                    current.append("ocr_payload")
                elif mapped_mode in {"identity", "source_row"} and quantity_value_source in {
                    "order_lines",
                    "ocr_payload",
                }:
                    current.append(str(quantity_value_source))
                else:
                    current.append("unknown")
                continue
            current.append(source_token)
        trace_rows.append(current)
    return trace_rows


def _build_sheet_quantity_cell_metadata_rows(
    *,
    rows: list[dict[str, Any]],
    fields: list[str],
    quantity_index: dict[tuple[str, str | None], int],
    mapped_mode: str,
    quantity_value_source: str | None = None,
    shell_projection_stats: dict[str, Any] | None = None,
) -> tuple[list[list[str]], list[list[str]]]:
    quantity_columns = set(quantity_index.values())
    exact_target_row_indexes = {
        int(item)
        for item in ((shell_projection_stats or {}).get("exact_target_row_indexes") or [])
        if isinstance(item, int) or (isinstance(item, str) and item.isdigit())
    }
    ordered_target_row_indexes = {
        int(item)
        for item in ((shell_projection_stats or {}).get("ordered_target_row_indexes") or [])
        if isinstance(item, int) or (isinstance(item, str) and item.isdigit())
    }

    confidence_rows: list[list[str]] = []
    provenance_rows: list[list[str]] = []
    for row_idx, row in enumerate(rows):
        values = row.get("values")
        if not isinstance(values, list):
            values = []
        confidence_row: list[str] = []
        provenance_row: list[str] = []
        for col_idx, _field in enumerate(fields):
            value = str(values[col_idx] or "").strip() if col_idx < len(values) else ""
            if col_idx not in quantity_columns or not value:
                confidence_row.append("")
                provenance_row.append("")
                continue
            if mapped_mode == "raw_ocr_block":
                if row_idx in exact_target_row_indexes:
                    confidence_row.append("high")
                    provenance_row.append("ocr_payload_exact")
                elif row_idx in ordered_target_row_indexes:
                    confidence_row.append("medium")
                    provenance_row.append("ocr_payload_ordered")
                else:
                    confidence_row.append("low")
                    provenance_row.append("ocr_payload_unresolved")
                continue
            if mapped_mode in {"identity", "source_row"} and quantity_value_source == "ocr_payload":
                confidence_row.append("high")
                provenance_row.append(
                    "ocr_payload_identity" if mapped_mode == "identity" else "ocr_payload_source_row"
                )
                continue
            confidence_row.append("")
            provenance_row.append("")
        confidence_rows.append(confidence_row)
        provenance_rows.append(provenance_row)
    return confidence_rows, provenance_rows


def _build_payload_numeric_row_items(
    *,
    payload_rows: list[list[str]],
    fields: list[str],
    quantity_columns: list[int],
) -> list[dict[str, Any]]:
    if not payload_rows or not fields or not quantity_columns:
        return []
    date_idx, daypart_idx, menu_idx = _resolve_sheet_field_indexes(fields)
    current_date_key = ""
    group_position_by_date: dict[str, int] = {}
    items: list[dict[str, Any]] = []
    for payload_row_index, payload_row in enumerate(payload_rows):
        if not isinstance(payload_row, list):
            continue
        candidate_date_key = _normalize_sheet_date_key(_safe_row_get(payload_row, date_idx))
        if candidate_date_key:
            current_date_key = candidate_date_key
        raw_daypart = _field_value_to_str(_safe_row_get(payload_row, daypart_idx))
        numeric_cells: list[dict[str, Any]] = []
        for source_col_index in quantity_columns:
            if source_col_index < 0 or source_col_index >= len(payload_row):
                continue
            value = _field_value_to_str(payload_row[source_col_index])
            if _parse_sheet_quantity_cell(value) is None:
                continue
            numeric_cells.append(
                {
                    "source_col_index": int(source_col_index),
                    "value": value,
                }
            )
        if not numeric_cells:
            continue
        date_key = current_date_key
        group_position = int(group_position_by_date.get(date_key, 0))
        group_position_by_date[date_key] = group_position + 1
        items.append(
            {
                "payload_row_index": int(payload_row_index),
                "date_key": date_key,
                "daypart_key": _normalize_daypart_key(raw_daypart),
                "menu_key": _field_value_to_str(_safe_row_get(payload_row, menu_idx)),
                "menu_norm": _normalize_menu_text(_safe_row_get(payload_row, menu_idx)),
                "group_position": group_position,
                "numeric_cells": numeric_cells,
            }
        )
    return items


def _build_weekly_menu_numeric_cell_items(
    *,
    rows: list[dict[str, Any]],
    fields: list[str],
    payload_rows: list[list[str]],
    template: dict[str, Any],
    shell_projection_stats: dict[str, Any] | None = None,
    cell_provenance_rows: list[list[str]] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    summary = _empty_ocr_numeric_cell_summary()
    if not rows or not fields or not payload_rows:
        return [], summary
    quantity_columns = _template_quantity_column_indexes(template)
    if not quantity_columns:
        return [], summary

    payload_items = _build_payload_numeric_row_items(
        payload_rows=payload_rows,
        fields=fields,
        quantity_columns=quantity_columns,
    )
    if not payload_items:
        return [], summary

    summary["raw_ocr_numeric_count"] = sum(
        len(item.get("numeric_cells") or [])
        for item in payload_items
    )
    accepted_mappings_by_payload_row: dict[int, dict[str, Any]] = {}
    for mapping in (shell_projection_stats or {}).get("accepted_payload_mappings") or []:
        if not isinstance(mapping, dict):
            continue
        payload_row_index = mapping.get("payload_row_index")
        target_row_index = mapping.get("target_row_index")
        mapping_type = str(mapping.get("mapping_type") or "").strip()
        if not isinstance(payload_row_index, int) or not isinstance(target_row_index, int):
            continue
        if payload_row_index < 0 or target_row_index < 0:
            continue
        accepted_mappings_by_payload_row[int(payload_row_index)] = {
            "target_row_index": int(target_row_index),
            "mapping_type": mapping_type or "exact",
        }

    lookup_exact: dict[tuple[str, str, str], int] = {}
    lookup_date_menu: dict[tuple[str, str], list[int]] = {}
    date_idx, daypart_idx, menu_idx = _resolve_sheet_field_indexes(fields)
    shell_groups = _build_weekly_menu_shell_date_groups(rows=rows, fields=fields)
    shell_group_by_date = {
        str(group.get("date_key") or ""): group
        for group in shell_groups
        if str(group.get("date_key") or "").strip()
    }
    for row_index, row in enumerate(rows):
        values = row.get("values")
        if not isinstance(values, list):
            continue
        identity = (
            _normalize_sheet_date_key(_safe_row_get(values, date_idx)),
            _normalize_daypart_key(_safe_row_get(values, daypart_idx)),
            _normalize_menu_text(_safe_row_get(values, menu_idx)),
        )
        if not any(identity):
            continue
        lookup_exact[identity] = int(row_index)
        if identity[0] and identity[2]:
            lookup_date_menu.setdefault((identity[0], identity[2]), []).append(int(row_index))

    classified_source_cells: set[tuple[int, int]] = set()
    reserved_overlay_targets: set[tuple[int, int]] = set()
    classified_target_cells: set[tuple[int, int]] = set()
    items: list[dict[str, Any]] = []

    def _append_item(
        *,
        payload_item: dict[str, Any],
        numeric_cell: dict[str, Any],
        classification: str,
        confidence_tier: str,
        placement_basis: str,
        target_row_index: int | None = None,
        reason: str | None = None,
    ) -> None:
        payload_row_index = int(payload_item.get("payload_row_index") or 0)
        source_col_index = int(numeric_cell.get("source_col_index") or 0)
        source_key = (payload_row_index, source_col_index)
        if source_key in classified_source_cells:
            return
        target_col_index = source_col_index
        resolved_classification = classification
        resolved_target_row_index = target_row_index
        resolved_reason = str(reason or "").strip() or None
        if resolved_classification in {"deterministic_candidate", "weak_candidate"}:
            if resolved_target_row_index is None:
                resolved_classification = "unresolved"
                resolved_reason = resolved_reason or "target_row_missing"
            elif not (0 <= resolved_target_row_index < len(rows)):
                resolved_classification = "unresolved"
                resolved_target_row_index = None
                resolved_reason = resolved_reason or "target_row_out_of_range"
            else:
                values = rows[resolved_target_row_index].get("values")
                current_value = _field_value_to_str(_safe_row_get(values, target_col_index))
                if current_value:
                    resolved_classification = "unresolved"
                    resolved_target_row_index = None
                    resolved_reason = resolved_reason or "target_cell_occupied"
                elif (resolved_target_row_index, target_col_index) in reserved_overlay_targets:
                    resolved_classification = "unresolved"
                    resolved_target_row_index = None
                    resolved_reason = resolved_reason or "overlay_target_conflict"
                else:
                    reserved_overlay_targets.add((resolved_target_row_index, target_col_index))
        item = _build_ocr_numeric_cell_item(
            classification=resolved_classification,
            value=str(numeric_cell.get("value") or ""),
            confidence_tier=confidence_tier,
            placement_basis=placement_basis,
            read_basis="direct_payload_numeric_cell",
            source_row_index=payload_row_index,
            source_col_index=source_col_index,
            target_row_index=resolved_target_row_index,
            target_col_index=target_col_index if resolved_target_row_index is not None else None,
            date_key=str(payload_item.get("date_key") or ""),
            daypart_key=str(payload_item.get("daypart_key") or ""),
            menu_key=str(payload_item.get("menu_norm") or payload_item.get("menu_key") or ""),
            reason=resolved_reason,
        )
        items.append(item)
        classified_source_cells.add(source_key)
        if resolved_target_row_index is not None and target_col_index is not None:
            classified_target_cells.add((resolved_target_row_index, target_col_index))
        summary_key = (
            "accepted_count"
            if resolved_classification == "accepted"
            else "deterministic_candidate_count"
            if resolved_classification == "deterministic_candidate"
            else "weak_candidate_count"
            if resolved_classification == "weak_candidate"
            else "unresolved_count"
        )
        summary[summary_key] += 1

    for payload_item in payload_items:
        payload_row_index = int(payload_item.get("payload_row_index") or 0)
        accepted_mapping = accepted_mappings_by_payload_row.get(payload_row_index)
        if accepted_mapping:
            mapping_type = str(accepted_mapping.get("mapping_type") or "exact").strip()
            confidence_tier = "high" if mapping_type == "exact" else "medium"
            placement_basis = "weekly_menu_exact" if mapping_type == "exact" else "weekly_menu_ordered"
            for numeric_cell in payload_item.get("numeric_cells") or []:
                _append_item(
                    payload_item=payload_item,
                    numeric_cell=numeric_cell,
                    classification="accepted",
                    confidence_tier=confidence_tier,
                    placement_basis=placement_basis,
                    target_row_index=int(accepted_mapping.get("target_row_index") or 0),
                )
            continue

        date_key = str(payload_item.get("date_key") or "")
        daypart_key = str(payload_item.get("daypart_key") or "")
        menu_norm = str(payload_item.get("menu_norm") or "")
        exact_target_row_index: int | None = None
        date_menu_target_row_index: int | None = None
        weak_target_row_index_by_col: dict[int, int] = {}
        if date_key and menu_norm:
            exact_target_row_index = lookup_exact.get((date_key, daypart_key, menu_norm))
            date_menu_candidates = lookup_date_menu.get((date_key, menu_norm)) or []
            if len(date_menu_candidates) == 1:
                date_menu_target_row_index = int(date_menu_candidates[0])
        shell_group = shell_group_by_date.get(date_key)
        shell_group_row_indexes = [
            int(item)
            for item in (shell_group or {}).get("row_indexes") or []
            if isinstance(item, int) and 0 <= item < len(rows)
        ]
        for numeric_cell in payload_item.get("numeric_cells") or []:
            source_col_index = int(numeric_cell.get("source_col_index") or 0)
            numeric_value = _field_value_to_str(numeric_cell.get("value"))
            current_exact_value = (
                _field_value_to_str(_safe_row_get(rows[exact_target_row_index].get("values"), source_col_index))
                if exact_target_row_index is not None and 0 <= exact_target_row_index < len(rows)
                else ""
            )
            current_date_menu_value = (
                _field_value_to_str(_safe_row_get(rows[date_menu_target_row_index].get("values"), source_col_index))
                if date_menu_target_row_index is not None and 0 <= date_menu_target_row_index < len(rows)
                else ""
            )
            if exact_target_row_index is not None and current_exact_value == numeric_value and numeric_value:
                _append_item(
                    payload_item=payload_item,
                    numeric_cell=numeric_cell,
                    classification="accepted",
                    confidence_tier="high",
                    placement_basis="identity_current_match",
                    target_row_index=exact_target_row_index,
                )
                continue
            if (
                exact_target_row_index is None
                and date_menu_target_row_index is not None
                and current_date_menu_value == numeric_value
                and numeric_value
            ):
                _append_item(
                    payload_item=payload_item,
                    numeric_cell=numeric_cell,
                    classification="accepted",
                    confidence_tier="medium",
                    placement_basis="date_menu_current_match",
                    target_row_index=date_menu_target_row_index,
                )
                continue
            if exact_target_row_index is not None:
                _append_item(
                    payload_item=payload_item,
                    numeric_cell=numeric_cell,
                    classification="deterministic_candidate",
                    confidence_tier="medium",
                    placement_basis="identity_unique",
                    target_row_index=exact_target_row_index,
                )
                continue
            if date_menu_target_row_index is not None:
                _append_item(
                    payload_item=payload_item,
                    numeric_cell=numeric_cell,
                    classification="deterministic_candidate",
                    confidence_tier="medium",
                    placement_basis="date_menu_unique",
                    target_row_index=date_menu_target_row_index,
                )
                continue
            if source_col_index not in weak_target_row_index_by_col and shell_group_row_indexes:
                blank_row_indexes = [
                    row_index
                    for row_index in shell_group_row_indexes
                    if not _field_value_to_str(
                        _safe_row_get(rows[row_index].get("values"), source_col_index),
                    )
                ]
                if len(blank_row_indexes) == 1:
                    weak_target_row_index_by_col[source_col_index] = int(blank_row_indexes[0])
            weak_target_row_index = weak_target_row_index_by_col.get(source_col_index)
            if weak_target_row_index is not None:
                _append_item(
                    payload_item=payload_item,
                    numeric_cell=numeric_cell,
                    classification="weak_candidate",
                    confidence_tier="low",
                    placement_basis="date_group_blank_unique",
                    target_row_index=weak_target_row_index,
                )
                continue
            _append_item(
                payload_item=payload_item,
                numeric_cell=numeric_cell,
                classification="unresolved",
                confidence_tier="low",
                placement_basis="unresolved",
                reason="target_not_proven",
            )

    provenance_acceptance_map = {
        "ocr_payload_exact": ("high", "weekly_menu_exact"),
        "ocr_payload_ordered": ("medium", "weekly_menu_ordered"),
        "ocr_payload_identity": ("high", "identity_current_match"),
        "ocr_payload_source_row": ("medium", "source_row_current_match"),
    }
    if cell_provenance_rows:
        for row_index, row in enumerate(rows):
            values = row.get("values")
            if not isinstance(values, list):
                continue
            provenance_row = (
                cell_provenance_rows[row_index]
                if row_index < len(cell_provenance_rows) and isinstance(cell_provenance_rows[row_index], list)
                else []
            )
            date_key = _normalize_sheet_date_key(_safe_row_get(values, date_idx))
            daypart_key = _normalize_daypart_key(_safe_row_get(values, daypart_idx))
            menu_key = _normalize_menu_text(_safe_row_get(values, menu_idx))
            for target_col_index in quantity_columns:
                target_key = (row_index, target_col_index)
                if target_key in classified_target_cells:
                    continue
                value = _field_value_to_str(_safe_row_get(values, target_col_index))
                if not value:
                    continue
                provenance = _field_value_to_str(_safe_row_get(provenance_row, target_col_index))
                confidence_and_basis = provenance_acceptance_map.get(provenance)
                if confidence_and_basis is None:
                    continue
                confidence_tier, placement_basis = confidence_and_basis
                items.append(
                    _build_ocr_numeric_cell_item(
                        classification="accepted",
                        value=value,
                        confidence_tier=confidence_tier,
                        placement_basis=placement_basis,
                        read_basis="current_sheet_ocr_provenance",
                        source_row_index=row_index,
                        source_col_index=target_col_index,
                        target_row_index=row_index,
                        target_col_index=target_col_index,
                        date_key=date_key,
                        daypart_key=daypart_key,
                        menu_key=menu_key,
                    )
                )
                classified_target_cells.add(target_key)
                summary["accepted_count"] += 1
                summary["raw_ocr_numeric_count"] += 1
    return items, summary


def _collect_sheet_row_dates_from_identity(rows: list[dict[str, Any]]) -> set[date]:
    dates: set[date] = set()
    for row in rows:
        identity = row.get("identity")
        if not isinstance(identity, tuple) or len(identity) != 3:
            continue
        date_key = str(identity[0] or "").strip()
        if not date_key:
            continue
        try:
            dates.add(date.fromisoformat(date_key))
        except Exception:
            continue
    return dates


def _collect_missing_weekly_menu_dates(
    *,
    entries: list[dict[str, Any]],
    rows: list[dict[str, Any]],
    line_dates: set[date],
) -> list[date]:
    if len(line_dates) < 2 or not entries or not rows:
        return []
    entry_dates = sorted(
        {
            item.get("menu_date")
            for item in entries
            if isinstance(item, dict) and isinstance(item.get("menu_date"), date)
        }
    )
    if not entry_dates:
        return []
    entry_date_set = set(entry_dates)
    matched_line_dates = sorted({item for item in line_dates if item in entry_date_set})
    if len(matched_line_dates) < 2:
        return []
    min_date = matched_line_dates[0]
    max_date = matched_line_dates[-1]
    span_days = (max_date - min_date).days
    if span_days <= 1 or span_days > 10:
        return []
    expected_dates = {item for item in entry_dates if min_date <= item <= max_date}
    if not expected_dates:
        return []
    sheet_dates = _collect_sheet_row_dates_from_identity(rows)
    missing = sorted(expected_dates - sheet_dates)
    return missing


def _resolve_quantity_column_index(
    *,
    quantity_index: dict[tuple[str, str | None], int],
    diet_key: str | None,
    area_key: str | None,
) -> int | None:
    identity = authored_quantity_identity(diet_key, area_key)
    if identity not in quantity_index:
        raise ValueError("quantity_template_identity_unknown")
    return quantity_index[identity]


def _clone_sheet_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    cloned: list[dict[str, Any]] = []
    for row in rows:
        copied = dict(row)
        values = row.get("values")
        copied["values"] = list(values) if isinstance(values, list) else []
        cloned.append(copied)
    return cloned


def _parse_sheet_quantity_cell(value: object) -> float | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    normalized = (
        text.replace("<br>", " ")
        .replace("<br/>", " ")
        .replace("<br />", " ")
        .translate(_SHEET_TRANSLATION)
    )
    compact = re.sub(r"[\s　]+", "", normalized)
    compact = compact.replace(",", "").replace("，", "")
    compact = compact.replace("．", ".").replace("。", ".")
    # Accept only pure numeric cells (with optional surrounding brackets).
    # Avoid parsing tokens from free text such as "副23" or "No.23".
    compact = compact.strip("()[]（）")
    if re.fullmatch(r"-?\d+\.", compact):
        compact = compact[:-1]
    if not re.fullmatch(r"-?\d+(?:\.\d+)?", compact):
        # Limited OCR single-glyph rescue for quantity columns only.
        # Keep this intentionally narrow to avoid false positives.
        single_char_map = {
            "o": "0",
            "O": "0",
            "〇": "0",
            "○": "0",
            "l": "1",
            "I": "1",
            "|": "1",
            "s": "5",
            "S": "5",
            "B": "8",
            "g": "9",
            "q": "9",
            "Q": "9",
        }
        if len(compact) == 1 and compact in single_char_map:
            compact = single_char_map[compact]
    if not re.fullmatch(r"-?\d+(?:\.\d+)?", compact):
        return None
    token = compact
    try:
        parsed = float(token)
    except Exception:
        return None
    # Meal counts are integers. OCR often emits split digits as "2.1"/"1.5";
    # when the token is a single-digit decimal pair, restore it as two digits.
    if not float(parsed).is_integer():
        if re.fullmatch(r"\d\.\d", token):
            parsed = float(token.replace(".", ""))
        else:
            return None
    return _coerce_sheet_quantity_upper_bound(parsed)


def _resolve_sheet_field_indexes(fields: list[str]) -> tuple[int | None, int | None, int | None]:
    date_idx = next((idx for idx, field in enumerate(fields) if str(field).startswith("date")), None)
    daypart_idx = fields.index("daypart") if "daypart" in fields else None
    if "menu" in fields:
        menu_idx = fields.index("menu")
    elif "menu_name" in fields:
        menu_idx = fields.index("menu_name")
    else:
        menu_idx = None
    return date_idx, daypart_idx, menu_idx


def _safe_row_get(values: list[Any], idx: int | None) -> str:
    if idx is None or idx < 0 or idx >= len(values):
        return ""
    return _field_value_to_str(values[idx])


def _authored_sheet_identity_value_copy(
    values: list[Any], *,
    indexes: tuple[int | None, int | None, int | None], template: dict[str, Any] | None,
    previous: list[Any] | None = None, authored_identity: tuple | None = None,
) -> list[Any]:
    if not isinstance(values, list) or any(index is None for index in indexes):
        raise _CanonicalOcrProjectionError("sheet_canonical_mismatch")
    date_idx, daypart_idx, _ = indexes
    copied = list(values)
    if authored_identity is not None:
        if not isinstance(authored_identity, tuple) or len(authored_identity) != 3:
            raise _CanonicalOcrProjectionError("sheet_canonical_mismatch")
        for index, authored in zip(indexes, authored_identity):
            if _safe_row_get(copied, index).strip():
                continue
            while len(copied) <= index:
                copied.append("")
            copied[index] = authored
    roles = (template or {}).get("fill_forward_roles", [])
    if not isinstance(roles, list) or any(not isinstance(role, str) for role in roles):
        raise _CanonicalOcrProjectionError("sheet_canonical_mismatch")
    if not _safe_row_get(copied, date_idx).strip() and "date" in roles and previous is not None:
        while len(copied) <= date_idx:
            copied.append("")
        copied[date_idx] = _safe_row_get(previous, date_idx)

    current_date = _explicit_sheet_date_parts(_safe_row_get(copied, date_idx))
    if _safe_row_get(copied, date_idx).strip() and current_date is None:
        raise _CanonicalOcrProjectionError("sheet_canonical_mismatch")
    previous_date = _explicit_sheet_date_parts(_safe_row_get(previous, date_idx)) if previous is not None else None
    if (not _safe_row_get(copied, daypart_idx).strip() and "daypart" in roles
            and previous is not None and current_date is not None
            and previous_date is not None and current_date[:3] == previous_date[:3]):
        while len(copied) <= daypart_idx:
            copied.append("")
        copied[daypart_idx] = _safe_row_get(previous, daypart_idx)
    return copied


def _build_canonical_payload_row_mapping(
    *,
    rows: list[dict[str, Any]],
    fields: list[str],
    payload_rows: list[list[str]],
    template: dict[str, Any] | None = None,
) -> tuple[dict[int, int], dict[str, int], dict[int, str]]:
    stage_counts = {"exact": 0, "partial": 0, "neighbor": 0, "row_index": 0}
    if not rows or not payload_rows:
        return {}, stage_counts, {}
    date_idx, daypart_idx, menu_idx = _resolve_sheet_field_indexes(fields)
    if any(idx is None for idx in (date_idx, daypart_idx, menu_idx)):
        raise _CanonicalOcrProjectionError("sheet_canonical_mismatch")

    def _identity(values: list[Any]) -> tuple[str, str, str]:
        raw_date = _field_value_to_str(_safe_row_get(values, date_idx)).translate(_SHEET_TRANSLATION)
        date_tokens = set(re.findall(r"(?<!\d)(?:(\d{4})[/-])?(\d{1,2})[/-](\d{1,2})(?!\d)", raw_date))
        if len(date_tokens) != 1:
            raise _CanonicalOcrProjectionError("sheet_canonical_mismatch")
        raw_daypart = _safe_row_get(values, daypart_idx)
        daypart = _canonical_daypart_key(raw_daypart)
        if not daypart:
            raise _CanonicalOcrProjectionError("sheet_canonical_mismatch")
        identity = (
            _normalize_sheet_date_key(_safe_row_get(values, date_idx)),
            daypart,
            _normalize_menu_text(_safe_row_get(values, menu_idx)),
        )
        if not all(identity):
            raise _CanonicalOcrProjectionError("sheet_canonical_mismatch")
        return identity

    def _year(values: list[Any]) -> str:
        raw_date = _field_value_to_str(_safe_row_get(values, date_idx)).translate(_SHEET_TRANSLATION)
        match = re.search(r"(\d{4})[/-]\d{1,2}[/-]\d{1,2}", raw_date)
        return match.group(1) if match else ""

    def _resolved_identity_copies(
        values_rows: list[Any],
        *,
        authored_identities: list[Any] | None = None,
        skip_empty: bool = False,
    ) -> list[tuple[int, tuple[str, str, str], str]]:
        resolved: list[tuple[int, tuple[str, str, str], str]] = []
        previous_values = None
        for row_idx, values in enumerate(values_rows):
            if not isinstance(values, list):
                raise _CanonicalOcrProjectionError("sheet_canonical_mismatch")
            if skip_empty and not any(_field_value_to_str(cell).strip() for cell in values):
                continue
            authored_identity = authored_identities[row_idx] if authored_identities is not None else None
            identity_values = _authored_sheet_identity_value_copy(
                values, indexes=(date_idx, daypart_idx, menu_idx),
                template=template, previous=previous_values, authored_identity=authored_identity,
            )
            authored_values = None
            if authored_identity is not None:
                if not isinstance(authored_identity, tuple) or len(authored_identity) != 3:
                    raise _CanonicalOcrProjectionError("sheet_canonical_mismatch")
                authored_values = [""] * len(fields)
                for idx, authored in zip((date_idx, daypart_idx, menu_idx), authored_identity):
                    authored_values[idx] = authored
            identity = _identity(identity_values)
            year = _year(identity_values)
            if authored_values is not None:
                if identity != _identity(authored_values):
                    raise _CanonicalOcrProjectionError("sheet_canonical_mismatch")
                authored_year = _year(authored_values)
                if year and authored_year and year != authored_year:
                    raise _CanonicalOcrProjectionError("sheet_canonical_mismatch")
            previous_values = identity_values
            resolved.append((row_idx, identity, year))
        return resolved

    target_indexes: dict[tuple[str, str, str], list[int]] = {}
    target_years: dict[int, str] = {}
    for row_idx, identity, year in _resolved_identity_copies(
        [row.get("values") for row in rows],
        authored_identities=[row.get("identity") for row in rows],
    ):
        target_indexes.setdefault(identity, []).append(row_idx)
        target_years[row_idx] = year

    source_indexes: dict[tuple[str, str, str], list[int]] = {}
    source_years: dict[int, str] = {}
    for payload_idx, identity, year in _resolved_identity_copies(payload_rows, skip_empty=True):
        source_indexes.setdefault(identity, []).append(payload_idx)
        source_years[payload_idx] = year

    mapping: dict[int, int] = {}
    for identity, payload_indexes in source_indexes.items():
        target_candidates = target_indexes.get(identity, [])
        if len(payload_indexes) != 1 or len(target_candidates) != 1:
            raise _CanonicalOcrProjectionError("sheet_canonical_mismatch")
        payload_idx = payload_indexes[0]
        row_idx = target_candidates[0]
        if source_years[payload_idx] and target_years[row_idx] and source_years[payload_idx] != target_years[row_idx]:
            raise _CanonicalOcrProjectionError("sheet_canonical_mismatch")
        mapping[row_idx] = payload_idx
    stage_counts["exact"] = len(mapping)
    return mapping, stage_counts, {row_idx: "exact" for row_idx in mapping}


def _build_payload_row_mapping_by_menu_priority(
    *,
    rows: list[dict[str, Any]],
    fields: list[str],
    payload_rows: list[list[str]],
    quantity_index: dict[tuple[str, str | None], int] | None = None,
    template: dict[str, Any] | None = None,
) -> tuple[dict[int, int], dict[str, int], dict[int, str]]:
    return _build_canonical_payload_row_mapping(rows=rows, fields=fields, payload_rows=payload_rows, template=template)


def _select_trusted_payload_quantity_columns(
    *,
    payload_rows: list[list[str]],
    quantity_columns: list[int],
) -> tuple[list[int], dict[int, int], dict[int, int]]:
    parsed_hits: dict[int, int] = {col_idx: 0 for col_idx in quantity_columns}
    non_empty_hits: dict[int, int] = {col_idx: 0 for col_idx in quantity_columns}
    if not payload_rows or not quantity_columns:
        return list(quantity_columns), parsed_hits, non_empty_hits

    for payload_row in payload_rows:
        if not isinstance(payload_row, list):
            continue
        for col_idx in quantity_columns:
            if col_idx >= len(payload_row):
                continue
            raw = _field_value_to_str(payload_row[col_idx]).strip()
            if not raw:
                continue
            non_empty_hits[col_idx] = int(non_empty_hits.get(col_idx, 0)) + 1
            qty = _parse_sheet_quantity_cell(payload_row[col_idx])
            if qty is None:
                continue
            parsed_hits[col_idx] = int(parsed_hits.get(col_idx, 0)) + 1

    # Numeric coverage is diagnostic, never authority to discard a bound column.
    return list(quantity_columns), parsed_hits, non_empty_hits


def _transcribe_bound_quantity_cell(values: list[Any], col_idx: int, raw: Any) -> None:
    if col_idx < 0:
        raise _CanonicalOcrProjectionError("sheet_quantity_column_unmapped")
    while len(values) <= col_idx:
        values.append("")
    # Blank and uncertain recognizer text remain distinct from a missing binding.
    values[col_idx] = _field_value_to_str(raw)


def _build_payload_row_mapping_by_row_index_numeric_only(
    *,
    rows: list[dict[str, Any]],
    fields: list[str],
    payload_rows: list[list[str]],
    quantity_columns: list[int],
    allow_row_index_fallback: bool = False,
    template: dict[str, Any] | None = None,
) -> tuple[dict[int, int], dict[str, int], dict[int, str]]:
    return _build_canonical_payload_row_mapping(rows=rows, fields=fields, payload_rows=payload_rows, template=template)


def _overlay_payload_structural_cells_from_sheet_rows(
    *,
    rows: list[dict[str, Any]],
    fields: list[str],
    payload_rows: list[list[str]],
) -> list[list[str]]:
    if not rows or not payload_rows:
        return [
            list(payload_row) if isinstance(payload_row, list) else []
            for payload_row in payload_rows
        ]
    date_idx, daypart_idx, menu_idx = _resolve_sheet_field_indexes(fields)
    overlay_indexes = [
        idx for idx in (date_idx, daypart_idx, menu_idx) if idx is not None and idx >= 0
    ]
    if not overlay_indexes:
        return [
            list(payload_row) if isinstance(payload_row, list) else []
            for payload_row in payload_rows
        ]
    aligned_rows: list[list[str]] = []
    for row_idx, payload_row in enumerate(payload_rows):
        normalized_row = list(payload_row) if isinstance(payload_row, list) else []
        if row_idx < len(rows):
            values = rows[row_idx].get("values")
            if isinstance(values, list):
                for col_idx in overlay_indexes:
                    while len(normalized_row) <= col_idx:
                        normalized_row.append("")
                    normalized_row[col_idx] = _safe_row_get(values, col_idx)
        aligned_rows.append(normalized_row)
    return aligned_rows


def _apply_payload_quantities_numeric_only(
    *,
    rows: list[dict[str, Any]],
    fields: list[str],
    quantity_index: dict[tuple[str, str | None], int],
    payload_rows: list[list[str]],
    payload_unstructured_qty: list[str] | None = None,
    allow_heuristics: bool = False,
    enable_daypart_consensus: bool = True,
    explicit_quantity_pairs: list[tuple[int, int]] | None = None,
    overlay_structural_fields_from_sheet_rows: bool = False,
    allow_row_index_fallback: bool = False,
    allow_span_copy: bool = True,
    template: dict[str, Any] | None = None,
) -> dict[str, int]:
    stage_counts = {
        "exact": 0,
        "partial": 0,
        "neighbor": 0,
        "row_index": 0,
        "loose_cell": 0,
        "gap_fill": 0,
        "unstructured": 0,
        "cluster_fill": 0,
        "span_copy": 0,
    }
    if not rows or not fields or not payload_rows:
        return stage_counts

    quantity_columns = sorted(set(quantity_index.values()))
    if not quantity_columns:
        return stage_counts
    working_payload_rows = payload_rows
    if overlay_structural_fields_from_sheet_rows:
        working_payload_rows = _overlay_payload_structural_cells_from_sheet_rows(
            rows=rows,
            fields=fields,
            payload_rows=payload_rows,
        )
    immutable_columns = {
        idx
        for idx, field in enumerate(fields)
        if str(field).startswith("date") or field in {"daypart", "menu", "menu_name"}
    }
    aux_columns = [
        idx
        for idx, field in enumerate(fields)
        if idx not in immutable_columns and idx not in quantity_columns and _is_aux_sheet_field(field)
    ]
    note_columns = [
        idx
        for idx, field in enumerate(fields)
        if idx not in immutable_columns and idx not in quantity_columns and _is_sheet_note_field(field)
    ]
    explicit_quantity_pairs = [
        (int(source_col_idx), int(target_col_idx))
        for source_col_idx, target_col_idx in (explicit_quantity_pairs or [])
        if int(target_col_idx) in quantity_columns
    ]
    if explicit_quantity_pairs:
        payload_quantity_columns = sorted({source_col_idx for source_col_idx, _target_col_idx in explicit_quantity_pairs})
        mapped_quantity_columns = sorted({target_col_idx for _source_col_idx, target_col_idx in explicit_quantity_pairs})
        quantity_hits = {target_col_idx: 0 for target_col_idx in mapped_quantity_columns}
        for payload_row in working_payload_rows:
            if not isinstance(payload_row, list):
                continue
            for source_col_idx, target_col_idx in explicit_quantity_pairs:
                if source_col_idx >= len(payload_row):
                    continue
                if _parse_sheet_quantity_cell(payload_row[source_col_idx]) is None:
                    continue
                quantity_hits[target_col_idx] = int(quantity_hits.get(target_col_idx, 0)) + 1
    else:
        trusted_quantity_columns, quantity_hits, _quantity_non_empty_hits = _select_trusted_payload_quantity_columns(
            payload_rows=working_payload_rows,
            quantity_columns=quantity_columns,
        )
        payload_quantity_columns = list(trusted_quantity_columns)
        mapped_quantity_columns = list(trusted_quantity_columns)
        if not mapped_quantity_columns:
            mapped_quantity_columns = list(quantity_columns)
            payload_quantity_columns = list(mapped_quantity_columns)
    row_mapping, mapping_counts, _mapping_stage = _build_payload_row_mapping_by_row_index_numeric_only(
        rows=rows,
        fields=fields,
        payload_rows=payload_rows,
        quantity_columns=payload_quantity_columns,
        allow_row_index_fallback=allow_row_index_fallback,
        template=template,
    )
    for key, value in mapping_counts.items():
        stage_counts[key] = int(value)
    mapped_payload_indexes = set(row_mapping.values())
    stage_counts["unmapped"] = sum(
        1 for payload_idx, payload_row in enumerate(payload_rows)
        if payload_idx not in mapped_payload_indexes and any(
            source_col_idx < len(payload_row)
            and _field_value_to_str(payload_row[source_col_idx]).strip()
            for source_col_idx in payload_quantity_columns
        )
    )
    for row_idx, payload_idx in row_mapping.items():
        if row_idx < 0 or row_idx >= len(rows):
            continue
        if payload_idx < 0 or payload_idx >= len(working_payload_rows):
            continue
        payload_row = working_payload_rows[payload_idx]
        if not isinstance(payload_row, list):
            continue
        target = rows[row_idx]
        values = target.get("values")
        if not isinstance(values, list):
            continue

        quantity_pairs = (
            list(explicit_quantity_pairs)
            if explicit_quantity_pairs
            else [(col_idx, col_idx) for col_idx in mapped_quantity_columns]
        )
        for source_col_idx, target_col_idx in quantity_pairs:
            if source_col_idx < 0 or source_col_idx >= len(payload_row):
                raise _CanonicalOcrProjectionError("sheet_quantity_column_unmapped")
            _transcribe_bound_quantity_cell(values, target_col_idx, payload_row[source_col_idx])

        for col_idx in aux_columns:
            if col_idx >= len(payload_row):
                continue
            aux_value = _field_value_to_str(payload_row[col_idx]).strip()
            if not aux_value or aux_value == "-":
                continue
            while len(values) <= col_idx:
                values.append("")
            values[col_idx] = aux_value

    return stage_counts


def _project_payload_quantities_onto_sheet_row_lists(
    *,
    rows: list[list[str]] | None,
    fields: list[str] | None,
    payload_rows: list[list[str]] | None,
    explicit_quantity_pairs: list[tuple[int, int]] | None = None,
    strict_raw_ocr_only: bool = False,
    template: dict[str, Any] | None = None,
) -> tuple[list[list[str]], dict[str, int]]:
    normalized_rows = [
        [_field_value_to_str(cell) for cell in row]
        for row in (rows or [])
        if isinstance(row, list)
    ]
    normalized_fields = [str(field or "").strip() for field in (fields or []) if str(field or "").strip()]
    normalized_payload_rows = [
        [_field_value_to_str(cell) for cell in row]
        for row in (payload_rows or [])
        if isinstance(row, list)
    ]
    if not normalized_rows or not normalized_fields or not normalized_payload_rows:
        return normalized_rows, {}
    # Projection transcribes physical columns, including separate excluded groups.
    identities = quantity_field_identities_for_fields(template, normalized_fields)
    quantity_index = {(field, None): idx for idx, field in enumerate(normalized_fields) if field in identities}
    if not quantity_index:
        return normalized_rows, {}
    quantity_columns = sorted(set(quantity_index.values()))
    projected_rows: list[dict[str, Any]] = []
    for row in normalized_rows:
        scratch = list(row)
        for col_idx in quantity_columns:
            if 0 <= col_idx < len(scratch):
                scratch[col_idx] = ""
        projected_rows.append({"values": scratch})
    projection_stats = _apply_payload_quantities_numeric_only(
        rows=projected_rows,
        fields=normalized_fields,
        quantity_index=quantity_index,
        payload_rows=normalized_payload_rows,
        payload_unstructured_qty=[],
        allow_heuristics=False,
        enable_daypart_consensus=False,
        explicit_quantity_pairs=explicit_quantity_pairs,
        overlay_structural_fields_from_sheet_rows=True,
        allow_row_index_fallback=False,
        allow_span_copy=not strict_raw_ocr_only,
        template=template,
    )
    resolved_rows: list[list[str]] = []
    for row_idx, original_row in enumerate(normalized_rows):
        values = projected_rows[row_idx].get("values") if row_idx < len(projected_rows) else None
        if isinstance(values, list):
            resolved_rows.append([_field_value_to_str(cell) for cell in values])
        else:
            resolved_rows.append(list(original_row))
    return resolved_rows, projection_stats


def _build_weekly_menu_shell_date_groups(
    *,
    rows: list[dict[str, Any]],
    fields: list[str],
) -> list[dict[str, Any]]:
    if not rows or not fields:
        return []
    date_idx, daypart_idx, menu_idx = _resolve_sheet_field_indexes(fields)
    groups: list[dict[str, Any]] = []
    current_group: dict[str, Any] | None = None
    current_block: dict[str, Any] | None = None
    for row_idx, row in enumerate(rows):
        values = row.get("values")
        if not isinstance(values, list):
            continue
        date_key = _normalize_sheet_date_key(_safe_row_get(values, date_idx))
        daypart_key = _normalize_daypart_key(_safe_row_get(values, daypart_idx))
        menu_norm = _normalize_menu_text(_safe_row_get(values, menu_idx))
        if not date_key or not daypart_key:
            continue
        if current_group is None or current_group.get("date_key") != date_key:
            current_group = {
                "date_key": date_key,
                "row_indexes": [],
                "menu_norms": set(),
                "blocks": [],
            }
            groups.append(current_group)
            current_block = None
        current_group["row_indexes"].append(row_idx)
        if menu_norm:
            current_group["menu_norms"].add(menu_norm)
        if current_block is None or current_block.get("daypart_key") != daypart_key:
            current_block = {
                "daypart_key": daypart_key,
                "row_indexes": [],
                "menus": [],
            }
            current_group["blocks"].append(current_block)
        current_block["row_indexes"].append(row_idx)
        current_block["menus"].append(menu_norm)
    return groups


def _apply_payload_quantity_row_to_shell_row(
    *,
    row: dict[str, Any],
    payload_row: list[str],
    quantity_columns: list[int],
) -> int:
    values = row.get("values")
    if not isinstance(values, list):
        return 0
    applied_cells = 0
    for col_idx in quantity_columns:
        if col_idx < 0 or col_idx >= len(payload_row):
            raise _CanonicalOcrProjectionError("sheet_quantity_column_unmapped")
        _transcribe_bound_quantity_cell(values, col_idx, payload_row[col_idx])
        applied_cells += 1
    return applied_cells


def _project_payload_quantities_onto_weekly_menu_shell(
    *,
    rows: list[dict[str, Any]],
    fields: list[str],
    payload_rows: list[list[str]],
    template: dict[str, Any],
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    cloned_rows = _clone_sheet_rows(rows)
    if not cloned_rows or not fields or not payload_rows:
        return cloned_rows, {}
    quantity_columns = _template_quantity_column_indexes(template)
    if not quantity_columns:
        return cloned_rows, {}
    row_mapping, _counts, _stages = _build_canonical_payload_row_mapping(
        rows=cloned_rows, fields=fields, payload_rows=payload_rows,
        template=template,
    )
    mapped_cell_count = 0
    date_idx, _daypart_idx, _menu_idx = _resolve_sheet_field_indexes(fields)
    date_keys: set[str] = set()
    accepted_payload_mappings: list[dict[str, Any]] = []
    for row_idx, payload_idx in row_mapping.items():
        payload_row = payload_rows[payload_idx]
        mapped_cell_count += _apply_payload_quantity_row_to_shell_row(
            row=cloned_rows[row_idx], payload_row=payload_row, quantity_columns=quantity_columns,
        )
        target = cloned_rows[row_idx]
        target_date = _safe_row_get(target["values"], date_idx)
        if not _field_value_to_str(target_date).strip() and isinstance(target.get("identity"), tuple):
            target_date = target["identity"][0]
        date_keys.add(_normalize_sheet_date_key(target_date))
        accepted_payload_mappings.append({
            "payload_row_index": payload_idx,
            "target_row_index": row_idx,
            "mapping_type": "exact",
        })
    return cloned_rows, {
        "mapped_date_group_count": len(date_keys),
        "unresolved_date_group_count": 0,
        "date_group_mappings": [
            {"payload_date_key": key, "shell_date_key": key, "reason": "exact"}
            for key in sorted(date_keys)
        ],
        "unresolved_payload_dates": [],
        "exact_row_count": len(row_mapping),
        "ordered_row_count": 0,
        "mapped_row_count": len(row_mapping),
        "mapped_cell_count": mapped_cell_count,
        "overflow_row_count": 0,
        "exact_target_row_indexes": list(row_mapping)[:200],
        "ordered_target_row_indexes": [],
        "unmapped_payload_row_indexes": [],
        "accepted_payload_mappings": accepted_payload_mappings[:400],
    }


def _summarize_order_line_source_row_mapping(
    *,
    base_rows: list[dict[str, Any]],
    quantity_index: dict[tuple[str, str | None], int],
    order_lines: list[Any],
) -> dict[str, int]:
    def _line_value(line: Any, key: str):
        if isinstance(line, dict):
            return line.get(key)
        return getattr(line, key, None)

    summary = {
        "eligible_line_count": 0,
        "matched_source_row_count": 0,
        "mismatched_source_row_count": 0,
        "missing_source_row_count": 0,
        "invalid_identity_line_count": 0,
    }
    if not base_rows or not quantity_index or not order_lines:
        return summary

    for line in order_lines:
        qty_corrected = _line_value(line, "quantity_corrected")
        qty_original = _line_value(line, "quantity_original")
        qty = qty_corrected if qty_corrected is not None else qty_original
        if qty is None:
            continue
        try:
            float(qty)
        except Exception:
            continue
        diet_key, area_key = authored_quantity_identity(
            _line_value(line, "diet_type"), _line_value(line, "area_id"),
        )
        if not diet_key:
            continue
        col_idx = _resolve_quantity_column_index(
            quantity_index=quantity_index,
            diet_key=diet_key,
            area_key=area_key,
        )
        if col_idx is None:
            continue
        summary["eligible_line_count"] += 1

        line_identity = _build_canonical_menu_key(
            menu_date=_line_value(line, "date"),
            daypart=_line_value(line, "daypart"),
            menu_name=_line_value(line, "menu_name"),
        )
        if line_identity is None:
            summary["invalid_identity_line_count"] += 1
            continue

        source_idx_raw = _line_value(line, "source_row_index")
        try:
            source_idx = int(source_idx_raw) if source_idx_raw is not None else None
        except Exception:
            source_idx = None
        if source_idx is None or source_idx < 0 or source_idx >= len(base_rows):
            summary["missing_source_row_count"] += 1
            continue

        target_identity = base_rows[source_idx].get("identity")
        if isinstance(target_identity, tuple) and len(target_identity) == 3 and target_identity == line_identity:
            summary["matched_source_row_count"] += 1
        else:
            summary["mismatched_source_row_count"] += 1

    return summary


def _should_prefer_source_row_candidate(
    *,
    identity_count: int,
    source_row_count: int,
    source_row_summary: dict[str, int] | None,
) -> bool:
    if source_row_count <= identity_count:
        return False
    if not isinstance(source_row_summary, dict):
        return False
    if int(source_row_summary.get("eligible_line_count") or 0) <= 0:
        return False
    if int(source_row_summary.get("mismatched_source_row_count") or 0) > 0:
        return False
    if int(source_row_summary.get("missing_source_row_count") or 0) > 0:
        return False
    if int(source_row_summary.get("invalid_identity_line_count") or 0) > 0:
        return False
    return True


def get_ocr_edit_history(order_id: str):
    try:
        with session_scope() as session:
            if session.get(Order, order_id) is None:
                return None, "order_not_found"
        diagnostics = _load_ocr_history_diagnostics(order_id)
        revisions, raw_output = _load_order_sheet_revisions(
            order_id=order_id, payload=diagnostics["cache"]["payload"], limit=20,
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("OCR history load failed", order_id=order_id, error=str(exc))
        return None, "ocr_history_load_failed"
    raw_output_source = "order_ocr_cache._edited_ocr.raw_output" if raw_output is not None else None
    latest_evidence = diagnostics["latest_evidence"]["record"]
    if not revisions and raw_output is None and isinstance(latest_evidence, dict):
        raw_output = latest_evidence.get("payload_json")
        raw_output_source = "order_ocr_evidence_runs.payload_json"
    latest = revisions[-1] if revisions else None
    binding = get_recorded_order_job_bindings([order_id]).get(order_id) or {}
    reparse_job = binding.get("job")
    reparse_state = ({"status": "blocked", "blockers": [binding["error"]], "job_id": None}
                     if binding.get("error") else None)
    latest_reparse_attempt = None
    if isinstance(reparse_job, dict):
        metrics = reparse_job.get("metrics")
        metrics = metrics if isinstance(metrics, dict) else {}
        request_mode = get_job_request_mode(reparse_job)
        if request_mode in {"ocr_rerun", "ocr_reparse", "llm_reparse"}:
            reparse_state = describe_ocr_job_state(reparse_job)
            latest_reparse_attempt = {
                "job_id": str(reparse_job.get("id") or "").strip() or None,
                "status": str(reparse_job.get("status") or "").strip() or None,
                "error_message": str(reparse_job.get("error_message") or "").strip() or None,
                "updated_at": _normalize_debug_timestamp(reparse_job.get("updated_at")),
                "request_mode": request_mode,
                "processing_stage": str(metrics.get("processing_stage") or "").strip() or None,
                "result_state": str(metrics.get("result_state") or "").strip() or None,
                "requested_provider": str(metrics.get("requested_provider") or "").strip() or None,
                "provider": str(metrics.get("provider") or metrics.get("effective_provider") or "").strip() or None,
            }
    return {
        "order_id": order_id,
        "latest": latest,
        "revisions": revisions,
        "raw_output": raw_output,
        "raw_output_source": raw_output_source,
        "diagnostics": diagnostics,
        "reparse_state": reparse_state,
        "latest_reparse_attempt": latest_reparse_attempt,
    }, None


def get_order_history(order_id: str, limit: int = 100):
    normalized_limit = max(1, min(int(limit), 500))
    order_payload: dict[str, Any] | None = None
    audit_rows: list[dict[str, Any]] = []
    with session_scope() as session:
        order = session.get(Order, order_id)
        if not order:
            return None, "order_not_found"
        order_payload = {
            "facility_code": order.facility_code,
            "week_code": order.week_code,
            "received_at": order.received_at.isoformat() if order.received_at else None,
            "lines_updated_at": order.lines_updated_at.isoformat() if order.lines_updated_at else None,
        }
        targets = {order_id, f"OCR-{order_id}"}
        if order.message_id:
            targets.add(f"OCR-{order.message_id}")
        rows = (
            session.execute(
                select(AuditLog)
                .where(or_(
                    AuditLog.target.in_(sorted(targets)),
                    AuditLog.target.in_(select(OcrJob.id).where(OcrJob.order_id == order_id)),
                ))
                .order_by(AuditLog.created_at.desc())
                .limit(normalized_limit)
            )
            .scalars()
            .all()
        )
        audit_rows = [
            {
                "id": row.id,
                "actor": row.actor,
                "action": row.action,
                "target": row.target,
                "facility": row.fac,
                "week": row.wek,
                "metadata": row.metadata_json if isinstance(row.metadata_json, dict) else row.metadata_json,
                "created_at": row.created_at.isoformat() if row.created_at else None,
            }
            for row in rows
        ]

    items: list[dict[str, Any]] = []
    if order_payload and order_payload.get("received_at"):
        items.append(
            {
                "id": f"synthetic-created-{order_id}",
                "actor": "system",
                "action": "order_created",
                "target": order_id,
                "facility": order_payload.get("facility_code"),
                "week": order_payload.get("week_code"),
                "metadata": {"source": "synthetic"},
                "created_at": order_payload.get("received_at"),
            }
        )
    if order_payload and order_payload.get("lines_updated_at"):
        items.append(
            {
                "id": f"synthetic-lines-{order_id}",
                "actor": "system",
                "action": "order_lines_update",
                "target": order_id,
                "facility": order_payload.get("facility_code"),
                "week": order_payload.get("week_code"),
                "metadata": {"source": "synthetic"},
                "created_at": order_payload.get("lines_updated_at"),
            }
        )
    try:
        diagnostics = _load_ocr_history_diagnostics(order_id)
        revisions, _ = _load_order_sheet_revisions(
            order_id=order_id, payload=diagnostics["cache"]["payload"], limit=min(normalized_limit, 100),
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("Order history load failed", order_id=order_id, error=str(exc))
        return None, "order_history_load_failed"
    for revision in revisions:
        if not isinstance(revision, dict):
            continue
        created_at = revision.get("edited_at")
        if not isinstance(created_at, str) or not created_at:
            continue
        revision_id = str(revision.get("revision_id") or "").strip()
        if not revision_id:
            continue
        is_candidate = bool(
            revision.get("workflow_job_id") or revision.get("draft_from_reparse_reject")
            or revision.get("auto_apply_blocked") or revision.get("adopted") is False
        )
        items.append(
            {
                "id": revision_id,
                "actor": "system",
                "action": "ocr_candidate_review" if is_candidate else "ocr_sheet_save",
                "target": order_id,
                "facility": order_payload.get("facility_code") if order_payload else None,
                "week": order_payload.get("week_code") if order_payload else None,
                "metadata": {
                    "source": "order_ocr_revisions",
                    "ui_mode": revision.get("ui_mode"),
                    "row_count": revision.get("row_count"),
                    "changed": revision.get("changed"),
                    "base_evidence_run_id": revision.get("base_evidence_run_id"),
                    "workflow_job_id": revision.get("workflow_job_id"),
                    "workflow_attempt_id": revision.get("workflow_attempt_id"),
                    "workflow_revision": revision.get("workflow_revision"),
                    "adopted": False if is_candidate else None,
                },
                "created_at": created_at,
            }
        )

    for row in audit_rows:
        items.append(row)
    items.sort(key=lambda item: str(item.get("created_at") or ""), reverse=True)
    items = items[:normalized_limit]
    return {
        "order_id": order_id,
        "items": items,
        "diagnostics": diagnostics,
    }, None
