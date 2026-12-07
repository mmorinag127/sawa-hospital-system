"""Identity implementation for menu_service."""
from .state import MonthlyMenuEntry
from .state import MonthlyMenuItem

from . import state as state
from .state import (
    _COUNT_UNIT_ALIASES,
    _CUT_UNIT_ALIASES,
    _DERIVED_GARNISH_ITEM_ID_PREFIX,
    _GRAM_UNIT_ALIASES,
    _INVALID_PATCH_VALUE,
    _MENU_ENTRY_DAYPART_SORT_ORDER,
    _REPAIRED_MENU_ITEM_ID_PREFIX,
    _normalize_menu_name,
    date,
    normalize_diet_type,
    or_,
    re,
    unicodedata,
)


def _menu_entry_sort_key(entry) -> tuple[str, int, int, str]:
    if isinstance(entry, dict):
        menu_date = str(entry.get("menu_date") or "")
        daypart = str(entry.get("daypart") or "")
        slot_index_raw = entry.get("slot_index")
        entry_id = str(entry.get("id") or "")
    else:
        menu_date_value = getattr(entry, "menu_date", None)
        menu_date = menu_date_value.isoformat() if isinstance(menu_date_value, date) else ""
        daypart = str(getattr(entry, "daypart", "") or "")
        slot_index_raw = getattr(entry, "slot_index", None)
        entry_id = str(getattr(entry, "id", "") or "")
    try:
        slot_index = int(slot_index_raw) if slot_index_raw is not None else 0
    except (TypeError, ValueError):
        slot_index = 0
    return (
        menu_date,
        _MENU_ENTRY_DAYPART_SORT_ORDER.get(daypart, 99),
        slot_index,
        entry_id,
    )



def _normalize_menu_match_key(value: str) -> str:
    normalized = _normalize_menu_name(value)
    if not normalized:
        return ""
    normalized = re.sub(r"添[)）]?[^\n]*$", "", normalized)
    normalized = normalized.replace("の", "")
    return normalized



def _monthly_item_identity_key(
    *,
    name: object,
    daypart: object = None,
    category: object = None,
    diet_type: object = None,
    facility_override: object = None,
) -> tuple[str, str, str, str, str]:
    return (
        str(name or "").strip(),
        str(_coerce_master_field_value("daypart", daypart) or "").strip(),
        str(category or "").strip(),
        str(normalize_diet_type(diet_type) or "").strip(),
        str(facility_override or "").strip(),
    )



def _monthly_item_identity_key_from_item(item: MonthlyMenuItem) -> tuple[str, str, str, str, str]:
    return _monthly_item_identity_key(
        name=item.name,
        daypart=item.daypart,
        category=item.category,
        diet_type=item.diet_type,
        facility_override=item.facility_override,
    )



def _monthly_item_identity_key_from_payload(payload: dict, facility_override: str | None = None) -> tuple[str, str, str, str, str]:
    return _monthly_item_identity_key(
        name=payload.get("name"),
        daypart=payload.get("daypart"),
        category=payload.get("category"),
        diet_type=payload.get("diet_type"),
        facility_override=facility_override,
    )



def _monthly_item_payload_preference(payload: dict) -> tuple[int, int, int, str]:
    return (
        1 if payload.get("menu_master_id") else 0,
        1 if not payload.get("master_resolution_mode") else 0,
        0 if str(payload.get("id") or "").startswith((_REPAIRED_MENU_ITEM_ID_PREFIX, _DERIVED_GARNISH_ITEM_ID_PREFIX)) else 1,
        str(payload.get("id") or ""),
    )



def _dedupe_monthly_item_payloads_by_identity(items: list[dict]) -> list[dict]:
    selected: dict[tuple[str, str, str, str, str], dict] = {}
    for item in items:
        key = _monthly_item_identity_key_from_payload(item, item.get("facility_override"))
        if not key[0]:
            continue
        current = selected.get(key)
        if current is None or _monthly_item_payload_preference(item) > _monthly_item_payload_preference(current):
            selected[key] = item
    return list(selected.values())



def _normalize_menu_payload_items(payload: dict | None) -> dict | None:
    if not payload:
        return payload
    items = payload.get("items")
    if not isinstance(items, list):
        return payload
    normalized = dict(payload)
    normalized["items"] = _dedupe_monthly_item_payloads_by_identity([dict(item) for item in items if isinstance(item, dict)])
    return normalized



def _monthly_item_identity_key_from_entry(entry: MonthlyMenuEntry) -> tuple[str, str, str, str, str]:
    return _monthly_item_identity_key(
        name=entry.name,
        daypart=entry.daypart,
        category=entry.category,
        diet_type=_monthly_entry_diet_identity(entry.diet_type),
        facility_override=entry.facility_override,
    )



def _monthly_entry_diet_identity(value: object) -> str | None:
    # Persisted monthly rows use a blank diet to encode regular meals.
    if value is None or (isinstance(value, str) and not value.strip()):
        return "regular"
    return normalize_diet_type(value)



def _monthly_entry_override_key(entry: MonthlyMenuEntry) -> tuple[object, object, int, str]:
    return (
        entry.menu_date,
        entry.daypart,
        int(entry.slot_index) if entry.slot_index is not None else -1,
        str(_monthly_entry_diet_identity(entry.diet_type) or "").strip(),
    )



def _monthly_entry_diet_filter(column, diet_type: object):
    normalized = _monthly_entry_diet_identity(diet_type)
    if not normalized:
        return column.in_([])
    if normalized == "regular":
        return or_(column.is_(None), column == "", column == "regular")
    return column == normalized



def _monthly_item_diet_filter(column, diet_type: object):
    normalized = normalize_diet_type(diet_type)
    return column == normalized if normalized else column.in_([])



def _normalize_temp_type(value: object) -> str | None:
    if _is_blank_value(value):
        return None
    text = unicodedata.normalize("NFKC", str(value)).strip()
    if not text:
        return None
    lowered = text.lower().replace(" ", "")
    compact = lowered.replace("・", "").replace("/", "").replace("-", "").replace("_", "")
    if compact in {"温冷", "hotcold", "coldhot"}:
        return None
    if "冷" in text and "温" not in text:
        return "cold"
    if "温" in text and "冷" not in text:
        return "hot"
    if lowered in {"cold", "chilled", "cool"}:
        return "cold"
    if lowered in {"hot", "warm"}:
        return "hot"
    return text



def _normalize_menu_unit_type(value: object) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    lowered = text.lower().replace(" ", "").replace("　", "")
    if lowered in _GRAM_UNIT_ALIASES or "グラム" in text:
        return "g"
    if "切" in text or "枚" in text or lowered in _CUT_UNIT_ALIASES:
        return "cut"
    if "個" in text or lowered in _COUNT_UNIT_ALIASES:
        return "count"
    return text



def _is_blank_value(value: object) -> bool:
    if value is None:
        return True
    if isinstance(value, str):
        return value.strip() == ""
    return False



def _coerce_float(value: object) -> float | None:
    if value is None:
        return None
    if isinstance(value, str) and value.strip() == "":
        return None
    try:
        return float(value)
    except Exception:
        return None



def _coerce_master_field_value(field: str, value: object) -> object:
    if field in {"qty_per_serving", "bag_max_qty"}:
        if value is None:
            return None
        if isinstance(value, str) and value.strip() == "":
            return None
        coerced = _coerce_float(value)
        if coerced is None:
            return _INVALID_PATCH_VALUE
        return coerced
    if field in {"unit_type", "bag_max_unit"}:
        return _normalize_menu_unit_type(value)
    if field == "condiments":
        if isinstance(value, list):
            return [str(item).strip() for item in value if str(item).strip()]
        if _is_blank_value(value):
            return []
        return [str(value).strip()]
    if field == "temp_type":
        return _normalize_temp_type(value)
    if field == "daypart":
        if _is_blank_value(value):
            return None
        text = str(value).strip()
        if not text:
            return None
        if "朝" in text:
            return "朝食"
        if "昼" in text:
            return "昼食"
        if "夕" in text or "夜" in text:
            return "夕食"
        lowered = text.lower()
        if "breakfast" in lowered or lowered == "morning":
            return "朝食"
        if "lunch" in lowered or lowered == "noon":
            return "昼食"
        if "dinner" in lowered or "supper" in lowered or lowered == "evening":
            return "夕食"
        return text
    if _is_blank_value(value):
        return None
    return str(value).strip() if isinstance(value, str) else value
