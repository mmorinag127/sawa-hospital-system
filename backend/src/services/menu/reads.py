"""Reads implementation for menu_service."""
from .state import AuditLog

from . import state as state
from .state import (
    MenuFacilityOverride,
    MenuMaster,
    MonthlyMenu,
    MonthlyMenuEntry,
    MonthlyMenuItem,
    _REPAIRED_MENU_ITEM_ID_PREFIX,
    func,
    inspect,
    normalize_diet_type,
    or_,
    select,
)
from .identity import (
    _coerce_master_field_value,
    _is_blank_value,
    _menu_entry_sort_key,
    _monthly_entry_override_key,
    _monthly_item_identity_key_from_entry,
    _monthly_item_identity_key_from_item,
    _monthly_item_identity_key_from_payload,
    _normalize_menu_payload_items,
    _normalize_menu_unit_type,
)
from .schema import (
    ensure_menu_schema,
)
from .parsing import (
    _resolve_override_scope_ids,
)
from .master_resolution import (
    _build_menu_master_checks,
    _menu_read_session,
    is_resolved_quantity,
    serialize_item,
)
from .imports import (
    _format_menu_upload_display,
    _get_latest_menu_upload_log,
    _latest_unscoped_uploads,
    serialize_entry,
    serialize_menu,
)


def _serialize_synthetic_menu(month_id: str, latest_upload_log: AuditLog | None = None) -> dict:
    uploaded_at = latest_upload_log.created_at.isoformat() if latest_upload_log and latest_upload_log.created_at else None
    display_name = _format_menu_upload_display(latest_upload_log.created_at if latest_upload_log else None) or month_id
    return {
        "id": month_id,
        "filename": None,
        "month_start": None,
        "display_name": display_name,
        "uploaded_at": uploaded_at,
    }



def _get_menu_for_facility_direct(month_id: str, facility_id: str | None, *, allow_unresolved: bool = False, session=None) -> dict | None:
    if session is None:
        ensure_menu_schema()
    with (_menu_read_session(session) if session is not None else _menu_read_session()) as session:
        menu = session.get(MonthlyMenu, month_id)
        latest_upload_log = _get_latest_menu_upload_log(session, month_id)
        menu_payload = (
            serialize_menu(menu, latest_upload_log)
            if menu
            else _serialize_synthetic_menu(month_id, latest_upload_log)
        )
        items = _read_items_for_facility(session, month_id, facility_id, allow_unresolved=allow_unresolved)
        entries = _read_entries_for_facility(session, month_id, facility_id)
        if not menu and not items and not entries:
            return None
        return {"menu": menu_payload, "items": items, "entries": entries}



class MenuReadUnresolved(ValueError):
    """A downstream consumer cannot use unresolved operator-facing menu items."""
    code = "menu_amount_unresolved"

    def __init__(self, items: list[dict]):
        self.items = items
        super().__init__("monthly menu quantity or unit requires explicit operator resolution")



def _unresolved_menu_fields(item: dict) -> list[str]:
    fields = []
    if not normalize_diet_type(item.get("diet_type")):
        fields.append("diet_type")
    if not is_resolved_quantity(item.get("qty_per_serving")):
        fields.append("qty_per_serving")
    if _normalize_menu_unit_type(item.get("unit_type")) not in {"g", "cut", "count"}:
        fields.append("unit_type")
    return fields



def require_resolved_menu_items(items: list[dict]) -> None:
    unresolved = [
        item
        for item in items
        if item.get("confirmation_required")
        or item.get("ambiguity")
        or _unresolved_menu_fields(item)
    ]
    if unresolved:
        raise MenuReadUnresolved(unresolved)



def _unmatched_monthly_entries(items, entries, facility_id=None):
    keys = {_monthly_item_identity_key_from_item(item) for item in items}
    for entry in entries:
        key = _monthly_item_identity_key_from_entry(entry)
        # Facility selection already chose the authoritative scope for each identity.
        matched = key in keys or (facility_id and any(candidate[:4] == key[:4] for candidate in keys))
        generic_key = (key[0], "", "", key[3], key[4])
        if matched or (not key[2] and generic_key in keys):
            continue
        keys.add(key)
        yield entry



def _readonly_monthly_items(session, month_id, items, entries, facility_id=None):
    payloads = [serialize_item(item) for item in items]
    for entry in _unmatched_monthly_entries(items, entries, facility_id):
        payloads.append({
            "id": f"{_REPAIRED_MENU_ITEM_ID_PREFIX}{entry.id}",
            "month_id": month_id, "menu_master_id": None, "name": entry.name,
            "unit_type": None, "qty_per_serving": None, "temp_type": None,
            "daypart": _coerce_master_field_value("daypart", entry.daypart),
            "category": entry.category, "diet_type": normalize_diet_type(entry.diet_type),
            "facility_override": entry.facility_override, "master_resolution_mode": "month_only",
            "bag_max_qty": None, "bag_max_unit": None,
        })
    scope_ids = _resolve_override_scope_ids(session, facility_id) if facility_id else []
    scopes_by_facility = {}
    for payload in payloads:
        scope = payload.get("facility_override")
        if not facility_id and scope not in scopes_by_facility:
            scopes_by_facility[scope] = _resolve_override_scope_ids(session, scope)
    master_ids = {payload["menu_master_id"] for payload in payloads if payload.get("menu_master_id")}
    masters = {}
    missing_master_ids = set()
    mapper = inspect(MenuMaster)
    for master_id in master_ids:
        master = session.identity_map.get(mapper.identity_key_from_primary_key((master_id,)))
        if master is not None and not inspect(master).expired:
            masters[master_id] = master
        else:
            missing_master_ids.add(master_id)
    if missing_master_ids:
        masters.update({row.id: row for row in session.query(MenuMaster).filter(
            MenuMaster.id.in_(missing_master_ids),
        ).all()})
    all_scope_ids = set(scope_ids)
    for resolved in scopes_by_facility.values():
        all_scope_ids.update(resolved)
    overrides_by_master = {}
    if masters and all_scope_ids:
        for db_master_id, db_facility_id, row in session.query(
            MenuFacilityOverride.menu_master_id,
            MenuFacilityOverride.facility_id,
            MenuFacilityOverride,
        ).filter(
            MenuFacilityOverride.menu_master_id.in_(masters),
            MenuFacilityOverride.facility_id.in_(all_scope_ids),
        ).all():
            # SQL membership is distinct from unflushed ORM attribute values.
            overrides_by_master.setdefault(db_master_id, []).append((db_facility_id, row))
    for payload in payloads:
        payload_scope_ids = scope_ids if facility_id else scopes_by_facility[payload.get("facility_override")]
        missing = []
        master_id = payload.get("menu_master_id")
        if master_id:
            master = masters.get(master_id)
            if master is None:
                missing.append("menu_master_id")
            else:
                overrides = [row for db_facility_id, row in overrides_by_master.get(master_id, [])
                             if db_facility_id in payload_scope_ids]
                candidates = []
                if overrides:
                    best = min(payload_scope_ids.index(row.facility_id) for row in overrides)
                    candidates = [row for row in overrides if payload_scope_ids.index(row.facility_id) == best]
                if len(candidates) > 1:
                    missing.append("ambiguous_master_override")
                else:
                    override = candidates[0] if candidates else None
                    for field in ("qty_per_serving", "unit_type", "temp_type", "bag_max_qty", "bag_max_unit", "condiments"):
                        value = getattr(override, field, None)
                        inherited = facility_id and _is_blank_value(payload.get("facility_override"))
                        if not _is_blank_value(payload.get(field)) and not (inherited and not _is_blank_value(value)):
                            continue
                        if _is_blank_value(value):
                            value = getattr(master, field, None)
                        if not _is_blank_value(value):
                            payload[field] = value
        missing.extend(_unresolved_menu_fields(payload))
        if missing:
            payload["confirmation_required"] = True
            payload["unresolved_fields"] = missing
    return payloads



def _ambiguous_menu_item_payload(item: MonthlyMenuItem, candidate_ids: list[str]) -> dict:
    """Expose an unresolved projection without choosing an arbitrary duplicate."""
    payload = {
        "id": None,
        "month_id": item.monthly_menu_id,
        "menu_master_id": None,
        "name": item.name,
        "unit_type": None,
        "qty_per_serving": None,
        "temp_type": None,
        "daypart": _coerce_master_field_value("daypart", item.daypart),
        "category": item.category,
        "diet_type": normalize_diet_type(getattr(item, "diet_type", None)),
        "facility_override": None,
        "master_resolution_mode": None,
        "bag_max_qty": None,
        "bag_max_unit": None,
    }
    payload.update({
        "confirmation_required": True,
        "unresolved_fields": ["menu_identity"],
        "ambiguity": {
            "code": "menu_identity_ambiguous",
            "candidate_ids": sorted(candidate_ids),
        },
    })
    return payload



def _readonly_monthly_items_with_scope_ambiguity(
    session,
    month_id: str,
    items: list[MonthlyMenuItem],
    entries: list[MonthlyMenuEntry],
    facility_id: str | None = None,
) -> list[dict]:
    """Return readonly items, replacing duplicate canonical identities with blockers."""
    by_identity: dict[tuple[str, str, str, str, str], list[MonthlyMenuItem]] = {}
    for item in items:
        identity = _monthly_item_identity_key_from_item(item)
        if identity[0]:
            by_identity.setdefault(identity, []).append(item)
    unique_items: list[MonthlyMenuItem] = []
    ambiguous: dict[tuple[str, str, str, str, str], list[MonthlyMenuItem]] = {}
    for identity, candidates in by_identity.items():
        if len(candidates) == 1:
            unique_items.append(candidates[0])
        else:
            ambiguous[identity] = candidates
            # Keep one object only as an identity carrier; no candidate values are projected.
            unique_items.append(candidates[0])
    payloads = _readonly_monthly_items(session, month_id, unique_items, entries, facility_id)
    for index, payload in enumerate(payloads):
        identity = _monthly_item_identity_key_from_payload(payload, payload.get("facility_override"))
        candidates = ambiguous.get(identity)
        if candidates:
            payloads[index] = _ambiguous_menu_item_payload(
                candidates[0], [str(candidate.id or "") for candidate in candidates]
            )
    return payloads



def _get_menu_direct(month_id: str, *, session=None) -> dict | None:
    if session is None:
        ensure_menu_schema()
    with (_menu_read_session(session) if session is not None else _menu_read_session()) as session:
        menu = session.get(MonthlyMenu, month_id)
        latest_upload_log = _get_latest_menu_upload_log(session, month_id)
        menu_payload = (
            serialize_menu(menu, latest_upload_log)
            if menu
            else _serialize_synthetic_menu(month_id, latest_upload_log)
        )
        items = (
            session.query(MonthlyMenuItem)
            .filter(MonthlyMenuItem.monthly_menu_id == month_id)
            .filter(or_(MonthlyMenuItem.facility_override.is_(None), MonthlyMenuItem.facility_override == ""))
            .all()
        )
        entries = (
            session.query(MonthlyMenuEntry)
            .filter(MonthlyMenuEntry.monthly_menu_id == month_id)
            .filter(or_(MonthlyMenuEntry.facility_override.is_(None), MonthlyMenuEntry.facility_override == ""))
            .order_by(MonthlyMenuEntry.menu_date, MonthlyMenuEntry.daypart, MonthlyMenuEntry.slot_index)
            .all()
        )
        if menu and not items and not entries and not latest_upload_log and not menu.month_start:
            return None
        if not menu and not items and not entries:
            return None
        payload = _readonly_monthly_items_with_scope_ambiguity(session, month_id, items, entries)
        serialized_entries = [serialize_entry(entry) for entry in entries]
        serialized_entries.sort(key=_menu_entry_sort_key)
        return {
            "menu": menu_payload,
            "items": payload,
            "entries": serialized_entries,
            "master_checks": _build_menu_master_checks(session, items, entries),
        }



def _is_blank(value: str | None) -> bool:
    return value is None or value.strip() == ""



def _facility_scope_filter(session, column, scope_ids):
    from src.sql_text_v1 import PythonStrip
    return PythonStrip(func.coalesce(column, "")).in_(["", *scope_ids])



def get_menu_items_for_facility(month_id: str, facility_id: str | None, *, allow_unresolved: bool = False, session=None) -> list[dict]:
    if session is None:
        ensure_menu_schema()
    with (_menu_read_session(session) if session is not None else _menu_read_session()) as session:
        return _read_items_for_facility(session, month_id, facility_id, allow_unresolved=allow_unresolved)



def _read_items_for_facility(session, month_id: str, facility_id: str | None, *, allow_unresolved: bool = False) -> list[dict]:
    scope_ids = _resolve_override_scope_ids(session, facility_id) if facility_id else []
    items = (
        session.query(MonthlyMenuItem)
        .filter(MonthlyMenuItem.monthly_menu_id == month_id)
        .filter(_facility_scope_filter(session, MonthlyMenuItem.facility_override, scope_ids))
        .order_by(MonthlyMenuItem.id.asc())
        .all()
    )
    rank = {scope_id: idx for idx, scope_id in enumerate(scope_ids)}
    base_rank = len(scope_ids)

    if not facility_id:
        base_rows = [i for i in items if _is_blank(i.facility_override)]
        base_entries = (
            session.query(MonthlyMenuEntry)
            .filter(MonthlyMenuEntry.monthly_menu_id == month_id)
            .filter(or_(MonthlyMenuEntry.facility_override.is_(None), MonthlyMenuEntry.facility_override == ""))
            .order_by(MonthlyMenuEntry.menu_date, MonthlyMenuEntry.daypart, MonthlyMenuEntry.slot_index)
            .all()
        )
        payload = _readonly_monthly_items_with_scope_ambiguity(session, month_id, base_rows, base_entries)
        if not allow_unresolved:
            require_resolved_menu_items(payload)
        return payload

    selected: dict[tuple[str, str, str, str], tuple[int, list[MonthlyMenuItem]]] = {}
    for item in items:
        scope = (item.facility_override or "").strip()
        if scope:
            if scope not in rank:
                continue
            row_rank = rank[scope]
        else:
            row_rank = base_rank
        identity = _monthly_item_identity_key_from_item(item)
        if not identity[0]:
            continue
        key = identity[:4]
        current = selected.get(key)
        if current is None or row_rank < current[0]:
            selected[key] = (row_rank, [item])
        elif row_rank == current[0]:
            # Preserve every same-scope candidate for the readonly ambiguity projection.
            current[1].append(item)
    entry_ids = [entry["id"] for entry in _read_entries_for_facility(session, month_id, facility_id)]
    entries = session.query(MonthlyMenuEntry).filter(MonthlyMenuEntry.id.in_(entry_ids)).all() if entry_ids else []
    selected_rows = [item for _rank, candidates in selected.values() for item in candidates]
    payload = _readonly_monthly_items_with_scope_ambiguity(session, month_id, selected_rows, entries, facility_id)
    if not allow_unresolved:
        require_resolved_menu_items(payload)
    return payload



def get_menu_entries_for_facility(month_id: str, facility_id: str | None, *, session=None) -> list[dict]:
    if session is None:
        ensure_menu_schema()
    with (_menu_read_session(session) if session is not None else _menu_read_session()) as session:
        return _read_entries_for_facility(session, month_id, facility_id)



def _read_entries_for_facility(session, month_id: str, facility_id: str | None) -> list[dict]:
    scope_ids = _resolve_override_scope_ids(session, facility_id) if facility_id else []
    entries = (
        session.query(MonthlyMenuEntry)
        .filter(MonthlyMenuEntry.monthly_menu_id == month_id)
        .filter(_facility_scope_filter(session, MonthlyMenuEntry.facility_override, scope_ids))
        .order_by(
            MonthlyMenuEntry.menu_date,
            MonthlyMenuEntry.daypart,
            MonthlyMenuEntry.slot_index,
            MonthlyMenuEntry.id.asc(),
        )
        .all()
    )
    if not entries:
        return []
    if not facility_id:
        resolved = [serialize_entry(entry) for entry in entries if _is_blank(entry.facility_override)]
        resolved.sort(key=_menu_entry_sort_key)
        return resolved

    rank = {scope_id: idx for idx, scope_id in enumerate(scope_ids)}
    base_rank = len(scope_ids)
    base_entries_by_key: dict[tuple[object, object, int, str], list[MonthlyMenuEntry]] = {}
    scoped_entries_by_key: dict[tuple[object, object, int, str], list[tuple[int, MonthlyMenuEntry]]] = {}
    for entry in entries:
        scope = (entry.facility_override or "").strip()
        if scope:
            if scope not in rank:
                continue
            row_rank = rank[scope]
        else:
            row_rank = base_rank
        key = _monthly_entry_override_key(entry)
        if scope:
            scoped_entries_by_key.setdefault(key, []).append((row_rank, entry))
        else:
            base_entries_by_key.setdefault(key, []).append(entry)

    resolved_entries: list[MonthlyMenuEntry] = []
    all_keys = set(base_entries_by_key) | set(scoped_entries_by_key)
    for key in all_keys:
        base_entries = list(base_entries_by_key.get(key) or [])
        scoped_candidates = scoped_entries_by_key.get(key) or []
        if not scoped_candidates:
            resolved_entries.extend(base_entries)
            continue
        best_rank = min(row_rank for row_rank, _entry in scoped_candidates)
        scoped_entries = [
            entry
            for row_rank, entry in scoped_candidates
            if row_rank == best_rank
        ]
        if len(base_entries) > 1:
            resolved_entries.extend(base_entries)
        resolved_entries.extend(scoped_entries)
    resolved = [serialize_entry(entry) for entry in resolved_entries]
    resolved.sort(key=_menu_entry_sort_key)
    return resolved



def get_menu_for_facility(month_id: str, facility_id: str | None, *, allow_unresolved: bool = False, session=None) -> dict | None:
    session_kwargs = {"session": session} if session is not None else {}
    payload = _get_menu_for_facility_direct(month_id, facility_id, allow_unresolved=allow_unresolved, **session_kwargs)
    if payload is not None:
        return _normalize_menu_payload_items(payload)
    return None



def get_menu(month_id: str, *, allow_unresolved: bool = False, session=None) -> dict | None:
    payload = _get_menu_direct(month_id, session=session) if session is not None else _get_menu_direct(month_id)
    if payload is not None:
        if not allow_unresolved:
            require_resolved_menu_items(payload["items"])
        return _normalize_menu_payload_items(payload)
    return None



def get_menu_summaries(month_ids: list[str]) -> dict[str, dict]:
    """Read card metadata and exact identity counts, not recipes or output inputs."""
    identities = list(dict.fromkeys(month_ids))
    ensure_menu_schema()
    with _menu_read_session() as session:
        menus = {row.id: row for row in session.execute(select(
            MonthlyMenu.id, MonthlyMenu.filename, MonthlyMenu.month_start,
        ).where(MonthlyMenu.id.in_(identities)))}
        grouped = {}
        for model in (MonthlyMenuItem, MonthlyMenuEntry):
            values = {month: [] for month in identities}
            for row in session.execute(select(model.monthly_menu_id, model.name, model.daypart,
                    model.category, model.diet_type, model.facility_override).where(
                    model.monthly_menu_id.in_(identities),
                    or_(model.facility_override.is_(None), model.facility_override == ""))):
                values[row.monthly_menu_id].append(row)
            grouped[model] = values
        uploads = _latest_unscoped_uploads(session, identities)
        result = {}
        for month in identities:
            if month in uploads and uploads[month].menu_scope_kind != "unscoped":
                result[month] = {"month_id": month, "status": "unavailable", "menu": None, "item_count": None}
                continue
            menu, upload = menus.get(month), uploads.get(month)
            items, entries = grouped[MonthlyMenuItem][month], grouped[MonthlyMenuEntry][month]
            exists = bool(items or entries or menu and (upload or menu.month_start))
            if not exists:
                result[month] = {"month_id": month, "status": "missing", "menu": None, "item_count": 0}
                continue
            valid_items = [row for row in items if _monthly_item_identity_key_from_item(row)[0]]
            keys = {_monthly_item_identity_key_from_item(row) for row in valid_items}
            keys.update(_monthly_item_identity_key_from_entry(row)
                for row in _unmatched_monthly_entries(valid_items, entries))
            count = sum(bool(key[0]) for key in keys)
            result[month] = {"month_id": month, "status": "registered", "item_count": count,
                "menu": serialize_menu(menu, upload) if menu else _serialize_synthetic_menu(month, upload)}
        return result



def list_recent_menus(limit: int = 12) -> list[dict]:
    ensure_menu_schema()
    normalized_limit = max(1, min(int(limit or 12), 36))
    with _menu_read_session() as session:
        rows = (
            session.query(MonthlyMenu)
            .order_by(MonthlyMenu.month_start.desc().nullslast(), MonthlyMenu.id.desc())
            .limit(normalized_limit * 3)
            .all()
        )
        results: list[dict] = []
        month_ids = [row.id for row in rows]
        base_items = set(session.execute(select(MonthlyMenuItem.monthly_menu_id).where(
            MonthlyMenuItem.monthly_menu_id.in_(month_ids),
            or_(MonthlyMenuItem.facility_override.is_(None), MonthlyMenuItem.facility_override == ""),
        ).distinct()).scalars()) if month_ids else set()
        base_entries = set(session.execute(select(MonthlyMenuEntry.monthly_menu_id).where(
            MonthlyMenuEntry.monthly_menu_id.in_(month_ids),
            or_(MonthlyMenuEntry.facility_override.is_(None), MonthlyMenuEntry.facility_override == ""),
        ).distinct()).scalars()) if month_ids else set()
        latest_uploads = _latest_unscoped_uploads(session, month_ids)
        if any(log.menu_scope_kind != "unscoped" for log in latest_uploads.values()):
            raise ValueError("menu_upload_scope_invalid")
        for row in rows:
            latest_upload_log = latest_uploads.get(row.id)
            has_base_item = row.id in base_items
            has_base_entry = row.id in base_entries
            if not latest_upload_log and not has_base_item and not has_base_entry and not row.month_start:
                continue
            results.append(serialize_menu(row, latest_upload_log))
            if len(results) >= normalized_limit:
                break
        return results



def get_latest_menu_identity() -> dict | None:
    ensure_menu_schema()
    with _menu_read_session() as session:
        ident = session.execute(select(MonthlyMenu.id).order_by(
            MonthlyMenu.month_start.desc().nullslast(), MonthlyMenu.id.desc(),
        ).limit(1)).scalar_one_or_none()
        return {"menu": {"id": ident}} if ident is not None else None



def get_latest_menu(*, allow_unresolved: bool = False) -> dict | None:
    ensure_menu_schema()
    with _menu_read_session() as session:
        latest = session.query(MonthlyMenu).order_by(
            MonthlyMenu.month_start.desc().nullslast(), MonthlyMenu.id.desc(),
        ).first()
        if latest is None:
            return None
        latest_upload_log = _get_latest_menu_upload_log(session, latest.id)
        items = session.query(MonthlyMenuItem).filter(MonthlyMenuItem.monthly_menu_id == latest.id).all()
        entries = (
            session.query(MonthlyMenuEntry)
            .filter(MonthlyMenuEntry.monthly_menu_id == latest.id)
            .order_by(MonthlyMenuEntry.menu_date, MonthlyMenuEntry.daypart, MonthlyMenuEntry.slot_index)
            .all()
        )
        payload = _readonly_monthly_items_with_scope_ambiguity(session, latest.id, items, entries)
        if not allow_unresolved:
            require_resolved_menu_items(payload)
        serialized_entries = [serialize_entry(entry) for entry in entries]
        serialized_entries.sort(key=_menu_entry_sort_key)
        return _normalize_menu_payload_items({
            "menu": serialize_menu(latest, latest_upload_log),
            "items": payload,
            "entries": serialized_entries,
            "master_checks": _build_menu_master_checks(session, items, entries),
        })



def get_menu_items(month_id: str, *, allow_unresolved: bool = False) -> list[dict]:
    ensure_menu_schema()
    with _menu_read_session() as session:
        items = session.query(MonthlyMenuItem).filter(MonthlyMenuItem.monthly_menu_id == month_id).all()
        entries = (
            session.query(MonthlyMenuEntry)
            .filter(MonthlyMenuEntry.monthly_menu_id == month_id)
            .order_by(MonthlyMenuEntry.menu_date, MonthlyMenuEntry.daypart, MonthlyMenuEntry.slot_index)
            .all()
        )
        payload = _readonly_monthly_items_with_scope_ambiguity(session, month_id, items, entries)
        if not allow_unresolved:
            require_resolved_menu_items(payload)
        return payload



def get_item(item_id: str) -> dict | None:
    ensure_menu_schema()
    with _menu_read_session() as session:
        item = session.get(MonthlyMenuItem, item_id)
        if not item:
            return None
        # GET must use the same explicit master-FK projection as monthly readonly views.
        return _readonly_monthly_items(
            session, item.monthly_menu_id, [item], [], item.facility_override
        )[0]
