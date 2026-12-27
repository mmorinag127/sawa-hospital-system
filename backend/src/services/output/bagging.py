"""Bagging implementation for output_builder."""

from src.services.processing_rules import ProcessingRules, bag_group_fields, zero_as_empty as quantity_zero_as_empty
from . import state as state
from .state import (
    Any,
    _LABEL_COMPARISON_KEY,
    deepcopy,
    dt_date,
    math,
    re,
)
from .normalization import (
    _accepted_output_candidate,
    _build_area_alias_map,
    _ensure_date,
    _normalize_area_id,
    _normalize_diet_key,
    _normalize_unit_type,
    _safe_qty,
)
from .menu_projection import (
    _resolve_bag_types,
    build_order_lines_for_outputs,
)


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



def _daily_label_comparable_diet_types_for_facility(facility_config: dict | None, facility_id: str | None) -> list[str]:
    from src.services.config_validator import resolve_daily_label_comparable_diet_types
    return resolve_daily_label_comparable_diet_types(facility_config)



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



# 羽田様 2026-12-25「後から汁を入れるもの(さくら・ふれあい)」両列共通
_BROTH_MENUS = frozenset("""
かぶと平天の煮物 切干ひじき煮 里芋と平天の煮物 大豆煮 かぶのスープ煮
さつま揚げの煮物 鶏肉の卵とじ 茄子の揚げ浸し さつま芋の煮物 ごった煮
大根の煮物 ひじき煮 大豆のトマト煮 じゃが芋と油揚げの煮物 竹輪の炒め煮
厚揚げと里芋の煮物 れんこんと鶏肉の炒め煮 れんこんの土佐煮 じゃが芋の煮物
大根と竹輪の煮物 里芋の味噌煮 豆腐の煮物 白菜の煮浸し じゃが芋の土佐煮
さつま芋レモン煮 厚揚げと野菜の含め煮 里芋の煮物 鶏肉と大根の甘辛煮
野菜の卵とじ れんこんと平天の炒め煮 ごぼうのしぐれ煮 じゃが芋のスープ煮 切干大根煮
""".split())


def _adds_broth(bag: dict) -> bool:
    return (bag.get("facility") in {"FAC00004", "FAC00014"}
            and bag.get("bag_type") != "condiment"
            and _normalize_unit_type(bag.get("menu_unit_type")) == "g"
            and str(bag.get("menu_name") or "").strip() in _BROTH_MENUS)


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
            total_weight = (float(per_qty) + (20 if _adds_broth(bag) else 0)) * float(servings)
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



def _build_bags(order: dict, packaging_policy: dict, quantity_rules: dict) -> list[dict]:
    split_key = bag_group_fields(packaging_policy)
    zero_as_empty = quantity_zero_as_empty(quantity_rules)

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
        if line.get("_separate_sauce_source"):
            key_parts.extend((line["menu_name"], line.get("source_diet_type") or line.get("diet_type"),
                              line.get("area_id"), line.get("_derived_accessory_kind")))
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
    broth = _adds_broth(bag)
    bag_max = 1500 if broth else bag.get("menu_bag_max_qty")
    per_serving = bag.get("menu_qty_per_serving")
    if bag_max is None or per_serving is None:
        return None
    try:
        bag_max_value = float(bag_max)
        per_value = float(per_serving)
    except Exception:
        return None
    if not (0 < bag_max_value < math.inf and 0 < per_value < math.inf):
        return None
    unit = _normalize_unit_type(bag.get("menu_unit_type"))
    bag_unit = _normalize_unit_type(bag.get("menu_bag_max_unit")) or unit
    if not broth and bag_unit and unit and bag_unit != unit:
        return None
    max_servings = int(math.floor(bag_max_value / (per_value + (20 if broth else 0))))
    if broth and max_servings == 0:
        raise ValueError("汁込みで1人前が1500gを超えています。月次メニューの1人量を確認してください。")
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
    _assign_bag_type_for_bags([bag for bag in bags if _adds_broth(bag)], bag_types)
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
    rules = ProcessingRules.captured(configured, error="accepted bag configuration missing")
    resolved_facility_config = rules.facility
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
    rules = ProcessingRules.captured(configured_input, error="accepted bag configuration missing")
    resolved_facility_config = rules.facility
    if facility_config is not None and facility_config != resolved_facility_config:
        raise ValueError("accepted bag configuration mismatch")
    facility_id = order.get("facility")

    packaging_policy = rules.packaging
    quantity_rules = rules.quantities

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
