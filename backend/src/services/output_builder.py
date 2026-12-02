import csv
import os
import json
import math
import calendar
import re
import time
import zipfile
from contextlib import nullcontext
from copy import deepcopy
from copy import copy
from datetime import date as dt_date, datetime, timedelta
from io import BytesIO, StringIO
from pathlib import Path
from typing import Dict, Any
from xml.etree import ElementTree as ET
from xml.parsers import expat
from xml.sax.saxutils import escape as xml_escape
from uuid import uuid4
from sqlalchemy import select

from loguru import logger
from openpyxl import Workbook, load_workbook
from openpyxl.cell.cell import MergedCell
from openpyxl.cell._writer import write_cell
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.styles.stylesheet import Stylesheet, write_stylesheet
from openpyxl.styles.numbers import BUILTIN_FORMATS
from openpyxl.utils import column_index_from_string, get_column_letter, range_boundaries
from openpyxl.xml.functions import xmlfile, tostring as openpyxl_tostring

from src.db import session_scope
from src.staging_data import local_directory
from src.models.order import Order
from src.models.output import Bag, LabelRow, DeliveryNote, ManufacturingAggregateRow
from src.models.order_output_artifact import OrderBaggingResult, OrderOutputBundle
from src.models.order_sheet_draft import OrderSheetDraft
from src.models.order_ocr_evidence_run import OrderOcrEvidenceRun
from src.models.order_workflow_state import OrderWorkflowState
from src.models.order_confirmed_snapshot import OrderConfirmedSnapshot
from src.models.facility_template_version import FacilityTemplateVersion
from src.services.order_service import get_order_by_id, get_order_menu_snapshot
from src.services import (
    config_service,
    facility_template_version_service,
    menu_service,
    menu_rule_service,
    order_service,
    daily_output_override_service,
    order_output_artifact_service,
)
from src.services.menu_vocabulary import (
    GARNISH_SPLIT_RE,
    bucket_diet_type_for_aggregation,
    garnish_master_lookup_names,
    monthly_entry_diet_priority,
    split_garnish_menu_name,
)
from src.services.menu_name_normalization import _normalize_menu_name
from src.services.storage_service import load_bytes_from_uri

OUTPUT_DIR = Path(os.getenv("ORDERS_OUTPUT_DIR", "/tmp/orders-outputs"))

DATA_DIR = Path(__file__).resolve().parents[1] / "data"
DAILY_DELIVERY_REFERENCE_TEMPLATE = DATA_DIR / "delivery_note_templates" / "daily_delivery_note_reference.xlsx"
_XLSX_MAIN_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
_XLSX_REL_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_XLSX_PACKAGE_REL_NS = "http://schemas.openxmlformats.org/package/2006/relationships"
_XLSX_CONTENT_TYPE_NS = "http://schemas.openxmlformats.org/package/2006/content-types"
ET.register_namespace("", _XLSX_MAIN_NS)
ET.register_namespace("r", _XLSX_REL_NS)

DAILY_DELIVERY_SHEET_BY_FACILITY_ID = {
    "FAC00001": "大和なでしこ",
    "FAC00002": "なごみ",
    "FAC00003": "春日苑",
    "FAC00004": "ふれあいの丘",
    "FAC00005": "池袋病院",
    "FAC00006": "アイテラス",
    "FAC00007": "百々家",
    "FAC00008": "佐古",
    "FAC00009": "そよかぜ",
    "FAC00010": "山城",
    "FAC00011": "四万十ピア",
    "FAC00012": "グランフォレスト",
    "FAC00013": "いこいの森",
    "FAC00014": "さくら",
    "FAC00015": "四万十ピア",
    "FAC00016": "いこいの森",
    "FAC636208": "長生苑",
}

DAILY_LABEL_SHEET_BY_FACILITY_ID = {
    "FAC00001": "大和なでしこ",
    "FAC00002": "なごみ",
    "FAC00003": "春日苑",
    "FAC00004": "ふれあいの丘",
    "FAC00005": "池袋病院",
    "FAC00006": "藍TERRACE",
    "FAC00007": "百々家",
    "FAC00008": "佐古グループホーム",
    "FAC00009": "そよかぜ",
    "FAC00010": "山城グループホーム",
    "FAC00012": "グランフォレスト",
    "FAC00014": "湘南さくら病院",
    "FAC00015": "四万十ピア",
    "FAC00016": "いこいの森",
    "FAC636208": "ケアホーム長生苑",
}

DAILY_LABEL_SHEET_ORDER = [
    "メニュー",
    "藍TERRACE",
    "百々家",
    "池袋病院",
    "大和なでしこ",
    "春日苑",
    "四万十ピア",
    "山城グループホーム",
    "佐古グループホーム",
    "なごみ",
    "いこいの森",
    "そよかぜ",
    "グランフォレスト",
    "ふれあいの丘",
    "湘南さくら病院",
    "ケアホーム長生苑",
]

_EXPANDED_CELL_COPY_ENABLED_CACHE: dict[tuple[str, str], bool] = {}

DEFAULT_LABEL_FIELDS = [
    "呼び出し番号",
    "発行枚数",
    "賞味期限",
    "時間",
    "メニュー",
    "温・冷",
    "商品名１",
    "商品名２",
    "内容量",
    "内容詳細",
    "",
]
LEGACY_LABEL_FIELDS = {
    "facility_name",
    "expiry_date",
    "storage_mode",
    "meal_slot",
    "menu_category",
    "product_name",
    "quantity",
    "details",
    "maker_info",
    "notice",
}

_GARNISH_SPLIT_RE = GARNISH_SPLIT_RE

DAILY_LABEL_SHEET_MAX_ROWS = {
    "メニュー": 603,
    "藍TERRACE": 627,
    "百々家": 622,
    "池袋病院": 619,
    "大和なでしこ": 623,
    "春日苑": 620,
    "四万十ピア": 623,
    "山城グループホーム": 622,
    "佐古グループホーム": 607,
    "なごみ": 623,
    "いこいの森": 619,
    "そよかぜ": 637,
    "グランフォレスト": 622,
    "ふれあいの丘": 629,
    "湘南さくら病院": 627,
    "ケアホーム長生苑": 621,
}

DAILY_LABEL_MENU_ROWS = [
    ("朝", "副菜①", "温菜", "ごぼうと竹輪の煮物", "", 70),
    ("朝", "副菜②", "冷菜", "いんげんの味噌和え", "", 40),
    ("昼", "主菜", "温菜", "豚肉と白菜のすき煮", "", 100),
    ("昼", "副菜①", "温菜", "", "", 40),
    ("昼", "副菜①", "温菜", "さつま芋の天ぷら", "", "2個"),
    ("昼", "副菜②", "冷菜", "ﾌﾞﾛｯｺﾘｰのちりめん和え", "", 40),
    ("夕", "主菜", "温菜", "煮込みハンバーグ", "", 100),
    ("夕", "ソース", "温菜", "", "", 50),
    ("夕", "副菜①", "温菜", "ジャーマンポテト", "", 40),
    ("夕", "副菜②", "冷菜", "ほうれん草の和え物", "", 40),
]


def _ensure_date(value):
    if value is None:
        return None
    if hasattr(value, "isoformat"):
        return value
    import pandas as pd

    try:
        return pd.to_datetime(value).date()
    except Exception:
        return None


def _serialize_for_json(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: _serialize_for_json(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_serialize_for_json(item) for item in value]
    if hasattr(value, "isoformat"):
        return value.isoformat()
    return value


def _format_number(value: float | int | None) -> str:
    if value is None:
        return ""
    try:
        num = float(value)
    except Exception:
        return str(value)
    if num.is_integer():
        return str(int(num))
    return f"{num:.2f}".rstrip("0").rstrip(".")


def _format_jp_date(value: Any) -> str:
    if value is None:
        return ""
    if hasattr(value, "year") and hasattr(value, "month") and hasattr(value, "day"):
        return f"{value.year}年{value.month}月{value.day}日"
    import pandas as pd

    try:
        parsed = pd.to_datetime(value).date()
        return f"{parsed.year}年{parsed.month}月{parsed.day}日"
    except Exception:
        return str(value)


def _coerce_to_date(value: Any) -> dt_date | None:
    if value is None:
        return None
    if isinstance(value, dt_date):
        return value
    import pandas as pd

    try:
        return pd.to_datetime(value).date()
    except Exception:
        return None


def _effective_facility_config_date_from_order(order: dict | None) -> dt_date | None:
    if not isinstance(order, dict):
        return None
    for value in (
        order.get("stored_week_value"),
        order.get("week_value"),
        order.get("persisted_week_value"),
        order.get("week"),
        order.get("week_code"),
        order.get("received_at"),
    ):
        text = str(value or "").strip()
        if not text:
            continue
        if "@" in text and "~" in text:
            start_text = text.split("@", 1)[1].split("~", 1)[0].strip()
            parsed = _coerce_to_date(start_text)
            if parsed is not None:
                return parsed
        parsed = _coerce_to_date(text[:10])
        if parsed is not None:
            return parsed
    return None


def _resolve_facility_config_for_order(order: dict | None) -> dict | None:
    if not isinstance(order, dict):
        return None
    return _accepted_output_candidate(order)["configured_input"]["facility"]


def _add_months(base_date: dt_date, months: int) -> dt_date:
    if months == 0:
        return base_date
    month_index = (base_date.month - 1) + months
    target_year = base_date.year + (month_index // 12)
    target_month = (month_index % 12) + 1
    target_day = min(base_date.day, calendar.monthrange(target_year, target_month)[1])
    return dt_date(target_year, target_month, target_day)


def _resolve_label_expiry_date(
    meal_date: Any,
    label_profile: dict | None,
) -> Any:
    base_date = _coerce_to_date(meal_date)
    if base_date is None:
        return meal_date
    profile = label_profile if isinstance(label_profile, dict) else {}
    raw_months = profile.get("expiry_offset_months", 0)
    raw_days = profile.get("expiry_offset_days", 0)
    try:
        offset_months = int(raw_months or 0)
    except Exception:
        offset_months = 0
    try:
        offset_days = int(raw_days or 0)
    except Exception:
        offset_days = 0
    expiry_date = _add_months(base_date, offset_months)
    if offset_days:
        expiry_date = expiry_date + timedelta(days=offset_days)
    return expiry_date


def _normalize_temp_label(temp: str | None) -> str:
    if not temp:
        return ""
    value = str(temp)
    if "冷" in value:
        return "冷菜"
    if "温" in value:
        return "温菜"
    lowered = value.lower()
    if lowered in {"hot", "warm"}:
        return "温菜"
    if lowered in {"cold", "chilled"}:
        return "冷菜"
    return value


def _normalize_unit_type(unit_type: str | None) -> str | None:
    if not unit_type:
        return None
    raw = str(unit_type).strip()
    lowered = raw.lower()
    if "g" in lowered or "グラム" in raw:
        return "g"
    if "切" in raw or "枚" in raw or lowered in {"cut", "slice", "slices"}:
        return "切"
    if "個" in raw or lowered in {"count", "counts", "piece", "pieces"}:
        return "個"
    return raw


_AREA_TRANSLATION = str.maketrans("０１２３４５６７８９ｆＦ", "0123456789fF")


def _normalize_diet_key(value: str | None) -> str | None:
    if value is None:
        return None
    raw = str(value).strip()
    if not raw:
        return None
    lowered = raw.lower()
    if ("袋" in raw or "bag" in lowered) and (
        "常食" in raw or "通常" in raw or lowered in {"regular_bag", "bag"}
    ):
        return "regular_bag"
    if "常食" in raw or "通常" in raw or lowered in {"regular", "standard"}:
        return "regular"
    if (
        "軟菜/ミキサ" in raw
        or "軟菜・ミキサ" in raw
        or "軟菜＋ミキサ" in raw
        or lowered in {"soft_mixer", "soft-mixer", "soft/mixer"}
    ):
        return "soft_mixer"
    if "軟菜" in raw or "やわ" in raw or "ﾔﾜ" in raw or "ヤワ" in raw or lowered in {"soft"}:
        return "soft"
    if "ミキサ" in raw or "ﾐｷｻ" in raw or lowered in {"mixer"}:
        return "mixer"
    if "通所" in raw or lowered in {"daycare"}:
        return "regular"
    if "職員" in raw or lowered in {"staff"}:
        return "regular"
    if "揚げ物禁" in raw or "揚物禁" in raw or lowered in {"no_fried", "nofried"}:
        return "no_fried"
    if (
        ("肉" in raw or "meat" in lowered)
        and ("卵" in raw or "玉子" in raw or "egg" in lowered)
        and ("魚" in raw or "鯖" in raw or "さば" in raw or "fish" in lowered)
    ) or "肉卵魚禁" in raw:
        return "forbidden_other"
    if "禁" in raw and "肉" in raw:
        return "no_meat"
    if "禁" in raw and "魚" in raw:
        return "no_fish"
    return lowered


def _normalize_delivery_diet_key(value: str | None) -> str | None:
    if value is None:
        return None
    raw = str(value).strip()
    lowered = raw.lower()
    if "糖尿" in raw or lowered in {"diabetes", "diabetic"}:
        return "diabetes"
    if "通所" in raw or lowered == "daycare":
        return "daycare"
    if "職員" in raw or lowered == "staff":
        return "staff"
    if "小口" in raw:
        return "小口"
    return _normalize_diet_key(raw)


def _build_output_diet_type_map(facility_config: dict | None) -> dict[tuple[str, str | None], str]:
    if not isinstance(facility_config, dict):
        return {}
    override = facility_config.get("fax_template")
    if not isinstance(override, dict):
        return {}
    columns = override.get("columns")
    if not isinstance(columns, list):
        return {}
    result: dict[tuple[str, str | None], str] = {}
    for column in columns:
        if not isinstance(column, dict):
            continue
        if str(column.get("role") or "").strip() != "quantity":
            continue
        source_diet = _normalize_delivery_diet_key(column.get("diet_type"))
        output_diet = _normalize_diet_key(
            column.get("output_diet_type")
            or column.get("aggregation_diet_type")
            or column.get("daily_output_diet_type")
        )
        if not source_diet or not output_diet or output_diet == source_diet:
            continue
        source_diet, source_area = _authored_quantity_signature(column, _build_area_alias_map(facility_config))
        if (source_diet, source_area) in result and result[(source_diet, source_area)] != output_diet:
            raise ValueError("delivery_quantity_mapping_ambiguous")
        result[(source_diet, source_area)] = output_diet
    return result


def _apply_output_diet_type_overrides(
    lines: list[dict],
    facility_config: dict | None,
) -> list[dict]:
    overrides = _build_output_diet_type_map(facility_config)
    if not overrides:
        return lines
    updated_lines: list[dict] = []
    for line in lines:
        diet_key = _normalize_delivery_diet_key(line.get("diet_type"))
        area_key = _resolve_area_key(line.get("area_id"), _build_area_alias_map(facility_config))
        exact = (diet_key or "", area_key)
        output_diet = overrides[exact] if exact in overrides else overrides.get((diet_key or "", None))
        if not output_diet:
            updated_lines.append(line)
            continue
        updated = dict(line)
        updated.setdefault("source_diet_type", line.get("diet_type"))
        updated["diet_type"] = output_diet
        updated_lines.append(updated)
    return updated_lines


def _normalize_area_id(value: str | None) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    text = text.translate(_AREA_TRANSLATION)
    text = re.sub(r"[\\s　]+", "", text)
    text = text.replace("階", "F").replace("ｆ", "F").replace("f", "F")
    match = re.search(r"(\\d)F", text, re.IGNORECASE)
    if match:
        return f"{match.group(1)}F"
    return text.upper()


def _build_area_alias_map(facility_config: dict | None) -> dict[str, str]:
    if not facility_config:
        return {}
    areas = facility_config.get("areas") or []
    if not isinstance(areas, list):
        return {}
    aliases: dict[str, str] = {}
    for area in areas:
        if not isinstance(area, dict):
            continue
        area_id = area["area_id"] if "area_id" in area else area.get("id")
        name = area.get("name") or ""
        if area_id is None and ("area_id" in area or "id" in area):
            continue
        canonical = _normalize_area_id(area_id)
        if not canonical:
            raise ValueError("delivery_area_identity_required")
        for candidate in (area_id, name):
            norm = _normalize_area_id(candidate)
            if norm:
                if norm in aliases and aliases[norm] != canonical:
                    raise ValueError("delivery_area_mapping_ambiguous")
                aliases[norm] = canonical
    return aliases


def _resolve_area_key(value: str | None, aliases: dict[str, str]) -> str | None:
    norm = _normalize_area_id(value)
    if not norm:
        return None
    return aliases.get(norm, norm)


def _authored_quantity_signature(column: dict, area_aliases: dict[str, str]) -> tuple[str, str | None]:
    if not isinstance(column.get("diet_type"), str):
        raise ValueError("delivery_quantity_diet_required")
    diet = _normalize_delivery_diet_key(column["diet_type"])
    if not diet:
        raise ValueError("delivery_quantity_diet_required")
    raw_area = column.get("area_id")
    if raw_area is not None and not isinstance(raw_area, str):
        raise ValueError("delivery_quantity_area_invalid")
    area = _resolve_area_key(raw_area, area_aliases)
    return diet, area


def _extract_qty_and_unit(value: Any, unit_type: str | None) -> tuple[float | None, str | None]:
    if value is None:
        return None, _normalize_unit_type(unit_type)
    if isinstance(value, (int, float)):
        return float(value), _normalize_unit_type(unit_type)
    text = str(value).strip()
    if not text:
        return None, _normalize_unit_type(unit_type)
    match = re.search(r"[-+]?[0-9]*\\.?[0-9]+", text)
    qty = float(match.group()) if match else None
    inferred_unit = None
    if "g" in text or "ｇ" in text or "グラム" in text:
        inferred_unit = "g"
    elif "切" in text or "枚" in text:
        inferred_unit = "切"
    elif "個" in text:
        inferred_unit = "個"
    return qty, _normalize_unit_type(unit_type) or inferred_unit


def _format_amount(value: float | int | None, unit_type: str | None) -> str:
    if value is None:
        return ""
    suffix = _normalize_unit_type(unit_type)
    formatted = _format_number(value)
    if suffix:
        return f"{formatted}{suffix}"
    return formatted


def _format_servings(quantity: float | int | None) -> str:
    if quantity is None:
        return ""
    return f"{_format_number(quantity)}人前"


def _label_area_suffix(area_id: Any, area_name: Any = None) -> str:
    if _normalize_area_id(area_id) in {None, "X"}:
        return ""
    if not isinstance(area_name, str) or not area_name.strip():
        raise ValueError("label_area_name_required: ラベルのエリア正本名を確認してください")
    return area_name


def _bind_label_area_names(bags: list[dict], facility_config: dict | None) -> list[dict]:
    names: dict[str, str] = {}
    areas = facility_config.get("areas") if isinstance(facility_config, dict) else None
    if areas is not None and not isinstance(areas, list):
        raise ValueError("label_area_mapping_invalid: 施設のエリア正本を確認してください")
    for area in areas or []:
        if not isinstance(area, dict):
            raise ValueError("label_area_mapping_invalid: 施設のエリア正本を確認してください")
        if "area_id" in area and "id" in area and area["area_id"] != area["id"]:
            raise ValueError("label_area_mapping_ambiguous: 施設のエリア正本が一意ではありません")
        identity = _normalize_area_id(area.get("area_id") if "area_id" in area else area.get("id"))
        if identity in {None, "X"}:
            continue
        name = area.get("name")
        if not isinstance(name, str) or not name.strip():
            raise ValueError("label_area_name_required: 施設のエリア正本名を確認してください")
        if identity in names:
            raise ValueError("label_area_mapping_ambiguous: 施設のエリア正本が一意ではありません")
        names[identity] = name
    aliases = _build_area_alias_map(facility_config) if isinstance(facility_config, dict) else {}
    from src.services import agent_trial_transport
    trial_names = {}
    if agent_trial_transport.enabled():
        for order_id in {bag.get('order_id') for bag in bags if bag.get('order_id')}:
            trial_names[order_id] = agent_trial_transport.trial_area_names(order_id)
    result: list[dict] = []
    for bag in bags:
        updated = dict(bag)
        identity = _normalize_area_id(bag.get("area_id"))
        if identity in {None, "X"}:
            updated["area_name"] = ""
        else:
            approved = trial_names.get(bag.get('order_id'), {})
            if identity in approved:
                updated['area_name'] = approved[identity]
                result.append(updated)
                continue
            canonical = aliases.get(identity)
            if canonical not in names:
                raise ValueError("label_area_identity_unresolved: 注文のエリアを施設正本で確認してください")
            updated["area_name"] = names[canonical]
        result.append(updated)
    return result


def _daily_label_display_diet_key(bag: dict) -> str:
    source_diet = str(bag.get("source_diet_type") or "").strip()
    raw_diet = str(bag.get("diet_type") or "").strip()
    for candidate in (source_diet, raw_diet):
        if not candidate:
            continue
        if "糖尿" in candidate or candidate.lower() in {"diabetes", "diabetic"}:
            return "diabetes"
        if "通所" in candidate or candidate.lower() == "daycare":
            return "daycare"
        if "職員" in candidate or candidate.lower() == "staff":
            return "staff"
        if "ゴマ" in candidate or "ごま" in candidate or candidate.lower() in {"sesame_allergy", "sesame"}:
            return "sesame_allergy"
        normalized = _normalize_diet_key(candidate)
        if normalized:
            return normalized
    return ""


def _daily_label_category_suffix_for_bag(bag: dict) -> str:
    diet_key = _daily_label_display_diet_key(bag)
    if diet_key == "regular_bag":
        return "袋分け"
    if not diet_key or diet_key in {"regular", "standard"}:
        return ""
    comparable_diets = _daily_label_comparable_diet_types_for_facility(bag, None)
    if diet_key not in comparable_diets:
        return ""
    return {
        "soft": "軟菜",
        "mixer": "ミキサー",
        "soft_mixer": "ミキサー",
        "daycare": "通所",
        "staff": "職員",
        "diabetes": "糖尿",
        "no_meat": "肉禁",
        "no_fish": "魚禁",
        "no_fried": "揚げ物禁",
        "forbidden_other": "禁",
        "sesame_allergy": "ごま禁",
    }.get(diet_key, "")


def _daily_label_comparable_diet_types_for_facility(facility_config: dict | None, facility_id: str | None) -> list[str]:
    from src.services.config_validator import resolve_daily_label_comparable_diet_types
    return resolve_daily_label_comparable_diet_types(facility_config)


_LABEL_COMPARISON_KEY = "daily_label_comparable_diet_types"


def capture_missing_label_comparison(configured: dict, facility_id: str, lines: list[dict]) -> dict | None:
    """Read display-only policy from the same canonical envelope captured for output."""
    if _LABEL_COMPARISON_KEY in configured["facility"] or not any(
        _daily_label_display_diet_key(line) not in {"", "regular", "standard", "regular_bag"} for line in lines
    ):
        return None
    envelope = configured.get("authored_source_envelope")
    if not isinstance(envelope, dict) or envelope.get("facility_id") != facility_id:
        return None
    from src.services import canonical_facility_store as canonical

    day = canonical.facility_change_today().isoformat()
    return _label_comparison_receipt({"facilities": [envelope]}, facility_id, day)


def _label_comparison_receipt(master: dict, facility_id: str, day: str) -> dict | None:
    from src.services import canonical_facility_store as canonical

    selected = canonical.resolve_facility_version(canonical.MasterSnapshot(master, "", "canonical_json"),
                                                  facility_id, day)
    config = selected["facility"]
    if _LABEL_COMPARISON_KEY not in config:
        return None
    return {"facility_id": facility_id, "effective_date": day, "version_id": selected["version"]["version_id"],
            _LABEL_COMPARISON_KEY: _daily_label_comparable_diet_types_for_facility(config, facility_id)}


def validate_output_label_comparison(receipt: dict) -> None:
    from src.services import canonical_facility_store as canonical

    current = _label_comparison_receipt(canonical.read_snapshot().master, receipt["facility_id"],
                                        receipt["effective_date"])
    if current != receipt:
        raise ValueError("bagging_source_changed")


def _label_config_with_receipt(config: dict, receipt: dict | None) -> dict:
    if receipt is None or _LABEL_COMPARISON_KEY in config:
        return config
    if receipt.get("facility_id") != config.get("facility_id"):
        raise ValueError("label_comparison_facility_mismatch")
    return {**config, _LABEL_COMPARISON_KEY: _daily_label_comparable_diet_types_for_facility(receipt, None)}


def _apply_daily_label_facility_rules_to_bags(
    bags: list[dict],
    facility_config: dict | None,
    facility_id: str | None,
) -> list[dict]:
    bags = _bind_label_area_names(bags, facility_config)
    if facility_config is None or (isinstance(facility_config, dict) and "daily_label_comparable_diet_types" not in facility_config):
        for bag in bags:
            diet_key = _daily_label_display_diet_key(bag)
            if diet_key and diet_key not in {"regular", "standard", "regular_bag"}:
                _daily_label_comparable_diet_types_for_facility(facility_config, facility_id)
        return bags
    comparable_diets = _daily_label_comparable_diet_types_for_facility(facility_config, facility_id)
    updated_bags: list[dict] = []
    for bag in bags:
        updated = dict(bag)
        updated["daily_label_comparable_diet_types"] = list(comparable_diets)
        updated_bags.append(updated)
    return updated_bags


def _append_daily_label_category_suffix(category: str, suffix: str) -> str:
    if not category or not suffix:
        return category
    if suffix in category:
        return category
    return f"{category}（{suffix}）"


def _normalize_daily_label_category_text(category: str) -> str:
    text = str(category or "").strip()
    compact = re.sub(r"[\s　]+", "", text)
    if compact in {"主菜添え", "主添え", "主A添え", "主Ａ添え"}:
        return "主菜 添え"
    if compact in {"副菜①添え", "副菜1添え", "副①添え", "副1添え"}:
        return "副菜① 添え"
    if compact in {"副菜②添え", "副菜2添え", "副②添え", "副2添え"}:
        return "副菜② 添え"
    if compact in {"副菜③添え", "副菜3添え", "副③添え", "副3添え"}:
        return "副菜③ 添え"
    if text in {"主", "主菜", "主Ａ", "主A"}:
        return "主菜"
    if text in {"副", "副①", "副1", "副菜1", "副菜①"}:
        return "副菜①"
    if text in {"副②", "副2", "副菜2", "副菜②"}:
        return "副菜②"
    if text in {"副③", "副3", "副菜3", "副菜③"}:
        return "副菜③"
    return text


def _is_daily_label_garnish_category(category: object) -> bool:
    normalized = _normalize_daily_label_category_text(_normalize_delivery_category_label(category))
    compact = re.sub(r"[\s　]+", "", normalized)
    return normalized in {"添え", "付属品"} or compact.endswith("添え")


def _label_category_for_bag(bag: dict, product_name: str, diet_type: str) -> str:
    category = str(bag.get("menu_category") or "").strip()
    category = _normalize_daily_label_category_text(category)
    suffix = _daily_label_category_suffix_for_bag(bag)
    if category in {"添え", "付属品"}:
        parent_category = _normalize_daily_label_category_text(
            bag.get("parent_menu_category")
            or bag.get("garnish_parent_category")
            or bag.get("accessory_parent_category")
            or ""
        )
        if parent_category.startswith("主菜") or parent_category.startswith("副菜"):
            category = f"{parent_category} 添え"
    if suffix and (category.startswith("主菜") or category.startswith("副菜")):
        category = _append_daily_label_category_suffix(category, suffix)
    return category


def _daily_label_display_product(product_name: str, diet_type: str) -> str:
    if diet_type not in {"mixer", "soft", "soft_mixer"}:
        return product_name
    replacements = {
        "ごぼうと竹輪の煮物": "竹輪の煮物",
        "さつま芋の天ぷら": "さつまいもレモン煮",
    }
    return replacements.get(product_name, product_name)


def _daily_label_amount_cell(amount: float | None, unit: str | None) -> Any:
    if amount is None:
        return ""
    return _format_amount(amount, unit)


def _is_daily_label_excluded_bag(bag: dict) -> bool:
    diet_key = _daily_label_display_diet_key(bag)
    return diet_key in {"no_meat", "no_fish", "no_fried", "forbidden_other", "forbidden"}


def _resolve_label_fields(label_profile: dict) -> tuple[list[str], str]:
    fields = label_profile.get("label_fields")
    if isinstance(fields, list) and any(field in LEGACY_LABEL_FIELDS for field in fields):
        return fields, "legacy"
    return list(DEFAULT_LABEL_FIELDS), "jp"

def _safe_qty(line: dict, zero_as_empty: bool) -> float | None:
    qty = line.get("quantity_corrected")
    if qty is None:
        qty = line.get("quantity_original")
    if qty is None:
        qty = line.get("quantity")
    if qty is None:
        return None
    if zero_as_empty and qty <= 0:
        return None
    return qty


def _delivery_lines_have_structural_slots(lines: list[dict], quantity_rules: dict) -> bool:
    zero_as_empty = quantity_rules.get("zero_as_empty", True)
    seen_quantity_line = False
    for line in lines:
        if _safe_qty(line, zero_as_empty) is None:
            continue
        seen_quantity_line = True
        if not _ensure_date(line.get("date")):
            return False
        if not _normalize_delivery_daypart(line.get("daypart")):
            return False
        if not _normalize_delivery_category_label(line.get("menu_category")):
            return False
    return seen_quantity_line


def _format_menu_unit(qty: float | int | None, unit_type: str | None) -> str | None:
    if qty is None or unit_type is None:
        return None
    try:
        qty_value = float(qty)
    except Exception:
        return None
    if qty_value.is_integer():
        qty_str = str(int(qty_value))
    else:
        qty_str = str(qty_value)
    normalized = _normalize_unit_type(unit_type)
    suffix = "g" if normalized == "g" else ("個" if normalized == "個" else ("切" if normalized == "切" else normalized))
    return f"{qty_str}{suffix}"


def _build_label_details(bag: dict) -> str:
    parts: list[str] = []
    area = _label_area_suffix(bag.get("area_id"), bag.get("area_name"))
    if area:
        parts.append(str(area))
    unit_str = _format_menu_unit(bag.get("menu_qty_per_serving"), bag.get("menu_unit_type"))
    if unit_str:
        parts.append(unit_str)
    temp = bag.get("menu_temp_type")
    if temp:
        parts.append(str(temp))
    return " / ".join(parts)


def _build_menu_name_aliases(value: object) -> list[str]:
    text = str(value or "").strip().strip("　")
    if not text:
        return []
    aliases = [text]
    match = _GARNISH_SPLIT_RE.search(text)
    if match:
        base = text[:match.start()].strip().strip("　")
        if base and base not in aliases:
            aliases.append(base)
        elif not base:
            garnish = text[match.end():].strip().strip("　")
            if garnish and garnish not in aliases:
                aliases.append(garnish)
    return aliases


def _source_snapshot(value):
    from src.services.order_workflow_v2_service import _canonical_payload_json
    return json.loads(_canonical_payload_json(value))


def _capture_output_sources(week_value, facility_id):
    return _source_snapshot({
        "week": week_value,
        "facility": facility_id,
        "items": _collect_current_menu_items_for_week(week_value, facility_id),
        "entries": _collect_current_menu_entries_for_week(week_value, facility_id),
        "rules": menu_rule_service.list_active_rules(),
        "defaults": [],
    })


def _read_captured_menu_defaults(names, facility_id, sources=None):
    names = list(dict.fromkeys(names))
    if sources is not None:
        with session_scope() as session:
            values, revisions = menu_service.resolve_menu_defaults_in_session(session, names, facility_id)
        current = _source_snapshot(values)
    else:
        current = _source_snapshot(_resolve_current_menu_defaults(names, facility_id))
        revisions = []
    if sources is not None:
        for read in sources["defaults"]:
            for name in set(names).intersection(read["names"]):
                if read["values"].get(name) != current.get(name):
                    raise ValueError("bagging_source_changed")
            old_revisions = dict(read["revisions"])
            if any(identity in old_revisions and old_revisions[identity] != revision for identity, revision in revisions):
                raise ValueError("bagging_source_changed")
            if read["names"] == names:
                if read["values"] != current:
                    raise ValueError("bagging_source_changed")
                return deepcopy(read["values"])
        sources["defaults"].append({"names": names, "values": current, "revisions": _source_snapshot(revisions)})
    return current


def _validate_output_sources(sources):
    current = _capture_output_sources(sources["week"], sources["facility"])
    for key in ("items", "entries", "rules"):
        if current[key] != sources[key]:
            raise ValueError("bagging_source_changed")
    for read in sources["defaults"]:
        with session_scope() as session:
            values, revisions = menu_service.resolve_menu_defaults_in_session(session, read["names"], sources["facility"])
        if _source_snapshot(values) != read["values"] or _source_snapshot(revisions) != read["revisions"]:
            raise ValueError("bagging_source_changed")


def _collect_current_menu_items_for_week(week, facility):
    return order_service._collect_menu_items_for_week(week, facility)


def _collect_current_menu_entries_for_week(week, facility):
    return order_service._collect_menu_entries_for_week(week, facility)


def _resolve_current_menu_defaults(names, facility):
    return menu_service.resolve_menu_defaults(names, facility)


def _menu_item_matches_context(item: dict, line: dict) -> tuple[int, int] | None:
    item_daypart = _normalize_delivery_daypart(item.get("daypart"))
    line_daypart = _normalize_delivery_daypart(line.get("daypart"))
    item_category = _normalize_delivery_category_label(item.get("category"))
    line_category = _normalize_delivery_category_label(line.get("menu_category"))
    item_diet = _normalize_delivery_diet_key(item.get("diet_type")) or ""
    line_diet = _normalize_delivery_diet_key(
        line.get("source_diet_type") or line.get("diet_type") or line.get("menu_diet_type")
    ) or ""
    score = 0
    specificity = 0
    if item_daypart:
        specificity += 1
        if line_daypart and item_daypart == line_daypart:
            score += 80
        elif line_daypart:
            return None
    if item_category:
        specificity += 1
        if line_category and item_category == line_category:
            score += 40
        elif line_category and _is_specific_delivery_category(item_category):
            score -= 4
    if item_diet:
        specificity += 1
        if line_diet and item_diet == line_diet:
            score += 20
        elif item_diet == "soft_mixer" and line_diet in {"soft", "mixer", "soft_mixer"}:
            score += 18
        elif line_diet == "soft_mixer" and item_diet in {"soft", "mixer", "soft_mixer"}:
            score += 18
        elif line_diet and item_diet not in {"regular", "常食", "普通食"}:
            return None
        elif line_diet:
            score -= 2
    return score, specificity


def _select_menu_item_for_line(line: dict, menu_items_by_key: dict[str, list[dict]]) -> dict | None:
    name_key = _normalize_menu_key(line.get("menu_name"))
    candidates = menu_items_by_key.get(name_key) or []
    if not candidates:
        return None
    ranked: list[tuple[tuple[int, int], dict]] = []
    for item in candidates:
        score = _menu_item_matches_context(item, line)
        if score is not None:
            ranked.append((score, item))
    if not ranked:
        return None
    best_rank = max(rank for rank, _item in ranked)
    best: list[dict] = []
    for rank, item in ranked:
        if rank == best_rank and item not in best:
            best.append(item)
    if len(best) != 1:
        raise ValueError("monthly_menu_item_source_ambiguous")
    return best[0]


def _apply_menu_overrides(lines: list[dict], menu_items: list[dict], *, apply_category: bool = True) -> list[dict]:
    if not menu_items:
        return lines
    index: dict[str, list[dict]] = {}
    for item in menu_items:
        for alias in _build_menu_name_aliases(item.get("name")):
            key = _normalize_menu_key(alias)
            if key:
                index.setdefault(key, []).append(item)
    if not index:
        return lines
    enriched: list[dict] = []
    for line in lines:
        item = _select_menu_item_for_line(line, index)
        if not item:
            enriched.append(line)
            continue
        updated = dict(line)
        if item.get("daypart") and not updated.get("daypart"):
            updated["daypart"] = item.get("daypart")
        item_category = _normalize_delivery_category_label(item.get("category"))
        if apply_category and not _derived_accessory(line) and item_category and (
            _is_specific_delivery_category(item_category)
            or not _is_specific_delivery_category(updated.get("menu_category"))
        ):
            updated["menu_category"] = item_category
        schedule_only = monthly_entry_diet_priority(
            item.get('diet_type'), line.get('source_diet_type') or line.get('diet_type')
        ) == 4
        if item.get("unit_type") and not schedule_only:
            updated["menu_unit_type"] = item.get("unit_type")
        if item.get("qty_per_serving") is not None and not schedule_only:
            updated["menu_qty_per_serving"] = item.get("qty_per_serving")
            updated["_menu_qty_source_daypart"] = item.get("daypart")
            updated["_menu_qty_source_category"] = item.get("category")
            updated["_monthly_menu_item_override_applied"] = True
        if item.get("bag_max_qty") is not None:
            updated["menu_bag_max_qty"] = item.get("bag_max_qty")
        if item.get("bag_max_unit"):
            updated["menu_bag_max_unit"] = item.get("bag_max_unit")
        if item.get("temp_type"):
            updated["menu_temp_type"] = item.get("temp_type")
        if item.get("condiments") is not None:
            updated["condiments"] = item.get("condiments")
        enriched.append(updated)
    return enriched


def _apply_menu_snapshot(lines: list[dict], snapshot_items: dict) -> list[dict]:
    if not snapshot_items:
        return lines
    index: dict[str, dict] = {}
    for name, item in snapshot_items.items():
        for alias in _build_menu_name_aliases(name):
            key = _normalize_menu_key(alias)
            if key and key not in index:
                index[key] = item
    enriched: list[dict] = []
    for line in lines:
        if _derived_accessory(line):
            # A saved parent snapshot is not the derived component's current source.
            enriched.append(line)
            continue
        name_key = _normalize_menu_key(line.get("menu_name"))
        item = index.get(name_key)
        if not item:
            enriched.append(line)
            continue
        updated = dict(line)
        if item.get("daypart") and not updated.get("daypart"):
            updated["daypart"] = item.get("daypart")
        item_category = _normalize_delivery_category_label(item.get("category"))
        if item_category and (
            _is_specific_delivery_category(item_category)
            or not _is_specific_delivery_category(updated.get("menu_category"))
        ):
            updated["menu_category"] = item_category
        schedule_only = monthly_entry_diet_priority(
            item.get('diet_type'), line.get('source_diet_type') or line.get('diet_type')
        ) == 4
        if item.get("unit_type") and not schedule_only:
            updated["menu_unit_type"] = item.get("unit_type")
        if item.get("qty_per_serving") is not None and not schedule_only:
            updated["menu_qty_per_serving"] = item.get("qty_per_serving")
            updated["_menu_qty_source_daypart"] = item.get("daypart")
            updated["_menu_qty_source_category"] = item.get("category")
            updated["_monthly_menu_item_override_applied"] = True
        if item.get("bag_max_qty") is not None:
            updated["menu_bag_max_qty"] = item.get("bag_max_qty")
        if item.get("bag_max_unit"):
            updated["menu_bag_max_unit"] = item.get("bag_max_unit")
        if item.get("temp_type"):
            updated["menu_temp_type"] = item.get("temp_type")
        if item.get("condiments") is not None:
            updated["condiments"] = item.get("condiments")
        enriched.append(updated)
    return enriched




def _captured_monthly_categories(menu_entries: list[dict]) -> dict:
    slots = {}
    for entry in menu_entries:
        menu_date = _ensure_date(entry.get("menu_date"))
        daypart = _normalize_output_daypart(entry.get("daypart"))
        slot = entry.get("slot_index")
        if menu_date is None or not daypart or type(slot) is not int or slot < 0:
            raise ValueError("delivery_monthly_slot_required")
        key = (menu_date.isoformat(), daypart, slot)
        category = _menu_entry_category_label(entry)
        if key in slots and slots[key] != category:
            raise ValueError("delivery_monthly_slot_ambiguous")
        slots[key] = category
    breakfast_mains = set()
    for key, category in slots.items():
        if key[1] == "朝" and category == "主菜":
            breakfast_mains.add(key)
    for key in breakfast_mains:
        slots[key] = "副菜1"
    sides = {}
    for (menu_date, daypart, slot), category in slots.items():
        if category == "副菜" or category in {"副菜1", "副菜2", "副菜3"}:
            sides.setdefault((menu_date, daypart), []).append(slot)
    for (menu_date, daypart), indexes in sides.items():
        assigned = {
            slots[(menu_date, daypart, slot)]
            for slot in indexes
            if slots[(menu_date, daypart, slot)] != "副菜"
        }
        for number, slot in enumerate(sorted(indexes), 1):
            key = (menu_date, daypart, slot)
            if slots[key] != "副菜":
                continue
            resolved = f"副菜{number}"
            if resolved in assigned:
                raise ValueError("delivery_monthly_slot_ambiguous")
            slots[key] = resolved
    return slots


def _normalize_output_daypart(value: object) -> str:
    return daily_output_override_service.normalize_override_daypart(value)


def _menu_entry_category_label(entry: dict) -> str:
    if entry.get("category") in {"主A", "主Ａ", "副菜"}:
        return entry["category"]
    normalized = _normalize_delivery_category_label(entry.get("category"))
    if normalized in {"副菜1", "副菜2", "副菜3", "主菜", "副菜", "主食"}:
        return normalized
    raise ValueError("delivery_menu_category_unresolved")


def _is_specific_delivery_category(value: object) -> bool:
    return _normalize_delivery_category_label(value) in {"副菜1", "副菜2", "副菜3", "主菜", "主A", "主Ａ"}


def _monthly_entry_diet_matches_line(entry_diet: object, line_diet: object) -> bool:
    if isinstance(entry_diet, dict):
        entry_key = _normalize_delivery_diet_key(entry_diet.get("diet_type"))
    else:
        entry_key = _normalize_delivery_diet_key(entry_diet)
    line_key = _normalize_delivery_diet_key(line_diet) or "regular"
    return monthly_entry_diet_priority(entry_key,line_key) < 99


def _monthly_entry_line_diet(line: dict) -> str:
    return _normalize_delivery_diet_key(line.get("source_diet_type") or line.get("diet_type")) or "regular"


def _derived_accessory(line: dict) -> bool:
    if not line.get("parent_menu_name") and not line.get("_derived_accessory_kind"):
        return False
    if not str(line.get("parent_menu_name") or "").strip() or not _is_daily_label_garnish_category(line.get("menu_category")) or not str(line.get("menu_name") or "").strip():
        raise ValueError("derived_accessory_identity_unresolved")
    return True


def _canonical_monthly_entry_menu_name(entry: dict, line: dict) -> str | None:
    if str(line.get("menu_category") or "").strip() == "添え":
        return None
    base_name, _garnish_name = _split_garnish_name(entry.get("name"))
    return base_name or str(entry.get("name") or "").strip() or None


def _monthly_entry_diet_priority(entry: dict, line_diet: object) -> int:
    entry_key = _normalize_delivery_diet_key(entry.get("diet_type")) or ""
    line_key = _normalize_delivery_diet_key(line_diet) or "regular"
    return monthly_entry_diet_priority(entry_key,line_key)


def _build_monthly_entry_physical_rows(
    menu_entries: list[dict],
    lines: list[dict] | None = None,
) -> list[list[dict]]:
    grouped: dict[tuple[str, str, int], list[dict]] = {}
    for entry in menu_entries:
        menu_date = _ensure_date(entry.get("menu_date"))
        daypart = _normalize_output_daypart(entry.get("daypart"))
        slot = entry.get("slot_index")
        if menu_date is None or daypart not in {"朝", "昼", "夕"} or type(slot) is not int or slot < 0:
            raise ValueError("monthly_entry_source_row_unresolved")
        key = (menu_date.isoformat(), daypart, slot)
        row = grouped.setdefault(key, [])
        diet = _normalize_delivery_diet_key(entry.get("diet_type"))
        if not diet or any(_normalize_delivery_diet_key(existing.get("diet_type")) == diet for existing in row):
            raise ValueError("monthly_entry_source_row_unresolved")
        row.append(entry)
    rows = [grouped[key] for key in sorted(grouped, key=lambda key: (key[0], {"朝": 0, "昼": 1, "夕": 2}[key[1]], key[2]))]
    for line in lines or []:
        index = line.get("source_row_index")
        if index is not None and (type(index) is not int or index < 0 or index >= len(rows)):
            raise ValueError("monthly_entry_source_row_unresolved")
    return rows


def _resolve_monthly_entry_by_source_row(line: dict, physical_rows: list[list[dict]]) -> dict | None:
    source_row_raw = line.get("source_row_index")
    if source_row_raw is not None and type(source_row_raw) is not int:
        raise ValueError("monthly_entry_source_row_unresolved")
    source_row_index = source_row_raw
    if source_row_index is None:
        return None
    if source_row_index < 0 or source_row_index >= len(physical_rows):
        raise ValueError("monthly_entry_source_row_unresolved")
    candidates = [
        entry
        for entry in physical_rows[source_row_index]
        if _monthly_entry_diet_matches_line(entry, _monthly_entry_line_diet(line))
    ]
    if not candidates:
        raise ValueError("monthly_entry_source_row_unresolved")
    line_diet = _monthly_entry_line_diet(line)
    best_priority = min(_monthly_entry_diet_priority(entry, line_diet) for entry in candidates)
    selected = [entry for entry in candidates if _monthly_entry_diet_priority(entry, line_diet) == best_priority]
    if len(selected) != 1:
        raise ValueError("monthly_entry_source_row_unresolved")
    line_date = _ensure_date(line.get("date"))
    if line_date is None or line_date != _ensure_date(selected[0].get("menu_date")):
        raise ValueError("monthly_entry_source_row_unresolved")
    line_daypart = _normalize_output_daypart(line.get("daypart"))
    if line_daypart not in {"朝", "昼", "夕"} or line_daypart != _normalize_output_daypart(selected[0].get("daypart")):
        raise ValueError("monthly_entry_source_row_unresolved")
    return selected[0]


def _build_menu_entry_indexes(
    menu_entries: list[dict],
) -> tuple[dict[tuple[str, str, str, str], dict], dict[tuple[str, str, str], dict]]:
    by_exact: dict[tuple[str, str, str, str], dict] = {}
    by_date_name: dict[tuple[str, str, str], dict | None] = {}
    for entry in menu_entries:
        menu_date = str(entry.get("menu_date") or "").strip()
        menu_name = str(entry.get("name") or "").strip()
        daypart = _normalize_output_daypart(entry.get("daypart"))
        diet_key = _normalize_delivery_diet_key(entry.get("diet_type")) or ""
        if not menu_date or not menu_name:
            continue
        for alias in _build_menu_name_aliases(menu_name):
            alias_key = _normalize_menu_key(alias)
            if not alias_key:
                continue
            if daypart:
                by_exact[(menu_date, daypart, alias_key, diet_key)] = entry
            date_name_key = (menu_date, alias_key, diet_key)
            existing = by_date_name.get(date_name_key)
            if existing is None:
                by_date_name[date_name_key] = entry
            elif existing != entry:
                by_date_name[date_name_key] = {}
    resolved_by_date_name = {
        key: value
        for key, value in by_date_name.items()
        if isinstance(value, dict) and value
    }
    return by_exact, resolved_by_date_name


def _apply_menu_entry_overrides(lines: list[dict], menu_entries: list[dict]) -> list[dict]:
    if not menu_entries:
        return lines
    by_exact, by_date_name = _build_menu_entry_indexes(menu_entries)
    captured_categories = _captured_monthly_categories(menu_entries)
    physical_rows = _build_monthly_entry_physical_rows(menu_entries, lines)
    if not by_exact and not by_date_name and not physical_rows:
        return lines
    enriched: list[dict] = []
    for line in lines:
        menu_name_key = _normalize_menu_key(line.get("menu_name"))
        line_date = _ensure_date(line.get("date"))
        date_key = line_date.isoformat() if line_date else ""
        daypart = _normalize_output_daypart(line.get("daypart"))
        line_diet_key = _monthly_entry_line_diet(line)
        entry = _resolve_monthly_entry_by_source_row(line, physical_rows)
        if _derived_accessory(line):
            if entry is None:
                raise ValueError("derived_accessory_parent_unresolved")
            parent, garnish = _split_garnish_name(entry.get("name"))
            if (
                _normalize_menu_key(parent) != _normalize_menu_key(line["parent_menu_name"])
                or _ensure_date(entry.get("menu_date")) != line_date
                or _normalize_output_daypart(entry.get("daypart")) != daypart
                or not str(line.get("menu_name") or "").strip()
                or (line.get("bag_type") != "condiment" and _normalize_menu_key(garnish) != menu_name_key)
            ):
                raise ValueError("derived_accessory_parent_unresolved")
            updated = dict(line)
            if entry.get("_exclude_from_outputs"):
                updated["_exclude_from_outputs"] = True
            enriched.append(updated)
            continue
        if isinstance(entry, dict) and entry.get("_exclude_from_outputs"):
            updated = dict(line)
            updated["_exclude_from_outputs"] = True
            updated["_monthly_entry_override_applied"] = True
            enriched.append(updated)
            continue
        if date_key and daypart and menu_name_key:
            if entry is None:
                entry = by_exact.get((date_key, daypart, menu_name_key, line_diet_key))
            if entry is None and line_diet_key in {"soft", "mixer"}:
                entry = by_exact.get((date_key, daypart, menu_name_key, "soft_mixer"))
            if entry is None:
                entry = by_exact.get((date_key, daypart, menu_name_key, ""))
        if entry is None and date_key and menu_name_key:
            entry = by_date_name.get((date_key, menu_name_key, line_diet_key))
            if entry is None and line_diet_key in {"soft", "mixer"}:
                entry = by_date_name.get((date_key, menu_name_key, "soft_mixer"))
            if entry is None:
                entry = by_date_name.get((date_key, menu_name_key, ""))
        if entry is not None and not _monthly_entry_diet_matches_line(entry.get("diet_type"), line_diet_key):
            entry = None
        if not entry:
            enriched.append(line)
            continue
        updated = dict(line)
        if entry.get("daypart") and not daypart:
            updated["daypart"] = _normalize_output_daypart(entry.get("daypart"))
        entry_menu_name = _canonical_monthly_entry_menu_name(entry, updated)
        if entry_menu_name:
            updated["menu_name"] = entry_menu_name
        entry_date = _ensure_date(entry.get("menu_date"))
        entry_category = captured_categories[(entry_date.isoformat(), _normalize_output_daypart(entry.get("daypart")), entry["slot_index"])]
        if entry_category:
            updated["menu_category"] = entry_category
        updated["_monthly_entry_raw_category"] = _menu_entry_category_label(entry)
        updated["_monthly_entry_override_applied"] = True
        updated["_monthly_entry_slot_index"] = entry.get("slot_index")
        updated["_monthly_entry_resolved_category"] = entry_category
        enriched.append(updated)
    return enriched


def _normalize_category_key(value: object) -> str:
    return str(value or "").strip()


def _clear_stale_menu_qty_from_monthly_entry(lines: list[dict]) -> list[dict]:
    enriched: list[dict] = []
    for line in lines:
        if (
            not line.get("_monthly_entry_override_applied")
            or line.get("_monthly_menu_item_override_applied")
            or line.get("menu_qty_per_serving") is None
        ):
            enriched.append(line)
            continue
        source_daypart = _normalize_output_daypart(line.get("_menu_qty_source_daypart"))
        current_daypart = _normalize_output_daypart(line.get("daypart"))
        source_category = _normalize_category_key(line.get("_menu_qty_source_category"))
        current_category = _normalize_category_key(line.get("menu_category"))
        daypart_conflict = bool(source_daypart and current_daypart and source_daypart != current_daypart)
        category_conflict = bool(source_category and current_category and source_category != current_category)
        if not daypart_conflict and not category_conflict:
            enriched.append(line)
            continue
        updated = dict(line)
        updated["menu_qty_per_serving"] = None
        enriched.append(updated)
    return enriched


def _apply_garnish_defaults(lines: list[dict]) -> list[dict]:
    for line in lines:
        if not _derived_accessory(line):
            continue
        quantity = line.get("menu_qty_per_serving")
        unit = line.get("menu_unit_type")
        if type(quantity) not in {int, float} or not math.isfinite(quantity) or quantity < 0 or not isinstance(unit, str) or not unit.strip():
            raise ValueError("derived_accessory_amount_unresolved")
    return lines


def _line_order_key(line: dict) -> tuple[int, str]:
    raw_index = line.get("_order_index")
    if raw_index is None:
        raw_index = line.get("source_row_index")
    try:
        order_index = int(raw_index)
    except Exception:
        order_index = 1_000_000
    return order_index, str(line.get("menu_name") or "")


def _apply_garnish_parent_categories(lines: list[dict]) -> list[dict]:
    grouped: dict[tuple[Any, str], list[dict]] = {}
    for line in lines:
        daypart = _normalize_output_daypart(line.get("daypart"))
        if not daypart:
            continue
        grouped.setdefault((line.get("date"), daypart), []).append(line)

    parent_by_id: dict[int, str] = {}
    for daypart_lines in grouped.values():
        current_parent = ""
        for line in sorted(daypart_lines, key=_line_order_key):
            category = _normalize_delivery_category_label(line.get("menu_category"))
            if _is_daily_label_garnish_category(category):
                if current_parent:
                    parent_by_id[id(line)] = current_parent
                continue
            normalized = _normalize_daily_label_category_text(category)
            if normalized.startswith("主菜") or normalized.startswith("副菜"):
                current_parent = normalized

    enriched: list[dict] = []
    for line in lines:
        if (
            _is_daily_label_garnish_category(line.get("menu_category"))
            and not line.get("parent_menu_category")
            and parent_by_id.get(id(line))
        ):
            updated = dict(line)
            updated["parent_menu_category"] = parent_by_id[id(line)]
            enriched.append(updated)
        else:
            enriched.append(line)
    return enriched


def _apply_label_meal_slot_categories(lines: list[dict]) -> list[dict]:
    slot_by_id: dict[int, str] = {}
    for line in lines:
        if line.get("_exclude_from_outputs"):
            continue
        category = _normalize_delivery_category_label(line.get("menu_category"))
        if _is_daily_label_garnish_category(category):
            continue
        if line.get("_monthly_entry_override_applied"):
            raw = line.get("_monthly_entry_raw_category")
            if (raw == "主菜" and _normalize_output_daypart(line.get("daypart")) == "朝"
                    and "_monthly_entry_resolved_category" in line):
                resolved = line.get("_monthly_entry_resolved_category")
                if resolved != "副菜1":
                    raise ValueError("delivery_monthly_slot_required")
                slot_by_id[id(line)] = resolved
                continue
            if _is_specific_delivery_category(raw) or raw == "主食":
                slot_by_id[id(line)] = raw
                continue
            if raw == "副菜":
                resolved = line.get("_monthly_entry_resolved_category")
                if not isinstance(resolved, str) or not resolved.startswith("副菜") or not resolved[2:].isdigit() or int(resolved[2:]) < 1:
                    raise ValueError("delivery_monthly_slot_required")
                slot_by_id[id(line)] = resolved
                continue
            raise ValueError("delivery_menu_category_unresolved")
        if not _is_specific_delivery_category(category) and category != "主食":
            raise ValueError("delivery_monthly_category_required")
        slot_by_id[id(line)] = line["menu_category"]

    enriched: list[dict] = []
    for line in lines:
        slot = slot_by_id.get(id(line))
        if slot:
            updated = dict(line)
            updated["menu_category"] = slot
            enriched.append(updated)
        else:
            enriched.append(line)
    return enriched


def _apply_menu_master_defaults(
    lines: list[dict],
    facility_id: str | None,
    *,
    apply_category: bool = True,
    sources: dict | None = None,
) -> list[dict]:
    menu_names = [str(line.get("menu_name") or "").strip() for line in lines if str(line.get("menu_name") or "").strip()]
    garnish_lookup_map = {
        name: garnish_master_lookup_names(name)
        for line in lines
        if line.get("_derived_accessory_kind") == "garnish"
        and (name := str(line.get("menu_name") or "").strip())
    }
    for candidates in garnish_lookup_map.values():
        menu_names.extend(candidates)
    defaults = _read_captured_menu_defaults(menu_names, facility_id, sources)
    if not defaults:
        return lines
    enriched: list[dict] = []
    for line in lines:
        name = str(line.get("menu_name") or "").strip()
        payload = defaults.get(name) or {}
        if line.get("_derived_accessory_kind") == "garnish":
            candidates = [defaults.get(candidate) or {} for candidate in garnish_lookup_map.get(name, [name])]
            payload = next(
                (item for item in candidates if item.get("qty_per_serving") is not None and item.get("unit_type")),
                next((item for item in candidates if item), {}),
            )
        if not payload:
            enriched.append(line)
            continue
        updated = dict(line)
        if not updated.get("menu_unit_type") and payload.get("unit_type"):
            updated["menu_unit_type"] = payload.get("unit_type")
        if updated.get("menu_qty_per_serving") is None and payload.get("qty_per_serving") is not None:
            updated["menu_qty_per_serving"] = payload.get("qty_per_serving")
        if not updated.get("menu_temp_type") and payload.get("temp_type"):
            updated["menu_temp_type"] = payload.get("temp_type")
        if payload.get("condiments") is not None:
            updated["condiments"] = payload.get("condiments")
        payload_category = _normalize_delivery_category_label(payload.get("category"))
        if apply_category and not _derived_accessory(line) and not updated.get("_monthly_entry_override_applied") and payload_category and (
            _is_specific_delivery_category(payload_category)
            or not _is_specific_delivery_category(updated.get("menu_category"))
        ):
            updated["menu_category"] = payload_category
        enriched.append(updated)
    return enriched


def _normalize_condiments(value: object) -> list[str]:
    if not value:
        return []
    if isinstance(value, list):
        return [str(v).strip() for v in value if str(v).strip()]
    if isinstance(value, str):
        return [value.strip()] if value.strip() else []
    return []


def _apply_condiment_lines(lines: list[dict]) -> list[dict]:
    enriched: list[dict] = []
    for line in lines:
        updated = dict(line)
        condiments = _normalize_condiments(updated.get("condiments"))
        if condiments and not updated.get("note"):
            if any("ソース" in label for label in condiments):
                updated["note"] = "ソース"
        enriched.append(updated)
        if not condiments:
            continue
        for label in condiments:
            condiment_line = dict(updated)
            condiment_line["menu_name"] = label
            condiment_line["menu_category"] = "添え"
            condiment_line["_derived_accessory_kind"] = "condiment"
            condiment_line["parent_menu_name"] = updated.get("menu_name")
            condiment_line["parent_menu_category"] = updated.get("menu_category")
            condiment_line["condiments"] = []
            condiment_line["bag_type"] = "condiment"
            for field in (
                "menu_qty_per_serving",
                "menu_unit_type",
                "menu_temp_type",
                "actual_amount",
                "actual_unit_type",
                "menu_bag_max_qty",
                "menu_bag_max_unit",
                "_menu_qty_source_daypart",
                "_menu_qty_source_category",
                "_monthly_menu_item_override_applied",
            ):
                condiment_line.pop(field, None)
            enriched.append(condiment_line)
    return enriched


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


def _resolve_bag_types(facility_config: dict | None) -> list[dict]:
    bag_types = []
    if isinstance(facility_config, dict):
        bag_types = facility_config.get("bag_types") or []
    if not isinstance(bag_types, list):
        return []
    normalized: list[dict] = []
    for entry in bag_types:
        if not isinstance(entry, dict):
            continue
        bag_id = entry.get("bag_type_id")
        max_qty = entry.get("max_qty")
        unit = entry.get("unit")
        if not bag_id or max_qty is None:
            continue
        try:
            max_qty_value = float(max_qty)
        except Exception:
            continue
        normalized.append(
            {
                "bag_type_id": str(bag_id),
                "label": entry.get("label") or str(bag_id),
                "max_qty": max_qty_value,
                "unit": _normalize_unit_type(unit or "g") or "g",
            }
        )
    normalized.sort(key=lambda item: item["max_qty"])
    return normalized


def _apply_bag_size_defaults(lines: list[dict], bag_types: list[dict]) -> list[dict]:
    if not bag_types:
        return lines
    largest_by_unit: dict[str, dict] = {}
    for entry in bag_types:
        unit = _normalize_unit_type(entry.get("unit")) or "g"
        selected = largest_by_unit.get(unit)
        if not selected or float(entry.get("max_qty", 0)) > float(selected.get("max_qty", 0)):
            largest_by_unit[unit] = entry
    for line in lines:
        if line.get("bag_type") == "condiment":
            continue
        unit = _normalize_unit_type(line.get("menu_unit_type"))
        if not unit:
            continue
        if line.get("menu_bag_max_qty") is not None:
            continue
        largest = largest_by_unit.get(unit)
        if not largest:
            continue
        line["menu_bag_max_qty"] = largest["max_qty"]
        line["menu_bag_max_unit"] = largest.get("unit") or unit
    return lines


def _assign_bag_type_for_bags(bags: list[dict], bag_types: list[dict]) -> list[dict]:
    if not bag_types:
        return bags
    bag_types_by_unit: dict[str, list[dict]] = {}
    for entry in bag_types:
        unit = _normalize_unit_type(entry.get("unit")) or "g"
        bag_types_by_unit.setdefault(unit, []).append(entry)
    for entries in bag_types_by_unit.values():
        entries.sort(key=lambda item: item["max_qty"])
    for bag in bags:
        if bag.get("bag_type") == "condiment":
            continue
        unit = _normalize_unit_type(bag.get("menu_unit_type"))
        per_qty = bag.get("menu_qty_per_serving")
        servings = bag.get("quantity")
        if not unit or per_qty is None or servings is None:
            if not bag.get("bag_type"):
                bag["bag_type"] = "standard"
            continue
        candidates = bag_types_by_unit.get(unit)
        if not candidates:
            if not bag.get("bag_type"):
                bag["bag_type"] = "standard"
            continue
        try:
            total_weight = float(per_qty) * float(servings)
        except Exception:
            if not bag.get("bag_type"):
                bag["bag_type"] = "standard"
            continue
        selected = None
        for entry in candidates:
            if total_weight <= entry["max_qty"]:
                selected = entry
                break
        if not selected:
            selected = candidates[-1]
        bag["bag_type"] = selected["bag_type_id"]
    return bags


def _exception_applies(rule: dict, line: dict) -> bool:
    menu_pattern = rule.get("menu_pattern")
    if menu_pattern:
        if not _match_menu_pattern(line.get("menu_name") or "", menu_pattern, rule.get("match_type")):
            return False
    if rule.get("daypart") and rule.get("daypart") != line.get("daypart"):
        return False
    if rule.get("diet_type") and rule.get("diet_type") != line.get("diet_type"):
        return False
    if rule.get("category") and rule.get("category") != line.get("menu_category"):
        return False
    return True


def _apply_bagging_exceptions(lines: list[dict], facility_config: dict | None) -> list[dict]:
    if not isinstance(facility_config, dict):
        return lines
    exceptions = facility_config.get("bagging_exceptions") or []
    if not isinstance(exceptions, list) or not exceptions:
        return lines
    enriched = [dict(line) for line in lines]
    for rule in exceptions:
        if not isinstance(rule, dict):
            continue
        rule_type = rule.get("type") or rule.get("id")
        if rule_type == "quantity_multiplier":
            multiplier = rule.get("multiplier")
            try:
                multiplier = float(multiplier)
            except Exception:
                continue
            if multiplier <= 0:
                continue
            for line in enriched:
                if not _exception_applies(rule, line):
                    continue
                if line.get("quantity_original") is not None:
                    line["quantity_original"] = float(line["quantity_original"]) * multiplier
                if line.get("quantity_corrected") is not None:
                    line["quantity_corrected"] = float(line["quantity_corrected"]) * multiplier
                line.setdefault("change_note", "袋分け例外適用")
    return enriched


def build_order_lines_for_outputs(
    order: dict,
    *,
    include_expanded_copy: bool = True,
    timings: dict[str, float] | None = None,
    producer_candidate: dict | None = None,
    accepted_candidate: dict | None = None,
    include_daily_overrides: bool = True,
) -> list[dict]:
    from copy import deepcopy
    if producer_candidate is None:
        accepted = accepted_candidate if accepted_candidate is not None else _accepted_output_candidate(order)
        lines = accepted.get("output_lines")
        if not isinstance(lines, list):
            raise ValueError("accepted output-lines receipt missing")
        copied = deepcopy(lines)
        if not include_daily_overrides:
            return daily_output_override_service.restore_original_lines(copied)
        configured = accepted.get("configured_input")
        facility = configured.get("facility") if isinstance(configured, dict) else None
        facility_id = facility.get("facility_id") if isinstance(facility, dict) else None
        if not isinstance(facility_id, str) or not facility_id.strip():
            raise ValueError("accepted output facility receipt missing")
        return daily_output_override_service.apply_overrides_to_lines(copied, facility_id)
    configured = producer_candidate.get("configured_input")
    if not isinstance(configured, dict) or not isinstance(configured.get("facility"), dict) or not isinstance(configured.get("policy"), dict):
        raise ValueError("bagging captured configuration required")
    total_started = time.perf_counter()
    facility_id = configured["facility"].get("facility_id")
    if not isinstance(facility_id, str) or not facility_id.strip():
        raise ValueError("bagging captured facility receipt missing")
    week_value = (
        str(order.get("stored_week_value") or "").strip()
        or str(order.get("week_value") or "").strip()
        or str(order.get("persisted_week_value") or "").strip()
        or str(order.get("week") or "").strip()
        or str(order.get("week_code") or "").strip()
    )
    facility_config_started = time.perf_counter()
    facility_config = deepcopy(configured["facility"])
    if timings is not None:
        timings["build_order_lines_facility_config_ms"] = round(
            (time.perf_counter() - facility_config_started) * 1000,
            1,
        )
    raw_lines = deepcopy(producer_candidate.get("lines"))
    if not isinstance(raw_lines, list):
        raise ValueError("bagging captured lines missing")
    enrich_started = time.perf_counter()
    raw_lines = order_service._apply_change_override_priority_to_lines(raw_lines)  # noqa: SLF001
    raw_lines = _apply_garnish_lines(raw_lines)
    if timings is not None:
        timings["build_order_lines_pre_menu_ms"] = round(
            (time.perf_counter() - enrich_started) * 1000,
            1,
        )
    menu_items_started = time.perf_counter()
    sources = _capture_output_sources(week_value, facility_id)
    producer_candidate["output_source_snapshot"] = sources
    menu_items = deepcopy(sources["items"])
    if timings is not None:
        timings["build_order_lines_menu_items_ms"] = round(
            (time.perf_counter() - menu_items_started) * 1000,
            1,
        )
    menu_entries_started = time.perf_counter()
    menu_entries = deepcopy(sources["entries"])
    producer_candidate["output_menu_entries"] = deepcopy(menu_entries)
    if timings is not None:
        timings["build_order_lines_menu_entries_ms"] = round(
            (time.perf_counter() - menu_entries_started) * 1000,
            1,
        )
    snapshot_started = time.perf_counter()
    snapshot = get_order_menu_snapshot(order.get("id"))
    if timings is not None:
        timings["build_order_lines_snapshot_ms"] = round(
            (time.perf_counter() - snapshot_started) * 1000,
            1,
        )
    snapshot_items = snapshot.get("menu_items") if isinstance(snapshot, dict) else None
    if snapshot_items:
        order_lines = _apply_menu_snapshot(raw_lines, snapshot_items)
    else:
        order_lines = raw_lines
    overrides_started = time.perf_counter()
    order_lines = _apply_menu_entry_overrides(order_lines, menu_entries)
    order_lines = _apply_output_diet_type_overrides(order_lines, facility_config)
    # Current monthly/menu-master settings must win over stale confirmed snapshots.
    order_lines = _apply_menu_overrides(order_lines, menu_items)
    order_lines = _apply_menu_entry_overrides(order_lines, menu_entries)
    order_lines = _apply_menu_overrides(order_lines, menu_items)
    order_lines = _clear_stale_menu_qty_from_monthly_entry(order_lines)
    order_lines = _apply_menu_rules(order_lines, facility_id, rules=sources["rules"])
    order_lines = _apply_menu_master_defaults(order_lines, facility_id, sources=sources)
    order_lines = (daily_output_override_service.apply_overrides_to_lines(order_lines, facility_id)
                   if include_daily_overrides else daily_output_override_service.restore_original_lines(order_lines))
    order_lines = _apply_bagging_exceptions(order_lines, facility_config)
    order_lines = _apply_condiment_lines(order_lines)
    order_lines = _apply_garnish_parent_categories(order_lines)
    order_lines = _apply_menu_master_defaults(order_lines, facility_id, sources=sources)
    order_lines = _apply_garnish_defaults(order_lines)
    order_lines = _apply_label_meal_slot_categories(order_lines)
    bag_types = _resolve_bag_types(facility_config)
    order_lines = _apply_bag_size_defaults(order_lines, bag_types)
    if timings is not None:
        timings["build_order_lines_apply_overrides_ms"] = round(
            (time.perf_counter() - overrides_started) * 1000,
            1,
        )
        timings["build_order_lines_total_ms"] = round(
            (time.perf_counter() - total_started) * 1000,
            1,
        )
    return order_lines


def _accepted_output_candidate(order: dict, *, write_session=None) -> dict:
    order_id = str(order.get("id") or "").strip()
    if not order_id:
        raise ValueError("accepted output order missing")
    with (nullcontext(write_session) if write_session is not None else session_scope()) as session, session.no_autoflush:
        from src.services.initial_saved_import_service import get_binding, output_candidate
        imported = get_binding(session, order_id, template_version_id=order.get("template_version_id"))
        if imported is not None:
            return output_candidate(imported)
        workflow = session.get(OrderWorkflowState, order_id)
        if workflow is None or not workflow.draft_id:
            raise ValueError("accepted saved sheet missing")
        draft = session.get(OrderSheetDraft, workflow.draft_id)
        if draft is None or draft.order_id != order_id:
            raise ValueError("accepted saved sheet mismatch")
        if not draft.template_version_id or workflow.template_version_id != draft.template_version_id:
            raise ValueError("accepted template identity missing or mismatched")
        candidate = _workflow_v2_materialization_candidate(session, order, workflow, draft)
        _validate_accepted_read_receipt(session, order_id, workflow, draft, candidate)
        return candidate


def _validate_accepted_read_receipt(session, order_id, workflow, draft, candidate):
    from src.services.workflow_attempt_guard_service import snapshots_equal
    order = session.get(Order, order_id)
    evidence = session.get(OrderOcrEvidenceRun, workflow.evidence_run_id) if workflow.evidence_run_id else None
    if (
        order is None or evidence is None or evidence.order_id != order_id
        or draft.base_evidence_run_id != evidence.id
        or evidence.template_version_id != draft.template_version_id
        or order.template_version_id != draft.template_version_id
        or not isinstance(draft.draft_sheet_json, dict)
        or any(draft.draft_sheet_json.get(key) and draft.draft_sheet_json[key] != evidence.id
               for key in ("base_evidence_run_id", "evidence_run_id"))
    ):
        raise ValueError("output original saved sheet identity mismatch")
    current_input = {
        "draft_id": draft.id, "evidence_run_id": evidence.id,
        "draft": {"draft_sheet_json": draft.draft_sheet_json, "template_version_id": draft.template_version_id},
    }
    meta = (workflow.secondary_actions_json or {}).get("workflow_v2", {})
    bagging = session.get(OrderBaggingResult, meta["bagging_result_id"]) if meta.get("bagging_result_id") else None
    if bagging is None or bagging.source_ocr_result_id != evidence.id:
        raise ValueError("output original saved sheet identity mismatch")
    output_record = session.get(OrderOutputBundle, meta["output_bundle_id"]) if meta.get("output_bundle_id") else None
    output = output_record.payload_json if output_record is not None else None
    if (workflow.confirmed_snapshot_id or workflow.state == "confirmed" or order.status == "確定"
            or meta.get("confirmed_snapshot_id") or (isinstance(output, dict) and output.get("confirmed_snapshot_id"))):
        snapshot = session.get(OrderConfirmedSnapshot, workflow.confirmed_snapshot_id) if workflow.confirmed_snapshot_id else None
        _validate_accepted_confirmed_receipt(session, order_id, meta, snapshot, current_input, candidate)
        return
    _, start = _accepted_bagging_start_input(meta, workflow.revision, candidate)
    if (start.get("order_id") != order_id or start.get("draft_id") != draft.id
            or start.get("evidence_run_id") != evidence.id):
        raise ValueError("output original bagging input mismatch")
    versions = start.get("input_versions")
    if not isinstance(versions, dict):
        raise ValueError("output original bagging input mismatch")
    # Compare persisted read inputs only: no current policy/menu recapture or locks.
    for key, row in (("draft", draft), ("evidence", evidence)):
        current = {column.key: getattr(row, column.key) for column in row.__table__.columns if column.computed is None}
        if not snapshots_equal(versions.get(key), current):
            raise ValueError("output original bagging input mismatch")
    if not snapshots_equal(candidate.get("configured_input"), start.get("configured_input")):
        raise ValueError("output original bagging configuration mismatch")


def _validate_accepted_confirmed_receipt(session, order_id, meta, snapshot, current_input, candidate):
    from src.services.workflow_attempt_guard_service import snapshots_equal
    from src.services.order_workflow_v2_service import _canonical_payload_digest, _serialize_materialized_order_line
    if snapshot is None or snapshot.order_id != order_id or snapshot.saved_sheet_id != current_input["draft_id"]:
        raise ValueError("output original confirmed receipt missing")
    payload = snapshot.snapshot_json
    if not isinstance(payload, dict) or snapshot.snapshot_digest != _canonical_payload_digest(payload):
        raise ValueError("output original confirmed receipt mismatch")
    if order_output_artifact_service.confirmed_snapshot_artifact_payloads(session, snapshot, expected_order_id=order_id) is None:
        raise ValueError("output original confirmed artifact mismatch")
    if not snapshots_equal(payload.get("saved_sheet"), current_input["draft"]["draft_sheet_json"]) or payload.get("selected_ocr_result_id") != current_input["evidence_run_id"] or snapshot.template_version_id != current_input["draft"]["template_version_id"]:
        raise ValueError("output original confirmed sheet mismatch")
    bagging = payload.get("bagging_result", {})
    # The top-level candidate also carries the final materialization input receipt.
    # Compare the accepted bagging candidate; the snapshot digest covers both.
    if (snapshot.bagging_result_id != meta.get("bagging_result_id")
            or snapshot.output_bundle_id != meta.get("output_bundle_id")
            or not snapshots_equal(bagging.get("materialization_candidate"), candidate)):
        raise ValueError("output original confirmed candidate mismatch")
    order = session.get(Order, order_id)
    current_lines = [_serialize_materialized_order_line(line) for line in sorted(order.lines, key=lambda line: line.id)]
    saved_lines = payload.get("order_lines")
    if (not isinstance(saved_lines, list)
            or any(not isinstance(line, dict) or not isinstance(line.get("id"), str) for line in saved_lines)
            or not snapshots_equal(current_lines, sorted(saved_lines, key=lambda line: line["id"]))
            or any(line.confirmed_snapshot_id != snapshot.id for line in order.lines)):
        raise ValueError("output original confirmed lines mismatch")


def _accepted_bagging_start_input(meta, revision, candidate):
    from src.services.order_workflow_v2_service import _canonical_payload_digest
    proof = meta.get("bagging_input_proof")
    if not isinstance(proof, dict) or type(proof.get("owned_revision")) is not int or proof["owned_revision"] != revision:
        raise ValueError("output original bagging proof missing")
    start = proof.get("start_input")
    if proof.get("bagging_result_id") != meta.get("bagging_result_id") or proof.get("materialization_digest") != _canonical_payload_digest(candidate) or not isinstance(start, dict):
        raise ValueError("output original bagging proof mismatch")
    return proof, start


def _capture_accepted_output_read(order_id: str, session) -> dict:
    """Persisted publication receipt only; never recapture processing inputs."""
    from src.models.order import OrderLine
    from src.models.order_version import OrderVersion
    from src.models.document import OrderDocument
    from src.models.uploaded_pdf import UploadedPdf
    from src.models.order_ocr_cache import OrderOcrCache

    order = order_service.get_order_for_output_read(order_id, read_session=session)
    if not order:
        raise ValueError("order not found")
    candidate = _accepted_output_candidate(order, write_session=session)
    workflow = session.get(OrderWorkflowState, order_id)
    sources = {}
    queries = (
        (Order, Order.id == order_id),
        (OrderLine, OrderLine.order_id == order_id),
        (OrderWorkflowState, OrderWorkflowState.order_id == order_id),
        (OrderSheetDraft, OrderSheetDraft.id == workflow.draft_id),
        (OrderOcrEvidenceRun, OrderOcrEvidenceRun.id == workflow.evidence_run_id),
        (OrderOcrCache, OrderOcrCache.order_id == order_id),
        (FacilityTemplateVersion, FacilityTemplateVersion.id == workflow.template_version_id),
        (OrderVersion, OrderVersion.order_id == order_id),
        (OrderDocument, OrderDocument.id == order.get("document_id")),
        (UploadedPdf, UploadedPdf.current_order_id == order_id),
        (OrderBaggingResult, OrderBaggingResult.order_id == order_id),
        (OrderOutputBundle, OrderOutputBundle.order_id == order_id),
        (OrderConfirmedSnapshot, OrderConfirmedSnapshot.id == workflow.confirmed_snapshot_id),
    )
    for model, predicate in queries:
        table = model.__table__
        rows = session.execute(select(table).where(predicate).order_by(*table.primary_key.columns)).mappings().all()
        sources[table.name] = order_service._json_snapshot([dict(row) for row in rows])
    return {"order": deepcopy(order), "candidate": candidate, "persisted_sources": sources}


def _capture_output_adoption(order_id: str, session) -> dict:
    original = order_service._capture_synchronous_cache_write_input(order_id, write_session=session)
    if original is None:
        raise ValueError("output original ownership input missing")
    order = order_service.get_order_for_output_read(order_id, read_session=session)
    if not order:
        raise ValueError("order not found")
    candidate = _accepted_output_candidate(order, write_session=session)
    origin = _accepted_output_origin(session, order_id, original, candidate)
    receipts = session.execute(select(OrderBaggingResult).where(OrderBaggingResult.order_id == order_id).order_by(OrderBaggingResult.id)).scalars().all()
    return {"order": deepcopy(order), "write_input": deepcopy(original), "candidate": candidate, "accepted_origin": origin, "bagging_receipts": _bagging_receipt_snapshot(receipts)}


def _accepted_output_origin(session, order_id, current_input, candidate, *, lock=False):
    from src.services.workflow_attempt_guard_service import snapshots_equal
    from src.services.initial_saved_import_service import get_binding
    from src.services.initial_saved_source_service import source_receipt
    imported = get_binding(session, order_id)
    if imported is not None:
        return source_receipt(imported["snapshot"])
    workflow = session.get(OrderWorkflowState, order_id)
    meta = (workflow.secondary_actions_json or {}).get("workflow_v2", {})
    if workflow.confirmed_snapshot_id:
        query = select(OrderConfirmedSnapshot).where(OrderConfirmedSnapshot.id == workflow.confirmed_snapshot_id)
        if lock and session.bind.dialect.name != "sqlite":
            query = query.with_for_update()
        snapshot = session.execute(query.execution_options(populate_existing=True)).scalar_one_or_none()
        _validate_accepted_confirmed_receipt(session, order_id, meta, snapshot, current_input, candidate)
        return order_service._json_snapshot({column.key: getattr(snapshot, column.key) for column in snapshot.__table__.columns})
    proof, start = _accepted_bagging_start_input(meta, current_input["workflow_revision"], candidate)
    for key in ("order_id", "input_versions", "selected_pdf_receipt", "configured_input", "physical_menu_entries", "draft_id", "evidence_run_id"):
        if key not in start or not snapshots_equal(start[key], current_input.get(key)):
            raise ValueError("output original bagging input mismatch")
    if not snapshots_equal(candidate.get("configured_input"), start["configured_input"]):
        raise ValueError("output original bagging configuration mismatch")
    return deepcopy(proof)


def _bagging_receipt_snapshot(receipts) -> list[dict]:
    return order_service._json_snapshot([{key: getattr(receipt, key) for key in ("id", "order_id", "source_saved_sheet_id", "source_ocr_result_id", "template_version_id", "payload_json", "payload_digest", "created_by", "created_at")} for receipt in receipts])


def _require_output_adoption(session, original: dict) -> None:
    from src.services.workflow_attempt_guard_service import snapshots_equal
    order = original["order"]
    order_id = order["id"]
    if not order_service._synchronous_cache_write_fence(session, order_id, original["write_input"]):
        raise ValueError("output original ownership input conflict")
    workflow = session.execute(select(OrderWorkflowState).where(OrderWorkflowState.order_id == order_id).execution_options(populate_existing=True)).scalar_one()
    if not snapshots_equal(workflow.secondary_actions_json or {}, original["write_input"]["workflow_meta"]):
        raise ValueError("output original acceptance receipt conflict")
    # Revision is claimed first; related artifact reads are locked and refreshed
    # in this same adoption transaction, never substituted as calculation input.
    artifacts = select(OrderBaggingResult).where(OrderBaggingResult.order_id == order_id).order_by(OrderBaggingResult.id)
    if session.bind.dialect.name != "sqlite":
        artifacts = artifacts.with_for_update()
    receipts = session.execute(artifacts.execution_options(populate_existing=True)).scalars().all()
    if not snapshots_equal(_bagging_receipt_snapshot(receipts), original.get("bagging_receipts")):
        raise ValueError("output original bagging receipt conflict")
    candidate = _accepted_output_candidate(order, write_session=session)
    if not snapshots_equal(candidate, original["candidate"]):
        raise ValueError("output original accepted candidate conflict")
    if not snapshots_equal(_accepted_output_origin(session, order_id, original["write_input"], candidate, lock=True), original.get("accepted_origin")):
        raise ValueError("output original acceptance lineage conflict")


def _owned_output_paths(order_id: str) -> tuple[Path, Path, Path]:
    directory = local_directory(OUTPUT_DIR) / uuid4().hex
    directory.mkdir(parents=True, exist_ok=False)
    return (directory / f"{order_id}_labels.csv", directory / f"{order_id}_delivery.xlsx", directory / f"{order_id}_aggregate.csv")


def _workflow_v2_lines_for_outputs(
    order: dict,
    raw_lines: object,
    *,
    require_saved_sheet: bool = False,
) -> list[dict] | None:
    order_id = str(order.get("id") or "").strip()
    if not order_id:
        if require_saved_sheet:
            raise ValueError("latest saved sheet cannot be resolved without an order id")
        return None
    try:
        with session_scope() as session:
            workflow = session.get(OrderWorkflowState, order_id)
            if workflow is None:
                if require_saved_sheet:
                    raise ValueError("latest saved sheet is missing")
                return None
            if not workflow.draft_id:
                raise ValueError("workflow-v2 saved sheet is missing")
            # A persisted draft is the canonical source even in legacy workflow states.
            draft = session.get(OrderSheetDraft, workflow.draft_id)
            if draft is None or draft.order_id != order_id:
                raise ValueError("workflow-v2 saved sheet is missing")
            workflow_template_version_id = str(getattr(workflow, "template_version_id", "") or "").strip()
            draft_template_version_id = str(getattr(draft, "template_version_id", "") or "").strip()
            if not workflow_template_version_id or not draft_template_version_id:
                raise ValueError("workflow-v2 saved sheet template version is required")
            if workflow_template_version_id != draft_template_version_id:
                raise ValueError("workflow-v2 saved sheet template does not match workflow")
            candidate = _workflow_v2_materialization_candidate(session, order, workflow, draft)
            if not isinstance(candidate, dict):
                raise ValueError("workflow-v2 saved sheet materialization is missing")
            error = str(candidate.get("error") or "").strip()
            if error:
                raise ValueError(f"workflow-v2 saved sheet materialization failed: {error}")
            lines = candidate.get("lines")
            if isinstance(lines, list) and lines:
                return [dict(line) for line in lines if isinstance(line, dict)]
            raise ValueError("workflow-v2 saved sheet produced no output lines")
    except ValueError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise ValueError(f"workflow-v2 output state lookup failed: {exc}") from exc
    return None


def _workflow_v2_materialization_candidate(
    session,
    order: dict,
    workflow: OrderWorkflowState,
    draft: OrderSheetDraft,
) -> dict | None:
    from src.services.initial_saved_import_service import get_binding, output_candidate
    imported = get_binding(session, order["id"], template_version_id=order.get("template_version_id"))
    if imported is not None:
        return output_candidate(imported)
    meta = workflow.secondary_actions_json if isinstance(workflow.secondary_actions_json, dict) else {}
    workflow_meta = meta.get("workflow_v2") if isinstance(meta.get("workflow_v2"), dict) else {}
    workflow_meta = order_output_artifact_service.enrich_workflow_meta_with_artifacts(session, workflow_meta, expected_order_id=order["id"])
    bagging_result = workflow_meta.get("bagging_result") if isinstance(workflow_meta.get("bagging_result"), dict) else None
    output_bundle = workflow_meta.get("output_bundle")
    if workflow_meta.get("output_bundle_id") is not None or workflow.state in {"output_review", "confirmed"}:
        if not isinstance(output_bundle, dict):
            raise ValueError("workflow-v2 output bundle artifact missing or invalid")
        if not isinstance(bagging_result, dict) or output_bundle.get("source_bagging_result_id") != bagging_result.get("bagging_result_id"):
            raise ValueError("workflow-v2 output bundle source mismatch")
        if output_bundle.get("source_saved_sheet_id") != draft.id or output_bundle.get("template_version_id") != draft.template_version_id:
            raise ValueError("workflow-v2 output bundle saved sheet mismatch")
    if isinstance(bagging_result, dict):
        source_saved_sheet_id = str(bagging_result.get("source_saved_sheet_id") or "").strip()
        template_version_id = str(bagging_result.get("template_version_id") or "").strip()
        draft_template_version_id = str(draft.template_version_id or "").strip()
        if source_saved_sheet_id and source_saved_sheet_id != draft.id:
            raise ValueError("workflow-v2 bagging result source does not match saved sheet")
        if not template_version_id or not draft_template_version_id or template_version_id != draft_template_version_id:
            raise ValueError("workflow-v2 bagging result template does not match saved sheet")
    if not isinstance(bagging_result, dict) or bagging_result.get("source_saved_sheet_id") != draft.id:
        raise ValueError("saved-sheet acceptance receipt missing")
    candidate = bagging_result.get("materialization_candidate")
    if not isinstance(candidate, dict) or not isinstance(candidate.get("configured_input"), dict):
        raise ValueError("saved-sheet acceptance configuration missing")
    from src.services.order_workflow_v2_service import _canonical_payload_digest
    if bagging_result.get("materialization_digest") != _canonical_payload_digest(candidate):
        raise ValueError("saved-sheet acceptance receipt mismatch")
    configured = candidate["configured_input"]
    if not isinstance(configured.get("facility"), dict) or not isinstance(configured.get("policy"), dict):
        raise ValueError("saved-sheet acceptance configuration incomplete")
    authored = configured.get("selected_authored_version")
    if not isinstance(authored, dict):
        raise ValueError("saved-sheet acceptance authored version missing")
    selected = config_service.validate_selected_authored_facility_config(
        configured["facility"].get("facility_id"), authored,
    )
    from src.services.workflow_attempt_guard_service import snapshots_equal
    if not snapshots_equal(selected, configured["facility"]):
        raise ValueError("saved-sheet acceptance configuration mismatch")
    from copy import deepcopy
    return deepcopy(candidate)


def _normalize_rule_text(value: str | None) -> str:
    if not value:
        return ""
    normalized = _normalize_menu_name(str(value))
    if normalized:
        return normalized.lower()
    return re.sub(r"\s+", "", str(value)).lower()


def _split_garnish_name(value: str | None) -> tuple[str | None, str | None]:
    return split_garnish_menu_name(value)


def _apply_garnish_lines(lines: list[dict]) -> list[dict]:
    enriched: list[dict] = []
    for line in lines:
        name = (line.get("menu_name") or "").strip()
        base, garnish = _split_garnish_name(name)
        if not garnish:
            if base and base != name:
                updated = dict(line)
                updated["menu_name"] = base
                enriched.append(updated)
            else:
                enriched.append(line)
            continue
        updated = dict(line)
        updated["menu_name"] = base
        enriched.append(updated)
        garnish_line = dict(line)
        garnish_line["menu_name"] = garnish
        garnish_line["menu_category"] = "添え"
        garnish_line["_derived_accessory_kind"] = "garnish"
        garnish_line["parent_menu_name"] = base
        garnish_line["parent_menu_category"] = line.get("menu_category")
        for field in (
            "menu_qty_per_serving",
            "menu_unit_type",
            "actual_amount",
            "actual_unit_type",
            "menu_bag_max_qty",
            "menu_bag_max_unit",
            "_menu_qty_source_daypart",
            "_menu_qty_source_category",
            "_monthly_menu_item_override_applied",
            "_monthly_entry_override_applied",
        ):
            garnish_line.pop(field, None)
        enriched.append(garnish_line)
    return enriched


def _match_menu_pattern(menu_name: str, pattern: str, match_type: str | None) -> bool:
    if not pattern:
        return False
    if match_type == "regex":
        try:
            return re.search(pattern, menu_name) is not None
        except re.error:
            return False
    normalized_menu = _normalize_rule_text(menu_name)
    normalized_pattern = _normalize_rule_text(pattern)
    if match_type == "exact":
        return normalized_menu == normalized_pattern
    return normalized_pattern in normalized_menu


def _rule_applies(rule: dict, line: dict, facility_id: str | None) -> bool:
    if rule.get("rule_type") == "facility":
        if not facility_id or not rule.get("facility_id"):
            return False
        if rule.get("facility_id") != facility_id:
            return False
    if rule.get("rule_type") in {"menu", "facility"}:
        menu_name = line.get("menu_name") or ""
        if not _match_menu_pattern(
            menu_name,
            rule.get("menu_pattern") or "",
            rule.get("match_type"),
        ):
            return False
    if rule.get("daypart"):
        rule_daypart = _normalize_output_daypart(rule.get("daypart"))
        line_daypart = _normalize_output_daypart(line.get("daypart"))
        if rule_daypart != line_daypart:
            return False
    if rule.get("category") and rule.get("category") != line.get("menu_category"):
        return False
    if rule.get("diet_type") and rule.get("diet_type") != line.get("diet_type"):
        return False
    return True


def _apply_menu_rules(lines: list[dict], facility_id: str | None, *, rules: list[dict] | None = None) -> list[dict]:
    rules = menu_rule_service.list_active_rules() if rules is None else rules
    if not rules:
        return lines
    type_weight = {"global": 100, "menu": 200, "facility": 300}
    enriched: list[dict] = []
    for line in lines:
        matches = [
            rule
            for rule in rules
            if _rule_applies(rule, line, facility_id)
        ]
        if not matches:
            enriched.append(line)
            continue
        best_rank = max(type_weight.get(rule.get("rule_type"), 0) + int(rule.get("priority") or 0) for rule in matches)
        best: list[dict] = []
        for rule in matches:
            rank = type_weight.get(rule.get("rule_type"), 0) + int(rule.get("priority") or 0)
            if rank == best_rank and rule not in best:
                best.append(rule)
        if line.get("menu_qty_per_serving") is not None and all(rule.get("rule_type") == "global" for rule in best):
            enriched.append(line)
            continue
        if len(best) != 1:
            raise ValueError("menu_rule_source_ambiguous")
        selected = best[0]
        updated = dict(line)
        if selected.get("unit_type"):
            updated["menu_unit_type"] = _normalize_unit_type(selected.get("unit_type")) or selected.get("unit_type")
        if selected.get("qty_per_serving") is not None:
            updated["menu_qty_per_serving"] = selected.get("qty_per_serving")
        enriched.append(updated)
    return enriched


def _build_bags(order: dict, packaging_policy: dict, quantity_rules: dict) -> list[dict]:
    split_key = packaging_policy.get(
        "split_key",
        ["facility", "date", "daypart", "menu_name", "diet_type", "area_id", "bag_type"],
    )
    zero_as_empty = quantity_rules.get("zero_as_empty", True)

    grouped: dict[tuple, dict] = {}
    for line in order.get("lines", []):
        if line.get("_exclude_from_outputs"):
            continue
        line_date = _ensure_date(line.get("date"))
        qty = _safe_qty(line, zero_as_empty)
        if qty is None:
            continue
        is_condiment = line.get("bag_type") == "condiment"
        default_bag_type = line.get("bag_type") or "standard"
        menu_category = "付属品" if is_condiment else line.get("menu_category")
        key_parts: list[Any] = []
        for part in split_key:
            if part == "facility":
                key_parts.append(order.get("facility"))
                continue
            if part == "date":
                key_parts.append(line_date)
                continue
            if part == "menu_name":
                key_parts.append("condiment" if is_condiment else line.get("menu_name"))
                continue
            if part == "bag_type":
                key_parts.append("condiment" if is_condiment else default_bag_type)
                continue
            if is_condiment and part in {"diet_type", "area_id"}:
                # 付属品は area/diet を跨いで1袋にまとめる。
                key_parts.append("__condiment__")
                continue
            if part == "diet_type" and line.get("source_diet_type"):
                key_parts.append(line.get("source_diet_type"))
                continue
            key_parts.append(line.get(part))
        key = tuple(key_parts)
        if key not in grouped:
            grouped[key] = {
                "order_id": order["id"],
                "facility": order.get("facility"),
                "date": line_date,
                "daypart": line.get("daypart"),
                "menu_name": line.get("menu_name"),
                "menu_category": menu_category,
                "diet_type": None if is_condiment else line.get("diet_type"),
                "source_diet_type": None if is_condiment else line.get("source_diet_type"),
                "area_id": None if is_condiment else line.get("area_id"),
                "bag_type": "condiment" if is_condiment else default_bag_type,
                "parent_menu_name": line.get("parent_menu_name"),
                "parent_menu_category": line.get("parent_menu_category"),
                "menu_unit_type": line.get("menu_unit_type"),
                "menu_qty_per_serving": line.get("menu_qty_per_serving"),
                "menu_bag_max_qty": line.get("menu_bag_max_qty"),
                "menu_bag_max_unit": line.get("menu_bag_max_unit"),
                "menu_temp_type": line.get("menu_temp_type"),
                "quantity": 0.0,
                "_condiment_names": set(),
                "_source_refs": [],
            }
        if is_condiment:
            name_value = (line.get("menu_name") or "").strip()
            if name_value:
                grouped[key]["_condiment_names"].add(name_value)
            if not grouped[key].get("parent_menu_name") and line.get("parent_menu_name"):
                grouped[key]["parent_menu_name"] = line.get("parent_menu_name")
            if not grouped[key].get("parent_menu_category") and line.get("parent_menu_category"):
                grouped[key]["parent_menu_category"] = line.get("parent_menu_category")
        grouped[key]["quantity"] += float(qty)
        source_ref = {
            "order_id": order.get("id"),
            "source_row_index": line.get("source_row_index"),
            "source_col_index": line.get("source_col_index"),
            "source_field": line.get("source_field"),
            "value_source": line.get("value_source"),
            "was_user_edited": line.get("was_user_edited"),
            "ocr_confidence": line.get("ocr_confidence"),
            "ocr_confidence_tier": line.get("ocr_confidence_tier"),
            "cell_image_ref": line.get("cell_image_ref"),
            "quantity": float(qty),
        }
        grouped[key]["_source_refs"].append(source_ref)
    result = list(grouped.values())
    for bag in result:
        if bag.get("bag_type") == "condiment":
            names = sorted(bag.pop("_condiment_names", set()))
            if names:
                bag["menu_name"] = " / ".join(names)
            if not bag.get("menu_category"):
                bag["menu_category"] = "付属品"
    return result


def _max_servings_for_bag(bag: dict) -> int | None:
    bag_max = bag.get("menu_bag_max_qty")
    per_serving = bag.get("menu_qty_per_serving")
    if bag_max is None or per_serving is None:
        return None
    try:
        bag_max_value = float(bag_max)
        per_value = float(per_serving)
    except Exception:
        return None
    if bag_max_value <= 0 or per_value <= 0:
        return None
    unit = _normalize_unit_type(bag.get("menu_unit_type"))
    bag_unit = _normalize_unit_type(bag.get("menu_bag_max_unit")) or unit
    if bag_unit and unit and bag_unit != unit:
        return None
    max_servings = int(math.floor(bag_max_value / per_value))
    if max_servings <= 0:
        return None
    return max_servings


def _split_bags_by_max(bags: list[dict]) -> list[dict]:
    split: list[dict] = []
    for bag in bags:
        max_servings = _max_servings_for_bag(bag)
        if not max_servings:
            split.append(bag)
            continue
        remaining = bag.get("quantity") or 0
        try:
            remaining = float(remaining)
        except Exception:
            split.append(bag)
            continue
        if remaining <= max_servings:
            split.append(bag)
            continue
        while remaining > 0:
            chunk = max_servings if remaining > max_servings else remaining
            next_bag = dict(bag)
            next_bag["quantity"] = chunk
            split.append(next_bag)
            remaining -= chunk
    return split


def _build_final_label_bags(
    order_for_outputs: dict,
    *,
    packaging_policy: dict,
    quantity_rules: dict,
    week_value: str,
    facility_id: str | None,
    facility_config: dict | None,
) -> list[dict]:
    bags = _build_bags(order_for_outputs, packaging_policy, quantity_rules)
    bag_types = _resolve_bag_types(facility_config or {})
    bags = _assign_bag_type_for_bags(bags, bag_types)
    bags = _split_bags_by_max(bags)
    return _apply_daily_label_facility_rules_to_bags(bags, facility_config, facility_id)


def _serialize_bag_payload_rows(rows: list[dict]) -> list[dict]:
    payload = [
        {
            "date": bag.get("date").isoformat() if bag.get("date") else None,
            "daypart": bag.get("daypart"),
            "menu_name": bag.get("menu_name"),
            "menu_category": bag.get("menu_category"),
            "diet_type": bag.get("diet_type"),
            "area_id": bag.get("area_id"),
            "area_name": bag.get("area_name"),
            "bag_type": bag.get("bag_type"),
            "quantity": bag.get("quantity"),
            "source_refs": bag.get("_source_refs") or bag.get("source_refs") or [],
        }
        for bag in rows
    ]
    payload.sort(
        key=lambda row: (
            row.get("date") or "",
            row.get("daypart") or "",
            row.get("menu_name") or "",
            row.get("diet_type") or "",
            row.get("area_id") or "",
            row.get("bag_type") or "",
        )
    )
    return payload


def _initial_saved_bag_rows(candidate: dict, *, native_dates: bool = False) -> list[dict]:
    rows = candidate.get("initial_saved_bag_rows")
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        raise ValueError("initial_saved_source_output_invalid")
    # These are already serialized, accepted rows, including dates and source_refs.
    result = deepcopy(rows)
    if native_dates:
        for row in result:
            if row.get("date") is not None:
                raw = row["date"]
                if not isinstance(raw, str) or re.fullmatch(r"\d{4}-\d{2}-\d{2}", raw) is None:
                    raise ValueError("initial_saved_source_output_invalid")
                try:
                    row["date"] = dt_date.fromisoformat(raw)
                except ValueError:
                    raise ValueError("initial_saved_source_output_invalid") from None
    return result


def build_bag_rows_for_outputs(
    order: dict,
    *,
    order_lines: list[dict] | None = None,
    facility_config: dict | None = None,
    configured_input: dict | None = None,
    accepted_candidate: dict | None = None,
) -> list[dict]:
    accepted = accepted_candidate if accepted_candidate is not None else _accepted_output_candidate(order)
    configured = accepted["configured_input"]
    if configured_input is not None and configured_input != configured:
        raise ValueError("accepted output configuration mismatch")
    frozen_lines = build_order_lines_for_outputs(order, accepted_candidate=accepted)
    if order_lines is not None and order_lines != frozen_lines:
        raise ValueError("accepted output lines mismatch")
    if not isinstance(configured.get("facility"), dict) or not isinstance(configured.get("policy"), dict):
        raise ValueError("accepted bag configuration missing")
    resolved_facility_config = configured["facility"]
    if facility_config is not None and facility_config != resolved_facility_config:
        raise ValueError("accepted bag configuration mismatch")

    if accepted.get("initial_saved_import") is not None:
        return _initial_saved_bag_rows(accepted, native_dates=True)
    return build_bag_rows_for_materialization(order, order_lines=frozen_lines, configured_input=configured,
                                              label_comparison=accepted.get("label_comparison"))


def build_bag_rows_for_materialization(
    order: dict, *, order_lines: list[dict], configured_input: dict, facility_config: dict | None = None,
    label_comparison: dict | None = None,
) -> list[dict]:
    """Generate new rows only for an explicit materialization command."""
    if not isinstance(order_lines, list):
        raise ValueError("producer output lines required")
    if not isinstance(configured_input.get("facility"), dict) or not isinstance(configured_input.get("policy"), dict):
        raise ValueError("accepted bag configuration missing")
    resolved_facility_config = configured_input["facility"]
    if facility_config is not None and facility_config != resolved_facility_config:
        raise ValueError("accepted bag configuration mismatch")
    facility_id = order.get("facility")

    packaging_policy = resolved_facility_config.get("packaging_policy", {})
    quantity_rules = configured_input["policy"].get("quantity_rules", {})

    resolved_lines = order_lines
    order_for_outputs = {**order, "lines": resolved_lines}

    week_value = (
        str(order.get("stored_week_value") or "").strip()
        or str(order.get("week_value") or "").strip()
        or str(order.get("persisted_week_value") or "").strip()
        or str(order.get("week") or "").strip()
        or str(order.get("week_code") or "").strip()
    )
    return _build_final_label_bags(
        order_for_outputs,
        packaging_policy=packaging_policy,
        quantity_rules=quantity_rules,
        week_value=week_value,
        facility_id=facility_id,
        facility_config=_label_config_with_receipt(resolved_facility_config, label_comparison),
    )


def build_bag_payload_for_materialization(
    order: dict, *, order_lines: list[dict], configured_input: dict, label_comparison: dict | None = None,
) -> list[dict]:
    """Explicit producer for a new command, never an accepted saved-data read."""
    return _serialize_bag_payload_rows(build_bag_rows_for_materialization(
        order, order_lines=order_lines, configured_input=configured_input, label_comparison=label_comparison,
    ))


def build_bag_payload_for_outputs(
    order: dict,
    *,
    order_lines: list[dict] | None = None,
    facility_config: dict | None = None,
    configured_input: dict | None = None,
    accepted_candidate: dict | None = None,
) -> list[dict]:
    accepted = accepted_candidate
    if accepted is None:
        accepted = _accepted_output_candidate(order)
    rows = build_bag_rows_for_outputs(
        order,
        order_lines=order_lines,
        facility_config=facility_config,
        configured_input=configured_input,
        accepted_candidate=accepted,
    )
    if accepted is not None and accepted.get("initial_saved_import") is not None:
        return _initial_saved_bag_rows(accepted)
    return _serialize_bag_payload_rows(rows)


def _label_display_category(daypart: object, category: str) -> str:
    if _normalize_output_daypart(daypart) == "朝":
        return re.sub(r"^主菜(?=$|[\s（(])", "副菜①", category)
    return category


def _label_payload_legacy(bag: dict, label_profile: dict, facility_name: str | None) -> dict:
    fixed_text = label_profile.get("fixed_text", {})
    expiry_rule = label_profile.get("expiry_rule", "meal_date")
    expiry_date = bag.get("date")
    if expiry_rule == "meal_date" and expiry_date:
        expiry_value = _resolve_label_expiry_date(expiry_date, label_profile)
    else:
        expiry_value = _resolve_label_expiry_date(expiry_date, label_profile)
    menu_category = bag.get("menu_category")
    return {
        "facility_name": facility_name,
        "expiry_date": expiry_value,
        "storage_mode": label_profile.get("storage_mode"),
        "meal_slot": bag.get("daypart"),
        "menu_category": _label_display_category(bag.get("daypart"), menu_category) if menu_category else menu_category,
        "product_name": bag.get("menu_name"),
        "quantity": bag.get("quantity"),
        "details": _build_label_details(bag),
        "maker_info": fixed_text.get("maker_name"),
        "notice": fixed_text.get("notice"),
    }

def _label_payload_jp(bag: dict, label_profile: dict | None = None) -> dict:
    product_name = bag.get("menu_name") or ""
    expiry_value = _resolve_label_expiry_date(bag.get("date"), label_profile)
    raw_per_qty = bag.get("menu_qty_per_serving")
    raw_unit = bag.get("menu_unit_type")
    per_qty, unit = _extract_qty_and_unit(
        raw_per_qty,
        raw_unit,
    )
    if per_qty is not None and unit is None:
        raise ValueError("accepted_label_unit_required")
    servings = bag.get("quantity")
    total_qty = None
    if per_qty is not None and servings is not None:
        try:
            total_qty = float(per_qty) * float(servings)
        except Exception:
            total_qty = None
    diet_type = str(bag.get("diet_type") or "").strip()
    display_product_name = _daily_label_display_product(str(product_name), diet_type)
    menu_value = _label_category_for_bag(bag, str(product_name), diet_type)
    # 重複表示を避けるため、メニュー列は分類（主菜/副菜など）を優先して扱う。
    if menu_value and product_name and str(menu_value).strip() == str(product_name).strip():
        menu_value = ""
    total_amount = _daily_label_amount_cell(total_qty, unit)
    area_suffix = _label_area_suffix(bag.get("area_id"), bag.get("area_name"))
    time_value = str(bag.get("daypart") or "").strip()
    if area_suffix:
        time_value = f"{time_value}{area_suffix}".strip()
    source_refs = bag.get("_source_refs") or bag.get("source_refs") or []
    source_row_indexes: list[int] = []
    if isinstance(source_refs, list):
        for ref in source_refs:
            if not isinstance(ref, dict):
                continue
            try:
                source_row_indexes.append(int(ref.get("source_row_index")))
            except Exception:
                continue
    return {
        "呼び出し番号": "",
        "発行枚数": 1,
        "賞味期限": _format_jp_date(expiry_value),
        "時間": time_value,
        "メニュー": menu_value,
        "温・冷": _normalize_temp_label(bag.get("menu_temp_type")),
        "商品名１": display_product_name,
        "商品名２": "",
        "内容量": total_amount,
        "内容詳細": _daily_label_amount_cell(per_qty, unit),
        "": _format_servings(servings),
        "_sort_date": expiry_value.isoformat() if hasattr(expiry_value, "isoformat") else str(expiry_value or ""),
        "_sort_source_row": min(source_row_indexes) if source_row_indexes else None,
        "_sort_diet": _daily_label_display_diet_key(bag),
        "_sort_area": _normalize_area_id(bag.get("area_id")) or "",
    }


def _merge_label_rows(rows: list[dict], fields: list[str]) -> list[dict]:
    if not rows:
        return []
    rows = _split_daily_label_serving_rows(rows)
    group_fields = [field for field in fields if field not in {"呼び出し番号", "発行枚数"}]
    grouped: dict[tuple, dict] = {}
    counts: dict[tuple, int] = {}
    for row in rows:
        key = tuple(row.get(field, "") for field in group_fields)
        if key not in grouped:
            grouped[key] = dict(row)
            counts[key] = 0
        counts[key] += 1
    merged = []
    for key, row in grouped.items():
        row["発行枚数"] = counts.get(key, 1)
        merged.append(row)
    daypart_order = {"朝": 0, "昼": 1, "夕": 2}
    category_order = {
        "主菜": 0,
        "主菜（軟菜）": 1,
        "主菜（ミキサー）": 2,
        "副菜①": 3,
        "副菜①（軟菜）": 4,
        "副菜①（ミキサー）": 5,
        "副菜②": 6,
        "副菜②（軟菜）": 7,
        "副菜②（ミキサー）": 8,
        "副菜③": 9,
        "副菜③（軟菜）": 10,
        "副菜③（ミキサー）": 11,
        "副菜": 12,
        "副菜（軟菜）": 13,
        "副菜（ミキサー）": 14,
        "ソース": 15,
    }
    diet_order = {
        "": 0,
        "regular": 0,
        "regular_bag": 0,
        "standard": 0,
        "soft": 1,
        "soft_mixer": 1,
        "mixer": 2,
    }
    area_order = {"": 0, "X": 0, "2F": 1, "3F": 2}

    def split_time_text(value: Any) -> tuple[str, str]:
        text = str(value or "").strip()
        if not text:
            return "", ""
        daypart = text[:1]
        area = text[1:].strip(" 　")
        return daypart, area

    def normalize_category_for_sort(value: Any) -> str:
        text = str(value or "").strip()
        if text in category_order:
            return text
        if text.startswith("主菜"):
            if "ミキサー" in text:
                return "主菜（ミキサー）"
            if "軟菜" in text:
                return "主菜（軟菜）"
            return "主菜"
        if text.startswith("副菜①"):
            if "ミキサー" in text:
                return "副菜①（ミキサー）"
            if "軟菜" in text:
                return "副菜①（軟菜）"
            return "副菜①"
        if text.startswith("副菜②"):
            if "ミキサー" in text:
                return "副菜②（ミキサー）"
            if "軟菜" in text:
                return "副菜②（軟菜）"
            return "副菜②"
        if text.startswith("副菜③"):
            if "ミキサー" in text:
                return "副菜③（ミキサー）"
            if "軟菜" in text:
                return "副菜③（軟菜）"
            return "副菜③"
        if text.startswith("副菜"):
            if "ミキサー" in text:
                return "副菜（ミキサー）"
            if "軟菜" in text:
                return "副菜（軟菜）"
            return "副菜"
        return text

    def variant_for_sort(value: Any, explicit_diet: Any = None) -> str:
        diet = str(explicit_diet or "").strip()
        if diet:
            return diet
        text = str(value or "").strip()
        if "ミキサー" in text:
            return "mixer"
        if "軟菜" in text:
            return "soft"
        return "regular"

    def area_for_sort(row: dict, time_text: str) -> str:
        explicit = str(row.get("_sort_area") or "").strip()
        if explicit:
            return explicit
        _daypart, area = split_time_text(time_text)
        normalized = _normalize_area_id(area)
        return normalized or area

    def sort_key(row: dict) -> tuple:
        time_text = str(row.get("時間") or "")
        daypart, area = split_time_text(time_text)
        category = normalize_category_for_sort(row.get("メニュー"))
        variant = variant_for_sort(row.get("メニュー"), row.get("_sort_diet"))
        area_key = area_for_sort(row, time_text)
        try:
            source_row_sort = int(row.get("_sort_source_row"))
        except Exception:
            source_row_sort = 999999
        try:
            serving_sort = -float(row.get("") or 0)
        except Exception:
            serving_sort = 0
        return (
            row.get("_sort_date") or row.get("賞味期限", ""),
            daypart_order.get(daypart, 99),
            source_row_sort,
            category_order.get(category, 99),
            row.get("商品名１", ""),
            diet_order.get(variant, 50),
            area_order.get(area_key, 50),
            time_text,
            serving_sort,
        )

    merged.sort(
        key=sort_key
    )
    for row in merged:
        row["メニュー"] = _label_display_category(row.get("時間"), row.get("メニュー", ""))
        for key in list(row.keys()):
            if str(key).startswith("_sort_"):
                row.pop(key, None)
    return merged


def _daily_label_max_servings(row: dict) -> int | None:
    product = str(row.get("商品名１") or "")
    category = str(row.get("メニュー") or "")
    if "ミキサー" in category:
        return None
    if product in {"ごぼうと竹輪の煮物", "竹輪の煮物"}:
        return 20
    if product == "豚肉と白菜のすき煮":
        return 15
    if product == "さつま芋の天ぷら":
        return 10
    if product == "煮込みハンバーグ":
        return 10
    return None


def _split_daily_label_serving_rows(rows: list[dict]) -> list[dict]:
    split: list[dict] = []
    for row in rows:
        max_servings = _daily_label_max_servings(row)
        servings = row.get("")
        try:
            servings_value = float(servings)
        except Exception:
            split.append(row)
            continue
        if not max_servings or servings_value <= max_servings:
            split.append(row)
            continue
        detail_value = row.get("内容詳細")
        try:
            per_qty = float(detail_value)
        except Exception:
            match = re.search(r"[-+]?[0-9]*\.?[0-9]+", str(detail_value or ""))
            per_qty = float(match.group(0)) if match else None
        remaining = servings_value
        while remaining > 0:
            chunk = float(max_servings) if remaining > max_servings else remaining
            next_row = dict(row)
            next_row[""] = int(chunk) if chunk.is_integer() else chunk
            if per_qty is not None:
                total = per_qty * chunk
                next_row["内容量"] = f"{_format_number(total)}個" if "個" in str(detail_value or "") else total
            split.append(next_row)
            remaining -= chunk
    return split


def _write_label_csv(path: Path, labels: list[dict], label_fields: list[str]) -> None:
    fieldnames = label_fields or (list(labels[0].keys()) if labels else [])
    with path.open("w", newline="", encoding="cp932", errors="replace") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        for label in labels:
            writer.writerow({k: label.get(k, "") for k in fieldnames})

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


def _normalize_delivery_daypart(value: Any) -> str:
    if not value:
        return ""
    text = str(value)
    if "朝" in text:
        return "朝"
    if "昼" in text:
        return "昼"
    if "夕" in text or "夜" in text:
        return "夕"
    return text


def _normalize_ocr_text(value: Any) -> str:
    if value is None:
        return ""
    text = str(value)
    text = re.sub(r"<br\s*/?>", " ", text, flags=re.IGNORECASE)
    text = text.replace("\\(", "(").replace("\\)", ")")
    text = re.sub(r"\s+", " ", text).strip()
    return text


def _normalize_menu_key(value: Any) -> str:
    return _normalize_ocr_text(value)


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


def _normalize_delivery_category_label(value: Any) -> str:
    text = str(value or "").strip()
    compact = text.replace(" ", "").replace("　", "")
    if compact in {"副1", "副①", "副菜1", "副菜①", "副菜一"}:
        return "副菜1"
    if compact in {"副2", "副②", "副菜2", "副菜②", "副菜二"}:
        return "副菜2"
    if compact in {"副3", "副③", "副菜3", "副菜③", "副菜三"}:
        return "副菜3"
    if compact in {"主", "主菜", "主菜1", "主菜①", "主Ａ", "主A"}:
        return "主菜"
    return text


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


def _copy_cell_style(source, target) -> None:
    target.font = copy(source.font)
    target.border = copy(source.border)
    target.fill = copy(source.fill)
    target.number_format = copy(source.number_format)
    target.protection = copy(source.protection)
    target.alignment = copy(source.alignment)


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
        raw_menu_name = line.get("menu_name")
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


def _build_label_rows(
    bags: list[dict],
    label_profile: dict,
    facility_name: str | None,
) -> tuple[list[dict], list[str], str]:
    label_fields, label_format = _resolve_label_fields(label_profile)
    if label_format == "legacy":
        labels = [
            _label_payload_legacy(bag, label_profile, facility_name)
            for bag in bags
            if not _is_daily_label_excluded_bag(bag)
        ]
        return labels, label_fields, label_format
    labels = [_label_payload_jp(bag, label_profile) for bag in bags if not _is_daily_label_excluded_bag(bag)]
    merged = _merge_label_rows(labels, label_fields)
    return merged, label_fields, label_format


def _build_total_rows(
    order_lines: list[dict],
    label_profile: dict,
    facility_name: str | None,
    quantity_rules: dict,
) -> tuple[list[dict], list[str], str]:
    label_fields, label_format = _resolve_label_fields(label_profile)
    zero_as_empty = quantity_rules.get("zero_as_empty", True)
    grouped: dict[tuple, dict] = {}
    for line in order_lines:
        line_date = _ensure_date(line.get("date"))
        qty = _safe_qty(line, zero_as_empty)
        if qty is None:
            continue
        key = (
            line_date,
            line.get("daypart"),
            line.get("menu_category"),
            line.get("menu_name"),
            line.get("menu_temp_type"),
            line.get("menu_qty_per_serving"),
            line.get("menu_unit_type"),
        )
        row = grouped.setdefault(
            key,
            {
                "date": line_date,
                "daypart": line.get("daypart"),
                "menu_category": line.get("menu_category"),
                "menu_name": line.get("menu_name"),
                "menu_temp_type": line.get("menu_temp_type"),
                "menu_qty_per_serving": line.get("menu_qty_per_serving"),
                "menu_unit_type": line.get("menu_unit_type"),
                "quantity": 0.0,
            },
        )
        row["quantity"] += float(qty)
    if label_format == "legacy":
        labels = [
            _label_payload_legacy(row, label_profile, facility_name) for row in grouped.values()
        ]
        return labels, label_fields, label_format
    labels = [_label_payload_jp(row, label_profile) for row in grouped.values()]
    merged = _merge_label_rows(labels, label_fields)
    for row in merged:
        row["発行枚数"] = ""
    return merged, label_fields, label_format


def _write_aggregate_csv(path: Path, rows: list[dict], label_fields: list[str]) -> None:
    fieldnames = label_fields or (list(rows[0].keys()) if rows else [])
    with path.open("w", newline="", encoding="cp932", errors="replace") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        for row in rows:
            writer.writerow({k: row.get(k, "") for k in fieldnames})


def _safe_sheet_title(value: object, fallback: str, used_titles: set[str]) -> str:
    text = str(value or "").strip() or fallback
    text = re.sub(r'[\\/*?:\[\]]+', "_", text)
    text = re.sub(r"\s+", " ", text).strip()
    if not text:
        text = fallback
    base = text[:31] or fallback
    title = base
    suffix = 2
    while title in used_titles:
        tail = f"-{suffix}"
        title = f"{base[: max(31 - len(tail), 1)]}{tail}"
        suffix += 1
    used_titles.add(title)
    return title


def _copy_sheet_contents(source_ws, target_ws) -> None:
    for row in source_ws.iter_rows():
        for cell in row:
            if isinstance(cell, MergedCell):
                continue
            target = target_ws.cell(row=cell.row, column=cell.column)
            target.value = cell.value
            _copy_cell_style(cell, target)
    for merged_range in source_ws.merged_cells.ranges:
        target_ws.merge_cells(str(merged_range))
    for col_key, dim in source_ws.column_dimensions.items():
        target_dim = target_ws.column_dimensions[col_key]
        target_dim.width = dim.width
        target_dim.hidden = dim.hidden
        target_dim.bestFit = dim.bestFit
    for row_key, dim in source_ws.row_dimensions.items():
        target_dim = target_ws.row_dimensions[row_key]
        target_dim.height = dim.height
        target_dim.hidden = dim.hidden
    target_ws.sheet_view.showGridLines = source_ws.sheet_view.showGridLines
    target_ws.freeze_panes = source_ws.freeze_panes
    target_ws.sheet_format.defaultRowHeight = source_ws.sheet_format.defaultRowHeight
    target_ws.sheet_format.defaultColWidth = source_ws.sheet_format.defaultColWidth
    target_ws.page_margins = copy(source_ws.page_margins)
    target_ws.print_options = copy(source_ws.print_options)
    target_ws.page_setup = copy(source_ws.page_setup)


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


def _xlsx_tag(name: str) -> str:
    return f"{{{_XLSX_MAIN_NS}}}{name}"


def _xlsx_package_rel_tag(name: str) -> str:
    return f"{{{_XLSX_PACKAGE_REL_NS}}}{name}"


def _xlsx_content_type_tag(name: str) -> str:
    return f"{{{_XLSX_CONTENT_TYPE_NS}}}{name}"


def _worksheet_paths_by_name(xlsx_parts: dict[str, bytes]) -> dict[str, str]:
    workbook_root = ET.fromstring(xlsx_parts["xl/workbook.xml"])
    rels_root = ET.fromstring(xlsx_parts["xl/_rels/workbook.xml.rels"])
    rel_targets = {rel.attrib["Id"]: rel.attrib["Target"] for rel in rels_root}
    paths: dict[str, str] = {}
    sheets = workbook_root.find(_xlsx_tag("sheets"))
    if sheets is None:
        return paths
    for sheet in sheets:
        sheet_name = str(sheet.attrib.get("name") or "")
        rel_id = sheet.attrib.get(f"{{{_XLSX_REL_NS}}}id")
        target = rel_targets.get(str(rel_id or ""))
        if not sheet_name or not target:
            continue
        paths[sheet_name] = target.lstrip("/") if target.startswith("/") else f"xl/{target}"
    return paths


def _shared_strings(xlsx_parts: dict[str, bytes]) -> list[str]:
    data = xlsx_parts.get("xl/sharedStrings.xml")
    if not data:
        return []
    root = ET.fromstring(data)
    values: list[str] = []
    for item in root.findall(_xlsx_tag("si")):
        texts = [node.text or "" for node in item.findall(f".//{_xlsx_tag('t')}")]
        values.append("".join(texts))
    return values


def _style_ids_with_bottom_border(xlsx_parts: dict[str, bytes]) -> set[int]:
    data = xlsx_parts.get("xl/styles.xml")
    if not data:
        return set()
    root = ET.fromstring(data)
    borders = list(root.find(_xlsx_tag("borders")) or [])
    style_ids: set[int] = set()
    for style_idx, xf in enumerate(list(root.find(_xlsx_tag("cellXfs")) or [])):
        border_id_text = xf.attrib.get("borderId")
        if border_id_text is None or not border_id_text.isdigit():
            continue
        border_id = int(border_id_text)
        if border_id >= len(borders):
            continue
        bottom = borders[border_id].find(_xlsx_tag("bottom"))
        if bottom is not None and bottom.attrib.get("style"):
            style_ids.add(style_idx)
    return style_ids


def _cell_column_index(coordinate: str) -> int | None:
    match = re.match(r"([A-Z]+)", str(coordinate or ""))
    if not match:
        return None
    return column_index_from_string(match.group(1))


def _set_xml_attr_text(attrs: str, name: str, value: str) -> str:
    if re.search(rf'\s{name}="[^"]*"', attrs):
        return re.sub(rf'\s{name}="[^"]*"', f' {name}="{value}"', attrs, count=1)
    return f'{attrs} {name}="{value}"'


def _patch_sheet_column_width_xml_text(sheet_xml: str, column_index: int, width: float | None) -> str:
    if not width:
        return sheet_xml
    pattern = re.compile(r'(<col\b[^>]*\bmin="' + str(column_index) + r'"[^>]*\bmax="' + str(column_index) + r'"[^>]*)/?>')

    def repl(match: re.Match[str]) -> str:
        attrs = match.group(1).rstrip("/")
        attrs = _set_xml_attr_text(attrs, "width", _format_number(width))
        attrs = _set_xml_attr_text(attrs, "customWidth", "1")
        return f"{attrs}/>"

    return pattern.sub(repl, sheet_xml, count=1)


def _template_xml_spans(content: bytes) -> dict:
    # Expat supplies structural byte offsets. Editing only those spans preserves
    # namespace declarations, extension XML, comments and unrelated package data.
    parser = expat.ParserCreate(namespace_separator="}")
    stack: list[dict] = []
    roots: list[dict] = []

    def tag_end(start: int) -> int:
        quote = None
        for index in range(start, len(content)):
            char = content[index]
            if quote is not None:
                if char == quote:
                    quote = None
            elif char in (34, 39):
                quote = char
            elif char == 62:
                return index + 1
        raise ValueError("template_xml_tag_unterminated")

    def start(name, attrs):
        offset = parser.CurrentByteIndex
        end = tag_end(offset)
        node = {"tag": "{" + name if "}" in name else name, "attrs": attrs,
                "start": offset, "open_end": end, "children": [],
                "self_closed": content[offset:end].rstrip().endswith(b"/>")}
        (stack[-1]["children"] if stack else roots).append(node)
        stack.append(node)

    def end(_name):
        node = stack.pop()
        node["close_start"] = node["open_end"] if node["self_closed"] else parser.CurrentByteIndex
        node["end"] = node["open_end"] if node["self_closed"] else tag_end(parser.CurrentByteIndex)

    parser.StartElementHandler = start
    parser.EndElementHandler = end
    parser.Parse(content, True)
    if len(roots) != 1:
        raise ValueError("template_xml_root_required")
    return roots[0]


def _template_xml_opening(content: bytes, node: dict, updates: dict[str, str | None]) -> bytes:
    opening = content[node["start"]:node["open_end"]].decode("utf-8")
    for name, value in updates.items():
        if node["attrs"].get(name) == value:
            continue
        # Consume complete quoted attributes, never an attribute-like substring
        # inside an unrelated extension attribute's value.
        attributes = re.finditer(r"\s+([^\s=/>]+)\s*=\s*(?:\"[^\"]*\"|'[^']*')", opening)
        match = next((item for item in attributes if item.group(1) == name), None)
        if match is not None:
            opening = opening[:match.start()] + opening[match.end():]
        if value is not None:
            index = opening.rfind("/>") if node["self_closed"] else opening.rfind(">")
            escaped = xml_escape(value, {'"': "&quot;"})
            opening = opening[:index] + f' {name}="{escaped}"' + opening[index:]
    return opening.encode("utf-8")


def _template_xml_insert(content: bytes, parent: dict, index: int, fragment: bytes) -> bytes:
    if parent["self_closed"]:
        opening = content[parent["start"]:parent["open_end"]]
        name = opening[1:].split(None, 1)[0].split(b"/")[0].split(b">")[0]
        replacement = opening[:-2] + b">" + fragment + b"</" + name + b">"
        return content[:parent["start"]] + replacement + content[parent["end"]:]
    return content[:index] + fragment + content[index:]


def _generated_template_cell(ws, cell) -> ET.Element:
    buffer = BytesIO()
    with xmlfile(buffer) as writer:
        write_cell(writer, ws, cell, cell.has_style)
    result = ET.fromstring(buffer.getvalue())
    for node in result.iter():
        if not node.tag.startswith("{"):
            node.tag = _xlsx_tag(node.tag)
    return result


def _replace_xml_cell_values(sheet_xml: str, updates: dict[int, tuple[dict, list[ET.Element]]]) -> str:
    if not updates:
        return sheet_xml
    content = sheet_xml.encode("utf-8")
    root = _template_xml_spans(content)
    data = next((node for node in root["children"] if node["tag"] == _xlsx_tag("sheetData")), None)
    if data is None:
        raise ValueError("template_sheet_data_required")
    rows = [node for node in data["children"] if node["tag"] == _xlsx_tag("row")]
    indices = [int(node["attrs"]["r"]) for node in rows]
    if indices != sorted(set(indices)):
        raise ValueError("template_row_order_invalid")

    def expand(opening: bytes, payload: bytes) -> bytes:
        name = opening[1:].split(None, 1)[0].split(b"/")[0].split(b">")[0]
        return opening[:-2] + b">" + payload + b"</" + name + b">"

    def apply_edits(start: int, end: int, edits: list[tuple[int, int, bytes]]) -> bytes:
        chunks = []
        cursor = start
        for left, right, replacement in sorted(edits, key=lambda edit: (edit[0], edit[1])):
            if left < cursor or right < left or right > end:
                raise ValueError("template_xml_edit_overlap")
            chunks.extend((content[cursor:left], replacement))
            cursor = right
        chunks.append(content[cursor:end])
        return b"".join(chunks)

    def cell_fragment(cell: dict, generated: ET.Element) -> bytes:
        opening = _template_xml_opening(content, cell, {"t": generated.get("t"), "s": generated.get("s")})
        payload = b"".join(ET.tostring(child, encoding="utf-8") for child in generated)
        if cell["self_closed"]:
            return expand(opening, payload)
        values = {_xlsx_tag(name) for name in ("f", "v", "is")}
        removals = [(child["start"], child["end"], b"") for child in cell["children"] if child["tag"] in values]
        inner = apply_edits(cell["open_end"], cell["close_start"], removals)
        return opening + payload + inner + content[cell["close_start"]:cell["end"]]

    # All offsets refer to the original sheet. Merge ordered updates into rows
    # once, then join non-overlapping edits without reparsing per cell.
    sheet_edits = []
    row_cursor = 0
    for row_idx, (row_attrs, generated_cells) in sorted(updates.items()):
        generated_columns = [column_index_from_string(re.sub(r"\d+$", "", cell.attrib["r"]))
                             for cell in generated_cells]
        if generated_columns != sorted(set(generated_columns)) or any(
            int(re.sub(r"^[A-Z]+", "", cell.attrib["r"])) != row_idx for cell in generated_cells
        ):
            raise ValueError("template_cell_order_invalid")
        while row_cursor < len(rows) and indices[row_cursor] < row_idx:
            row_cursor += 1
        if row_cursor == len(rows) or indices[row_cursor] != row_idx:
            element = ET.Element(_xlsx_tag("row"), {key: str(value) for key, value in row_attrs.items()})
            element.set("r", str(row_idx))
            element.extend(generated_cells)
            index = rows[row_cursor]["start"] if row_cursor < len(rows) else (
                rows[-1]["end"] if rows else data["open_end"])
            sheet_edits.append((index, index, ET.tostring(element, encoding="utf-8")))
            continue
        row = rows[row_cursor]
        cells = [node for node in row["children"] if node["tag"] == _xlsx_tag("c")]
        columns = [column_index_from_string(re.sub(r"\d+$", "", node["attrs"]["r"])) for node in cells]
        if columns != sorted(set(columns)) or any(
            int(re.sub(r"^[A-Z]+", "", node["attrs"]["r"])) != row_idx for node in cells
        ):
            raise ValueError("template_cell_order_invalid")
        if row["self_closed"]:
            payload = b"".join(ET.tostring(cell, encoding="utf-8") for cell in generated_cells)
            replacement = expand(content[row["start"]:row["open_end"]], payload)
        else:
            edits = []
            cell_cursor = 0
            for column, generated in zip(generated_columns, generated_cells, strict=True):
                while cell_cursor < len(cells) and columns[cell_cursor] < column:
                    cell_cursor += 1
                if cell_cursor < len(cells) and columns[cell_cursor] == column:
                    cell = cells[cell_cursor]
                    edits.append((cell["start"], cell["end"], cell_fragment(cell, generated)))
                else:
                    index = cells[cell_cursor]["start"] if cell_cursor < len(cells) else (
                        cells[-1]["end"] if cells else row["open_end"])
                    edits.append((index, index, ET.tostring(generated, encoding="utf-8")))
            replacement = apply_edits(row["start"], row["end"], edits)
        sheet_edits.append((row["start"], row["end"], replacement))
    if data["self_closed"]:
        payload = b"".join(edit[2] for edit in sheet_edits)
        replacement = expand(content[data["start"]:data["open_end"]], payload)
        sheet_edits = [(data["start"], data["end"], replacement)]
    return apply_edits(0, len(content), sheet_edits).decode("utf-8")


def _preserve_template_number_format_ids(source: ET.Element, generated: ET.Element) -> None:
    # openpyxl renumbers custom formats from 164; existing package styles must
    # retain their authored IDs, including gaps and equivalent aliases.
    old_group = source.find(_xlsx_tag("numFmts"))
    new_group = generated.find(_xlsx_tag("numFmts"))
    old = list(old_group) if old_group is not None else []
    new = list(new_group) if new_group is not None else []
    old_codes = {int(node.attrib["numFmtId"]): node.attrib["formatCode"] for node in old}
    new_codes = {int(node.attrib["numFmtId"]): node.attrib["formatCode"] for node in new}
    if len(old_codes) != len(old) or len(new_codes) != len(new):
        raise ValueError("template_number_formats_ambiguous")
    code_ids = {}
    for ident, code in old_codes.items():
        code_ids.setdefault(code, ident)
    next_id = max([163, *old_codes]) + 1
    mapping, additions = {}, []
    for ident, code in new_codes.items():
        if code not in code_ids:
            code_ids[code] = next_id
            node = ET.Element(_xlsx_tag("numFmt"))
            node.attrib.update(numFmtId=str(next_id), formatCode=code)
            additions.append(node)
            next_id += 1
        mapping[ident] = code_ids[code]
    for group_name in ("cellXfs", "cellStyleXfs"):
        original_group = source.find(_xlsx_tag(group_name))
        original_styles = list(original_group) if original_group is not None else []
        generated_group = generated.find(_xlsx_tag(group_name))
        for index, style in enumerate(generated_group if generated_group is not None else []):
            ident = int(style.get("numFmtId", "0"))
            mapped = mapping.get(ident, ident)
            if index < len(original_styles):
                original_id = int(original_styles[index].get("numFmtId", "0"))
                original_code = old_codes.get(original_id, BUILTIN_FORMATS.get(original_id))
                generated_code = new_codes.get(ident, BUILTIN_FORMATS.get(ident))
                if original_code is not None and original_code == generated_code:
                    mapped = original_id
            style.set("numFmtId", str(mapped))
    if old or additions:
        if new_group is None:
            new_group = ET.Element(_xlsx_tag("numFmts"))
            generated.insert(0, new_group)
        new_group[:] = [deepcopy(node) for node in old] + additions
        new_group.set("count", str(len(new_group)))


def _append_template_styles(parts: dict[str, bytes], workbook: Workbook) -> None:
    original = parts.get("xl/styles.xml")
    if original is None:
        raise ValueError("template_styles_required")
    try:
        source_root = ET.fromstring(original)
        if source_root.tag != _xlsx_tag("styleSheet"):
            raise ValueError("template_styles_namespace_invalid")
        generated = ET.fromstring(openpyxl_tostring(write_stylesheet(workbook)))
        _preserve_template_number_format_ids(source_root, generated)
        source = Stylesheet.from_tree(source_root)
        target = Stylesheet.from_tree(deepcopy(generated))
    except (ET.ParseError, IndexError, TypeError, ValueError, AttributeError) as exc:
        raise ValueError("template_styles_invalid") from exc
    # IndexedList can select a different, identical font/fill/border alias when
    # loading named styles. Restore original references only for equal objects.
    for group_name in ("cellStyleXfs", "cellXfs"):
        old_styles = getattr(source, group_name).xf
        new_styles = getattr(target, group_name).xf
        generated_group = generated.find(_xlsx_tag(group_name))
        for index, (old_style, new_style) in enumerate(zip(old_styles, new_styles)):
            for flag in ("pivotButton", "quotePrefix"):
                old_flag, new_flag = getattr(old_style, flag), getattr(new_style, flag)
                if old_flag in (None, False) and new_flag in (None, False):
                    setattr(new_style, flag, old_flag)
                    if old_flag is None:
                        generated_group[index].attrib.pop(flag, None)
                    else:
                        generated_group[index].set(flag, "0")
            for reference, pool in (("fontId", "fonts"), ("fillId", "fills"),
                                    ("borderId", "borders"), ("xfId", "cellStyleXfs")):
                old_id, new_id = getattr(old_style, reference), getattr(new_style, reference)
                old_pool, new_pool = getattr(source, pool), getattr(target, pool)
                if pool == "cellStyleXfs":
                    old_pool, new_pool = old_pool.xf, new_pool.xf
                if (old_id is not None and new_id is not None and old_id != new_id
                        and 0 <= old_id < len(old_pool) and 0 <= new_id < len(new_pool)
                        and old_pool[old_id] == new_pool[new_id]):
                    setattr(new_style, reference, old_id)
                    generated_group[index].set(reference, str(old_id))
    custom_formats = [item.numFmtId for item in target.numFmts.numFmt]
    if len(custom_formats) != len(set(custom_formats)):
        raise ValueError("template_number_formats_ambiguous")
    for style in [*target.cellXfs.xf, *target.cellStyleXfs.xf]:
        for reference, count in ((style.fontId, len(target.fonts)), (style.fillId, len(target.fills)),
                                 (style.borderId, len(target.borders)), (style.xfId, len(target.cellStyleXfs.xf))):
            if reference is not None and not 0 <= reference < count:
                raise ValueError("template_style_reference_invalid")
        if style.numFmtId is not None and style.numFmtId >= 164 and style.numFmtId not in custom_formats:
            raise ValueError("template_number_format_required")
    if any(style.xfId is None or not 0 <= style.xfId < len(target.cellStyleXfs.xf)
           for style in target.cellStyles.cellStyle):
        raise ValueError("template_named_style_reference_invalid")
    groups = ["numFmts", "fonts", "fills", "borders", "cellStyleXfs", "cellXfs", "cellStyles", "dxfs"]
    for name in groups:
        old, new = getattr(source, name), getattr(target, name)
        child = {"numFmts": "numFmt", "cellStyleXfs": "xf", "cellXfs": "xf", "cellStyles": "cellStyle"}.get(name)
        old = list(getattr(old, child)) if child and old is not None else list(old or [])
        new = list(getattr(new, child)) if child and new is not None else list(new or [])
        raw = _template_xml_spans(original)
        matches = [node for node in raw["children"] if node["tag"] == _xlsx_tag(name)]
        if len(matches) > 1:
            raise ValueError("template_style_group_ambiguous:" + name)
        existing = matches[0] if matches else None
        if existing is not None and (
            len(existing["children"]) != len(old)
            or int(existing["attrs"].get("count", len(old))) != len(old)
        ):
            raise ValueError("template_style_count_invalid:" + name)
        if new[:len(old)] != old or len(new) < len(old):
            raise ValueError("template_style_prefix_changed:" + name)
        if len(new) == len(old):
            continue
        generated_group = generated.find(_xlsx_tag(name))
        if generated_group is None:
            raise ValueError("template_style_group_required:" + name)
        addition = b"".join(ET.tostring(node, encoding="utf-8") for node in list(generated_group)[len(old):])
        if existing is None:
            order = groups + ["tableStyles", "colors", "extLst"]
            index = next((node["start"] for node in raw["children"]
                          if node["tag"].split("}")[-1] in order
                          and order.index(node["tag"].split("}")[-1]) > order.index(name)), raw["close_start"])
            original = _template_xml_insert(original, raw, index, ET.tostring(generated_group, encoding="utf-8"))
        else:
            original = _template_xml_insert(original, existing, existing["close_start"], addition)
            raw = _template_xml_spans(original)
            existing = next(node for node in raw["children"] if node["tag"] == _xlsx_tag(name))
            opening = _template_xml_opening(original, existing, {"count": str(len(new))})
            original = original[:existing["start"]] + opening + original[existing["open_end"]:]
    for path in _worksheet_paths_by_name(parts).values():
        sheet = ET.fromstring(parts[path])
        for node in sheet.iter():
            attribute = "style" if node.tag == _xlsx_tag("col") else "s"
            if node.tag in {_xlsx_tag("c"), _xlsx_tag("row"), _xlsx_tag("col")} and attribute in node.attrib:
                if not 0 <= int(node.attrib[attribute]) < len(target.cellXfs.xf):
                    raise ValueError("template_cell_style_reference_invalid")
    parts["xl/styles.xml"] = original


def _update_template_sheet_dimension(sheet_xml: str) -> str:
    content = sheet_xml.encode("utf-8")
    root = _template_xml_spans(content)
    data = next(node for node in root["children"] if node["tag"] == _xlsx_tag("sheetData"))
    coordinates = [cell["attrs"]["r"] for row in data["children"] if row["tag"] == _xlsx_tag("row")
                   for cell in row["children"] if cell["tag"] == _xlsx_tag("c")]
    if not coordinates:
        return sheet_xml
    bounds = [range_boundaries(coordinate) for coordinate in coordinates]
    dimension = next((node for node in root["children"] if node["tag"] == _xlsx_tag("dimension")), None)
    if dimension is not None:
        bounds.append(range_boundaries(dimension["attrs"]["ref"]))
    left, top = min(item[0] for item in bounds), min(item[1] for item in bounds)
    right, bottom = max(item[2] for item in bounds), max(item[3] for item in bounds)
    first, last = f"{get_column_letter(left)}{top}", f"{get_column_letter(right)}{bottom}"
    reference = first if first == last else first + ":" + last
    if dimension is not None:
        if dimension["attrs"].get("ref") == reference:
            return sheet_xml
        opening = _template_xml_opening(content, dimension, {"ref": reference})
        return (content[:dimension["start"]] + opening + content[dimension["open_end"]:]).decode("utf-8")
    element = ET.Element(_xlsx_tag("dimension"), {"ref": reference})
    position = next((node["start"] for node in root["children"] if node["tag"] != _xlsx_tag("sheetPr")), root["close_start"])
    return _template_xml_insert(content, root, position, ET.tostring(element, encoding="utf-8")).decode("utf-8")


def _patch_daily_delivery_evening_bottom_border_xml_text(sheet_xml: str, bottom_style_ids: set[int]) -> str:
    if not bottom_style_ids:
        return sheet_xml
    row_match = re.search(r'(<row[^>]*\br="19"[^>]*>)(?P<body>.*?)(</row>)', sheet_xml, re.DOTALL)
    if row_match is None:
        return sheet_xml
    body = row_match.group("body")
    cell_pattern = re.compile(r'<c(?P<attrs>[^>]*\br="[A-Z]+19"[^>]*)(?:/>|>.*?</c>)', re.DOTALL)
    cells: list[tuple[int, str, str, int | None]] = []
    source_styles: list[tuple[int, int]] = []
    for match in cell_pattern.finditer(body):
        attrs = match.group("attrs")
        coord_match = re.search(r'\br="([^"]+)"', attrs)
        style_match = re.search(r'\bs="([^"]+)"', attrs)
        col_idx = _cell_column_index(coord_match.group(1) if coord_match else "")
        style_id = int(style_match.group(1)) if style_match and style_match.group(1).isdigit() else None
        if col_idx is None:
            continue
        cells.append((match.start(), match.end(), attrs, col_idx, style_id))  # type: ignore[arg-type]
        if style_id in bottom_style_ids:
            source_styles.append((col_idx, int(style_id)))
    if not source_styles:
        return sheet_xml
    next_body = body
    for start, end, attrs, col_idx, style_id in reversed(cells):  # type: ignore[misc]
        if style_id in bottom_style_ids:
            continue
        nearest_style = min(source_styles, key=lambda item: abs(item[0] - col_idx))[1]
        original_cell = next_body[start:end]
        patched_attrs = _set_xml_attr_text(attrs, "s", str(nearest_style))
        patched_cell = original_cell.replace(f"<c{attrs}", f"<c{patched_attrs}", 1)
        next_body = next_body[:start] + patched_cell + next_body[end:]
    return sheet_xml[: row_match.start("body")] + next_body + sheet_xml[row_match.end("body") :]


def _xlsx_parts_from_bytes(template_bytes: bytes) -> dict[str, bytes]:
    with zipfile.ZipFile(BytesIO(template_bytes), "r") as source:
        return {name: source.read(name) for name in source.namelist()}


def _write_xlsx_parts(output_path: Path, parts: dict[str, bytes]) -> None:
    with zipfile.ZipFile(output_path, "w", zipfile.ZIP_DEFLATED) as target:
        for name, content in parts.items():
            target.writestr(name, content)


def _drop_calc_chain(parts: dict[str, bytes]) -> None:
    if "xl/calcChain.xml" not in parts:
        return
    parts.pop("xl/calcChain.xml", None)
    rels_path = "xl/_rels/workbook.xml.rels"
    if rels_path in parts:
        rels_root = ET.fromstring(parts[rels_path])
        for rel in list(rels_root.findall(_xlsx_package_rel_tag("Relationship"))):
            if str(rel.attrib.get("Target") or "").endswith("calcChain.xml"):
                rels_root.remove(rel)
        parts[rels_path] = ET.tostring(rels_root, encoding="utf-8", xml_declaration=True)
    content_types_path = "[Content_Types].xml"
    if content_types_path in parts:
        content_root = ET.fromstring(parts[content_types_path])
        for override in list(content_root.findall(_xlsx_content_type_tag("Override"))):
            if override.attrib.get("PartName") == "/xl/calcChain.xml":
                content_root.remove(override)
        parts[content_types_path] = ET.tostring(content_root, encoding="utf-8", xml_declaration=True)


def _is_delivery_static_artifact_value(value: Any) -> bool:
    if value in {"v", "V", 0, "0", "./"}:
        return True
    return False


def _remove_delivery_static_artifacts(workbook: Workbook) -> None:
    for ws in workbook.worksheets:
        for row in ws.iter_rows():
            for cell in row:
                if isinstance(cell, MergedCell):
                    continue
                if _is_delivery_static_artifact_value(cell.value):
                    cell.value = None


def _remap_copied_sheet_formula(formula: str, source_name: str, target_name: str) -> str:
    from openpyxl.formula import Tokenizer
    from openpyxl.utils.cell import quote_sheetname

    has_equals = formula.startswith("=")
    tokens = Tokenizer(formula if has_equals else "=" + formula).items
    changed = False
    for token in tokens:
        if token.type != "OPERAND" or token.subtype != "RANGE":
            continue
        qualifier, separator, address = token.value.rpartition("!")
        sheet = qualifier[1:-1].replace("''", "'") if qualifier.startswith("'") and qualifier.endswith("'") else qualifier
        if separator and sheet == source_name:
            token.value = quote_sheetname(target_name) + "!" + address
            changed = True
    if not changed:
        return formula
    return ("=" if has_equals else "") + "".join(token.value for token in tokens)


def _patch_template_package_with_workbook_values(
    workbook: Workbook,
    *,
    template_bytes: bytes,
    output_path: Path,
    min_row: int = 1,
    max_row: int | None = None,
    worksheet_sources: dict[str, str] | None = None,
    modified_worksheets: set[str] | None = None,
    sync_removed_merges: bool = False,
    header_merge_rows: tuple[int, int] | None = None,
) -> None:
    parts = _xlsx_parts_from_bytes(template_bytes)
    _drop_calc_chain(parts)
    shared_strings = _shared_strings(parts)
    bottom_style_ids = _style_ids_with_bottom_border(parts)
    workbook_root = ET.fromstring(parts["xl/workbook.xml"])
    sheet_paths = _worksheet_paths_by_name(parts)
    sheet_nodes = list(workbook_root.find(_xlsx_tag("sheets")) or [])
    if worksheet_sources is not None:
        if (set(worksheet_sources) != set(workbook.sheetnames)
                or set(worksheet_sources.values()) != set(sheet_paths)):
            raise ValueError("template_worksheet_sources_mismatch")
        original_names = set(sheet_paths)
        if not original_names.issubset(workbook.sheetnames):
            raise ValueError("template_original_worksheets_required")
        for ws in workbook.worksheets:
            if ws.title in original_names:
                if worksheet_sources[ws.title] != ws.title:
                    raise ValueError("template_original_worksheet_source_changed")
                continue
            source_name = worksheet_sources[ws.title]
            source_path = sheet_paths[source_name]
            source_xml = ET.fromstring(parts[source_path])
            if source_xml.find(_xlsx_tag("tableParts")) is not None:
                raise ValueError("template_table_worksheet_clone_unsupported")
            for row in ws.iter_rows():
                for cell in row:
                    if cell.data_type == "f" and isinstance(cell.value, str):
                        cell.value = _remap_copied_sheet_formula(cell.value, source_name, ws.title)
            new_path = f"xl/worksheets/sawa-{uuid4().hex}.xml"
            parts[new_path] = parts[source_path]
            source_rels = str(Path(source_path).parent / "_rels" / (Path(source_path).name + ".rels"))
            if source_rels in parts:
                new_rels = str(Path(new_path).parent / "_rels" / (Path(new_path).name + ".rels"))
                parts[new_rels] = parts[source_rels]
            rel_ns = "http://schemas.openxmlformats.org/package/2006/relationships"
            rel_id = "sawa-" + uuid4().hex
            rel = ET.Element(f"{{{rel_ns}}}Relationship", {
                "Id": rel_id, "Type": _XLSX_REL_NS + "/worksheet",
                "Target": new_path.removeprefix("xl/"),
            })
            rel_content = parts["xl/_rels/workbook.xml.rels"]
            rel_root = _template_xml_spans(rel_content)
            parts["xl/_rels/workbook.xml.rels"] = _template_xml_insert(
                rel_content, rel_root, rel_root["close_start"], ET.tostring(rel, encoding="utf-8"),
            )
            source_node = next(node for node in sheet_nodes if node.attrib["name"] == source_name)
            new_node = ET.Element(source_node.tag, {
                **source_node.attrib, "name": ws.title,
                "sheetId": str(max(int(node.attrib["sheetId"]) for node in sheet_nodes) + 1),
                f"{{{_XLSX_REL_NS}}}id": rel_id, "state": ws.sheet_state,
            })
            content = parts["xl/workbook.xml"]
            root = _template_xml_spans(content)
            sheets = next(node for node in root["children"] if node["tag"] == _xlsx_tag("sheets"))
            parts["xl/workbook.xml"] = _template_xml_insert(
                content, sheets, sheets["close_start"], ET.tostring(new_node, encoding="utf-8"),
            )
            content = parts["[Content_Types].xml"]
            root = _template_xml_spans(content)
            source_type = next(node for node in ET.fromstring(content)
                               if node.attrib.get("PartName") == "/" + source_path)
            new_type = ET.Element(source_type.tag, {**source_type.attrib, "PartName": "/" + new_path})
            parts["[Content_Types].xml"] = _template_xml_insert(
                content, root, root["close_start"], ET.tostring(new_type, encoding="utf-8"),
            )
            source_index = next(i for i, node in enumerate(sheet_nodes) if node.attrib["name"] == source_name)
            defined_names = workbook_root.find(_xlsx_tag("definedNames"))
            additions = []
            for name in (defined_names if defined_names is not None else []):
                if name.attrib.get("localSheetId") != str(source_index):
                    continue
                cloned = deepcopy(name)
                cloned.attrib["localSheetId"] = str(workbook.worksheets.index(ws))
                if cloned.text:
                    cloned.text = _remap_copied_sheet_formula(cloned.text, source_name, ws.title)
                additions.append(ET.tostring(cloned, encoding="utf-8"))
            if additions:
                content = parts["xl/workbook.xml"]
                root = _template_xml_spans(content)
                names = next(node for node in root["children"] if node["tag"] == _xlsx_tag("definedNames"))
                parts["xl/workbook.xml"] = _template_xml_insert(
                    content, names, names["close_start"], b"".join(additions),
                )
            sheet_nodes.append(new_node)
            sheet_paths[ws.title] = new_path
    if len(workbook.worksheets) != len(sheet_nodes):
        raise ValueError("template-preserving xlsx output cannot add or remove sheets")
    ordered_paths: list[str] = []
    workbook_xml_changed = False
    for sheet_node in sheet_nodes:
        rel_id = sheet_node.attrib.get(f"{{{_XLSX_REL_NS}}}id")
        rels_root = ET.fromstring(parts["xl/_rels/workbook.xml.rels"])
        rel_targets = {rel.attrib["Id"]: rel.attrib["Target"] for rel in rels_root}
        target = rel_targets.get(str(rel_id or ""))
        ordered_paths.append(target.lstrip("/") if target.startswith("/") else f"xl/{target}")
    for index, ws in enumerate(workbook.worksheets):
        if sheet_nodes[index].attrib.get("name") != ws.title:
            sheet_nodes[index].attrib["name"] = ws.title
            workbook_xml_changed = True
        sheet_path = sheet_paths.get(ws.title) or ordered_paths[index]
        if not sheet_path or sheet_path not in parts:
            raise ValueError(f"template-preserving xlsx output cannot add or rename sheet: {ws.title}")
        if modified_worksheets is not None and ws.title not in modified_worksheets:
            continue
        row_stop = max_row if max_row is not None else ws.max_row
        row_indices = set(range(min_row, min(ws.max_row, row_stop) + 1))
        original_root = ET.fromstring(parts[sheet_path])
        original_sheet_data = original_root.find(_xlsx_tag("sheetData"))
        if original_sheet_data is not None:
            for original_row in original_sheet_data.findall(_xlsx_tag("row")):
                original_row_idx = int(original_row.attrib.get("r", "0") or 0)
                for original_cell in original_row.findall(_xlsx_tag("c")):
                    value_node = original_cell.find(_xlsx_tag("v"))
                    inline_node = original_cell.find(_xlsx_tag("is"))
                    original_value = value_node.text if value_node is not None else None
                    if (
                        original_cell.attrib.get("t") == "s"
                        and original_value is not None
                        and str(original_value).isdigit()
                    ):
                        index = int(original_value)
                        if 0 <= index < len(shared_strings):
                            original_value = shared_strings[index]
                    if inline_node is not None:
                        text_node = inline_node.find(_xlsx_tag("t"))
                        original_value = text_node.text if text_node is not None else original_value
                    if _is_delivery_static_artifact_value(original_value):
                        row_indices.add(original_row_idx)
        sheet_xml = parts[sheet_path].decode("utf-8")
        original_cells = {cell.attrib["r"]: cell for cell in original_root.iter(_xlsx_tag("c"))}
        updates = {}
        for row_idx in sorted(row_indices):
            generated_cells = []
            for col_idx in range(1, ws.max_column + 1):
                coordinate = f"{get_column_letter(col_idx)}{row_idx}"
                cell = ws.cell(row=row_idx, column=col_idx)
                if isinstance(cell, MergedCell):
                    continue
                generated = _generated_template_cell(ws, cell)
                if coordinate not in original_cells and not len(generated) and not cell.has_style:
                    continue
                generated_cells.append(generated)
            if generated_cells:
                row_attrs = dict(ws.row_dimensions[row_idx]) if row_idx in ws.row_dimensions else {}
                updates[row_idx] = (row_attrs, generated_cells)
        sheet_xml = _replace_xml_cell_values(sheet_xml, updates)
        if sync_removed_merges:
            content = sheet_xml.encode("utf-8")
            spans = _template_xml_spans(content)
            merge_span = next((node for node in spans["children"]
                               if node["tag"] == _xlsx_tag("mergeCells")), None)
            original_merges = original_root.find(_xlsx_tag("mergeCells"))
            recorded = {node.attrib["ref"] for node in original_merges} if original_merges is not None else set()
            current = {str(merged) for merged in ws.merged_cells.ranges}
            added = current - recorded
            if added:
                from openpyxl.worksheet.cell_range import CellRange
                if (header_merge_rows is None or not 1 <= header_merge_rows[0] <= header_merge_rows[1]
                        or any((CellRange(ref).min_row, CellRange(ref).max_row) != header_merge_rows
                               or CellRange(ref).min_col != CellRange(ref).max_col for ref in added)):
                    raise ValueError("template_merge_addition_unsupported")
            if recorded != current:
                retained = deepcopy(original_merges) if original_merges is not None else ET.Element(_xlsx_tag("mergeCells"))
                for node in list(retained):
                    if node.attrib["ref"] not in current:
                        retained.remove(node)
                for ref in sorted(added):
                    ET.SubElement(retained, _xlsx_tag("mergeCell"), {"ref": ref})
                retained.set("count", str(len(retained)))
                replacement = ET.tostring(retained, encoding="utf-8") if len(retained) else b""
                if merge_span is not None:
                    content = content[:merge_span["start"]] + replacement + content[merge_span["end"]:]
                elif replacement:
                    prior = {"sheetData", "sheetCalcPr", "sheetProtection", "protectedRanges", "scenarios",
                             "autoFilter", "sortState", "dataConsolidate", "customSheetViews"}
                    index = max((node["end"] for node in spans["children"] if node["tag"].split("}")[-1] in prior), default=spans["open_end"])
                    content = _template_xml_insert(content, spans, index, replacement)
                sheet_xml = content.decode("utf-8")
        sheet_xml = _update_template_sheet_dimension(sheet_xml)
        for col_key, dim in ws.column_dimensions.items():
            col_idx = column_index_from_string(col_key)
            sheet_xml = _patch_sheet_column_width_xml_text(sheet_xml, col_idx, dim.width)
        sheet_xml = _patch_daily_delivery_evening_bottom_border_xml_text(sheet_xml, bottom_style_ids)
        parts[sheet_path] = sheet_xml.encode("utf-8")
    if workbook_xml_changed:
        content = parts["xl/workbook.xml"]
        root = _template_xml_spans(content)
        sheets = next(node for node in root["children"] if node["tag"] == _xlsx_tag("sheets"))
        nodes = [node for node in sheets["children"] if node["tag"] == _xlsx_tag("sheet")]
        for node, ws in reversed(list(zip(nodes, workbook.worksheets, strict=True))):
            opening = _template_xml_opening(content, node, {"name": ws.title})
            content = content[:node["start"]] + opening + content[node["open_end"]:]
        parts["xl/workbook.xml"] = content
    _append_template_styles(parts, workbook)
    _write_xlsx_parts(output_path, parts)


def _save_reference_daily_delivery_workbook_preserving_template_package(
    workbook: Workbook,
    output_path: Path,
) -> None:
    workbook.save(output_path)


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


def _apply_daily_label_sheet_shape(ws, max_rows: int | None = None) -> None:
    thin = Side(style="thin", color="000000")
    hair = Side(style="hair", color="000000")
    header_fill = PatternFill("solid", fgColor="FFFF99")
    cold_fill = PatternFill("solid", fgColor="CCFFFF")
    warm_fill = PatternFill("solid", fgColor="FFCCFF")
    header_font = Font(name="ＭＳ Ｐゴシック", size=11, bold=False)
    body_font = Font(name="ＭＳ Ｐゴシック", size=11)
    center = Alignment(horizontal="center", vertical="center", wrap_text=True)
    left = Alignment(horizontal="left", vertical="center", wrap_text=True)
    for row_idx in range(1, (max_rows or ws.max_row) + 1):
        ws.row_dimensions[row_idx].height = 25.5
    if max_rows and ws.max_row < max_rows:
        for row_idx in range(ws.max_row + 1, max_rows + 1):
            ws.cell(row=row_idx, column=11, value="")
    ws.row_dimensions[1].height = 39
    for col_idx, width in enumerate([8.125, 6.5, 15.25, 6.375, 14.625, 10, 22.5, 13.75, 9, 12, 10], start=1):
        ws.column_dimensions[get_column_letter(col_idx)].width = width
    for row in ws.iter_rows(min_row=1, max_row=min(ws.max_row, 80), min_col=1, max_col=11):
        for cell in row:
            cell.font = body_font
            cell.alignment = left if cell.column in {7, 8} else center
            if cell.row == 1:
                cell.font = header_font
                cell.fill = header_fill
            elif cell.column == 6 and str(cell.value or "") == "冷菜":
                cell.fill = cold_fill
            elif cell.column == 6 and str(cell.value or "") == "温菜":
                cell.fill = warm_fill
            cell.border = Border(
                left=thin if cell.column == 1 else hair,
                right=thin if cell.column == 11 else hair,
                top=thin if cell.row == 1 else hair,
                bottom=thin if cell.row in {1, ws.max_row} else hair,
            )


def _populate_daily_label_menu_sheet(ws, target_date: dt_date) -> None:
    ws.append(["製造日", "賞味期限", "時間", "メニュー", "温・冷", "商品名１", "商品名２", "内容詳細", "赤字は触らない", "", ""])
    manufacture_date = target_date - timedelta(days=4)
    for row_idx, (daypart, menu_category, temp, product_name, product_name2, detail) in enumerate(
        DAILY_LABEL_MENU_ROWS,
        start=2,
    ):
        ws.cell(row=row_idx, column=1, value=manufacture_date if row_idx == 2 else "")
        ws.cell(row=row_idx, column=2, value=target_date if row_idx == 2 else "")
        ws.cell(row=row_idx, column=3, value=daypart)
        ws.cell(row=row_idx, column=4, value=menu_category)
        ws.cell(row=row_idx, column=5, value=temp)
        ws.cell(row=row_idx, column=6, value=product_name)
        ws.cell(row=row_idx, column=7, value=product_name2)
        ws.cell(row=row_idx, column=8, value=detail)
    _apply_daily_label_sheet_shape(ws, DAILY_LABEL_SHEET_MAX_ROWS.get(ws.title))


def _populate_label_sheet(ws, fieldnames: list[str], rows: list[dict]) -> None:
    ws.append(fieldnames)
    for row in rows:
        ws.append([row.get(field, "") for field in fieldnames])
    _apply_daily_label_sheet_shape(ws)


def _daily_label_sheet_name(facility_code: str | None, facility_name: str | None) -> str:
    code = str(facility_code or "").strip()
    if code in DAILY_LABEL_SHEET_BY_FACILITY_ID:
        return DAILY_LABEL_SHEET_BY_FACILITY_ID[code]
    name = str(facility_name or code or "").strip()
    return name or "ラベル"


def _daily_label_group_sort_key(group: dict) -> tuple[int, str]:
    sheet_name = _daily_label_sheet_name(group.get("facility_code"), group.get("facility_name"))
    try:
        return DAILY_LABEL_SHEET_ORDER.index(sheet_name), sheet_name
    except ValueError:
        return len(DAILY_LABEL_SHEET_ORDER), sheet_name


def _daily_label_line_quantity(line: dict) -> tuple[Any, float | None]:
    qty = line.get("quantity_corrected")
    if qty is None:
        qty = line.get("quantity_original")
    if qty is None:
        return None, None
    if isinstance(qty, bool):
        raise ValueError("label_quantity_unresolved")
    try:
        value = float(qty)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError("label_quantity_unresolved") from exc
    if not math.isfinite(value):
        raise ValueError("label_quantity_unresolved")
    return qty, value


def _line_to_label_bag(order_id: str, facility_code: str | None, line: dict) -> dict:
    qty, _ = _daily_label_line_quantity(line)
    if qty is None:
        raise ValueError("label_quantity_unresolved")
    return {
        "order_id": order_id,
        "facility": facility_code,
        "date": _ensure_date(line.get("date")),
        "daypart": line.get("daypart"),
        "menu_name": line.get("menu_name"),
        "menu_category": line.get("menu_category"),
        "diet_type": line.get("diet_type"),
        "source_diet_type": line.get("source_diet_type"),
        "area_id": line.get("area_id"),
        "bag_type": line.get("bag_type"),
        "menu_unit_type": line.get("menu_unit_type"),
        "menu_qty_per_serving": line.get("menu_qty_per_serving"),
        "menu_temp_type": line.get("menu_temp_type"),
        "quantity": qty,
    }


def _append_zero_quantity_label_bags(group: dict, ctx: dict, target_date: dt_date) -> None:
    existing_keys = {
        (
            _ensure_date(bag.get("date")),
            bag.get("daypart"),
            bag.get("menu_name"),
            bag.get("diet_type"),
            bag.get("area_id"),
        )
        for bag in group.get("bags", [])
    }
    order_id = str(ctx.get("order_for_outputs", {}).get("id") or ctx.get("order", {}).get("id") or "")
    facility_code = str(ctx.get("order_for_outputs", {}).get("facility") or "").strip()
    pending_bags: list[dict] = []
    for line in ctx.get("order_lines", []):
        line_date = _ensure_date(line.get("date"))
        if line_date != target_date:
            continue
        _, qty_value = _daily_label_line_quantity(line)
        if qty_value is None or qty_value != 0:
            continue
        key = (
            line_date,
            line.get("daypart"),
            line.get("menu_name"),
            line.get("diet_type"),
            line.get("area_id"),
        )
        if key in existing_keys:
            continue
        zero_bag = _line_to_label_bag(order_id, facility_code, line)
        pending_bags.append(zero_bag)
        existing_keys.add(key)
    if pending_bags:
        pending_bags = _apply_daily_label_facility_rules_to_bags(
            pending_bags,
            group.get("facility_config") if isinstance(group.get("facility_config"), dict) else None,
            facility_code,
        )
        group.setdefault("bags", []).extend(pending_bags)


def _append_zero_quantity_label_bags_for_order_context(bags: list[dict], ctx: dict, target_date: dt_date) -> list[dict]:
    facility_config = ctx.get("facility_config") if isinstance(ctx.get("facility_config"), dict) else {}
    group = {
        "bags": list(bags),
        "facility_config": facility_config,
    }
    _append_zero_quantity_label_bags(group, ctx, target_date)
    return group.get("bags") or []


def _create_daily_labels_sheet(
    workbook,
    used_titles: set[str],
    *,
    title_seed: str,
    bags: list[dict],
    label_profile: dict,
    facility_name: str | None,
) -> str:
    labels, label_fields, _ = _build_label_rows(bags, label_profile, facility_name)
    if not labels:
        raise ValueError("label rows not found for target date")
    ws = workbook.create_sheet(title=_safe_sheet_title(title_seed, "ラベル", used_titles))
    _populate_label_sheet(ws, label_fields, labels)
    return ws.title


def _safe_output_filename(value: str, fallback: str) -> str:
    text = str(value or "").strip() or fallback
    text = re.sub(r'[\\/:*?"<>|]+', "_", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text or fallback


def _create_daily_label_workbook_bytes(
    *,
    target_date: dt_date,
    group: dict,
) -> tuple[bytes, str]:
    workbook = Workbook()
    workbook.remove(workbook.active)
    used_titles: set[str] = set()
    sheet_name = _create_daily_labels_sheet(
        workbook,
        used_titles,
        title_seed=_daily_label_sheet_name(group.get("facility_code"), group.get("facility_name")),
        bags=group["bags"],
        label_profile=group["label_profile"],
        facility_name=group["facility_config"].get("facility_name"),
    )
    buffer = BytesIO()
    workbook.save(buffer)
    facility_name = str(group.get("facility_name") or group.get("facility_code") or sheet_name or "facility").strip()
    filename = _safe_output_filename(f"{target_date.isoformat()}_{facility_name}_labels.xlsx", "daily_labels.xlsx")
    return buffer.getvalue(), filename


def _create_daily_label_csv_bytes(
    *,
    target_date: dt_date,
    group: dict,
) -> tuple[bytes, str]:
    labels, label_fields, _ = _build_label_rows(
        group["bags"],
        group["label_profile"],
        group["facility_config"].get("facility_name"),
    )
    if not labels:
        raise ValueError("label rows not found for target date")
    buffer = StringIO(newline="")
    writer = csv.DictWriter(buffer, fieldnames=label_fields)
    writer.writeheader()
    for label in labels:
        writer.writerow({field: label.get(field, "") for field in label_fields})
    facility_name = str(group.get("facility_name") or group.get("facility_code") or "facility").strip()
    filename = _safe_output_filename(f"{target_date.isoformat()}_{facility_name}_labels.csv", "daily_labels.csv")
    return buffer.getvalue().encode("cp932"), filename


def build_label_workbook_for_order(order_id: str, *, target_date: dt_date | None = None) -> tuple[Path, str]:
    ctx = _prepare_output_context(order_id, include_bags=True, include_ocr_menu_meta=False, require_invoice=False)
    bags = ctx.get("bags") or []
    if target_date is not None:
        bags = [bag for bag in bags if _ensure_date(bag.get("date")) == target_date]
        bags = _append_zero_quantity_label_bags_for_order_context(bags, ctx, target_date)
    if not bags:
        raise ValueError("label rows not found")
    workbook = Workbook()
    workbook.remove(workbook.active)
    used_titles: set[str] = set()
    facility_config = ctx.get("facility_config") or {}
    order_for_outputs = ctx.get("order_for_outputs") or ctx.get("order") or {}
    facility_code = str(order_for_outputs.get("facility") or "").strip()
    facility_name = str(facility_config.get("facility_name") or facility_code or "").strip()
    sheet_name = _create_daily_labels_sheet(
        workbook,
        used_titles,
        title_seed=_daily_label_sheet_name(facility_code, facility_name),
        bags=bags,
        label_profile=ctx["label_profile"],
        facility_name=facility_name,
    )
    date_part = target_date.isoformat() if target_date else "all"
    filename = _safe_output_filename(f"{date_part}_{facility_name or sheet_name}_labels.xlsx", f"{order_id}_labels.xlsx")
    path = local_directory(OUTPUT_DIR) / f"{order_id}_labels_{date_part}_{uuid4().hex}.xlsx"
    workbook.save(path)
    return path, filename


def build_label_csv_for_order(order_id: str, *, target_date: dt_date | None = None) -> tuple[Path, str]:
    ctx = _prepare_output_context(order_id, include_bags=True, include_ocr_menu_meta=False, require_invoice=False)
    bags = ctx.get("bags") or []
    if target_date is not None:
        bags = [bag for bag in bags if _ensure_date(bag.get("date")) == target_date]
        bags = _append_zero_quantity_label_bags_for_order_context(bags, ctx, target_date)
    if not bags:
        raise ValueError("label rows not found")
    facility_config = ctx.get("facility_config") or {}
    facility_name = str(facility_config.get("facility_name") or "").strip()
    labels, label_fields, _ = _build_label_rows(bags, ctx["label_profile"], facility_name)
    if not labels:
        raise ValueError("label rows not found")
    date_part = target_date.isoformat() if target_date else "all"
    filename = _safe_output_filename(f"{date_part}_{facility_name or order_id}_labels.csv", f"{order_id}_labels.csv")
    path = local_directory(OUTPUT_DIR) / f"{order_id}_labels_{date_part}_{uuid4().hex}.csv"
    _write_label_csv(path, labels, label_fields)
    return path, filename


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
    temp_path = (output_dir if output_dir is not None else local_directory(OUTPUT_DIR)) / f"{order_id}_daily_bundle_{uuid4().hex}.xlsx"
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


_WEEKLY_WEIGHT_DAYPART_SLOTS = [
    ("朝", ["副①", "副②"]),
    ("昼", ["主Ａ", "副①", "副②"]),
    ("夕", ["主", "副①", "副②"]),
]
_WEEKLY_WEIGHT_REGULAR_DIETS = {"regular", "regular_bag", "staff", "daycare", "1600kcal"}
_WEEKLY_WEIGHT_SOFT_MIXER_DIETS = {"soft", "mixer", "soft_mixer"}


def _weekly_weight_start(target_date: dt_date) -> dt_date:
    return target_date - timedelta(days=(target_date.weekday() + 1) % 7)


def weekly_weight_period(
    target_date: dt_date | None = None, *, start: dt_date | None = None, end: dt_date | None = None,
) -> tuple[dt_date, dt_date]:
    if (start is None) != (end is None):
        raise ValueError("weekly_weight_period_pair_required")
    if start is not None:
        if (type(start) is not dt_date or type(end) is not dt_date or end < start
                or (end - start).days > 6 or _weekly_weight_start(start) != _weekly_weight_start(end)):
            raise ValueError("weekly_weight_period_invalid")
        if target_date is not None and (type(target_date) is not dt_date or not start <= target_date <= end):
            raise ValueError("weekly_weight_date_period_mismatch")
        return start, end
    if type(target_date) is not dt_date:
        raise ValueError("weekly_weight_date_required")
    week_start = _weekly_weight_start(target_date)
    return week_start, week_start + timedelta(days=6)


def _weekly_weight_sheet_title(week_start: dt_date, week_end: dt_date | None = None) -> str:
    if week_end is None:
        week_end = week_start + timedelta(days=6)
    return f"{week_start.month}月{week_start.day}日～{week_end.month}月{week_end.day}日"


def _weekly_weight_reference_layout_path() -> Path | None:
    relative_path = Path("input_example") / "2026.0512" / "May 10-16 2026 Weight.xlsx"
    for parent in Path(__file__).resolve().parents:
        candidate = parent / relative_path
        if candidate.exists():
            return candidate
    return None


def _normalize_weekly_weight_slot(value: Any) -> str:
    text = str(value or "").strip()
    compact = re.sub(r"\s+", "", text)
    if compact in {"副1", "副①", "副一", "副菜1", "副菜①", "副菜一"}:
        return "副①"
    if compact in {"副2", "副②", "副二", "副菜2", "副菜②", "副菜二"}:
        return "副②"
    if compact.upper() in {"主A", "主Ａ", "主菜A", "主菜Ａ"}:
        return "主Ａ"
    if compact in {"主", "主菜"}:
        return "主"
    raise ValueError("weekly_weight_category_unresolved")


def _weekly_weight_slot_for_line(line: dict) -> str:
    raw_daypart = str(line.get("daypart") or "").strip()
    daypart = {"朝": "朝", "朝食": "朝", "昼": "昼", "昼食": "昼", "夕": "夕", "夕食": "夕"}.get(raw_daypart)
    if daypart is None:
        raise ValueError("weekly_weight_daypart_unresolved")
    slot = _normalize_weekly_weight_slot(line.get("menu_category"))
    if slot == "主":
        slot = {"朝": "副①", "昼": "主Ａ", "夕": "主"}[daypart]
    if slot not in dict(_WEEKLY_WEIGHT_DAYPART_SLOTS)[daypart]:
        raise ValueError("weekly_weight_slot_unsupported")
    return slot


def _weekly_weight_format_amount(amounts: dict[str, float]) -> Any:
    literal = amounts.get("__literal__") if isinstance(amounts, dict) else None
    if literal not in (None, ""):
        return literal
    if not amounts:
        return None
    main_unit = amounts.get("__main_unit__")
    main_count = amounts.get("__main_count__")
    garnish_amount = amounts.get("__garnish_amount__")
    if main_unit not in (None, "") and main_count not in (None, ""):
        main = f"{_format_number(float(main_count))}{main_unit}"
        try:
            garnish_value = float(garnish_amount)
        except (TypeError, ValueError):
            garnish_value = 0.0
        if math.isfinite(garnish_value) and garnish_value > 0:
            garnish_unit = str(amounts.get("__garnish_unit__") or "g")
            display_value = round(garnish_value / 1000, 1) if garnish_unit == "g" else garnish_value
            garnish_label = str(amounts.get("__garnish_label__") or "")
            separator = str(amounts.get("__garnish_separator__") or "、")
            return f"{main}{separator}{garnish_label}{_format_number(display_value)}"
        return main
    parts: list[str] = []
    for unit, raw_value in sorted(amounts.items(), key=lambda item: item[0]):
        if str(unit).startswith("__"):
            continue
        try:
            value = float(raw_value)
        except (TypeError, ValueError):
            continue
        if not math.isfinite(value):
            continue
        if unit == "g":
            parts.append(round(value / 1000, 1))
        else:
            parts.append(f"{_format_number(value)}{unit}")
    if not parts:
        return None
    if len(parts) == 1:
        return parts[0]
    return "、".join(str(part) for part in parts)


def _weekly_weight_rule_garnish_label(menu_name: str, diet: str) -> tuple[str, str]:
    separator = "、" if diet in {"soft", "mixer", "soft_mixer"} else "＋"
    if "煮込みハンバーグ" in menu_name:
        return ("", "、") if diet in {"soft", "mixer", "soft_mixer"} else ("ソース", "＋")
    if "アジのちゃんちゃん焼き" in menu_name:
        return "野菜", separator
    if any(name in menu_name for name in ("鶏唐揚げ", "サバの塩焼き", "チキンカツ")):
        return "添", "、"
    return "", separator


def _weekly_weight_add_amount(target: dict[str, float], line: dict, quantity: float) -> None:
    literal = line.get("actual_amount_label") or line.get("weekly_weight_amount_label")
    if literal not in (None, ""):
        target["__literal__"] = str(literal)
        return
    rule_amounts = order_service._daily_bag_rule_amounts(line, quantity)  # noqa: SLF001
    if rule_amounts:
        main_items = [(unit, value) for unit, value in rule_amounts.items() if unit != "g"]
        if main_items:
            main_unit, main_count = main_items[0]
            target["__main_unit__"] = str(main_unit)
            target["__main_count__"] = round(float(target.get("__main_count__", 0.0)) + float(main_count), 4)
            if "g" in rule_amounts:
                target["__garnish_unit__"] = "g"
                target["__garnish_amount__"] = round(float(target.get("__garnish_amount__", 0.0)) + float(rule_amounts["g"]), 4)
                garnish_label, separator = _weekly_weight_rule_garnish_label(
                    str(line.get("menu_name") or ""),
                    bucket_diet_type_for_aggregation(line.get("diet_type")) or "",
                )
                target["__garnish_label__"] = garnish_label
                target["__garnish_separator__"] = separator
            return
        for unit, amount in rule_amounts.items():
            target[unit] = round(target.get(unit, 0.0) + float(amount), 4)
        return
    unit = _normalize_unit_type(line.get("menu_unit_type") or line.get("actual_unit_type"))
    if not unit:
        return
    amount = None
    try:
        per_serving = line.get("menu_qty_per_serving")
        if per_serving is not None:
            per_value = float(per_serving)
            if math.isfinite(per_value) and per_value >= 0:
                amount = per_value * quantity
    except (TypeError, ValueError):
        amount = None
    if amount is None:
        try:
            actual_amount = float(line.get("actual_amount"))
            if math.isfinite(actual_amount) and actual_amount >= 0:
                amount = actual_amount
        except (TypeError, ValueError):
            amount = None
    if amount is not None:
        target[unit] = round(target.get(unit, 0.0) + float(amount), 4)


_WEEKLY_WEIGHT_MERGED_RANGES = [
    "A2:D2",
    "A3:E3",
    "A4:E5",
    "A7:A10",
    "B7:C10",
    "D7:D10",
    "E7:E10",
    "F7:F10",
    "G7:G10",
    "H7:H10",
    "I7:I10",
    "A11:A15",
    "B11:B12",
    "B13:B15",
    "A16:A18",
    "B16:B18",
    "A19:A23",
    "B19:B20",
    "B21:B23",
    "A24:A26",
    "B24:B26",
    "A27:A31",
    "B27:B28",
    "B29:B31",
    "A32:A34",
    "B32:B34",
    "A35:A39",
    "B35:B36",
    "B37:B39",
    "A40:A42",
    "B40:B42",
    "A43:A47",
    "B43:B44",
    "B45:B47",
    "A48:A50",
    "B48:B50",
    "A51:A55",
    "B51:B52",
    "B53:B55",
    "A56:A58",
    "B56:B58",
    "A59:A63",
    "B59:B60",
    "B61:B63",
    "A64:A66",
    "B64:B66",
    "A67:C67",
    "E67:H67",
]


def _build_weekly_weight_workbook_shell(week_start: dt_date) -> Workbook:
    from openpyxl.cell.cell import MergedCell
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side

    reference_layout = _weekly_weight_reference_layout_path()
    if reference_layout is not None:
        workbook = load_workbook(reference_layout)
        ws = workbook.worksheets[0]
        ws.title = _weekly_weight_sheet_title(week_start)
        setattr(workbook, "_weekly_weight_reference_layout", True)
        for row_idx in range(11, 67):
            for col_idx in range(3, 10):
                cell = ws.cell(row=row_idx, column=col_idx)
                if not isinstance(cell, MergedCell):
                    cell.value = None
        return workbook

    workbook = Workbook()
    ws = workbook.active
    ws.title = _weekly_weight_sheet_title(week_start)
    for merged_range in _WEEKLY_WEIGHT_MERGED_RANGES:
        ws.merge_cells(merged_range)

    widths = {"A": 8.5, "B": 3.625, "C": 7.125, "D": 54.5, "E": 15.625, "F": 29.0, "G": 15.625, "H": 25.25, "I": 27.25, "J": 9.0}
    for col, width in widths.items():
        ws.column_dimensions[col].width = width
    row_heights = {1: 20.65, 2: 35.85, 3: 35.85, 4: 35.85, 5: 35.85, 6: 35.85, 7: 18.75, 8: 15.6, 9: 18.75, 10: 8.65, 67: 34.5, 86: 18.0}
    for row_idx in range(11, 67):
        row_heights[row_idx] = 29.1
    for row_idx, height in row_heights.items():
        ws.row_dimensions[row_idx].height = height
    ws.page_setup.orientation = "portrait"
    ws.page_setup.paperSize = 9
    ws.page_setup.scale = 40
    ws.page_margins.left = 0.2362204724409449
    ws.page_margins.right = 0.2362204724409449
    ws.page_margins.top = 0.35433070866141736
    ws.page_margins.bottom = 0.1968503937007874
    ws.page_margins.header = 0.31496062992125984
    ws.page_margins.footer = 0.31496062992125984
    ws.print_options.horizontalCentered = True
    ws.print_options.verticalCentered = True
    ws.print_area = "A1:I66"

    thin = Side(style="thin", color="000000")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)
    header_fill = PatternFill("solid", fgColor="D9EAD3")
    center = Alignment(horizontal="center", vertical="center", wrap_text=True)
    left = Alignment(horizontal="left", vertical="center", wrap_text=True)
    for row_idx in range(7, 68):
        for col_idx in range(1, 10):
            cell = ws.cell(row=row_idx, column=col_idx)
            cell.border = border
            cell.alignment = left if col_idx in {4, 9} else center
    ws["A4"] = "各メニューの重量"
    ws["A4"].font = Font(size=14, bold=True)
    ws["A4"].alignment = center
    for col_idx, value in ((1, "日　付"), (2, "区　分"), (4, "献立"), (5, "常食"), (6, "重量(㎏）"), (7, "軟菜＋ミキサー"), (8, "重量(㎏）"), (9, "軟菜別メニュー")):
        cell = ws.cell(row=7, column=col_idx)
        cell.value = value
        cell.font = Font(bold=True)
        cell.fill = header_fill
        cell.alignment = center
    ws.cell(row=86, column=9).value = None
    ws.cell(row=86, column=9).border = Border()
    return workbook


def _xml_escape(value: str) -> str:
    return (
        str(value)
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
        .replace("'", "&apos;")
    )


def _patch_weekly_weight_package(path: Path, *, sheet_title: str) -> None:
    content_types = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"><Default Extension="bin" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.printerSettings"/><Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/><Default Extension="xml" ContentType="application/xml"/><Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/><Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/><Override PartName="/xl/theme/theme1.xml" ContentType="application/vnd.openxmlformats-officedocument.theme+xml"/><Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/><Override PartName="/xl/sharedStrings.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sharedStrings+xml"/><Override PartName="/xl/calcChain.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.calcChain+xml"/><Override PartName="/docProps/core.xml" ContentType="application/vnd.openxmlformats-package.core-properties+xml"/><Override PartName="/docProps/app.xml" ContentType="application/vnd.openxmlformats-officedocument.extended-properties+xml"/><Override PartName="/xl/persons/person.xml" ContentType="application/vnd.ms-excel.person+xml"/></Types>"""
    workbook_xml = f"""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><fileVersion appName="xl" lastEdited="5" lowestEdited="7" rupBuild="9303"/><workbookPr/><bookViews><workbookView xWindow="2025" yWindow="-150" windowWidth="9630" windowHeight="11925" tabRatio="702"/></bookViews><sheets><sheet name="{_xml_escape(sheet_title)}" sheetId="8" r:id="rId1"/></sheets><definedNames><definedName name="aaa">#REF!</definedName><definedName name="ColumnTitle1">#REF!</definedName><definedName name="LastDay_Week">MAX(#REF!)</definedName><definedName name="LastDayOfMonth_Week">DAY(EOMONTH(DATE(#REF!,WkMonthNum,1),0))</definedName><definedName name="MoMonth">#REF!</definedName><definedName name="MoMonthNum">MONTH(DATEVALUE(MoMonth&amp;&quot;/1&quot;))</definedName><definedName name="MoWeek2">#REF!</definedName><definedName name="MoWeek3">#REF!</definedName><definedName name="MoWeek4">#REF!</definedName><definedName name="MoWeek5">#REF!</definedName><definedName name="MoYear">#REF!</definedName><definedName name="_xlnm.Print_Area" localSheetId="0">'{_xml_escape(sheet_title)}'!$A$1:$I$66</definedName><definedName name="WkMonth">#REF!</definedName><definedName name="WkMonthNum">MONTH(DATEVALUE(#REF!&amp;&quot;/1&quot;))</definedName><definedName name="WkMonthView">#REF!</definedName><definedName name="WkWeek">LEFT(RIGHT(#REF!,3),1)</definedName></definedNames><calcPr calcId="145621"/></workbook>"""
    workbook_rels = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId3" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/><Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/theme" Target="theme/theme1.xml"/><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/><Relationship Id="rId11" Type="http://schemas.microsoft.com/office/2017/10/relationships/person" Target="persons/person.xml"/><Relationship Id="rId5" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/calcChain" Target="calcChain.xml"/><Relationship Id="rId4" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/sharedStrings" Target="sharedStrings.xml"/></Relationships>"""
    sheet_rels = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/printerSettings" Target="../printerSettings/printerSettings1.bin"/></Relationships>"""
    app_xml = f"""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Properties xmlns="http://schemas.openxmlformats.org/officeDocument/2006/extended-properties" xmlns:vt="http://schemas.openxmlformats.org/officeDocument/2006/docPropsVTypes"><Application>Microsoft Excel</Application><DocSecurity>0</DocSecurity><ScaleCrop>false</ScaleCrop><HeadingPairs><vt:vector size="4" baseType="variant"><vt:variant><vt:lpstr>ワークシート</vt:lpstr></vt:variant><vt:variant><vt:i4>1</vt:i4></vt:variant><vt:variant><vt:lpstr>名前付き一覧</vt:lpstr></vt:variant><vt:variant><vt:i4>1</vt:i4></vt:variant></vt:vector></HeadingPairs><TitlesOfParts><vt:vector size="2" baseType="lpstr"><vt:lpstr>{_xml_escape(sheet_title)}</vt:lpstr><vt:lpstr>'{_xml_escape(sheet_title)}'!Print_Area</vt:lpstr></vt:vector></TitlesOfParts><LinksUpToDate>false</LinksUpToDate><SharedDoc>false</SharedDoc><HyperlinksChanged>false</HyperlinksChanged><AppVersion>14.0300</AppVersion></Properties>"""
    calc_chain = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<calcChain xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><c r="A19" i="8"/><c r="A27" i="8"/><c r="A35" i="8"/><c r="A43" i="8"/><c r="A51" i="8"/><c r="A59" i="8"/></calcChain>"""
    shared_strings = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" count="0" uniqueCount="0"/>"""
    person = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<personList xmlns="http://schemas.microsoft.com/office/spreadsheetml/2017/richdata"><person displayName="PCUSER" id="{00000000-0000-0000-0000-000000000000}" userId="PCUSER"/></personList>"""
    printer_settings = bytes(4664)

    replacements = {
        "[Content_Types].xml": content_types.encode("utf-8"),
        "xl/workbook.xml": workbook_xml.encode("utf-8"),
        "xl/_rels/workbook.xml.rels": workbook_rels.encode("utf-8"),
        "xl/worksheets/_rels/sheet1.xml.rels": sheet_rels.encode("utf-8"),
        "docProps/app.xml": app_xml.encode("utf-8"),
        "xl/calcChain.xml": calc_chain.encode("utf-8"),
        "xl/sharedStrings.xml": shared_strings.encode("utf-8"),
        "xl/persons/person.xml": person.encode("utf-8"),
        "xl/printerSettings/printerSettings1.bin": printer_settings,
    }
    temp_path = path.with_suffix(".patched.xlsx")
    with zipfile.ZipFile(path, "r") as source, zipfile.ZipFile(temp_path, "w", compression=zipfile.ZIP_DEFLATED) as target:
        written: set[str] = set()
        ordered_names = [
            "[Content_Types].xml",
            "_rels/.rels",
            "docProps/app.xml",
            "docProps/core.xml",
            "xl/_rels/workbook.xml.rels",
            "xl/calcChain.xml",
            "xl/persons/person.xml",
            "xl/printerSettings/printerSettings1.bin",
            "xl/sharedStrings.xml",
            "xl/styles.xml",
            "xl/theme/theme1.xml",
            "xl/workbook.xml",
            "xl/worksheets/_rels/sheet1.xml.rels",
            "xl/worksheets/sheet1.xml",
        ]
        for name in ordered_names:
            data = replacements.get(name)
            if data is None:
                data = source.read(name)
            target.writestr(name, data)
            written.add(name)
        for name in source.namelist():
            if name not in written:
                target.writestr(name, source.read(name))
    temp_path.replace(path)


def _weekly_weight_collect_rows(
    target_date: dt_date | None, *, status: str | None = None,
    start: dt_date | None = None, end: dt_date | None = None,
) -> dict[tuple[dt_date, str, str], dict]:
    week_start, week_end = weekly_weight_period(target_date, start=start, end=end)
    rows: dict[tuple[dt_date, str, str], dict] = {}
    for offset in range((week_end - week_start).days + 1):
        current_date = week_start + timedelta(days=offset)
        for order_summary in order_service.list_orders_by_line_date(current_date, status=status):
            order_id = str(order_summary.get("id") or "").strip()
            if not order_id:
                continue
            ctx = _prepare_output_context_for_bundle(
                order_id,
                require_invoice=False,
                include_bags=False,
                include_ocr_menu_meta=False,
                include_expanded_copy=True,
            )
            for line in ctx.get("order_lines") or []:
                if _ensure_date(line.get("date")) != current_date:
                    continue
                quantity = _safe_qty(line, True)
                try:
                    quantity_value = float(quantity)
                except (TypeError, ValueError):
                    continue
                if not math.isfinite(quantity_value) or quantity_value <= 0:
                    continue
                daypart = _normalize_output_daypart(line.get("daypart"))
                slot = _weekly_weight_slot_for_line(line)
                row = rows.setdefault(
                    (current_date, daypart, slot),
                    {
                        "regular_menu": "",
                        "regular_quantity": 0.0,
                        "regular_amounts": {},
                        "soft_mixer_menu": "",
                        "soft_mixer_quantity": 0.0,
                        "soft_mixer_amounts": {},
                    },
                )
                diet = _normalize_diet_key(line.get("diet_type")) or ""
                menu_name = str(line.get("menu_name") or "").strip()
                if diet in _WEEKLY_WEIGHT_SOFT_MIXER_DIETS:
                    row["soft_mixer_menu"] = row["soft_mixer_menu"] or menu_name
                    row["soft_mixer_quantity"] = round(row["soft_mixer_quantity"] + quantity_value, 4)
                    _weekly_weight_add_amount(row["soft_mixer_amounts"], line, quantity_value)
                elif diet in _WEEKLY_WEIGHT_REGULAR_DIETS or not diet:
                    row["regular_menu"] = row["regular_menu"] or menu_name
                    row["regular_quantity"] = round(row["regular_quantity"] + quantity_value, 4)
                    _weekly_weight_add_amount(row["regular_amounts"], line, quantity_value)
    return rows


def build_weekly_weight_summary_workbook(
    target_date: dt_date | None = None, *, status: str | None = None,
    start: dt_date | None = None, end: dt_date | None = None,
) -> Path:
    week_start, week_end = weekly_weight_period(target_date, start=start, end=end)
    explicit_period = start is not None
    rows_by_key = (_weekly_weight_collect_rows(target_date, status=status, start=start, end=end)
                   if explicit_period else _weekly_weight_collect_rows(target_date, status=status))
    day_count = (week_end - week_start).days + 1
    render_keys = [
        (week_start + timedelta(days=offset), daypart, slot)
        for offset in range(day_count)
        for daypart, slots in _WEEKLY_WEIGHT_DAYPART_SLOTS
        for slot in slots
    ]
    if len(render_keys) != len(set(render_keys)) or set(rows_by_key) - set(render_keys):
        raise ValueError("weekly_weight_rows_unconsumed")
    remaining_keys = set(rows_by_key)
    workbook = _build_weekly_weight_workbook_shell(week_start)
    ws = workbook.worksheets[0]
    sheet_title = _weekly_weight_sheet_title(week_start, week_end)
    ws.title = sheet_title
    uses_reference_layout = bool(getattr(workbook, "_weekly_weight_reference_layout", False))
    if explicit_period:
        from openpyxl.cell.cell import MergedCell
        for row in ws.iter_rows(min_row=11, max_row=66, min_col=1, max_col=9):
            for cell in row:
                if not isinstance(cell, MergedCell):
                    cell.value = None
    row_idx = 11
    weekdays = ["(月)", "(火)", "（水）", "(木)", "(金)", "(土)", "（日）"]
    for offset in range(day_count):
        current_date = week_start + timedelta(days=offset)
        day_start = row_idx
        for daypart, slots in _WEEKLY_WEIGHT_DAYPART_SLOTS:
            part_start = row_idx
            for slot in slots:
                key = (current_date, daypart, slot)
                payload = rows_by_key.get(key, {})
                if key in rows_by_key:
                    remaining_keys.remove(key)
                ws.cell(row=row_idx, column=3).value = slot
                ws.cell(row=row_idx, column=4).value = payload.get("regular_menu") or payload.get("soft_mixer_menu") or None
                ws.cell(row=row_idx, column=5).value = payload.get("regular_quantity") if payload else None
                ws.cell(row=row_idx, column=6).value = _weekly_weight_format_amount(payload.get("regular_amounts") or {})
                ws.cell(row=row_idx, column=7).value = payload.get("soft_mixer_quantity") if payload else None
                ws.cell(row=row_idx, column=8).value = _weekly_weight_format_amount(payload.get("soft_mixer_amounts") or {})
                soft_menu = payload.get("soft_mixer_menu") or ""
                regular_menu = payload.get("regular_menu") or ""
                ws.cell(row=row_idx, column=9).value = soft_menu if soft_menu and soft_menu != regular_menu else None
                row_idx += 1
            if explicit_period or not uses_reference_layout:
                ws.cell(row=part_start, column=2).value = daypart
        if explicit_period or offset == 0 or not uses_reference_layout:
            ws.cell(row=day_start, column=1).value = datetime(current_date.year, current_date.month, current_date.day)
        if explicit_period or not uses_reference_layout:
            ws.cell(row=day_start + 5, column=1).value = weekdays[current_date.weekday()]
    if remaining_keys:
        raise ValueError("weekly_weight_rows_unconsumed")
    output_path = local_directory(OUTPUT_DIR) / f"{sheet_title} Weight.xlsx"
    workbook.save(output_path)
    try:
        _patch_weekly_weight_package(output_path, sheet_title=sheet_title)
    except Exception:
        if rows_by_key:
            raise
        logger.warning("weekly weight package patch failed for empty workbook; returning saved workbook")
    return output_path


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


def _invoice_quantity_signature(column: dict, area_aliases: dict[str, str]) -> tuple[str | None, str | None] | None:
    if not isinstance(column, dict) or column.get("source") != "quantity":
        return None
    return _authored_quantity_signature(column, area_aliases)


def _fax_quantity_signature(column: dict, area_aliases: dict[str, str]) -> tuple[str | None, str | None] | None:
    if not isinstance(column, dict) or str(column.get("role") or "").strip().lower() != "quantity":
        return None
    if column.get("delivery_enabled") is False:
        return None
    return _authored_quantity_signature(column, area_aliases)


def _resolve_captured_invoice_template(facility_config: dict, *, order_id=None, accepted_candidate=None) -> dict:
    from src.services.config_validator import _validate_invoice_columns

    template = facility_config.get("invoice_template")
    if order_id is not None:
        from src.services.invoice_column_correction_service import trial_invoice_template
        correction = trial_invoice_template(order_id, accepted_candidate)
        if correction is not None:
            template = correction
    if not isinstance(template, dict) or not isinstance(template.get("columns"), list) or not template["columns"]:
        raise ValueError("accepted_invoice_template_required")
    if not isinstance(template.get("template_uri"), str) or not template["template_uri"].strip():
        raise ValueError("accepted_invoice_template_required")
    errors = []
    _validate_invoice_columns(template["columns"], "invoice_template.columns", errors)
    if errors:
        raise ValueError("accepted_invoice_columns_invalid: " + "; ".join(errors))
    for column in template["columns"]:
        if column["source"] == "quantity":
            _authored_quantity_signature(column, _build_area_alias_map(facility_config))
    for key in ("template_uri", "sheet_name"):
        if key in template and template[key] is not None and (not isinstance(template[key], str) or not template[key].strip()):
            raise ValueError("accepted_invoice_" + key + "_invalid")
    if "include_menu_name" in template and type(template["include_menu_name"]) is not bool:
        raise ValueError("accepted_invoice_include_menu_name_invalid")
    return deepcopy(template)


def _daily_bundle_status_counts(manifest_items: list[dict]) -> dict[str, int]:
    return {
        "empty_orders": sum(1 for item in manifest_items if item.get("status") == "empty"),
        "error_orders": sum(1 for item in manifest_items if item.get("status") == "error"),
    }


class DailyBundleSettingsMismatch(ValueError):
    pass


def _daily_bundle_settings(ctx: dict) -> dict:
    return {key: ctx[key] for key in (
        "facility_config", "invoice_template", "label_profile", "quantity_rules",
    )}


def build_daily_output_bundle(
    target_date: dt_date,
    *,
    bundle_type: str = "both",
    status: str | None = None,
) -> tuple[Path, dict]:
    normalized_type = str(bundle_type or "").strip().lower()
    if normalized_type not in {"labels", "labels_csv", "delivery", "both"}:
        raise ValueError("bundle_type must be labels, labels_csv, delivery, or both")

    orders = order_service.list_orders_by_line_date(target_date, status=status)
    stamp = datetime.utcnow().strftime("%Y%m%d_%H%M%S")
    request_dir = local_directory(OUTPUT_DIR) / uuid4().hex

    manifest_items: list[dict] = []
    grouped_outputs: dict[str, dict[str, Any]] = {}

    for order_summary in orders:
        order_id = str(order_summary.get("id") or "").strip()
        if not order_id:
            continue
        facility_code = str(order_summary.get("facility") or "").strip()
        facility_name = ""
        try:
            ctx = _prepare_output_context_for_bundle(
                order_id,
                require_invoice=normalized_type in {"delivery", "both"},
                include_bags=normalized_type in {"labels", "labels_csv", "both"},
                include_ocr_menu_meta=normalized_type != "delivery",
                include_expanded_copy=normalized_type != "delivery",
            )
            facility_config = ctx.get("facility_config") or {}
            facility_name = str(facility_config.get("facility_name") or facility_name or "").strip()
            facility_code = str(ctx.get("order_for_outputs", {}).get("facility") or facility_code or "").strip()
            group_key = facility_code or facility_name or order_id
            sheet_seed = facility_name or facility_code or order_id
            group = grouped_outputs.get(group_key)
            if group is not None:
                from src.services.workflow_attempt_guard_service import snapshots_equal
                if not snapshots_equal(group["accepted_settings"], _daily_bundle_settings(ctx)):
                    raise DailyBundleSettingsMismatch(
                        f"daily_bundle_accepted_settings_mismatch: {group['order_ids']} / {order_id}"
                    )
            if not group:
                group = {
                    "accepted_settings": _daily_bundle_settings(ctx),
                    "facility_code": facility_code or None,
                    "facility_name": facility_name or None,
                    "sheet_seed": sheet_seed,
                    "order_ids": [],
                    "label_profile": ctx["label_profile"],
                    "invoice_template": ctx["invoice_template"],
                    "quantity_rules": ctx["quantity_rules"],
                    "facility_config": facility_config,
                    "ocr_menu_meta": ctx.get("ocr_menu_meta"),
                    "contexts": [],
                    "bags": [],
                    "delivery_rows": [],
                }
                grouped_outputs[group_key] = group

            group["order_ids"].append(order_id)
            group["contexts"].append(ctx)
            if normalized_type in {"labels", "labels_csv", "both"}:
                filtered_bags = [
                    bag for bag in ctx["bags"] if _ensure_date(bag.get("date")) == target_date
                ]
                group["bags"].extend(filtered_bags)
                if normalized_type in {"labels", "labels_csv"}:
                    _append_zero_quantity_label_bags(group, ctx, target_date)
            if normalized_type in {"delivery", "both"}:
                delivery_rows = _build_delivery_rows_for_bundle(
                    ctx["order_for_outputs"],
                    ctx["invoice_template"],
                    ctx["quantity_rules"],
                    facility_config,
                    ctx.get("ocr_menu_meta"),
                    allow_ocr_menu_meta=normalized_type != "delivery",
                )
                filtered_delivery_rows = [
                    row for row in delivery_rows if _ensure_date(row.get("date")) == target_date
                ]
                group["delivery_rows"].extend(filtered_delivery_rows)
        except (DailyBundleSettingsMismatch, TypeError):
            raise
        except Exception as exc:  # noqa: BLE001
            manifest_items.append(
                {
                    "order_id": order_id,
                    "facility_code": facility_code or None,
                    "facility_name": facility_name or None,
                    "status": "error",
                    "error": str(exc),
                    "files": [],
                }
            )

    request_dir.mkdir(parents=True, exist_ok=False)
    if normalized_type in {"labels", "labels_csv"}:
        zip_path = request_dir / f"daily_outputs_{target_date.isoformat()}_{normalized_type}_{stamp}.zip"
        success_count = 0
        with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            for group in sorted(grouped_outputs.values(), key=_daily_label_group_sort_key):
                item_payload: dict[str, object] = {
                    "order_ids": list(group["order_ids"]),
                    "facility_code": group["facility_code"],
                    "facility_name": group["facility_name"],
                    "status": "ok",
                    "files": [],
                }
                try:
                    if not group.get("bags"):
                        item_payload["status"] = "empty"
                        item_payload["error"] = "label rows not found for target date"
                        manifest_items.append(item_payload)
                        continue
                    if normalized_type == "labels_csv":
                        file_bytes, filename = _create_daily_label_csv_bytes(
                            target_date=target_date,
                            group=group,
                        )
                    else:
                        file_bytes, filename = _create_daily_label_workbook_bytes(
                            target_date=target_date,
                            group=group,
                        )
                    archive.writestr(filename, file_bytes)
                    item_payload["files"].append(filename)
                    success_count += 1
                except Exception as exc:  # noqa: BLE001
                    item_payload["status"] = "error"
                    item_payload["error"] = str(exc)
                manifest_items.append(item_payload)
        if success_count == 0:
            raise ValueError("対象日の出力対象がありません")
        manifest = {
            "date": target_date.isoformat(),
            "bundle_type": normalized_type,
            "status_filter": status,
            "created_at": datetime.utcnow().isoformat(),
            "total_orders": len(manifest_items),
            "success_orders": success_count,
            **_daily_bundle_status_counts(manifest_items),
            "items": manifest_items,
            "file_format": "zip",
        }
        return zip_path, manifest

    bundle_path = request_dir / f"daily_outputs_{target_date.isoformat()}_{normalized_type}_{stamp}.zip"
    success_count = 0
    with zipfile.ZipFile(bundle_path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for index, group in enumerate(grouped_outputs.values(), start=1):
            item_payload = {
                "order_ids": list(group["order_ids"]),
                "facility_code": group["facility_code"],
                "facility_name": group["facility_name"],
                "status": "ok", "files": [],
            }
            try:
                rows = _merge_delivery_bundle_rows(group["delivery_rows"], group["invoice_template"])
                members = []
                if rows:
                    template = group["invoice_template"]
                    filename = _safe_output_filename(
                        f"{index}_{target_date.isoformat()}_{group['sheet_seed']}_delivery.xlsx",
                        f"{index}_delivery.xlsx",
                    )
                    path = request_dir / filename
                    _write_delivery_note(
                        path, rows, template["columns"], template["template_uri"],
                        bool(template.get("include_menu_name", False)), template.get("sheet_name"),
                        group["facility_config"].get("facility_name"),
                    )
                    members.append((filename, path.read_bytes()))
                if normalized_type == "both" and group["bags"]:
                    label_bytes, label_name = _create_daily_label_workbook_bytes(
                        target_date=target_date, group=group,
                    )
                    members.append((f"{index}_{label_name}", label_bytes))
                if not members:
                    item_payload["status"] = "empty"
                    item_payload["error"] = "no bundle rows found for target date"
                else:
                    # Render the entire group before publishing any of its files.
                    for filename, content in members:
                        archive.writestr(filename, content)
                        item_payload["files"].append(filename)
                    success_count += 1
            except Exception as exc:  # noqa: BLE001
                item_payload["status"] = "error"
                item_payload["error"] = str(exc)
            manifest_items.append(item_payload)
    if success_count == 0:
        raise ValueError("対象日の出力対象がありません")
    manifest = {
        "date": target_date.isoformat(),
        "bundle_type": normalized_type,
        "status_filter": status,
        "created_at": datetime.utcnow().isoformat(),
        "total_orders": len(manifest_items),
        "success_orders": success_count,
        **_daily_bundle_status_counts(manifest_items),
        "items": manifest_items,
        "file_format": "zip",
    }

    return bundle_path, manifest


def _prepare_output_context(
    order_id: str,
    *,
    include_bags: bool = True,
    include_ocr_menu_meta: bool = True,
    include_expanded_copy: bool = True,
    timings: dict[str, float] | None = None,
    original_adoption: dict | None = None,
    require_invoice: bool = True,
) -> dict:
    order_started = time.perf_counter()
    order = original_adoption["order"] if original_adoption is not None else order_service.get_order_for_output_read(order_id)
    if timings is not None:
        timings["prepare_get_order_ms"] = round((time.perf_counter() - order_started) * 1000, 1)
    if not order:
        raise ValueError("order not found")

    facility_id = order.get("facility")
    facility_started = time.perf_counter()
    accepted_candidate = original_adoption["candidate"] if original_adoption is not None else _accepted_output_candidate(order)
    imported = accepted_candidate.get("initial_saved_import") is not None
    if imported:
        include_ocr_menu_meta = False
    facility_config = accepted_candidate["configured_input"]["facility"]
    if timings is not None:
        timings["prepare_facility_config_ms"] = round((time.perf_counter() - facility_started) * 1000, 1)
    if not facility_config:
        raise ValueError("accepted output facility configuration missing")

    packaging_policy = facility_config.get("packaging_policy", {})
    label_profile = facility_config.get("label_profile", {})
    invoice_template = _resolve_captured_invoice_template(facility_config, order_id=order_id,
        accepted_candidate=accepted_candidate) if require_invoice else None
    facility_config = _label_config_with_receipt(facility_config, accepted_candidate.get("label_comparison"))
    policy_started = time.perf_counter()
    quantity_rules = accepted_candidate["configured_input"]["policy"].get("quantity_rules", {})
    if timings is not None:
        timings["prepare_ingest_policy_ms"] = round((time.perf_counter() - policy_started) * 1000, 1)

    order_lines_started = time.perf_counter()
    order_lines = build_order_lines_for_outputs(
        order,
        include_expanded_copy=include_expanded_copy,
        timings=timings,
        accepted_candidate=accepted_candidate,
    )
    if timings is not None:
        timings["prepare_order_lines_ms"] = round((time.perf_counter() - order_lines_started) * 1000, 1)
    order_for_outputs = {**order, "lines": order_lines}
    week_value = (
        str(order.get("stored_week_value") or "").strip()
        or str(order.get("week_value") or "").strip()
        or str(order.get("persisted_week_value") or "").strip()
        or str(order.get("week") or "").strip()
        or str(order.get("week_code") or "").strip()
    )
    ocr_started = time.perf_counter()
    has_structural_slots = _delivery_lines_have_structural_slots(order_lines, quantity_rules)
    if include_ocr_menu_meta and not has_structural_slots:
        entries = accepted_candidate.get("output_ocr_menu_entries")
        if not isinstance(entries, list):
            raise ValueError("accepted OCR menu receipt missing")
        defaults = accepted_candidate.get("output_ocr_menu_defaults")
        if not isinstance(defaults, dict):
            raise ValueError("accepted OCR menu defaults receipt missing")
        by_menu = {}
        for entry in entries:
            by_menu.setdefault((_ensure_date(entry.get("date")), _normalize_menu_key(entry.get("menu_name"))), entry)
        ocr_menu_meta = {"entries": entries, "by_menu": by_menu, "entry_defaults": defaults, "issues": [issue for entry in entries for issue in entry.get("ocr_issues", [])], "review_required_count": sum(bool(entry.get("needs_review")) for entry in entries)}
    else:
        ocr_menu_meta = {"entries": [], "by_menu": {}, "entry_defaults": {}}
    if timings is not None:
        timings["prepare_ocr_menu_meta_ms"] = round((time.perf_counter() - ocr_started) * 1000, 1)
        timings["prepare_ocr_menu_meta_skipped"] = 1.0 if has_structural_slots else 0.0

    bags = []
    if include_bags:
        bags_started = time.perf_counter()
        bags = _initial_saved_bag_rows(accepted_candidate, native_dates=True) if imported else _build_final_label_bags(
            order_for_outputs,
            packaging_policy=packaging_policy,
            quantity_rules=quantity_rules,
            week_value=week_value,
            facility_id=facility_id,
            facility_config=facility_config,
        )
        if imported:
            # Bind display metadata on a copy, never rewrite accepted saved rows.
            bags = _apply_daily_label_facility_rules_to_bags(bags, facility_config, facility_id)
        if timings is not None:
            timings["prepare_bags_ms"] = round((time.perf_counter() - bags_started) * 1000, 1)
    return {
        "order": order,
        "accepted_candidate": accepted_candidate,
        "facility_config": facility_config,
        "label_profile": label_profile,
        "invoice_template": invoice_template,
        "quantity_rules": quantity_rules,
        "order_lines": order_lines,
        "order_for_outputs": order_for_outputs,
        "ocr_menu_meta": ocr_menu_meta,
        "bags": bags,
    }


def _prepare_output_context_for_bundle(
    order_id: str,
    *,
    include_bags: bool,
    include_ocr_menu_meta: bool,
    include_expanded_copy: bool,
    require_invoice: bool,
) -> dict:
    return _prepare_output_context(
        order_id,
        include_bags=include_bags,
        include_ocr_menu_meta=include_ocr_menu_meta,
        include_expanded_copy=include_expanded_copy,
        timings=None,
        require_invoice=require_invoice,
    )


def build_output_preview(order_id: str, output_type: str) -> Dict[str, Any]:
    ctx = _prepare_output_context(order_id, include_bags=output_type in {"labels", "aggregate"}, require_invoice=output_type == "delivery")
    label_profile = ctx["label_profile"]
    invoice_template = ctx["invoice_template"]
    quantity_rules = ctx["quantity_rules"]
    facility_name = ctx["facility_config"].get("facility_name")
    bags = ctx["bags"]

    label_path, delivery_path, agg_path = _owned_output_paths(order_id)

    if output_type == "labels":
        labels, label_fields, _ = _build_label_rows(bags, label_profile, facility_name)
        _write_label_csv(label_path, labels, label_fields)
        return {"labels": str(label_path)}
    if output_type == "delivery":
        delivery_rows = _build_delivery_rows(
            ctx["order_for_outputs"],
            invoice_template,
            quantity_rules,
            ctx["facility_config"],
            ctx.get("ocr_menu_meta"),
        )
        include_menu_name = bool(invoice_template.get("include_menu_name", False))
        _write_delivery_note(
            delivery_path,
            delivery_rows,
            invoice_template.get("columns", []),
            invoice_template.get("template_uri"),
            include_menu_name,
            invoice_template.get("sheet_name"),
            facility_name,
        )
        return {"delivery_note": str(delivery_path)}
    if output_type == "aggregate":
        total_rows, total_fields, _ = _build_total_rows(
            ctx["order_lines"], label_profile, facility_name, quantity_rules
        )
        _write_aggregate_csv(agg_path, total_rows, total_fields)
        return {"aggregate": str(agg_path)}
    raise ValueError(f"invalid output type: {output_type}")


def _captured_delivery_facility_name(facility_config: dict) -> str:
    key = "delivery_note_facility_name" if "delivery_note_facility_name" in facility_config else "facility_name"
    value = facility_config.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ValueError("accepted_" + key + "_invalid")
    return value.strip()


def build_delivery_preview(
    order_id: str,
    *,
    include_diagnostics: bool = True,
    target_date: dt_date | None = None,
) -> dict:
    total_started = time.perf_counter()
    timings: dict[str, float] = {}
    context_started = time.perf_counter()
    ctx = _prepare_output_context(
        order_id,
        include_bags=False,
        include_expanded_copy=False,
        timings=timings,
        require_invoice=True,
    )
    timings["prepare_context_ms"] = round((time.perf_counter() - context_started) * 1000, 1)
    facility_name = _captured_delivery_facility_name(ctx["facility_config"])
    if target_date is not None:
        filtered_lines = [
            line
            for line in ctx["order_for_outputs"].get("lines", [])
            if _ensure_date(line.get("date")) == target_date
        ]
        ctx["order_for_outputs"] = {**ctx["order_for_outputs"], "lines": filtered_lines}
        timings["target_date_filtered_lines"] = float(len(filtered_lines))
        order = ctx["order"]
        week_value = (
            str(order.get("stored_week_value") or "").strip()
            or str(order.get("week_value") or "").strip()
            or str(order.get("persisted_week_value") or "").strip()
            or str(order.get("week") or "").strip()
            or str(order.get("week_code") or "").strip()
        )
        menu_entries = [
            entry
            for entry in ctx["accepted_candidate"]["output_menu_entries"]
            if _delivery_menu_entry_date(entry) == target_date
        ]
        if menu_entries:
            menu_meta = dict(ctx.get("ocr_menu_meta") or {})
            existing_entries = menu_meta.get("entries") if isinstance(menu_meta.get("entries"), list) else []
            menu_meta["entries"] = [*existing_entries, *menu_entries]
            ctx["ocr_menu_meta"] = menu_meta
        timings["target_date_menu_entries"] = float(len(menu_entries))
    invoice_template = ctx["invoice_template"]
    quantity_rules = ctx["quantity_rules"]
    include_menu_name = bool(invoice_template.get("include_menu_name", False))
    area_names = {
        _normalize_area_id(area.get("area_id", area.get("id"))): area["name"]
        for area in ctx["facility_config"].get("areas") or []
        if isinstance(area, dict) and isinstance(area.get("name"), str) and area["name"].strip()
    }
    columns = [
        {**column, "area_name": area_names.get(_normalize_area_id(column.get("area_id")))}
        if column.get("source") == "quantity" else dict(column)
        for column in invoice_template.get("columns", [])
    ]
    display_headers = []
    for col in columns:
        name = col.get("name")
        if not name:
            continue
        display_headers.append(col.get("header") or name)
    rows_started = time.perf_counter()
    rows = _build_delivery_rows(
        ctx["order_for_outputs"],
        invoice_template,
        quantity_rules,
        ctx["facility_config"],
        ctx.get("ocr_menu_meta"),
        allow_ocr_menu_meta=False,
        timings=timings,
    )
    timings["build_rows_ms"] = round((time.perf_counter() - rows_started) * 1000, 1)
    render_started = time.perf_counter()
    raw_rows = [dict(row) for row in rows]
    preview_rows = []
    for row in rows:
        rendered = []
        for col in columns:
            if not col.get("name"):
                continue
            if not include_menu_name and col.get("source") == "menu_name":
                rendered.append("")
                continue
            rendered.append(_format_delivery_preview_value(_resolve_delivery_cell(row, col)))
        preview_rows.append(rendered)
    timings["render_rows_ms"] = round((time.perf_counter() - render_started) * 1000, 1)
    ocr_entries = ctx.get("ocr_menu_meta", {}).get("entries", []) if isinstance(ctx.get("ocr_menu_meta"), dict) else []
    table_raw_len = None
    if include_diagnostics:
        diagnostics_started = time.perf_counter()
        parsed, _ = order_service.get_ocr_output(order_id)
        table_raw = parsed.get("table_raw") if isinstance(parsed, dict) else None
        table_raw_len = len(table_raw) if isinstance(table_raw, str) else None
        timings["diagnostics_ms"] = round((time.perf_counter() - diagnostics_started) * 1000, 1)
    timings["total_ms"] = round((time.perf_counter() - total_started) * 1000, 1)
    return {
        "headers": display_headers,
        "rows": preview_rows,
        "columns": columns,
        "raw_rows": raw_rows,
        "facility_name": facility_name,
        "timings": timings,
        "ocr_entry_count": len(ocr_entries),
        "ocr_table_raw_len": table_raw_len,
    }


def build_outputs(order_id: str, *, write_session=None, original_adoption: dict | None = None) -> Dict[str, Any]:
    if write_session is None:
        with session_scope() as session:
            original = original_adoption if original_adoption is not None else _capture_output_adoption(order_id, session)
            return build_outputs(order_id, write_session=session, original_adoption=original)
    if original_adoption is None or original_adoption["order"]["id"] != order_id:
        raise ValueError("output original ownership input missing")
    ctx = _prepare_output_context(order_id, original_adoption=original_adoption, require_invoice=True)
    order = ctx["order"]
    label_profile = ctx["label_profile"]
    invoice_template = ctx["invoice_template"]
    quantity_rules = ctx["quantity_rules"]
    order_lines = ctx["order_lines"]
    order_for_outputs = ctx["order_for_outputs"]
    bags = ctx["bags"]
    labels, label_fields, _ = _build_label_rows(
        bags, label_profile, ctx["facility_config"].get("facility_name")
    )

    label_path, delivery_path, agg_path = _owned_output_paths(order_id)

    delivery_rows = _build_delivery_rows(
        order_for_outputs,
        invoice_template,
        quantity_rules,
        ctx["facility_config"],
        ctx.get("ocr_menu_meta"),
    )
    _write_label_csv(label_path, labels, label_fields)
    include_menu_name = bool(invoice_template.get("include_menu_name", False))
    _write_delivery_note(
        delivery_path,
        delivery_rows,
        invoice_template.get("columns", []),
        invoice_template.get("template_uri"),
        include_menu_name,
        invoice_template.get("sheet_name"),
        ctx["facility_config"].get("facility_name"),
    )

    total_rows, total_fields, _ = _build_total_rows(
        order_lines, label_profile, ctx["facility_config"].get("facility_name"), quantity_rules
    )
    _write_aggregate_csv(agg_path, total_rows, total_fields)

    with nullcontext(write_session) as session:
        _require_output_adoption(session, original_adoption)
        session.query(Bag).filter(Bag.order_id == order_id).delete()
        session.query(LabelRow).filter(LabelRow.order_id == order_id).delete()
        session.query(DeliveryNote).filter(DeliveryNote.order_id == order_id).delete()

        for bag in bags:
            bag_id = f"BAG{uuid4().hex[:8]}"
            session.add(
                Bag(
                    id=bag_id,
                    order_id=order_id,
                    date=bag.get("date"),
                    daypart=bag.get("daypart"),
                    menu_name=bag.get("menu_name"),
                    diet_type=bag.get("diet_type"),
                    area_id=bag.get("area_id"),
                    bag_type=bag.get("bag_type"),
                    quantity=bag.get("quantity"),
                )
            )
        labels_payload = _serialize_for_json(labels)
        delivery_rows_payload = _serialize_for_json(delivery_rows)
        for label in labels_payload:
            session.add(
                LabelRow(
                    id=f"LAB{uuid4().hex[:8]}",
                    order_id=order_id,
                    bag_id=None,
                    payload_json=label,
                )
            )
        session.add(
            DeliveryNote(
                id=f"INV{uuid4().hex[:8]}",
                order_id=order_id,
                facility_code=order.get("facility") or "",
                date=None,
                file_uri=str(delivery_path),
                payload_json={"rows": delivery_rows_payload},
            )
        )
        for row in bags:
            session.add(
                ManufacturingAggregateRow(
                    id=f"MAG{uuid4().hex[:8]}",
                    week_code=order.get("week") or "",
                    facility_code=order.get("facility") or "",
                    menu_name=row.get("menu_name"),
                    diet_type=row.get("diet_type"),
                    area_id=row.get("area_id"),
                    bag_type=row.get("bag_type"),
                    quantity=row.get("quantity") or 0,
                )
            )
        session.flush()

    return {
        "order_id": order_id,
        "labels": str(label_path),
        "delivery_note": str(delivery_path),
        "aggregate": str(agg_path),
    }


def rebuild_bags(order_id: str, *, write_session=None, original_adoption: dict | None = None) -> Dict[str, Any]:
    if write_session is None or original_adoption is None:
        raise ValueError("output original ownership input missing")
    order = original_adoption["order"]
    if order.get("id") != order_id:
        raise ValueError("output original ownership input mismatch")
    if not order:
        raise ValueError("order not found")

    facility_id = order.get("facility")
    accepted_candidate = original_adoption["candidate"]
    facility_config = accepted_candidate["configured_input"]["facility"]
    if not facility_config:
        raise ValueError("accepted output facility configuration missing")
    order_lines = build_order_lines_for_outputs(order, accepted_candidate=accepted_candidate)
    with daily_output_override_service.use_write_session(write_session):
        order_lines = daily_output_override_service.apply_overrides_to_lines(order_lines, facility_id)
    bags = build_bag_rows_for_materialization(order, order_lines=order_lines,
                             configured_input=accepted_candidate["configured_input"],
                             label_comparison=accepted_candidate.get("label_comparison"))
    payload = []

    with nullcontext(write_session) as session:
        _require_output_adoption(session, original_adoption)
        session.query(Bag).filter(Bag.order_id == order_id).delete()
        for bag in bags:
            bag_id = f"BAG{uuid4().hex[:8]}"
            session.add(
                Bag(
                    id=bag_id,
                    order_id=order_id,
                    date=bag.get("date"),
                    daypart=bag.get("daypart"),
                    menu_name=bag.get("menu_name"),
                    diet_type=bag.get("diet_type"),
                    area_id=bag.get("area_id"),
                    bag_type=bag.get("bag_type"),
                    quantity=bag.get("quantity"),
                )
            )
            payload.append({"id": bag_id, **_serialize_bag_payload_rows([bag])[0]})
        session.flush()
    return {"order_id": order_id, "generated": bool(payload), "bags": payload}
