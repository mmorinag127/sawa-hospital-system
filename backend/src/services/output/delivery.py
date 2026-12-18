"""Delivery implementation for output_builder."""
from .state import Path
from .state import Workbook

from . import state as state
from .state import (
    Any,
    BytesIO,
    DAILY_DELIVERY_REFERENCE_TEMPLATE,
    DAILY_DELIVERY_SHEET_BY_FACILITY_ID,
    MergedCell,
    copy,
    dt_date,
    json,
    load_bytes_from_uri,
    load_workbook,
    local_directory,
    math,
    order_service,
    re,
    time,
    timedelta,
    uuid4,
)
from .normalization import (
    _authored_quantity_signature,
    _build_area_alias_map,
    _ensure_date,
    _format_number,
    _normalize_delivery_category_label,
    _normalize_delivery_daypart,
    _normalize_delivery_diet_key,
    _normalize_diet_key,
    _resolve_area_key,
    _safe_qty,
)
from .menu_projection import (
    _normalize_condiments,
    _normalize_menu_key,
    _normalize_ocr_text,
    _split_garnish_name,
)
from .xlsx_package import (
    _copy_cell_style,
    _copy_sheet_contents,
    _patch_template_package_with_workbook_values,
    _remove_delivery_static_artifacts,
    _safe_sheet_title,
)


def _append_delivery_note(row: dict, note: object) -> None:
    text = str(note or "").strip()
    if not text or text == "袋分け例外適用":
        return
    existing = str(row.get("note") or "").strip()
    parts = [part.strip() for part in re.split(r"[、,\n]+", existing) if part.strip()]
    if text not in parts:
        parts.append(text)
    row["note"] = "、".join(parts)



def _format_delivery_note_quantity(value: float) -> str:
    if math.isclose(value, round(value), abs_tol=1e-9):
        return str(int(round(value)))
    return f"{value:g}"



def _delivery_condiment_note_label(condiment: str) -> str:
    if "ケチャップ" in condiment:
        return "ケチャップ"
    if "ソース" in condiment:
        return "ソース"
    return "添え"



def _apply_condiment_note(row: dict, condiments: list[str], quantity_columns: list[dict[str, str | None]]) -> dict:
    if not condiments:
        return row
    row["_delivery_condiments"] = condiments
    total = 0.0
    for col in quantity_columns:
        name = col.get("name")
        if not name:
            continue
        try:
            total += float(row.get(name) or 0)
        except Exception:
            continue
    if total <= 0:
        return row
    quantity = _format_delivery_note_quantity(total)
    for condiment in condiments:
        _append_delivery_note(row, f"{_delivery_condiment_note_label(condiment)}{quantity}")
    return row



def _is_delivery_accessory_child_line(line: dict) -> bool:
    if str(line.get("bag_type") or "").strip() == "condiment":
        return True
    return bool(str(line.get("parent_menu_name") or "").strip())



def _delivery_explicit_accessory_names_by_slot(lines: list[dict]) -> dict[tuple[object, object], set[str]]:
    names_by_slot: dict[tuple[object, object], set[str]] = {}
    for line in lines:
        date_value = _ensure_date(line.get("date"))
        daypart_value = line.get("daypart") or line.get("menu_category")
        daypart_key = _normalize_delivery_daypart(daypart_value) or daypart_value
        _, garnish = _split_garnish_name(str(line.get("menu_name") or "").strip())
        if not garnish:
            continue
        garnish_key = _normalize_menu_key(garnish)
        if garnish_key:
            names_by_slot.setdefault((date_value, daypart_key), set()).add(garnish_key)
    return names_by_slot



def _append_condiments_to_delivery_menu_name(menu_name: object, condiments: object) -> str:
    text = str(menu_name or "").strip()
    labels = _normalize_condiments(condiments)
    text_key = _normalize_menu_key(text)
    labels = [label for label in labels if _normalize_menu_key(label) not in text_key]
    if not labels:
        return text
    suffix = " ".join(f"添）{label}" for label in labels)
    return f"{text} {suffix}".strip()



def _normalize_cell_text(value: Any) -> str:
    if value is None:
        return ""
    text = str(value)
    text = re.sub(r"[\\s　]+", "", text)
    return text



def _find_delivery_header_row(ws, columns: list[dict]) -> int | None:
    targets = []
    for col in columns:
        header = col.get("header") or col.get("name")
        if header:
            targets.append(_normalize_cell_text(header))
    best_row = None
    best_hits = 0
    for row in ws.iter_rows(min_row=1, max_row=ws.max_row):
        row_text = [_normalize_cell_text(cell.value) for cell in row if cell.value is not None]
        if not row_text:
            continue
        hits = sum(1 for target in targets if any(target in cell for cell in row_text))
        if hits > best_hits:
            best_hits = hits
            best_row = row[0].row
    return best_row



def _build_delivery_column_map(ws, header_row: int, columns: list[dict]) -> dict[str, int]:
    column_map: dict[str, int] = {}
    header_cells = list(ws[header_row])
    for col in columns:
        name = col.get("name")
        if not name:
            if col.get("source") == "quantity":
                raise ValueError("delivery_quantity_column_name_required")
            continue
        column_index = col.get("column_index")
        if type(column_index) is int and 0 < column_index <= ws.max_column:
            column_map[name] = column_index
            continue
        if column_index is not None and col.get("source") == "quantity":
            raise ValueError("delivery_quantity_column_index_invalid")
        header = col.get("header") or name
        normalized = _normalize_cell_text(header)
        if not normalized:
            continue
        matches = [cell.col_idx for cell in header_cells if _normalize_cell_text(cell.value) == normalized]
        if len(matches) == 1:
            column_map[name] = matches[0]
        elif col.get("source") == "quantity":
            raise ValueError("delivery_quantity_header_mapping_unresolved")
    quantity_positions = [column_map[col["name"]] for col in columns if col.get("source") == "quantity" and col.get("name") in column_map]
    if len(set(quantity_positions)) != len(quantity_positions):
        raise ValueError("delivery_quantity_header_mapping_ambiguous")
    return column_map



def _apply_delivery_configured_headers(
    ws,
    header_row: int,
    columns: list[dict],
    column_map: dict[str, int],
    *,
    data_start_row: int | None = None,
    replace_header_band: bool = False,
) -> None:
    if header_row < 1:
        return
    configured_indexes = {
        int(col.get("column_index"))
        for col in columns
        if isinstance(col.get("column_index"), int) and int(col.get("column_index")) > 0
    }
    if not configured_indexes:
        return
    if replace_header_band:
        if data_start_row is None or data_start_row <= header_row:
            raise ValueError("delivery_header_band_invalid")
        first, last = min(configured_indexes), max(configured_indexes)
        # A reused workbook's multi-row diet headings are not authored settings.
        # Replace only the table heading band, never title rows or quantity cells.
        selected_merges = set()
        changed = True
        while changed:
            changed = False
            for merged in ws.merged_cells.ranges:
                if str(merged) in selected_merges:
                    continue
                intersects = (merged.max_row >= header_row and merged.min_row < data_start_row
                              and merged.max_col >= first and merged.min_col <= last)
                if not intersects:
                    continue
                if not header_row <= merged.min_row <= merged.max_row < data_start_row:
                    raise ValueError("delivery_header_merge_crosses_data_boundary")
                selected_merges.add(str(merged))
                first, last = min(first, merged.min_col), max(last, merged.max_col)
                changed = True
        for merged in selected_merges:
            ws.unmerge_cells(merged)
        for row in ws.iter_rows(min_row=header_row, max_row=data_start_row - 1,
                                min_col=first, max_col=last):
            for cell in row:
                cell.value = None
        for col_idx in configured_indexes:
            ws.merge_cells(start_row=header_row, end_row=data_start_row - 1,
                           start_column=col_idx, end_column=col_idx)
    for col in columns:
        name = col.get("name")
        if not name:
            continue
        col_idx = column_map.get(name)
        if not col_idx:
            continue
        header = name if replace_header_band and col.get("source") == "quantity" else col.get("header") or name
        cell = _resolve_merged_cell(ws, header_row, col_idx)
        merged = next(
            (
                merged
                for merged in ws.merged_cells.ranges
                if merged.min_row <= header_row <= merged.max_row
                and merged.min_col <= col_idx <= merged.max_col
            ),
            None,
        )
        if merged:
            covered = [
                configured_col
                for configured_col in configured_indexes
                if merged.min_col <= configured_col <= merged.max_col
            ]
            if len(covered) > 1:
                continue
        if not isinstance(cell, MergedCell):
            cell.value = header
            if replace_header_band:
                alignment = copy(cell.alignment)
                alignment.vertical = "center"
                alignment.wrap_text = True
                alignment.shrink_to_fit = True
                cell.alignment = alignment
    start_row = data_start_row or _delivery_start_row(ws, header_row)
    for row_idx in range(header_row + 1, start_row):
        for col_idx in configured_indexes:
            cell = ws.cell(row_idx, col_idx)
            if not isinstance(cell, MergedCell):
                cell.value = ""



def _delivery_start_row(ws, header_row: int) -> int:
    max_row = header_row
    for merged in ws.merged_cells.ranges:
        if merged.min_row <= header_row <= merged.max_row:
            max_row = max(max_row, merged.max_row)
    return max_row + 1



def _normalize_ocr_daypart(value: Any) -> str:
    text = _normalize_ocr_text(value)
    if not text:
        return ""
    if "朝" in text or "明" in text:
        return "朝"
    if "昼" in text or "星" in text or "a" in text or "中" in text:
        return "昼"
    if "夕" in text or "タ" in text or "夜" in text:
        return "夕"
    return text



def _parse_ocr_date(value: str, year_hint: int | None, fallback: dt_date | None) -> dt_date | None:
    text = _normalize_ocr_text(value)
    if not text:
        return fallback
    match = re.search(r"(\d{4})[-/](\d{1,2})[-/](\d{1,2})", text)
    if match:
        try:
            return dt_date(int(match.group(1)), int(match.group(2)), int(match.group(3)))
        except ValueError:
            return fallback
    match = re.search(r"(\d{1,2})[月/](\d{1,2})", text)
    if match:
        month = int(match.group(1))
        day = int(match.group(2))
        year = year_hint or (fallback.year if fallback else None)
        if not year:
            return fallback
        try:
            return dt_date(year, month, day)
        except ValueError:
            return fallback
    if text.isdigit():
        try:
            serial = int(text)
        except ValueError:
            return fallback
        if serial > 10000:
            base = dt_date(1899, 12, 30)
            return base + timedelta(days=serial)
    return fallback



def _parse_ocr_quantity(value: Any) -> float | None:
    text = _normalize_ocr_text(value)
    if not text:
        return None
    match = re.search(r"[-+]?[0-9]*\.?[0-9]+", text)
    if not match:
        return None
    try:
        return float(match.group())
    except ValueError:
        return None



def _resolve_ocr_year_hint(order: dict) -> int | None:
    year_hint = None
    for line in order.get("lines", []):
        date_val = _ensure_date(line.get("date"))
        if date_val:
            year_hint = date_val.year
            break
    if not year_hint:
        week_value = order.get("week") or order.get("week_code")
        week_text = str(week_value) if week_value is not None else ""
        match = re.search(r"(\d{4})", week_text)
        if match:
            year_hint = int(match.group(1))
    if not year_hint:
        received_at = order.get("received_at")
        if isinstance(received_at, dt_date):
            year_hint = received_at.year
        elif isinstance(received_at, str):
            match = re.search(r"(\d{4})", received_at)
            if match:
                year_hint = int(match.group(1))
    return year_hint



def _load_order_ocr_payload(order_id: str) -> dict[str, Any] | None:
    parsed, _ = order_service.get_ocr_output(order_id)
    if isinstance(parsed, dict):
        return parsed
    raw_text, _ = order_service.get_ocr_raw_text(order_id)
    if not isinstance(raw_text, str) or not raw_text.strip():
        return None
    raw_text = raw_text.strip()
    if raw_text.startswith("{"):
        try:
            parsed_raw = json.loads(raw_text)
        except Exception:  # noqa: BLE001
            parsed_raw = None
        if isinstance(parsed_raw, dict):
            return parsed_raw
    return {"table_raw": raw_text}



def _legacy_entry_quantity_field(diet: str | None, area: str | None) -> str | None:
    diet_key = _normalize_diet_key(diet)
    area_key = str(area or "").strip().upper()
    if diet_key not in {"regular", "soft", "mixer"}:
        return None
    if area_key not in {"2F", "3F"}:
        return None
    return f"qty_{diet_key}_{area_key.lower()}"



def _extract_ocr_entries_from_structured_payload(
    payload: dict[str, Any],
    template: dict[str, Any] | None,
    year_hint: int | None,
) -> list[dict[str, Any]]:
    if not isinstance(payload, dict):
        return []
    if not isinstance(template, dict):
        raise ValueError("quantity_template_source_required")
    order_service.resolve_quantity_field_identities(template)
    rows = order_service._extract_sheet_rows_from_payload(payload, template)
    if not rows:
        return []
    cell_issues = order_service._extract_payload_cell_issues(payload, template)
    issues_by_row: dict[int, list[dict[str, Any]]] = {}
    for issue in cell_issues:
        if not isinstance(issue, dict):
            continue
        row_index = issue.get("source_row_index")
        if not isinstance(row_index, int) or row_index < 0:
            continue
        issues_by_row.setdefault(row_index, []).append(dict(issue))
    fields, field_index = order_service._build_sheet_fields_and_indexes(template)
    if not fields:
        return []
    date_idx = field_index.get("date_mmdd")
    if date_idx is None:
        date_idx = field_index.get("date")
    daypart_idx = field_index.get("daypart")
    menu_idx = field_index.get("menu")
    if menu_idx is None:
        menu_idx = field_index.get("menu_name")
    note_idx = field_index.get("remarks")
    if note_idx is None:
        note_idx = field_index.get("note")

    quantity_fields: list[tuple[int, str, str | None, str]] = []
    identities = order_service.quantity_field_identities_for_fields(template, fields)
    for idx, field in enumerate(fields):
        if field not in identities:
            continue
        diet, area = identities[field]
        quantity_fields.append((idx, diet, area, field))

    current_date: dt_date | None = None
    current_daypart = ""
    entries: list[dict[str, Any]] = []
    for idx, row in enumerate(rows):
        if not isinstance(row, list):
            continue
        if date_idx is not None and date_idx < len(row):
            parsed_date = _parse_ocr_date(str(row[date_idx] or ""), year_hint, current_date)
            if parsed_date:
                current_date = parsed_date
        if daypart_idx is not None and daypart_idx < len(row):
            daypart_value = _normalize_ocr_daypart(row[daypart_idx])
            if daypart_value:
                current_daypart = daypart_value
        menu_name = ""
        if menu_idx is not None and menu_idx < len(row):
            menu_name = _normalize_ocr_text(row[menu_idx])
        if not menu_name:
            continue
        note = ""
        if note_idx is not None and note_idx < len(row):
            note = _normalize_ocr_text(row[note_idx])
        quantity_map: dict[str, float] = {}
        payload_entry: dict[str, Any] = {
            "date": current_date,
            "daypart": current_daypart,
            "category": "",
            "menu_name": menu_name,
            "note": note,
            "index": idx,
            "quantity_map": quantity_map,
            "source": "structured_rows",
        }
        if idx in issues_by_row:
            payload_entry["ocr_issues"] = issues_by_row[idx]
            payload_entry["needs_review"] = True
        for col_idx, diet, area, field in quantity_fields:
            if col_idx >= len(row):
                continue
            qty = _parse_ocr_quantity(row[col_idx])
            if qty is None:
                continue
            canonical_field = field.lower()
            key = canonical_field[4:] if canonical_field.startswith("qty.") else canonical_field
            quantity_map[key] = qty
            legacy_field = _legacy_entry_quantity_field(diet, area)
            if legacy_field:
                payload_entry[legacy_field] = qty
        entries.append(payload_entry)
    return entries



def _build_ocr_menu_meta(order: dict, facility_config: dict | None = None, *, parsed_input: dict | None = None) -> dict[str, object]:
    order_id = order.get("id")
    if not order_id:
        return {}
    parsed = parsed_input if parsed_input is not None else _load_order_ocr_payload(str(order_id))
    if not isinstance(parsed, dict):
        return {}
    year_hint = _resolve_ocr_year_hint(order)
    template = facility_config.get("fax_template") if isinstance(facility_config, dict) else None
    entries = _extract_ocr_entries_from_structured_payload(parsed, template, year_hint)
    if not entries:
        table_raw = parsed.get("table_raw")
        if not isinstance(table_raw, str) or not table_raw.strip():
            return {}
        raise ValueError("canonical_ocr_quantity_source_required")
    meta: dict[tuple[dt_date, str], dict] = {}
    normalized_entries: list[dict] = []
    for idx, entry in enumerate(entries):
        date_val = entry.get("date")
        menu_name = _normalize_menu_key(entry.get("menu_name"))
        if not date_val or not menu_name:
            continue
        key = (date_val, menu_name)
        payload = {
            "date": date_val,
            "menu_name": entry.get("menu_name"),
            "daypart": entry.get("daypart"),
            "category": entry.get("category"),
            "index": idx,
            "qty_regular_2f": entry.get("qty_regular_2f"),
            "qty_regular_3f": entry.get("qty_regular_3f"),
            "qty_soft_2f": entry.get("qty_soft_2f"),
            "qty_soft_3f": entry.get("qty_soft_3f"),
            "qty_mixer_2f": entry.get("qty_mixer_2f"),
            "qty_mixer_3f": entry.get("qty_mixer_3f"),
            "quantity_map": dict(entry.get("quantity_map") or {}),
            "note": entry.get("note"),
            "source": entry.get("source") or "table_raw",
            "ocr_issues": list(entry.get("ocr_issues") or []),
            "needs_review": bool(entry.get("needs_review")),
        }
        normalized_entries.append(payload)
        if key in meta:
            continue
        meta[key] = payload
    return {
        "by_menu": meta,
        "entries": normalized_entries,
        "issues": [
            issue
            for entry in normalized_entries
            for issue in (entry.get("ocr_issues") or [])
            if isinstance(issue, dict)
        ],
        "review_required_count": sum(1 for entry in normalized_entries if entry.get("needs_review")),
    }



def _resolve_delivery_cell(row: dict, column: dict) -> Any:
    source = column.get("source")
    if not isinstance(source, str) or not source.strip():
        raise ValueError("delivery_column_source_required")
    key = column.get("name") if source == "quantity" else source
    if not isinstance(key, str) or not key or key not in row:
        raise ValueError("delivery_column_source_unmapped:" + str(key))
    value = row[key]
    if source in {"date", "daypart", "menu_name", "menu_display", "menu_category"} and (value is None or not str(value).strip()):
        raise ValueError("delivery_required_value_missing:" + source)
    if source == "daypart":
        return _normalize_delivery_daypart(value)
    return value



def _delivery_daypart_sort_value(value: Any) -> int:
    return {"朝": 0, "昼": 1, "夕": 2}.get(_normalize_delivery_daypart(value), 99)



def _delivery_category_sort_value(daypart: Any, category: Any) -> int:
    label = _normalize_delivery_category_label(category)
    normalized_daypart = _normalize_delivery_daypart(daypart)
    if label == "主菜":
        return 0 if normalized_daypart in {"昼", "夕"} else 2
    if label == "副菜1":
        return 1 if normalized_daypart in {"昼", "夕"} else 0
    if label == "副菜2":
        return 2 if normalized_daypart in {"昼", "夕"} else 1
    if label == "副菜3":
        return 3 if normalized_daypart in {"昼", "夕"} else 2
    return 90



def _delivery_display_category_label(daypart: Any, category: Any) -> str:
    label = _normalize_delivery_category_label(category)
    if label == "副菜1":
        return "副①"
    if label == "副菜2":
        return "副②"
    if label == "副菜3":
        return "副③"
    if label == "主菜":
        return "主Ａ" if _normalize_delivery_daypart(daypart) == "昼" else "主"
    return label



def _format_delivery_preview_value(value: Any) -> Any:
    if isinstance(value, float) and value.is_integer():
        return int(value)
    return value



def _is_blank_cell_value(value: Any) -> bool:
    return value is None or (isinstance(value, str) and not value.strip())



def _format_reference_quantity_value(value: Any, original_value: Any) -> Any:
    if _is_blank_cell_value(value):
        return value
    if not isinstance(value, (int, float)):
        return value
    if float(value) == 0 and _is_blank_cell_value(original_value):
        return None
    if isinstance(original_value, str) and re.search(r"\d", original_value):
        return re.sub(r"[-+]?[0-9]*\.?[0-9]+", _format_number(value), original_value, count=1)
    return value



def _resolve_merged_cell(ws, row: int, column: int):
    cell = ws.cell(row=row, column=column)
    if not isinstance(cell, MergedCell):
        return cell
    for merged in ws.merged_cells.ranges:
        if merged.min_row <= row <= merged.max_row and merged.min_col <= column <= merged.max_col:
            return ws.cell(row=merged.min_row, column=merged.min_col)
    return cell



def _apply_delivery_facility_name(ws, facility_name: str | None) -> None:
    if not facility_name:
        return
    target_cell = None
    for row in ws.iter_rows(min_row=1, max_row=ws.max_row):
        for cell in row:
            if cell.value is None:
                continue
            text = _normalize_cell_text(cell.value)
            if "施設名" in text:
                target_cell = _resolve_merged_cell(ws, cell.row + 1, cell.col_idx)
                break
        if target_cell:
            break
    if target_cell:
        target_cell.value = facility_name



def _resolve_delivery_column_index(columns: list[dict], column_map: dict[str, int], source: str) -> int | None:
    for col in columns:
        if col.get("source") != source:
            continue
        name = col.get("name")
        if name and name in column_map:
            return column_map[name]
    return None



def _resolve_delivery_menu_column(columns: list[dict], column_map: dict[str, int]) -> int | None:
    for col in columns:
        name = str(col.get("name") or "")
        if col.get("source") == "menu_name" or "献立" in name:
            col_idx = column_map.get(col.get("name"))
            if col_idx:
                return col_idx
    return None



def _normalize_slot_label(value: Any) -> str:
    text = _normalize_cell_text(value)
    if not text:
        return ""
    if "主" in text:
        if "A" in text or "Ａ" in text:
            return "主Ａ"
        if "B" in text or "Ｂ" in text:
            return "主Ｂ"
        return "主"
    if "副" in text:
        if "2" in text or "②" in text:
            return "副②"
        return "副①"
    return text



def _find_delivery_slot_rows(ws, menu_col_idx: int) -> list[int]:
    slots: list[int] = []
    for row in range(1, ws.max_row + 1):
        cell = ws.cell(row=row, column=menu_col_idx)
        text = _normalize_cell_text(cell.value)
        if not text:
            continue
        if "副" in text or "主" in text:
            slots.append(row)
    return slots



def _find_daypart_rows(ws, daypart_col_idx: int) -> dict[str, int]:
    rows: dict[str, int] = {}
    for row in range(1, ws.max_row + 1):
        text = _normalize_cell_text(ws.cell(row=row, column=daypart_col_idx).value)
        if not text:
            continue
        normalized = _normalize_delivery_daypart(text)
        if normalized and normalized not in rows:
            rows[normalized] = row
    return rows



def _format_delivery_weekday(value: dt_date | None) -> str:
    if not value:
        return ""
    weekdays = ["月", "火", "水", "木", "金", "土", "日"]
    return f"({weekdays[value.weekday()]})"



def _build_delivery_slot_map(
    ws,
    slot_rows: list[int],
    menu_col_idx: int,
    daypart_col_idx: int | None,
) -> dict[tuple[str, str], int]:
    slot_map: dict[tuple[str, str], int] = {}
    current_daypart = ""
    for row in slot_rows:
        if daypart_col_idx:
            daypart_text = _normalize_cell_text(ws.cell(row=row, column=daypart_col_idx).value)
            if daypart_text:
                current_daypart = _normalize_delivery_daypart(daypart_text)
        slot_label = _normalize_slot_label(ws.cell(row=row, column=menu_col_idx).value)
        if current_daypart and slot_label:
            slot_map[(current_daypart, slot_label)] = row
    return slot_map



def _build_delivery_slot_label_map(ws, slot_rows: list[int], menu_col_idx: int) -> dict[str, list[int]]:
    label_map: dict[str, list[int]] = {}
    for row in slot_rows:
        slot_label = _normalize_slot_label(ws.cell(row=row, column=menu_col_idx).value)
        if not slot_label:
            continue
        label_map.setdefault(slot_label, []).append(row)
    return label_map



def _build_delivery_slot_label_map_by_daypart(
    ws,
    slot_rows: list[int],
    menu_col_idx: int,
    daypart_col_idx: int | None,
) -> dict[str, dict[str, list[int]]]:
    label_map: dict[str, dict[str, list[int]]] = {}
    current_daypart = ""
    for row in slot_rows:
        if daypart_col_idx:
            daypart_text = _normalize_cell_text(ws.cell(row=row, column=daypart_col_idx).value)
            if daypart_text:
                current_daypart = _normalize_delivery_daypart(daypart_text)
        slot_label = _normalize_slot_label(ws.cell(row=row, column=menu_col_idx).value)
        if current_daypart and slot_label:
            label_map.setdefault(current_daypart, {}).setdefault(slot_label, []).append(row)
    return label_map



def _build_delivery_slot_menu_map_by_daypart(
    ws,
    slot_rows: list[int],
    menu_name_col_idx: int,
    daypart_col_idx: int | None,
) -> dict[str, dict[str, list[int]]]:
    menu_map: dict[str, dict[str, list[int]]] = {}
    current_daypart = ""
    for row_idx in slot_rows:
        if daypart_col_idx:
            daypart_text = _normalize_cell_text(ws.cell(row=row_idx, column=daypart_col_idx).value)
            if daypart_text:
                current_daypart = _normalize_delivery_daypart(daypart_text)
        menu_key = _normalize_menu_key(ws.cell(row=row_idx, column=menu_name_col_idx).value)
        if current_daypart and menu_key:
            menu_map.setdefault(current_daypart, {}).setdefault(menu_key, []).append(row_idx)
    return menu_map



def _write_delivery_slot_row(
    ws,
    row_idx: int,
    row: dict,
    columns: list[dict],
    column_map: dict[str, int],
    include_menu_name: bool,
) -> None:
    for col in columns:
        name = col.get("name")
        if not name:
            continue
        col_idx = column_map.get(name)
        if not col_idx:
            continue
        source = col.get("source")
        if source in {"menu_name", "menu_display"}:
            if source == "menu_name" and not include_menu_name:
                continue
            value = row.get("menu_display") if source == "menu_display" else row.get("menu_name")
        elif source == "quantity":
            value = row.get(name)
        elif source == "note":
            value = row.get("note")
        else:
            continue
        cell = _resolve_merged_cell(ws, row_idx, col_idx)
        if isinstance(cell, MergedCell):
            continue
        cell.value = "" if value is None else value
        if source in {"menu_name", "menu_display"} and value:
            alignment = copy(cell.alignment)
            alignment.shrinkToFit = True
            cell.alignment = alignment



def _clear_delivery_slot_row(
    ws,
    row_idx: int,
    columns: list[dict],
    column_map: dict[str, int],
    include_menu_name: bool,
) -> None:
    for col in columns:
        name = col.get("name")
        if not name:
            continue
        source = col.get("source")
        if source not in {"menu_name", "menu_display", "quantity", "note"}:
            continue
        if source == "menu_name" and not include_menu_name:
            continue
        col_idx = column_map.get(name)
        if not col_idx:
            continue
        cell = _resolve_merged_cell(ws, row_idx, col_idx)
        if isinstance(cell, MergedCell):
            continue
        cell.value = ""



def _clear_delivery_dynamic_rows(ws, slot_rows: list[int], menu_column: int) -> None:
    """Only the body belongs to the current order; historical examples do not.

    Clear unmapped quantity/note cells too. Date/daypart axes and all template
    headings, merged geometry and styles remain owned by the original template.
    """
    for row_index in slot_rows:
        for column_index in range(menu_column, ws.max_column + 1):
            cell = ws.cell(row=row_index, column=column_index)
            if not isinstance(cell, MergedCell):
                cell.value = None



def _assign_delivery_rows_to_slots(
    rows_for_date: list[dict],
    slot_rows: list[int],
    slot_map: dict[tuple[str, str], int],
    slot_label_map: dict[str, list[int]],
    slot_label_map_by_daypart: dict[str, dict[str, list[int]]],
    slot_rows_by_daypart: dict[str, list[int]],
    slot_menu_map_by_daypart: dict[str, dict[str, list[int]]] | None = None,
) -> dict[int, dict]:
    assignments: dict[int, dict] = {}
    used_rows: set[int] = set()
    pending: list[dict] = []
    rows_for_date.sort(
        key=lambda row: (
            row.get("_order_index") if row.get("_order_index") is not None else 1_000_000,
            row.get("menu_name") or "",
        )
    )
    for row in rows_for_date:
        daypart = _normalize_delivery_daypart(row.get("daypart"))
        menu_key = _normalize_menu_key(row.get("menu_name"))
        target_row = None
        if daypart and menu_key and slot_menu_map_by_daypart:
            for candidate in slot_menu_map_by_daypart.get(daypart, {}).get(menu_key, []):
                if candidate not in used_rows:
                    target_row = candidate
                    break
        slot_label = _normalize_slot_label(row.get("menu_category"))
        if not target_row:
            target_row = slot_map.get((daypart, slot_label)) if daypart and slot_label else None
        if not target_row and slot_label:
            candidates = slot_label_map_by_daypart.get(daypart, {}).get(slot_label, []) if daypart else []
            if not candidates and not daypart:
                candidates = slot_label_map.get(slot_label, [])
            for candidate in candidates:
                if candidate not in used_rows:
                    target_row = candidate
                    break
        if not target_row and daypart:
            for candidate in slot_rows_by_daypart.get(daypart, []):
                if candidate not in used_rows:
                    target_row = candidate
                    break
        if target_row and target_row not in used_rows:
            assignments[target_row] = row
            used_rows.add(target_row)
        else:
            pending.append(row)
    if slot_rows_by_daypart:
        for row in pending:
            daypart = _normalize_delivery_daypart(row.get("daypart"))
            candidates = slot_rows if not daypart else slot_rows_by_daypart.get(daypart, [])
            for candidate in candidates:
                if candidate not in used_rows:
                    assignments[candidate] = row
                    used_rows.add(candidate)
                    break
    else:
        pending_iter = iter(pending)
        for slot_row in slot_rows:
            if slot_row in assignments:
                continue
            row = next(pending_iter, None)
            if row:
                assignments[slot_row] = row
                used_rows.add(slot_row)
    return assignments



def _write_delivery_note(
    path: Path,
    rows: list[dict],
    columns: list[dict],
    template_uri: str | None,
    include_menu_name: bool,
    sheet_name: str | None = None,
    facility_name: str | None = None,
) -> None:
    if not template_uri:
        raise ValueError("delivery_template_uri_required")

    try:
        template_bytes = load_bytes_from_uri(template_uri)
    except Exception as exc:  # noqa: BLE001
        raise ValueError("delivery_template_load_failed") from exc
    _render_delivery_note(path, rows, columns, template_bytes, include_menu_name, sheet_name, facility_name)


def _render_delivery_note(path, rows, columns, template_bytes, include_menu_name, sheet_name, facility_name):
    workbook = load_workbook(BytesIO(template_bytes))
    if sheet_name:
        if sheet_name not in workbook.sheetnames:
            workbook.close()
            raise ValueError("delivery_worksheet_missing")
        ws = workbook[sheet_name]
    elif len(workbook.worksheets) == 1:
        ws = workbook.worksheets[0]
    else:
        workbook.close()
        raise ValueError("delivery_worksheet_required")
    _apply_delivery_facility_name(ws, facility_name)

    header_row = _find_delivery_header_row(ws, columns)
    if not header_row:
        raise ValueError("delivery_header_row_unresolved")
    column_map = _build_delivery_column_map(ws, header_row, columns)
    menu_col_idx = _resolve_delivery_menu_column(columns, column_map)
    slot_rows = _find_delivery_slot_rows(ws, menu_col_idx) if menu_col_idx else []
    if slot_rows and header_row >= min(slot_rows):
        raise ValueError("delivery_header_row_overlaps_data")
    _apply_delivery_configured_headers(
        ws, header_row, columns, column_map,
        data_start_row=min(slot_rows) if slot_rows else None,
        replace_header_band=bool(slot_rows),
    )
    if slot_rows:
        worksheet_sources = {sheet.title: sheet.title for sheet in workbook.worksheets}
        source_sheet_name = ws.title
        rows_by_date: dict[dt_date | None, list[dict]] = {}
        for row in rows:
            rows_by_date.setdefault(row.get("date"), []).append(row)
        dates = [date_val for date_val in rows_by_date.keys() if date_val]
        dates.sort()
        daypart_col_idx = _resolve_delivery_column_index(columns, column_map, "daypart")
        date_col_idx = _resolve_delivery_column_index(columns, column_map, "date")
        slot_map = (
            _build_delivery_slot_map(ws, slot_rows, menu_col_idx, daypart_col_idx)
            if daypart_col_idx
            else {}
        )
        slot_label_map = _build_delivery_slot_label_map(ws, slot_rows, menu_col_idx)
        slot_label_map_by_daypart = (
            _build_delivery_slot_label_map_by_daypart(ws, slot_rows, menu_col_idx, daypart_col_idx)
            if daypart_col_idx
            else {}
        )
        slot_rows_by_daypart: dict[str, list[int]] = {}
        if daypart_col_idx:
            current_daypart = ""
            for row in slot_rows:
                daypart_text = _normalize_cell_text(ws.cell(row=row, column=daypart_col_idx).value)
                if daypart_text:
                    current_daypart = _normalize_delivery_daypart(daypart_text)
                if current_daypart:
                    slot_rows_by_daypart.setdefault(current_daypart, []).append(row)
        if not dates:
            _patch_template_package_with_workbook_values(
                workbook, template_bytes=template_bytes, output_path=path,
                worksheet_sources=worksheet_sources,
                modified_worksheets={ws.title},
                sync_removed_merges=True,
                header_merge_rows=(header_row, min(slot_rows)-1),
            )
            return
        for idx, date_val in enumerate(dates):
            target_ws = ws if idx == 0 else workbook.copy_worksheet(ws)
            if idx != 0:
                title = date_val.isoformat()
                if title in workbook.sheetnames:
                    title = f"{title}-{idx + 1}"
                target_ws.title = title[:31]
                worksheet_sources[target_ws.title] = source_sheet_name
            _apply_delivery_facility_name(target_ws, facility_name)
            if date_col_idx:
                if daypart_col_idx:
                    daypart_rows = _find_daypart_rows(target_ws, daypart_col_idx)
                    morning_row = daypart_rows.get("朝") or slot_rows[0]
                    evening_row = daypart_rows.get("夕")
                else:
                    morning_row = slot_rows[0]
                    evening_row = None
                date_cell = _resolve_merged_cell(target_ws, morning_row, date_col_idx)
                if not isinstance(date_cell, MergedCell):
                    date_cell.value = date_val
                if evening_row:
                    weekday_cell = _resolve_merged_cell(target_ws, evening_row, date_col_idx)
                    if not isinstance(weekday_cell, MergedCell):
                        weekday_cell.value = _format_delivery_weekday(date_val)
            _clear_delivery_dynamic_rows(target_ws, slot_rows, menu_col_idx)
            assignments = _assign_delivery_rows_to_slots(
                rows_by_date.get(date_val, []),
                slot_rows,
                slot_map,
                slot_label_map,
                slot_label_map_by_daypart,
                slot_rows_by_daypart,
            )
            for slot_row in slot_rows:
                row_payload = assignments.get(slot_row)
                if row_payload:
                    _write_delivery_slot_row(
                        target_ws,
                        slot_row,
                        row_payload,
                        columns,
                        column_map,
                        include_menu_name,
                    )
                else:
                    _clear_delivery_slot_row(target_ws, slot_row, columns, column_map, include_menu_name)
        _patch_template_package_with_workbook_values(
            workbook, template_bytes=template_bytes, output_path=path,
            worksheet_sources=worksheet_sources,
            modified_worksheets={name for name, source in worksheet_sources.items() if source == source_sheet_name},
            sync_removed_merges=True,
            header_merge_rows=(header_row, min(slot_rows)-1),
        )
        return

    start_row = _delivery_start_row(ws, header_row)

    for idx, row in enumerate(rows):
        target_row = start_row + idx
        for col in columns:
            name = col.get("name")
            if not name:
                continue
            if not include_menu_name and col.get("source") == "menu_name":
                continue
            col_idx = column_map.get(name)
            if not col_idx:
                continue
            cell = _resolve_merged_cell(ws, target_row, col_idx)
            template_cell = _resolve_merged_cell(ws, start_row, col_idx)
            _copy_cell_style(template_cell, cell)
            if isinstance(cell, MergedCell):
                continue
            cell.value = _resolve_delivery_cell(row, col)

    _patch_template_package_with_workbook_values(
        workbook,
        template_bytes=template_bytes,
        output_path=path,
        modified_worksheets={ws.title},
    )



def _delivery_menu_entry_date(entry: dict) -> dt_date | None:
    return _ensure_date(entry.get("date") or entry.get("menu_date"))



def _delivery_menu_entry_name(entry: dict) -> object:
    return entry.get("menu_name") or entry.get("name")



def _delivery_hidden_condiments_for_menu(menu_name: object) -> list[str]:
    text = str(menu_name or "")
    if any(token in text for token in ("カツ", "ｶﾂ", "フライ", "ﾌﾗｲ")):
        return ["ソース"]
    return []



def _delivery_split_menu_name(menu_name: object) -> tuple[str, list[str]]:
    base, garnish = _split_garnish_name(str(menu_name or "").strip())
    condiments: list[str] = []
    if garnish:
        condiments.append(garnish)
    for condiment in _delivery_hidden_condiments_for_menu(base or menu_name):
        if condiment not in condiments:
            condiments.append(condiment)
    return base or str(menu_name or "").strip(), condiments



def _build_delivery_rows(
    order: dict,
    template: dict,
    quantity_rules: dict,
    facility_config: dict | None = None,
    menu_meta: dict[str, object] | None = None,
    allow_ocr_menu_meta: bool = True,
    timings: dict[str, float] | None = None,
) -> list[dict]:
    setup_started = time.perf_counter()
    columns = template.get("columns", [])
    zero_as_empty = quantity_rules.get("zero_as_empty", True)
    facility_id = order.get("facility")
    area_aliases = _build_area_alias_map(facility_config)
    quantity_columns: list[dict[str, str | None]] = []
    for col in columns:
        if col.get("source") != "quantity":
            continue
        name = col.get("name")
        if not isinstance(name, str) or not name:
            raise ValueError("delivery_quantity_column_name_required")
        diet_key, area_key = _authored_quantity_signature(col, area_aliases)
        if any(existing["name"] == name or (existing["diet_key"], existing["area_key"]) == (diet_key, area_key) for existing in quantity_columns):
            raise ValueError("delivery_quantity_mapping_ambiguous")
        quantity_columns.append(
            {
                "name": name,
                "diet_key": diet_key,
                "area_key": area_key,
                "scope": "aggregate" if area_key is None else "exact",
            }
        )
    if timings is not None:
        timings["build_rows_setup_ms"] = round((time.perf_counter() - setup_started) * 1000, 1)
    if allow_ocr_menu_meta and (not isinstance(menu_meta, dict) or not isinstance(menu_meta.get("entries"), list)):
        raise ValueError("accepted OCR menu receipt missing")
    entries = menu_meta.get("entries") if isinstance(menu_meta, dict) else None
    entry_defaults = menu_meta.get("entry_defaults") if isinstance(menu_meta, dict) else {}
    if isinstance(menu_meta, dict) and not isinstance(entry_defaults, dict):
        raise ValueError("accepted OCR menu defaults receipt missing")
    rows: dict[tuple, dict] = {}
    aggregate_started = time.perf_counter()
    order_lines = order.get("lines", [])
    accessory_names_by_slot = _delivery_explicit_accessory_names_by_slot(order_lines)
    for line_index, line in enumerate(order_lines):
        if _is_delivery_accessory_child_line(line):
            continue
        line_date = _ensure_date(line.get("date"))
        raw_menu_name = line.get("_separate_sauce_source") or line.get("menu_name")
        daypart_value = line.get("daypart") or line.get("menu_category")
        daypart_key = _normalize_delivery_daypart(daypart_value) or daypart_value
        if _normalize_menu_key(raw_menu_name) in accessory_names_by_slot.get((line_date, daypart_key), set()):
            continue
        if not quantity_columns and _safe_qty(line, False) is not None:
            raise ValueError("delivery_quantity_mapping_unresolved")
        qty = _safe_qty(line, zero_as_empty)
        if qty is None:
            continue
        menu_name, split_condiments = _delivery_split_menu_name(raw_menu_name)
        delivery_menu_display_name = str(raw_menu_name or menu_name or "").strip() if split_condiments else str(menu_name or "").strip()
        menu_key = _normalize_menu_key(menu_name)
        meta_map = menu_meta.get("by_menu") if isinstance(menu_meta, dict) else None
        meta = meta_map.get((line_date, menu_key)) if meta_map else None
        if meta and not daypart_value:
            daypart_value = meta.get("daypart") or daypart_value
        menu_category = line.get("menu_category") or (meta.get("category") if meta else None)
        order_index = meta.get("index") if meta else line.get("_order_index", line.get("order_index", line_index))
        key = (line_date, daypart_key, menu_name)
        row = rows.setdefault(
            key,
            {
                **{column["name"]: None for column in quantity_columns},
                "date": line_date,
                "daypart": daypart_key,
                "menu_name": menu_name,
                "_delivery_menu_display_name": delivery_menu_display_name,
                "menu_category": menu_category,
                "menu_display": "",
                "_order_index": order_index,
                "_delivery_condiments": [],
                "note": "",
            },
        )
        if delivery_menu_display_name and not row.get("_delivery_menu_display_name"):
            row["_delivery_menu_display_name"] = delivery_menu_display_name
        if menu_category and not row.get("menu_category"):
            row["menu_category"] = menu_category
        if order_index is not None and row.get("_order_index") is None:
            row["_order_index"] = order_index
        for note_field in ("note", "remarks", "change_note"):
            _append_delivery_note(row, line.get(note_field))
        line_condiments = _normalize_condiments(line.get("condiments"))
        for condiment in split_condiments:
            if condiment not in line_condiments:
                line_condiments.append(condiment)
        for condiment in line_condiments:
            if condiment not in row["_delivery_condiments"]:
                row["_delivery_condiments"].append(condiment)
        if not _normalize_delivery_diet_key(line.get("diet_type")):
            raise ValueError("delivery_quantity_source_mapping_required")
        line_diet_key = _normalize_delivery_diet_key(line.get("diet_type"))
        line_area_key = _resolve_area_key(line.get("area_id"), area_aliases)
        matched_columns = 0
        for col in quantity_columns:
            col_diet_key = col.get("diet_key")
            if col_diet_key != line_diet_key and not (line_diet_key == "no_fried" and col_diet_key == "forbidden_other"):
                continue
            col_area_key = col.get("area_key")
            if col["scope"] == "exact" and col_area_key != line_area_key:
                continue
            matched_columns += 1
            name = col.get("name")
            if not name:
                continue
            row[name] = (row.get(name) or 0) + float(qty)
        if matched_columns == 0:
            raise ValueError("delivery_quantity_mapping_unresolved")
    if isinstance(entries, list) and entries:
        allowed_dates = {
            _ensure_date(line.get("date"))
            for line in order.get("lines", [])
            if _ensure_date(line.get("date")) is not None
        }
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            entry_date = _delivery_menu_entry_date(entry)
            if allowed_dates and entry_date not in allowed_dates:
                continue
            raw_menu_name = _delivery_menu_entry_name(entry)
            menu_name, split_condiments = _delivery_split_menu_name(raw_menu_name)
            delivery_menu_display_name = str(raw_menu_name or menu_name or "").strip() if split_condiments else str(menu_name or "").strip()
            menu_key = _normalize_menu_key(menu_name)
            if not entry_date or not menu_key:
                continue
            daypart_value = entry.get("daypart")
            daypart_key = _normalize_delivery_daypart(daypart_value) or daypart_value
            menu_category = entry.get("category")
            key = (entry_date, daypart_key, menu_name)
            row = rows.setdefault(
                key,
                {
                    **{column["name"]: None for column in quantity_columns},
                    "date": entry_date,
                    "daypart": daypart_key,
                    "menu_name": menu_name,
                    "_delivery_menu_display_name": delivery_menu_display_name,
                    "menu_category": menu_category,
                    "menu_display": "",
                    "_order_index": entry.get("index"),
                    "_delivery_condiments": [],
                    "note": "",
                },
            )
            if delivery_menu_display_name and not row.get("_delivery_menu_display_name"):
                row["_delivery_menu_display_name"] = delivery_menu_display_name
            entry_condiments = _normalize_condiments(entry.get("condiments"))
            if not entry_condiments:
                entry_condiments = _normalize_condiments(entry_defaults.get(str(menu_name or "").strip(), {}).get("condiments"))
            for condiment in split_condiments:
                if condiment not in entry_condiments:
                    entry_condiments.append(condiment)
            for condiment in entry_condiments:
                if condiment not in row["_delivery_condiments"]:
                    row["_delivery_condiments"].append(condiment)
    if timings is not None:
        timings["build_rows_aggregate_ms"] = round((time.perf_counter() - aggregate_started) * 1000, 1)
    finalize_started = time.perf_counter()
    default_payloads = entry_defaults
    for row in rows.values():
        if row.get("_delivery_condiments"):
            continue
        payload = default_payloads.get(str(row.get("menu_name") or "").strip()) or {}
        for condiment in _normalize_condiments(payload.get("condiments")):
            if condiment not in row["_delivery_condiments"]:
                row["_delivery_condiments"].append(condiment)
    result = list(rows.values())
    for row in result:
        row["menu_category"] = _normalize_delivery_category_label(row.get("menu_category"))
    result.sort(
        key=lambda row: (
            row.get("date") or "",
            _delivery_daypart_sort_value(row.get("daypart")),
            _delivery_category_sort_value(row.get("daypart"), row.get("menu_category")),
            row.get("_order_index") if row.get("_order_index") is not None else 1_000_000,
            row.get("menu_name") or "",
        )
    )
    for row in result:
        row["menu_category"] = _delivery_display_category_label(row.get("daypart"), row.get("menu_category"))
        condiments = _normalize_condiments(row.get("_delivery_condiments"))
        _apply_condiment_note(row, condiments, quantity_columns)
        display_source_name = row.get("_delivery_menu_display_name") or row.get("menu_name")
        delivery_menu_name = _append_condiments_to_delivery_menu_name(
            display_source_name,
            row.get("_delivery_condiments"),
        )
        if row.get("menu_category"):
            row["menu_display"] = f"{row.get('menu_category')} {delivery_menu_name}".strip()
        else:
            row["menu_display"] = delivery_menu_name
    if timings is not None:
        timings["build_rows_finalize_ms"] = round((time.perf_counter() - finalize_started) * 1000, 1)
    return result



def _build_delivery_rows_for_bundle(
    order: dict,
    template: dict,
    quantity_rules: dict,
    facility_config: dict | None,
    menu_meta: dict[str, object] | None,
    *,
    allow_ocr_menu_meta: bool,
) -> list[dict]:
    return _build_delivery_rows(
        order,
        template,
        quantity_rules,
        facility_config,
        menu_meta,
        allow_ocr_menu_meta=allow_ocr_menu_meta,
    )



def _cell_text_from_merged(ws, row: int, column: int) -> str:
    cell = _resolve_merged_cell(ws, row, column)
    return _normalize_cell_text(cell.value)



def _daily_delivery_header_text(ws, column: int) -> str:
    parts: list[str] = []
    seen: set[str] = set()
    for row in range(8, min(ws.max_row, 11) + 1):
        text = _cell_text_from_merged(ws, row, column)
        if text and text not in seen:
            parts.append(text)
            seen.add(text)
    return "".join(parts)



def _daily_delivery_column_meta(ws, *, authored_columns: list[dict]) -> list[dict]:
    from copy import deepcopy

    columns: list[dict] = [
        {"name": "日付", "source": "date", "column_index": 1},
        {"name": "区分", "source": "daypart", "column_index": 2},
        {"name": "献立区分", "source": "menu_category", "column_index": 3},
        {"name": "メニュー名", "source": "menu_display", "column_index": 4},
    ]
    used_names = {str(col["name"]) for col in columns}
    for col_idx in range(5, ws.max_column + 1):
        header = _daily_delivery_header_text(ws, col_idx)
        if not header:
            continue
        if "保管温度" in header or "賞味期限" in header:
            continue
        if "備考" in header:
            name = "備考"
            suffix = 2
            while name in used_names:
                name = f"備考{suffix}"
                suffix += 1
            used_names.add(name)
            columns.append({"name": name, "source": "note", "column_index": col_idx})
            continue
        matches = [col for col in authored_columns if col.get("source") == "quantity" and _normalize_cell_text(col.get("header") or col.get("name")) == _normalize_cell_text(header)]
        if len(matches) != 1:
            raise ValueError("delivery_quantity_header_mapping_unresolved")
        column = deepcopy(matches[0])
        _authored_quantity_signature(column, {})
        if column["name"] in used_names:
            raise ValueError("delivery_quantity_header_mapping_ambiguous")
        used_names.add(column["name"])
        column["column_index"] = col_idx
        columns.append(column)
    return columns



def _daily_delivery_table_max_column(ws) -> int:
    populated = [col for col in range(5, ws.max_column + 1) if _daily_delivery_header_text(ws, col)]
    return max([4, *populated])



def _clear_daily_delivery_sheet_data(ws) -> None:
    note_columns = {
        col for col in range(5, ws.max_column + 1)
        if "備考" in _daily_delivery_header_text(ws, col)
    }
    for row_idx in range(12, min(ws.max_row, 19) + 1):
        for col_idx in range(5, ws.max_column + 1):
            if col_idx in note_columns:
                continue
            cell = _resolve_merged_cell(ws, row_idx, col_idx)
            if isinstance(cell, MergedCell):
                continue
            if isinstance(cell.value, str) and cell.value.startswith("="):
                continue
            cell.value = None



def _materialize_daily_delivery_static_cells(ws, display_ws) -> None:
    if display_ws is None:
        return
    # openpyxl drops cached formula values on save. The reference daily delivery
    # workbook uses formulas for static date/menu labels, so materialize those
    # display values before writing quantities.
    for row_idx in range(12, min(ws.max_row, 19) + 1):
        for col_idx in range(1, 5):
            display_value = display_ws.cell(row=row_idx, column=col_idx).value
            if display_value is None:
                continue
            cell = _resolve_merged_cell(ws, row_idx, col_idx)
            if isinstance(cell, MergedCell):
                continue
            cell.value = display_value



def _restore_daily_delivery_table_borders(ws, template_ws) -> None:
    if template_ws is None:
        return
    max_col = max(ws.max_column, template_ws.max_column)
    for row_idx in range(12, min(max(ws.max_row, template_ws.max_row), 19) + 1):
        for col_idx in range(1, max_col + 1):
            target = ws.cell(row=row_idx, column=col_idx)
            if isinstance(target, MergedCell):
                continue
            source = template_ws.cell(row=row_idx, column=col_idx)
            target.border = copy(source.border)



def _reference_delivery_sheet_name(facility_code: str | None, facility_name: str | None) -> str | None:
    code = str(facility_code or "").strip()
    if code in DAILY_DELIVERY_SHEET_BY_FACILITY_ID:
        return DAILY_DELIVERY_SHEET_BY_FACILITY_ID[code]
    name = str(facility_name or "").strip()
    if name:
        title = re.sub(r'[\\/*?:\[\]]+', "_", name)
        return (re.sub(r"\s+", " ", title).strip() or name)[:31]
    return code or None



def _write_reference_daily_delivery_sheet(
    ws,
    *,
    rows: list[dict],
    target_date: dt_date,
    columns: list[dict],
    display_ws=None,
) -> None:
    _materialize_daily_delivery_static_cells(ws, display_ws)
    column_map = {
        str(col.get("name")): int(col.get("column_index"))
        for col in columns
        if col.get("name") and isinstance(col.get("column_index"), int)
    }
    slot_rows = list(range(12, min(ws.max_row, 19) + 1))
    menu_col_idx = 3
    daypart_col_idx = 2
    slot_source_ws = display_ws or ws
    slot_map = _build_delivery_slot_map(slot_source_ws, slot_rows, menu_col_idx, daypart_col_idx)
    slot_label_map = _build_delivery_slot_label_map(slot_source_ws, slot_rows, menu_col_idx)
    slot_label_map_by_daypart = _build_delivery_slot_label_map_by_daypart(
        slot_source_ws, slot_rows, menu_col_idx, daypart_col_idx
    )
    slot_menu_map_by_daypart = _build_delivery_slot_menu_map_by_daypart(slot_source_ws, slot_rows, 4, daypart_col_idx)
    slot_rows_by_daypart: dict[str, list[int]] = {"朝": [], "昼": [], "夕": []}
    current_daypart = ""
    for row_idx in slot_rows:
        daypart_text = _normalize_cell_text(ws.cell(row=row_idx, column=daypart_col_idx).value)
        if daypart_text:
            current_daypart = _normalize_delivery_daypart(daypart_text)
        if current_daypart:
            slot_rows_by_daypart.setdefault(current_daypart, []).append(row_idx)
    assignments = _assign_delivery_rows_to_slots(
        [dict(row) for row in rows if _ensure_date(row.get("date")) == target_date],
        slot_rows,
        slot_map,
        slot_label_map,
        slot_label_map_by_daypart,
        slot_rows_by_daypart,
        slot_menu_map_by_daypart,
    )
    for row_idx in slot_rows:
        row_payload = assignments.get(row_idx)
        for col in columns:
            source = col.get("source")
            if source not in {"date", "daypart", "menu_category", "menu_display"}:
                continue
            col_idx = int(col.get("column_index") or 0)
            if not col_idx:
                continue
            cell = ws.cell(row=row_idx, column=col_idx)
            if isinstance(cell, MergedCell):
                continue
            display_value = display_ws.cell(row=row_idx, column=col_idx).value if display_ws is not None else cell.value
            if source == "date":
                if row_idx == slot_rows[0]:
                    cell.value = target_date
                elif isinstance(display_value, str) and re.fullmatch(r"\([月火水木金土日]\)", display_value.strip()):
                    cell.value = _format_delivery_weekday(target_date)
                continue
            if not row_payload:
                continue
            if source == "daypart":
                if _is_blank_cell_value(display_value):
                    continue
                cell.value = _normalize_delivery_daypart(row_payload.get("daypart"))
            elif source == "menu_category":
                cell.value = row_payload.get("menu_category") or ""
            elif source == "menu_display":
                cell.value = row_payload.get("menu_display") or row_payload.get("menu_name") or ""
        for col in columns:
            source = col.get("source")
            if source not in {"quantity", "note"}:
                continue
            name = str(col.get("name") or "")
            col_idx = column_map.get(name)
            if not col_idx:
                continue
            cell = _resolve_merged_cell(ws, row_idx, col_idx)
            if isinstance(cell, MergedCell):
                continue
            original_value = display_ws.cell(row=row_idx, column=col_idx).value if display_ws is not None else None
            if not row_payload:
                cell.value = None
                continue
            value = row_payload.get(name) if source == "quantity" else row_payload.get("note")
            if source == "quantity":
                value = _format_reference_quantity_value(value, original_value)
            elif _is_blank_cell_value(value):
                continue
            cell.value = "" if value is None else value
    _restore_daily_delivery_table_borders(ws, display_ws)



def _create_reference_daily_delivery_workbook(
    *,
    target_date: dt_date,
    grouped_outputs: dict[str, dict[str, Any]],
) -> Workbook:
    if not DAILY_DELIVERY_REFERENCE_TEMPLATE.exists():
        raise ValueError(f"daily delivery reference template not found: {DAILY_DELIVERY_REFERENCE_TEMPLATE}")
    workbook = load_workbook(DAILY_DELIVERY_REFERENCE_TEMPLATE)
    if not workbook.worksheets:
        raise ValueError(f"daily delivery reference template has no sheets: {DAILY_DELIVERY_REFERENCE_TEMPLATE}")
    template_ws = workbook.worksheets[0]
    template_ws.title = "テンプレート"
    _remove_delivery_static_artifacts(workbook)
    template_ws.column_dimensions["D"].width = max(template_ws.column_dimensions["D"].width or 0, 36)
    _clear_daily_delivery_sheet_data(template_ws)
    used_titles: set[str] = set()
    for group in grouped_outputs.values():
        sheet_name = _reference_delivery_sheet_name(group.get("facility_code"), group.get("facility_name"))
        if not sheet_name:
            continue
        ws = workbook.copy_worksheet(template_ws)
        ws.title = _safe_sheet_title(sheet_name, "納品書", used_titles)
        facility_name = group.get("facility_name") or (group.get("facility_config") or {}).get("facility_name")
        _apply_delivery_facility_name(ws, facility_name)
        sheet_template = {
            "columns": _daily_delivery_column_meta(ws, authored_columns=(group.get("invoice_template") or {}).get("columns", [])),
            "prefer_ocr_raw_rows": bool((group.get("invoice_template") or {}).get("prefer_ocr_raw_rows", False)),
        }
        rows: list[dict] = []
        for ctx in group.get("contexts", []):
            rows.extend(
                _build_delivery_rows_for_bundle(
                    ctx["order_for_outputs"],
                    sheet_template,
                    {**ctx["quantity_rules"], "zero_as_empty": False},
                    ctx["facility_config"],
                    ctx.get("ocr_menu_meta"),
                    allow_ocr_menu_meta=False,
                )
            )
        merged_rows = _merge_delivery_bundle_rows(rows, sheet_template)
        _write_reference_daily_delivery_sheet(
            ws,
            rows=merged_rows,
            target_date=target_date,
            columns=sheet_template["columns"],
            display_ws=None,
        )
    workbook.remove(template_ws)
    if not workbook.worksheets:
        ws = workbook.create_sheet("納品書")
        _write_reference_daily_delivery_sheet(ws, rows=[], target_date=target_date, columns=[], display_ws=None)
    return workbook



def _create_daily_delivery_sheet(
    workbook,
    used_titles: set[str],
    *,
    title_seed: str,
    rows: list[dict],
    invoice_template: dict,
    facility_name: str | None,
    order_id: str,
    output_dir: Path | None = None,
) -> str:
    if not rows:
        raise ValueError("delivery rows not found for target date")
    if invoice_template.get("template_uri"):
        raise ValueError("templated delivery notes cannot be embedded into a rebuilt daily bundle workbook")
    temp_path = (output_dir if output_dir is not None else local_directory(state.OUTPUT_DIR)) / f"{order_id}_daily_bundle_{uuid4().hex}.xlsx"
    try:
        _write_delivery_note(
            temp_path,
            rows,
            invoice_template.get("columns", []),
            invoice_template.get("template_uri"),
            bool(invoice_template.get("include_menu_name", False)),
            invoice_template.get("sheet_name"),
            facility_name,
        )
        rendered = load_workbook(temp_path)
        source_ws = rendered.active
        ws = workbook.create_sheet(title=_safe_sheet_title(title_seed, "納品書", used_titles))
        _copy_sheet_contents(source_ws, ws)
        return ws.title
    finally:
        try:
            temp_path.unlink(missing_ok=True)
        except Exception:
            pass



def _merge_delivery_bundle_rows(rows: list[dict], invoice_template: dict | None) -> list[dict]:
    columns = invoice_template.get("columns", []) if isinstance(invoice_template, dict) else []
    quantity_names = [
        str(col.get("name") or "").strip()
        for col in columns
        if col.get("source") == "quantity" and str(col.get("name") or "").strip()
    ]
    if not rows or not quantity_names:
        return rows

    merged: dict[tuple[object, object, object, object], dict] = {}
    for row in rows:
        key = (
            _ensure_date(row.get("date")),
            row.get("daypart"),
            row.get("menu_category"),
            row.get("menu_name"),
        )
        existing = merged.get(key)
        if existing is None:
            merged[key] = dict(row)
            continue
        target = existing
        if target.get("_order_index") is None and row.get("_order_index") is not None:
            target["_order_index"] = row.get("_order_index")
        if not target.get("menu_display") and row.get("menu_display"):
            target["menu_display"] = row.get("menu_display")
        if not target.get("note") and row.get("note"):
            target["note"] = row.get("note")
        for name in quantity_names:
            value = row.get(name)
            if value in (None, ""):
                continue
            target[name] = (target.get(name) or 0) + float(value)

    result = list(merged.values())
    result.sort(
        key=lambda row: (
            row.get("date") or "",
            row.get("_order_index") if row.get("_order_index") is not None else 1_000_000,
            row.get("menu_name") or "",
        )
    )
    return result
