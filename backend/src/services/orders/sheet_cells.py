"""Canonical payload parsing and template cell normalization."""

from typing import Any
from copy import deepcopy
import re
from datetime import date, datetime
from src.services import fax_extractor
from src.services import hakodate_physical_menu_row_service
from src.services.ingest_policy import (
    parse_date_string,
    require_explicit_ingest_week,
)
from src.services.template_field_schema_service import (
    quantity_field_identities_for_fields,
    classify_aux_header_semantic,
    normalize_aux_semantic_display_value,
)
from src.services.storage_service import load_bytes_from_uri
from .primitives import (
    _canonical_daypart_key,
    _daypart_sort_components,
    _draft_fields_look_generic,
    _field_label,
    _field_value_to_str,
    _format_mmdd,
    _get_row_fields,
    _is_aux_sheet_field,
    _is_hakodate_spacer_sheet_field,
    _normalize_daypart_key,
    _normalize_sheet_date_key,
    _normalize_sheet_diet,
    _normalize_table_raw_text,
    _read_sheet_quantity_max_abs,
    _resolve_structural_row_field_indexes,
    _row_fields_from_template,
    _sheet_header_from_template,
    _sheet_row_identity,
)


def _template_quantity_column_indexes(template: dict[str, Any]) -> list[int]:
    return [item["index"] for item in _template_quantity_columns(template)]


def _template_quantity_columns(template: dict[str, Any]) -> list[dict[str, str | int]]:
    columns = template.get("columns")
    if not isinstance(columns, list):
        return []
    unique_by_index: dict[int, dict[str, str | int]] = {}
    for col in columns:
        if not isinstance(col, dict):
            continue
        if col.get("role") not in {"quantity", "quantity_change"}:
            continue
        index_raw = col.get("index")
        if not isinstance(index_raw, int):
            continue
        item = {
            "index": int(index_raw),
            "diet_type": str(col.get("diet_type") or "").strip(),
            "area_id": str(col.get("area_id") or "").strip(),
            "bag_type": str(col.get("bag_type") or "").strip(),
        }
        unique_by_index[int(index_raw)] = item
    return [unique_by_index[idx] for idx in sorted(unique_by_index.keys())]


_EXCLUDED_AGGREGATION_DIETS = {
    "forbidden_other",
    "no_fish",
    "no_fried",
    "no_meat",
    "placeholder",
    "sesame_allergy",
    "unknown",
}


def _is_excluded_aggregation_diet(diet_type: object) -> bool:
    return _normalize_sheet_diet(diet_type) in _EXCLUDED_AGGREGATION_DIETS


def _validate_sheet_template_fields(fields: list[str], *, template: dict[str, Any] | None = None) -> str | None:
    if not fields:
        return "sheet_fields_not_found"
    seen: set[str] = set()
    quantity_columns = 0
    try:
        identities = quantity_field_identities_for_fields(template, fields)
    except ValueError as exc:
        return str(exc)
    for field in fields:
        token = str(field or "").strip()
        if not token:
            return "sheet_template_field_invalid"
        if token in seen:
            return "sheet_fields_duplicate"
        seen.add(token)
        if token in {"date_mmdd", "date", "daypart", "menu", "menu_name", "remarks", "note"}:
            continue
        if token.startswith("aux."):
            continue
        if _is_hakodate_spacer_sheet_field(token):
            continue
        if token not in identities:
            return "sheet_template_field_invalid"
        quantity_columns += 1
    if quantity_columns <= 0:
        return "sheet_quantity_columns_missing"
    return None


def _build_rows_from_menu_entries(
    *,
    entries: list[dict],
    fields: list[str],
    field_index: dict[str, int],
    header: list[str] | None = None,
    line_dates: set[date],
    source: str,
    payload_dates: set[date] | None = None,
    payload_row_count: int = 0,
    scope_anchor_date: date | None = None,
) -> tuple[list[dict[str, Any]], str]:
    filtered = list(entries)
    if not filtered:
        return [], source
    date_field = next((field for field in fields if field.startswith("date")), None)
    daypart_field = "daypart" if "daypart" in field_index else None
    menu_field = "menu" if "menu" in field_index else ("menu_name" if "menu_name" in field_index else None)
    helper_semantics = _resolve_helper_column_semantics(fields=fields, header=header)
    slot_label_columns = [
        idx for idx, semantic in helper_semantics.items() if semantic == "slot_label"
    ]
    rows: list[dict[str, Any]] = []
    for idx, entry in enumerate(filtered):
        menu_date = entry.get("menu_date")
        daypart = entry.get("daypart_key")
        canonical_daypart = _normalize_daypart_key(daypart)
        menu_name = str(entry.get("menu_name") or "").strip()
        slot_label = normalize_aux_semantic_display_value(entry.get("category"), "slot_label")
        values = [""] * len(fields)
        if date_field:
            values[field_index[date_field]] = _format_mmdd(menu_date)
        if daypart_field:
            values[field_index[daypart_field]] = canonical_daypart or str(daypart or "")
        if menu_field:
            values[field_index[menu_field]] = menu_name
        if slot_label:
            for col_idx in slot_label_columns:
                if 0 <= col_idx < len(values):
                    values[col_idx] = slot_label
        row_id = hakodate_physical_menu_row_service.physical_row_id_from_entry(entry)
        rows.append(
            {
                "row_id": row_id,
                "physical_menu_row_id": row_id,
                "values": values,
                "identity": _sheet_row_identity(menu_date, daypart, menu_name),
                "sort_key": (
                    menu_date or date.min,
                    _daypart_sort_components(daypart)[0],
                    _daypart_sort_components(daypart)[1],
                    int(entry.get("source_order") or idx),
                    int(entry.get("slot_index") or 0),
                    idx,
                )
                if source.startswith("ocr_table_reconstructed")
                else (
                    int(entry.get("source_order") or idx),
                    int(entry.get("slot_index") or 0),
                    idx,
                )
                if source == "ocr_table"
                else (
                    menu_date or date.min,
                    _daypart_sort_components(daypart)[0],
                    _daypart_sort_components(daypart)[1],
                    int(entry.get("slot_index") or 0),
                    idx,
                ),
            }
        )
    rows.sort(key=lambda item: item.get("sort_key"))
    return rows, source


def _materialize_payload_page_markdown_text(payload: dict[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(payload, dict):
        return payload
    pages = payload.get("pages")
    if not isinstance(pages, list):
        return payload
    materialized_pages: list[dict[str, Any]] = []
    payload_changed = False
    for page in pages:
        if not isinstance(page, dict):
            materialized_pages.append(page)
            continue
        page_payload = page
        markdown_text = page.get("markdown_text")
        normalized_text = str(markdown_text).strip() if isinstance(markdown_text, str) else ""
        if not normalized_text:
            markdown_uri = str(page.get("markdown_uri") or "").strip()
            if markdown_uri:
                try:
                    normalized_text = load_bytes_from_uri(markdown_uri).decode("utf-8").strip()
                except Exception:
                    normalized_text = ""
        if normalized_text and normalized_text != str(page.get("markdown_text") or "").strip():
            page_payload = dict(page)
            page_payload["markdown_text"] = normalized_text
            payload_changed = True
        materialized_pages.append(page_payload)
    if not payload_changed:
        return payload
    normalized = dict(payload)
    normalized["pages"] = materialized_pages
    return normalized


def _collect_sheet_dates_from_payload(
    payload: dict[str, Any], received_at: datetime, template: dict[str, Any],
    *, explicit_week: str | None = None,
) -> list[date]:
    require_explicit_ingest_week(explicit_week)
    dates: list[date] = []
    seen: set[str] = set()

    def _push(raw: object) -> None:
        parsed = parse_date_string(raw.isoformat() if isinstance(raw, date) else raw,
            received_at, explicit_week=explicit_week)
        if not parsed:
            return
        key = parsed.isoformat()
        if key in seen:
            return
        seen.add(key)
        dates.append(parsed)

    for raw in fax_extractor.date_strings_from_row_source(payload, template):
        _push(raw)
    return dates


def _extract_markdown_table_blocks(markdown: str) -> tuple[list[str], list[str]]:
    blocks: list[list[str]] = []
    current: list[str] = []
    non_table_lines: list[str] = []
    for raw_line in markdown.splitlines():
        line = raw_line.rstrip("\n")
        stripped = line.strip()
        if stripped.startswith("|"):
            current.append(line)
            continue
        if current:
            blocks.append(current)
            current = []
        if stripped:
            non_table_lines.append(stripped)
    if current:
        blocks.append(current)
    joined_blocks = ["\n".join(block) for block in blocks if len(block) >= 2]
    return joined_blocks, non_table_lines


def _extract_standalone_quantity_candidates(lines: list[str]) -> list[str]:
    if not lines:
        return []
    candidates: list[str] = []
    seen: set[str] = set()
    max_qty = max(_read_sheet_quantity_max_abs(), 1.0)

    for line in lines:
        token = line.strip()
        if not token:
            continue
        token = token.strip("|").strip()
        if not token:
            continue
        # Keep only standalone numeric lines to avoid dates/page numbers/noise.
        if not re.fullmatch(r"[+-]?\d{1,3}(?:\.\d+)?", token):
            continue
        try:
            value = float(token)
        except Exception:
            continue
        if value <= 0 or value > max_qty:
            continue
        normalized = str(int(value)) if value.is_integer() else str(value)
        if normalized in seen:
            continue
        seen.add(normalized)
        candidates.append(normalized)
    return candidates


def _sanitize_payload_table_raw(payload: dict[str, Any]) -> dict[str, Any]:
    payload = _materialize_payload_page_markdown_text(payload)
    if not isinstance(payload, dict):
        return payload
    markdown_candidates: list[str] = []
    table_raw = payload.get("table_raw")
    if isinstance(table_raw, str) and table_raw.strip():
        markdown_candidates.append(_normalize_table_raw_text(table_raw))
    pages = payload.get("pages")
    if isinstance(pages, list):
        for page in pages:
            if not isinstance(page, dict):
                continue
            markdown_text = page.get("markdown_text")
            if isinstance(markdown_text, str) and markdown_text.strip():
                markdown_candidates.append(_normalize_table_raw_text(markdown_text))
    if not markdown_candidates:
        return payload

    table_blocks: list[str] = []
    non_table_lines: list[str] = []
    seen_blocks: set[str] = set()
    for markdown in markdown_candidates:
        current_blocks, current_non_table_lines = _extract_markdown_table_blocks(markdown)
        non_table_lines.extend(current_non_table_lines)
        for block in current_blocks:
            normalized_block = _normalize_table_raw_text(block).strip()
            if not normalized_block or normalized_block in seen_blocks:
                continue
            seen_blocks.add(normalized_block)
            table_blocks.append(normalized_block)
    if not table_blocks:
        return payload

    sanitized = dict(payload)
    joined = "\n\n".join(table_blocks)
    sanitized["table_raw"] = joined
    sanitized["_table_raw_blocks"] = table_blocks
    original_table_raw = str(table_raw or "").strip()
    if joined.strip() != _normalize_table_raw_text(original_table_raw).strip():
        sanitized["table_raw_truncated"] = True
        sanitized["_table_raw_original_chars"] = len(original_table_raw)
        sanitized["_table_raw_non_table_lines"] = non_table_lines[:200]
        candidates = _extract_standalone_quantity_candidates(non_table_lines)
        if candidates:
            sanitized["_table_raw_unstructured_qty"] = candidates[:200]
    return sanitized


def _candidate_daypart_sequences_for_block_count(block_count: int) -> list[list[str]]:
    if block_count <= 0:
        return []
    canonical = ["朝", "昼", "夕"]
    if block_count <= len(canonical):
        candidates = [
            canonical[start : start + block_count]
            for start in range(0, len(canonical) - block_count + 1)
        ]
        if candidates:
            return candidates
    return [[canonical[min(idx, len(canonical) - 1)] for idx in range(block_count)]]


def _choose_canonical_daypart_sequence(
    *,
    supported_by_block: dict[int, str],
    block_count: int,
) -> list[str]:
    candidates = _candidate_daypart_sequences_for_block_count(block_count)
    if not candidates:
        return []

    def _score(sequence: list[str]) -> tuple[int, int]:
        mismatches = 0
        exact_matches = 0
        for block_idx, supported in supported_by_block.items():
            if block_idx >= len(sequence):
                mismatches += 1
                continue
            if sequence[block_idx] == supported:
                exact_matches += 1
            else:
                mismatches += 1
        return mismatches, -exact_matches

    return min(candidates, key=_score)


def _canonicalize_sheet_daypart_rows(
    *,
    rows: list[list[str]] | None,
    fields: list[str] | None,
) -> list[list[str]]:
    normalized_rows = [
        [_field_value_to_str(cell) for cell in row]
        for row in (rows or [])
        if isinstance(row, list)
    ]
    if not normalized_rows or not fields:
        return normalized_rows
    _date_idx, daypart_idx, _menu_idx, _quantity_indexes = _resolve_structural_row_field_indexes(fields)
    if daypart_idx is None:
        return normalized_rows
    for row in normalized_rows:
        if daypart_idx >= len(row):
            continue
        canonical = _canonical_daypart_key(row[daypart_idx])
        if canonical:
            row[daypart_idx] = canonical
    return normalized_rows


def _resolve_helper_column_semantics(
    *,
    fields: list[str] | None,
    header: list[str] | None,
) -> dict[int, str]:
    normalized_fields = [str(field or "").strip() for field in (fields or []) if str(field or "").strip()]
    if not normalized_fields:
        return {}
    normalized_header = [str(cell or "").strip() for cell in (header or [])]
    if len(normalized_header) < len(normalized_fields):
        normalized_header.extend(_field_label(field) for field in normalized_fields[len(normalized_header) :])
    semantics: dict[int, str] = {}
    for idx, field in enumerate(normalized_fields):
        if not _is_aux_sheet_field(field):
            continue
        semantic = classify_aux_header_semantic(normalized_header[idx] if idx < len(normalized_header) else "")
        if semantic:
            semantics[idx] = semantic
    return semantics


def _resolve_block_helper_column_indexes(
    *,
    fields: list[str] | None,
    header: list[str] | None,
) -> dict[int, str]:
    return _resolve_helper_column_semantics(fields=fields, header=header)


def _canonicalize_block_helper_display_rows(
    *,
    rows: list[list[str]] | None,
    fields: list[str] | None,
    header: list[str] | None,
) -> tuple[list[list[str]], dict[str, Any]]:
    normalized_rows = [
        [_field_value_to_str(cell) for cell in row]
        for row in (rows or [])
        if isinstance(row, list)
    ]
    normalized_fields = [str(field or "").strip() for field in (fields or []) if str(field or "").strip()]
    if not normalized_rows or not normalized_fields:
        return normalized_rows, {}
    helper_semantics = _resolve_block_helper_column_indexes(fields=normalized_fields, header=header)
    if not helper_semantics:
        return normalized_rows, {}

    date_idx, daypart_idx, _menu_idx, _quantity_indexes = _resolve_structural_row_field_indexes(normalized_fields)
    blocks: list[dict[str, Any]] = []
    current_date_key = ""
    current_daypart_key = ""
    current_block_key: tuple[str, str] | None = None
    for row_idx, row in enumerate(normalized_rows):
        raw_date = row[date_idx] if date_idx is not None and date_idx < len(row) else ""
        raw_daypart = row[daypart_idx] if daypart_idx is not None and daypart_idx < len(row) else ""
        date_key = _normalize_sheet_date_key(raw_date)
        if date_key:
            current_date_key = date_key
        else:
            date_key = current_date_key
        daypart_key = _normalize_daypart_key(raw_daypart)
        if daypart_key:
            current_daypart_key = daypart_key
        else:
            daypart_key = current_daypart_key
        block_key = (date_key, daypart_key)
        if not any(block_key):
            block_key = (f"__row_{row_idx}", "")
        if current_block_key != block_key:
            blocks.append({"key": block_key, "row_indexes": [row_idx]})
            current_block_key = block_key
        else:
            row_indexes = blocks[-1].setdefault("row_indexes", [])
            if isinstance(row_indexes, list):
                row_indexes.append(row_idx)

    conflicts: list[dict[str, Any]] = []
    normalized_header = [str(cell or "").strip() for cell in (header or [])]
    if len(normalized_header) < len(normalized_fields):
        normalized_header.extend(_field_label(field) for field in normalized_fields[len(normalized_header) :])
    for col_idx, semantic in helper_semantics.items():
        if semantic != "block_total":
            continue
        field = normalized_fields[col_idx] if col_idx < len(normalized_fields) else f"aux.col_{col_idx}"
        header_text = normalized_header[col_idx] if col_idx < len(normalized_header) else _field_label(field)
        for block in blocks:
            row_indexes = [idx for idx in (block.get("row_indexes") or []) if isinstance(idx, int)]
            if not row_indexes:
                continue
            distinct_values: list[str] = []
            for row_idx in row_indexes:
                row = normalized_rows[row_idx]
                cell_value = _field_value_to_str(row[col_idx] if col_idx < len(row) else "").strip()
                if not cell_value or cell_value == "-":
                    continue
                if cell_value not in distinct_values:
                    distinct_values.append(cell_value)
            if len(distinct_values) > 1:
                conflicts.append(
                    {
                        "field": field,
                        "header": header_text,
                        "semantic": semantic,
                        "block_key": list(block.get("key") or []),
                        "row_indexes": row_indexes,
                        "values": distinct_values,
                    }
                )
    return normalized_rows, {
        "helper_reanchor_count": 0,
        "helper_reanchors": [],
        "helper_conflict_count": len(conflicts),
        "helper_conflicts": conflicts[:20],
    }


def _sanitize_semantic_sheet_rows(
    *,
    rows_payload: object,
    fields: list[str] | None,
) -> list[list[str]]:
    normalized_fields = [str(field or "").strip() for field in (fields or []) if str(field or "").strip()]
    sanitized: list[list[str]] = []
    if not isinstance(rows_payload, list):
        return sanitized
    for row in rows_payload:
        if not isinstance(row, list):
            continue
        current = [_field_value_to_str(cell) for cell in row]
        if normalized_fields and len(current) < len(normalized_fields):
            current.extend([""] * (len(normalized_fields) - len(current)))
        sanitized.append(current)
    if not sanitized or not normalized_fields or _draft_fields_look_generic(normalized_fields):
        return sanitized
    return _canonicalize_sheet_daypart_rows(rows=sanitized, fields=normalized_fields)


_CanonicalOcrProjectionError = fax_extractor.CanonicalOcrProjectionError


def _extract_sheet_rows_from_payload(payload: dict[str, Any], template: dict[str, Any]) -> list[list[str]]:
    fields = _get_row_fields(template)
    return _canonicalize_sheet_daypart_rows(
        rows=_extract_sheet_rows_from_payload_uncanonicalized(payload, template),
        fields=fields,
    )


def _extract_sheet_rows_from_payload_uncanonicalized(payload: dict[str, Any], template: dict[str, Any]) -> list[list[str]]:
    own_result = payload.get("_reparse_recognizer_result")
    if isinstance(own_result, dict):
        if own_result.get("fields") != _row_fields_from_template(template):
            raise _CanonicalOcrProjectionError("sheet_canonical_mismatch")
        own_rows = own_result.get("rows")
        if not isinstance(own_rows, list) or not own_rows or any(
            not isinstance(row, list) or len(row) != len(own_result["fields"])
            for row in own_rows
        ):
            raise _CanonicalOcrProjectionError("sheet_canonical_mismatch")
        return deepcopy(own_rows)
    fields = _get_row_fields(template)
    raw_rows = payload.get("rows")
    try:
        structured_tables = fax_extractor._collect_structured_tables(payload)
    except ValueError as exc:
        raise _CanonicalOcrProjectionError(str(exc)) from exc
    if not structured_tables and isinstance(raw_rows, list) and raw_rows:
        # Provider-normalized dictionaries bind quantities by authored field name,
        # not by a physical source-column offset (including sparse row patches).
        if all(isinstance(row, dict) for row in raw_rows):
            if not fields or any(
                "row_index" not in row and not any(
                    field in row or (
                        field.startswith("qty.") and isinstance(row.get("qty"), dict)
                        and field[4:] in row["qty"]
                    )
                    for field in fields
                )
                for row in raw_rows
            ):
                raise _CanonicalOcrProjectionError("sheet_quantity_column_unmapped")
            try:
                indexes = [int(row["row_index"]) for row in raw_rows if "row_index" in row]
            except (ValueError, TypeError):
                raise _CanonicalOcrProjectionError("sheet_canonical_mismatch") from None
            if any(index < 0 for index in indexes) or len(set(indexes)) != len(indexes):
                raise _CanonicalOcrProjectionError("sheet_canonical_mismatch")
            semantic_rows = fax_extractor._rows_from_payload(deepcopy(payload), template)
            if not semantic_rows:
                raise _CanonicalOcrProjectionError("sheet_canonical_mismatch")
            table_rows = payload.get("table_rows")
            if table_rows is not None and (
                not isinstance(table_rows, list)
                or any(not isinstance(row, list) or len(row) != len(fields) for row in table_rows)
                or [[_field_value_to_str(cell) for cell in row] for row in table_rows] != semantic_rows
            ):
                raise _CanonicalOcrProjectionError("sheet_canonical_mismatch")
            return semantic_rows
        if not fields or any(not isinstance(row, list) or len(row) != len(fields) for row in raw_rows):
            raise _CanonicalOcrProjectionError("sheet_canonical_mismatch")
        semantic_rows = [[_field_value_to_str(cell) for cell in row] for row in raw_rows]
        table_rows = payload.get("table_rows")
        if table_rows is not None and (
            not isinstance(table_rows, list)
            or any(not isinstance(row, list) or len(row) != len(fields) for row in table_rows)
            or [[_field_value_to_str(cell) for cell in row] for row in table_rows] != semantic_rows
        ):
            raise _CanonicalOcrProjectionError("sheet_canonical_mismatch")
        return semantic_rows
    if not structured_tables and payload.get("table_rows"):
        table_rows = payload["table_rows"]
        if not fields or not isinstance(table_rows, list) or any(
            not isinstance(row, list) or len(row) != len(fields) for row in table_rows
        ):
            raise _CanonicalOcrProjectionError("sheet_canonical_mismatch")
        return [[_field_value_to_str(cell) for cell in row] for row in table_rows]
    payload = _sanitize_payload_table_raw(payload)
    header = _sheet_header_from_template(fields, template)
    rows = _extract_sheet_rows_from_resolved_column_mapping(payload, template)
    if not rows:
        return []
    normalized_rows = [[_field_value_to_str(cell) for cell in row] for row in rows]
    normalized_rows, _helper_stats = _canonicalize_block_helper_display_rows(
        rows=normalized_rows,
        fields=fields,
        header=header,
    )
    return normalized_rows


def _parse_resolved_column_mapping_pairs(
    payload: dict[str, Any],
    fields: list[str],
) -> list[tuple[int, str]]:
    return fax_extractor._parse_resolved_column_mapping_pairs(payload, fields)


def _extract_sheet_rows_from_resolved_column_mapping(
    payload: dict[str, Any],
    template: dict[str, Any],
) -> list[list[str]]:
    return fax_extractor.rows_from_explicit_physical_payload(payload, template)


def _collect_structured_tables_from_payload(payload: dict[str, Any] | None) -> list[dict[str, Any]]:
    if not isinstance(payload, dict):
        return []
    if payload.get("pipeline_mode") == "structured_v2":
        try:
            return fax_extractor._collect_structured_tables(payload)
        except ValueError as exc:
            raise _CanonicalOcrProjectionError(str(exc)) from exc
    tables: list[dict[str, Any]] = []
    seen: set[tuple[str, int]] = set()

    def _push(table_payload: object) -> None:
        if not isinstance(table_payload, dict):
            return
        table_id = str(table_payload.get("table_id") or "").strip()
        try:
            page_index = int(table_payload.get("page_index") or -1)
        except Exception:
            page_index = -1
        key = (table_id, page_index)
        if table_id and key in seen:
            return
        if table_id:
            seen.add(key)
        tables.append(table_payload)

    raw_tables = payload.get("tables")
    if isinstance(raw_tables, list):
        for table_payload in raw_tables:
            _push(table_payload)
    pages = payload.get("pages")
    if isinstance(pages, list):
        for page_payload in pages:
            if not isinstance(page_payload, dict):
                continue
            page_tables = page_payload.get("tables")
            if not isinstance(page_tables, list):
                continue
            for table_payload in page_tables:
                _push(table_payload)
    return tables
