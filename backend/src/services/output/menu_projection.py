"""Menu projection implementation for output_builder."""

from . import state as state
from .state import (
    Any,
    _normalize_menu_name,
    daily_output_override_service,
    deepcopy,
    garnish_master_lookup_names,
    get_order_menu_snapshot,
    json,
    math,
    menu_rule_service,
    menu_service,
    monthly_entry_diet_priority,
    order_service,
    re,
    session_scope,
    split_garnish_menu_name,
    time,
)
from .normalization import (
    _accepted_output_candidate,
    _apply_output_diet_type_overrides,
    _build_menu_name_aliases,
    _ensure_date,
    _normalize_delivery_category_label,
    _normalize_delivery_daypart,
    _normalize_delivery_diet_key,
    _normalize_unit_type,
)

_SEPARATE_SAUCE_FACILITIES = frozenset({"FAC00004", "FAC00014"})
_SEPARATE_SAUCE_SPECS = {
    "豆腐ハンバーグ和風あん": ("豆腐ハンバーグ", "count", 2.0, "和風あん", "g", 40.0),
    "オムレツミートソース": ("オムレツ", "count", 1.0, "ミートソース", "g", 40.0),
    "オムレツの野菜あん": ("オムレツ", "count", 1.0, "野菜あん", "g", 40.0),
    "オムレツのカニ玉風": ("オムレツ", "count", 1.0, "カニ玉あん", "g", 40.0),
    "煮込みハンバーグ": ("ハンバーグ", "count", 1.0, "煮込みソース", "g", 40.0),
}


def _is_valid_separate_sauce_spec(rule: dict) -> bool:
    if rule.get("match_type") != "exact":
        return False
    spec = _SEPARATE_SAUCE_SPECS.get(rule.get("menu_pattern"))
    if spec is None:
        return False
    main = rule.get("main")
    sauce = rule.get("sauce")
    if not isinstance(main, dict) or not isinstance(sauce, dict):
        return False
    for part, (exp_name, exp_unit, exp_qty) in ((main, spec[:3]), (sauce, spec[3:])):
        if part.get("menu_name") != exp_name:
            return False
        if part.get("unit_type") != exp_unit:
            return False
        qty = part.get("qty_per_serving")
        if type(qty) not in (int, float) or float(qty) != exp_qty:
            return False
    return True


def _is_allowed_separate_sauce_rule(rule: dict, facility_config: dict | None) -> bool:
    if (
        not isinstance(facility_config, dict)
        or facility_config.get("facility_id") not in _SEPARATE_SAUCE_FACILITIES
    ):
        return False
    return _is_valid_separate_sauce_spec(rule)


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
            updated["menu_bag_max_unit"] = item.get("bag_max_unit") or item.get("unit_type") or updated.get("menu_unit_type")
        elif item.get("bag_max_unit"):
            updated["menu_bag_max_unit"] = item["bag_max_unit"]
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
    if (not str(line.get("parent_menu_name") or "").strip()
            or not str(line.get("menu_name") or "").strip()
            or (line.get("_derived_accessory_kind") != "separate_sauce"
                and not _is_daily_label_garnish_category(line.get("menu_category")))):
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
        if line.get("_derived_accessory_kind") == "separate_sauce" or _is_daily_label_garnish_category(category):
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
        if not payload or line.get("_separate_sauce_source"):
            enriched.append(line)
            continue
        updated = dict(line)
        if not updated.get("menu_unit_type") and payload.get("unit_type"):
            updated["menu_unit_type"] = payload.get("unit_type")
        if updated.get("menu_qty_per_serving") is None and payload.get("qty_per_serving") is not None:
            updated["menu_qty_per_serving"] = payload.get("qty_per_serving")
        copy_limit = updated.get("menu_bag_max_qty") is None and payload.get("bag_max_qty") is not None
        if copy_limit:
            updated["menu_bag_max_qty"] = payload["bag_max_qty"]
        if not updated.get("menu_bag_max_unit"):
            limit_unit = payload.get("bag_max_unit") or (payload.get("unit_type") if copy_limit else None)
            if limit_unit:
                updated["menu_bag_max_unit"] = limit_unit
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



def _limit_later_broth_bags(lines: list[dict], config: dict, facility_id: str) -> None:
    names = config.get("later_broth_menus") if isinstance(config, dict) else None
    if (not names or not isinstance(names, list) or facility_id not in _SEPARATE_SAUCE_FACILITIES
            or config.get("facility_id", facility_id) != facility_id
            or not all(isinstance(name, str) and name.strip() for name in names)):
        return
    targets = {name.strip() for name in names}
    for line in lines:
        if (str(line.get("menu_name") or "").strip() not in targets
                or any(line.get(key) not in (None, facility_id) for key in ("facility_id", "facility"))
                or line.get("bag_type") == "condiment" or _derived_accessory(line)
                or line.get("_separate_sauce_source")
                or _normalize_unit_type(line.get("menu_unit_type")) != "g"
                or _normalize_unit_type(line.get("menu_bag_max_unit") or "g") != "g"):
            continue
        current = line.get("menu_bag_max_qty")
        try:
            if current is not None and not float(current) > 1000:
                continue
        except (ValueError, TypeError):
            continue
        line.update(menu_bag_max_qty=1000, menu_bag_max_unit="g")


def _separate_components(line: dict, rule: dict) -> tuple[dict, dict]:
    main, sauce = dict(line), dict(line)
    for item, spec in ((main, rule["main"]), (sauce, rule["sauce"])):
        unit = spec["unit_type"]
        if item is sauce or _normalize_unit_type(unit) != _normalize_unit_type(line.get("menu_unit_type")):
            item.pop("menu_bag_max_qty", None)
            item.pop("menu_bag_max_unit", None)
        for field in ("actual_amount", "actual_unit_type", "actual_amount_label", "weekly_weight_amount_label"):
            item.pop(field, None)
        item.update(
            _separate_sauce_source=line["menu_name"],
            menu_name=spec["menu_name"],
            menu_unit_type=unit,
            menu_qty_per_serving=float(spec["qty_per_serving"]),
        )
        if item is sauce or spec.get("temp_type"):
            item["menu_temp_type"] = spec.get("temp_type") or line.get("menu_temp_type") or "hot"
        if "bag_max_qty" in spec:
            item["menu_bag_max_qty"] = float(spec["bag_max_qty"])
            item["menu_bag_max_unit"] = spec.get("bag_max_unit", unit)
        elif "bag_max_unit" in spec:
            item["menu_bag_max_unit"] = spec["bag_max_unit"]
    if main.get("condiments"):
        main["condiments"] = [
            name for name in _normalize_condiments(main["condiments"])
            if _normalize_rule_text(name) != _normalize_rule_text(sauce["menu_name"])
        ]
    sauce.update(
        menu_category=rule["sauce"].get("category") or "添え",
        _derived_accessory_kind="separate_sauce",
        parent_menu_name=main["menu_name"],
        parent_menu_category=line.get("menu_category"),
        bag_type="standard",
        condiments=[],
    )
    return main, sauce


def _exception_applies(
    rule: dict, line: dict, facility_config: dict | None = None
) -> bool:
    if rule.get("type") == "separate_sauce_components":
        vals: list[Any] = [
            line[k] for k in ("facility_id", "facility") if k in line and line[k] is not None
        ]
        if isinstance(facility_config, dict) and "facility_id" in facility_config:
            vals.append(facility_config["facility_id"])
        if not vals or any(
            not isinstance(v, str) or v not in _SEPARATE_SAUCE_FACILITIES
            for v in vals
        ):
            return False
        if len(set(vals)) != 1:
            return False
        if not _is_valid_separate_sauce_spec(rule):
            return False
        if rule.get("diet_types") and line.get("diet_type") not in rule["diet_types"]:
            return False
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
        if rule.get("type") == "separate_sauce_components":
            if not _is_allowed_separate_sauce_rule(rule, facility_config):
                continue
            expanded = []
            for line in enriched:
                if (line.get("_exclude_from_outputs") or line.get("_separate_sauce_source")
                        or _derived_accessory(line) or not _exception_applies(rule, line, facility_config)):
                    expanded.append(line)
                else:
                    expanded.extend(_separate_components(line, rule))
            enriched = expanded
        elif rule_type == "quantity_multiplier":
            multiplier = rule.get("multiplier")
            try:
                multiplier = float(multiplier)
            except Exception:
                continue
            if multiplier <= 0:
                continue
            for line in enriched:
                if not _exception_applies(rule, line, facility_config):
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
    _limit_later_broth_bags(order_lines, facility_config, facility_id)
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
