"""Draft persistence and semantic rebase helpers."""

from typing import Any, Optional
from loguru import logger
from datetime import date
from src.services import menu_service
from src.services import draft_sheet_service
from src.services import workflow_state_service
from .menu_position import _sheet_week_month_ids, _source_uses_weekly_menu_shell
from .primitives import (
    _field_value_to_str,
    _is_aux_sheet_field,
    _is_sheet_note_field,
    _parse_date_value,
    _parse_sheet_week_value,
)
from .repository import get_ocr_evidence_run
from .runtime import _workflow_ocr_attempt_id, _workflow_ocr_job_id, _workflow_ocr_revision
from .sheet_cells import _sanitize_semantic_sheet_rows


def persist_sheet_draft(
    *,
    order_id: str,
    draft_sheet_json: dict[str, Any] | None,
    draft_state: str = "draft_ready",
    blockers: list[str] | None = None,
    warnings: list[str] | None = None,
    latest_patch_candidate_id: str | None = None,
    edited_by: str | None = None,
    workflow_job_id: str | None = None,
    evidence_run_id: str | None = None,
    synchronous_write_input: dict[str, Any] | None = None,
    write_session: Any = None,
) -> Optional[dict]:
    if not isinstance(draft_sheet_json, dict):
        return None
    captured_job_id = workflow_job_id or _workflow_ocr_job_id.get()
    if _workflow_ocr_attempt_id.get() is not None and not captured_job_id:
        return None
    if not captured_job_id and synchronous_write_input is None:
        return None
    selected_evidence_id = evidence_run_id or str(draft_sheet_json.get("base_evidence_run_id") or "").strip()
    if not selected_evidence_id and isinstance(synchronous_write_input, dict):
        selected_evidence_id = synchronous_write_input.get("evidence_run_id")
    if isinstance(synchronous_write_input, dict):
        if selected_evidence_id != synchronous_write_input.get("evidence_run_id"):
            return None
        latest_evidence = synchronous_write_input.get("evidence")
    else:
        latest_evidence = get_ocr_evidence_run(selected_evidence_id) if selected_evidence_id else None
    if not isinstance(latest_evidence, dict) or latest_evidence.get("order_id") != order_id:
        return None
    template_resolution_id = None
    if isinstance(latest_evidence, dict):
        payload_json = latest_evidence.get("payload_json")
        if isinstance(payload_json, dict):
            resolution = payload_json.get("template_resolution")
            if isinstance(resolution, dict):
                template_resolution_id = (
                    str(resolution.get("resolved_template_id") or resolution.get("template_id") or "").strip() or None
                )
    persisted = draft_sheet_service.persist_sheet_draft(
        order_id=order_id,
        draft_sheet_json=draft_sheet_json,
        base_evidence_run_id=(latest_evidence or {}).get("id") if isinstance(latest_evidence, dict) else None,
        template_version_id=(latest_evidence or {}).get("template_version_id") if isinstance(latest_evidence, dict) else None,
        base_template_resolution_id=template_resolution_id,
        draft_state=draft_state,
        blockers=blockers,
        warnings=warnings,
        latest_patch_candidate_id=latest_patch_candidate_id,
        edited_by=edited_by,
        workflow_attempt_id=_workflow_ocr_attempt_id.get(),
        workflow_job_id=captured_job_id,
        expected_workflow_revision=_workflow_ocr_revision.get(),
        synchronous_write_input=synchronous_write_input,
        write_session=write_session,
    )
    if persisted is not None and write_session is None:
        try:
            workflow_state_service.refresh_workflow_state(
                order_id,
                refresh_draft_from_semantic=False,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("Workflow state refresh failed after draft persist", order_id=order_id, error=str(exc))
    return persisted


def _dedupe_str_tokens(values: list[object] | None) -> list[str]:
    deduped: list[str] = []
    seen: set[str] = set()
    for value in values or []:
        token = str(value or "").strip()
        if token and token not in seen:
            seen.add(token)
            deduped.append(token)
    return deduped


def _slice_monthly_menu_entries_for_week(
    entries: object,
    *,
    week_start: date | None,
    week_end: date | None,
) -> list[dict[str, Any]]:
    normalized_entries = [item for item in (entries or []) if isinstance(item, dict)]
    if not isinstance(week_start, date) or not isinstance(week_end, date):
        return normalized_entries
    sliced: list[dict[str, Any]] = []
    for item in normalized_entries:
        menu_date = _parse_date_value(item.get("menu_date"))
        if isinstance(menu_date, date) and week_start <= menu_date <= week_end:
            sliced.append(item)
    return sliced


def _build_monthly_menu_diagnostics(
    *,
    week_id: str | None,
    facility_id: str | None,
) -> dict[str, Any]:
    normalized_week_id = str(week_id or "").strip() or None
    month_id, week_start, week_end = _parse_sheet_week_value(normalized_week_id)
    diagnostics: dict[str, Any] = {
        "month_id": month_id,
        "resolved_week_id": normalized_week_id,
        "order_codes": [],
        "row_codes": [],
        "global_entries_count": 0,
        "facility_entries_count": 0,
    }
    if not month_id:
        return diagnostics
    target_month_ids = _sheet_week_month_ids(normalized_week_id) or ([month_id] if month_id else [])
    try:
        global_menus: dict[str, dict[str, Any]] = {}
        facility_menus: dict[str, dict[str, Any]] = {}
        for target_month_id in target_month_ids:
            global_payload = menu_service.get_menu(target_month_id)
            if isinstance(global_payload, dict):
                global_menus[target_month_id] = global_payload
            facility_payload = (
                menu_service.get_menu_for_facility(target_month_id, facility_id)
                if str(facility_id or "").strip()
                else global_payload
            )
            if isinstance(facility_payload, dict):
                facility_menus[target_month_id] = facility_payload
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "Monthly menu diagnostics lookup failed",
            month_id=month_id,
            week_id=normalized_week_id,
            facility_id=facility_id,
            error=str(exc),
        )
        diagnostics["order_codes"] = ["monthly_menu_lookup_failed"]
        return diagnostics
    if len(global_menus) != len(target_month_ids):
        diagnostics["order_codes"] = ["monthly_menu_object_missing"]
        return diagnostics

    global_entries: list[dict[str, Any]] = []
    for target_month_id in target_month_ids:
        global_entries.extend(
            _slice_monthly_menu_entries_for_week(
                global_menus.get(target_month_id, {}).get("entries"),
                week_start=week_start,
                week_end=week_end,
            )
        )
    diagnostics["global_entries_count"] = len(global_entries)
    if not global_entries:
        diagnostics["order_codes"] = ["menu_entries_missing"]
        return diagnostics

    facility_entries: list[dict[str, Any]] = []
    for target_month_id in target_month_ids:
        facility_entries.extend(
            _slice_monthly_menu_entries_for_week(
                facility_menus.get(target_month_id, {}).get("entries") if isinstance(facility_menus.get(target_month_id), dict) else [],
                week_start=week_start,
                week_end=week_end,
            )
        )
    diagnostics["facility_entries_count"] = len(facility_entries)
    if str(facility_id or "").strip() and (len(facility_menus) != len(target_month_ids) or not facility_entries):
        diagnostics["order_codes"] = ["monthly_menu_facility_scope_missing"]
    return diagnostics


def _split_sheet_source(source: object) -> tuple[str | None, str | None]:
    normalized = str(source or "").strip()
    if not normalized:
        return None, None
    if "+" not in normalized:
        return normalized, None
    seed_source, enrichment_source = [item.strip() or None for item in normalized.split("+", 1)]
    return seed_source, enrichment_source


def _sheet_row_identity_key(fields: list[str], row: list[Any]) -> tuple[str, str, str] | None:
    if not isinstance(fields, list) or not isinstance(row, list):
        return None
    try:
        date_idx = fields.index("date_mmdd")
        daypart_idx = fields.index("daypart")
        menu_idx = fields.index("menu")
    except ValueError:
        return None
    parts = []
    for idx in (date_idx, daypart_idx, menu_idx):
        if idx >= len(row):
            return None
        token = str(row[idx] or "").strip()
        if not token:
            return None
        parts.append(token)
    return tuple(parts)


def _explicit_draft_row_identities(sheet: dict, rows: list) -> tuple[str, list[str]]:
    key = "physical_menu_row_ids" if "physical_menu_row_ids" in sheet else "row_ids"
    values = sheet.get(key)
    if not isinstance(values, list) or len(values) != len(rows):
        raise ValueError("saved_draft_row_identity_missing")
    if any(not isinstance(value, str) or not value.strip() or value != value.strip() for value in values):
        raise ValueError("saved_draft_row_identity_invalid")
    if len(set(values)) != len(values):
        raise ValueError("saved_draft_row_identity_duplicate")
    return key, values


def _merge_saved_draft_into_semantic_sheet(
    current_sheet: dict[str, Any] | None,
    fresh_sheet: dict[str, Any] | None,
    *,
    append_unmatched_current_rows: bool = True,
    merge_current_warnings: bool = True,
) -> dict[str, Any] | None:
    if not isinstance(current_sheet, dict) or not isinstance(fresh_sheet, dict):
        raise ValueError("saved_draft_row_identity_missing")
    current_fields = [str(field).strip() for field in (current_sheet.get("fields") or []) if str(field).strip()]
    fresh_fields = [str(field).strip() for field in (fresh_sheet.get("fields") or []) if str(field).strip()]
    fresh_rows = [list(row) for row in (fresh_sheet.get("rows") or []) if isinstance(row, list)]
    if not current_fields or not fresh_fields or not fresh_rows or not current_sheet.get("rows"):
        raise ValueError("saved_draft_row_identity_missing")
    if current_sheet.get("fields") != current_fields or fresh_sheet.get("fields") != fresh_fields or len(set(current_fields)) != len(current_fields) or len(set(fresh_fields)) != len(fresh_fields):
        raise ValueError("saved_draft_row_identity_field_invalid")
    if any(not isinstance(row, list) for row in (current_sheet.get("rows") or [])) or any(not isinstance(row, list) for row in (fresh_sheet.get("rows") or [])):
        raise ValueError("saved_draft_row_identity_invalid")
    if any(len(row) != len(current_fields) for row in (current_sheet.get("rows") or [])) or any(len(row) != len(fresh_fields) for row in fresh_rows):
        raise ValueError("saved_draft_row_identity_incomplete_row")

    current_rows = [list(row) for row in current_sheet["rows"]]
    current_identity_kind, current_keys = _explicit_draft_row_identities(current_sheet, current_rows)
    fresh_identity_kind, fresh_keys = _explicit_draft_row_identities(fresh_sheet, fresh_rows)
    if current_identity_kind != fresh_identity_kind:
        raise ValueError("saved_draft_row_identity_incompatible")
    # Row IDs remain presentation identities; physical IDs, when declared, own
    # the join. Neither identity is reconstructed from a name or row position.
    _, current_row_ids = _explicit_draft_row_identities({"row_ids": current_sheet.get("row_ids")}, current_rows)
    _, fresh_row_ids = _explicit_draft_row_identities({"row_ids": fresh_sheet.get("row_ids")}, fresh_rows)

    current_index = {field: idx for idx, field in enumerate(current_fields)}
    fresh_index = {field: idx for idx, field in enumerate(fresh_fields)}
    if any(field not in fresh_index for field in current_fields):
        raise ValueError("saved_draft_row_identity_unmapped_edit")
    authoritative_shell = (
        _fresh_sheet_has_authoritative_weekly_shell(fresh_sheet)
        and _fields_compatible_for_authoritative_weekly_shell_rebase(current_fields, fresh_fields)
    )
    shell_fields = {"date_mmdd", "daypart", "menu"} if authoritative_shell else set()
    current_quantity_fields = [field for field in current_fields if field.startswith("qty.")]
    fresh_quantity_fields = [field for field in fresh_fields if field.startswith("qty.")]
    shared_quantity_fields = [
        field
        for field in current_quantity_fields
        if field.startswith("qty.") and field in fresh_index
    ]
    current_by_key: dict[str, tuple[list[Any], str]] = {}
    for idx, row in enumerate(current_rows):
        row_key = current_keys[idx]
        row_id = current_row_ids[idx]
        current_by_key[row_key] = (row, row_id)

    unmatched_keys = set(current_keys) - set(fresh_keys)
    if unmatched_keys and (not append_unmatched_current_rows or current_identity_kind == "physical_menu_row_ids"):
        raise ValueError("saved_draft_row_identity_unresolved")
    fresh_labels = {_sheet_row_identity_key(fresh_fields, row) for row in fresh_rows}
    if any(_sheet_row_identity_key(current_fields, current_by_key[key][0]) in fresh_labels for key in unmatched_keys):
        raise ValueError("saved_draft_row_identity_ambiguous")

    merged_rows: list[list[Any]] = []
    merged_row_ids: list[str] = []
    matched_keys: set[str] = set()
    for idx, fresh_row in enumerate(fresh_rows):
        row_key = fresh_keys[idx]
        merged_row = list(fresh_row)
        merged_row_id = fresh_row_ids[idx]
        if row_key in current_by_key:
            current_row, current_row_id = current_by_key[row_key]
            if current_identity_kind == "row_ids" and _sheet_row_identity_key(current_fields, current_row) != _sheet_row_identity_key(fresh_fields, fresh_row):
                raise ValueError("saved_draft_row_identity_changed")
            matched_keys.add(row_key)
            for field_name in fresh_quantity_fields:
                if field_name in shared_quantity_fields:
                    continue
                fresh_idx = fresh_index[field_name]
                merged_row[fresh_idx] = ""
            for field_name, current_idx in current_index.items():
                fresh_idx = fresh_index[field_name]
                current_value = current_row[current_idx]
                if field_name.startswith("qty."):
                    merged_row[fresh_idx] = current_value
                elif _is_aux_sheet_field(field_name):
                    continue
                elif field_name in shell_fields:
                    continue
                else:
                    merged_row[fresh_idx] = current_value
            merged_row_id = current_row_id
        merged_rows.append(merged_row)
        merged_row_ids.append(merged_row_id)

    if append_unmatched_current_rows:
        for row_key, (current_row, current_row_id) in current_by_key.items():
            if row_key in matched_keys:
                continue
            appended = [""] * len(fresh_fields)
            for field_name, current_idx in current_index.items():
                fresh_idx = fresh_index[field_name]
                appended[fresh_idx] = current_row[current_idx]
            merged_rows.append(appended)
            merged_row_ids.append(current_row_id)

    if len(set(merged_row_ids)) != len(merged_row_ids):
        raise ValueError("saved_draft_row_identity_duplicate")

    merged_warnings: list[str] = []
    warning_sources: list[Any] = []
    if merge_current_warnings:
        warning_sources.extend(list(current_sheet.get("warnings") or []))
    warning_sources.extend(list(fresh_sheet.get("warnings") or []))
    for warning in warning_sources:
        token = str(warning or "").strip()
        if token and token not in merged_warnings:
            merged_warnings.append(token)

    merged = dict(fresh_sheet)
    merged["rows"] = merged_rows
    merged["row_ids"] = merged_row_ids
    merged["warnings"] = merged_warnings
    if current_identity_kind == "physical_menu_row_ids":
        for sheet in (current_sheet, fresh_sheet):
            if "physical_menu_row_count" in sheet and (type(sheet["physical_menu_row_count"]) is not int or sheet["physical_menu_row_count"] != len(sheet["physical_menu_row_ids"])):
                raise ValueError("saved_draft_row_identity_invalid")
        if "physical_menu_row_count" in current_sheet and "physical_menu_row_count" not in merged:
            if len(current_keys) != len(fresh_keys):
                raise ValueError("saved_draft_row_identity_unresolved")
            merged["physical_menu_row_count"] = current_sheet["physical_menu_row_count"]
    ui_mode = str(current_sheet.get("ui_mode") or fresh_sheet.get("ui_mode") or "").strip()
    if ui_mode:
        merged["ui_mode"] = ui_mode
    return merged


_SEMANTIC_REFRESH_PRUNE_BLOCKERS = {
    "week_unresolved",
    "menu_entries_missing",
    "sheet_fields_not_found",
    "sheet_fields_duplicate",
    "sheet_template_field_invalid",
    "sheet_quantity_columns_missing",
    "sheet_quantity_column_unmapped",
    "sheet_week_dates_incomplete",
    "week_menu_date_mismatch",
    "sheet_date_mismatch",
    "sheet_canonical_mismatch",
    "sheet_suspicious_blank_row",
    "ocr_evidence_recovery_required",
    "template_resolution_blocked",
    "template_unresolved",
    "auto_apply_blocked",
}


def _fresh_sheet_has_authoritative_weekly_shell(sheet: dict[str, Any] | None) -> bool:
    if not isinstance(sheet, dict):
        return False
    if not _source_uses_weekly_menu_shell(sheet.get("source")):
        return False
    fields = [str(field).strip() for field in (sheet.get("fields") or []) if str(field).strip()]
    rows = _sanitize_semantic_sheet_rows(
        rows_payload=sheet.get("rows"),
        fields=fields,
    )
    required = ["date_mmdd", "daypart", "menu"]
    index = {field: idx for idx, field in enumerate(fields)}
    if any(field not in index for field in required):
        return False
    if not rows:
        return False
    last_required_idx = max(index[field] for field in required)
    for row in rows:
        if len(row) <= last_required_idx:
            return False
        if any(str(row[index[field]] or "").strip() == "" for field in required):
            return False
    return True


def _is_display_only_sheet_field(field: object) -> bool:
    return _is_aux_sheet_field(field) or _is_sheet_note_field(field)


def _fields_compatible_for_authoritative_weekly_shell_rebase(
    current_fields: list[str],
    fresh_fields: list[str],
) -> bool:
    if not current_fields or not fresh_fields:
        return False
    shell_fields = {"date_mmdd", "daypart", "menu"}
    current_core = {
        field
        for field in current_fields
        if field in shell_fields or field.startswith("qty.")
    }
    fresh_core = {
        field
        for field in fresh_fields
        if field in shell_fields or field.startswith("qty.")
    }
    if current_core != fresh_core:
        return False
    for field in current_fields:
        if field in shell_fields or field.startswith("qty.") or _is_display_only_sheet_field(field):
            continue
        return False
    for field in fresh_fields:
        if field in shell_fields or field.startswith("qty.") or _is_display_only_sheet_field(field):
            continue
        return False
    return True


def _draft_requires_authoritative_aux_rebase(
    current_sheet: dict[str, Any] | None,
    fresh_sheet: dict[str, Any] | None,
) -> bool:
    if not isinstance(current_sheet, dict) or not isinstance(fresh_sheet, dict):
        return False
    if not _fresh_sheet_has_authoritative_weekly_shell(fresh_sheet):
        return False
    current_fields = [str(field).strip() for field in (current_sheet.get("fields") or []) if str(field).strip()]
    fresh_fields = [str(field).strip() for field in (fresh_sheet.get("fields") or []) if str(field).strip()]
    if not _fields_compatible_for_authoritative_weekly_shell_rebase(current_fields, fresh_fields):
        return False
    aux_fields = [
        field
        for field in fresh_fields
        if _is_aux_sheet_field(field) and field in current_fields
    ]
    if not aux_fields:
        return False
    current_rows = _sanitize_semantic_sheet_rows(
        rows_payload=current_sheet.get("rows"),
        fields=current_fields,
    )
    fresh_rows = _sanitize_semantic_sheet_rows(
        rows_payload=fresh_sheet.get("rows"),
        fields=fresh_fields,
    )
    if not current_rows or not fresh_rows:
        return False
    current_index = {field: idx for idx, field in enumerate(current_fields)}
    fresh_index = {field: idx for idx, field in enumerate(fresh_fields)}
    current_by_key: dict[tuple[str, str, str], list[str]] = {}
    for row in current_rows:
        row_key = _sheet_row_identity_key(current_fields, row)
        if row_key is None:
            continue
        current_by_key[row_key] = row
    for fresh_row in fresh_rows:
        row_key = _sheet_row_identity_key(fresh_fields, fresh_row)
        if row_key is None or row_key not in current_by_key:
            continue
        current_row = current_by_key[row_key]
        for field in aux_fields:
            current_idx = current_index.get(field)
            fresh_idx = fresh_index.get(field)
            if current_idx is None or fresh_idx is None:
                continue
            current_value = (
                _field_value_to_str(current_row[current_idx]).strip()
                if current_idx < len(current_row)
                else ""
            )
            fresh_value = (
                _field_value_to_str(fresh_row[fresh_idx]).strip()
                if fresh_idx < len(fresh_row)
                else ""
            )
            if fresh_value and current_value != fresh_value:
                return True
    return False


def _draft_requires_authoritative_schema_upgrade(
    current_sheet: dict[str, Any] | None,
    fresh_sheet: dict[str, Any] | None,
) -> bool:
    if not isinstance(current_sheet, dict) or not isinstance(fresh_sheet, dict):
        return False
    current_fields = [str(field).strip() for field in (current_sheet.get("fields") or []) if str(field).strip()]
    fresh_fields = [str(field).strip() for field in (fresh_sheet.get("fields") or []) if str(field).strip()]
    if not _fields_compatible_for_authoritative_weekly_shell_rebase(current_fields, fresh_fields):
        return False
    return current_fields != fresh_fields or _draft_requires_authoritative_aux_rebase(
        current_sheet,
        fresh_sheet,
    )


def _should_prune_unmatched_rows_on_semantic_refresh(draft: dict[str, Any] | None) -> bool:
    if not isinstance(draft, dict):
        return False
    draft_state = str(draft.get("draft_state") or "").strip().lower()
    if draft_state == "auto_apply_blocked":
        return True
    blockers = {
        str(item).strip()
        for item in (draft.get("blockers_json") or [])
        if str(item).strip()
    }
    return bool(blockers & _SEMANTIC_REFRESH_PRUNE_BLOCKERS)


def _filter_blockers_for_semantic_refresh(blockers: list[str] | None) -> list[str]:
    preserved: list[str] = []
    seen: set[str] = set()
    for item in blockers or []:
        token = str(item or "").strip()
        if not token or token in _SEMANTIC_REFRESH_PRUNE_BLOCKERS or token in seen:
            continue
        seen.add(token)
        preserved.append(token)
    return preserved


def _merge_current_draft_quantity_values_into_semantic_sheet(
    current_sheet: dict[str, Any] | None,
    fresh_sheet: dict[str, Any] | None,
    *,
    copy_shared_quantity_values: bool = False,
) -> dict[str, Any] | None:
    if not isinstance(current_sheet, dict) or not isinstance(fresh_sheet, dict):
        raise ValueError("saved_draft_row_identity_missing")

    current_fields = [str(field).strip() for field in (current_sheet.get("fields") or []) if str(field).strip()]
    fresh_fields = [str(field).strip() for field in (fresh_sheet.get("fields") or []) if str(field).strip()]
    current_rows = [list(row) for row in (current_sheet.get("rows") or []) if isinstance(row, list)]
    fresh_rows = [list(row) for row in (fresh_sheet.get("rows") or []) if isinstance(row, list)]
    if not current_fields or not fresh_fields or not current_rows or not fresh_rows:
        raise ValueError("saved_draft_row_identity_missing")
    current_kind, current_keys = _explicit_draft_row_identities(current_sheet, current_rows)
    fresh_kind, fresh_keys = _explicit_draft_row_identities(fresh_sheet, fresh_rows)
    if current_kind != fresh_kind or set(current_keys) != set(fresh_keys):
        raise ValueError("saved_draft_row_identity_unresolved")
    # Both legacy flag values preserve exact shared fields. The flag never
    # authorizes a positional pairing between different quantity fields.
    return _merge_saved_draft_into_semantic_sheet(
        current_sheet, fresh_sheet, append_unmatched_current_rows=False,
        merge_current_warnings=False,
    )


def get_latest_sheet_draft(
    order_id: str,
    *,
    backfill_from_revision: bool = True,
    upgrade_generic_from_sheet: bool = False,
) -> Optional[dict]:
    # `get_latest_sheet_draft` is the persisted-draft read path only.
    # Current semantic/editor surfaces must use `get_current_sheet_context`.
    _ = backfill_from_revision
    _ = upgrade_generic_from_sheet
    return draft_sheet_service.get_selected_sheet_draft(order_id)


def _build_transient_draft_record(
    order_id: str,
    sheet_payload: dict[str, Any] | None,
) -> dict[str, Any] | None:
    if not isinstance(sheet_payload, dict):
        return None
    blockers = _dedupe_str_tokens(sheet_payload.get("blockers") or [])
    warnings = _dedupe_str_tokens(sheet_payload.get("warnings") or [])
    draft_state = str(
        sheet_payload.get("draft_state")
        or ("draft_blocked" if blockers else "draft_ready")
    ).strip() or ("draft_blocked" if blockers else "draft_ready")
    return {
        "id": None,
        "order_id": order_id,
        "base_evidence_run_id": sheet_payload.get("base_evidence_run_id"),
        "base_template_resolution_id": str(sheet_payload.get("base_template_resolution_id") or "").strip() or None,
        "base_menu_snapshot_id": None,
        "draft_sheet_json": sheet_payload,
        "draft_state": draft_state,
        "blockers_json": blockers,
        "warnings_json": warnings,
        "latest_patch_candidate_id": None,
        "edited_by": None,
        "edited_at": None,
        "created_at": None,
    }


def _draft_is_reparse_candidate_only(draft: dict[str, Any] | None) -> bool:
    if not isinstance(draft, dict):
        return False
    draft_payload = (
        draft.get("draft_sheet_json")
        if isinstance(draft.get("draft_sheet_json"), dict)
        else draft
    )
    source = str((draft_payload or {}).get("source") or "").strip()
    edited_by = str(draft.get("edited_by") or "").strip()
    latest_patch_candidate_id = str(draft.get("latest_patch_candidate_id") or "").strip()
    return (
        source == "reparse_candidate"
        or edited_by == "reparse-reject-candidate"
        or latest_patch_candidate_id == "reparse-candidate"
    )


_AUTO_REBUILT_DRAFT_EDITORS = {
    "facility-schema-rebase",
    "facility-selection-refresh",
    "facility-template-columns-save",
    "semantic-sheet-refresh",
    "semantic-sheet-upgrade",
    "legacy-revision-backfill",
    "rerun-ocr-evidence",
}
