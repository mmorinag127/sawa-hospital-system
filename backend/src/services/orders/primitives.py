"""Shared normalization, identity, and snapshot helpers."""

from src.staging_data import order_runtime_setting as _runtime_setting
from typing import Any
import re
import unicodedata
from uuid import uuid4
from datetime import date, datetime, timezone
from src.models.order import Order
from src.services import fax_extractor
from src.services import ocr_sheet_revision_service
from src.services import sheet_week_service


def _parse_sheet_week_value(value: object) -> tuple[str | None, date | None, date | None]:
    return sheet_week_service.parse_sheet_week_value(value)


def _normalize_sheet_week_value(value: object) -> str | None:
    return sheet_week_service.normalize_sheet_week_value(value)


def _coerce_auto_week_value_to_calendar(value: object) -> str | None:
    return sheet_week_service.coerce_to_calendar_week_value(value)


def _preserve_explicit_auto_week_for_order(order: Order | dict[str, Any] | None) -> bool:
    if isinstance(order, dict):
        message_id = order.get("message_id")
    else:
        message_id = getattr(order, "message_id", None)
    return _is_split_page_ingest_message(str(message_id or "").strip() or None)


def _normalize_auto_week_value_for_order(order: Order | dict[str, Any] | None, value: object) -> str | None:
    normalized = _normalize_sheet_week_value(value)
    if not normalized:
        return None
    if _preserve_explicit_auto_week_for_order(order):
        return normalized
    return _coerce_auto_week_value_to_calendar(normalized) or normalized


def _normalize_sheet_week_candidate(value: object) -> str | None:
    normalized_week = _normalize_sheet_week_value(value)
    if normalized_week and "@" in normalized_week:
        return normalized_week
    return _to_sheet_month_id(value) or str(value or "").strip() or None


def _resolve_system_managed_order_week_code(
    order: Order | dict[str, Any] | None,
    proposed_week_code: object,
) -> str | None:
    if isinstance(order, dict):
        current_week_code = order.get("week_code")
    else:
        current_week_code = getattr(order, "week_code", None)
    current_week_value = _normalize_sheet_week_candidate(current_week_code)
    proposed_week_value = _normalize_sheet_week_candidate(proposed_week_code)
    current_explicit_week = _normalize_sheet_week_value(current_week_value)
    if current_explicit_week and "@" in current_explicit_week:
        return current_explicit_week
    return proposed_week_value or current_week_value


def _apply_system_managed_order_week_code(
    order: Order,
    proposed_week_code: object,
) -> str | None:
    resolved_week_code = _resolve_system_managed_order_week_code(order, proposed_week_code)
    if resolved_week_code and str(order.week_code or "").strip() != resolved_week_code:
        order.week_code = resolved_week_code
    return resolved_week_code


def _format_sheet_week_label(value: object) -> str:
    return sheet_week_service.format_sheet_week_label(value)


def _week_sheet_name_from_week_value(value: object) -> str | None:
    _month_id, start_date, end_date = _parse_sheet_week_value(value)
    if not isinstance(start_date, date) or not isinstance(end_date, date):
        return None
    return f"{start_date.month}月{start_date.day}日～{end_date.month}月{end_date.day}日"


def _clip_entries_to_sheet_week_range(entries: list[dict[str, Any]], week_value: object) -> list[dict[str, Any]]:
    month_id, start_date, end_date = _parse_sheet_week_value(week_value)
    if not month_id or not isinstance(start_date, date) or not isinstance(end_date, date):
        return entries
    clipped: list[dict[str, Any]] = []
    for entry in entries:
        menu_date = _normalize_entry_date(entry.get("menu_date"))
        if not isinstance(menu_date, date):
            continue
        if start_date <= menu_date <= end_date:
            clipped.append(entry)
    return clipped


def _prefer_week_scoped_ocr_entries(
    entries: list[dict[str, Any]] | None,
    week_value: object,
) -> list[dict[str, Any]]:
    normalized_entries = [dict(item) for item in (entries or []) if isinstance(item, dict)]
    if not normalized_entries:
        return []
    clipped_entries = _clip_entries_to_sheet_week_range(normalized_entries, week_value)
    if clipped_entries:
        return clipped_entries
    return normalized_entries


def _make_order_id() -> str:
    return f"ORD{uuid4().hex[:8]}"


def _make_line_id() -> str:
    return f"OLN{uuid4().hex[:10]}"


_MENU_TRANSLATION = str.maketrans(
    "０１２３４５６７８９ＡＢＣＤＥＦＧＨＩＪＫＬＭＮＯＰＱＲＳＴＵＶＷＸＹＺａｂｃｄｅｆｇｈｉｊｋｌｍｎｏｐｑｒｓｔｕｖｗｘｙｚ",
    "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz",
)


def _normalize_menu_text(text: str) -> str:
    normalized = text.translate(_MENU_TRANSLATION)
    normalized = unicodedata.normalize("NFKC", normalized)
    normalized = re.sub(r"\s+", "", normalized)
    normalized = normalized.replace("・", "").replace("／", "/")
    return normalized.strip().lower()


def _normalize_daypart_key(value: object) -> str:
    if value is None:
        return ""
    text = str(value).strip()
    if not text:
        return ""
    normalized = _normalize_sheet_text(text)
    if not normalized:
        return ""
    lowered = normalized.lower()
    if "breakfast" in lowered or lowered == "morning":
        return "朝"
    if "lunch" in lowered or lowered == "noon":
        return "昼"
    if "dinner" in lowered or "supper" in lowered or lowered in {"evening", "night"}:
        return "夕"
    if "朝" in normalized:
        return "朝"
    if "昼" in normalized:
        return "昼"
    if "夕" in normalized or "夜" in normalized:
        return "夕"
    return normalized


def _canonical_daypart_key(value: object) -> str:
    if value is None:
        return ""
    normalized = _normalize_sheet_text(value)
    if not normalized:
        return ""
    lowered = normalized.lower()
    if lowered in {"朝", "朝食", "breakfast", "morning"}:
        return "朝"
    if lowered in {"昼", "昼食", "lunch", "noon"}:
        return "昼"
    if lowered in {"夕", "夕食", "夜", "夜食", "dinner", "supper", "evening", "night"}:
        return "夕"
    return ""


_DAYPART_SORT_ORDER = {"朝": 0, "昼": 1, "夕": 2}


def _daypart_sort_components(value: object) -> tuple[int, str]:
    normalized = _normalize_daypart_key(value)
    if not normalized:
        return 99, ""
    return _DAYPART_SORT_ORDER.get(normalized, 50), normalized


def _normalize_entry_date(value: object) -> date | None:
    import pandas as pd

    if isinstance(value, date):
        try:
            if pd.isna(value):
                return None
        except Exception:
            pass
        return value
    if not value:
        return None
    try:
        parsed = date.fromisoformat(str(value))
        try:
            if pd.isna(parsed):
                return None
        except Exception:
            pass
        return parsed
    except Exception:
        try:
            parsed = pd.to_datetime(value)
            if pd.isna(parsed):
                return None
            parsed_date = parsed.date()
            if pd.isna(parsed_date):
                return None
            return parsed_date
        except Exception:
            return None


def _build_canonical_menu_key(
    *,
    menu_date: object,
    daypart: object,
    menu_name: object,
) -> tuple[str, str, str] | None:
    parsed_date = _parse_date_value(menu_date)
    daypart_key = _normalize_daypart_key(daypart)
    menu_raw = str(menu_name or "").strip()
    menu_key = _normalize_menu_text(menu_raw) if menu_raw else ""
    if not isinstance(parsed_date, date) or not daypart_key or not menu_key:
        return None
    return parsed_date.isoformat(), daypart_key, menu_key


def _parse_strict_numeric_cell(value: object) -> float | None:
    text = str(value or "").translate(_MENU_TRANSLATION)
    cleaned = re.sub(r"[\s　]+", "", text)
    cleaned = cleaned.replace(",", "").strip("()[]（）")
    if not cleaned:
        return None
    if not re.fullmatch(r"-?\d+(?:\.\d+)?", cleaned):
        return None
    try:
        parsed = float(cleaned)
    except ValueError:
        return None
    if not float(parsed).is_integer():
        return None
    return _coerce_sheet_quantity_upper_bound(parsed)


def _read_sheet_quantity_max_abs() -> float:
    try:
        max_abs = float(_runtime_setting("OCR_SHEET_MAX_QTY", "999"))
    except Exception:
        max_abs = 999.0
    if max_abs <= 0:
        return 0.0
    return max_abs


def _coerce_sheet_quantity_upper_bound(value: float | int | None) -> float | None:
    if value is None:
        return None
    try:
        parsed = float(value)
    except Exception:
        return None
    if parsed < 0:
        return None
    if not float(parsed).is_integer():
        return None
    current = int(round(parsed))
    max_abs = _read_sheet_quantity_max_abs()
    if max_abs > 0 and current > max_abs:
        return None
    return float(current)


def _read_reparse_float_env(name: str, default: float, *, min_value: float | None = None) -> float:
    raw = str(_runtime_setting(name, str(default))).strip()
    try:
        value = float(raw)
    except Exception:
        value = float(default)
    if min_value is not None and value < min_value:
        value = float(min_value)
    return value


def _read_reparse_int_env(name: str, default: int, *, min_value: int | None = None) -> int:
    raw = str(_runtime_setting(name, str(default))).strip()
    try:
        value = int(raw)
    except Exception:
        value = int(default)
    if min_value is not None and value < min_value:
        value = int(min_value)
    return value


def _read_reparse_bool_env(name: str, default: bool) -> bool:
    raw = str(_runtime_setting(name, "1" if default else "0")).strip().lower()
    if raw in {"1", "true", "yes", "on"}:
        return True
    if raw in {"0", "false", "no", "off"}:
        return False
    return bool(default)


def _coerce_usage_int(value: object) -> int:
    try:
        parsed = int(value)
    except Exception:
        return 0
    return parsed if parsed > 0 else 0


def _parse_date_value(value):
    import pandas as pd

    if value is None:
        return None
    if isinstance(value, date):
        try:
            if pd.isna(value):
                return None
        except Exception:
            pass
        return value
    try:
        parsed = pd.to_datetime(value)
        if pd.isna(parsed):
            return None
        parsed_date = parsed.date()
        if pd.isna(parsed_date):
            return None
        return parsed_date
    except Exception:
        return None


def _normalize_received_at(value):
    if hasattr(value, "isoformat"):
        return value
    import pandas as pd

    try:
        return pd.to_datetime(value)
    except Exception:
        return pd.Timestamp.utcnow()


def _is_split_page_ingest_message(message_id: str | None) -> bool:
    token = str(message_id or "").strip()
    return ":split:" in token


def _is_blank_menu_value(value: object) -> bool:
    if value is None:
        return True
    if isinstance(value, str):
        return value.strip() == ""
    return False


def _explicit_sheet_date_parts(value: str) -> tuple[int | None, int, int, int | None] | None:
    text = re.sub(r"\s+", "", value.translate(_SHEET_TRANSLATION))
    text = re.sub(r"(?<=\d)[年月]", "/", text)
    text = re.sub(r"(?<=\d)日", "", text)
    match = re.fullmatch(
        r"(?:(\d{4})[/-])?(\d{1,2})[/-](\d{1,2})(?:[（(]([月火水木金土日])(?:曜(?:日)?)?[）)])?", text,
    )
    if match is None:
        return None
    year, month, day, weekday = match.groups()
    year = int(year) if year else None
    month, day = int(month), int(day)
    weekday = "月火水木金土日".index(weekday) if weekday is not None else None
    if year is not None:
        try:
            explicit_date = date(year, month, day)
        except ValueError:
            return None
        if weekday is not None and explicit_date.weekday() != weekday:
            return None
    return year, month, day, weekday


def _normalize_bag_summary_date(value: object) -> str:
    normalized = _normalize_entry_date(value)
    if isinstance(normalized, date):
        return normalized.isoformat()
    return str(value or "").strip()


def _draft_fields_look_generic(fields: object) -> bool:
    if not isinstance(fields, list) or not fields:
        return False
    normalized = [str(field or "").strip() for field in fields if str(field or "").strip()]
    if not normalized:
        return False
    return all(re.fullmatch(r"col\d+", token) for token in normalized)


def _parse_iso_datetime_value(value: object) -> datetime | None:
    if isinstance(value, datetime):
        return value
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return datetime.fromisoformat(text)
    except Exception:
        return None


def _coerce_table_cell(value: object) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "1" if value else "0"
    if isinstance(value, (int, float)):
        if float(value).is_integer():
            return str(int(value))
        return str(value)
    return str(value)


def _normalize_header_token(value: str) -> str:
    from src.services.template_field_schema_service import normalize_ocr_header_token
    return normalize_ocr_header_token(value)


def _select_field(candidates: list[str], fields: set[str]) -> str | None:
    for candidate in candidates:
        if candidate in fields:
            return candidate
    return None


def _field_from_header(header: str, fields: set[str]) -> str | None:
    token = _normalize_header_token(header)
    if "備考" in token or "remarks" in token or "note" in token:
        return _select_field(["remarks", "note"], fields)
    if "献立" in token or "メニュー" in token or "menu" in token:
        return _select_field(["menu", "menu_name"], fields)
    if "日付" in token or token.startswith("日"):
        return _select_field(["date_mmdd", "date"], fields)
    if "区分" in token or "時間帯" in token:
        return _select_field(["daypart"], fields)
    if ("袋" in token or "bag" in token) and (
        "常食" in token or "regular" in token or "通常" in token or "常" in token
    ):
        return _select_field(["qty.regular_bag_x", "regular_bag_x"], fields)
    if "常食" in token or "regular" in token or "常" in token:
        if "3回" in token or "3回目" in token:
            return _select_field(["qty.change_2_x", "change_2_x"], fields)
        if "2回" in token or "2回目" in token:
            return _select_field(["qty.change_1_x", "change_1_x"], fields)
        if "1回" in token or "1回目" in token:
            return _select_field(["qty.regular_x", "regular_x"], fields)
        if "2f" in token:
            return _select_field(["qty.regular_2f", "regular_2f", "qty.regular_x", "regular_x"], fields)
        if "3f" in token:
            return _select_field(["qty.regular_3f", "regular_3f", "qty.regular_x", "regular_x"], fields)
        return _select_field(
            [
                "qty.regular_x",
                "regular_x",
                "qty.regular_2f",
                "regular_2f",
                "qty.regular_3f",
                "regular_3f",
            ],
            fields,
        )
    if "軟菜" in token or "soft" in token or "軟" in token:
        if "2f" in token:
            return _select_field(["qty.soft_2f", "soft_2f", "qty.soft_x", "soft_x"], fields)
        if "3f" in token:
            return _select_field(["qty.soft_3f", "soft_3f", "qty.soft_x", "soft_x"], fields)
        return _select_field(
            ["qty.soft_x", "soft_x", "qty.soft_2f", "soft_2f", "qty.soft_3f", "soft_3f"],
            fields,
        )
    if "ミキサ" in token or "mixer" in token or "ミキ" in token:
        if "2f" in token:
            return _select_field(["qty.mixer_2f", "mixer_2f", "qty.mixer_x", "mixer_x"], fields)
        if "3f" in token:
            return _select_field(["qty.mixer_3f", "mixer_3f", "qty.mixer_x", "mixer_x"], fields)
        return _select_field(
            [
                "qty.mixer_x",
                "mixer_x",
                "qty.mixer_2f",
                "mixer_2f",
                "qty.mixer_3f",
                "mixer_3f",
            ],
            fields,
        )
    if "職員" in token or "staff" in token:
        return _select_field(["qty.staff_x", "staff_x"], fields)
    if "お茶" in token or "tea" in token:
        return _select_field(["qty.tea_x", "tea_x"], fields)
    if "事業" in token or "business" in token:
        return _select_field(["qty.business_x", "business_x"], fields)
    if "通所" in token or "daycare" in token:
        return _select_field(["qty.daycare_x", "daycare_x"], fields)
    if "揚げ物禁" in header or "揚物禁" in header or "nofried" in token:
        return _select_field(["qty.no_fried_x", "no_fried_x"], fields)
    if "糖尿" in token or "diabetes" in token:
        return _select_field(["qty.diabetes_x", "diabetes_x", "qty.糖尿_x", "糖尿_x"], fields)
    if "妊娠" in token or "pregnancy" in token:
        return _select_field(["qty.pregnancy_x", "pregnancy_x"], fields)
    if ("ごま" in token or "ゴマ" in header or "sesame" in token) and (
        "アレル" in header or "allergy" in token
    ):
        return _select_field(["qty.sesame_allergy_x", "sesame_allergy_x"], fields)
    if (
        ("肉" in token or "meat" in token)
        and ("卵" in token or "玉子" in token or "egg" in token)
        and ("魚" in token or "鯖" in token or "さば" in token or "fish" in token)
    ) or "肉卵魚禁" in header:
        return _select_field(["qty.forbidden_other_x", "forbidden_other_x"], fields)
    if ("禁" in token and "肉" in token) or "nomeat" in token:
        return _select_field(
            ["qty.no_meat_x", "no_meat_x", "qty.no_meat_2f", "no_meat_2f", "qty.no_meat_3f", "no_meat_3f"],
            fields,
        )
    if ("禁" in token and "魚" in token) or "nofish" in token:
        return _select_field(
            ["qty.no_fish_x", "no_fish_x", "qty.no_fish_2f", "no_fish_2f", "qty.no_fish_3f", "no_fish_3f"],
            fields,
        )
    if "変更1" in header or "change1" in token:
        return _select_field(["qty.change_1_x", "change_1_x"], fields)
    if "変更2" in header or "change2" in token:
        return _select_field(["qty.change_2_x", "change_2_x"], fields)
    if token in {"-", "placeholder"}:
        return _select_field(["qty.placeholder_x", "placeholder_x"], fields)
    return None


def _get_row_fields(template: dict[str, Any]) -> list[str]:
    return fax_extractor._get_row_fields(template)


_SHEET_TRANSLATION = str.maketrans(
    {
        "０": "0",
        "１": "1",
        "２": "2",
        "３": "3",
        "４": "4",
        "５": "5",
        "６": "6",
        "７": "7",
        "８": "8",
        "９": "9",
        "ｆ": "f",
        "Ｆ": "f",
    }
)


def _normalize_sheet_text(value: object) -> str:
    if value is None:
        return ""
    text = str(value).strip()
    if not text:
        return ""
    text = text.translate(_SHEET_TRANSLATION)
    text = re.sub(r"[\s　]+", "", text)
    return text


def _normalize_sheet_date_key(value: object) -> str:
    text = _field_value_to_str(value).strip()
    if not text:
        return ""
    normalized = text.translate(_SHEET_TRANSLATION)
    full = re.search(r"(\d{4})[/-](\d{1,2})[/-](\d{1,2})", normalized)
    if full:
        month = int(full.group(2))
        day = int(full.group(3))
        return f"{month:02d}/{day:02d}"
    mmdd = re.search(r"(\d{1,2})[/-](\d{1,2})", normalized)
    if mmdd:
        month = int(mmdd.group(1))
        day = int(mmdd.group(2))
        return f"{month:02d}/{day:02d}"
    return ""


def _normalize_sheet_diet(value: object) -> str | None:
    token = _normalize_sheet_text(value).lower()
    if not token:
        return None
    if ("袋" in token or "bag" in token) and (
        "regular" in token or "常食" in token or "通常" in token or "常" in token
    ):
        return "regular_bag"
    if "regular" in token or "常食" in token or "通常" in token:
        return "regular"
    if "soft" in token or "軟菜" in token or "やわ" in token:
        return "soft"
    if "mixer" in token or "ミキサ" in token:
        return "mixer"
    if "daycare" in token or "通所" in token:
        return "daycare"
    if "staff" in token or "職員" in token:
        return "staff"
    if "nofried" in token or "揚げ物禁" in str(value or "") or "揚物禁" in str(value or ""):
        return "no_fried"
    if "tea" in token or "お茶" in token:
        return "tea"
    if "business" in token or "事業" in token:
        return "business"
    if "diabetes" in token or "糖尿" in token:
        return "diabetes"
    if "pregnancy" in token or "妊娠" in token:
        return "pregnancy"
    if ("ごま" in token or "ゴマ" in str(value or "") or "sesame" in token) and (
        "アレル" in str(value or "") or "allergy" in token
    ):
        return "sesame_allergy"
    if (
        ("肉" in token or "meat" in token)
        and ("卵" in token or "玉子" in token or "egg" in token)
        and ("魚" in token or "鯖" in token or "さば" in token or "fish" in token)
    ) or "肉卵魚禁" in str(value or ""):
        return "forbidden_other"
    if "nomeat" in token or ("禁" in token and "肉" in token):
        return "no_meat"
    if "nofish" in token or ("禁" in token and "魚" in token):
        return "no_fish"
    if "change1" in token or "変更1" in str(value or ""):
        return "change_1"
    if "change2" in token or "変更2" in str(value or ""):
        return "change_2"
    if token in {"-", "placeholder"}:
        return "placeholder"
    return token


def _normalize_sheet_area(value: object) -> str | None:
    token = _normalize_sheet_text(value).lower()
    if not token:
        return "X"
    if token in {"花", "hana"}:
        return "2F"
    if token in {"月", "tsuki"}:
        return "3F"
    if re.fullmatch(r"\d+", token):
        return f"{token}F"
    match = re.search(r"(\d)(?:f|階)", token)
    if match:
        return f"{match.group(1)}F"
    return token.upper()


def _quantity_meta_from_field(field: str) -> tuple[str | None, str | None]:
    token = _normalize_sheet_text(field).lower()
    raw_token = token
    if token.startswith("qty."):
        token = token[4:]
    token = token.replace(".", "_")
    # Quantity columns only. Avoid treating date/daypart/menu as quantity metadata.
    if not raw_token.startswith("qty.") and not re.search(
        r"(regular|常|soft|軟|mixer|ミキ|daycare|通所|staff|職員|nofried|揚|nomeat|nofish|禁)",
        token,
    ):
        return None, None
    area_match = re.search(r"(?:_|)(\d(?:f|階)|x)$", token)
    if not area_match:
        return None, None
    area_token = area_match.group(1)
    diet_token = token[: area_match.start(1)].rstrip("_")
    diet_lookup_token = diet_token or token
    if re.search(r"(?:^|_)no_?fish(?:_|$)", diet_lookup_token) or (
        "魚" in diet_lookup_token and "禁" in diet_lookup_token
    ):
        diet = "no_fish"
    elif re.search(r"(?:^|_)no_?meat(?:_|$)", diet_lookup_token) or (
        "肉" in diet_lookup_token and "禁" in diet_lookup_token
    ):
        diet = "no_meat"
    elif re.search(r"(?:^|_)no_?fried(?:_|$)", diet_lookup_token) or "揚" in diet_lookup_token:
        diet = "no_fried"
    elif re.search(r"(?:^|_)change_?1(?:_|$)", diet_lookup_token) or "変更1" in diet_lookup_token:
        diet = "change_1"
    elif re.search(r"(?:^|_)change_?2(?:_|$)", diet_lookup_token) or "変更2" in diet_lookup_token:
        diet = "change_2"
    elif re.search(r"(?:^|_)forbidden_?other(?:_|$)", diet_lookup_token):
        diet = "forbidden_other"
    else:
        diet = _normalize_sheet_diet(diet_lookup_token)
    area = _normalize_sheet_area(area_token)
    if not diet or not area:
        return None, None
    return diet, area


def _field_label(field: str) -> str:
    token = _normalize_sheet_text(field).lower()
    if token in {"date_mmdd", "date"} or token.startswith("date"):
        return "日付"
    if token in {"daypart", "meal", "time"}:
        return "区分"
    if token in {"menu", "menu_name"}:
        return "メニュー"
    if token in {"remarks", "note"}:
        return "備考"
    if token.startswith("post_menu."):
        column_letter = str(field or "").split(".", 1)[1].strip() if "." in str(field or "") else ""
        return f"空白列({column_letter})" if column_letter else "空白列"
    if token.startswith("aux."):
        return "補助列"
    diet, area = _quantity_meta_from_field(field)
    if diet and area:
        diet_label = {
            "regular": "常食",
            "regular_bag": "常食(袋分け)",
            "soft": "軟菜",
            "soft_mixer": "軟菜/ミキサー",
            "mixer": "ミキサー",
            "daycare": "通所",
            "staff": "職員",
            "no_fried": "禁食(揚げ物禁)",
            "no_meat": "禁食(肉禁)",
            "forbidden_other": "禁食(肉卵魚禁)",
            "no_fish": "禁食(魚禁)",
            "change_1": "変更1",
            "change_2": "変更2",
            "placeholder": "-",
            "unknown": "不明",
        }.get(diet, diet)
        if area == "X":
            return diet_label
        return f"{diet_label}{area}"
    return field


def _is_aux_sheet_field(field: object) -> bool:
    return str(field or "").strip().startswith("aux.")


def _is_sheet_note_field(field: object) -> bool:
    token = _normalize_sheet_text(field).lower()
    return token in {"remarks", "note"}


def _is_hakodate_spacer_sheet_field(field: object) -> bool:
    return _normalize_sheet_text(field).lower().startswith("post_menu.")


def _normalize_hakodate_sheet_field(field: object) -> str:
    token = str(field or "").strip()
    if _normalize_sheet_text(token).lower() == "note":
        return "remarks"
    return token


def _sheet_header_from_template(
    fields: list[str],
    template: dict[str, Any] | None = None,
) -> list[str]:
    normalized_fields = [str(field).strip() for field in (fields or []) if str(field).strip()]
    if not normalized_fields:
        return []
    columns = template.get("columns") if isinstance(template, dict) else None
    if not isinstance(columns, list):
        return [_field_label(field) for field in normalized_fields]
    ordered = sorted(
        [col for col in columns if isinstance(col, dict)],
        key=lambda col: int(col.get("index") or 0),
    )
    header_by_field: dict[str, str] = {}
    for fallback_index, col in enumerate(ordered):
        field = fax_extractor._canonical_field_name_from_template_column(col, fallback_index=fallback_index)
        if not field or field in header_by_field:
            continue
        header = str(col.get("header") or "").strip()
        header_group = str(col.get("header_group") or "").strip()
        header_super_group = str(col.get("header_super_group") or "").strip()
        _diet, area = _quantity_meta_from_field(field)
        if header_group and header and area and area != "X":
            group_label = f"{header_super_group} {header_group}".strip() if header_super_group else header_group
            header_by_field[field] = f"{group_label}{header}"
        else:
            header_by_field[field] = header or header_group or header_super_group or _field_label(field)
    return [header_by_field.get(field, _field_label(field)) for field in normalized_fields]


def _row_fields_from_template(template: dict[str, Any]) -> list[str]:
    return fax_extractor._get_row_fields(template)


def _field_value_to_str(value: object) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return str(value)
    if isinstance(value, (int, float)):
        number = float(value)
        if number.is_integer():
            return str(int(number))
        return str(number)
    return str(value)


def _format_mmdd(value: object) -> str:
    parsed = _normalize_entry_date(value)
    if not parsed:
        return ""
    return f"{parsed.month:02d}/{parsed.day:02d}"


def _build_markdown_table_string(header: list[str], rows: list[list[str]]) -> str:
    normalized_header = [str(cell or "").strip() for cell in (header or [])]
    normalized_rows = [[_field_value_to_str(cell) for cell in row] for row in (rows or [])]
    if not normalized_header:
        width = max((len(row) for row in normalized_rows), default=0)
        normalized_header = [f"col{idx + 1}" for idx in range(max(width, 1))]
    padded_rows: list[list[str]] = []
    for row in normalized_rows:
        current = list(row[: len(normalized_header)])
        if len(current) < len(normalized_header):
            current.extend([""] * (len(normalized_header) - len(current)))
        padded_rows.append(current)
    header_line = f"| {' | '.join(normalized_header)} |"
    separator = f"| {' | '.join(['---'] * len(normalized_header))} |"
    body = [f"| {' | '.join(row)} |" for row in padded_rows]
    return "\\n".join([header_line, separator, *body])


_RAW_OCR_SNAPSHOT_KEYS = [
    "engine",
    "provider",
    "template_id",
    "facility_id",
    "table_raw",
    "rows",
    "pages",
    "tables",
    "cell_issues",
    "yomitoku_cell_issues",
    "roi_cell_issues",
    "roi_extraction",
    "roi_overlay_rows",
    "roi_overlay_policy",
    "warnings",
    "failed_cells",
    "combined",
    "classification",
    "classification_confidence",
    "metrics",
]


def _snapshot_raw_ocr_payload(payload: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(payload, dict):
        return {}
    snapshot: dict[str, Any] = {}
    for key in _RAW_OCR_SNAPSHOT_KEYS:
        if key in payload:
            snapshot[key] = payload.get(key)
    return snapshot


def _restore_payload_raw_ocr_surface(
    payload: dict[str, Any] | None,
    *,
    strip_legacy_surface: bool = False,
) -> dict[str, Any] | None:
    if not isinstance(payload, dict):
        return payload
    edited = payload.get("_edited_ocr")
    if not isinstance(edited, dict):
        if not strip_legacy_surface:
            return payload
        cleaned = dict(payload)
        changed = False
        if "edited_table" in cleaned:
            cleaned.pop("edited_table", None)
            changed = True
        if str(cleaned.get("ocr_source") or "").strip().lower() == "edited":
            cleaned.pop("ocr_source", None)
            changed = True
        return cleaned if changed else payload

    latest = _select_edited_sheet_revision(payload)
    latest_markdown = (
        _normalize_table_raw_text(str(latest.get("markdown") or "")).strip()
        if isinstance(latest, dict)
        else ""
    )
    current_table_raw = _normalize_table_raw_text(str(payload.get("table_raw") or "")).strip()
    surface_looks_edited = False
    if latest_markdown and current_table_raw and current_table_raw == latest_markdown:
        surface_looks_edited = True
    if str(payload.get("ocr_source") or "").strip().lower() == "edited":
        surface_looks_edited = True

    raw_output = edited.get("raw_output") if latest is not None else None
    restored = dict(payload)
    changed = False

    if isinstance(raw_output, dict) and raw_output:
        raw_snapshot = _snapshot_raw_ocr_payload(raw_output)
        if raw_snapshot:
            for key in _RAW_OCR_SNAPSHOT_KEYS:
                if key in raw_snapshot:
                    raw_value = raw_snapshot.get(key)
                    if restored.get(key) != raw_value:
                        restored[key] = raw_value
                        changed = True
                elif surface_looks_edited and key in restored:
                    restored.pop(key, None)
                    changed = True
    elif surface_looks_edited or strip_legacy_surface:
        for key in (
            "table_raw",
            "_table_raw_blocks",
            "_table_raw_non_table_lines",
            "_table_raw_original_chars",
            "_table_raw_unstructured_qty",
            "table_raw_truncated",
        ):
            if key in restored:
                restored.pop(key, None)
                changed = True

    if strip_legacy_surface or surface_looks_edited:
        if "edited_table" in restored:
            restored.pop("edited_table", None)
            changed = True
    if strip_legacy_surface and str(restored.get("ocr_source") or "").strip().lower() == "edited":
        restored.pop("ocr_source", None)
        changed = True

    return restored if changed else payload


def _sanitize_revision_rows(
    *,
    rows_payload: object,
    fields: list[str],
) -> list[list[str]]:
    return ocr_sheet_revision_service.sanitize_revision_rows(
        rows_payload=rows_payload,
        fields=fields,
        field_value_to_str=_field_value_to_str,
    )


def _select_edited_sheet_revision(
    payload: dict[str, Any] | None,
    *,
    exact_only: bool = False,
) -> dict[str, Any] | None:
    return ocr_sheet_revision_service.select_edited_sheet_revision(
        payload,
        exact_only=exact_only,
    )


def _parse_revision_datetime(value: object) -> datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00"))
    except Exception:
        return None


def _normalize_compare_timestamp(value: object) -> datetime | None:
    parsed = _parse_revision_datetime(value)
    if not isinstance(parsed, datetime):
        return None
    if parsed.tzinfo is not None:
        return parsed.astimezone(timezone.utc).replace(tzinfo=None)
    return parsed


def _normalize_debug_timestamp(value: object) -> str | None:
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def _sheet_row_identity(date_value: object, daypart: object, menu_name: object) -> tuple[str, str, str]:
    parsed_date = _normalize_entry_date(date_value)
    date_key = parsed_date.isoformat() if parsed_date else ""
    daypart_key = _normalize_daypart_key(daypart)
    menu_key = _normalize_menu_text(str(menu_name or ""))
    return date_key, daypart_key, menu_key


def _build_sheet_fields_and_indexes(template: dict[str, Any]) -> tuple[list[str], dict[str, int]]:
    fields = _row_fields_from_template(template)
    index_map: dict[str, int] = {}
    for idx, field in enumerate(fields):
        index_map[field] = idx
    return fields, index_map


def _to_sheet_month_id(value: object) -> str | None:
    return sheet_week_service.to_sheet_month_id(value)


def _shift_sheet_month_id(month_id: str, delta: int) -> str | None:
    return sheet_week_service.shift_sheet_month_id(month_id, delta)


def _normalize_table_raw_text(value: str) -> str:
    text = value
    if "\\r\\n" in text or "\\n" in text or "\\r" in text:
        text = text.replace("\\r\\n", "\n").replace("\\n", "\n").replace("\\r", "\n")
    return text


def _resolve_structural_row_field_indexes(
    fields: list[str] | None,
) -> tuple[int | None, int | None, int | None, list[int]]:
    normalized_fields = [str(field or "").strip() for field in (fields or [])]
    if not normalized_fields:
        return None, None, None, []
    date_idx = next(
        (
            idx
            for idx, field in enumerate(normalized_fields)
            if _normalize_sheet_text(field).lower().startswith("date")
        ),
        None,
    )
    daypart_idx = next(
        (
            idx
            for idx, field in enumerate(normalized_fields)
            if _normalize_sheet_text(field).lower() in {"daypart", "meal", "time"}
        ),
        None,
    )
    menu_idx = next(
        (
            idx
            for idx, field in enumerate(normalized_fields)
            if _normalize_sheet_text(field).lower() in {"menu", "menuname", "menu_name"}
        ),
        None,
    )
    quantity_indexes = [
        idx
        for idx, field in enumerate(normalized_fields)
        if str(field or "").strip().startswith("qty.")
    ]
    return date_idx, daypart_idx, menu_idx, quantity_indexes
