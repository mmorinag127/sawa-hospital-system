"""Parsing implementation for menu_service."""
from typing import TYPE_CHECKING
from .piece_bagging_policy import piece_menu_patch
if TYPE_CHECKING:
    import pandas as pd

from . import state as state
from .state import (
    BytesIO,
    Facility,
    FacilityConfig,
    HEADER_SKIP_TERMS,
    MEAL_SLOT_TERMS,
    SKIP_MENU_NAMES,
    _INVALID_PATCH_VALUE,
    _MASTER_FIELDS,
    _MENU_OVERRIDE_TAG_KEYS,
    _MENU_OVERRIDE_TAG_PREFIX,
    _TEMP_COLD_HINTS,
    _TEMP_HOT_HINTS,
    _normalize_menu_name,
    date,
    datetime,
    menu_rule_service,
    normalize_diet_type,
    re,
    session_scope,
)
from .identity import (
    _coerce_master_field_value,
    _is_blank_value,
    _normalize_temp_type,
)
from .schema import (
    ensure_menu_schema,
)


def parse_menu_date(value: object) -> date | None:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return date.fromisoformat(text[:10])
    except Exception:
        return None



def _resolve_menu_name_column(columns: list[str]) -> str:
    for candidate in ["menu", "メニュー", "品名", "商品名", "料理名", "献立"]:
        for col in columns:
            if candidate.lower() in col.lower():
                return col
    return columns[0] if columns else "menu"



def _infer_temp_type(menu_name: str | None) -> str | None:
    if not menu_name:
        return None
    text = str(menu_name)
    if any(token in text for token in _TEMP_COLD_HINTS):
        return "cold"
    if any(token in text for token in _TEMP_HOT_HINTS):
        return "hot"
    return None



def _infer_unit_type(menu_name: str | None) -> str | None:
    if not menu_name:
        return None
    text = str(menu_name)
    if "切" in text or "枚" in text:
        return "cut"
    if "個" in text:
        return "count"
    return "g"



def _normalize_override_tag(value: object) -> str | None:
    if value is None:
        return None
    text = str(value).strip().lower()
    if not text:
        return None
    if text.startswith(_MENU_OVERRIDE_TAG_PREFIX.lower()):
        text = text[len(_MENU_OVERRIDE_TAG_PREFIX) :].strip().lower()
    text = re.sub(r"\s+", "", text)
    if not text:
        return None
    return text



def _extract_menu_override_tags(config_json: object) -> list[str]:
    if not isinstance(config_json, dict):
        return []
    values: list[str] = []
    # `menu_override_tag` is for single tag fallback.
    single = config_json.get("menu_override_tag")
    if single is not None:
        tag = _normalize_override_tag(single)
        if tag:
            values.append(tag)
    for key in _MENU_OVERRIDE_TAG_KEYS:
        raw = config_json.get(key)
        if raw is None:
            continue
        if isinstance(raw, str):
            parts = [part.strip() for part in re.split(r"[,\n\r\t ]+", raw) if part.strip()]
        elif isinstance(raw, list):
            parts = [str(part).strip() for part in raw if str(part).strip()]
        else:
            continue
        for part in parts:
            tag = _normalize_override_tag(part)
            if tag:
                values.append(tag)
    seen: set[str] = set()
    result: list[str] = []
    for value in values:
        if value in seen:
            continue
        seen.add(value)
        result.append(value)
    return result



def _resolve_override_scope_ids(session, facility_id: str | None) -> list[str]:
    if not facility_id:
        return []
    scope_ids: list[str] = [facility_id]
    config = session.get(FacilityConfig, facility_id)
    tags = _extract_menu_override_tags(config.config_json if config else None)
    for tag in tags:
        scope_ids.append(f"{_MENU_OVERRIDE_TAG_PREFIX}{tag}")
    seen: set[str] = set()
    resolved: list[str] = []
    for item in scope_ids:
        value = (item or "").strip()
        if not value or value in seen:
            continue
        seen.add(value)
        resolved.append(value)
    return resolved



def _normalize_scope_override(value: object) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    if text.upper().startswith(_MENU_OVERRIDE_TAG_PREFIX):
        normalized_tag = _normalize_override_tag(text)
        return f"{_MENU_OVERRIDE_TAG_PREFIX}{normalized_tag}" if normalized_tag else None
    return text



def resolve_menu_upload_scope(scope_type: str | None, scope_value: str | None) -> str | None:
    normalized_type = str(scope_type or "base").strip().lower() or "base"
    raw_value = str(scope_value or "").strip()
    if normalized_type == "base":
        return None
    if normalized_type == "facility":
        if not raw_value:
            raise ValueError("facility scope requires a facility code")
        return _normalize_scope_override(raw_value)
    if normalized_type == "tag":
        if not raw_value:
            raise ValueError("tag scope requires a tag name")
        normalized_tag = _normalize_override_tag(raw_value)
        if not normalized_tag:
            raise ValueError("tag scope requires a tag name")
        return f"{_MENU_OVERRIDE_TAG_PREFIX}{normalized_tag}"
    raise ValueError("scope_type must be one of: base, facility, tag")



def list_menu_scope_options() -> dict[str, list[dict]]:
    ensure_menu_schema()
    with session_scope() as session:
        facilities = (
            session.query(Facility)
            .order_by(Facility.name.asc(), Facility.id.asc())
            .all()
        )
        facility_payload = [
            {
                "id": str(facility.id or ""),
                "name": str(facility.name or ""),
            }
            for facility in facilities
            if str(facility.id or "").strip() and str(facility.name or "").strip()
        ]

        configs = session.query(FacilityConfig).all()
        facilities_by_id = {str(facility.id or ""): facility for facility in facilities}
        tag_to_facilities: dict[str, list[dict[str, str]]] = {}
        for config in configs:
            facility_id = str(config.facility_id or "").strip()
            if not facility_id:
                continue
            facility = facilities_by_id.get(facility_id)
            facility_name = str(getattr(facility, "name", "") or "").strip()
            for tag in _extract_menu_override_tags(config.config_json):
                tag_to_facilities.setdefault(tag, []).append(
                    {
                        "id": facility_id,
                        "name": facility_name or facility_id,
                    }
                )

        tag_payload: list[dict[str, object]] = []
        for tag in sorted(tag_to_facilities.keys()):
            linked = sorted(
                tag_to_facilities.get(tag, []),
                key=lambda item: (str(item.get("name") or ""), str(item.get("id") or "")),
            )
            facility_names = [str(item.get("name") or "") for item in linked if str(item.get("name") or "").strip()]
            facility_ids = [str(item.get("id") or "") for item in linked if str(item.get("id") or "").strip()]
            tag_payload.append(
                {
                    "value": tag,
                    "scope_override": f"{_MENU_OVERRIDE_TAG_PREFIX}{tag}",
                    "facility_ids": facility_ids,
                    "facility_names": facility_names,
                    "facility_count": len(facility_ids),
                }
            )

        return {
            "facilities": facility_payload,
            "tags": tag_payload,
        }



def _normalize_cell_value(value: object) -> str:
    if value is None:
        return ""
    text = str(value).strip()
    if not text or text.lower() == "nan":
        return ""
    return text



def _normalize_menu_value(value: object) -> str:
    if isinstance(value, (int, float)) and float(value) == 0.0:
        return ""
    text = _normalize_cell_value(value)
    if not text:
        return ""
    compact = text.replace("．", ".")
    if compact in {"0", "０", "0.0", "0.00"}:
        return ""
    try:
        if float(compact) == 0.0:
            return ""
    except Exception:
        pass
    return text



def _is_skip_menu_name(value: str) -> bool:
    normalized = value.replace(" ", "").replace("　", "")
    return normalized in SKIP_MENU_NAMES



def _extract_month_from_text(value: str) -> tuple[int, int] | None:
    if not value:
        return None
    match = re.search(r"(\d{4})\s*年\s*(\d{1,2})\s*月", value)
    if not match:
        return None
    year = int(match.group(1))
    month = int(match.group(2))
    return year, month



def _parse_month_id(month_id: str | None) -> tuple[int, int] | None:
    if not month_id:
        return None
    match = re.match(r"(\d{4})-(\d{2})", month_id)
    if not match:
        return None
    return int(match.group(1)), int(match.group(2))



def _month_id_from_date(value: date | None) -> str | None:
    if not isinstance(value, date):
        return None
    return f"{value.year:04d}-{value.month:02d}"



def _parse_day_number(value: object) -> int | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    if text.isdigit():
        number = int(text)
        return number if 1 <= number <= 31 else None
    try:
        number = int(float(text))
        return number if 1 <= number <= 31 else None
    except Exception:
        return None



def _find_weekday_columns(rows: list[list[str]]) -> list[int] | None:
    weekdays = ["日", "月", "火", "水", "木", "金", "土"]
    for row in rows:
        positions: dict[str, int] = {}
        for idx, value in enumerate(row):
            cell = value.strip()
            if cell in weekdays and cell not in positions:
                positions[cell] = idx
        if len(positions) >= 5:
            try:
                return [positions[name] for name in weekdays]
            except KeyError:
                continue
    return None



def _row_has_tokens(row: list[str], tokens: tuple[str, ...]) -> bool:
    for value in row:
        if any(token in value for token in tokens):
            return True
    return False



def _is_monthly_menu_date_row(row: list[str], weekday_cols: list[int], day_numbers: list[int | None]) -> bool:
    date_count = sum(1 for number in day_numbers if number is not None)
    if date_count >= 3:
        return True
    if date_count == 0:
        return False
    weekday_col_set = set(weekday_cols)
    for col_idx, value in enumerate(row):
        text = str(value or "").strip()
        if not text:
            continue
        if col_idx not in weekday_col_set:
            return False
        weekday_pos = weekday_cols.index(col_idx)
        if day_numbers[weekday_pos] is None:
            return False
    return True



def _match_menu_pattern(menu_name: str, pattern: str, match_type: str | None) -> bool:
    if not pattern:
        return False
    if match_type == "regex":
        try:
            return re.search(pattern, menu_name) is not None
        except re.error:
            return False
    normalized_menu = _normalize_menu_name(menu_name)
    normalized_pattern = _normalize_menu_name(pattern)
    if match_type == "exact":
        return normalized_menu == normalized_pattern
    return normalized_pattern in normalized_menu



def _rule_applies_to_item(rule: dict, item: dict) -> bool:
    if rule.get("rule_type") not in {"global", "menu"}:
        return False
    if rule.get("rule_type") == "menu":
        if not _match_menu_pattern(
            item.get("name") or "",
            rule.get("menu_pattern") or "",
            rule.get("match_type"),
        ):
            return False
    if rule.get("daypart") and rule.get("daypart") != item.get("daypart"):
        return False
    if rule.get("category") and rule.get("category") != item.get("category"):
        return False
    if rule.get("diet_type") and rule.get("diet_type") != item.get("diet_type"):
        return False
    return True



def _apply_rules_to_items(items: list[dict]) -> list[dict]:
    rules = menu_rule_service.list_active_rules()
    return _apply_rule_payloads_to_items(items, rules)



def _apply_rule_payloads_to_items(items: list[dict], rules: list[dict]) -> list[dict]:
    type_weight = {"global": 100, "menu": 200}
    enriched: list[dict] = []
    for item in items:
        updated = dict(item)
        explicit_fields = set(_extract_master_patch(item, _MASTER_FIELDS))
        suggestion = piece_menu_patch(item.get("name"), item.get("category"), item.get("unit_type"), item.get("qty_per_serving"))
        for field, value in suggestion.items():
            if field not in explicit_fields:
                updated[field] = value
        if rules:
            matches = [rule for rule in rules if _rule_applies_to_item(rule, item)]
            if matches:
                selected = max(
                    matches,
                    key=lambda rule: type_weight.get(rule.get("rule_type"), 0)
                    + int(rule.get("priority") or 0),
                )
                if not updated.get("unit_type") and selected.get("unit_type"):
                    updated["unit_type"] = selected.get("unit_type")
                if updated.get("qty_per_serving") is None and selected.get("qty_per_serving") is not None:
                    updated["qty_per_serving"] = selected.get("qty_per_serving")
                if not updated.get("temp_type") and selected.get("temp_type"):
                    updated["temp_type"] = _normalize_temp_type(selected.get("temp_type"))
        updated["temp_type"] = _normalize_temp_type(updated.get("temp_type"))
        if not updated.get("unit_type"):
            updated["unit_type"] = _infer_unit_type(updated.get("name"))
        if not updated.get("temp_type"):
            updated["temp_type"] = _infer_temp_type(updated.get("name"))
        updated["_inferred_master_fields"] = sorted(
            set(_extract_master_patch(updated, _MASTER_FIELDS)) - explicit_fields
        )
        enriched.append(updated)
    return enriched



def _monthly_item_patch_from_source(meta: dict) -> dict:
    inferred = set(meta.get("_inferred_master_fields", []))
    return {field: value for field, value in _extract_master_patch(meta, _MASTER_FIELDS).items() if field not in inferred}



def _parse_monthly_menu(
    file_bytes: bytes,
    filename: str,
    sheet_name: str | None,
    month_id_hint: str | None,
) -> tuple[date | None, str | None, list[dict], list[dict]]:
    import pandas as pd

    if filename.lower().endswith(".csv"):
        raise ValueError("monthly menu parser does not support csv")
    raw = pd.read_excel(BytesIO(file_bytes), sheet_name=sheet_name, header=None)
    if isinstance(raw, dict):
        if not raw:
            raise ValueError("menu file is empty")
        if len(raw) != 1:
            raise ValueError("select an explicit menu sheet; multiple source sheets are present")
        df = next(iter(raw.values()))
    else:
        df = raw
    if df.empty:
        raise ValueError("menu file is empty")
    rows: list[list[str]] = [
        [_normalize_cell_value(cell) for cell in row]
        for row in df.fillna("").values.tolist()
    ]
    month_start = None
    diet_type = None
    for row in rows[:20]:
        for value in row:
            if not value:
                continue
            if diet_type is None and "献立種類" in value:
                diet_type = normalize_diet_type(value)
            if month_start is None:
                parsed = _extract_month_from_text(value)
                if parsed:
                    month_start = date(parsed[0], parsed[1], 1)
        if month_start and diet_type:
            break
    if month_start is None:
        parsed_hint = _parse_month_id(month_id_hint)
        if parsed_hint:
            month_start = date(parsed_hint[0], parsed_hint[1], 1)
    weekday_cols = _find_weekday_columns(rows)
    if not weekday_cols:
        raise ValueError("weekday columns not found")

    entries: list[dict] = []
    item_meta: dict[tuple[str, str, str, str], dict] = {}
    current_dates: dict[int, date] = {}
    current_daypart: str | None = None
    slot_index = -1
    nutrition_tokens = ("エネルギー", "ｴﾈﾙｷﾞｰ", "脂質", "食塩")
    daypart_tokens = ("朝食", "昼食", "夕食")
    category_map = {
        "朝食": ["主食", "主菜", "副菜"],
        "昼食": ["主食", "主菜", "副菜", "副菜"],
        "夕食": ["主食", "主菜", "副菜", "副菜"],
    }
    for row_idx, row in enumerate(rows):
        day_numbers = [(_parse_day_number(row[col]) if col < len(row) else None) for col in weekday_cols]
        if _is_monthly_menu_date_row(row, weekday_cols, day_numbers):
            current_dates = {}
            for col_idx, day_num in zip(weekday_cols, day_numbers):
                if day_num is None or month_start is None:
                    continue
                current_dates[col_idx] = date(month_start.year, month_start.month, day_num)
            current_daypart = None
            slot_index = -1
            continue

        if not current_dates:
            continue
        if _row_has_tokens(row, nutrition_tokens):
            current_daypart = None
            slot_index = -1
            continue

        detected_daypart = None
        for token in daypart_tokens:
            if any(token in cell for cell in row if cell):
                detected_daypart = token
                break
        if detected_daypart:
            current_daypart = detected_daypart
            slot_index = 0
        elif current_daypart:
            slot_index += 1
        else:
            continue

        categories = category_map.get(current_daypart, [])
        category = categories[slot_index] if slot_index < len(categories) else None
        for col_idx, menu_date in current_dates.items():
            if col_idx >= len(row):
                continue
            name = _normalize_menu_value(row[col_idx])
            if not name or _is_skip_menu_name(name):
                continue
            entries.append(
                {
                    "menu_date": menu_date,
                    "daypart": current_daypart,
                    "name": name,
                    "category": category,
                    "diet_type": diet_type,
                    "slot_index": slot_index,
                }
            )
            item_key = (
                name,
                str(current_daypart or ""),
                str(category or ""),
                str(diet_type or ""),
            )
            meta = item_meta.setdefault(
                item_key,
                {
                    "name": name,
                    "daypart": current_daypart,
                    "category": category,
                    "diet_type": diet_type,
                    "count": 0,
                },
            )
            meta["count"] += 1

    items: list[dict] = []
    for (_name, _daypart, _category, _diet_type), meta in item_meta.items():
        name = str(meta.get("name") or "").strip()
        if _is_skip_menu_name(name):
            continue
        item_payload = {"name": name}
        if meta.get("daypart"):
            item_payload["daypart"] = meta.get("daypart")
        if meta.get("category"):
            item_payload["category"] = meta.get("category")
        if meta.get("diet_type"):
            item_payload["diet_type"] = meta.get("diet_type")
        items.append(item_payload)

    return month_start, diet_type, items, entries



def _is_date_value(value: str) -> bool:
    if not value:
        return False
    if value.isdigit() and len(value) in {6, 7, 8}:
        return True
    if "/" in value or "-" in value:
        parts = value.replace("-", "/").split("/")
        if all(part.isdigit() for part in parts if part):
            return True
    return False



def _is_meal_slot_value(value: str) -> bool:
    if not value:
        return False
    normalized = value.replace(" ", "")
    if normalized in MEAL_SLOT_TERMS:
        return True
    return False



def _is_menu_category_value(value: str) -> bool:
    if not value:
        return False
    normalized = value.replace(" ", "")
    if any(token in normalized for token in ("副菜", "主菜", "添え", "副①", "副②", "主Ａ", "主A")):
        return True
    return False



def _find_product_name_columns(columns: list[str]) -> list[str]:
    matches: list[str] = []
    for col in columns:
        header = str(col)
        if any(token in header for token in ("商品名", "品名", "料理名", "献立")):
            matches.append(col)
    return matches



def _extract_master_patch(
    payload: dict,
    fields: tuple[str, ...] = _MASTER_FIELDS,
    *,
    allow_null: bool = False,
) -> dict[str, object]:
    patch: dict[str, object] = {}
    for field in fields:
        if field not in payload:
            continue
        value = _coerce_master_field_value(field, payload.get(field))
        if value is _INVALID_PATCH_VALUE:
            continue
        if value is None and not allow_null:
            continue
        patch[field] = value
    return patch



def _infer_menu_name_column(df: "pd.DataFrame") -> str | None:
    if df.empty:
        return None
    best_col = None
    best_score = -1
    for col in df.columns:
        header = str(col).strip()
        header_lower = header.lower()
        if any(term in header for term in HEADER_SKIP_TERMS) or any(
            term in header_lower for term in HEADER_SKIP_TERMS
        ):
            continue
        series = df[col]
        values = [_normalize_menu_value(v) for v in series]
        values = [v for v in values if v]
        if not values:
            continue
        meaningful = [
            v
            for v in values
            if not _is_meal_slot_value(v) and not _is_date_value(v) and not _is_menu_category_value(v)
        ]
        if not meaningful:
            continue
        unique_count = len(set(meaningful))
        score = unique_count
        if score > best_score:
            best_col = col
            best_score = score
    return str(best_col) if best_col is not None else None



def _load_menu_frame(
    file_bytes: bytes,
    filename: str,
    sheet_name: str | None,
    header: int | None = 0,
) -> "pd.DataFrame":
    import pandas as pd

    if filename.lower().endswith(".csv"):
        return pd.read_csv(BytesIO(file_bytes), header=header)
    if sheet_name:
        return pd.read_excel(BytesIO(file_bytes), sheet_name=sheet_name, header=header)
    xls = pd.ExcelFile(BytesIO(file_bytes))
    if "メニュー" in xls.sheet_names:
        return xls.parse("メニュー", header=header)
    return xls.parse(xls.sheet_names[0], header=header)



def _has_known_header(columns: list[str]) -> bool:
    tokens = ("menu", "メニュー", "品名", "商品名", "料理名", "献立")
    for col in columns:
        if any(token.lower() in col.lower() for token in tokens):
            return True
    return False



def _is_header_like_value(value: str) -> bool:
    if not value:
        return False
    normalized = value.replace(" ", "")
    if any(term in normalized for term in HEADER_SKIP_TERMS):
        return True
    if any(token in normalized for token in ("発注", "連絡表", "施設名", "締切", "ご記入", "禁食", "備考", "変更", "※")):
        return True
    return False



def _is_non_menu_value(value: str) -> bool:
    if not value:
        return True
    if _is_date_value(value) or _is_meal_slot_value(value) or _is_menu_category_value(value):
        return True
    if _is_header_like_value(value):
        return True
    return False



def _extract_menu_names(file_bytes: bytes, filename: str, sheet_name: str | None) -> list[str]:
    try:
        df = _load_menu_frame(file_bytes, filename, sheet_name)
    except Exception as exc:  # noqa: BLE001
        raise ValueError("invalid menu file") from exc
    if df.empty or not df.columns.tolist():
        raise ValueError("menu file is empty")
    columns = [str(c) for c in df.columns]
    if not _has_known_header(columns) and any(col.lower().startswith("unnamed") for col in columns):
        df = _load_menu_frame(file_bytes, filename, sheet_name, header=None)
        header_row = None
        for idx, row in df.iterrows():
            values = [str(v) for v in row.tolist() if not _is_blank_value(v)]
            if any("献立" in value or "メニュー" in value or "商品名" in value or "品名" in value for value in values):
                header_row = idx
                break
        if header_row is not None:
            header_values = [str(v).strip() for v in df.iloc[header_row].tolist()]
            df = df.iloc[header_row + 1 :].copy()
            df.columns = header_values
            columns = [str(c) for c in df.columns]
    product_cols = _find_product_name_columns(columns)
    if product_cols:
        names: list[str] = []
        seen: set[str] = set()
        for _, row in df.iterrows():
            for col in product_cols:
                name = _normalize_menu_value(row.get(col, ""))
                if not name or _is_non_menu_value(name) or _is_skip_menu_name(name) or name in seen:
                    continue
                seen.add(name)
                names.append(name)
        if names:
            return names
    name_col = _resolve_menu_name_column(columns)
    if name_col:
        series = df[name_col] if name_col in df.columns else None
        if series is not None:
            values = [_normalize_menu_value(v) for v in series]
            values = [v for v in values if v]
            if values:
                meal_slots = sum(1 for v in values if _is_meal_slot_value(v))
                category_slots = sum(1 for v in values if _is_menu_category_value(v))
                if meal_slots / len(values) >= 0.6 or category_slots / len(values) >= 0.6:
                    inferred = _infer_menu_name_column(df)
                    if inferred:
                        name_col = inferred
    if not name_col:
        name_col = _infer_menu_name_column(df) or (columns[0] if columns else "menu")
    names: list[str] = []
    seen: set[str] = set()
    for _, row in df.iterrows():
        name = _normalize_menu_value(row.get(name_col, ""))
        if not name or _is_non_menu_value(name) or _is_skip_menu_name(name) or name in seen:
            continue
        seen.add(name)
        names.append(name)
    if not names:
        raise ValueError("no menu items found")
    return names
