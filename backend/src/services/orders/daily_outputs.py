"""Daily bag outputs and transactional portion overrides."""

from src.staging_data import order_runtime_setting as _runtime_setting
from typing import Any, Optional
from contextlib import contextmanager
import json
import os
import hashlib
import math
import re
import socket
from functools import wraps
import urllib.error
import urllib.request
from concurrent.futures import TimeoutError
from loguru import logger
from datetime import date
from sqlalchemy import select
from src.db import session_scope
from src.models.order import Order, OrderLine
from src.models.document import OrderDocument
from src.models.order_version import OrderVersion
from src.models.order_ocr_cache import OrderOcrCache
from src.models.order_ocr_evidence_run import OrderOcrEvidenceRun  # noqa: F401
from src.models.order_sheet_draft import OrderSheetDraft  # noqa: F401
from src.models.order_workflow_state import OrderWorkflowState  # noqa: F401
from src.models.order_confirmed_snapshot import OrderConfirmedSnapshot  # noqa: F401
from src.models.output import Bag, DailyOutputPortionOverride
from src.services import daily_output_override_service
from src.services.menu_vocabulary import bucket_diet_type_for_aggregation
from src.services.workflow_attempt_guard_service import (
    _json_snapshot,
    snapshots_equal,
)
from . import runtime
from .primitives import (
    _daypart_sort_components,
    _normalize_bag_summary_date,
    _normalize_daypart_key,
    _normalize_entry_date,
    _normalize_sheet_area,
    _normalize_sheet_diet,
    _normalize_sheet_text,
)
from .repository import get_order_for_output_read, list_orders_by_line_date


def _bag_summary_group_key(
    *,
    date_value: object,
    daypart: object,
    menu_name: object,
    diet_type: object = None,
    area_id: object = None,
    bag_type: object = None,
) -> tuple[str, ...]:
    date_key = _normalize_bag_summary_date(date_value)
    daypart_key = _normalize_daypart_key(daypart)
    menu_key = _normalize_sheet_text(menu_name)
    bag_type_key = _normalize_sheet_text(bag_type).lower()
    if bag_type_key == "condiment":
        return ("condiment", date_key, daypart_key, menu_key)
    diet_key = _normalize_sheet_diet(diet_type) or _normalize_sheet_text(diet_type).lower()
    area_key = _normalize_sheet_area(area_id) or "X"
    return ("meal", date_key, daypart_key, menu_key, diet_key, area_key)


def _bag_summary_expected_totals(order_payload: dict[str, Any], *, accepted_candidate: dict | None = None) -> dict[tuple[str, ...], float]:
    from src.services.output_builder import build_order_lines_for_outputs

    totals: dict[tuple[str, ...], float] = {}
    order_lines = build_order_lines_for_outputs(order_payload, accepted_candidate=accepted_candidate)
    for line in order_lines:
        quantity_raw = (
            line.get("quantity_corrected")
            if line.get("quantity_corrected") is not None
            else line.get("quantity_original")
        )
        try:
            quantity = float(quantity_raw)
        except (TypeError, ValueError):
            continue
        if quantity <= 0:
            continue
        key = _bag_summary_group_key(
            date_value=line.get("date"),
            daypart=line.get("daypart"),
            menu_name=line.get("menu_name"),
            diet_type=line.get("diet_type"),
            area_id=line.get("area_id"),
            bag_type=line.get("bag_type"),
        )
        totals[key] = round(totals.get(key, 0.0) + quantity, 4)
    return totals


def _bag_summary_materialized_totals(rows: list[dict[str, Any]]) -> dict[tuple[str, ...], float]:
    totals: dict[tuple[str, ...], float] = {}
    for row in rows:
        try:
            quantity = float(row.get("quantity"))
        except (TypeError, ValueError):
            continue
        if quantity <= 0:
            continue
        key = _bag_summary_group_key(
            date_value=row.get("date"),
            daypart=row.get("daypart"),
            menu_name=row.get("menu_name"),
            diet_type=row.get("diet_type"),
            area_id=row.get("area_id"),
            bag_type=row.get("bag_type"),
        )
        totals[key] = round(totals.get(key, 0.0) + quantity, 4)
    return totals


def _bag_summary_requires_rebuild(
    order_payload: dict[str, Any],
    rows: list[dict[str, Any]],
    *, accepted_candidate: dict | None = None,
) -> tuple[bool, str | None]:
    if not rows:
        return True, "missing_bags"
    expected_totals = _bag_summary_expected_totals(order_payload, accepted_candidate=accepted_candidate)
    materialized_totals = _bag_summary_materialized_totals(rows)
    if expected_totals != materialized_totals:
        return True, "bag_totals_mismatch"
    return False, None


def _normalize_output_unit(value: object) -> str:
    raw = str(value or "").strip()
    token = _normalize_sheet_text(value).lower()
    if not token:
        return ""
    if token in {"g", "gram", "grams"}:
        return "g"
    if token in {"ml"}:
        return "ml"
    if "個" in raw or "ヶ" in raw or "ケ" in raw or token in {"count", "piece", "pieces", "こ", "コ".lower()}:
        return "個"
    if "切" in raw or token in {"cut", "slice", "slices"}:
        return "切"
    if "本" in raw:
        return "本"
    if "枚" in raw:
        return "枚"
    return raw


def _format_amount_number(value: float) -> str:
    if float(value).is_integer():
        return str(int(value))
    return f"{value:.2f}".rstrip("0").rstrip(".")


_DAILY_BAG_UNIT_RULES = [
    {
        "names": ("さつま芋の天ぷら",),
        "unit": "個",
        "regular_per_serving": 2.0,
        "soft_per_serving": None,
    },
    {
        "names": ("煮込みハンバーグ",),
        "unit": "個",
        "regular_per_serving": 1.0,
        "soft_per_serving": 1.0,
        "hidden_unit": "g",
        "hidden_per_serving": 40.0,
    },
    {
        "names": ("アジのちゃんちゃん焼き",),
        "unit": "切",
        "regular_per_serving": 2.5,
        "soft_per_serving": 2.0,
        "hidden_unit": "g",
        "hidden_per_serving": 40.0,
    },
    {
        "names": ("鶏唐揚げ",),
        "unit": "個",
        "regular_per_serving": 3.0,
        "soft_per_serving": 2.0,
        "hidden_unit": "g",
        "hidden_per_serving": 30.0,
    },
    {
        "names": ("サバの塩焼き",),
        "unit": "切",
        "regular_per_serving": 2.5,
        "soft_per_serving": 2.0,
        "hidden_unit": "g",
        "hidden_per_serving": 30.0,
    },
    {
        "names": ("チキンカツ",),
        "unit": "個",
        "regular_per_serving": 1.0,
        "soft_per_serving": 1.0,
        "hidden_unit": "g",
        "hidden_per_serving": 30.0,
    },
]


def _daily_bag_rule_amounts(line: dict[str, Any], quantity: float) -> dict[str, float] | None:
    if line.get("_separate_sauce_source") or line.get("_derived_accessory_kind") == "separate_sauce":
        return None
    menu_name = str(line.get("menu_name") or "").strip()
    diet = bucket_diet_type_for_aggregation(line.get("diet_type")) or ""
    for rule in _DAILY_BAG_UNIT_RULES:
        if not any(name in menu_name for name in rule["names"]):
            continue
        per_serving_key = "soft_per_serving" if diet in {"soft", "mixer"} else "regular_per_serving"
        per_serving = rule.get(per_serving_key)
        if per_serving is None:
            return None
        amounts = {str(rule["unit"]): round(quantity * float(per_serving), 4)}
        hidden_per_serving = rule.get("hidden_per_serving")
        if hidden_per_serving is not None:
            hidden_unit = str(rule.get("hidden_unit") or "g")
            amounts[hidden_unit] = round(amounts.get(hidden_unit, 0.0) + quantity * float(hidden_per_serving), 4)
        return amounts
    return None


def _format_amount_label(totals: dict[str, float] | None) -> str | None:
    if not isinstance(totals, dict):
        return None
    entries: list[tuple[str, float]] = []
    for unit, raw_value in totals.items():
        try:
            value = float(raw_value)
        except (TypeError, ValueError):
            continue
        if not math.isfinite(value) or value < 0:
            continue
        entries.append((str(unit or ""), value))
    if not entries:
        return None
    entries.sort(key=lambda item: item[0])
    return " + ".join(f"{_format_amount_number(value)}{unit}" for unit, value in entries)


def _format_basis_label(per_serving: dict[str, float] | None) -> str | None:
    if not isinstance(per_serving, dict):
        return None
    entries: list[tuple[str, float]] = []
    for unit, raw_value in per_serving.items():
        try:
            value = float(raw_value)
        except (TypeError, ValueError):
            continue
        if not math.isfinite(value) or value < 0:
            continue
        entries.append((str(unit or ""), value))
    if not entries:
        return None
    entries.sort(key=lambda item: item[0])
    return " + ".join(
        f"{_format_amount_number(value)}{unit}/人" if unit else f"{_format_amount_number(value)}/人"
        for unit, value in entries
    )


def _merge_amount_totals(base: dict[str, float], incoming: dict[str, float] | None) -> dict[str, float]:
    if not isinstance(incoming, dict):
        return base
    for unit, raw_value in incoming.items():
        try:
            value = float(raw_value)
        except (TypeError, ValueError):
            continue
        if not math.isfinite(value) or value < 0:
            continue
        base[str(unit or "")] = round(base.get(str(unit or ""), 0.0) + value, 4)
    return base


def _build_condiment_amount_key(date_value: object, daypart: object) -> str:
    return f"condiment__{_normalize_bag_summary_date(date_value)}__{_normalize_daypart_key(daypart)}"


def _build_non_condiment_amount_key(
    date_value: object,
    daypart: object,
    menu_name: object,
    diet_type: object,
    area_id: object,
) -> str:
    return "__".join(
        [
            "normal",
            _normalize_bag_summary_date(date_value),
            _normalize_daypart_key(daypart),
            _normalize_sheet_text(menu_name),
            _normalize_sheet_diet(diet_type) or _normalize_sheet_text(diet_type).lower() or "unknown",
            _normalize_sheet_area(area_id) or "X",
        ]
    )


def _build_daily_bag_amount_stats(lines: list[dict[str, Any]]) -> dict[str, Any]:
    condiment_totals: dict[str, dict[str, float]] = {}
    non_condiment_stats: dict[str, dict[str, dict[str, float]]] = {}
    for line in lines:
        quantity_raw = (
            line.get("quantity_corrected")
            if line.get("quantity_corrected") is not None
            else line.get("quantity_original")
        )
        try:
            quantity = float(quantity_raw)
        except (TypeError, ValueError):
            continue
        if not math.isfinite(quantity) or quantity <= 0:
            continue
        rule_amounts = _daily_bag_rule_amounts(line, quantity)
        if rule_amounts:
            amount_by_unit = rule_amounts
        else:
            unit = _normalize_output_unit(line.get("menu_unit_type") or line.get("actual_unit_type"))
            if not unit:
                continue
            amount_raw = None
            per_serving = line.get("menu_qty_per_serving")
            try:
                if per_serving is not None:
                    per_serving_value = float(per_serving)
                    if math.isfinite(per_serving_value) and per_serving_value >= 0:
                        amount_raw = per_serving_value * quantity
            except (TypeError, ValueError):
                amount_raw = None
            if amount_raw is None:
                amount_raw = line.get("actual_amount")
            try:
                amount = float(amount_raw)
            except (TypeError, ValueError):
                continue
            if not math.isfinite(amount) or amount < 0:
                continue
            amount_by_unit = {unit: amount}
        if _normalize_sheet_text(line.get("bag_type")).lower() == "condiment":
            key = _build_condiment_amount_key(line.get("date"), line.get("daypart"))
            totals = condiment_totals.get(key, {})
            for unit, amount in amount_by_unit.items():
                totals[unit] = round(totals.get(unit, 0.0) + amount, 4)
            condiment_totals[key] = totals
            continue
        key = _build_non_condiment_amount_key(
            line.get("date"),
            line.get("daypart"),
            line.get("menu_name"),
            line.get("diet_type"),
            line.get("area_id"),
        )
        unit_stats = non_condiment_stats.get(key, {})
        for unit, amount in amount_by_unit.items():
            current = unit_stats.get(unit, {"amount": 0.0, "quantity": 0.0})
            current["amount"] = round(current.get("amount", 0.0) + amount, 4)
            current["quantity"] = round(current.get("quantity", 0.0) + quantity, 4)
            unit_stats[unit] = current
        non_condiment_stats[key] = unit_stats
    per_serving_by_group: dict[str, dict[str, float]] = {}
    for key, unit_stats in non_condiment_stats.items():
        per_serving: dict[str, float] = {}
        for unit, stat in unit_stats.items():
            try:
                amount = float(stat.get("amount", 0.0))
                quantity = float(stat.get("quantity", 0.0))
            except (TypeError, ValueError):
                continue
            if not math.isfinite(amount) or not math.isfinite(quantity) or quantity <= 0:
                continue
            per_serving[unit] = round(amount / quantity, 6)
        if per_serving:
            per_serving_by_group[key] = per_serving
    return {
        "condiment_totals": condiment_totals,
        "per_serving_by_group": per_serving_by_group,
    }


def _resolve_daily_bag_amount_totals(bag: dict[str, Any], stats: dict[str, Any]) -> dict[str, float] | None:
    bag_type = _normalize_sheet_text(bag.get("bag_type")).lower()
    if bag_type == "condiment":
        return stats.get("condiment_totals", {}).get(
            _build_condiment_amount_key(bag.get("date"), bag.get("daypart"))
        )
    try:
        quantity = float(bag.get("quantity"))
    except (TypeError, ValueError):
        return None
    if not math.isfinite(quantity) or quantity < 0:
        return None
    per_serving = stats.get("per_serving_by_group", {}).get(
        _build_non_condiment_amount_key(
            bag.get("date"),
            bag.get("daypart"),
            bag.get("menu_name"),
            bag.get("diet_type"),
            bag.get("area_id"),
        )
    )
    if not isinstance(per_serving, dict):
        return None
    totals: dict[str, float] = {}
    for unit, raw_value in per_serving.items():
        try:
            value = float(raw_value)
        except (TypeError, ValueError):
            continue
        if not math.isfinite(value) or value < 0:
            continue
        totals[unit] = round(value * quantity, 4)
    return totals or None


def _resolve_daily_bag_basis_label(bag: dict[str, Any], stats: dict[str, Any]) -> str | None:
    bag_type = _normalize_sheet_text(bag.get("bag_type")).lower()
    if bag_type == "condiment":
        return None
    per_serving = stats.get("per_serving_by_group", {}).get(
        _build_non_condiment_amount_key(
            bag.get("date"),
            bag.get("daypart"),
            bag.get("menu_name"),
            bag.get("diet_type"),
            bag.get("area_id"),
        )
    )
    return _format_basis_label(per_serving)


def _resolve_daily_bag_menu_category(bag: dict[str, Any]) -> str | None:
    bag_type = _normalize_sheet_text(bag.get("bag_type")).lower()
    if bag_type == "condiment":
        return "付属品"
    return str(bag.get("menu_category") or "").strip() or None


def _resolve_facility_label_for_code(facility_config: dict[str, Any]) -> str:
    facility_code = str(facility_config.get("facility_id") or "").strip()
    if not facility_code:
        return "未確定"
    facility_name = str(facility_config.get("facility_name") or "").strip()
    return f"{facility_name} ({facility_code})" if facility_name else facility_code


def _safe_per_serving_value(line: dict[str, Any]) -> float | None:
    raw = line.get("menu_qty_per_serving")
    if raw is None:
        quantity_raw = (
            line.get("quantity_corrected")
            if line.get("quantity_corrected") is not None
            else line.get("quantity_original")
        )
        amount_raw = line.get("actual_amount")
        try:
            quantity_value = float(quantity_raw)
            amount_value = float(amount_raw)
        except (TypeError, ValueError):
            return None
        if not math.isfinite(quantity_value) or quantity_value <= 0:
            return None
        if not math.isfinite(amount_value) or amount_value < 0:
            return None
        return round(amount_value / quantity_value, 6)
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(value) or value < 0:
        return None
    return round(value, 6)


def _safe_line_quantity_value(line: dict[str, Any]) -> float:
    raw = line.get("quantity_corrected")
    if raw is None:
        raw = line.get("quantity_original")
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return 0.0
    if not math.isfinite(value) or value < 0:
        return 0.0
    return value


def _build_daily_output_variant_basis_label(unit_type: str, qty_per_serving: float | None) -> str | None:
    if qty_per_serving is None:
        return None
    unit = _normalize_output_unit(unit_type)
    return _format_basis_label({unit: qty_per_serving} if unit else {"": qty_per_serving})


def _list_daily_output_override_editor_rows(
    target_date: date,
    *,
    daypart: str,
    menu_name: str,
    menu_category: str | None = None,
    original_adoptions: list[dict] | None = None,
) -> dict[str, Any]:
    normalized_daypart = daily_output_override_service.normalize_override_daypart(daypart)
    normalized_menu_name = daily_output_override_service.normalize_override_menu_name(menu_name)
    normalized_category = daily_output_override_service.normalize_override_category(menu_category)
    if not normalized_daypart or not normalized_menu_name:
        raise ValueError("daypart and menu_name are required")

    row_map: dict[tuple[str, str], dict[str, Any]] = {}
    overrides = daily_output_override_service.list_overrides(
        output_date=target_date,
        menu_name=menu_name,
        daypart=normalized_daypart,
        menu_category=normalized_category or None,
    )
    override_map = {
        (
            str(item.get("facility_id") or "").strip(),
            str(item.get("diet_type") or "").strip() or "unknown",
        ): item
        for item in overrides
    }
    if original_adoptions is None:
        raise ValueError("daily output editor originals missing")
    originals_by_id = {item["order"]["id"]: item for item in original_adoptions}
    orders = [item["order"] for item in original_adoptions]
    from src.services.output_builder import build_order_lines_for_outputs

    for order_summary in orders:
        order_id = str(order_summary.get("id") or "").strip()
        if not order_id:
            continue
        order_payload = originals_by_id[order_id]["order"]
        if not isinstance(order_payload, dict):
            continue
        facility_code = str(order_payload.get("facility") or "").strip()
        accepted_candidate = originals_by_id[order_id]["candidate"]
        facility_label = _resolve_facility_label_for_code(
            accepted_candidate["configured_input"]["facility"],
        )
        lines = build_order_lines_for_outputs(order_payload, accepted_candidate=accepted_candidate,
                                             include_daily_overrides=False)
        for line in lines:
            line_date = _normalize_entry_date(line.get("date"))
            if line_date != target_date:
                continue
            line_daypart = daily_output_override_service.normalize_override_daypart(line.get("daypart"))
            line_menu_name = daily_output_override_service.normalize_override_menu_name(line.get("menu_name"))
            line_category = daily_output_override_service.normalize_override_category(line.get("menu_category"))
            if line_daypart != normalized_daypart or line_menu_name != normalized_menu_name:
                continue
            if normalized_category and line_category != normalized_category:
                continue
            source_diet = daily_output_override_service.normalize_override_diet_type(line.get("diet_type")) or "unknown"
            row_key = (facility_code, source_diet)
            row = row_map.get(row_key)
            if row is None:
                row = {
                    "facility_id": facility_code,
                    "facility_label": facility_label,
                    "diet_type": source_diet,
                    "order_count": 0,
                    "total_quantity": 0.0,
                    "current_basis_label": None,
                    "current_qty_per_serving": None,
                    "current_unit_type": None,
                    "requires_intervention": False,
                    "current_variants": [],
                    "_variants": {},
                    "_order_ids": set(),
                    "override": None,
                }
                row_map[row_key] = row
            row["total_quantity"] += _safe_line_quantity_value(line)
            row["_order_ids"].add(order_id)
            per_serving_value = _safe_per_serving_value(line)
            unit_type = _normalize_output_unit(line.get("menu_unit_type") or line.get("actual_unit_type"))
            variant_key = (
                str(line.get("menu_name") or "").strip(),
                line_daypart,
                line_category,
                unit_type,
                per_serving_value,
            )
            variant = row["_variants"].get(variant_key)
            if variant is None:
                variant = {
                    "menu_name": str(line.get("menu_name") or "").strip(),
                    "daypart": line_daypart,
                    "menu_category": line_category,
                    "unit_type": unit_type,
                    "qty_per_serving": per_serving_value,
                    "basis_label": _build_daily_output_variant_basis_label(unit_type, per_serving_value),
                    "order_ids": set(),
                }
                row["_variants"][variant_key] = variant
            variant["order_ids"].add(order_id)

    rows: list[dict[str, Any]] = []
    for (facility_code, source_diet), row in row_map.items():
        variants = []
        for variant in row.pop("_variants").values():
            order_ids = sorted(list(variant.pop("order_ids")))
            variants.append({**variant, "order_ids": order_ids})
        variants.sort(
            key=lambda item: (
                item.get("menu_name") or "",
                item.get("unit_type") or "",
                item.get("qty_per_serving") or 0,
            )
        )
        row["current_variants"] = variants
        row["requires_intervention"] = len(variants) > 1
        row["order_count"] = len(row.pop("_order_ids"))
        row["total_quantity"] = round(float(row.get("total_quantity") or 0.0), 4)
        if len(variants) == 1:
            variant = variants[0]
            row["current_basis_label"] = variant.get("basis_label")
            row["current_qty_per_serving"] = variant.get("qty_per_serving")
            row["current_unit_type"] = variant.get("unit_type")
        existing_override = override_map.get((facility_code, source_diet))
        if existing_override:
            row["override"] = existing_override
        rows.append(row)

    rows.sort(key=lambda item: (item.get("facility_label") or "", item.get("diet_type") or ""))
    return {
        "date": target_date.isoformat(),
        "daypart": normalized_daypart,
        "menu_name": menu_name,
        "menu_category": normalized_category or "",
        "rows": rows,
    }


def _override_conflict():
    raise ValueError(json.dumps({"code": "daily_output_original_conflict", "detail": "表示後に対象注文または正本・単位設定が変更されました。開き直してください。"}, ensure_ascii=False))


@contextmanager
def _daily_override_transaction():
    with session_scope() as session:
        dialect = session.get_bind().dialect.name
        if dialect == "sqlite":
            session.connection().exec_driver_sql("BEGIN IMMEDIATE")
        elif dialect == "postgresql":
            from src.models.order_output_artifact import OrderBaggingResult, OrderOutputBundle
            # Membership inserts/deletes must be excluded, not merely existing rows.
            models = (Order, OrderLine, OrderWorkflowState, OrderSheetDraft,
                      OrderOcrEvidenceRun, OrderOcrCache, OrderConfirmedSnapshot,
                      OrderVersion, OrderDocument, OrderBaggingResult, OrderOutputBundle,
                      Bag, DailyOutputPortionOverride)
            preparer = session.get_bind().dialect.identifier_preparer
            names = sorted({preparer.format_table(model.__table__) for model in models})
            session.connection().exec_driver_sql("LOCK TABLE " + ", ".join(names) + " IN SHARE ROW EXCLUSIVE MODE")
        else:
            raise ValueError("daily output ownership locking unsupported")
        with daily_output_override_service.use_write_session(session):
            yield session


@contextmanager
def _daily_override_read_transaction():
    with session_scope() as session:
        dialect = session.get_bind().dialect.name
        if dialect == "sqlite":
            session.connection().exec_driver_sql("BEGIN")
        elif dialect == "postgresql":
            session.connection().exec_driver_sql("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        else:
            raise ValueError("daily output read snapshot unsupported")
        with daily_output_override_service.use_write_session(session):
            yield session


def _daily_override_snapshot(session, target_date, *, daypart, menu_name, menu_category=None):
    from src.services.output_builder import _capture_accepted_output_read
    identities = session.execute(
        select(Order.id).join(OrderLine, Order.id == OrderLine.order_id)
        .where(OrderLine.date == target_date).distinct().order_by(Order.id)
    ).scalars().all()
    originals = [_capture_accepted_output_read(identity, session) for identity in identities]
    editor = _list_daily_output_override_editor_rows(
        target_date, daypart=daypart, menu_name=menu_name, menu_category=menu_category,
        original_adoptions=originals)
    overrides = daily_output_override_service.list_overrides(
        output_date=target_date, menu_name=menu_name, daypart=daypart, menu_category=menu_category)
    content = {"date": target_date.isoformat(), "daypart": editor["daypart"],
               "menu_name": editor["menu_name"], "menu_category": editor["menu_category"],
               "orders": _json_snapshot(originals), "overrides": overrides}
    digest = hashlib.sha256(json.dumps(content, sort_keys=True, ensure_ascii=False,
                                    separators=(",", ":")).encode("utf-8")).hexdigest()
    editor["original_receipt"] = {"date": content["date"], "daypart": content["daypart"],
                                  "menu_name": content["menu_name"], "menu_category": content["menu_category"],
                                  "order_ids": [item["order"]["id"] for item in originals], "digest": digest}
    return editor, originals


def list_daily_output_override_editor_rows(target_date, *, daypart, menu_name, menu_category=None):
    with _daily_override_read_transaction() as session:
        editor, _ = _daily_override_snapshot(session, target_date, daypart=daypart,
                                             menu_name=menu_name, menu_category=menu_category)
        return editor


def _owned_daily_override_write(function):
    @wraps(function)
    def owned(*args, original_receipt=None, **kwargs):
        if not isinstance(original_receipt, dict):
            _override_conflict()
        if (set(original_receipt) != {"date", "daypart", "menu_name", "menu_category", "order_ids", "digest"}
            or not isinstance(original_receipt.get("digest"), str)
            or not original_receipt.get("daypart") or not original_receipt.get("menu_name")):
            _override_conflict()
        target_date = _normalize_entry_date(original_receipt.get("date"))
        if target_date is None:
            _override_conflict()
        with _daily_override_transaction() as session:
            try:
                editor, originals = _daily_override_snapshot(
                    session, target_date, daypart=original_receipt.get("daypart"),
                    menu_name=original_receipt.get("menu_name"), menu_category=original_receipt.get("menu_category"))
            except ValueError:
                _override_conflict()
            if not snapshots_equal(editor["original_receipt"], original_receipt):
                _override_conflict()
            if "output_date" in kwargs and (kwargs["output_date"] != target_date
                or kwargs.get("menu_name") != editor["menu_name"]
                or daily_output_override_service.normalize_override_daypart(kwargs.get("daypart")) != editor["daypart"]
                or daily_output_override_service.normalize_override_category(kwargs.get("menu_category")) != editor["menu_category"]):
                _override_conflict()
            if function.__name__ == "delete_daily_output_portion_override":
                identity = args[0] if args else kwargs.get("override_id")
                if not any(row.get("override", {}).get("id") == identity
                           for row in editor["rows"] if isinstance(row.get("override"), dict)):
                    _override_conflict()
            from src.services.output_builder import _capture_output_adoption, _capture_accepted_output_read
            write_originals = []
            for read_original in originals:
                order_id = read_original["order"]["id"]
                try:
                    write_original = _capture_output_adoption(order_id, session)
                    if (not snapshots_equal(write_original["candidate"], read_original["candidate"])
                            or not snapshots_equal(write_original["write_input"].get("configured_input"),
                                                   read_original["candidate"]["configured_input"])
                            or not snapshots_equal(_capture_accepted_output_read(order_id, session), read_original)):
                        _override_conflict()
                except ValueError:
                    _override_conflict()
                write_originals.append(write_original)
            token = runtime._daily_override_boundary.set((session, write_originals, editor))
            try:
                return function(*args, **kwargs)
            except ValueError as exc:
                try:
                    detail = json.loads(str(exc))
                except (TypeError, ValueError):
                    _override_conflict()
                if not isinstance(detail, dict):
                    _override_conflict()
                raise
            finally:
                runtime._daily_override_boundary.reset(token)
    return owned


def _rebuild_bags_for_override_scope(target_date: date, facility_id: str, *, write_session=None, original_adoptions: list[dict] | None = None) -> list[str]:
    return _rebuild_bags_for_override_scopes(target_date, [facility_id], write_session=write_session, original_adoptions=original_adoptions)


def _rebuild_bags_for_override_scopes(target_date: date, facility_ids: list[str], *, write_session=None, original_adoptions: list[dict] | None = None) -> list[str]:
    affected_order_ids: list[str] = []
    from src.services.output_builder import rebuild_bags

    boundary = runtime._daily_override_boundary.get()
    if boundary is not None and write_session is None:
        write_session = boundary[0]
        wanted = {str(item["id"]) for facility_id in facility_ids
                  for item in list_orders_by_line_date(target_date, facility_id=facility_id, status=None)}
        original_adoptions = [item for item in boundary[1] if item["order"]["id"] in wanted]

    if write_session is None or not isinstance(original_adoptions, list) or not original_adoptions:
        raise ValueError("output original ownership input missing")
    originals = {}
    for original in original_adoptions:
        order_id = original["order"]["id"]
        if order_id in originals:
            raise ValueError("output original ownership input ambiguous")
        originals[order_id] = original

    seen_order_ids: set[str] = set()
    for facility_id in facility_ids:
        facility_code = str(facility_id or "").strip()
        if not facility_code:
            continue
        summaries = list_orders_by_line_date(target_date, facility_id=facility_code, status=None)
        for summary in summaries:
            order_id = str(summary.get("id") or "").strip()
            if not order_id or order_id in seen_order_ids:
                continue
            if order_id not in originals:
                raise ValueError("output original ownership input missing")
            seen_order_ids.add(order_id)
            affected_order_ids.append(order_id)
    if set(originals) != seen_order_ids:
        raise ValueError("output original ownership scope mismatch")
    for order_id in sorted(affected_order_ids):
        rebuild_bags(order_id, write_session=write_session, original_adoption=originals[order_id])
    return affected_order_ids


def _require_daily_output_override_binding() -> None:
    if runtime._daily_override_boundary.get() is None:
        _override_conflict()


@_owned_daily_override_write
def upsert_daily_output_portion_override(
    *,
    output_date: date,
    facility_id: str,
    menu_name: str,
    diet_type: str | None,
    daypart: str | None,
    menu_category: str | None,
    unit_type: str,
    qty_per_serving: float,
    note: str | None = None,
    updated_by: str | None = None,
    acknowledge_ambiguous: bool = False,
) -> dict[str, Any]:
    _require_daily_output_override_binding()
    editor = runtime._daily_override_boundary.get()[2]
    normalized_diet = daily_output_override_service.normalize_override_diet_type(diet_type) or "unknown"
    target_row = next(
        (
            row
            for row in editor.get("rows") or []
            if str(row.get("facility_id") or "").strip() == facility_id
            and str(row.get("diet_type") or "").strip() == normalized_diet
        ),
        None,
    )
    if target_row is None:
        raise ValueError(
            json.dumps(
                {
                    "code": "daily_output_override_target_not_found",
                    "facility_id": facility_id,
                    "diet_type": normalized_diet,
                },
                ensure_ascii=False,
            )
        )
    if target_row and target_row.get("requires_intervention") and not acknowledge_ambiguous:
        raise ValueError(
            json.dumps(
                {
                    "code": "daily_output_override_ambiguous",
                    "facility_id": facility_id,
                    "diet_type": normalized_diet,
                    "candidates": target_row.get("current_variants") or [],
                },
                ensure_ascii=False,
            )
        )
    override = daily_output_override_service.upsert_override(
        output_date=output_date,
        facility_id=facility_id,
        menu_name=menu_name,
        diet_type=normalized_diet,
        daypart=daypart,
        menu_category=menu_category,
        unit_type=unit_type,
        qty_per_serving=qty_per_serving,
        note=note,
        updated_by=updated_by,
    )
    affected_order_ids = _rebuild_bags_for_override_scope(output_date, facility_id)
    return {
        "override": override,
        "affected_order_ids": affected_order_ids,
    }


@_owned_daily_override_write
def upsert_daily_output_portion_override_bulk(
    *,
    output_date: date,
    menu_name: str,
    daypart: str | None,
    menu_category: str | None,
    unit_type: str,
    qty_per_serving: float,
    note: str | None = None,
    updated_by: str | None = None,
) -> dict[str, Any]:
    _require_daily_output_override_binding()
    editor = runtime._daily_override_boundary.get()[2]
    rows = list(editor.get("rows") or [])
    if not rows:
        raise ValueError(
            json.dumps(
                {
                    "code": "daily_output_override_target_not_found",
                    "menu_name": menu_name,
                    "daypart": str(daypart or ""),
                },
                ensure_ascii=False,
            )
        )
    blocking_rows = [
        {
            "facility_id": str(row.get("facility_id") or "").strip(),
            "facility_label": str(row.get("facility_label") or "").strip(),
            "diet_type": str(row.get("diet_type") or "").strip() or "unknown",
            "candidates": row.get("current_variants") or [],
        }
        for row in rows
        if row.get("requires_intervention")
    ]
    if blocking_rows:
        raise ValueError(
            json.dumps(
                {
                    "code": "daily_output_override_bulk_requires_intervention",
                    "rows": blocking_rows,
                },
                ensure_ascii=False,
            )
        )
    operations = [
        {
            "output_date": output_date,
            "facility_id": str(row.get("facility_id") or "").strip(),
            "menu_name": menu_name,
            "diet_type": row.get("diet_type"),
            "daypart": daypart,
            "menu_category": menu_category,
            "unit_type": unit_type,
            "qty_per_serving": qty_per_serving,
            "note": note,
            "updated_by": updated_by,
        }
        for row in rows
        if str(row.get("facility_id") or "").strip()
    ]
    overrides = daily_output_override_service.upsert_overrides(operations=operations)
    facility_ids = sorted({str(item.get("facility_id") or "").strip() for item in overrides if str(item.get("facility_id") or "").strip()})
    affected_order_ids = _rebuild_bags_for_override_scopes(output_date, facility_ids)
    return {
        "overrides": overrides,
        "affected_order_ids": affected_order_ids,
        "updated_count": len(overrides),
    }


@_owned_daily_override_write
def delete_daily_output_portion_override(override_id: str) -> dict[str, Any] | None:
    _require_daily_output_override_binding()
    deleted = daily_output_override_service.delete_override(override_id)
    if not deleted:
        return None
    output_date = _normalize_entry_date(deleted.get("output_date"))
    facility_id = str(deleted.get("facility_id") or "").strip()
    affected_order_ids: list[str] = []
    if output_date and facility_id:
        affected_order_ids = _rebuild_bags_for_override_scope(output_date, facility_id)
    return {
        "override": deleted,
        "affected_order_ids": affected_order_ids,
    }


def _daily_bag_source_ref_meta(bag: dict[str, Any]) -> dict[str, Any]:
    refs = bag.get("source_refs")
    if not isinstance(refs, list):
        refs = bag.get("_source_refs")
    if not isinstance(refs, list) or not refs:
        return {}

    confidences: list[float] = []
    tiers: list[str] = []
    value_sources: set[str] = set()
    edited_values: set[bool] = set()
    cell_image_ref: str | None = None
    normalized_refs: list[dict[str, Any]] = []
    for ref in refs:
        if not isinstance(ref, dict):
            continue
        normalized_ref = {
            "source_row_index": ref.get("source_row_index"),
            "source_col_index": ref.get("source_col_index"),
            "source_field": ref.get("source_field"),
            "quantity": ref.get("quantity"),
            "value_source": ref.get("value_source"),
            "was_user_edited": ref.get("was_user_edited"),
            "ocr_confidence": ref.get("ocr_confidence"),
            "ocr_confidence_tier": ref.get("ocr_confidence_tier"),
            "cell_image_ref": ref.get("cell_image_ref"),
        }
        normalized_refs.append(normalized_ref)
        confidence = _daily_audit_float(ref.get("ocr_confidence"))
        if confidence is not None:
            confidences.append(confidence)
        tier = str(ref.get("ocr_confidence_tier") or "").strip()
        if tier:
            tiers.append(tier)
        value_source = str(ref.get("value_source") or "").strip()
        if value_source:
            value_sources.add(value_source)
        was_user_edited = ref.get("was_user_edited")
        if isinstance(was_user_edited, bool):
            edited_values.add(was_user_edited)
        if not cell_image_ref:
            candidate_image_ref = str(ref.get("cell_image_ref") or "").strip()
            cell_image_ref = candidate_image_ref or None

    tier_rank = {"low": 0, "weak": 0, "medium": 1, "mid": 1, "high": 2, "strict": 2}
    worst_tier = None
    if tiers:
        worst_tier = min(tiers, key=lambda item: tier_rank.get(str(item).strip().lower(), 99))
    value_source: str | None
    if len(value_sources) == 1:
        value_source = next(iter(value_sources))
    elif len(value_sources) > 1:
        value_source = "mixed"
    else:
        value_source = None
    was_user_edited: bool | None
    if edited_values == {True}:
        was_user_edited = True
    elif edited_values == {False}:
        was_user_edited = False
    elif edited_values:
        was_user_edited = True
    else:
        was_user_edited = None
    return {
        "value_source": value_source,
        "was_user_edited": was_user_edited,
        "ocr_confidence": min(confidences) if confidences else None,
        "ocr_confidence_tier": worst_tier,
        "cell_image_ref": cell_image_ref,
        "source_refs": normalized_refs,
    }


def get_daily_bag_summary(
    target_date: date,
    facility_id: Optional[str] = None,
    status: Optional[str] = None,
    *,
    include_expanded_copy: bool = True,
) -> dict[str, Any]:
    from sqlalchemy.orm import object_session
    from src.models.order import Order
    from src.services.total_service import iter_output_orders, output_orders_query

    query = output_orders_query(target_date, target_date, facility_id=facility_id, status=status)
    orders = iter_output_orders(query.order_by(Order.received_at.desc(), Order.id.desc()))
    order_count = 0
    groups: dict[tuple[str, str], dict[str, Any]] = {}
    from src.services.output_builder import build_bag_payload_for_outputs, build_order_lines_for_outputs

    for order in orders:
        order_count += 1
        order_id = order.id
        read_session = object_session(order)
        order_payload = get_order_for_output_read(order_id, read_session=read_session, include_navigation=False)
        if not isinstance(order_payload, dict):
            continue
        from src.services.output_builder import _accepted_output_candidate
        accepted_candidate = _accepted_output_candidate(order_payload, write_session=read_session)
        order_lines = build_order_lines_for_outputs(
            order_payload,
            include_expanded_copy=include_expanded_copy,
            accepted_candidate=accepted_candidate,
        )
        amount_stats = _build_daily_bag_amount_stats(order_lines)
        bag_rows = build_bag_payload_for_outputs(order_payload, order_lines=order_lines, accepted_candidate=accepted_candidate)
        if not bag_rows:
            continue
        facility_label = _resolve_facility_label_for_code(
            accepted_candidate["configured_input"]["facility"],
        )

        for bag in bag_rows:
            if _normalize_bag_summary_date(bag.get("date")) != target_date.isoformat():
                continue
            group_daypart = str(bag.get("daypart") or _normalize_daypart_key(bag.get("daypart")) or "-").strip() or "-"
            menu_category = str(_resolve_daily_bag_menu_category(bag) or "-").strip() or "-"
            menu_name = str(bag.get("menu_name") or "-").strip() or "-"
            menu_key = (group_daypart, menu_category, menu_name)
            menu_group = groups.get(menu_key)
            if menu_group is None:
                menu_group = {
                    "daypart": group_daypart,
                    "daypart_key": _normalize_daypart_key(group_daypart),
                    "menu_category": menu_category,
                    "menu_name": menu_name,
                    "diet_groups": {},
                }
                groups[menu_key] = menu_group

            diet_key = bucket_diet_type_for_aggregation(bag.get("diet_type")) or "unknown"
            diet_group = menu_group["diet_groups"].get(diet_key)
            if diet_group is None:
                diet_group = {
                    "diet_type": diet_key,
                    "total_quantity": 0.0,
                    "total_amounts": {},
                    "calculation_basis_labels": set(),
                    "bag_type_groups": {},
                }
                menu_group["diet_groups"][diet_key] = diet_group

            try:
                quantity = float(bag.get("quantity"))
            except (TypeError, ValueError):
                quantity = 0.0
            if math.isfinite(quantity):
                diet_group["total_quantity"] = round(diet_group["total_quantity"] + quantity, 4)

            amount_totals = _resolve_daily_bag_amount_totals(bag, amount_stats)
            _merge_amount_totals(diet_group["total_amounts"], amount_totals)
            basis_label = _resolve_daily_bag_basis_label(bag, amount_stats)
            if basis_label:
                diet_group["calculation_basis_labels"].add(basis_label)

            bag_type_key = _normalize_sheet_text(bag.get("bag_type")).lower() or "standard"
            bag_type_group = diet_group["bag_type_groups"].get(bag_type_key)
            if bag_type_group is None:
                bag_type_group = {
                    "bag_type": bag_type_key,
                    "bag_count": 0,
                    "total_quantity": 0.0,
                    "total_amounts": {},
                    "breakdowns": {},
                }
                diet_group["bag_type_groups"][bag_type_key] = bag_type_group
            bag_type_group["bag_count"] += 1
            if math.isfinite(quantity):
                bag_type_group["total_quantity"] = round(bag_type_group["total_quantity"] + quantity, 4)
            _merge_amount_totals(bag_type_group["total_amounts"], amount_totals)

            amount_label = _format_amount_label(amount_totals) or "計算不可"
            breakdown = bag_type_group["breakdowns"].get(amount_label)
            if breakdown is None:
                breakdown = {
                    "amount_label": amount_label,
                    "count": 0,
                    "order_refs": [],
                }
                bag_type_group["breakdowns"][amount_label] = breakdown
            breakdown["count"] += 1
            breakdown["order_refs"].append(
                {
                    "order_id": order_id,
                    "facility_label": facility_label,
                    "area_id": bag.get("area_id"),
                    "quantity": quantity if math.isfinite(quantity) else None,
                    **_daily_bag_source_ref_meta(bag),
                }
            )

    preferred_diet_order = [
        "regular",
        "soft",
        "mixer",
        "forbidden",
        "tea",
        "business",
        "diabetes",
        "pregnancy",
        "sesame_allergy",
        "change_1",
        "change_2",
        "1600kcal",
        "placeholder",
        "unknown",
    ]
    diet_sort_index = {value: idx for idx, value in enumerate(preferred_diet_order)}
    bag_sort_order = {"large": 0, "medium": 1, "small": 2, "standard": 3, "condiment": 4}

    normalized_groups: list[dict[str, Any]] = []
    for menu_group in groups.values():
        diet_groups: list[dict[str, Any]] = []
        for diet_group in menu_group["diet_groups"].values():
            bag_type_groups: list[dict[str, Any]] = []
            for bag_type_group in diet_group["bag_type_groups"].values():
                breakdowns = list(bag_type_group["breakdowns"].values())
                breakdowns.sort(key=lambda item: (item.get("amount_label") == "計算不可", item.get("amount_label") or ""))
                bag_type_groups.append(
                    {
                        "bag_type": bag_type_group["bag_type"],
                        "bag_count": bag_type_group["bag_count"],
                        "total_quantity": bag_type_group["total_quantity"],
                        "total_amounts": bag_type_group["total_amounts"],
                        "total_amount_label": _format_amount_label(bag_type_group["total_amounts"]),
                        "breakdowns": breakdowns,
                    }
                )
            bag_type_groups.sort(
                key=lambda item: (
                    bag_sort_order.get(str(item.get("bag_type") or ""), 50),
                    str(item.get("bag_type") or ""),
                )
            )
            diet_groups.append(
                {
                    "diet_type": diet_group["diet_type"],
                    "total_quantity": diet_group["total_quantity"],
                    "total_amounts": diet_group["total_amounts"],
                    "total_amount_label": _format_amount_label(diet_group["total_amounts"]),
                    "calculation_basis_label": " / ".join(sorted(diet_group["calculation_basis_labels"]))
                    if diet_group["calculation_basis_labels"]
                    else None,
                    "bag_type_groups": bag_type_groups,
                }
            )
        diet_groups.sort(
            key=lambda item: (
                diet_sort_index.get(str(item.get("diet_type") or ""), 99),
                str(item.get("diet_type") or ""),
            )
        )
        normalized_groups.append(
            {
                "daypart": menu_group["daypart"],
                "daypart_key": menu_group["daypart_key"],
                "menu_category": menu_group["menu_category"],
                "menu_name": menu_group["menu_name"],
                "diet_groups": diet_groups,
            }
        )
    normalized_groups.sort(
        key=lambda item: (
            _daypart_sort_components(item.get("daypart"))[0],
            _daypart_sort_components(item.get("daypart"))[1],
            str(item.get("menu_category") or ""),
            str(item.get("menu_name") or ""),
        )
    )
    return {
        "date": target_date.isoformat(),
        "status": status,
        "facility_id": facility_id,
        "order_count": order_count,
        "groups": normalized_groups,
    }


def _daily_audit_float(value: object) -> float | None:
    try:
        resolved = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(resolved):
        return None
    return resolved


def _daily_audit_num_text(value: object) -> str:
    resolved = _daily_audit_float(value)
    if resolved is None:
        return "-"
    if float(resolved).is_integer():
        return str(int(resolved))
    return f"{resolved:.3f}".rstrip("0").rstrip(".")


def _daily_audit_median(values: list[float]) -> float | None:
    cleaned = sorted(value for value in values if math.isfinite(value))
    if not cleaned:
        return None
    midpoint = len(cleaned) // 2
    if len(cleaned) % 2:
        return cleaned[midpoint]
    return (cleaned[midpoint - 1] + cleaned[midpoint]) / 2.0


def _daily_audit_mad(values: list[float], median: float) -> float:
    deviations = [abs(value - median) for value in values if math.isfinite(value)]
    resolved = _daily_audit_median(deviations)
    return float(resolved or 0.0)


def _daily_audit_severity(score: float) -> str:
    if score >= 3.0:
        return "high"
    if score >= 1.75:
        return "medium"
    return "low"


def _daily_audit_gemini_key() -> str:
    return (
        str(os.getenv("GEMINI_API_KEY") or "").strip()
        or str(os.getenv("GOOGLE_API_KEY") or "").strip()
        or str(os.getenv("GOOGLE_GENERATIVE_AI_API_KEY") or "").strip()
    )


def _daily_audit_extract_gemini_text(payload: dict[str, Any]) -> tuple[str, str | None]:
    candidates = payload.get("candidates") if isinstance(payload, dict) else []
    candidate = candidates[0] if isinstance(candidates, list) and candidates and isinstance(candidates[0], dict) else {}
    parts = candidate.get("content", {}).get("parts", []) if isinstance(candidate.get("content"), dict) else []
    text = "".join(str(part.get("text") or "") for part in parts if isinstance(part, dict)).strip()
    finish_reason = str(candidate.get("finishReason") or "").strip() or None
    return text, finish_reason


def _daily_audit_parse_gemini_json(text: str) -> dict[str, Any]:
    raw = str(text or "").strip()
    if raw.startswith("```"):
        fenced = re.search(r"```(?:json)?\s*(.*?)```", raw, flags=re.DOTALL | re.IGNORECASE)
        if fenced:
            raw = fenced.group(1).strip()
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {}
    except json.JSONDecodeError:
        start = raw.find("{")
        end = raw.rfind("}")
        if start >= 0 and end > start:
            parsed = json.loads(raw[start : end + 1])
            return parsed if isinstance(parsed, dict) else {}
        raise


def _daily_audit_fallback_ai_items(findings: list[dict[str, Any]]) -> list[dict[str, str]]:
    items: list[dict[str, str]] = []
    for finding in findings[:16]:
        finding_id = str(finding.get("finding_id") or "").strip()
        if not finding_id:
            continue
        severity = str(finding.get("severity") or "medium").strip().lower()
        priority = "high" if severity == "high" else ("medium" if severity == "medium" else "low")
        summary = str(finding.get("message") or finding.get("title") or "数量確認候補です。").strip()
        action = str(
            finding.get("suggested_action")
            or "日別出力の施設別内訳と元注文シートを確認してください。"
        ).strip()
        items.append(
            {
                "finding_id": finding_id,
                "priority": priority,
                "summary": summary[:120],
                "operator_action": action[:120],
            }
        )
    return items


def _daily_audit_compact_gemini_findings(findings: list[dict[str, Any]]) -> list[dict[str, Any]]:
    compact: list[dict[str, Any]] = []
    for finding in findings[:16]:
        target = finding.get("target") if isinstance(finding.get("target"), dict) else {}
        compact.append(
            {
                "id": str(finding.get("finding_id") or "").strip(),
                "severity": str(finding.get("severity") or "").strip(),
                "rule": str(finding.get("rule_code") or "").strip(),
                "message": str(finding.get("message") or finding.get("title") or "").strip()[:160],
                "action": str(finding.get("suggested_action") or "").strip()[:120],
                "target": {
                    key: target.get(key)
                    for key in ("daypart", "menu_name", "diet_type", "quantity", "facility_label", "order_id")
                    if target.get(key) not in (None, "")
                },
            }
        )
    return compact


def _daily_audit_run_gemini(*, findings: list[dict[str, Any]], target_date: date) -> dict[str, Any]:
    api_key = _daily_audit_gemini_key()
    if not api_key:
        return {
            "status": "unavailable",
            "error": "gemini_api_key_missing",
            "items": [],
        }
    if not findings:
        return {
            "status": "skipped",
            "items": [],
        }
    model = str(_runtime_setting("DAILY_OUTPUT_AUDIT_GEMINI_MODEL") or "gemini-2.5-flash").strip()
    timeout = _daily_audit_float(_runtime_setting("DAILY_OUTPUT_AUDIT_GEMINI_TIMEOUT_SECONDS")) or 120.0
    clipped_findings = findings[:16]
    max_tokens = int(_daily_audit_float(_runtime_setting("DAILY_OUTPUT_AUDIT_GEMINI_MAX_TOKENS")) or 1024)
    retry_max_tokens = int(_daily_audit_float(_runtime_setting("DAILY_OUTPUT_AUDIT_GEMINI_RETRY_MAX_TOKENS")) or 2048)
    if retry_max_tokens < max_tokens:
        retry_max_tokens = max_tokens
    system_prompt = (
        "You are a quantity audit assistant for Japanese meal order daily output.\n"
        "Use only the provided rule-based findings and daily-output quantities.\n"
        "Do not invent hidden source data. Do not treat OCR as ground truth.\n"
        "Return exactly one minified JSON object. Do not repeat the schema. Do not use markdown.\n"
        "For every input finding, return exactly one item with the same finding_id.\n"
        "Keep summary and operator_action under 35 Japanese characters each.\n"
        'JSON shape: {"items":[{"finding_id":"id","priority":"high|medium|low","summary":"短文","operator_action":"短文"}],"notes":""}.'
    )
    user_payload = {
        "date": target_date.isoformat(),
        "findings": _daily_audit_compact_gemini_findings(clipped_findings),
    }
    body = {
        "system_instruction": {"parts": [{"text": system_prompt}]},
        "contents": [
            {
                "parts": [
                    {
                        "text": (
                            "Create concise operator guidance for these findings. "
                            "Output JSON only.\n"
                            f"{json.dumps(user_payload, ensure_ascii=False, separators=(',', ':'))}"
                        )
                    }
                ]
            }
        ],
        "generationConfig": {
            "temperature": 0,
            "maxOutputTokens": max_tokens,
            "responseMimeType": "application/json",
        },
    }
    parse_errors: list[str] = []
    attempts: list[dict[str, Any]] = []
    for attempt, attempt_tokens in enumerate([max_tokens, retry_max_tokens], start=1):
        body["generationConfig"]["maxOutputTokens"] = attempt_tokens
        request = urllib.request.Request(
            f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={api_key}",
            data=json.dumps(body).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                raw = response.read().decode("utf-8")
        except (TimeoutError, socket.timeout):
            return {"status": "failed", "error": f"gemini_timeout_after_{timeout:.0f}s", "items": []}
        except urllib.error.HTTPError as exc:
            try:
                detail = exc.read().decode("utf-8")
            except Exception:
                detail = str(exc)
            return {"status": "failed", "error": f"gemini_http_{exc.code}", "detail": detail[:1000], "items": []}
        except Exception as exc:  # noqa: BLE001
            return {"status": "failed", "error": str(exc), "items": []}
        try:
            parsed_response = json.loads(raw)
            text, finish_reason = _daily_audit_extract_gemini_text(parsed_response)
            attempts.append(
                {
                    "attempt": attempt,
                    "max_output_tokens": attempt_tokens,
                    "finish_reason": finish_reason,
                    "response_chars": len(text),
                }
            )
            payload = _daily_audit_parse_gemini_json(text) if text else {}
            return {
                "status": "completed",
                "model": model,
                "items": payload.get("items") if isinstance(payload.get("items"), list) else [],
                "notes": str(payload.get("notes") or "").strip(),
                "attempts": attempts,
            }
        except Exception as exc:  # noqa: BLE001
            parse_errors.append(str(exc))
            finish_reason = attempts[-1].get("finish_reason") if attempts else None
            truncated = str(finish_reason or "").upper() in {"MAX_TOKENS", "LENGTH", "STOP_SEQUENCE"}
            if attempt == 1 and truncated and retry_max_tokens > attempt_tokens:
                continue
            if truncated:
                return {
                    "status": "completed",
                    "model": model,
                    "items": _daily_audit_fallback_ai_items(clipped_findings),
                    "notes": "Gemini応答が途中で切れたため、ルールベース監査の要約で補助欄を生成しました。",
                    "attempts": attempts,
                    "fallback_reason": "gemini_output_truncated",
                }
            break
    return {
        "status": "failed",
        "error": "gemini_output_invalid",
        "detail": "; ".join(parse_errors)[-1000:],
        "items": [],
        "attempts": attempts,
    }


def get_daily_bag_audit(
    target_date: date,
    facility_id: Optional[str] = None,
    status: Optional[str] = None,
    *,
    use_ai: bool = False,
    summary: dict[str, Any] | None = None,
) -> dict[str, Any]:
    try:
        if summary is None:
            summary = get_daily_bag_summary(
                target_date,
                facility_id=facility_id,
                status=status,
                include_expanded_copy=False,
            )
    except ValueError as exc:
        detail = str(exc)
        return {
            "date": target_date.isoformat(),
            "status": status,
            "facility_id": facility_id,
            "source": "daily_bag_summary",
            "rule_based": {
                "status": "blocked",
                "error": "daily_bag_summary_blocked",
                "detail": detail,
                "finding_count": 0,
                "cell_count": 0,
                "summary_by_severity": {"high": 0, "medium": 0, "low": 0},
                "summary_by_rule": {},
                "findings": [],
            },
            "ai": {
                "status": "blocked",
                "error": "daily_bag_summary_blocked",
                "detail": detail,
                "items": [],
            },
        }
    groups = summary.get("groups") if isinstance(summary.get("groups"), list) else []
    findings: list[dict[str, Any]] = []
    cells: list[dict[str, Any]] = []
    group_totals_by_diet: dict[str, list[tuple[str, float]]] = {}
    facility_values_by_key: dict[tuple[str, str, str], list[float]] = {}

    for group_index, group in enumerate(groups):
        daypart = str(group.get("daypart") or group.get("daypart_key") or "-").strip() or "-"
        category = str(group.get("menu_category") or "-").strip() or "-"
        menu_name = str(group.get("menu_name") or "-").strip() or "-"
        group_key = f"{daypart}::{category}::{menu_name}"
        for diet in group.get("diet_groups") or []:
            diet_type = bucket_diet_type_for_aggregation(diet.get("diet_type")) or "unknown"
            total_quantity = _daily_audit_float(diet.get("total_quantity")) or 0.0
            group_totals_by_diet.setdefault(diet_type, []).append((group_key, total_quantity))
            facility_totals: dict[tuple[str, str], dict[str, Any]] = {}
            for bag_type_group in diet.get("bag_type_groups") or []:
                for breakdown in bag_type_group.get("breakdowns") or []:
                    for order_ref in breakdown.get("order_refs") or []:
                        if not isinstance(order_ref, dict):
                            continue
                        quantity = _daily_audit_float(order_ref.get("quantity"))
                        if quantity is None:
                            continue
                        order_id = str(order_ref.get("order_id") or "").strip()
                        facility_label = str(order_ref.get("facility_label") or "").strip()
                        area_id = str(order_ref.get("area_id") or "").strip()
                        facility_key = facility_label or order_id or "unknown"
                        bucket = facility_totals.setdefault(
                            (facility_key, order_id),
                            {
                                "facility_label": facility_label,
                                "order_id": order_id,
                                "quantity": 0.0,
                                "areas": set(),
                                "value_source": str(order_ref.get("value_source") or "").strip(),
                                "was_user_edited": order_ref.get("was_user_edited"),
                                "ocr_confidence": order_ref.get("ocr_confidence"),
                                "ocr_confidence_tier": order_ref.get("ocr_confidence_tier"),
                                "cell_image_ref": order_ref.get("cell_image_ref"),
                                "source_refs": order_ref.get("source_refs") if isinstance(order_ref.get("source_refs"), list) else [],
                            },
                        )
                        bucket["quantity"] = round(float(bucket.get("quantity") or 0.0) + quantity, 4)
                        if area_id:
                            bucket["areas"].add(area_id)
                        current_confidence = _daily_audit_float(bucket.get("ocr_confidence"))
                        next_confidence = _daily_audit_float(order_ref.get("ocr_confidence"))
                        if next_confidence is not None and (
                            current_confidence is None or next_confidence < current_confidence
                        ):
                            bucket["ocr_confidence"] = next_confidence
                            bucket["ocr_confidence_tier"] = order_ref.get("ocr_confidence_tier")
                        if isinstance(order_ref.get("source_refs"), list):
                            bucket["source_refs"].extend(order_ref.get("source_refs") or [])
            for (_facility_key, _order_id), bucket in facility_totals.items():
                quantity = float(bucket.get("quantity") or 0.0)
                cell = {
                    "cell_id": f"daily-audit-{group_index}-{diet_type}-{len(cells)}",
                    "date": target_date.isoformat(),
                    "daypart": daypart,
                    "menu_category": category,
                    "menu_name": menu_name,
                    "diet_type": diet_type,
                    "facility_label": bucket.get("facility_label") or "",
                    "order_id": bucket.get("order_id") or "",
                    "area_ids": sorted(str(item) for item in (bucket.get("areas") or set()) if str(item).strip()),
                    "quantity": quantity,
                    "value_source": bucket.get("value_source") or None,
                    "was_user_edited": bucket.get("was_user_edited"),
                    "ocr_confidence": bucket.get("ocr_confidence"),
                    "ocr_confidence_tier": bucket.get("ocr_confidence_tier"),
                    "cell_image_ref": bucket.get("cell_image_ref"),
                    "source_refs": bucket.get("source_refs") or [],
                }
                cells.append(cell)
                facility_values_by_key.setdefault((str(cell["facility_label"]), diet_type, daypart), []).append(quantity)

    finding_seq = 0

    def add_finding(
        *,
        rule_code: str,
        severity: str,
        title: str,
        message: str,
        score: float,
        target: dict[str, Any],
        reference_values: list[str] | None = None,
        suggested_action: str | None = None,
    ) -> None:
        nonlocal finding_seq
        finding_seq += 1
        findings.append(
            {
                "finding_id": f"daily-audit-{finding_seq}",
                "rule_code": rule_code,
                "severity": severity,
                "title": title,
                "message": message,
                "score": round(float(score), 4),
                "target": target,
                "reference_values": reference_values or [],
                "suggested_action": suggested_action or "日別出力の施設別内訳と元注文シートを確認してください。",
            }
        )

    for diet_type, values in group_totals_by_diet.items():
        quantities = [value for _key, value in values if value > 0]
        if len(quantities) < 3:
            continue
        median = _daily_audit_median(quantities)
        if median is None or median <= 0:
            continue
        mad = _daily_audit_mad(quantities, median)
        tolerance = max(6.0, mad * 3.0, median * 0.08)
        for group_key, quantity in values:
            if quantity <= 0:
                continue
            delta = abs(quantity - median)
            if delta <= tolerance:
                continue
            daypart, category, menu_name = group_key.split("::", 2)
            score = delta / max(tolerance, 1.0)
            add_finding(
                rule_code="same_day_diet_total_outlier",
                severity=_daily_audit_severity(score),
                title="同日同区分の合計から外れています",
                message=(
                    f"{daypart} / {menu_name} / {diet_type} が {_daily_audit_num_text(quantity)}。"
                    f"同日同区分の中央値 {_daily_audit_num_text(median)} から外れています。"
                ),
                score=score,
                target={
                    "date": target_date.isoformat(),
                    "daypart": daypart,
                    "menu_category": category,
                    "menu_name": menu_name,
                    "diet_type": diet_type,
                    "quantity": quantity,
                },
                reference_values=[_daily_audit_num_text(value) for value in quantities[:12]],
            )

    for (facility_label, diet_type, daypart), quantities in facility_values_by_key.items():
        positive_values = [value for value in quantities if value > 0]
        if len(positive_values) < 3:
            continue
        median = _daily_audit_median(positive_values)
        if median is None or median <= 0:
            continue
        tolerance = max(5.0, _daily_audit_mad(positive_values, median) * 3.0, median * 0.25)
        for cell in cells:
            if (
                cell.get("facility_label") != facility_label
                or cell.get("diet_type") != diet_type
                or cell.get("daypart") != daypart
            ):
                continue
            quantity = _daily_audit_float(cell.get("quantity")) or 0.0
            delta = abs(quantity - median)
            if quantity <= 0 or delta <= tolerance:
                continue
            score = delta / max(tolerance, 1.0)
            add_finding(
                rule_code="facility_same_day_outlier",
                severity=_daily_audit_severity(score),
                title="同施設内の数量から外れています",
                message=(
                    f"{facility_label} / {daypart} / {cell.get('menu_name')} / {diet_type} が"
                    f" {_daily_audit_num_text(quantity)}。同施設同日同区分の中央値"
                    f" {_daily_audit_num_text(median)} から外れています。"
                ),
                score=score,
                target=cell,
                reference_values=[_daily_audit_num_text(value) for value in positive_values[:12]],
                suggested_action="この施設の該当セルをFAX cropまたは注文シートで確認してください。",
            )

    for cell in cells:
        value_source = str(cell.get("value_source") or "").strip().lower()
        was_user_edited = cell.get("was_user_edited")
        confidence = _daily_audit_float(cell.get("ocr_confidence"))
        if value_source not in {"ocr", "hakodate", "ocr_adopted"}:
            continue
        if was_user_edited is True:
            continue
        if confidence is None or confidence >= 0.35:
            continue
        score = 1.0 + (0.35 - confidence) * 4.0
        add_finding(
            rule_code="low_confidence_unedited_ocr",
            severity=_daily_audit_severity(score),
            title="低信頼OCR値が未編集のまま採用されています",
            message=(
                f"{cell.get('facility_label') or cell.get('order_id')} / {cell.get('daypart')} / "
                f"{cell.get('menu_name')} / {cell.get('diet_type')} のOCR信頼度が {confidence:.2f} です。"
            ),
            score=score,
            target=cell,
            reference_values=[f"ocr_confidence={confidence:.2f}"],
            suggested_action="OCR値をそのまま採用したセルです。FAX画像とシート値を確認してください。",
        )

    findings.sort(
        key=lambda item: (
            {"high": 0, "medium": 1, "low": 2}.get(str(item.get("severity") or ""), 9),
            -float(item.get("score") or 0.0),
            str(item.get("rule_code") or ""),
        )
    )
    ai = _daily_audit_run_gemini(findings=findings, target_date=target_date) if use_ai else {
        "status": "not_requested",
        "items": [],
    }
    summary_by_severity: dict[str, int] = {"high": 0, "medium": 0, "low": 0}
    summary_by_rule: dict[str, int] = {}
    for finding in findings:
        severity = str(finding.get("severity") or "low")
        summary_by_severity[severity] = summary_by_severity.get(severity, 0) + 1
        rule_code = str(finding.get("rule_code") or "unknown")
        summary_by_rule[rule_code] = summary_by_rule.get(rule_code, 0) + 1
    return {
        "date": target_date.isoformat(),
        "status": status,
        "facility_id": facility_id,
        "source": "daily_bag_summary",
        "rule_based": {
            "status": "completed",
            "finding_count": len(findings),
            "cell_count": len(cells),
            "summary_by_severity": summary_by_severity,
            "summary_by_rule": summary_by_rule,
            "findings": findings[:120],
        },
        "ai": ai,
    }


def get_bag_summary(order_id: str):
    with session_scope() as session:
        order = session.get(Order, order_id)
        if not order:
            return None, "order_not_found"
        bags = (
            session.execute(select(Bag).where(Bag.order_id == order_id))
            .scalars()
            .all()
        )
        payload = [
            {
                "id": bag.id,
                "confirmed_snapshot_id": bag.confirmed_snapshot_id,
                "output_bundle_id": bag.output_bundle_id,
                "source_saved_sheet_id": bag.source_saved_sheet_id,
                "template_version_id": bag.template_version_id,
                "date": bag.date.isoformat() if bag.date else None,
                "daypart": bag.daypart,
                "menu_name": bag.menu_name,
                "diet_type": bag.diet_type,
                "area_id": bag.area_id,
                "bag_type": bag.bag_type,
                "quantity": bag.quantity,
            }
            for bag in bags
        ]
    should_rebuild = False
    rebuild_reason: str | None = None
    order_payload = get_order_for_output_read(order_id)
    applied_overrides: list[dict[str, Any]] = []
    order_lines: list[dict[str, Any]] | None = None
    accepted_candidate = None
    if isinstance(order_payload, dict):
        from src.services.output_builder import _accepted_output_candidate
        accepted_candidate = _accepted_output_candidate(order_payload)
        should_rebuild, rebuild_reason = _bag_summary_requires_rebuild(order_payload, payload, accepted_candidate=accepted_candidate)
        try:
            from src.services.output_builder import build_order_lines_for_outputs
            order_lines = build_order_lines_for_outputs(order_payload, accepted_candidate=accepted_candidate)
            applied_overrides = daily_output_override_service.collect_applied_override_summaries(order_lines)
        except ValueError:
            raise
        except Exception:
            applied_overrides = []
    elif not payload:
        should_rebuild = True
        rebuild_reason = "missing_bags"
    if should_rebuild:
        # Read paths should not materialize or rewrite Bag rows.
        # Serve a transient payload from current order lines instead.
        try:
            from src.services.output_builder import build_bag_payload_for_outputs, build_order_lines_for_outputs

            if isinstance(order_payload, dict):
                if order_lines is None:
                    order_lines = build_order_lines_for_outputs(order_payload, accepted_candidate=accepted_candidate)
                payload = build_bag_payload_for_outputs(order_payload, order_lines=order_lines, accepted_candidate=accepted_candidate)
            logger.info(
                "Bag summary served from transient lines",
                order_id=order_id,
                reason=rebuild_reason,
                bag_count=len(payload),
            )
        except ValueError:
            raise
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "Bag transient rebuild failed",
                order_id=order_id,
                reason=rebuild_reason,
                error=str(exc),
            )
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
    return {
        "order_id": order_id,
        "generated": bool(payload),
        "bags": payload,
        "applied_portion_overrides": applied_overrides,
    }, None
