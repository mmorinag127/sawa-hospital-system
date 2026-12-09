"""Editing implementation for menu_service."""

from . import state as state
from .state import (
    AuditLog,
    Facility,
    MenuEditRevision,
    MenuMaster,
    MonthlyMenu,
    MonthlyMenuEntry,
    MonthlyMenuItem,
    _DERIVED_GARNISH_ITEM_ID_PREFIX,
    _INVALID_PATCH_VALUE,
    _MASTER_FIELDS,
    _MENU_OVERRIDE_TAG_PREFIX,
    _REPAIRED_MENU_ITEM_ID_PREFIX,
    _normalize_menu_name,
    date,
    func,
    garnish_master_lookup_names,
    logger,
    menu_revision,
    normalize_diet_type,
    nullcontext,
    or_,
    os,
    re,
    record_event,
    select,
    session_scope,
    split_garnish_menu_name,
    uuid4,
)
from .identity import (
    _coerce_float,
    _coerce_master_field_value,
    _is_blank_value,
    _monthly_entry_diet_filter,
    _monthly_item_diet_filter,
    _normalize_menu_unit_type,
    _normalize_temp_type,
)
from .schema import (
    ensure_menu_schema,
)
from .parsing import (
    _extract_master_patch,
    _infer_temp_type,
    _normalize_scope_override,
)
from .master_resolution import (
    _apply_master_patch,
    _apply_monthly_item_patch_in_session,
    _bagging_settings_missing,
    _build_menu_master_update_body,
    _derive_monthly_item_patch,
    _ensure_menu_master,
    _find_menu_master_by_normalized,
    _get_or_create_menu_master_without_rename,
    _get_or_create_menu_override,
    _merge_master_defaults,
    _update_menu_master_in_session,
    is_resolved_quantity,
    serialize_item,
    serialize_menu_master,
)
from .imports import (
    _lock_month_revision,
    _monthly_snapshot_body,
    _normalize_month_id,
    serialize_entry,
)


def get_monthly_editor_snapshot(month_id):
    with session_scope() as session:
        menu_revision.begin_monthly_snapshot(session, write=False)
        source_month = month_id
        if session.get(MonthlyMenu, month_id) is None:
            adjacent = [_shift_month_id(month_id, delta) for delta in (-1, 1)]
            start = date.fromisoformat(f"{month_id}-01")
            end = date.fromisoformat(f"{_shift_month_id(month_id, 1)}-01")
            sources = session.execute(select(MonthlyMenuEntry.monthly_menu_id).where(
                MonthlyMenuEntry.monthly_menu_id.in_(adjacent), MonthlyMenuEntry.menu_date >= start,
                MonthlyMenuEntry.menu_date < end,
                or_(MonthlyMenuEntry.facility_override.is_(None), MonthlyMenuEntry.facility_override == ""))
                .distinct()).scalars().all()
            if len(sources) > 1:
                raise menu_revision.RevisionConflict("requested month has multiple recorded source menus")
            if sources:
                source_month = sources[0]
                if session.get(MonthlyMenu, source_month) is None:
                    raise ValueError("recorded monthly source parent is missing")
            elif menu_revision_scope_exists(session, month_id):
                _lock_month_revision(session, month_id, write=False)
                return _monthly_snapshot_body(session, month_id)
            else:
                return None
        _lock_month_revision(session, source_month, write=False)
        return _canonicalize_resolved_menu_payload(_monthly_snapshot_body(session, source_month), month_id, source_month)



def menu_revision_scope_exists(session, month_id):
    return session.execute(select(MenuEditRevision.scope).where(
        MenuEditRevision.scope == menu_revision.monthly_scope(month_id))).scalar_one_or_none() is not None



def monthly_editor_command(month_id, item_id, body, expected, *, action, actor=None):
    source_month = menu_revision.monthly_command_source(expected)
    with session_scope() as session:
        menu_revision.begin_monthly_snapshot(session, write=True)
        revision = _lock_month_revision(session, source_month, write=True)
        before = _monthly_snapshot_body(session, source_month)
        menu_revision.require_monthly_token(expected, before["revision"])
        if source_month != month_id and (source_month not in [_shift_month_id(month_id, delta) for delta in (-1, 1)]
            or not _payload_contains_requested_month(before, month_id) or session.get(MonthlyMenu, month_id) is not None):
            raise menu_revision.RevisionConflict("command target differs from recorded source month")
        functions = {"item": update_item_status, "exceptions": upsert_entry_exceptions, "master": resolve_menu_master_check}
        result = functions[action](source_month, item_id, body, _session=session)
        if result in (None, "not_found", "month_mismatch"):
            raise ValueError("monthly target not found")
        if isinstance(result, str) and result != "updated":
            if result == "conflict":
                raise menu_revision.RevisionConflict("duplicate monthly menu item")
            raise ValueError(result)
        menu_revision.compare_and_advance(session, menu_revision.monthly_scope(source_month), revision)
        if os.getenv("AUDIT_ENABLED", "true").lower() == "true" and (actor or action == "item"):
            actions = {"item": "menu_edit", "exceptions": "menu_entry_exceptions", "master": "menu_master_resolution"}
            session.add(AuditLog(id=f"AUD{uuid4().hex}", actor=actor or "system", action=actions[action],
                                 target=item_id, wek=source_month, metadata_json={"fields": list(body)}))
        session.flush()
        return {**(result if isinstance(result, dict) else {}), "updated": True, "result": result, "snapshot": _canonicalize_resolved_menu_payload(
            _monthly_snapshot_body(session, source_month), month_id, source_month)}



def update_item_status(month_id: str, item_id: str, body: dict, *, _session=None) -> str:
    if _session is None:
        ensure_menu_schema()
    event_fields: list[str] | None = None
    with (nullcontext(_session) if _session is not None else session_scope()) as session:
        item = session.get(MonthlyMenuItem, item_id)
        if not item:
            if item_id.startswith(_REPAIRED_MENU_ITEM_ID_PREFIX):
                entry_id = item_id[len(_REPAIRED_MENU_ITEM_ID_PREFIX) :]
                entry = session.get(MonthlyMenuEntry, entry_id)
                if not entry or entry.monthly_menu_id != month_id:
                    return "not_found"
                name = str(body.get("name") or entry.name or "").strip()
                if not name:
                    return "invalid_name"
                item = MonthlyMenuItem(
                    id=item_id,
                    monthly_menu_id=month_id,
                    name=name,
                    facility_override=_normalize_scope_override(body.get("facility_override", entry.facility_override)),
                    daypart=_coerce_master_field_value("daypart", body.get("daypart", entry.daypart)),
                    category=body.get("category", entry.category),
                    diet_type=normalize_diet_type(body.get("diet_type", entry.diet_type)),
                    master_resolution_mode="month_only",
                )
                session.add(item)
            elif item_id.startswith(_DERIVED_GARNISH_ITEM_ID_PREFIX):
                source_id = item_id[len(_DERIVED_GARNISH_ITEM_ID_PREFIX) :]
                source = session.get(MonthlyMenuItem, source_id) or session.get(MonthlyMenuEntry, source_id)
                if not source or source.monthly_menu_id != month_id:
                    return "not_found"
                _, garnish_name = split_garnish_menu_name(source.name)
                if not garnish_name:
                    return "not_found"
                name = str(body.get("name") or garnish_name).strip()
                if not name:
                    return "invalid_name"
                item = MonthlyMenuItem(
                    id=item_id,
                    monthly_menu_id=month_id,
                    name=name,
                    facility_override=_normalize_scope_override(body.get("facility_override", source.facility_override)),
                    daypart=_coerce_master_field_value("daypart", body.get("daypart", source.daypart)),
                    category=str(body.get("category") or "添え").strip() or "添え",
                    diet_type=normalize_diet_type(body.get("diet_type", source.diet_type)),
                    master_resolution_mode="month_only",
                )
                session.add(item)
            else:
                return "not_found"
        if item.monthly_menu_id != month_id:
            return "month_mismatch"
        keep_monthly_identity_values = bool(
            str(item.daypart or "").strip()
            or str(item.category or "").strip()
            or item_id.startswith((_REPAIRED_MENU_ITEM_ID_PREFIX, _DERIVED_GARNISH_ITEM_ID_PREFIX))
        )
        if "name" in body:
            next_name = str(body.get("name") or "").strip()
            if next_name:
                item.name = next_name
        if "facility_override" in body:
            facility_override = body.get("facility_override")
            if _is_blank_value(facility_override):
                item.facility_override = None
            else:
                item.facility_override = str(facility_override).strip()
        if "diet_type" in body:
            item.diet_type = normalize_diet_type(body.get("diet_type"))
        if "daypart" in body:
            item.daypart = _coerce_master_field_value("daypart", body.get("daypart"))
        if "category" in body:
            item.category = str(body.get("category") or "").strip() or None
        name = (item.name or "").strip()
        if not name:
            return "invalid_name"
        conflict = _find_existing_monthly_item(
            session,
            month_id,
            name,
            item.facility_override,
            daypart=item.daypart,
            category=item.category,
            diet_type=item.diet_type,
            exclude_id=item.id,
        )
        if conflict:
            return "conflict"

        master_patch = _extract_master_patch(body, allow_null=True)
        master = _ensure_menu_master(session, name, item.menu_master_id)
        if master:
            item.menu_master_id = master.id
        _upsert_menu_master(session, item, master_patch, master)
        if keep_monthly_identity_values:
            item.master_resolution_mode = "month_only"
            for field, value in master_patch.items():
                setattr(item, field, value)
        else:
            item.master_resolution_mode = None
            for field in _MASTER_FIELDS:
                if field in ("daypart", "category"):
                    continue
                setattr(item, field, None)
        logger.info("Menu item updated", month_id=month_id, item_id=item_id)
        event_fields = list(body.keys())
    if _session is None:
        record_event("menu_edit", actor="system", target=item_id, wek=month_id,
            metadata={"fields": event_fields or []})
    return "updated"



def update_item(month_id: str, item_id: str, body: dict) -> bool:
    return update_item_status(month_id, item_id, body) == "updated"



def _upsert_menu_master(
    session,
    item: MonthlyMenuItem,
    master_patch: dict | None = None,
    master: MenuMaster | None = None,
) -> None:
    resolved_master = master or _ensure_menu_master(session, item.name, item.menu_master_id)
    if not resolved_master:
        return
    item.menu_master_id = resolved_master.id
    if not master_patch:
        return
    facility_id = (item.facility_override or "").strip()
    if not facility_id:
        _apply_master_patch(resolved_master, master_patch)
    else:
        override = _get_or_create_menu_override(session, resolved_master.id, facility_id)
        _apply_master_patch(override, master_patch)



def _find_existing_monthly_item(
    session,
    month_id: str,
    name: str,
    facility_override: str | None,
    *,
    daypart: str | None = None,
    category: str | None = None,
    diet_type: str | None = None,
    exclude_id: str | None = None,
) -> MonthlyMenuItem | None:
    normalized_diet = normalize_diet_type(diet_type)
    # Nonempty inputs discarded by normalization are not unresolved identities.
    if normalized_diet is None and diet_type is not None and str(diet_type).strip():
        return None
    query = select(MonthlyMenuItem).where(MonthlyMenuItem.monthly_menu_id == month_id).where(MonthlyMenuItem.name == name)
    scope = (facility_override or "").strip()
    if not scope:
        query = query.where(
            or_(
                MonthlyMenuItem.facility_override.is_(None),
                MonthlyMenuItem.facility_override == "",
            )
        )
    else:
        query = query.where(MonthlyMenuItem.facility_override == scope)
    normalized_daypart = str(_coerce_master_field_value("daypart", daypart) or "").strip()
    if normalized_daypart:
        query = query.where(MonthlyMenuItem.daypart == normalized_daypart)
    else:
        query = query.where(or_(MonthlyMenuItem.daypart.is_(None), MonthlyMenuItem.daypart == ""))
    normalized_category = str(category or "").strip()
    if normalized_category:
        query = query.where(MonthlyMenuItem.category == normalized_category)
    else:
        query = query.where(or_(MonthlyMenuItem.category.is_(None), MonthlyMenuItem.category == ""))
    if normalized_diet is None:
        query = query.where(or_(MonthlyMenuItem.diet_type.is_(None), MonthlyMenuItem.diet_type == ""))
    else:
        query = query.where(_monthly_item_diet_filter(MonthlyMenuItem.diet_type, normalized_diet))
    if exclude_id:
        query = query.where(MonthlyMenuItem.id != exclude_id)
    matches = session.execute(query).scalars().all()
    if len(matches) > 1:
        raise ValueError("monthly_menu_item_identity_ambiguous")
    return matches[0] if matches else None



def create_item_stub(month_id: str, name: str):
    ensure_menu_schema()
    normalized_name = str(name or "").strip()
    if not normalized_name:
        raise ValueError("name is required")
    with session_scope() as session:
        existing = _find_existing_monthly_item(session, month_id, normalized_name, None)
        if existing:
            return serialize_item(existing)
        item_id = f"MMI{uuid4().hex[:6]}"
        master = _ensure_menu_master(session, normalized_name)
        item = MonthlyMenuItem(
            id=item_id,
            monthly_menu_id=month_id,
            menu_master_id=master.id if master else None,
            name=normalized_name,
        )
        session.add(item)
        session.flush()
        session.refresh(item)
        return serialize_item(item)



def _normalize_exception_facility_ids(
    session,
    values: object,
    *,
    fallback_scope: str | None = None,
) -> list[str]:
    raw_values: list[str] = []
    if isinstance(values, list):
        raw_values = [str(value or "").strip() for value in values if str(value or "").strip()]
    elif isinstance(values, str):
        raw_values = [part.strip() for part in re.split(r"[,\n\r\t ]+", values) if part.strip()]
    fallback = str(fallback_scope or "").strip()
    if not raw_values and fallback:
        if fallback.upper().startswith(_MENU_OVERRIDE_TAG_PREFIX):
            raise ValueError("tag scoped entries cannot be edited with direct facility overrides")
        raw_values = [fallback]
    seen: set[str] = set()
    normalized: list[str] = []
    for value in raw_values:
        if not value or value in seen:
            continue
        seen.add(value)
        normalized.append(value)
    if not normalized:
        raise ValueError("facility_ids is required")
    facilities = (
        session.execute(select(Facility.id).where(Facility.id.in_(normalized)))
        .scalars()
        .all()
    )
    found = {str(item or "").strip() for item in facilities if str(item or "").strip()}
    missing = [facility_id for facility_id in normalized if facility_id not in found]
    if missing:
        raise ValueError(f"unknown facilities: {', '.join(missing)}")
    return normalized



def _find_existing_monthly_entry(
    session,
    *,
    month_id: str,
    menu_date: date,
    daypart: str,
    slot_index: int | None,
    facility_override: str | None,
    diet_type: str | None,
) -> MonthlyMenuEntry | None:
    if not normalize_diet_type(diet_type):
        return None
    query = (
        select(MonthlyMenuEntry)
        .where(MonthlyMenuEntry.monthly_menu_id == month_id)
        .where(MonthlyMenuEntry.menu_date == menu_date)
    )
    normalized_daypart = str(_coerce_master_field_value("daypart", daypart) or "").strip()
    if normalized_daypart:
        query = query.where(MonthlyMenuEntry.daypart == normalized_daypart)
    else:
        query = query.where(or_(MonthlyMenuEntry.daypart.is_(None), MonthlyMenuEntry.daypart == ""))
    if slot_index is None:
        query = query.where(MonthlyMenuEntry.slot_index.is_(None))
    else:
        query = query.where(MonthlyMenuEntry.slot_index == slot_index)
    scope = (facility_override or "").strip()
    if not scope:
        query = query.where(
            or_(
                MonthlyMenuEntry.facility_override.is_(None),
                MonthlyMenuEntry.facility_override == "",
            )
        )
    else:
        query = query.where(MonthlyMenuEntry.facility_override == scope)
    query = query.where(_monthly_entry_diet_filter(MonthlyMenuEntry.diet_type, diet_type))
    matches = session.execute(query).scalars().all()
    if len(matches) > 1:
        raise ValueError("monthly_menu_entry_identity_ambiguous")
    return matches[0] if matches else None



def _find_best_monthly_item_for_entry(
    session,
    *,
    month_id: str,
    name: str,
    facility_override: str | None,
    diet_type: str | None,
    daypart: str | None = None,
    category: str | None = None,
) -> MonthlyMenuItem | None:
    if not normalize_diet_type(diet_type):
        return None
    return _find_existing_monthly_item(
        session,
        month_id,
        name,
        facility_override,
        daypart=daypart,
        category=category,
        diet_type=diet_type,
    )



def _count_monthly_entry_refs(
    session,
    *,
    month_id: str,
    name: str,
    facility_override: str | None,
    diet_type: str | None = None,
    daypart: str | None = None,
    category: str | None = None,
    exclude_entry_id: str | None = None,
) -> int:
    query = (
        select(MonthlyMenuEntry)
        .where(MonthlyMenuEntry.monthly_menu_id == month_id)
        .where(MonthlyMenuEntry.name == name)
    )
    scope = (facility_override or "").strip()
    if not scope:
        query = query.where(
            or_(
                MonthlyMenuEntry.facility_override.is_(None),
                MonthlyMenuEntry.facility_override == "",
            )
        )
    else:
        query = query.where(MonthlyMenuEntry.facility_override == scope)
    if diet_type is not None:
        query = query.where(_monthly_entry_diet_filter(MonthlyMenuEntry.diet_type, diet_type))
    normalized_daypart = str(_coerce_master_field_value("daypart", daypart) or "").strip()
    if normalized_daypart:
        query = query.where(MonthlyMenuEntry.daypart == normalized_daypart)
    normalized_category = str(category or "").strip()
    if normalized_category:
        query = query.where(MonthlyMenuEntry.category == normalized_category)
    if exclude_entry_id:
        query = query.where(MonthlyMenuEntry.id != exclude_entry_id)
    return int(session.execute(select(func.count()).select_from(query.subquery())).scalar_one())



def upsert_entry_exceptions(month_id: str, entry_id: str, body: dict, *, _session=None) -> dict | None:
    if _session is None:
        ensure_menu_schema()
    with (nullcontext(_session) if _session is not None else session_scope()) as session:
        entry = session.get(MonthlyMenuEntry, entry_id)
        if not entry or entry.monthly_menu_id != month_id:
            return None

        source_scope = str(entry.facility_override or "").strip() or None
        facility_ids = _normalize_exception_facility_ids(
            session,
            body.get("facility_ids"),
            fallback_scope=source_scope,
        )

        source_item = _find_best_monthly_item_for_entry(
            session,
            month_id=month_id,
            name=str(entry.name or "").strip(),
            facility_override=source_scope,
            diet_type=str(entry.diet_type or "").strip() or None,
            daypart=str(entry.daypart or "").strip() or None,
            category=str(entry.category or "").strip() or None,
        )
        name = str(body.get("name") or entry.name or "").strip()
        if not name:
            raise ValueError("name is required")
        category = _coerce_master_field_value(
            "category",
            body["category"] if "category" in body else entry.category or getattr(source_item, "category", None),
        )
        if category is _INVALID_PATCH_VALUE:
            raise ValueError("invalid category")
        diet_type = normalize_diet_type(
            body["diet_type"] if "diet_type" in body else entry.diet_type or getattr(source_item, "diet_type", None)
        )
        unit_type = _normalize_menu_unit_type(
            body["unit_type"] if "unit_type" in body else getattr(source_item, "unit_type", None)
        )
        qty_per_serving = _coerce_float(
            body["qty_per_serving"] if "qty_per_serving" in body else getattr(source_item, "qty_per_serving", None)
        )
        bag_max_qty = _coerce_float(
            body["bag_max_qty"] if "bag_max_qty" in body else getattr(source_item, "bag_max_qty", None)
        )
        bag_max_unit = _normalize_menu_unit_type(
            body["bag_max_unit"] if "bag_max_unit" in body else getattr(source_item, "bag_max_unit", None)
        )
        temp_type = _normalize_temp_type(
            body["temp_type"] if "temp_type" in body else getattr(source_item, "temp_type", None)
        )
        resolved_daypart = _coerce_master_field_value(
            "daypart",
            entry.daypart or getattr(source_item, "daypart", None),
        )
        if resolved_daypart is _INVALID_PATCH_VALUE:
            resolved_daypart = str(entry.daypart or "").strip() or None
        seed_fields = {
            "unit_type": unit_type,
            "qty_per_serving": qty_per_serving,
            "temp_type": temp_type,
            "daypart": resolved_daypart,
            "category": category,
            "bag_max_qty": bag_max_qty,
            "bag_max_unit": bag_max_unit,
        }

        updated_entries: list[dict] = []
        updated_items: list[dict] = []
        for facility_id in facility_ids:
            scoped_entry = _find_existing_monthly_entry(
                session,
                month_id=month_id,
                menu_date=entry.menu_date,
                daypart=str(entry.daypart or ""),
                slot_index=entry.slot_index,
                facility_override=facility_id,
                diet_type=diet_type,
            )
            previous_name = str(scoped_entry.name or "").strip() if scoped_entry else ""
            if scoped_entry is None:
                scoped_entry = MonthlyMenuEntry(
                    id=f"MME{uuid4().hex[:8]}",
                    monthly_menu_id=month_id,
                    menu_date=entry.menu_date,
                    daypart=str(entry.daypart or ""),
                    slot_index=entry.slot_index,
                    facility_override=facility_id,
                    name=name,
                    category=category if isinstance(category, str) else None,
                    diet_type=diet_type,
                )
                session.add(scoped_entry)
            else:
                scoped_entry.name = name
                scoped_entry.category = category if isinstance(category, str) else None
                scoped_entry.diet_type = diet_type

            scoped_item = _find_existing_monthly_item(
                session,
                month_id,
                name,
                facility_id,
                daypart=resolved_daypart if isinstance(resolved_daypart, str) else None,
                category=category if isinstance(category, str) else None,
                diet_type=diet_type,
            )
            if scoped_item is None and previous_name and previous_name != name:
                reusable_item = _find_existing_monthly_item(
                    session,
                    month_id,
                    previous_name,
                    facility_id,
                    daypart=resolved_daypart if isinstance(resolved_daypart, str) else None,
                    category=category if isinstance(category, str) else None,
                    diet_type=diet_type,
                )
                if reusable_item is not None and _count_monthly_entry_refs(
                    session,
                    month_id=month_id,
                    name=previous_name,
                    facility_override=facility_id,
                    diet_type=diet_type,
                    daypart=resolved_daypart if isinstance(resolved_daypart, str) else None,
                    category=category if isinstance(category, str) else None,
                    exclude_entry_id=scoped_entry.id,
                ) == 0:
                    scoped_item = reusable_item
            if scoped_item is None:
                scoped_item = MonthlyMenuItem(
                    id=f"MMI{uuid4().hex[:8]}",
                    monthly_menu_id=month_id,
                    facility_override=facility_id,
                    name=name,
                )
                session.add(scoped_item)
            resolved_master = _ensure_menu_master(
                session,
                name,
                menu_master_id=scoped_item.menu_master_id or getattr(source_item, "menu_master_id", None),
                seed_fields=seed_fields,
            )
            scoped_item.name = name
            scoped_item.facility_override = facility_id
            scoped_item.menu_master_id = resolved_master.id if resolved_master else None
            scoped_item.master_resolution_mode = "month_only"
            scoped_item.unit_type = unit_type
            scoped_item.qty_per_serving = qty_per_serving
            scoped_item.temp_type = temp_type
            scoped_item.daypart = resolved_daypart if isinstance(resolved_daypart, str) else None
            scoped_item.category = category if isinstance(category, str) else None
            scoped_item.diet_type = diet_type
            scoped_item.bag_max_qty = bag_max_qty
            scoped_item.bag_max_unit = bag_max_unit

            if previous_name and previous_name != name:
                previous_item = _find_existing_monthly_item(
                    session,
                    month_id,
                    previous_name,
                    facility_id,
                    daypart=resolved_daypart if isinstance(resolved_daypart, str) else None,
                    category=category if isinstance(category, str) else None,
                    diet_type=diet_type,
                )
                if previous_item is not None and _count_monthly_entry_refs(
                    session,
                    month_id=month_id,
                    name=previous_name,
                    facility_override=facility_id,
                    diet_type=diet_type,
                    daypart=resolved_daypart if isinstance(resolved_daypart, str) else None,
                    category=category if isinstance(category, str) else None,
                    exclude_entry_id=scoped_entry.id,
                ) == 0:
                    session.delete(previous_item)

            updated_entries.append(serialize_entry(scoped_entry))
            updated_items.append(serialize_item(scoped_item))

        logger.info(
            "Monthly menu entry exceptions upserted",
            month_id=month_id,
            entry_id=entry_id,
            facility_ids=facility_ids,
        )
        return {
            "updated": True,
            "entry_id": entry_id,
            "facility_ids": facility_ids,
            "entries": updated_entries,
            "items": _merge_master_defaults(updated_items, facility_ids[0] if len(facility_ids) == 1 else None),
        }



def _shift_month_id(month_id: str, delta: int) -> str | None:
    normalized = _normalize_month_id(month_id)
    if not normalized:
        return None
    year = int(normalized[:4])
    month = int(normalized[5:7])
    index = year * 12 + (month - 1) + delta
    shifted_year = index // 12
    shifted_month = (index % 12) + 1
    return f"{shifted_year:04d}-{shifted_month:02d}"



def _payload_contains_requested_month(payload: dict | None, month_id: str) -> bool:
    normalized = _normalize_month_id(month_id)
    if not normalized or not isinstance(payload, dict):
        return False
    entries = payload.get("entries")
    if not isinstance(entries, list):
        return False
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        menu_date = entry.get("menu_date")
        if not menu_date:
            continue
        try:
            parsed = date.fromisoformat(str(menu_date))
        except Exception:
            continue
        if f"{parsed.year:04d}-{parsed.month:02d}" == normalized:
            return True
    return False



def _canonicalize_resolved_menu_payload(
    payload: dict | None,
    requested_month_id: str,
    resolved_month_id: str,
) -> dict | None:
    if not isinstance(payload, dict):
        return payload
    requested = _normalize_month_id(requested_month_id)
    resolved = _normalize_month_id(resolved_month_id)
    if not requested or not resolved or requested == resolved:
        return payload

    normalized_payload = dict(payload)

    menu_payload = payload.get("menu")
    if isinstance(menu_payload, dict):
        rewritten_menu = dict(menu_payload)
        rewritten_menu["id"] = requested
        rewritten_menu["requested_month_id"] = requested
        rewritten_menu["source_month_id"] = resolved
        normalized_payload["menu"] = rewritten_menu

    def _rewrite_month_id(rows: object) -> object:
        if not isinstance(rows, list):
            return rows
        rewritten_rows: list[object] = []
        for row in rows:
            if not isinstance(row, dict):
                rewritten_rows.append(row)
                continue
            updated = dict(row)
            if "month_id" in updated:
                updated["month_id"] = requested
            updated["requested_month_id"] = requested
            updated["source_month_id"] = resolved
            rewritten_rows.append(updated)
        return rewritten_rows

    normalized_payload["items"] = _rewrite_month_id(payload.get("items"))
    normalized_payload["entries"] = _rewrite_month_id(payload.get("entries"))
    if "master_checks" in payload:
        normalized_payload["master_checks"] = _rewrite_month_id(payload.get("master_checks"))
    return normalized_payload



def _upsert_derived_garnish_monthly_item(
    session,
    *,
    month_id: str,
    item_id: str,
    garnish_name: str,
    source,
    menu_master_id: str | None = None,
    master_resolution_mode: str | None = None,
    item_patch: dict | None = None,
) -> MonthlyMenuItem:
    facility_override = _normalize_scope_override(getattr(source, "facility_override", None))
    daypart = _coerce_master_field_value("daypart", getattr(source, "daypart", None))
    category = str((item_patch or {}).get("category") or "添え").strip() or "添え"
    diet_type = normalize_diet_type(getattr(source, "diet_type", None))
    target_item = session.get(MonthlyMenuItem, item_id)
    if target_item is None or target_item.monthly_menu_id != month_id:
        target_item = _find_existing_monthly_item(
            session,
            month_id,
            garnish_name,
            facility_override,
            daypart=daypart,
            category=category,
            diet_type=diet_type,
        )
    if target_item is None:
        target_item = MonthlyMenuItem(
            id=item_id,
            monthly_menu_id=month_id,
            name=garnish_name,
            facility_override=facility_override,
            daypart=daypart,
            category=category,
            diet_type=diet_type,
        )
        session.add(target_item)
    if item_patch:
        _apply_monthly_item_patch_in_session(target_item, item_patch)
    target_item.menu_master_id = menu_master_id
    target_item.master_resolution_mode = master_resolution_mode
    return target_item



def resolve_menu_master_check(month_id: str, item_id: str, body: dict, *, _session=None) -> dict | None:
    if _session is None:
        ensure_menu_schema()
    with (nullcontext(_session) if _session is not None else session_scope()) as session:
        item = session.get(MonthlyMenuItem, item_id)
        if (not item or item.monthly_menu_id != month_id) and item_id.startswith(_DERIVED_GARNISH_ITEM_ID_PREFIX):
            source_id = item_id[len(_DERIVED_GARNISH_ITEM_ID_PREFIX) :]
            source = session.get(MonthlyMenuItem, source_id) or session.get(MonthlyMenuEntry, source_id)
            if not source or source.monthly_menu_id != month_id:
                return None
            _, garnish_name = split_garnish_menu_name(source.name)
            if not garnish_name:
                return None
            action = str(body.get("action") or "").strip().lower()
            lookup_norms = {_normalize_menu_name(candidate) for candidate in garnish_master_lookup_names(garnish_name)}
            seed_patch = {
                "daypart": _coerce_master_field_value("daypart", getattr(source, "daypart", None)),
                "category": "添え",
                "temp_type": _infer_temp_type(garnish_name),
            }
            if action == "existing":
                menu_master_id = str(body.get("menu_master_id") or "").strip()
                master = session.get(MenuMaster, menu_master_id) if menu_master_id else None
                if not master:
                    raise ValueError("menu master not found")
                if not is_resolved_quantity(master.qty_per_serving) or _normalize_menu_unit_type(master.unit_type) not in {"g", "cut", "count"}:
                    raise ValueError("unit_type and qty_per_serving are required")
                if _bagging_settings_missing(serialize_menu_master(master)):
                    raise ValueError("bag_max_qty and bag_max_unit are required for bagging units")
                if master.normalized_name not in lookup_norms:
                    _upsert_derived_garnish_monthly_item(
                        session,
                        month_id=month_id,
                        item_id=item_id,
                        garnish_name=garnish_name,
                        source=source,
                        menu_master_id=master.id,
                        master_resolution_mode=None,
                    )
                return {"resolved": True, "mode": "existing", "menu_master_id": master.id}
            if action == "create":
                create_name = str(body.get("name") or garnish_name).strip()
                create_patch = dict(seed_patch)
                create_patch.update(_extract_master_patch(body, _MASTER_FIELDS))
                if _is_blank_value(create_patch.get("category")):
                    create_patch["category"] = "添え"
                if _is_blank_value(create_name):
                    raise ValueError("name is required")
                if _is_blank_value(create_patch.get("unit_type")) or not is_resolved_quantity(create_patch.get("qty_per_serving")):
                    raise ValueError("unit_type and qty_per_serving are required")
                if _bagging_settings_missing(create_patch):
                    raise ValueError("bag_max_qty and bag_max_unit are required for bagging units")
                master = _get_or_create_menu_master_without_rename(session, create_name, seed_fields=create_patch)
                if not master:
                    raise ValueError("failed to create menu master")
                _update_menu_master_in_session(session, master, {**create_patch, "name": create_name})
                if master.normalized_name not in lookup_norms:
                    _upsert_derived_garnish_monthly_item(
                        session,
                        month_id=month_id,
                        item_id=item_id,
                        garnish_name=garnish_name,
                        source=source,
                        menu_master_id=master.id,
                        master_resolution_mode=None,
                    )
                return {"resolved": True, "mode": "create", "menu_master_id": master.id}
            if action == "update":
                menu_master_id = str(body.get("menu_master_id") or "").strip()
                master = session.get(MenuMaster, menu_master_id) if menu_master_id else None
                if master is None:
                    for lookup_name in garnish_master_lookup_names(garnish_name):
                        master = _find_menu_master_by_normalized(session, _normalize_menu_name(lookup_name))
                        if master is not None:
                            break
                if not master:
                    raise ValueError("menu master not found")
                update_body = _build_menu_master_update_body(garnish_name, seed_patch, master)
                update_body.update(_extract_master_patch(body, _MASTER_FIELDS))
                if "name" in body and not _is_blank_value(body.get("name")):
                    update_body["name"] = str(body.get("name") or "").strip()
                merged_for_validation = serialize_menu_master(master)
                merged_for_validation.update(update_body)
                if (
                    _normalize_menu_unit_type(merged_for_validation.get("unit_type")) not in {"g", "cut", "count"}
                    or not is_resolved_quantity(merged_for_validation.get("qty_per_serving"))
                ):
                    raise ValueError("unit_type and qty_per_serving are required")
                if _bagging_settings_missing(merged_for_validation):
                    raise ValueError("bag_max_qty and bag_max_unit are required for bagging units")
                _update_menu_master_in_session(session, master, update_body)
                if master.normalized_name not in lookup_norms:
                    _upsert_derived_garnish_monthly_item(
                        session,
                        month_id=month_id,
                        item_id=item_id,
                        garnish_name=garnish_name,
                        source=source,
                        menu_master_id=master.id,
                        master_resolution_mode=None,
                    )
                return {"resolved": True, "mode": "update", "menu_master_id": master.id}
            if action == "month_only":
                item_patch = dict(seed_patch)
                item_patch.update(_extract_master_patch(body, _MASTER_FIELDS, allow_null=True))
                if _is_blank_value(item_patch.get("category")):
                    item_patch["category"] = "添え"
                if (
                    _normalize_menu_unit_type(item_patch.get("unit_type")) not in {"g", "cut", "count"}
                    or not is_resolved_quantity(item_patch.get("qty_per_serving"))
                ):
                    raise ValueError("unit_type and qty_per_serving are required")
                if _bagging_settings_missing(item_patch):
                    raise ValueError("bag_max_qty and bag_max_unit are required for bagging units")
                target_item = _upsert_derived_garnish_monthly_item(
                    session,
                    month_id=month_id,
                    item_id=item_id,
                    garnish_name=garnish_name,
                    source=source,
                    menu_master_id=None,
                    master_resolution_mode="month_only",
                    item_patch=item_patch,
                )
                return {
                    "resolved": True,
                    "mode": "month_only",
                    "menu_master_id": target_item.menu_master_id,
                }
            raise ValueError("unknown action")
        if not item or item.monthly_menu_id != month_id:
            return None
        entries = (
            session.query(MonthlyMenuEntry)
            .filter(MonthlyMenuEntry.monthly_menu_id == month_id)
            .order_by(MonthlyMenuEntry.menu_date, MonthlyMenuEntry.daypart, MonthlyMenuEntry.slot_index)
            .all()
        )
        patch = _derive_monthly_item_patch(item, entries)
        action = str(body.get("action") or "").strip().lower()
        if action == "existing":
            menu_master_id = str(body.get("menu_master_id") or "").strip()
            master = session.get(MenuMaster, menu_master_id) if menu_master_id else None
            if not master:
                raise ValueError("menu master not found")
            item.menu_master_id = master.id
            item.master_resolution_mode = None
            return {"resolved": True, "mode": "existing", "menu_master_id": master.id}
        if action == "create":
            create_name = str(body.get("name") or item.name or "").strip()
            create_patch = dict(patch)
            create_patch.update(
                _extract_master_patch(
                    body,
                    _MASTER_FIELDS,
                )
            )
            if _is_blank_value(create_name):
                raise ValueError("name is required")
            if _is_blank_value(create_patch.get("unit_type")) or create_patch.get("qty_per_serving") is None:
                raise ValueError("unit_type and qty_per_serving are required")
            if _bagging_settings_missing(create_patch):
                raise ValueError("bag_max_qty and bag_max_unit are required for bagging units")
            master = _get_or_create_menu_master_without_rename(session, create_name, seed_fields=create_patch)
            if not master:
                raise ValueError("failed to create menu master")
            item.menu_master_id = master.id
            item.master_resolution_mode = None
            return {"resolved": True, "mode": "create", "menu_master_id": master.id}
        if action == "update":
            menu_master_id = str(body.get("menu_master_id") or item.menu_master_id or "").strip()
            master = session.get(MenuMaster, menu_master_id) if menu_master_id else None
            if master is None:
                master = _find_menu_master_by_normalized(session, _normalize_menu_name(item.name or ""))
            if not master:
                raise ValueError("menu master not found")
            update_body = _build_menu_master_update_body(item.name or "", patch, master)
            update_body.update(
                _extract_master_patch(
                    body,
                    _MASTER_FIELDS,
                )
            )
            if "name" in body and not _is_blank_value(body.get("name")):
                update_body["name"] = str(body.get("name") or "").strip()
            merged_for_validation = serialize_menu_master(master)
            merged_for_validation.update(update_body)
            if _bagging_settings_missing(merged_for_validation):
                raise ValueError("bag_max_qty and bag_max_unit are required for bagging units")
            _update_menu_master_in_session(session, master, update_body)
            item.menu_master_id = master.id
            item.master_resolution_mode = None
            return {"resolved": True, "mode": "update", "menu_master_id": master.id}
        if action == "month_only":
            menu_master_id = str(body.get("menu_master_id") or item.menu_master_id or "").strip()
            master = session.get(MenuMaster, menu_master_id) if menu_master_id else None
            if master is None:
                master = _find_menu_master_by_normalized(session, _normalize_menu_name(item.name or ""))
            item_patch = dict(patch)
            item_patch.update(
                _extract_master_patch(
                    body,
                    _MASTER_FIELDS,
                    allow_null=True,
                )
            )
            if _is_blank_value(item_patch.get("qty_per_serving")):
                fallback_qty = patch.get("qty_per_serving")
                if _is_blank_value(fallback_qty) and master is not None:
                    fallback_qty = getattr(master, "qty_per_serving", None)
                if not _is_blank_value(fallback_qty):
                    item_patch["qty_per_serving"] = fallback_qty
            if _bagging_settings_missing(item_patch):
                raise ValueError("bag_max_qty and bag_max_unit are required for bagging units")
            _apply_monthly_item_patch_in_session(item, item_patch)
            item.master_resolution_mode = "month_only"
            return {
                "resolved": True,
                "mode": "month_only",
                "menu_master_id": item.menu_master_id,
            }
        if action == "category_only":
            menu_master_id = str(body.get("menu_master_id") or item.menu_master_id or "").strip()
            master = session.get(MenuMaster, menu_master_id) if menu_master_id else None
            if master is None:
                master = _find_menu_master_by_normalized(session, _normalize_menu_name(item.name or ""))
            if not master:
                raise ValueError("menu master not found")
            category = body.get("category")
            if _is_blank_value(category):
                category = patch.get("category")
            if _is_blank_value(category):
                raise ValueError("category is required")
            _update_menu_master_in_session(session, master, {"category": category})
            item.menu_master_id = master.id
            item.master_resolution_mode = None
            return {"resolved": True, "mode": "category_only", "menu_master_id": master.id}
        raise ValueError("unknown action")
