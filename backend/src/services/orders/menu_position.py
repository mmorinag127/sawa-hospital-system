"""Menu collection, weekly scope, and position mapping."""

from typing import Any, Optional
from copy import deepcopy
import re
from difflib import SequenceMatcher
from datetime import date, datetime
from src.services import menu_service, fax_extractor
from src.services import hakodate_physical_menu_row_service
from src.services.ingest_policy import (
    parse_date_string,
    require_explicit_ingest_week,
)
from src.services import sheet_week_service
from src.services.template_field_schema_service import (
    normalize_aux_semantic_display_value,
)
from .primitives import (
    _canonical_daypart_key,
    _clip_entries_to_sheet_week_range,
    _daypart_sort_components,
    _field_value_to_str,
    _normalize_daypart_key,
    _normalize_entry_date,
    _normalize_menu_text,
    _normalize_sheet_date_key,
    _normalize_sheet_text,
    _parse_date_value,
    _parse_sheet_week_value,
    _prefer_week_scoped_ocr_entries,
    _read_reparse_float_env,
    _read_reparse_int_env,
    _resolve_structural_row_field_indexes,
    _row_fields_from_template,
    _select_edited_sheet_revision,
    _sheet_header_from_template,
    _sheet_row_identity,
)
from .sheet_cells import (
    _choose_canonical_daypart_sequence,
    _collect_sheet_dates_from_payload,
    _collect_structured_tables_from_payload,
    _extract_sheet_rows_from_payload_uncanonicalized,
    _parse_resolved_column_mapping_pairs,
    _resolve_helper_column_semantics,
)


def _match_menu_name(
    raw: str, candidates: list[str], normalized_candidates: dict[str, str], min_ratio: float
) -> tuple[str, float]:
    if not raw or not candidates:
        return raw, 0.0
    raw_norm = _normalize_menu_text(raw)
    if not raw_norm:
        return raw, 0.0
    best_name = raw
    best_ratio = 0.0
    for candidate in candidates:
        candidate_norm = normalized_candidates.get(candidate, "")
        if not candidate_norm:
            continue
        if raw_norm == candidate_norm:
            return candidate, 1.0
        ratio = SequenceMatcher(None, raw_norm, candidate_norm).ratio()
        if ratio > best_ratio:
            best_ratio = ratio
            best_name = candidate
    if best_ratio >= min_ratio:
        return best_name, best_ratio
    return raw, best_ratio


def _apply_menu_matching(
    lines: list[dict],
    week_id: Optional[str],
    facility_id: Optional[str],
    min_ratio: float,
    *, session: Any = None,
) -> list[dict]:
    session_kwargs = {"session": session} if session is not None else {}
    items = _collect_menu_items_for_week(week_id, facility_id, allow_unresolved=True, **session_kwargs)
    if not items:
        return lines
    candidates = [item.get("name") for item in items if item.get("name")]
    if not candidates:
        return lines
    normalized_candidates = {name: _normalize_menu_text(name) for name in candidates}
    for line in lines:
        raw = line.get("menu_name")
        if not raw:
            continue
        matched, ratio = _match_menu_name(raw, candidates, normalized_candidates, min_ratio)
        if matched != raw:
            line["menu_name"] = matched
            line["menu_match_ratio"] = ratio
    return lines


def _load_menu_payloads_for_week(
    week_id: str | None,
    facility_id: str | None = None,
    *, allow_unresolved: bool = False, session: Any = None,
) -> list[tuple[str, dict[str, Any]]]:
    payloads: list[tuple[str, dict[str, Any]]] = []
    seen_months: set[str] = set()
    for month_id in _sheet_week_month_ids(week_id):
        if not month_id or month_id in seen_months:
            continue
        seen_months.add(month_id)
        session_kwargs = {"session": session} if session is not None else {}
        payload = (
            menu_service.get_menu_for_facility(month_id, facility_id, allow_unresolved=allow_unresolved, **session_kwargs)
            if facility_id
            else menu_service.get_menu(month_id, allow_unresolved=allow_unresolved, **session_kwargs)
        )
        if isinstance(payload, dict):
            payloads.append((month_id, payload))
    return payloads


def _collect_menu_items_for_week(
    week_id: str | None,
    facility_id: str | None = None,
    *, allow_unresolved: bool = False, session: Any = None,
) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    seen: set[tuple[str, str, str, str, str]] = set()
    session_kwargs = {"session": session} if session is not None else {}
    for _month_id, payload in _load_menu_payloads_for_week(week_id, facility_id, allow_unresolved=allow_unresolved, **session_kwargs):
        raw_items = payload.get("items")
        if not isinstance(raw_items, list):
            continue
        for item in raw_items:
            if not isinstance(item, dict):
                continue
            name = str(item.get("name") or "").strip()
            key = (
                name,
                str(item.get("daypart") or "").strip(),
                str(item.get("category") or "").strip(),
                str(item.get("diet_type") or "").strip(),
                str(item.get("facility_override") or "").strip(),
            )
            if not name or key in seen:
                continue
            seen.add(key)
            items.append(dict(item))
    return items


def _collect_menu_entries_for_week(
    week_id: str | None,
    facility_id: str | None = None,
    *, session: Any = None,
) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    seen: set[tuple[str, str, str, int, str]] = set()
    for month_id in _sheet_week_month_ids(week_id):
        raw_entries = menu_service.get_menu_entries_for_facility(month_id, facility_id, session=session) if session is not None else menu_service.get_menu_entries_for_facility(month_id, facility_id)
        for entry in raw_entries:
            if not isinstance(entry, dict):
                continue
            menu_date = str(entry.get("menu_date") or "").strip()
            daypart = str(entry.get("daypart") or "").strip()
            menu_name = str(entry.get("name") or "").strip()
            slot_index_raw = entry.get("slot_index")
            try:
                slot_index = int(slot_index_raw) if slot_index_raw is not None else -1
            except Exception:
                slot_index = -1
            diet_type = str(entry.get("diet_type") or "").strip()
            dedupe_key = (menu_date, daypart, _normalize_menu_text(menu_name), slot_index, diet_type)
            if not menu_name or dedupe_key in seen:
                continue
            seen.add(dedupe_key)
            entries.append(dict(entry))
    month_id, start_date, end_date = _parse_sheet_week_value(week_id)
    if not month_id or not isinstance(start_date, date) or not isinstance(end_date, date):
        return entries
    filtered: list[dict[str, Any]] = []
    for entry in entries:
        menu_date = _normalize_entry_date(entry.get("menu_date"))
        if isinstance(menu_date, date) and start_date <= menu_date <= end_date:
            filtered.append(entry)
    return filtered


def _build_position_menu_entries(week_id: str, facility_id: str | None = None, *, session: Any = None) -> list[dict]:
    month_ids = _sheet_week_month_ids(week_id)
    if not month_ids:
        return []
    variants_by_physical_slot: dict[tuple[str, str, int], dict[str, dict]] = {}
    order_index = 0
    for month_id in month_ids:
        raw_entries = menu_service.get_menu_entries_for_facility(month_id, facility_id, session=session) if session is not None else menu_service.get_menu_entries_for_facility(month_id, facility_id)
        if not isinstance(raw_entries, list):
            continue
        for raw in raw_entries:
            if not isinstance(raw, dict):
                continue
            menu_name = str(raw.get("name") or "").strip()
            if not menu_name:
                raise ValueError("physical_menu_variant_name_required")
            menu_date = _normalize_entry_date(raw.get("menu_date"))
            daypart_key = _normalize_daypart_key(raw.get("daypart"))
            slot_index_raw = raw.get("slot_index")
            if type(slot_index_raw) is not int or slot_index_raw < 0:
                raise ValueError("physical_menu_slot_identity_required")
            slot_index = slot_index_raw
            physical_key = (
                menu_date.isoformat() if isinstance(menu_date, date) else "",
                daypart_key,
                slot_index,
            )
            hakodate_physical_menu_row_service.physical_row_key_from_entry({"menu_date": menu_date, "daypart_key": daypart_key, "slot_index": slot_index})
            payload = {
                **deepcopy(raw),
                "menu_name": menu_name,
                "menu_date": menu_date,
                "daypart_key": daypart_key,
                "category": str(raw.get("category") or "").strip() or None,
                "slot_index": slot_index,
                "order": order_index,
            }
            diet = menu_service.normalize_diet_type(raw.get("diet_type"))
            if not isinstance(diet, str) or not diet:
                raise ValueError("physical_menu_diet_identity_required")
            payload["diet_type"] = diet
            variants = variants_by_physical_slot.setdefault(physical_key, {})
            if diet in variants:
                raise ValueError("physical_menu_row_duplicate")
            variants[diet] = payload
            order_index += 1
    entries: list[dict] = []
    for variants in variants_by_physical_slot.values():
        regular = variants.get("regular")
        if regular is None:
            continue
        # Logical diet variants never create a physical slot or replace its name.
        physical_entry = deepcopy(regular)
        if len(variants) > 1:
            physical_entry["diet_variants"] = deepcopy(variants)
        entries.append(physical_entry)
    entries.sort(
        key=lambda item: (
            item.get("menu_date") or date.min,
            _daypart_sort_components(item.get("daypart_key"))[0],
            _daypart_sort_components(item.get("daypart_key"))[1],
            int(item.get("slot_index") or 0),
            int(item.get("order") or 0),
        )
    )
    return _clip_entries_to_sheet_week_range(entries, week_id)


def _build_position_menu_entries_safe(week_id: str, facility_id: str | None = None, *, session: Any = None) -> list[dict]:
    if session is not None:
        return _build_position_menu_entries(week_id, facility_id, session=session)
    return _build_position_menu_entries(week_id, facility_id)


def _source_uses_weekly_menu_shell(source: str | None) -> bool:
    return str(source or "").strip() in {
        "weekly_menu",
        "weekly_menu+ocr_payload",
        "weekly_menu+payload_row",
        "weekly_menu_skeleton",
        "weekly_menu_blocked",
        "hakodate_weekly_menu_template",
        "forced_weekly_menu",
    }


def _resolve_sheet_payload_for_menu_entries(payload: dict[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(payload, dict):
        return None
    edited = payload.get("_edited_ocr")
    if isinstance(edited, dict):
        latest = _select_edited_sheet_revision(payload)
        llm_review = latest.get("llm_review") if isinstance(latest, dict) else None
        output_payload = llm_review.get("output_payload") if isinstance(llm_review, dict) else None
        if isinstance(output_payload, dict):
            return output_payload
        raw_output = edited.get("raw_output") if latest is not None else None
        if isinstance(raw_output, dict):
            return raw_output
    raw_output = payload.get("raw_output")
    if isinstance(raw_output, dict):
        return raw_output
    return payload


def _extract_entry_date_from_sheet_cell(value: object, received_at: datetime, *, date_policy: dict | None = None, explicit_week: str | None = None) -> date | None:
    return parse_date_string(value.isoformat() if isinstance(value, date) else value,
        received_at, policy=date_policy, explicit_week=explicit_week)


def _build_position_menu_entries_from_ocr_payload(
    *,
    payload: dict[str, Any] | None,
    template: dict[str, Any],
    received_at: datetime,
    explicit_week: str | None = None,
) -> list[dict]:
    explicit_week = require_explicit_ingest_week(explicit_week)
    def _fallback_structured_entries() -> list[dict]:
        return _build_position_menu_entries_from_structured_tables(
            payload=source_payload,
            template=template,
            received_at=received_at,
            explicit_week=explicit_week,
        )

    source_payload = _resolve_sheet_payload_for_menu_entries(payload)
    if not isinstance(source_payload, dict):
        return []
    sheet_rows = _extract_sheet_rows_from_payload_uncanonicalized(source_payload, template)
    if not sheet_rows:
        return _fallback_structured_entries()
    fields = _row_fields_from_template(template)
    if not fields:
        return []
    header = _sheet_header_from_template(fields, template)
    helper_semantics = _resolve_helper_column_semantics(fields=fields, header=header)
    slot_label_idx = next(
        (idx for idx, semantic in helper_semantics.items() if semantic == "slot_label"),
        None,
    )
    row_classification = fax_extractor.classify_structured_projection_rows(
        rows=sheet_rows,
        fields=fields,
    )
    if not bool(row_classification.get("accepted")):
        return _fallback_structured_entries()
    row_kinds = [
        str(item or "").strip()
        for item in (row_classification.get("row_kinds") or [])
    ]

    date_idx = next(
        (idx for idx, field in enumerate(fields) if _normalize_sheet_text(field).lower().startswith("date")),
        None,
    )
    daypart_idx = next(
        (idx for idx, field in enumerate(fields) if _normalize_sheet_text(field).lower() in {"daypart", "meal", "time"}),
        None,
    )
    menu_idx = next(
        (
            idx
            for idx, field in enumerate(fields)
            if _normalize_sheet_text(field).lower() in {"menu", "menuname", "menu_name"}
        ),
        None,
    )
    if menu_idx is None:
        return []

    large_cell_mode = bool(template.get("large_cell_mode", False))
    fill_forward_roles = set(template.get("fill_forward_roles") or [])
    if large_cell_mode:
        fill_forward_roles.update({"date", "daypart"})
    fill_forward_roles.discard("menu_name")
    fill_missing_date_with_hint = bool(template.get("fill_missing_date_with_hint", False))
    if "fill_missing_date_with_first_seen" in template:
        fill_missing_date_with_first_seen = bool(template.get("fill_missing_date_with_first_seen"))
    else:
        fill_missing_date_with_first_seen = large_cell_mode

    date_candidates = _collect_sheet_dates_from_payload(source_payload, received_at, template, explicit_week=explicit_week)
    default_date = min(date_candidates) if date_candidates else None
    first_date_in_table: date | None = None
    carry_forward: dict[str, Any] = {role: None for role in fill_forward_roles}
    carry_forward_daypart_date: date | None = None
    raw_entries: list[dict[str, Any]] = []

    for row_idx, row in enumerate(sheet_rows):
        row_kind = row_kinds[row_idx] if row_idx < len(row_kinds) else "menu_row"
        row_values = list(row) if isinstance(row, list) else []
        raw_date = row_values[date_idx] if date_idx is not None and date_idx < len(row_values) else ""
        raw_daypart = (
            row_values[daypart_idx] if daypart_idx is not None and daypart_idx < len(row_values) else ""
        )
        raw_menu_name = row_values[menu_idx] if menu_idx < len(row_values) else ""
        raw_slot_label = (
            row_values[slot_label_idx]
            if isinstance(slot_label_idx, int) and slot_label_idx < len(row_values)
            else ""
        )
        menu_name = str(raw_menu_name or "").strip()
        menu_date = _extract_entry_date_from_sheet_cell(raw_date, received_at, explicit_week=explicit_week)
        raw_daypart_token = str(raw_daypart or "").strip()
        daypart = _canonical_daypart_key(raw_daypart_token) or None

        base = {
            "date": menu_date,
            "daypart": daypart or None,
            "menu_name": menu_name or None,
        }
        current_row_date = base.get("date") if isinstance(base.get("date"), date) else None
        if (
            "daypart" in fill_forward_roles
            and isinstance(current_row_date, date)
            and isinstance(carry_forward_daypart_date, date)
            and current_row_date != carry_forward_daypart_date
        ):
            carry_forward["daypart"] = None
        for role in fill_forward_roles:
            if role not in base:
                continue
            value = base.get(role)
            if role == "daypart" and raw_daypart_token:
                if value:
                    carry_forward[role] = value
                    carry_forward_daypart_date = current_row_date
                continue
            if value:
                carry_forward[role] = value
                if role == "daypart":
                    carry_forward_daypart_date = current_row_date
            else:
                base[role] = carry_forward.get(role)

        if isinstance(base.get("date"), date) and first_date_in_table is None:
            first_date_in_table = base.get("date")
        if base.get("date") is None and fill_missing_date_with_hint and default_date is not None:
            base["date"] = default_date
        if base.get("date") is None and first_date_in_table is not None and fill_missing_date_with_first_seen:
            base["date"] = first_date_in_table

        if row_kind != "menu_row":
            continue
        if not base.get("menu_name"):
            continue
        raw_entries.append(
            {
                "menu_name": str(base.get("menu_name") or "").strip(),
                "menu_date": base.get("date") if isinstance(base.get("date"), date) else None,
                "daypart_key": _canonical_daypart_key(base.get("daypart")),
                "raw_daypart_token": raw_daypart_token,
                "category": normalize_aux_semantic_display_value(raw_slot_label, "slot_label") or None,
                "slot_index": row_idx,
                "order": row_idx,
                "source_order": row_idx,
            }
        )

    if not raw_entries:
        return []

    entries = [dict(item) for item in raw_entries]

    structured_tables = fax_extractor._collect_structured_tables(source_payload)
    structured_daypart_blocks: dict[int, tuple[int, str]] = {}
    if structured_tables and daypart_idx is not None:
        header_rows_raw = template.get("header_rows", 0)
        try:
            template_header_rows = max(0, int(header_rows_raw))
        except Exception:
            template_header_rows = 0
        block_counter = 0
        for table_payload in structured_tables:
            if not isinstance(table_payload, dict):
                continue
            raw_rows = table_payload.get("rows")
            inferred_header_rows = 0
            if isinstance(raw_rows, list) and len(raw_rows) >= len(sheet_rows):
                inferred_header_rows = max(0, len(raw_rows) - len(sheet_rows))
            header_rows = max(template_header_rows, inferred_header_rows)
            raw_cells = table_payload.get("cells")
            if not isinstance(raw_cells, list) or not raw_cells:
                continue
            for raw_cell in raw_cells:
                if not isinstance(raw_cell, dict):
                    continue
                try:
                    col_index = int(raw_cell.get("col_index"))
                    row_index = int(raw_cell.get("row_index"))
                except Exception:
                    continue
                if col_index != daypart_idx or row_index < header_rows:
                    continue
                try:
                    row_span = max(1, int(raw_cell.get("row_span") or 1))
                except Exception:
                    row_span = 1
                raw_token = str(raw_cell.get("text") or "").strip()
                start = row_index - header_rows
                for offset in range(row_span):
                    structured_daypart_blocks[start + offset] = (block_counter, raw_token)
                block_counter += 1
            if structured_daypart_blocks:
                break

    by_date: dict[date | None, list[int]] = {}
    for idx, entry in enumerate(entries):
        by_date.setdefault(entry.get("menu_date"), []).append(idx)

    for indexes in by_date.values():
        if not indexes:
            continue
        if not structured_daypart_blocks:
            last_valid = ""
            for idx in indexes:
                daypart_key = _canonical_daypart_key(entries[idx].get("daypart_key"))
                if daypart_key:
                    entries[idx]["daypart_key"] = daypart_key
                    last_valid = daypart_key
                elif last_valid:
                    entries[idx]["daypart_key"] = last_valid
                else:
                    entries[idx]["daypart_key"] = ""

            next_valid = ""
            for idx in reversed(indexes):
                daypart_key = _canonical_daypart_key(entries[idx].get("daypart_key"))
                if daypart_key:
                    next_valid = daypart_key
                elif next_valid:
                    entries[idx]["daypart_key"] = next_valid
            if not all(bool(_canonical_daypart_key(entries[idx].get("daypart_key"))) for idx in indexes):
                chosen_sequence = _choose_canonical_daypart_sequence(
                    supported_by_block={
                        position: supported
                        for position, supported in (
                            (
                                position,
                                _canonical_daypart_key(entries[idx].get("daypart_key")),
                            )
                            for position, idx in enumerate(indexes)
                        )
                        if supported
                    },
                    block_count=len(indexes),
                )
                for position, idx in enumerate(indexes):
                    if _canonical_daypart_key(entries[idx].get("daypart_key")):
                        continue
                    if position < len(chosen_sequence):
                        entries[idx]["daypart_key"] = chosen_sequence[position]
            continue
        block_indexes: dict[int, int] = {}
        blocks: list[dict[str, Any]] = []
        current_block_key: object | None = None
        for idx in indexes:
            entry = entries[idx]
            source_order = int(entry.get("source_order") or 0)
            structured_block = structured_daypart_blocks.get(source_order)
            if structured_block is not None:
                block_key: object = ("structured", structured_block[0])
                raw_token = structured_block[1]
            else:
                raw_token = str(entry.get("raw_daypart_token") or "").strip()
                block_key = ("raw", raw_token) if raw_token else ("raw-empty", idx)
            block_idx = block_indexes.get(block_key)
            if block_idx is None:
                block_idx = len(blocks)
                block_indexes[block_key] = block_idx
                blocks.append(
                    {
                        "raw_token": raw_token,
                        "entry_indexes": [idx],
                    }
                )
            else:
                blocks[block_idx].setdefault("entry_indexes", []).append(idx)

        supported_by_block = {
            block_idx: supported
            for block_idx, block in enumerate(blocks)
            for supported in [_canonical_daypart_key(block.get("raw_token"))]
            if supported
        }
        chosen_sequence = _choose_canonical_daypart_sequence(
            supported_by_block=supported_by_block,
            block_count=len(blocks),
        )
        for block_idx, block in enumerate(blocks):
            assigned_daypart = supported_by_block.get(block_idx) or (
                chosen_sequence[block_idx] if block_idx < len(chosen_sequence) else ""
            )
            if not assigned_daypart:
                continue
            for entry_idx in block.get("entry_indexes") or []:
                entries[entry_idx]["daypart_key"] = assigned_daypart

    return entries


def _looks_like_structural_menu_text(value: object) -> bool:
    text = str(value or "").strip()
    if not text:
        return False
    collapsed = re.sub(r"\s+", "", text)
    if len(collapsed) < 3:
        return False
    if _canonical_daypart_key(text):
        return False
    if collapsed in {"日付", "区分", "献立", "メニュー", "menu", "備考", "備考欄"}:
        return False
    if re.fullmatch(r"品[×xX*＊]\d+", collapsed):
        return False
    if re.fullmatch(r"\d{1,4}(?:[/-]\d{1,2}){0,2}", collapsed):
        return False
    if re.fullmatch(r"[A-Za-z]{1,3}\d*", collapsed):
        return False
    if re.fullmatch(r"[#＃$＄¥￥@＠%％&＆*＊+\-ー_~〜0-9０-９主副高品第朝昼夕タ月火水木金土日曜()（）]+", collapsed):
        return False
    return bool(re.search(r"[A-Za-z一-龯ぁ-んァ-ヶ]", text))


def _build_position_menu_entries_from_structured_tables(
    *,
    payload: dict[str, Any] | None,
    template: dict[str, Any],
    received_at: datetime,
    explicit_week: str | None = None,
) -> list[dict]:
    explicit_week = require_explicit_ingest_week(explicit_week)
    if not isinstance(payload, dict):
        return []
    fields = _row_fields_from_template(template)
    quantity_pairs = _parse_resolved_column_mapping_pairs(payload, fields) if fields else []
    quantity_source_indexes = [source_col_index for source_col_index, _field in quantity_pairs if source_col_index >= 0]
    structural_limit = min(quantity_source_indexes) if quantity_source_indexes else None
    tables = _collect_structured_tables_from_payload(payload)
    if not tables:
        return []

    default_dates = _collect_sheet_dates_from_payload(payload, received_at, template, explicit_week=explicit_week)
    default_date = min(default_dates) if default_dates else None
    entries: list[dict[str, Any]] = []
    seen_identities: set[tuple[str, str, str]] = set()

    for table_payload in tables:
        if not isinstance(table_payload, dict):
            continue
        matrix = None
        raw_rows = table_payload.get("rows")
        if isinstance(raw_rows, list) and raw_rows:
            matrix = fax_extractor._normalize_table_matrix_rows(raw_rows)
        if matrix is None:
            raw_cells = table_payload.get("cells")
            if isinstance(raw_cells, list) and raw_cells:
                matrix = fax_extractor._matrix_from_structured_cells(
                    raw_cells,
                    row_count_hint=table_payload.get("row_count")
                    if isinstance(table_payload.get("row_count"), int)
                    else table_payload.get("n_row"),
                    col_count_hint=table_payload.get("col_count")
                    if isinstance(table_payload.get("col_count"), int)
                    else table_payload.get("n_col"),
                )
        if not matrix:
            continue

        current_date = default_date
        carry_daypart = ""
        for row_idx, row in enumerate(fax_extractor._normalize_table_matrix_rows(matrix)):
            if not isinstance(row, list):
                continue
            limit = structural_limit if isinstance(structural_limit, int) and structural_limit > 0 else len(row)
            structural_cells = [_field_value_to_str(cell).strip() for cell in row[:limit]]
            if not any(structural_cells):
                continue

            row_date: date | None = None
            row_daypart = ""
            remaining: list[str] = []
            for cell_index, cell in enumerate(structural_cells):
                if not cell:
                    continue
                is_date_field = cell_index < len(fields) and fields[cell_index].startswith("date")
                if row_date is None and is_date_field:
                    parsed_date = _extract_entry_date_from_sheet_cell(cell, received_at, explicit_week=explicit_week)
                    if parsed_date:
                        row_date = parsed_date
                        continue
                if not row_daypart:
                    normalized_daypart = _canonical_daypart_key(cell)
                    if normalized_daypart:
                        row_daypart = normalized_daypart
                        continue
                remaining.append(cell)

            if row_date is not None:
                current_date = row_date
            effective_date = row_date or current_date
            if row_daypart:
                carry_daypart = row_daypart
            effective_daypart = row_daypart or carry_daypart
            menu_name = next((cell for cell in reversed(remaining) if _looks_like_structural_menu_text(cell)), "")
            slot_label = next(
                (
                    normalized
                    for cell in remaining
                    for normalized in [normalize_aux_semantic_display_value(cell, "slot_label")]
                    if normalized and cell != menu_name
                ),
                "",
            )
            if not isinstance(effective_date, date) or not effective_daypart or not menu_name:
                continue

            identity = (
                effective_date.isoformat(),
                effective_daypart,
                _normalize_menu_text(menu_name),
            )
            if identity in seen_identities:
                continue
            seen_identities.add(identity)
            entries.append(
                {
                    "menu_name": menu_name,
                    "menu_date": effective_date,
                    "daypart_key": effective_daypart,
                    "category": slot_label or None,
                    "slot_index": 0,
                    "order": len(entries),
                    "source_order": row_idx,
                    "source_row_index": row_idx,
                    "source": "ocr_table_reconstructed",
                }
            )
    return entries


def _merge_weekly_menu_entries_with_ocr_tail(
    weekly_entries: list[dict[str, Any]] | None,
    ocr_entries: list[dict[str, Any]] | None,
) -> list[dict[str, Any]]:
    base_entries = [dict(item) for item in (weekly_entries or []) if isinstance(item, dict)]
    if not base_entries:
        return [dict(item) for item in (ocr_entries or []) if isinstance(item, dict)]
    return base_entries


def _overlay_payload_dayparts_onto_sheet_rows(
    *,
    rows: list[dict[str, Any]] | None,
    fields: list[str] | None,
    payload_rows: list[list[str]] | None,
) -> tuple[list[dict[str, Any]], int]:
    if not rows or not fields or not payload_rows:
        return [dict(item) for item in (rows or []) if isinstance(item, dict)], 0
    date_idx, daypart_idx, _menu_idx, _quantity_indexes = _resolve_structural_row_field_indexes(fields)
    if date_idx is None or daypart_idx is None:
        return [dict(item) for item in (rows or []) if isinstance(item, dict)], 0

    cloned_rows = [dict(item) for item in rows if isinstance(item, dict)]
    row_groups: dict[str, list[int]] = {}
    for idx, row in enumerate(cloned_rows):
        values = row.get("values") if isinstance(row.get("values"), list) else []
        date_key = _normalize_sheet_date_key(values[date_idx] if date_idx < len(values) else "")
        if not date_key:
            continue
        row_groups.setdefault(date_key, []).append(idx)

    payload_groups: dict[str, list[str]] = {}
    current_payload_date_key = ""
    for row in payload_rows:
        if not isinstance(row, list):
            continue
        date_key = _normalize_sheet_date_key(row[date_idx] if date_idx < len(row) else "")
        if date_key:
            current_payload_date_key = date_key
        elif current_payload_date_key:
            date_key = current_payload_date_key
        if not date_key:
            continue
        payload_groups.setdefault(date_key, []).append(
            _canonical_daypart_key(row[daypart_idx] if daypart_idx < len(row) else "")
        )

    overlaid = 0
    for date_key, row_indexes in row_groups.items():
        candidate_dayparts = payload_groups.get(date_key) or []
        if len(candidate_dayparts) != len(row_indexes):
            continue
        if not any(candidate_dayparts):
            continue
        existing_dayparts = []
        for row_idx in row_indexes:
            values = cloned_rows[row_idx].get("values") if isinstance(cloned_rows[row_idx].get("values"), list) else []
            existing_dayparts.append(
                _canonical_daypart_key(values[daypart_idx] if daypart_idx < len(values) else "")
            )
        existing_supported = {item for item in existing_dayparts if item}
        candidate_supported = {item for item in candidate_dayparts if item}
        if len(existing_supported) > 1:
            continue
        if len(candidate_supported) <= len(existing_supported):
            continue
        for position, row_idx in enumerate(row_indexes):
            next_daypart = candidate_dayparts[position]
            if not next_daypart:
                continue
            values = list(cloned_rows[row_idx].get("values") or [])
            while len(values) <= daypart_idx:
                values.append("")
            if values[daypart_idx] == next_daypart:
                cloned_rows[row_idx]["values"] = values
                continue
            values[daypart_idx] = next_daypart
            cloned_rows[row_idx]["values"] = values
            overlaid += 1
    return cloned_rows, overlaid


def _build_sheet_menu_entries(
    *,
    order_id: str | None = None,
    week_id: str,
    facility_id: str | None,
    order_lines: list[dict[str, Any]] | None = None,
    ocr_payload: dict[str, Any] | None,
    template: dict[str, Any],
    received_at: datetime,
) -> tuple[list[dict], str]:
    entries = _build_position_menu_entries_safe(week_id, facility_id)
    if entries:
        return entries, "weekly_menu"
    return [], "menu_missing"


def _merge_missing_weekly_menu_entries_from_ocr_payload(
    *,
    entries: list[dict],
    week_id: str,
    payload: dict[str, Any] | None,
    template: dict[str, Any],
    received_at: datetime,
) -> list[dict]:
    normalized_entries = [dict(item) for item in entries if isinstance(item, dict)]
    if not normalized_entries or not isinstance(payload, dict):
        return normalized_entries

    payload_entries = _prefer_week_scoped_ocr_entries(
        _build_position_menu_entries_from_ocr_payload(
            payload=payload,
            template=template,
            received_at=received_at,
            explicit_week=require_explicit_ingest_week(week_id),
        ),
        week_id,
    )
    if not payload_entries:
        return normalized_entries

    weekly_dates = {
        item.get("menu_date")
        for item in normalized_entries
        if isinstance(item.get("menu_date"), date)
    }
    if not weekly_dates:
        return normalized_entries

    rescued_entries: list[dict] = []
    rescued_identities = {
        _sheet_row_identity(
            item.get("menu_date"),
            item.get("daypart_key"),
            item.get("menu_name"),
        )
        for item in normalized_entries
    }
    for item in payload_entries:
        menu_date = item.get("menu_date")
        if not isinstance(menu_date, date):
            continue
        if menu_date in weekly_dates:
            continue
        identity = _sheet_row_identity(
            item.get("menu_date"),
            item.get("daypart_key"),
            item.get("menu_name"),
        )
        if identity in rescued_identities:
            continue
        rescued_identities.add(identity)
        rescued_entries.append(dict(item))

    if not rescued_entries:
        return normalized_entries

    merged = normalized_entries + rescued_entries
    merged.sort(
        key=lambda item: (
            item.get("menu_date") or date.min,
            _daypart_sort_components(item.get("daypart_key"))[0],
            _daypart_sort_components(item.get("daypart_key"))[1],
            int(item.get("slot_index") or 0),
            int(item.get("source_order") or item.get("order") or 0),
        )
    )
    return merged


def _filter_position_menu_entries_by_dates(
    entries: list[dict],
    target_dates: set[date] | None,
    *,
    min_anchor_dates: int = 2,
) -> list[dict]:
    if not entries or not target_dates:
        return list(entries)
    normalized_dates = {item for item in target_dates if isinstance(item, date)}
    if not normalized_dates:
        return list(entries)

    entry_dates = {
        item.get("menu_date")
        for item in entries
        if isinstance(item, dict) and isinstance(item.get("menu_date"), date)
    }
    matched_dates = sorted(item for item in normalized_dates if item in entry_dates)
    if len(matched_dates) < max(1, int(min_anchor_dates)):
        # Single-date anchors are often OCR noise; keep original monthly scope.
        return list(entries)

    filtered = [
        item
        for item in entries
        if isinstance(item, dict)
        and isinstance(item.get("menu_date"), date)
        and item.get("menu_date") in set(matched_dates)
    ]
    if not filtered:
        return list(entries)

    min_date = matched_dates[0]
    max_date = matched_dates[-1]
    span_days = (max_date - min_date).days
    if 1 < span_days <= 10:
        range_filtered = [
            item
            for item in entries
            if isinstance(item, dict)
            and isinstance(item.get("menu_date"), date)
            and min_date <= item.get("menu_date") <= max_date
        ]
        if len(range_filtered) >= len(filtered):
            filtered = range_filtered
    return filtered


def _select_dominant_date_cluster(
    dates: set[date] | None,
    *,
    max_gap_days: int = 2,
    min_cluster_size: int = 3,
    min_cluster_share: float = 0.6,
) -> set[date]:
    normalized = sorted(item for item in (dates or set()) if isinstance(item, date))
    if len(normalized) <= 1:
        return set(normalized)

    clusters: list[list[date]] = []
    current: list[date] = []
    for item in normalized:
        if not current:
            current = [item]
            continue
        prev = current[-1]
        if (item - prev).days <= max(1, int(max_gap_days)):
            current.append(item)
        else:
            clusters.append(current)
            current = [item]
    if current:
        clusters.append(current)
    if len(clusters) <= 1:
        return set(normalized)

    best = max(clusters, key=lambda cluster: (len(cluster), cluster[-1]))
    if (
        len(best) >= max(1, int(min_cluster_size))
        and (len(best) / len(normalized)) >= float(min_cluster_share)
    ):
        return set(best)
    return set(normalized)


def _build_reparse_position_menu_entries(
    *,
    week_id: str | None,
    facility_id: str | None = None,
    lines: list[dict[str, Any]] | None,
    rows: list[list[Any]] | None,
    parsed_output: dict[str, Any] | None,
    existing_lines: list[dict[str, Any]] | None = None,
    extra_payload_dates: set[date] | None = None,
    received_at: datetime,
    template: dict[str, Any],
) -> list[dict]:
    week_id = require_explicit_ingest_week(week_id)
    if not isinstance(facility_id, str) or not facility_id.strip():
        raise ValueError("facility_unresolved")
    entries = _build_position_menu_entries_safe(week_id, facility_id)
    if not entries:
        raise ValueError("menu_entries_missing")
    return entries


def _collect_line_dates_for_position_scope(lines: list[dict[str, Any]] | None) -> set[date]:
    dates: set[date] = set()
    for line in lines or []:
        if not isinstance(line, dict):
            continue
        parsed = _parse_date_value(line.get("date"))
        if isinstance(parsed, date):
            dates.add(parsed)
    return dates


def _collect_source_row_indexes_for_position_scope(lines: list[dict[str, Any]] | None) -> list[int]:
    indexes: set[int] = set()
    for line in lines or []:
        if not isinstance(line, dict):
            continue
        source_idx_raw = line.get("source_row_index")
        try:
            source_idx = int(source_idx_raw) if source_idx_raw is not None else -1
        except Exception:
            source_idx = -1
        if source_idx >= 0:
            indexes.add(source_idx)
    return sorted(indexes)


def _expand_scoped_entries_for_source_row_span(
    *,
    entries: list[dict],
    scoped_entries: list[dict],
    lines: list[dict[str, Any]] | None,
    max_extension_rows: int = 32,
) -> list[dict]:
    if not entries or not scoped_entries:
        return list(scoped_entries)
    source_indexes = _collect_source_row_indexes_for_position_scope(lines)
    if not source_indexes:
        return list(scoped_entries)
    max_source_row_index = source_indexes[-1]
    if max_source_row_index < 0:
        return list(scoped_entries)
    needed_count = max_source_row_index + 1
    span_density = len(source_indexes) / max(needed_count, 1)
    min_span_density = min(
        _read_reparse_float_env(
            "OCR_REPARSE_SOURCE_ROW_SPAN_MIN_DENSITY",
            0.85,
            min_value=0.0,
        ),
        1.0,
    )
    if span_density < min_span_density:
        return list(scoped_entries)
    overflow_rows = needed_count - len(scoped_entries)
    if overflow_rows <= 0:
        return list(scoped_entries)
    if overflow_rows > max_extension_rows:
        return list(scoped_entries)

    first_entry = scoped_entries[0]
    start_idx: int | None = None
    for idx, item in enumerate(entries):
        if item is first_entry:
            start_idx = idx
            break
    if start_idx is None:
        try:
            start_idx = entries.index(first_entry)
        except ValueError:
            return list(scoped_entries)

    end_idx = start_idx + needed_count
    if end_idx > len(entries):
        return list(scoped_entries)
    return list(entries[start_idx:end_idx])


def _build_position_entries_for_lines(
    *,
    week_id: str | None,
    facility_id: str | None = None,
    lines: list[dict[str, Any]] | None,
    payload_dates: set[date] | None = None,
) -> list[dict]:
    if not week_id:
        return []
    entries = _build_position_menu_entries_safe(week_id, facility_id)
    if not entries:
        return []

    line_dates = _collect_line_dates_for_position_scope(lines)
    line_count = len([line for line in (lines or []) if isinstance(line, dict)])
    line_scope_suspicious = False
    if line_dates:
        if len(line_dates) == 1:
            anchor_date = next(iter(line_dates))
            anchor_row_count = sum(
                1
                for item in entries
                if isinstance(item, dict) and item.get("menu_date") == anchor_date
            )
            # If parsed lines are much larger than one-day menu slots, parsed date anchors
            # likely collapsed into a single day; prefer broader payload anchors.
            if anchor_row_count > 0 and line_count > anchor_row_count * 2:
                line_scope_suspicious = True
        # Line dates are parsed from user-edited/apply inputs and are reliable;
        # allow single-date anchors for strict week/day scope alignment.
        filtered = _filter_position_menu_entries_by_dates(
            entries,
            line_dates,
            min_anchor_dates=1,
        )
        if filtered and not (line_scope_suspicious and len(filtered) < len(entries)):
            return _expand_scoped_entries_for_source_row_span(
                entries=entries,
                scoped_entries=filtered,
                lines=lines,
            )

    if payload_dates:
        # A single payload anchor is still safer than month-wide index drift.
        filtered = _filter_position_menu_entries_by_dates(entries, payload_dates)
        if not filtered or len(filtered) == len(entries):
            filtered = _filter_position_menu_entries_by_dates(
                entries,
                payload_dates,
                min_anchor_dates=1,
            )
        if filtered:
            scoped_entries = list(filtered)
            if not line_scope_suspicious:
                scoped_entries = _expand_scoped_entries_for_source_row_span(
                    entries=entries,
                    scoped_entries=filtered,
                    lines=lines,
                )
            return scoped_entries
    return entries


def _resolve_llm_expected_row_count(
    *,
    menu_expected_row_count: int,
    fallback_expected_row_count: int = 0,
    pipeline_rows: list[list[str]] | None = None,
    observed_rows: list[list[str]] | None = None,
    anchor_date_count: int = 0,
) -> int:
    expected = int(menu_expected_row_count) if menu_expected_row_count and menu_expected_row_count > 0 else 0
    if expected <= 0:
        expected = (
            int(fallback_expected_row_count)
            if fallback_expected_row_count and fallback_expected_row_count > 0
            else 0
        )

    pipeline_count = len([row for row in (pipeline_rows or []) if isinstance(row, list)])
    observed_count = len([row for row in (observed_rows or []) if isinstance(row, list)])
    partial_anchor_max = _read_reparse_int_env(
        "OCR_REPARSE_PARTIAL_ANCHOR_MAX_ROWS",
        24,
        min_value=1,
    )
    partial_anchor_min_gap = _read_reparse_int_env(
        "OCR_REPARSE_PARTIAL_ANCHOR_MIN_GAP_ROWS",
        12,
        min_value=1,
    )
    if pipeline_count <= 0:
        if expected <= 0:
            return observed_count
        # If menu scope is clearly over-broad (for example month-wide 224 rows)
        # while observed rows are week-sized and no reliable pipeline rows exist,
        # use observed row count to avoid false row-coverage failures.
        if observed_count > 0 and expected >= observed_count * 3:
            return observed_count
        # Existing anchors can also be too narrow (for example stale 1-2 day
        # scope after a failed save). When observed OCR rows are significantly
        # larger than this small expectation, trust observed rows.
        if (
            observed_count > 0
            and expected <= partial_anchor_max
            and observed_count >= (expected + partial_anchor_min_gap)
        ):
            return observed_count
        return expected
    if expected <= 0:
        return pipeline_count

    # Existing persisted anchors can be partial (for example only 1-2 dates kept
    # after a previous failed reparse). In that case menu expectation becomes too
    # small and row-coverage gating misses obvious shortfalls. When pipeline rows
    # are significantly larger than this small expectation, trust observable rows.
    if (
        expected <= partial_anchor_max
        and pipeline_count >= (expected + partial_anchor_min_gap)
    ):
        return pipeline_count

    weak_anchor_max_dates = _read_reparse_int_env(
        "OCR_REPARSE_WEAK_ANCHOR_MAX_DATES",
        1,
        min_value=0,
    )
    weak_anchor_min_gap = _read_reparse_int_env(
        "OCR_REPARSE_WEAK_ANCHOR_MIN_GAP_ROWS",
        8,
        min_value=1,
    )
    weak_anchor_observed_delta = _read_reparse_int_env(
        "OCR_REPARSE_WEAK_ANCHOR_OBSERVED_DELTA_ROWS",
        3,
        min_value=0,
    )
    if (
        pipeline_count > 0
        and expected > pipeline_count
        and int(anchor_date_count) <= weak_anchor_max_dates
        and (expected - pipeline_count) >= weak_anchor_min_gap
    ):
        observed_is_close = (
            observed_count <= 0
            or abs(observed_count - pipeline_count) <= weak_anchor_observed_delta
        )
        if observed_is_close:
            return max(pipeline_count, observed_count)

    # When menu expectation is month-wide but OCR/pipeline rows are week-scoped,
    # avoid over-rejecting by preferring the observable pipeline row count.
    if expected >= pipeline_count * 2:
        return pipeline_count
    return expected


class LegacyPositionMappingDisabledError(RuntimeError):
    pass


class LegacyOcrEvidenceFallbackDisabledError(RuntimeError):
    pass


def _raise_legacy_position_mapping_disabled() -> None:
    raise LegacyPositionMappingDisabledError(
        "legacy source_row_index menu position mapping is disabled; "
        "saved semantic sheets must preserve their own date/daypart/menu values"
    )


def _apply_menu_position_mapping(
    lines: list[dict],
    week_id: str | None,
    *,
    facility_id: str | None = None,
    entries_override: list[dict] | None = None,
) -> tuple[list[dict], int]:
    _ = (lines, week_id, facility_id, entries_override)
    _raise_legacy_position_mapping_disabled()


def _sheet_week_month_ids(value: object) -> list[str]:
    return sheet_week_service.sheet_week_month_ids(value)
