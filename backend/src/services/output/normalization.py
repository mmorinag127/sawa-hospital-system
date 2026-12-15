"""Normalization implementation for output_builder."""
from .state import Any

from . import state as state
from .state import (
    Order,
    OrderBaggingResult,
    OrderConfirmedSnapshot,
    OrderOcrEvidenceRun,
    OrderOutputBundle,
    OrderSheetDraft,
    OrderWorkflowState,
    _AREA_TRANSLATION,
    _GARNISH_SPLIT_RE,
    calendar,
    config_service,
    dt_date,
    nullcontext,
    order_output_artifact_service,
    re,
    session_scope,
    timedelta,
)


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
        from src.services.workflow_attempt_guard_service import matches_bagging_version
        if not matches_bagging_version(versions.get(key), current):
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
