"""Imports implementation for menu_service."""
from .state import datetime

from . import state as state
from .state import (
    AuditLog,
    BytesIO,
    MenuEditRevision,
    MenuMaster,
    MenuRule,
    MonthlyMenu,
    MonthlyMenuEntry,
    MonthlyMenuImport,
    MonthlyMenuItem,
    Path,
    _JST,
    _MASTER_FIELDS,
    _normalize_menu_name,
    date,
    delete,
    func,
    garnish_master_lookup_names,
    hashlib,
    json,
    load_bytes_from_uri,
    logger,
    menu_revision,
    menu_rule_service,
    missing_legacy_menu_archive,
    normalize_diet_type,
    nullcontext,
    or_,
    os,
    re,
    record_event,
    select,
    session_scope,
    split_garnish_menu_name,
    staging_data,
    timezone,
    uuid4,
)
from .identity import (
    _coerce_float,
    _coerce_master_field_value,
    _is_blank_value,
    _menu_entry_sort_key,
    _monthly_item_identity_key_from_payload,
    _normalize_menu_unit_type,
    _normalize_temp_type,
)
from .schema import (
    ensure_menu_schema,
)
from .parsing import (
    _apply_rule_payloads_to_items,
    _apply_rules_to_items,
    _extract_master_patch,
    _extract_menu_names,
    _month_id_from_date,
    _monthly_item_patch_from_source,
    _normalize_scope_override,
    _parse_monthly_menu,
)
from .master_resolution import (
    MenuMasterResolutionRequired,
    _build_master_field_diffs,
    _build_menu_master_checks,
    _build_menu_master_resolution_issue,
    _build_upload_menu_master_plan,
    _collect_unresolved_garnish_targets,
    _find_menu_master_by_normalized,
    _index_menu_master_resolutions,
    _materialize_upload_menu_master_plan,
    _resolve_menu_master_resolution,
    _sum_garnish_component_grams,
    _validate_import_fields,
    _validate_import_resolution,
    is_resolved_quantity,
    resolve_garnish_amount_in_session,
    serialize_item,
    serialize_menu_master,
)


def _register_month_revision(session, month_id):
    scope = menu_revision.monthly_scope(month_id)
    if session.execute(select(MenuEditRevision.revision).where(MenuEditRevision.scope == scope)).scalar_one_or_none() is not None:
        return
    if session.get(MonthlyMenu, month_id) is not None:
        raise menu_revision.RevisionSchemaNotMigrated("monthly revision missing; formal 0031 is required")
    dialect = session.get_bind().dialect.name
    if dialect == "postgresql":
        from sqlalchemy.dialects.postgresql import insert
    elif dialect == "sqlite":
        from sqlalchemy.dialects.sqlite import insert
    else:
        raise menu_revision.RevisionConflict("unsupported monthly revision driver")
    session.execute(insert(MenuEditRevision).values(scope=scope, revision=1).on_conflict_do_nothing(index_elements=["scope"]))



def _lock_month_revision(session, month_id, *, write):
    scope = menu_revision.monthly_scope(month_id)
    revision = session.execute(select(MenuEditRevision.revision).where(MenuEditRevision.scope == scope)
        .with_for_update(read=not write)).scalar_one_or_none()
    if revision is None:
        raise menu_revision.RevisionSchemaNotMigrated("monthly revision missing; formal 0031 is required")
    return revision



def _monthly_input_digest(session, month_id):
    source = {}
    # Scalar column reads are canonical even when a caller holds old ORM objects.
    for model, label in ((MonthlyMenu, "menu"), (MonthlyMenuItem, "items"), (MonthlyMenuEntry, "entries"),
                         (MenuMaster, "master_candidates"), (MenuRule, "rules")):
        query = select(*model.__table__.columns).order_by(model.__table__.c.id)
        if model is MonthlyMenu:
            query = query.where(model.id == month_id)
        elif model in (MonthlyMenuItem, MonthlyMenuEntry):
            query = query.where(model.monthly_menu_id == month_id)
        elif model is MenuRule:
            query = query.where(model.active.is_(True))
        source[label] = [dict(row) for row in session.execute(query).mappings()]
    raw = json.dumps(source, sort_keys=True, separators=(",", ":"), default=lambda value: value.isoformat())
    return hashlib.sha256(raw.encode()).hexdigest()



def _monthly_snapshot_body(session, month_id):
    menu = session.get(MonthlyMenu, month_id)
    items = session.execute(select(MonthlyMenuItem).where(MonthlyMenuItem.monthly_menu_id == month_id)
        .where(or_(MonthlyMenuItem.facility_override.is_(None), MonthlyMenuItem.facility_override == ""))
        .order_by(MonthlyMenuItem.id)).scalars().all()
    entries = session.execute(select(MonthlyMenuEntry).where(MonthlyMenuEntry.monthly_menu_id == month_id)
        .where(or_(MonthlyMenuEntry.facility_override.is_(None), MonthlyMenuEntry.facility_override == ""))
        .order_by(MonthlyMenuEntry.menu_date, MonthlyMenuEntry.daypart, MonthlyMenuEntry.slot_index, MonthlyMenuEntry.id)).scalars().all()
    payloads = []
    master_ids = {item.menu_master_id for item in items if item.menu_master_id}
    masters = {master.id: master for master in session.execute(
        select(MenuMaster).where(MenuMaster.id.in_(master_ids)),
    ).scalars()} if master_ids else {}
    for item in items:
        payload = serialize_item(item)
        master = masters.get(item.menu_master_id)
        if item.menu_master_id and master is None:
            raise ValueError("recorded monthly menu master is missing")
        if master is not None and item.master_resolution_mode != "month_only":
            for field in _MASTER_FIELDS:
                if _is_blank_value(payload.get(field)):
                    payload[field] = getattr(master, field)
        payloads.append(payload)
    upload = _get_latest_menu_upload_log(session, month_id)
    entry_payloads = [serialize_entry(entry) for entry in entries]
    entry_payloads.sort(key=_menu_entry_sort_key)
    master_checks = _build_menu_master_checks(session, items, entries)
    existing_ids = {str(payload.get("id") or "") for payload in payloads}
    for target in _collect_unresolved_garnish_targets(session, items, entries):
        if target["item_id"] in existing_ids:
            continue
        existing_ids.add(target["item_id"])
        exact_master = target["exact_master"]
        payloads.append(
            {
                "id": target["item_id"],
                "month_id": month_id,
                "menu_master_id": exact_master.id if exact_master is not None else None,
                "name": target["garnish_name"],
                "unit_type": None,
                "qty_per_serving": None,
                "temp_type": None,
                "daypart": target["daypart"],
                "category": "添え",
                "diet_type": target["diet_type"],
                "facility_override": target["facility_override"],
                "master_resolution_mode": None,
                "bag_max_qty": None,
                "bag_max_unit": None,
            }
        )
    return {"menu": serialize_menu(menu, upload) if menu else None, "items": payloads,
        "source_month_id": month_id,
        "entries": entry_payloads, "master_checks": master_checks,
        "revision": menu_revision.monthly_token(menu_revision.monthly_scope(month_id),
            menu_revision.current(session, menu_revision.monthly_scope(month_id)), _monthly_input_digest(session, month_id))}



def _saved_import(session, month_id, import_id):
    row = session.execute(select(MonthlyMenuImport).where(MonthlyMenuImport.id == import_id,
        MonthlyMenuImport.month_id == month_id).with_for_update()).scalar_one_or_none()
    if row is None:
        raise ValueError("saved menu import not found for this month")
    _validate_import_receipt(row)
    return row



def _import_token(session, row, *, captured=False):
    _validate_import_receipt(row)
    recorded = row.review_json["input_snapshot"]
    digest = hashlib.sha256(json.dumps({"source": row.source_json, "review": row.review_json,
        "monthly_input": recorded["digest"] if captured else _monthly_input_digest(session, row.month_id),
        "monthly_revision": recorded["revision"] if captured else menu_revision.current(session, menu_revision.monthly_scope(row.month_id))},
        sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    return menu_revision.monthly_token(f"menu-import:{row.id}", row.revision, digest)



def _validate_import_source(row):
    source = row.source_json
    required = {"file_uri", "filename", "content_sha256", "sheet_name", "scope_override", "diet_types", "media_type"}
    if (not isinstance(source, dict) or not required.issubset(source)
        or not isinstance(row.month_id, str) or not re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", row.month_id)):
        raise ValueError("saved original source is unresolved")
    for field in ("file_uri", "filename", "sheet_name", "media_type"):
        if not isinstance(source[field], str) or not source[field].strip():
            raise ValueError("saved original source is unresolved")
    if (Path(source["filename"]).name != source["filename"]
        or not isinstance(source["content_sha256"], str) or not re.fullmatch(r"[0-9a-f]{64}", source["content_sha256"])):
        raise ValueError("saved original source is unresolved")
    scope = source["scope_override"]
    if scope is not None and (not isinstance(scope, str) or not scope.strip() or _normalize_scope_override(scope) != scope):
        raise ValueError("saved original source scope is unresolved")
    diets = source["diet_types"]
    if diets is not None and (not isinstance(diets, list) or not diets or any(
        not isinstance(value, str) or not value.strip() or normalize_diet_type(value) != value for value in diets
    )):
        raise ValueError("saved original source food types are unresolved")



def _validate_import_review_nested(review):
    for item in review["items"]:
        if (not {"name", "unit_type", "temp_type", "_inferred_master_fields"}.issubset(item)
            or not isinstance(item["name"], str) or not item["name"].strip()):
            raise ValueError("saved item name is unresolved")
        _validate_import_fields(item)
        if "_inferred_master_fields" in item and (not isinstance(item["_inferred_master_fields"], list)
            or any(not isinstance(field, str) or field not in _MASTER_FIELDS for field in item["_inferred_master_fields"])):
            raise ValueError("saved inferred fields are unresolved")
    for entry in review["entries"]:
        if not {"menu_date", "daypart", "name", "category", "diet_type", "slot_index"}.issubset(entry):
            raise ValueError("saved entry fields are unresolved")
        if any(not isinstance(entry[key], str) or not entry[key].strip() for key in ("menu_date", "daypart", "name")):
            raise ValueError("saved entry identity is unresolved")
        try:
            if date.fromisoformat(entry["menu_date"]).isoformat() != entry["menu_date"]:
                raise ValueError("saved entry date is unresolved")
        except ValueError as error:
            raise ValueError("saved entry date is unresolved") from error
        if type(entry["slot_index"]) is not int or entry["slot_index"] < 0:
            raise ValueError("saved entry slot is unresolved")
        _validate_import_fields(entry)
    for name, plan in review["plans"].items():
        if not isinstance(name, str) or not name.strip() or not {"action", "seed_fields"}.issubset(plan):
            raise ValueError("saved plan fields are unresolved")
        if plan["action"] not in ("existing", "create", "update"):
            raise ValueError("saved plan action is unresolved")
        identity = "name" if plan["action"] == "create" else "menu_master_id"
        if not isinstance(plan.get(identity), str) or not plan[identity].strip():
            raise ValueError("saved plan identity is unresolved")
        _validate_import_fields(plan["seed_fields"])
        if plan["action"] == "create":
            _validate_import_resolution({**plan["seed_fields"], "action": "create", "name": plan["name"]})
    for issue in review["issues"]:
        required = {"source_name", "normalized_name", "issue_key", "reason", "suggested_patch", "candidates"}
        if not required.issubset(issue) or any(not isinstance(issue[key], str) or not issue[key].strip()
            for key in ("source_name", "normalized_name", "issue_key", "reason")):
            raise ValueError("saved issue identity is unresolved")
        _validate_import_fields(issue["suggested_patch"])
        if not {"name", "unit_type", "qty_per_serving", "temp_type", "daypart", "category", "bag_max_qty", "bag_max_unit", "condiments"}.issubset(issue["suggested_patch"]):
            raise ValueError("saved issue patch is unresolved")
        if not isinstance(issue["candidates"], list) or any(not isinstance(candidate, dict)
            or not isinstance(candidate.get("id"), str) or not candidate["id"]
            or not isinstance(candidate.get("name"), str) or not candidate["name"] for candidate in issue["candidates"]):
            raise ValueError("saved issue candidates are unresolved")
    for diff in review["master_diffs"]:
        if (not {"source_name", "current_master", "field_diffs"}.issubset(diff)
            or not isinstance(diff["source_name"], str) or not diff["source_name"].strip()):
            raise ValueError("saved master difference is unresolved")
        master = diff["current_master"]
        if (not isinstance(master, dict) or not {"id", "name", "normalized_name", "unit_type", "qty_per_serving"}.issubset(master)
            or any(not isinstance(master[key], str) or not master[key].strip() for key in ("id", "name", "normalized_name"))):
            raise ValueError("saved master identity is unresolved")
        _validate_import_fields(master)
        if not isinstance(diff["field_diffs"], list) or any(not isinstance(field, dict)
            or not {"field", "label", "monthly_value", "master_value"}.issubset(field)
            or field["field"] not in ("name", *_MASTER_FIELDS) or not isinstance(field["label"], str) for field in diff["field_diffs"]):
            raise ValueError("saved master fields are unresolved")
    if review["item_count"] != len(review["items"]):
        raise ValueError("saved item count is unresolved")
    item_names = {_normalize_menu_name(item["name"]) for item in review["items"]}
    planned = {_normalize_menu_name(name) for name in review["plans"]}
    unresolved = {_normalize_menu_name(issue["source_name"]) for issue in review["issues"]}
    if planned.intersection(unresolved) or planned.union(unresolved) != item_names:
        raise ValueError("saved plan/source coverage is unresolved")
    if any(_normalize_menu_name(entry["name"]) not in item_names for entry in review["entries"]):
        raise ValueError("saved entry/source coverage is unresolved")
    _index_menu_master_resolutions(review["resolutions"])



def _validate_import_receipt(row):
    _validate_import_source(row)
    if (not isinstance(row.id, str) or not row.id or not isinstance(row.state, str) or row.state not in {"review", "applied"}
        or not isinstance(row.revision, int) or isinstance(row.revision, bool) or row.revision < 1):
        raise ValueError("saved import identity is unresolved")
    review = row.review_json
    required = {"issues", "plans", "item_count", "master_diffs", "entries", "items", "scope_override", "resolutions", "input_snapshot"}
    if (not isinstance(review, dict) or not required.issubset(review)
        or review["scope_override"] != row.source_json["scope_override"]
        or not isinstance(review["item_count"], int) or isinstance(review["item_count"], bool) or review["item_count"] < 0
        or not isinstance(review["plans"], dict) or any(not isinstance(value, dict) for value in review["plans"].values())):
        raise ValueError("saved review is unresolved")
    for field in ("issues", "master_diffs", "entries", "items", "resolutions"):
        if not isinstance(review[field], list) or any(not isinstance(value, dict) for value in review[field]):
            raise ValueError("saved review is unresolved")
    _validate_import_review_nested(review)
    recorded = review["input_snapshot"]
    if (not isinstance(recorded, dict) or not {"revision", "digest"}.issubset(recorded)
        or not isinstance(recorded["revision"], int) or isinstance(recorded["revision"], bool) or recorded["revision"] < 1
        or not isinstance(recorded["digest"], str) or not re.fullmatch(r"[0-9a-f]{64}", recorded["digest"])):
        raise ValueError("saved review input is unresolved")



def _serialize_import(session, row):
    token = _import_token(session, row, captured=True)
    recorded = row.review_json["input_snapshot"]
    input_revision = menu_revision.monthly_token(menu_revision.monthly_scope(row.month_id), recorded["revision"], recorded["digest"])
    return {"id": row.id, "month_id": row.month_id, "state": row.state, "source": dict(row.source_json),
        "review": dict(row.review_json), "revision": token,
        "input_revision": input_revision, "current_input_revision": input_revision, "current_review": dict(row.review_json)}



def _import_review(session, row, preview, resolutions, *, initial=False):
    if initial:
        if row not in session.new or row.review_json != {}:
            raise ValueError("initial review must belong to the new receipt transaction")
        _validate_import_source(row)
        recorded = {}
    else:
        _validate_import_receipt(row)
        recorded = row.review_json["input_snapshot"]
    return {**row.review_json, **preview, "resolutions": resolutions, "input_snapshot": {**recorded,
        "revision": menu_revision.current(session, menu_revision.monthly_scope(row.month_id)),
        "digest": _monthly_input_digest(session, row.month_id)}}



def _preview_saved_import(session, row, resolutions, *, initial=False):
    if initial:
        if row not in session.new or row.review_json != {}:
            raise ValueError("initial import preview must belong to the new receipt transaction")
        _validate_import_source(row)
    else:
        _validate_import_receipt(row)
    source = row.source_json
    content = load_bytes_from_uri(source["file_uri"])
    if hashlib.sha256(content).hexdigest() != source["content_sha256"]:
        raise ValueError("saved source archive digest mismatch")
    preview = create_menu(row.month_id, content, source["filename"], source["sheet_name"],
        scope_override=source["scope_override"], menu_master_resolutions=resolutions,
        require_menu_master_review=True, _session=session, preview=True, diet_types=source["diet_types"])
    return content, preview



def save_menu_import(month_id, content, archived, *, sheet_name, scope_override, diet_types=None):
    import pandas as pd

    if _normalize_month_id(month_id) != month_id:
        raise ValueError("explicit YYYY-MM month is required")
    if hashlib.sha256(content).hexdigest() != archived.content_sha256 or not archived.file_uri:
        raise ValueError("original upload was not archived")
    with pd.ExcelFile(BytesIO(content)) as workbook:
        if sheet_name:
            if sheet_name not in workbook.sheet_names:
                raise ValueError("selected source sheet is absent from archived workbook")
        elif len(workbook.sheet_names) == 1:
            sheet_name = workbook.sheet_names[0]
        else:
            raise ValueError("explicit source sheet is required: " + ", ".join(workbook.sheet_names))
    with session_scope() as session:
        menu_revision.begin_monthly_snapshot(session, write=True)
        _register_month_revision(session, month_id)
        _lock_month_revision(session, month_id, write=True)
        row = MonthlyMenuImport(id=f"MIMP{uuid4().hex}", month_id=month_id, state="review",
            source_json={"file_uri": archived.file_uri, "content_sha256": archived.content_sha256,
                "filename": archived.original_filename, "sheet_name": sheet_name, "scope_override": scope_override,
                "diet_types": diet_types, "media_type": archived.media_type}, review_json={})
        session.add(row)
        _, preview = _preview_saved_import(session, row, [], initial=True)
        row.review_json = _import_review(session, row, preview, [], initial=True)
        session.flush()
        return _serialize_import(session, row)



def read_menu_import(month_id, import_id):
    with session_scope() as session:
        menu_revision.begin_monthly_snapshot(session, write=False)
        _lock_month_revision(session, month_id, write=False)
        row = _saved_import(session, month_id, import_id)
        # A stored review is paired only with its recorded input, never re-based on GET.
        receipt = _serialize_import(session, row)
        if row.state == "review":
            _, preview = _preview_saved_import(session, row, row.review_json["resolutions"])
            receipt["current_review"] = _import_review(session, row, preview, row.review_json["resolutions"])
            receipt["current_input_revision"] = _monthly_snapshot_body(session, month_id)["revision"]
        return receipt



def list_menu_imports(month_id, *, before_id=None):
    with session_scope() as session:
        menu_revision.begin_monthly_snapshot(session, write=False)
        query = select(MonthlyMenuImport.id, MonthlyMenuImport.month_id, MonthlyMenuImport.state,
                       MonthlyMenuImport.source_json, MonthlyMenuImport.created_at).where(MonthlyMenuImport.month_id == month_id)
        if before_id:
            cursor = session.execute(select(MonthlyMenuImport.id, MonthlyMenuImport.created_at).where(
                MonthlyMenuImport.month_id == month_id, MonthlyMenuImport.id == before_id,
            )).first()
            if cursor is None:
                raise ValueError("menu_import_cursor_invalid")
            query = query.where(or_(MonthlyMenuImport.created_at < cursor.created_at,
                (MonthlyMenuImport.created_at == cursor.created_at) & (MonthlyMenuImport.id > cursor.id)))
        rows = session.execute(query.order_by(MonthlyMenuImport.created_at.desc(), MonthlyMenuImport.id).limit(26)).all()
        return {"items": [{"id": row.id, "month_id": row.month_id, "state": row.state,
                           "source": dict(row.source_json), "created_at": row.created_at.isoformat()} for row in rows[:25]],
                "next_before_id": rows[24].id if len(rows) > 25 else None}



def get_menu_import_download(month_id, import_id):
    with session_scope() as session:
        menu_revision.begin_monthly_snapshot(session, write=False)
        _lock_month_revision(session, month_id, write=False)
        row = _saved_import(session, month_id, import_id)
        source = _serialize_import(session, row)["source"]
        content = load_bytes_from_uri(source["file_uri"])
        if hashlib.sha256(content).hexdigest() != source["content_sha256"]:
            raise ValueError("saved source archive digest mismatch")
        return {"bytes": content, "filename": source["filename"], "media_type": source["media_type"]}



def _validated_import_preview(session, row, month_id, expected, resolutions, *, apply, input_expected):
    if row.state == "applied":
        raise menu_revision.RevisionConflict("import already applied; do not reapply")
    if row.state != "review":
        raise menu_revision.RevisionConflict("import is not in recorded review state; do not reapply")
    menu_revision.require_monthly_token(expected, _import_token(session, row, captured=not apply))
    if not apply:
        menu_revision.require_monthly_token(input_expected, _monthly_snapshot_body(session, month_id)["revision"])
    if apply:
        if resolutions is not None and resolutions != row.review_json["resolutions"]:
            raise menu_revision.RevisionConflict("save this exact review before applying")
        resolutions = row.review_json["resolutions"]
    content, preview = _preview_saved_import(session, row, resolutions)
    return content, preview, resolutions


def review_menu_import(month_id, import_id, expected, resolutions, *, apply=False, input_expected=None):
    with session_scope() as session:
        menu_revision.begin_monthly_snapshot(session, write=True)
        revision = _lock_month_revision(session, month_id, write=True)
        row = _saved_import(session, month_id, import_id)
        content, preview, resolutions = _validated_import_preview(
            session, row, month_id, expected, resolutions, apply=apply, input_expected=input_expected,
        )
        if apply:
            if preview["issues"]:
                raise MenuMasterResolutionRequired(preview["issues"])
            source = row.source_json
            _, replaced, count = create_menu(month_id, content, source["filename"], source["sheet_name"],
                upload_metadata={**source, "import_id": row.id}, scope_override=source["scope_override"],
                menu_master_resolutions=resolutions, require_menu_master_review=True, _session=session,
                diet_types=source["diet_types"])
            menu_revision.compare_and_advance(session, menu_revision.monthly_scope(month_id), revision)
            row.state = "applied"
        if not apply:
            row.review_json = _import_review(session, row, preview, resolutions)
        session.flush()
        own = _serialize_import(session, row)
        return {"created": True, "receipt": own, "snapshot": _monthly_snapshot_body(session, month_id),
                "replaced": replaced, "item_count": count} if apply else own



def create_menu(
    month_id: str,
    file_bytes: bytes,
    filename: str,
    sheet_name: str | None = None,
    *,
    actor: str = "system",
    upload_metadata: dict | None = None,
    scope_override: str | None = None,
    menu_master_resolutions: list[dict] | None = None,
    require_menu_master_review: bool = False,
    _session=None,
    preview: bool = False,
    diet_types: list[str] | None = None,
):
    if _session is None:
        ensure_menu_schema()
        # Legacy standalone callers initialize rules outside their write transaction.
        menu_rule_service.ensure_default_rules()
    parsed_items: list[dict] = []
    entries: list[dict] = []
    month_start = None
    parse_error: ValueError | None = None
    try:
        month_start, _, parsed_items, entries = _parse_monthly_menu(
            file_bytes,
            filename,
            sheet_name,
            month_id,
        )
    except ValueError as exc:
        parse_error = exc
        parsed_items = []
        entries = []
    parsed_month_id = _month_id_from_date(month_start)
    requested_month_id = _normalize_month_id(month_id)
    if parsed_month_id and requested_month_id and parsed_month_id != requested_month_id:
        raise ValueError(f"menu_month_mismatch:{requested_month_id}!={parsed_month_id}")
    if parsed_items:
        names = [item["name"] for item in parsed_items]
    else:
        names = _extract_menu_names(file_bytes, filename, sheet_name)
    if require_menu_master_review and not entries:
        detail = str(parse_error) if parse_error else "日付別献立の行が見つかりません"
        raise ValueError(f"monthly_menu_entries_missing:{detail}")
    deduped_names: list[str] = []
    seen_normalized_names: set[str] = set()
    for raw_name in names:
        normalized_name = _normalize_menu_name(raw_name)
        if not normalized_name or normalized_name in seen_normalized_names:
            continue
        seen_normalized_names.add(normalized_name)
        deduped_names.append(raw_name)
    names = deduped_names
    resolved_scope_override = _normalize_scope_override(scope_override)
    if _session is None:
        parsed_items = _apply_rules_to_items(parsed_items)
    else:
        rules = [menu_rule_service._serialize_rule(rule)
            for rule in _session.query(MenuRule).filter(MenuRule.active.is_(True), MenuRule.deleted_at.is_(None)).all()]
        parsed_items = _apply_rule_payloads_to_items(parsed_items, rules)
    if diet_types is not None:
        if not diet_types or any(normalize_diet_type(value) != value for value in diet_types):
            raise ValueError("explicit normalized diet_types are required")
        parsed_items = [item for item in parsed_items if normalize_diet_type(item.get("diet_type")) in diet_types]
        entries = [entry for entry in entries if normalize_diet_type(entry.get("diet_type")) in diet_types]
        names = list(dict.fromkeys(item["name"] for item in parsed_items))
        if not parsed_items or not entries:
            raise ValueError("selected food types are absent from the saved source")
    if parsed_items:
        deduped_items: list[dict] = []
        seen_item_keys: set[tuple[str, str, str, str, str]] = set()
        for item in parsed_items:
            item_key = _monthly_item_identity_key_from_payload(item, resolved_scope_override)
            if not item_key[0] or item_key in seen_item_keys:
                continue
            seen_item_keys.add(item_key)
            deduped_items.append(item)
        parsed_items = deduped_items
    else:
        parsed_items = [{"name": name} for name in names]
    resolution_map = _index_menu_master_resolutions(menu_master_resolutions)
    derived_garnish_sources: list[tuple[str, dict]] = []
    seen_garnish_normalized: set[str] = set(seen_normalized_names)
    for source_meta in [*parsed_items, *entries]:
        _base_name, garnish_name = split_garnish_menu_name(source_meta.get("name"))
        if not garnish_name:
            continue
        norm_garnish = _normalize_menu_name(garnish_name)
        if not norm_garnish or norm_garnish in seen_garnish_normalized:
            continue
        seen_garnish_normalized.add(norm_garnish)
        derived_garnish_sources.append((garnish_name, source_meta))

    garnish_master_plans: dict[str, tuple[dict, dict]] = {}
    preview_garnish_items: list[dict] = []
    with (nullcontext(_session) if _session is not None else session_scope()) as session:
        master_plans: dict[str, dict] = {}
        master_plans_by_normalized_name: dict[str, dict] = {}
        issues: list[dict] = []
        for name in names:
            meta = next((item for item in parsed_items if str(item.get("name") or "") == name), {})
            seed_patch = _extract_master_patch(meta, _MASTER_FIELDS)
            plan = _build_upload_menu_master_plan(
                session,
                name,
                seed_patch,
                _resolve_menu_master_resolution(resolution_map, name),
                require_bagging_review=False,
            )
            issue = plan.get("issue") if isinstance(plan, dict) else None
            if issue:
                if require_menu_master_review:
                    issues.append(issue)
                    continue
                plan = {
                    "action": "create",
                    "name": name,
                    "seed_fields": dict(seed_patch or {}),
                }
            master_plans[name] = plan
            if plan.get("action") == "existing":
                plan["seed_fields"] = {
                    field: value for field, value in (plan.get("seed_fields") or {}).items()
                    if field not in meta.get("_inferred_master_fields", [])
                }
            normalized_plan_name = _normalize_menu_name(name)
            if normalized_plan_name:
                master_plans_by_normalized_name[normalized_plan_name] = plan

        if derived_garnish_sources:
            active_rules_in_session = [
                menu_rule_service._serialize_rule(rule)
                for rule in session.query(MenuRule).filter(MenuRule.active.is_(True), MenuRule.deleted_at.is_(None)).all()
            ]
            for garnish_name, parent_meta in derived_garnish_sources:
                explicit_res = _resolve_menu_master_resolution(resolution_map, garnish_name)
                if explicit_res is None:
                    for lookup_name in garnish_master_lookup_names(garnish_name):
                        explicit_res = _resolve_menu_master_resolution(resolution_map, lookup_name)
                        if explicit_res is not None:
                            break
                garnish_meta = _apply_rule_payloads_to_items(
                    [
                        {
                            "name": garnish_name,
                            "category": "添え",
                            "daypart": parent_meta.get("daypart"),
                            "diet_type": parent_meta.get("diet_type"),
                        }
                    ],
                    active_rules_in_session,
                )[0]
                garnish_seed_patch = _extract_master_patch(garnish_meta, _MASTER_FIELDS)
                try:
                    already_resolved = resolve_garnish_amount_in_session(
                        session,
                        garnish_name,
                        daypart=parent_meta.get("daypart"),
                        diet_type=parent_meta.get("diet_type"),
                        facility_id=resolved_scope_override,
                        active_rules=active_rules_in_session,
                    )
                except ValueError:
                    already_resolved = None
                if explicit_res is not None:
                    if "garnish_component_grams" in explicit_res:
                        if already_resolved is not None:
                            continue
                        explicit_res = {
                            **explicit_res,
                            "unit_type": "g",
                            "qty_per_serving": _sum_garnish_component_grams(explicit_res["garnish_component_grams"]),
                        }
                    garnish_plan = _build_upload_menu_master_plan(
                        session,
                        garnish_name,
                        garnish_seed_patch,
                        explicit_res,
                        require_bagging_review=False,
                    )
                    garnish_issue = garnish_plan.get("issue") if isinstance(garnish_plan, dict) else None
                    if garnish_issue:
                        if require_menu_master_review:
                            issues.append(garnish_issue)
                            preview_garnish_items.append(garnish_meta)
                        continue
                    if garnish_plan.get("action") == "existing":
                        selected_master = session.get(MenuMaster, str(garnish_plan.get("menu_master_id") or "").strip())
                        candidate_qty = garnish_seed_patch.get("qty_per_serving")
                        if _is_blank_value(candidate_qty) and selected_master is not None:
                            candidate_qty = selected_master.qty_per_serving
                        candidate_unit = _normalize_menu_unit_type(
                            garnish_seed_patch.get("unit_type")
                            if not _is_blank_value(garnish_seed_patch.get("unit_type"))
                            else (selected_master.unit_type if selected_master is not None else None)
                        )
                        if not is_resolved_quantity(candidate_qty) or candidate_unit not in {"g", "cut", "count"}:
                            raise ValueError(f"menu master candidate requires unit_type and qty_per_serving: {garnish_name}")
                        garnish_plan["seed_fields"] = {
                            field: value
                            for field, value in (garnish_plan.get("seed_fields") or {}).items()
                            if field not in garnish_meta.get("_inferred_master_fields", [])
                        }
                    garnish_master_plans[garnish_name] = (garnish_plan, garnish_meta)
                    master_plans[garnish_name] = garnish_plan
                    preview_garnish_items.append(garnish_meta)
                elif already_resolved is None and require_menu_master_review:
                    garnish_plan = _build_upload_menu_master_plan(
                        session,
                        garnish_name,
                        garnish_seed_patch,
                        None,
                        require_bagging_review=False,
                    )
                    garnish_issue = garnish_plan.get("issue") if isinstance(garnish_plan, dict) else None
                    if garnish_issue is None:
                        exact_master = None
                        for lookup_name in garnish_master_lookup_names(garnish_name):
                            exact_master = _find_menu_master_by_normalized(session, _normalize_menu_name(lookup_name))
                            if exact_master is not None:
                                break
                        garnish_issue = _build_menu_master_resolution_issue(garnish_name, garnish_seed_patch, [])
                        if exact_master is not None:
                            garnish_issue["current_master"] = serialize_menu_master(exact_master)
                            garnish_issue["reason"] = "bagging_settings_missing"
                    issues.append(garnish_issue)
                    preview_garnish_items.append(garnish_meta)

        if preview:
            preview_items = [*parsed_items, *preview_garnish_items]
            master_diffs = []
            for meta in parsed_items:
                master = _find_menu_master_by_normalized(session, _normalize_menu_name(meta["name"]))
                if master is not None:
                    patch = _extract_master_patch(meta, _MASTER_FIELDS)
                    for field in meta.get("_inferred_master_fields", []):
                        patch.pop(field, None)
                    diffs = _build_master_field_diffs(meta["name"], patch, master)
                    if diffs:
                        master_diffs.append({"source_name": meta["name"], "current_master": serialize_menu_master(master), "field_diffs": diffs})
            return {"issues": issues, "plans": master_plans, "item_count": len(preview_items),
                "master_diffs": master_diffs,
                "entries": [{**entry, "menu_date": entry["menu_date"].isoformat()} for entry in entries],
                "items": preview_items, "scope_override": resolved_scope_override}
        if issues and require_menu_master_review:
            raise MenuMasterResolutionRequired(issues)
    with (nullcontext(_session) if _session is not None else session_scope()) as session:
        replaced = False
        menu = session.get(MonthlyMenu, month_id)
        if menu:
            replaced = True
            if resolved_scope_override is None:
                menu.filename = filename
            if month_start and resolved_scope_override is None:
                menu.month_start = month_start
            item_delete = delete(MonthlyMenuItem).where(MonthlyMenuItem.monthly_menu_id == month_id)
            entry_delete = delete(MonthlyMenuEntry).where(MonthlyMenuEntry.monthly_menu_id == month_id)
            if resolved_scope_override is None:
                item_delete = item_delete.where(
                    or_(MonthlyMenuItem.facility_override.is_(None), MonthlyMenuItem.facility_override == "")
                )
                entry_delete = entry_delete.where(
                    or_(MonthlyMenuEntry.facility_override.is_(None), MonthlyMenuEntry.facility_override == "")
                )
            else:
                item_delete = item_delete.where(MonthlyMenuItem.facility_override == resolved_scope_override)
                entry_delete = entry_delete.where(MonthlyMenuEntry.facility_override == resolved_scope_override)
            imported_diets = diet_types if diet_types is not None else list({normalize_diet_type(item.get("diet_type")) for item in parsed_items})
            named_diets = [value for value in imported_diets if value is not None]
            item_diets = MonthlyMenuItem.diet_type.in_(named_diets)
            entry_diets = MonthlyMenuEntry.diet_type.in_(named_diets)
            if None in imported_diets:
                item_diets = or_(item_diets, MonthlyMenuItem.diet_type.is_(None), MonthlyMenuItem.diet_type == "")
                entry_diets = or_(entry_diets, MonthlyMenuEntry.diet_type.is_(None), MonthlyMenuEntry.diet_type == "")
            item_delete = item_delete.where(item_diets)
            entry_delete = entry_delete.where(entry_diets)
            session.execute(item_delete)
            session.execute(entry_delete)
        else:
            menu = MonthlyMenu(id=month_id, filename=filename, month_start=month_start)
            session.add(menu)
            session.flush()
            session.refresh(menu)

        for meta in parsed_items:
            name = str(meta.get("name") or "").strip()
            if not name:
                continue
            item_id = f"MMI{uuid4().hex[:6]}"
            plan = master_plans.get(name)
            if plan is None:
                plan = master_plans_by_normalized_name.get(_normalize_menu_name(name))
            if plan is None:
                raise ValueError(f"menu master resolution plan not found: {name}")
            master = _materialize_upload_menu_master_plan(session, name, plan)
            item_patch = _monthly_item_patch_from_source(meta)
            session.add(
                MonthlyMenuItem(
                    id=item_id,
                    monthly_menu_id=month_id,
                    menu_master_id=master.id if master else None,
                    name=name,
                    unit_type=_coerce_master_field_value("unit_type", item_patch.get("unit_type")),
                    qty_per_serving=_coerce_float(item_patch.get("qty_per_serving")),
                    temp_type=_normalize_temp_type(item_patch.get("temp_type")),
                    daypart=_coerce_master_field_value("daypart", item_patch.get("daypart")),
                    category=item_patch.get("category"),
                    diet_type=normalize_diet_type(meta.get("diet_type")),
                    facility_override=resolved_scope_override,
                    master_resolution_mode=None,
                    bag_max_qty=_coerce_float(item_patch.get("bag_max_qty")),
                    bag_max_unit=_coerce_master_field_value("bag_max_unit", item_patch.get("bag_max_unit")),
                )
            )
        for garnish_name, (garnish_plan, garnish_meta) in garnish_master_plans.items():
            garnish_master = _materialize_upload_menu_master_plan(session, garnish_name, garnish_plan)
            if garnish_master is not None:
                lookup_norms = {_normalize_menu_name(candidate) for candidate in garnish_master_lookup_names(garnish_name)}
                if garnish_master.normalized_name not in lookup_norms:
                    session.add(
                        MonthlyMenuItem(
                            id=f"MMI{uuid4().hex[:6]}",
                            monthly_menu_id=month_id,
                            menu_master_id=garnish_master.id,
                            name=garnish_name,
                            unit_type=None,
                            qty_per_serving=None,
                            temp_type=None,
                            daypart=_coerce_master_field_value("daypart", garnish_meta.get("daypart")),
                            category="添え",
                            diet_type=normalize_diet_type(garnish_meta.get("diet_type")),
                            facility_override=resolved_scope_override,
                            master_resolution_mode=None,
                            bag_max_qty=None,
                            bag_max_unit=None,
                        )
                    )
        for entry in entries:
            session.add(
                MonthlyMenuEntry(
                    id=f"MME{uuid4().hex[:7]}",
                    monthly_menu_id=month_id,
                    menu_date=entry["menu_date"],
                    daypart=entry["daypart"],
                    name=entry["name"],
                    category=entry.get("category"),
                    diet_type=normalize_diet_type(entry.get("diet_type")),
                    slot_index=entry.get("slot_index"),
                    facility_override=resolved_scope_override,
                )
            )
        item_count = len(parsed_items)
        logger.info(
            "Menu uploaded",
            month_id=month_id,
            filename=filename,
            replaced=replaced,
            item_count=item_count,
            scope_override=resolved_scope_override,
        )
        payload = serialize_menu(menu)
    metadata = {
        "filename": filename,
        "replaced": replaced,
        "item_count": item_count,
    }
    if resolved_scope_override:
        metadata["scope_override"] = resolved_scope_override
    if sheet_name:
        metadata["sheet_name"] = sheet_name
    if upload_metadata:
        metadata.update(upload_metadata)
    if _session is not None:
        if os.getenv("AUDIT_ENABLED", "true").lower() == "true":
            _session.add(AuditLog(id=f"AUD{uuid4().hex}", actor=actor, action="menu_upload",
                target=month_id, wek=month_id, metadata_json=metadata))
    else:
        record_event("menu_upload", actor=actor, target=month_id, wek=month_id, metadata=metadata)
    return payload, replaced, item_count



def list_menu_uploads(month_id: str, *, before_id=None) -> dict:
    ensure_menu_schema()
    with session_scope() as session:
        query = (
            session.query(AuditLog)
            .filter(AuditLog.action == "menu_upload")
            .filter(AuditLog.target == month_id)
        )
        if before_id:
            cursor = session.execute(select(AuditLog.id, AuditLog.created_at).where(
                AuditLog.id == before_id, AuditLog.action == "menu_upload", AuditLog.target == month_id,
            )).first()
            if cursor is None:
                raise ValueError("menu_upload_cursor_invalid")
            if cursor.created_at is None:
                query = query.filter(AuditLog.created_at.is_(None), AuditLog.id < cursor.id)
            else:
                query = query.filter(or_(AuditLog.created_at < cursor.created_at, AuditLog.created_at.is_(None),
                    (AuditLog.created_at == cursor.created_at) & (AuditLog.id < cursor.id)))
        logs = query.order_by(AuditLog.created_at.desc().nullslast(), AuditLog.id.desc()).limit(26).all()
        items: list[dict] = []
        for log in logs[:25]:
            metadata = dict(log.metadata_json or {})
            file_uri = str(metadata.get("file_uri") or "").strip()
            archive_missing = _replay_menu_archive_missing(log.id, metadata)
            entry = {
                "id": log.id,
                "month_id": month_id,
                "uploaded_at": log.created_at.isoformat() if log.created_at else None,
                "filename": metadata.get("filename"),
                "sheet_name": metadata.get("sheet_name"),
                "item_count": metadata.get("item_count"),
                "replaced": bool(metadata.get("replaced")),
                "actor": log.actor,
                "download_available": bool(file_uri) and not archive_missing,
                "scope_override": metadata.get("scope_override"),
            }
            archive_error = "legacy_archive_missing" if archive_missing else metadata.get("archive_error")
            if archive_error:
                entry["archive_error"] = archive_error
            items.append(entry)
        return {"items": items, "next_before_id": logs[24].id if len(logs) > 25 else None}



def _format_menu_upload_display(created_at: datetime | None) -> str | None:
    if created_at is None:
        return None
    if created_at.tzinfo is None:
        created_at = created_at.replace(tzinfo=timezone.utc)
    else:
        created_at = created_at.astimezone(timezone.utc)
    return f"{created_at.astimezone(_JST).strftime('%Y/%m/%d %H:%M')} アップロード"



def _is_scoped_menu_upload_log(log: AuditLog) -> bool:
    metadata = dict(log.metadata_json or {})
    return bool(str(metadata.get("scope_override") or "").strip())



def _get_latest_menu_upload_log(session, month_id: str, *, include_scoped: bool = False) -> AuditLog | None:
    query = (
        session.query(AuditLog)
        .filter(AuditLog.action == "menu_upload")
        .filter(AuditLog.target == month_id)
        .order_by(AuditLog.created_at.desc(), AuditLog.id.desc())
    )
    if include_scoped:
        return query.first()
    log = query.filter(AuditLog.menu_scope_kind != "scoped").first()
    if log is not None and log.menu_scope_kind != "unscoped":
        raise ValueError("menu_upload_scope_invalid")
    return log



def _latest_unscoped_uploads(session, month_ids):
    if not month_ids:
        return {}
    ranked = select(AuditLog.target, AuditLog.created_at, AuditLog.menu_scope_kind,
        func.row_number().over(partition_by=AuditLog.target,
            order_by=(AuditLog.created_at.desc(), AuditLog.id.desc())).label("rank")).where(
                AuditLog.action == "menu_upload", AuditLog.target.in_(month_ids),
                AuditLog.menu_scope_kind != "scoped").subquery()
    return {row.target: row for row in session.execute(select(ranked).where(ranked.c.rank == 1))}



def _replay_menu_archive_missing(upload_id, metadata):
    return (staging_data.staging_runtime() and staging_data.current_dataset() != "test"
            and missing_legacy_menu_archive(upload_id, metadata))



def get_menu_upload_download(month_id: str, upload_id: str) -> dict | None:
    ensure_menu_schema()
    with session_scope() as session:
        log = (
            session.query(AuditLog)
            .filter(AuditLog.id == upload_id)
            .filter(AuditLog.action == "menu_upload")
            .filter(AuditLog.target == month_id)
            .first()
        )
        if not log:
            return None
        metadata = dict(log.metadata_json or {})
        file_uri = str(metadata.get("file_uri") or "").strip()
        if not file_uri or _replay_menu_archive_missing(upload_id, metadata):
            return {
                "filename": metadata.get("filename") or "monthly-menu.xlsx",
                "media_type": "application/octet-stream",
                "bytes": None,
                "download_available": False,
            }
        filename = str(metadata.get("filename") or "monthly-menu.xlsx")
    payload = load_bytes_from_uri(file_uri)
    suffix = Path(filename).suffix.lower()
    media_type = (
        "text/csv"
        if suffix == ".csv"
        else "application/vnd.ms-excel.sheet.macroEnabled.12"
        if suffix == ".xlsm"
        else "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    )
    return {
        "filename": filename,
        "media_type": media_type,
        "bytes": payload,
        "download_available": True,
    }



def serialize_menu(menu: MonthlyMenu, latest_upload_log: AuditLog | None = None):
    uploaded_at = latest_upload_log.created_at.isoformat() if latest_upload_log and latest_upload_log.created_at else None
    display_name = _format_menu_upload_display(latest_upload_log.created_at if latest_upload_log else None) or menu.filename
    return {
        "id": menu.id,
        "filename": menu.filename,
        "month_start": menu.month_start.isoformat() if menu.month_start else None,
        "display_name": display_name,
        "uploaded_at": uploaded_at,
    }



def serialize_entry(entry: MonthlyMenuEntry) -> dict:
    return {
        "id": entry.id,
        "month_id": entry.monthly_menu_id,
        "menu_date": entry.menu_date.isoformat() if entry.menu_date else None,
        "daypart": _coerce_master_field_value("daypart", entry.daypart),
        "name": entry.name,
        "category": entry.category,
        "diet_type": normalize_diet_type(entry.diet_type),
        "slot_index": entry.slot_index,
        "facility_override": entry.facility_override,
    }



def _normalize_month_id(value: object) -> str | None:
    text = str(value or "").strip()
    if not re.fullmatch(r"\d{4}-\d{2}", text):
        return None
    return text
