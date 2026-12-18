"""Master resolution implementation for menu_service."""
from .state import MonthlyMenuEntry
from .state import MonthlyMenuItem
from .state import contextmanager

from . import state as state
from .state import (
    Decimal,
    MenuFacilityOverride,
    MenuMaster,
    MenuRule,
    Number,
    SequenceMatcher,
    _DERIVED_GARNISH_ITEM_ID_PREFIX,
    _INVALID_PATCH_VALUE,
    _MASTER_FIELDS,
    _normalize_menu_name,
    garnish_master_lookup_names,
    math,
    menu_rule_service,
    monthly_entry_diet_priority,
    normalize_diet_type,
    or_,
    re,
    select,
    session_scope,
    split_garnish_menu_name,
    uuid4,
)
from .identity import (
    _coerce_float,
    _coerce_master_field_value,
    _is_blank_value,
    _menu_entry_sort_key,
    _normalize_menu_match_key,
    _normalize_menu_unit_type,
    _normalize_temp_type,
)
from .schema import (
    ensure_menu_schema,
)
from .parsing import (
    _extract_master_patch,
    _infer_temp_type,
    _resolve_override_scope_ids,
)


class MenuMasterResolutionRequired(Exception):
    def __init__(self, issues: list[dict]):
        super().__init__("menu master resolution required")
        self.issues = issues



class MenuMasterRevisionConflict(Exception):
    pass



def _find_menu_master_by_normalized(session, normalized_name: str) -> MenuMaster | None:
    if not normalized_name:
        return None
    for pending in session.new:
        if isinstance(pending, MenuMaster) and pending.normalized_name == normalized_name:
            return pending
    return (
        session.execute(select(MenuMaster).where(MenuMaster.normalized_name == normalized_name))
        .scalars()
        .first()
    )



def _apply_seed_fields_if_blank(target, seed_fields: dict[str, object] | None) -> None:
    if not seed_fields:
        return
    for field, raw in seed_fields.items():
        if field not in _MASTER_FIELDS:
            continue
        value = _coerce_master_field_value(field, raw)
        if value is _INVALID_PATCH_VALUE or _is_blank_value(value):
            continue
        current = getattr(target, field, None)
        if _is_blank_value(current):
            setattr(target, field, value)



def _find_menu_master_candidates(session, name: str, *, limit: int = 8, masters: list[MenuMaster] | None = None) -> list[dict]:
    normalized_name = _normalize_menu_name(name)
    match_key = _normalize_menu_match_key(name)
    if not normalized_name or not match_key:
        return []
    result = None
    provided = masters is not None
    if not provided:
        result = session.execute(select(MenuMaster.id, MenuMaster.name, MenuMaster.normalized_name, MenuMaster.revision)
            .order_by(MenuMaster.name.asc()).execution_options(yield_per=200))
        masters = result
    # Every candidate is compared; only the exact top distinct IDs are retained.
    scored = {}
    try:
        for ordinal, master in enumerate(masters):
            candidate = _score_menu_master_candidate(master, normalized_name, match_key, ordinal)
            if candidate is None:
                continue
            previous = scored.get(master.id)
            if previous is None or candidate[0] < previous[0]:
                scored[master.id] = candidate
            if len(scored) > max(1, limit):
                del scored[max(scored, key=lambda key: scored[key][0])]
    finally:
        if result is not None:
            result.close()
    ordered = sorted(scored.values(), key=lambda item: item[0])
    full_rows = {row.id: row for row in session.scalars(select(MenuMaster).where(
        MenuMaster.id.in_(list(scored)),
    ))} if not provided and scored else {}
    payload = []
    for ranking, master, reason in ordered:
        selected = master if provided else full_rows.get(master.id)
        if selected is None or (not provided and (selected.name, selected.normalized_name, selected.revision)
                != (master.name, master.normalized_name, master.revision)):
            raise ValueError("menu_master_candidate_changed")
        candidate = serialize_menu_master(selected)
        candidate["match_score"] = -ranking[0]
        candidate["match_reason"] = reason
        payload.append(candidate)
    return payload



def _score_menu_master_candidate(master, normalized_name, match_key, ordinal):
    master_normalized = master.normalized_name or _normalize_menu_name(master.name or "")
    master_key = _normalize_menu_match_key(master.name or "")
    score = None
    reason = None
    if master_normalized == normalized_name:
        return None
    if not master_key:
        return None
    if master_key == match_key:
        score = 95
        reason = "normalized"
    elif match_key in master_key or master_key in match_key:
        score = 87
        reason = "partial"
    else:
        ratio = SequenceMatcher(None, match_key, master_key).ratio()
        if ratio >= 0.62:
            score = round(ratio * 100)
            reason = "similar"
    if score is None:
        return None
    return ((-score, abs(len(master_key) - len(match_key)), master.name or "", ordinal), master, reason or "similar")



def _index_menu_master_resolutions(menu_master_resolutions: list[dict] | None) -> dict[str, dict]:
    if menu_master_resolutions is not None and not isinstance(menu_master_resolutions, list):
        raise ValueError("menu master resolutions must be a list")
    indexed: dict[str, dict] = {}
    alias_owners: set[str] = set()
    for raw in menu_master_resolutions or []:
        _validate_import_resolution(raw)
        keys = [
            str(raw.get("source_name") or "").strip(),
            str(raw.get("name") or "").strip(),
            str(raw.get("issue_key") or "").strip(),
            str(raw.get("normalized_name") or "").strip(),
        ]
        normalized_source = _normalize_menu_name(raw.get("source_name"))
        if normalized_source:
            keys.append(normalized_source)
        normalized_name = _normalize_menu_name(raw.get("name"))
        if normalized_name:
            keys.append(normalized_name)
        canonical_aliases = {_normalize_menu_name(key) for key in keys if key}
        canonical_aliases.discard("")
        if alias_owners.intersection(canonical_aliases):
            raise ValueError("ambiguous normalized menu master resolution")
        alias_owners.update(canonical_aliases)
        for key in set(keys):
            if key:
                if key in indexed:
                    raise ValueError(f"ambiguous menu master resolution: {key}")
                indexed[key] = raw
    return indexed



def _build_menu_master_resolution_issue(
    name: str,
    seed_patch: dict[str, object] | None,
    candidates: list[dict],
) -> dict:
    normalized_name = _normalize_menu_name(name)
    return {
        "source_name": name,
        "normalized_name": normalized_name,
        "issue_key": normalized_name or name,
        "reason": "candidate_review_required" if candidates else "missing",
        "suggested_patch": {
            "name": name,
            "unit_type": _normalize_menu_unit_type((seed_patch or {}).get("unit_type")),
            "qty_per_serving": (seed_patch or {}).get("qty_per_serving"),
            "temp_type": _normalize_temp_type((seed_patch or {}).get("temp_type")),
            "daypart": _coerce_master_field_value("daypart", (seed_patch or {}).get("daypart")),
            "category": (seed_patch or {}).get("category"),
            "bag_max_qty": (seed_patch or {}).get("bag_max_qty"),
            "bag_max_unit": _normalize_menu_unit_type((seed_patch or {}).get("bag_max_unit")),
            "condiments": list((seed_patch or {}).get("condiments") or [])
            if isinstance((seed_patch or {}).get("condiments"), list)
            else [],
        },
        "candidates": candidates,
    }



def _unit_requires_bagging_settings(unit_type: object) -> bool:
    return _normalize_menu_unit_type(unit_type) in {"cut", "count"}



def _bagging_settings_missing(payload: dict | None) -> bool:
    if not isinstance(payload, dict):
        return False
    if not _unit_requires_bagging_settings(payload.get("unit_type")):
        return False
    return _coerce_float(payload.get("bag_max_qty")) is None or _is_blank_value(
        _normalize_menu_unit_type(payload.get("bag_max_unit"))
    )



def _condiment_bagging_issues(session, condiments: object) -> list[dict]:
    issues: list[dict] = []
    labels = [str(item).strip() for item in condiments or [] if str(item).strip()] if isinstance(condiments, list) else []
    for label in labels:
        master = _find_menu_master_by_normalized(session, _normalize_menu_name(label))
        if master is None:
            issues.append(
                {
                    "condiment_name": label,
                    "issue_type": "condiment_bagging_missing",
                    "reason": "condiment_master_missing",
                    "message": "付属品の袋上限を設定してください",
                }
            )
            continue
        if _coerce_float(master.bag_max_qty) is None or _is_blank_value(_normalize_menu_unit_type(master.bag_max_unit)):
            issues.append(
                {
                    "condiment_name": label,
                    "issue_type": "condiment_bagging_missing",
                    "reason": "condiment_bagging_settings_missing",
                    "message": "付属品の袋上限を設定してください",
                    "current_master": serialize_menu_master(master),
                }
            )
    return issues



def _build_bagging_setting_issue(
    session,
    name: str,
    seed_patch: dict[str, object] | None,
    master: MenuMaster | None = None,
    *,
    item_id: str | None = None,
) -> dict | None:
    patch = dict(seed_patch or {})
    if master is not None:
        for field in _MASTER_FIELDS:
            if _is_blank_value(patch.get(field)) and not _is_blank_value(getattr(master, field, None)):
                patch[field] = getattr(master, field, None)
    missing_fields: list[dict] = []
    if _bagging_settings_missing(patch):
        if _coerce_float(patch.get("bag_max_qty")) is None:
            missing_fields.append({"field": "bag_max_qty", "label": "袋上限数"})
        if _is_blank_value(_normalize_menu_unit_type(patch.get("bag_max_unit"))):
            missing_fields.append({"field": "bag_max_unit", "label": "袋上限単位"})
    condiment_issues = _condiment_bagging_issues(session, patch.get("condiments"))
    if not missing_fields and not condiment_issues:
        return None
    issue = _build_menu_master_resolution_issue(name, patch, [])
    issue.update(
        {
            "item_id": item_id,
            "issue_type": "bagging_settings_missing",
            "reason": "bagging_settings_missing",
            "current_master": serialize_menu_master(master) if master is not None else None,
            "field_diffs": missing_fields,
            "condiment_issues": condiment_issues,
        }
    )
    return issue



def _build_upload_menu_master_plan(
    session,
    name: str,
    seed_patch: dict[str, object] | None,
    resolution: dict | None,
    *,
    require_bagging_review: bool = False,
) -> dict:
    normalized = _normalize_menu_name(name)
    if not normalized:
        raise ValueError("name is required")
    exact_master = _find_menu_master_by_normalized(session, normalized)
    resolution = resolution if isinstance(resolution, dict) else None
    if exact_master and require_bagging_review:
        bagging_issue = _build_bagging_setting_issue(session, name, seed_patch, exact_master)
        if bagging_issue and not resolution:
            bagging_issue["reason"] = "bagging_settings_missing"
            return {"issue": bagging_issue}
    if exact_master:
        if resolution:
            action = str(resolution.get("action") or "").strip().lower()
            if action in {"update", "create"}:
                update_patch = dict(seed_patch or {})
                update_patch.update(_extract_master_patch(resolution, _MASTER_FIELDS))
                if require_bagging_review and _bagging_settings_missing(update_patch):
                    raise ValueError(f"menu master update requires bag_max_qty and bag_max_unit for bagging units: {name}")
                return {
                    "action": "update",
                    "menu_master_id": exact_master.id,
                    "seed_fields": update_patch,
                }
            if action == "existing":
                selected_id = str(resolution.get("menu_master_id") or "").strip()
                if selected_id and selected_id != exact_master.id:
                    selected = session.get(MenuMaster, selected_id)
                    if not selected:
                        raise ValueError(f"menu master candidate not found: {name}")
                    return {
                        "action": "existing",
                        "menu_master_id": selected.id,
                        "seed_fields": dict(seed_patch or {}),
                    }
                if require_bagging_review and _bagging_settings_missing(
                    {
                        **dict(seed_patch or {}),
                        "unit_type": exact_master.unit_type,
                        "qty_per_serving": exact_master.qty_per_serving,
                        "bag_max_qty": exact_master.bag_max_qty,
                        "bag_max_unit": exact_master.bag_max_unit,
                    }
                ):
                    raise ValueError(f"menu master existing requires bag_max_qty and bag_max_unit for bagging units: {name}")
            elif action not in {"", "create"}:
                raise ValueError(f"unknown menu master resolution action: {name}")
        return {
            "action": "existing",
            "menu_master_id": exact_master.id,
            "seed_fields": dict(seed_patch or {}),
        }

    if resolution:
        action = str(resolution.get("action") or "").strip().lower()
        if action == "existing":
            selected_id = str(resolution.get("menu_master_id") or "").strip()
            selected = session.get(MenuMaster, selected_id) if selected_id else None
            if not selected:
                raise ValueError(f"menu master candidate not found: {name}")
            return {
                "action": "existing",
                "menu_master_id": selected.id,
                "seed_fields": dict(seed_patch or {}),
            }
        if action == "create":
            create_name = str(resolution.get("name") or name).strip() or name
            create_patch = dict(seed_patch or {})
            create_patch.update(
                _extract_master_patch(
                    resolution,
                    _MASTER_FIELDS,
                )
            )
            if _is_blank_value(create_patch.get("unit_type")) or create_patch.get("qty_per_serving") is None:
                raise ValueError(f"menu master create requires unit_type and qty_per_serving: {name}")
            if require_bagging_review and _bagging_settings_missing(create_patch):
                raise ValueError(f"menu master create requires bag_max_qty and bag_max_unit for bagging units: {name}")
            return {
                "action": "create",
                "name": create_name,
                "seed_fields": create_patch,
            }
        if action == "update":
            selected_id = str(resolution.get("menu_master_id") or "").strip()
            selected = session.get(MenuMaster, selected_id) if selected_id else exact_master
            if not selected:
                selected = _find_menu_master_by_normalized(session, normalized)
            if not selected:
                raise ValueError(f"menu master candidate not found: {name}")
            update_patch = dict(seed_patch or {})
            update_patch.update(_extract_master_patch(resolution, _MASTER_FIELDS))
            if require_bagging_review and _bagging_settings_missing(update_patch):
                raise ValueError(f"menu master update requires bag_max_qty and bag_max_unit for bagging units: {name}")
            return {
                "action": "update",
                "menu_master_id": selected.id,
                "seed_fields": update_patch,
            }
        raise ValueError(f"unknown menu master resolution action: {name}")

    candidates = _find_menu_master_candidates(session, name)
    issue = _build_bagging_setting_issue(session, name, seed_patch, None) if require_bagging_review else None
    if issue:
        issue["candidates"] = candidates
        return {"issue": issue}
    return {"issue": _build_menu_master_resolution_issue(name, seed_patch, candidates)}



def _resolve_menu_master_resolution(resolution_map: dict[str, dict], name: str) -> dict | None:
    normalized_name = _normalize_menu_name(name)
    for key in (name, normalized_name):
        if key and key in resolution_map:
            return resolution_map[key]
    return None



def _get_or_create_menu_master_without_rename(
    session,
    name: str,
    *,
    seed_fields: dict[str, object] | None = None,
) -> MenuMaster | None:
    text_name = (name or "").strip()
    if not text_name:
        return None
    normalized = _normalize_menu_name(text_name)
    if not normalized:
        return None
    master = _find_menu_master_by_normalized(session, normalized)
    if master is None:
        master = MenuMaster(id=f"MNU{uuid4().hex[:8]}", name=text_name, normalized_name=normalized)
        session.add(master)
        _apply_master_patch(master, seed_fields)
        return master
    _apply_seed_fields_if_blank(master, seed_fields)
    return master



def _materialize_upload_menu_master_plan(session, name: str, plan: dict) -> MenuMaster | None:
    action = str(plan.get("action") or "").strip().lower()
    seed_fields = plan.get("seed_fields") if isinstance(plan.get("seed_fields"), dict) else None
    if action == "existing":
        menu_master_id = str(plan.get("menu_master_id") or "").strip()
        master = session.get(MenuMaster, menu_master_id) if menu_master_id else None
        if master is None:
            raise ValueError(f"menu master candidate not found: {name}")
        _apply_seed_fields_if_blank(master, seed_fields)
        return master
    if action == "create":
        return _get_or_create_menu_master_without_rename(
            session,
            str(plan.get("name") or name),
            seed_fields=seed_fields,
        )
    if action == "update":
        menu_master_id = str(plan.get("menu_master_id") or "").strip()
        master = session.get(MenuMaster, menu_master_id) if menu_master_id else None
        if master is None:
            raise ValueError(f"menu master candidate not found: {name}")
        _update_menu_master_in_session(master=master, session=session, body=dict(seed_fields or {}))
        return master
    raise ValueError(f"unknown menu master resolution action: {name}")



def _normalize_master_field_for_compare(field: str, value: object) -> object:
    if field == "name":
        return str(value or "").strip()
    if field in {"unit_type", "bag_max_unit"}:
        return _normalize_menu_unit_type(value)
    if field in {"qty_per_serving", "bag_max_qty"}:
        return _coerce_float(value)
    if field == "temp_type":
        return _normalize_temp_type(value)
    if field == "daypart":
        return None
    if field == "category":
        text = str(value or "").strip()
        if not text:
            return None
        normalized = text.replace("（", "(").replace("）", ")")
        normalized = re.sub(r"\s+", "", normalized)
        base = re.sub(r"\([^)]*\)", "", normalized).strip()
        return base or normalized or None
    return value



def _select_single_value(values: list[object]) -> object | None:
    normalized = [value for value in values if not _is_blank_value(value)]
    if not normalized:
        return None
    unique: list[object] = []
    for value in normalized:
        if value not in unique:
            unique.append(value)
    if len(unique) != 1:
        return None
    return unique[0]



def _derive_monthly_item_patch(item: MonthlyMenuItem, entries: list[MonthlyMenuEntry]) -> dict[str, object]:
    payload = serialize_item(item)
    patch = _extract_master_patch(payload, _MASTER_FIELDS)
    scope = (item.facility_override or "").strip()
    diet_type = normalize_diet_type(getattr(item, "diet_type", None))
    matching_entries = [
        entry
        for entry in entries
        if (entry.name or "").strip() == (item.name or "").strip()
        and (entry.facility_override or "").strip() == scope
        and normalize_diet_type(entry.diet_type) == diet_type
    ]
    if "daypart" not in patch:
        inferred_daypart = _select_single_value(
            [_coerce_master_field_value("daypart", entry.daypart) for entry in matching_entries]
        )
        if inferred_daypart is not None:
            patch["daypart"] = inferred_daypart
    if "category" not in patch:
        inferred_category = _select_single_value([str(entry.category or "").strip() or None for entry in matching_entries])
        if inferred_category is not None:
            patch["category"] = inferred_category
    return patch



def _build_master_field_diffs(
    name: str,
    patch: dict[str, object],
    master: MenuMaster,
) -> list[dict]:
    diffs: list[dict] = []
    field_specs = (
        ("name", "メニュー名", name, master.name),
        ("unit_type", "単位", patch.get("unit_type"), master.unit_type),
        ("qty_per_serving", "量", patch.get("qty_per_serving"), master.qty_per_serving),
        ("temp_type", "温冷", patch.get("temp_type"), master.temp_type),
        ("category", "区分", patch.get("category"), master.category),
        ("bag_max_qty", "袋上限数", patch.get("bag_max_qty"), master.bag_max_qty),
        ("bag_max_unit", "袋上限単位", patch.get("bag_max_unit"), master.bag_max_unit),
    )
    for field, label, monthly_value, master_value in field_specs:
        normalized_monthly = _normalize_master_field_for_compare(field, monthly_value)
        if _is_blank_value(normalized_monthly):
            continue
        normalized_master = _normalize_master_field_for_compare(field, master_value)
        if field in {"qty_per_serving", "bag_max_qty"}:
            if normalized_master is not None and normalized_monthly is not None:
                if abs(float(normalized_master) - float(normalized_monthly)) < 1e-9:
                    continue
            elif normalized_master == normalized_monthly:
                continue
        elif normalized_monthly == normalized_master:
            continue
        diffs.append(
            {
                "field": field,
                "label": label,
                "monthly_value": normalized_monthly,
                "master_value": normalized_master,
            }
        )
    return diffs



def _build_menu_master_check_issue(
    session,
    item: MonthlyMenuItem,
    entries: list[MonthlyMenuEntry],
    *,
    masters: list[MenuMaster] | None = None,
    master_by_id: dict | None = None,
    master_by_name: dict | None = None,
) -> dict | None:
    item_name = (item.name or "").strip()
    if not item_name:
        return None
    patch = _derive_monthly_item_patch(item, entries)
    linked_master = (master_by_id.get(item.menu_master_id) if master_by_id is not None
                     else session.get(MenuMaster, item.menu_master_id) if item.menu_master_id else None)
    normalized_name = _normalize_menu_name(item_name)
    exact_master = (master_by_name.get(normalized_name) if master_by_name is not None
                    else _find_menu_master_by_normalized(session, normalized_name))
    target_master = linked_master or exact_master
    if (
        str(getattr(item, "id", "") or "").startswith(_DERIVED_GARNISH_ITEM_ID_PREFIX)
        and str(getattr(item, "master_resolution_mode", "") or "").strip().lower() == "month_only"
        and _normalize_menu_unit_type(patch.get("unit_type")) in {"g", "cut", "count"}
        and is_resolved_quantity(patch.get("qty_per_serving"))
        and not _bagging_settings_missing(patch)
    ):
        return None
    if target_master is None:
        candidates = _find_menu_master_candidates(session, item_name, masters=masters)
        bagging_issue = _build_bagging_setting_issue(session, item_name, patch, None, item_id=item.id)
        if bagging_issue:
            bagging_issue.update(
                {
                    "issue_type": "missing",
                    "reason": "bagging_settings_missing",
                    "candidates": candidates,
                    "current_master": None,
                }
            )
            return bagging_issue
        return {
            "item_id": item.id,
            "source_name": item_name,
            "normalized_name": _normalize_menu_name(item_name),
            "issue_type": "missing",
            "reason": "candidate_review_required" if candidates else "missing",
            "suggested_patch": _build_menu_master_resolution_issue(item_name, patch, [])["suggested_patch"],
            "candidates": candidates,
            "current_master": None,
            "field_diffs": [],
        }
    if str(getattr(item, "master_resolution_mode", "") or "").strip().lower() == "month_only":
        return None
    bagging_issue = _build_bagging_setting_issue(session, item_name, patch, target_master, item_id=item.id)
    if bagging_issue:
        return bagging_issue
    field_diffs = _build_master_field_diffs(item_name, patch, target_master)
    if not field_diffs:
        return None
    return {
        "item_id": item.id,
        "source_name": item_name,
        "normalized_name": _normalize_menu_name(item_name),
        "issue_type": "diff",
        "reason": "field_diff",
        "suggested_patch": _build_menu_master_resolution_issue(item_name, patch, [])["suggested_patch"],
        "candidates": [],
        "current_master": serialize_menu_master(target_master),
        "field_diffs": field_diffs,
    }



def _build_menu_master_update_body(
    name: str,
    patch: dict[str, object],
    master: MenuMaster,
) -> dict[str, object]:
    update_body: dict[str, object] = {}
    if _normalize_master_field_for_compare("name", name) != _normalize_master_field_for_compare("name", master.name):
        update_body["name"] = name
    for field in ("unit_type", "qty_per_serving", "temp_type", "category", "bag_max_qty", "bag_max_unit"):
        normalized_patch = _normalize_master_field_for_compare(field, patch.get(field))
        if _is_blank_value(normalized_patch):
            continue
        normalized_master = _normalize_master_field_for_compare(field, getattr(master, field, None))
        if field in {"qty_per_serving", "bag_max_qty"}:
            if normalized_master is not None and normalized_patch is not None:
                if abs(float(normalized_master) - float(normalized_patch)) < 1e-9:
                    continue
            elif normalized_master == normalized_patch:
                continue
        elif normalized_patch == normalized_master:
            continue
        update_body[field] = patch.get(field)
    return update_body



def resolve_garnish_amount_in_session(
    session,
    garnish_name: str,
    *,
    monthly_items: list[dict] | None = None,
    daypart: object = None,
    diet_type: object = None,
    facility_id: str | None = None,
    active_rules: list[dict] | None = None,
    defaults_cache: dict[str, dict] | None = None,
) -> dict | None:
    from src.services import output_builder

    text = str(garnish_name or "").strip().strip("　")
    if not text:
        return None
    normalized_diet = normalize_diet_type(diet_type) or "regular"
    lookup_names = garnish_master_lookup_names(text)

    if monthly_items:
        index: dict[str, list[dict]] = {}
        for item in monthly_items:
            for alias in output_builder._build_menu_name_aliases(item.get("name")):
                key = output_builder._normalize_menu_key(alias)
                if key:
                    index.setdefault(key, []).append(item)
        if index:
            probe = {
                "menu_name": text,
                "menu_category": "添え",
                "daypart": daypart,
                "diet_type": normalized_diet,
                "parent_menu_name": "_",
            }
            matched = output_builder._select_menu_item_for_line(probe, index)
            if (
                matched is not None
                and monthly_entry_diet_priority(matched.get("diet_type"), normalized_diet) != 4
            ):
                qty = matched.get("qty_per_serving")
                unit = _normalize_menu_unit_type(matched.get("unit_type"))
                if is_resolved_quantity(qty) and unit in {"g", "cut", "count"}:
                    return {"qty_per_serving": float(qty), "unit_type": unit, "source": "monthly_item"}

    rules = (
        [
            menu_rule_service._serialize_rule(rule)
            for rule in session.execute(select(MenuRule).where(MenuRule.active.is_(True), MenuRule.deleted_at.is_(None))).scalars().all()
        ]
        if active_rules is None
        else active_rules
    )
    if rules:
        projected = output_builder._apply_menu_rules(
            [
                {
                    "menu_name": text,
                    "daypart": daypart,
                    "diet_type": normalized_diet,
                    "menu_category": "添え",
                }
            ],
            facility_id,
            rules=rules,
        )[0]
        qty = projected.get("menu_qty_per_serving")
        unit = _normalize_menu_unit_type(projected.get("menu_unit_type"))
        if is_resolved_quantity(qty) and unit in {"g", "cut", "count"}:
            return {"qty_per_serving": float(qty), "unit_type": unit, "source": "menu_rule"}

    defaults = (
        defaults_cache
        if defaults_cache is not None
        else resolve_menu_defaults_in_session(session, lookup_names, facility_id)[0]
    )
    for candidate_name in lookup_names:
        payload = defaults.get(candidate_name) or {}
        qty = payload.get("qty_per_serving")
        unit = _normalize_menu_unit_type(payload.get("unit_type"))
        if is_resolved_quantity(qty) and unit in {"g", "cut", "count"}:
            return {"qty_per_serving": float(qty), "unit_type": unit, "source": "menu_master"}
    return None



def _collect_unresolved_garnish_targets(
    session,
    items: list[MonthlyMenuItem],
    entries: list[MonthlyMenuEntry],
    *,
    masters: list[MenuMaster] | None = None,
    master_by_id: dict[str, MenuMaster] | None = None,
    master_by_name: dict[str, MenuMaster] | None = None,
) -> list[dict]:
    sorted_items = sorted(items, key=lambda row: ((row.facility_override or ""), (row.name or ""), (row.id or "")))
    sorted_entries = sorted(entries, key=_menu_entry_sort_key)
    dates_by_parent: dict[tuple[str, str, str | None, str | None], list[str]] = {}
    for entry in sorted_entries:
        if entry.menu_date:
            e_daypart = _coerce_master_field_value("daypart", getattr(entry, "daypart", None))
            e_daypart_val = None if e_daypart is _INVALID_PATCH_VALUE else e_daypart
            e_diet_val = normalize_diet_type(getattr(entry, "diet_type", None))
            key = (
                _normalize_menu_name(entry.name),
                (entry.facility_override or "").strip(),
                e_daypart_val,
                e_diet_val,
            )
            date_iso = entry.menu_date.isoformat()
            dates_list = dates_by_parent.setdefault(key, [])
            if date_iso not in dates_list:
                dates_list.append(date_iso)
    candidates: list[tuple[str, object]] = []
    seen_keys: set[tuple[str, str, str, str, str]] = set()
    for source in [*sorted_items, *sorted_entries]:
        _base, garnish = split_garnish_menu_name(getattr(source, "name", None))
        if not garnish or not getattr(source, "id", None):
            continue
        norm_garnish = _normalize_menu_name(garnish)
        if not norm_garnish:
            continue
        scope_key = (getattr(source, "facility_override", None) or "").strip()
        s_daypart = _coerce_master_field_value("daypart", getattr(source, "daypart", None))
        s_daypart_val = None if s_daypart is _INVALID_PATCH_VALUE else s_daypart
        s_diet_val = normalize_diet_type(getattr(source, "diet_type", None))
        norm_parent = _normalize_menu_name(getattr(source, "name", None))
        dedupe_key = (norm_garnish, scope_key, s_daypart_val or "", s_diet_val or "", norm_parent)
        if dedupe_key in seen_keys:
            continue
        seen_keys.add(dedupe_key)
        candidates.append((garnish, source))
    if not candidates:
        return []

    if masters is None:
        masters = list(session.execute(select(MenuMaster).order_by(MenuMaster.name.asc())).scalars())
    if master_by_id is None:
        master_by_id = {master.id: master for master in masters}
    if master_by_name is None:
        master_by_name = {master.normalized_name: master for master in masters if master.normalized_name}
        for pending in session.new:
            if isinstance(pending, MenuMaster) and pending.normalized_name:
                master_by_name[pending.normalized_name] = pending

    projected_items_by_scope: dict[str, list[dict]] = {}
    for row in items:
        payload = serialize_item(row)
        linked = master_by_id.get(row.menu_master_id) if row.menu_master_id else None
        if linked is not None and row.master_resolution_mode != "month_only":
            for field in _MASTER_FIELDS:
                if _is_blank_value(payload.get(field)):
                    payload[field] = getattr(linked, field, None)
        scope_key = (row.facility_override or "").strip()
        projected_items_by_scope.setdefault(scope_key, []).append(payload)

    active_rules = [
        menu_rule_service._serialize_rule(rule)
        for rule in session.execute(select(MenuRule).where(MenuRule.active.is_(True), MenuRule.deleted_at.is_(None))).scalars().all()
    ]
    all_lookup_names: list[str] = []
    for garnish, _source in candidates:
        all_lookup_names.extend(garnish_master_lookup_names(garnish))
    defaults_by_scope: dict[str, dict[str, dict]] = {}

    unresolved: list[dict] = []
    reported: set[tuple[str, str, str, str, str]] = set()
    for garnish, source in candidates:
        scope_raw = getattr(source, "facility_override", None)
        scope_key = (scope_raw or "").strip()
        facility_scope = scope_key or None
        if scope_key not in defaults_by_scope:
            defaults_by_scope[scope_key] = resolve_menu_defaults_in_session(
                session,
                all_lookup_names,
                facility_scope,
            )[0]
        scoped_items = list(projected_items_by_scope.get(scope_key, []))
        if scope_key:
            scoped_items.extend(projected_items_by_scope.get("", []))
        daypart = _coerce_master_field_value("daypart", getattr(source, "daypart", None))
        diet_type = normalize_diet_type(getattr(source, "diet_type", None))
        try:
            resolved = resolve_garnish_amount_in_session(
                session,
                garnish,
                monthly_items=scoped_items,
                daypart=daypart,
                diet_type=diet_type,
                facility_id=facility_scope,
                active_rules=active_rules,
                defaults_cache=defaults_by_scope[scope_key],
            )
        except ValueError:
            resolved = None
        daypart_out = None if daypart is _INVALID_PATCH_VALUE else daypart
        norm_parent = _normalize_menu_name(getattr(source, "name", None))
        key = (_normalize_menu_name(garnish), scope_key, daypart_out or "", diet_type or "", norm_parent)
        if resolved is not None or key in reported:
            continue
        reported.add(key)
        exact_master = None
        for lookup_name in garnish_master_lookup_names(garnish):
            exact_master = master_by_name.get(_normalize_menu_name(lookup_name))
            if exact_master is not None:
                break
        unresolved.append(
            {
                "item_id": f"{_DERIVED_GARNISH_ITEM_ID_PREFIX}{source.id}",
                "garnish_name": garnish,
                "parent_menu_name": source.name,
                "dates": dates_by_parent.get((norm_parent, scope_key, daypart_out, diet_type), []),
                "daypart": daypart_out,
                "diet_type": diet_type,
                "facility_override": scope_raw,
                "exact_master": exact_master,
            }
        )
    return unresolved



def _build_menu_master_checks(session, items: list[MonthlyMenuItem], entries: list[MonthlyMenuEntry]) -> dict:
    issues: list[dict] = []
    has_garnish_entries = any(split_garnish_menu_name(getattr(entry, "name", None))[1] for entry in entries)
    masters = (
        list(session.execute(select(MenuMaster).order_by(MenuMaster.name.asc())).scalars())
        if (items or has_garnish_entries)
        else []
    )
    master_by_id = {master.id: master for master in masters}
    master_by_name = {master.normalized_name: master for master in masters if master.normalized_name}
    for pending in session.new:
        if isinstance(pending, MenuMaster) and pending.normalized_name:
            master_by_name[pending.normalized_name] = pending
    for item in sorted(items, key=lambda row: ((row.facility_override or ""), (row.name or ""), (row.id or ""))):
        issue = _build_menu_master_check_issue(session, item, entries, masters=masters,
                                               master_by_id=master_by_id, master_by_name=master_by_name)
        if issue:
            issues.append(issue)
    for target in _collect_unresolved_garnish_targets(
        session,
        items,
        entries,
        masters=masters,
        master_by_id=master_by_id,
        master_by_name=master_by_name,
    ):
        garnish_name = target["garnish_name"]
        exact_master = target["exact_master"]
        seed_patch = {
            "name": exact_master.name if exact_master is not None else garnish_name,
            "unit_type": (exact_master.unit_type if exact_master is not None and exact_master.unit_type else None),
            "qty_per_serving": exact_master.qty_per_serving if exact_master is not None else None,
            "temp_type": (exact_master.temp_type if exact_master is not None and exact_master.temp_type else _infer_temp_type(garnish_name)),
            "daypart": target["daypart"],
            "category": (exact_master.category if exact_master is not None and exact_master.category else "添え"),
            "bag_max_qty": exact_master.bag_max_qty if exact_master is not None else None,
            "bag_max_unit": exact_master.bag_max_unit if exact_master is not None else None,
            "condiments": list(exact_master.condiments or []) if exact_master is not None and isinstance(exact_master.condiments, list) else [],
        }
        garnish_info = {
            "is_garnish": True,
            "parent_menu_name": target["parent_menu_name"],
            "dates": target["dates"],
            "daypart": target["daypart"],
            "diet_type": target["diet_type"],
        }
        if exact_master is not None:
            missing_diffs: list[dict] = []
            if _normalize_menu_unit_type(exact_master.unit_type) not in {"g", "cut", "count"}:
                missing_diffs.append({"field": "unit_type", "label": "単位", "monthly_value": None, "master_value": exact_master.unit_type})
            if not is_resolved_quantity(exact_master.qty_per_serving):
                missing_diffs.append({"field": "qty_per_serving", "label": "量", "monthly_value": None, "master_value": exact_master.qty_per_serving})
            issues.append(
                {
                    **garnish_info,
                    "item_id": target["item_id"],
                    "source_name": garnish_name,
                    "normalized_name": _normalize_menu_name(garnish_name),
                    "issue_type": "diff",
                    "reason": "field_diff",
                    "suggested_patch": _build_menu_master_resolution_issue(garnish_name, seed_patch, [])["suggested_patch"],
                    "candidates": [],
                    "current_master": serialize_menu_master(exact_master),
                    "field_diffs": missing_diffs,
                }
            )
        else:
            candidates = _find_menu_master_candidates(session, garnish_name, masters=masters)
            issues.append(
                {
                    **garnish_info,
                    "item_id": target["item_id"],
                    "source_name": garnish_name,
                    "normalized_name": _normalize_menu_name(garnish_name),
                    "issue_type": "missing",
                    "reason": "candidate_review_required" if candidates else "missing",
                    "suggested_patch": _build_menu_master_resolution_issue(garnish_name, seed_patch, [])["suggested_patch"],
                    "candidates": candidates,
                    "current_master": None,
                    "field_diffs": [],
                }
            )
    return {
        "count": len(issues),
        "issues": issues,
    }



def _update_menu_master_in_session(session, master: MenuMaster, body: dict) -> None:
    current = serialize_menu_master(master)
    body = {key: value for key, value in body.items() if key not in current or value != current[key]}
    if "name" in body:
        next_name = str(body.get("name") or "").strip()
        if not next_name:
            raise ValueError("name is required")
        next_normalized = _normalize_menu_name(next_name)
        conflict = (
            session.execute(select(MenuMaster).where(MenuMaster.normalized_name == next_normalized))
            .scalars()
            .first()
        )
        if conflict and conflict.id != master.id:
            raise ValueError("duplicate menu name")
        master.name = next_name
        master.normalized_name = next_normalized
    if "unit_type" in body:
        master.unit_type = _coerce_master_field_value("unit_type", body.get("unit_type"))
    if "qty_per_serving" in body:
        master.qty_per_serving = _coerce_float(body.get("qty_per_serving"))
    if "bag_max_qty" in body:
        master.bag_max_qty = _coerce_float(body.get("bag_max_qty"))
    if "bag_max_unit" in body:
        master.bag_max_unit = _coerce_master_field_value("bag_max_unit", body.get("bag_max_unit"))
    if "temp_type" in body:
        master.temp_type = _normalize_temp_type(body.get("temp_type"))
    if "daypart" in body:
        master.daypart = _coerce_master_field_value("daypart", body.get("daypart"))
    if "category" in body:
        master.category = body.get("category") or None
    if "condiments" in body:
        raw = body.get("condiments")
        if isinstance(raw, list):
            master.condiments = [str(item).strip() for item in raw if str(item).strip()]
        elif raw is None or raw == "":
            master.condiments = []



def _apply_monthly_item_patch_in_session(item: MonthlyMenuItem, patch: dict[str, object] | None) -> None:
    if not patch:
        return
    for field in ("unit_type", "qty_per_serving", "temp_type", "daypart", "category", "bag_max_qty", "bag_max_unit"):
        if field not in patch:
            continue
        value = _coerce_master_field_value(field, patch.get(field))
        if value is _INVALID_PATCH_VALUE:
            continue
        setattr(item, field, value)



def _ensure_menu_master(
    session,
    name: str,
    menu_master_id: str | None = None,
    seed_fields: dict[str, object] | None = None,
) -> MenuMaster | None:
    text_name = (name or "").strip()
    if not text_name:
        return None
    normalized = _normalize_menu_name(text_name)
    if not normalized:
        return None

    master = None
    if menu_master_id:
        candidate = session.get(MenuMaster, menu_master_id)
        if candidate and candidate.normalized_name == normalized:
            master = candidate
    if master is None:
        master = _find_menu_master_by_normalized(session, normalized)
    if master is None:
        master = MenuMaster(id=f"MNU{uuid4().hex[:8]}", name=text_name, normalized_name=normalized)
        session.add(master)
    else:
        master.name = text_name

    _apply_seed_fields_if_blank(master, seed_fields)
    return master



def _get_or_create_menu_override(
    session,
    menu_master_id: str,
    facility_id: str,
) -> MenuFacilityOverride:
    override = (
        session.execute(
            select(MenuFacilityOverride)
            .where(MenuFacilityOverride.menu_master_id == menu_master_id)
            .where(MenuFacilityOverride.facility_id == facility_id)
            .order_by(MenuFacilityOverride.id.asc())
        )
        .scalars()
        .first()
    )
    if override:
        return override
    override = MenuFacilityOverride(
        id=f"MFO{uuid4().hex[:8]}",
        menu_master_id=menu_master_id,
        facility_id=facility_id,
    )
    session.add(override)
    return override



def _apply_master_patch(target, patch: dict[str, object] | None) -> None:
    if not patch:
        return
    for field, raw in patch.items():
        if field not in _MASTER_FIELDS:
            continue
        value = _coerce_master_field_value(field, raw)
        if value is _INVALID_PATCH_VALUE:
            continue
        setattr(target, field, value)



def _build_master_defaults_index(
    session,
    names: list[str],
    menu_master_ids: list[str] | None = None,
    facility_id: str | None = None,
    *,
    lock_sources: bool = False,
    source_revisions: list[tuple[str, int]] | None = None,
) -> tuple[dict[str, dict], dict[str, dict]]:
    normalized_keys = [_normalize_menu_name(name) for name in names if name]
    normalized_keys = [key for key in normalized_keys if key]
    requested_ids = [str(value).strip() for value in (menu_master_ids or []) if str(value or "").strip()]
    if not normalized_keys and not requested_ids:
        return {}, {}

    predicates = []
    if normalized_keys:
        predicates.append(MenuMaster.normalized_name.in_(normalized_keys))
    if requested_ids:
        predicates.append(MenuMaster.id.in_(requested_ids))

    query = select(MenuMaster)
    if len(predicates) == 1:
        query = query.where(predicates[0])
    else:
        query = query.where(or_(*predicates))

    if lock_sources:
        query = query.with_for_update()
    masters = session.execute(query).scalars().all()
    if not masters:
        return {}, {}

    overrides: dict[str, MenuFacilityOverride] = {}
    if facility_id:
        scope_ids = _resolve_override_scope_ids(session, facility_id)
        if scope_ids:
            master_ids = [master.id for master in masters]
            override_rows = (
                session.execute(
                    select(MenuFacilityOverride)
                    .where(MenuFacilityOverride.facility_id.in_(scope_ids))
                    .where(MenuFacilityOverride.menu_master_id.in_(master_ids))
                )
                .scalars()
                .all()
            )
            rank = {scope_id: idx for idx, scope_id in enumerate(scope_ids)}
            selected: dict[str, tuple[int, MenuFacilityOverride]] = {}
            for row in override_rows:
                row_scope = (row.facility_id or "").strip()
                row_rank = rank.get(row_scope, 10_000)
                current = selected.get(row.menu_master_id)
                if current is None or row_rank < current[0] or (
                    row_rank == current[0] and (row.id or "") < (current[1].id or "")
                ):
                    selected[row.menu_master_id] = (row_rank, row)
            overrides = {menu_master_id: payload[1] for menu_master_id, payload in selected.items()}

    defaults_by_normalized: dict[str, dict] = {}
    defaults_by_id: dict[str, dict] = {}
    for master in masters:
        if source_revisions is not None:
            source_revisions.append((master.id, master.revision))
        override = overrides.get(master.id) if facility_id else None
        payload: dict[str, object] = {}
        for field in _MASTER_FIELDS:
            value = None
            if override is not None:
                override_value = getattr(override, field, None)
                if not _is_blank_value(override_value):
                    value = override_value
            if value is None:
                master_value = getattr(master, field)
                if not _is_blank_value(master_value):
                    value = master_value
            if field == "temp_type":
                value = _normalize_temp_type(value)
            elif field in {"unit_type", "bag_max_unit"}:
                value = _normalize_menu_unit_type(value)
            if value is not None:
                payload[field] = value
        if master.condiments:
            payload["condiments"] = list(master.condiments)
        if not payload.get("temp_type"):
            inferred_temp = _infer_temp_type(master.name)
            if inferred_temp:
                payload["temp_type"] = inferred_temp
        defaults_by_id[master.id] = payload
        defaults_by_normalized[master.normalized_name] = payload

    return defaults_by_normalized, defaults_by_id



def _build_master_defaults(
    session,
    names: list[str],
    facility_id: str | None = None,
) -> dict[str, dict]:
    defaults_by_name, _ = _build_master_defaults_index(session, names, None, facility_id)
    return defaults_by_name



def _merge_master_defaults(items: list[dict], facility_id: str | None = None) -> list[dict]:
    master_ids = [item.get("menu_master_id") or "" for item in items]
    with session_scope() as session:
        _defaults_by_name, defaults_by_id = _build_master_defaults_index(session, [], master_ids, facility_id)
    if not defaults_by_id:
        return items
    merged: list[dict] = []
    for item in items:
        payload = dict(item)
        defaults_for_item = None
        menu_master_id = str(item.get("menu_master_id") or "").strip()
        if menu_master_id:
            defaults_for_item = defaults_by_id.get(menu_master_id)
        if defaults_for_item:
            for field, value in defaults_for_item.items():
                if _is_blank_value(payload.get(field)):
                    payload[field] = value
            for field in ("bag_max_qty", "bag_max_unit"):
                payload.setdefault(field, defaults_for_item.get(field))
        merged.append(payload)
    return merged



def _validate_import_fields(value, *, editable=False):
    if not isinstance(value, dict):
        raise ValueError("saved nested fields are unresolved")
    for field in ("qty_per_serving", "bag_max_qty", "count"):
        if field in value and value[field] == "" and not editable:
            raise ValueError("saved numeric field is unresolved")
        if field in value and value[field] is not None and value[field] != "":
            raw = value[field]
            number = _coerce_float(raw)
            if isinstance(raw, bool) or not isinstance(raw, (str, int, float)) or number is None or not math.isfinite(number):
                raise ValueError("saved numeric field is unresolved")
    for field in ("unit_type", "bag_max_unit", "temp_type", "daypart", "category", "diet_type"):
        if field in value and value[field] is not None and not isinstance(value[field], str):
            raise ValueError("saved text field is unresolved")
    if "condiments" in value and value["condiments"] is not None and not (
        isinstance(value["condiments"], str) or isinstance(value["condiments"], list)
        and all(isinstance(label, str) for label in value["condiments"])
    ):
        raise ValueError("saved condiments are unresolved")



def _validate_import_resolution(value):
    if not isinstance(value, dict) or not isinstance(value.get("action"), str):
        raise ValueError("saved resolution action is unresolved")
    action = value["action"].strip().lower()
    if action not in ("existing", "create", "update"):
        raise ValueError("saved resolution action is unresolved")
    aliases = ("source_name", "name", "issue_key", "normalized_name")
    if not any(isinstance(value.get(key), str) and value[key].strip() for key in aliases):
        raise ValueError("saved resolution source is unresolved")
    for key in (*aliases, "menu_master_id"):
        if key in value and value[key] is not None and not isinstance(value[key], str):
            raise ValueError("saved resolution identity is unresolved")
    _validate_import_fields(value, editable=True)
    if "garnish_component_grams" in value:
        if action not in {"create", "update"} or any(key in value for key in ("qty_per_serving", "unit_type")):
            raise ValueError("garnish component grams cannot be combined with another amount")
        _sum_garnish_component_grams(value["garnish_component_grams"])
        return
    if action == "create" and (not isinstance(value.get("unit_type"), str)
        or not value["unit_type"].strip() or "qty_per_serving" not in value
        or isinstance(value["qty_per_serving"], bool) or _coerce_float(value["qty_per_serving"]) is None):
        raise ValueError("saved create resolution fields are unresolved")



def _sum_garnish_component_grams(components):
    if not isinstance(components, dict) or not components:
        raise ValueError("named garnish components in grams are required")
    amounts = []
    for name, raw in components.items():
        if not isinstance(name, str) or not name.strip() or type(raw) not in (int, float) or not math.isfinite(raw) or raw <= 0:
            raise ValueError("each garnish component needs a name and positive grams")
        amounts.append(Decimal(str(raw)))
    total = float(sum(amounts))
    if not math.isfinite(total):
        raise ValueError("garnish component total is not finite")
    return total



def serialize_menu_master(master: MenuMaster) -> dict:
    return {
        "id": master.id,
        "revision": master.revision,
        "name": master.name,
        "normalized_name": master.normalized_name,
        "unit_type": _normalize_menu_unit_type(master.unit_type),
        "qty_per_serving": master.qty_per_serving,
        "bag_max_qty": master.bag_max_qty,
        "bag_max_unit": _normalize_menu_unit_type(master.bag_max_unit),
        "temp_type": _normalize_temp_type(master.temp_type),
        "daypart": _coerce_master_field_value("daypart", master.daypart),
        "category": master.category,
        "condiments": list(master.condiments or []),
    }



def serialize_item(item: MonthlyMenuItem):
    return {
        "id": item.id,
        "month_id": item.monthly_menu_id,
        "menu_master_id": item.menu_master_id,
        "name": item.name,
        "unit_type": _normalize_menu_unit_type(item.unit_type),
        "qty_per_serving": item.qty_per_serving,
        "temp_type": _normalize_temp_type(item.temp_type),
        "daypart": _coerce_master_field_value("daypart", item.daypart),
        "category": item.category,
        "diet_type": normalize_diet_type(getattr(item, "diet_type", None)),
        "facility_override": item.facility_override,
        "master_resolution_mode": str(getattr(item, "master_resolution_mode", "") or "").strip() or None,
        "bag_max_qty": getattr(item, "bag_max_qty", None),
        "bag_max_unit": _normalize_menu_unit_type(getattr(item, "bag_max_unit", None)),
    }



@contextmanager
def _menu_read_session(session=None):
    if session is not None:
        with session.no_autoflush:
            ensure_menu_schema(connection=session.connection())
            yield session
        return
    with session_scope() as session:
        connection = session.connection()
        if connection.dialect.name == "sqlite":
            connection.exec_driver_sql("BEGIN")
        elif connection.dialect.name == "postgresql":
            connection.exec_driver_sql("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        with session.no_autoflush:
            yield session



def is_resolved_quantity(quantity) -> bool:
    try:
        return isinstance(quantity, Number) and not isinstance(quantity, bool) and math.isfinite(float(quantity))
    except (TypeError, ValueError, OverflowError):
        return False



def resolve_menu_defaults_in_session(session, names: list[str], facility_id: str | None = None, *, lock_sources: bool = False) -> tuple[dict[str, dict], list[tuple[str, int]]]:
    """Resolve the existing canonical defaults and their exact locked sources together."""
    sources: list[tuple[str, int]] = []
    with _menu_read_session(session):
        defaults, _ = _build_master_defaults_index(session, names, None, facility_id, lock_sources=lock_sources, source_revisions=sources)
    return ({name: defaults.get(_normalize_menu_name(name or ""), {}) for name in names}, sorted(sources))
