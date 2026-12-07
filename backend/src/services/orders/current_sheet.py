"""Authoritative current-sheet selection, hydration, and rebuilding."""

from typing import Any, Optional
from pathlib import Path
from copy import deepcopy
import json
from datetime import datetime
from src.db import session_scope
from src.models.order import Order
from src.models.order_ocr_evidence_run import OrderOcrEvidenceRun  # noqa: F401
from src.models.order_sheet_draft import OrderSheetDraft  # noqa: F401
from src.services import (
    apply_gate_service,
    ocr_evidence_service,
    draft_sheet_service,
    order_current_state_service,
)
from src.services import workflow_state_service
from src.services.template_field_schema_service import (
    quantity_field_identities_for_fields,
    QuantitySchemaError,
)
from src.services.workflow_attempt_guard_service import snapshots_equal
from .drafts import (
    _AUTO_REBUILT_DRAFT_EDITORS,
    _build_monthly_menu_diagnostics,
    _build_transient_draft_record,
    _dedupe_str_tokens,
    _draft_is_reparse_candidate_only,
    _draft_requires_authoritative_schema_upgrade,
    _explicit_draft_row_identities,
    _filter_blockers_for_semantic_refresh,
    _merge_current_draft_quantity_values_into_semantic_sheet,
    _merge_saved_draft_into_semantic_sheet,
    _should_prune_unmatched_rows_on_semantic_refresh,
    _split_sheet_source,
    persist_sheet_draft,
)
from .hakodate import HAKODATE_EVIDENCE_PROJECTION_VERSION, _build_hakodate_weekly_menu_base_sheet
from .order_config import _read_order_authored_facility_config, _resolve_effective_sheet_template
from .primitives import (
    _build_sheet_fields_and_indexes,
    _draft_fields_look_generic,
    _field_label,
    _normalize_compare_timestamp,
    _normalize_sheet_week_value,
    _parse_iso_datetime_value,
    _row_fields_from_template,
    _sanitize_revision_rows,
    _sheet_header_from_template,
    _snapshot_raw_ocr_payload,
)
from .projection import _extract_first_pass_rows_from_payload
from .repository import _resolve_active_ocr_evidence_run, get_ocr_evidence_run, get_order_by_id
from .revisions import _current_sheet_revision_id_from_artifact, _select_order_sheet_revision
from .runtime import (
    _capture_synchronous_cache_write_input,
    _synchronous_draft_input_matches,
    _workflow_ocr_attempt_id,
    _workflow_ocr_job_id,
    _workflow_ocr_revision,
)
from .sheet_review import _review_reason_details, _review_reason_message


def _maybe_refresh_semantic_sheet_draft(
    order_id: str,
    draft: dict[str, Any] | None,
) -> dict[str, Any] | None:
    synchronous_write_input = _capture_synchronous_cache_write_input(order_id)
    if not _synchronous_draft_input_matches(synchronous_write_input, draft):
        return None
    if not isinstance(draft, dict):
        return draft
    if _draft_record_has_forced_repair_mode(draft):
        return draft
    draft_sheet_json = draft.get("draft_sheet_json")
    if not isinstance(draft_sheet_json, dict):
        return draft
    fresh_sheet = _build_best_available_semantic_draft(
        order_id, use_saved_draft=False, evidence_run_override=synchronous_write_input["evidence"],
    )
    if not isinstance(fresh_sheet, dict) or _draft_fields_look_generic(fresh_sheet.get("fields")):
        return draft
    clean_saved_draft = apply_gate_service.has_clean_saved_draft(draft)
    prune_unmatched_rows = _should_prune_unmatched_rows_on_semantic_refresh(draft)
    try:
        merged_sheet = _merge_saved_draft_into_semantic_sheet(
            draft_sheet_json,
            fresh_sheet,
            append_unmatched_current_rows=not prune_unmatched_rows,
            merge_current_warnings=False,
        )
    except ValueError as exc:
        if not str(exc).startswith("saved_draft_row_identity_"):
            raise
        blocked = deepcopy(draft)
        blocked["draft_state"] = "draft_blocked"
        blocked["blockers_json"] = [*list(blocked.get("blockers_json") or []), str(exc)]
        return blocked
    if not isinstance(merged_sheet, dict):
        return draft
    current_blockers = [str(item).strip() for item in (draft.get("blockers_json") or []) if str(item).strip()]
    current_warning_rows = [str(item).strip() for item in (draft.get("warnings_json") or []) if str(item).strip()]
    next_blockers = _filter_blockers_for_semantic_refresh(
        current_blockers
    )
    if prune_unmatched_rows:
        next_warnings = [str(item).strip() for item in (merged_sheet.get("warnings") or []) if str(item).strip()]
    else:
        next_warnings = list(current_warning_rows)
        merged_sheet["warnings"] = list(next_warnings)
    if (
        draft_sheet_json.get("fields") == merged_sheet.get("fields")
        and draft_sheet_json.get("header") == merged_sheet.get("header")
        and draft_sheet_json.get("rows") == merged_sheet.get("rows")
        and (
            prune_unmatched_rows is False
            or [str(item).strip() for item in (draft_sheet_json.get("warnings") or []) if str(item).strip()] == next_warnings
        )
        and current_blockers == next_blockers
        and current_warning_rows == next_warnings
    ):
        return draft
    refreshed = persist_sheet_draft(
        order_id=order_id,
        draft_sheet_json=merged_sheet,
        draft_state=str(draft.get("draft_state") or "draft_ready").strip() or "draft_ready",
        blockers=next_blockers,
        warnings=next_warnings,
        latest_patch_candidate_id=str(draft.get("latest_patch_candidate_id") or "").strip() or None,
        edited_by="semantic-sheet-refresh",
        synchronous_write_input=synchronous_write_input,
    )
    return refreshed if isinstance(refreshed, dict) else None


def _build_best_available_semantic_draft_with_error(
    order_id: str,
    *,
    use_saved_draft: bool = True,
    evidence_run_override: dict[str, Any] | None = None,
) -> tuple[Optional[dict[str, Any]], Optional[str]]:
    return get_ocr_sheet(
        order_id, use_saved_draft=use_saved_draft,
        evidence_run_override=evidence_run_override,
    )


def _build_best_available_semantic_draft(
    order_id: str,
    *,
    use_saved_draft: bool = True,
    evidence_run_override: dict[str, Any] | None = None,
) -> Optional[dict[str, Any]]:
    draft_payload, error = _build_best_available_semantic_draft_with_error(
        order_id,
        use_saved_draft=use_saved_draft,
        evidence_run_override=evidence_run_override,
    )
    if error:
        raise ValueError(error)
    return draft_payload


def build_initial_sheet_draft(order_id: str) -> Optional[dict]:
    payload, error = get_ocr_sheet(order_id, use_saved_draft=False)
    if error:
        raise ValueError(error)
    return payload


_AUTHORITATIVE_CURRENT_SHEET_EDITORS = {
    "manual-weekly-menu-overwrite",
    "manual-facility-schema-overwrite",
    "switch-evidence",
}


_AUTHORITATIVE_CURRENT_SHEET_SOURCES = {
    "edited_sheet_exact",
    "hakodate_ocr_evidence_sheet",
    "manual_draft",
    "draft_sheet",
}


_NON_AUTHORITATIVE_CURRENT_SHEET_SOURCES = {
    "ocr_evidence",
    "legacy_cache",
    "edited_sheet",
    "review_blocked",
    "weekly_menu",
    "weekly_menu+ocr_payload",
    "weekly_menu_blocked",
    "ocr_sheet",
    "reparse_candidate",
}


_FORCED_WEEKLY_MENU_REPAIR_MODE = "forced_weekly_menu_overwrite"


_FORCED_FACILITY_SCHEMA_REPAIR_MODE = "forced_facility_schema_overwrite"


_FORCED_REPAIR_MODES = {
    _FORCED_WEEKLY_MENU_REPAIR_MODE,
    _FORCED_FACILITY_SCHEMA_REPAIR_MODE,
}


def _draft_payload_repair_mode(draft_payload: dict[str, Any] | None) -> str | None:
    if not isinstance(draft_payload, dict):
        return None
    direct_mode = str(draft_payload.get("repair_mode") or "").strip()
    if direct_mode:
        return direct_mode
    repair_metadata = draft_payload.get("repair_metadata")
    if isinstance(repair_metadata, dict):
        return str(repair_metadata.get("mode") or "").strip() or None
    return None


def _draft_record_has_forced_repair_mode(draft_record: dict[str, Any] | None) -> bool:
    if not isinstance(draft_record, dict):
        return False
    draft_payload = (
        draft_record.get("draft_sheet_json")
        if isinstance(draft_record.get("draft_sheet_json"), dict)
        else draft_record
    )
    return _draft_payload_repair_mode(draft_payload) in _FORCED_REPAIR_MODES


def _draft_record_has_semantic_sheet_contract(
    draft_record: dict[str, Any] | None,
) -> bool:
    if not isinstance(draft_record, dict):
        return False
    draft_payload = (
        draft_record.get("draft_sheet_json")
        if isinstance(draft_record.get("draft_sheet_json"), dict)
        else draft_record
    )
    if not isinstance(draft_payload, dict):
        return False
    fields = list(draft_payload.get("fields") or [])
    rows = draft_payload.get("rows")
    if not apply_gate_service.sheet_fields_are_semantic(fields):
        return False
    return isinstance(rows, list) and len(rows) > 0


def _draft_record_is_selected_saved_sheet(draft_record: dict[str, Any] | None) -> bool:
    if not isinstance(draft_record, dict) or draft_record.get("draft_state") != "saved":
        return False
    order_id = draft_record.get("order_id")
    if not order_id or not draft_record.get("id"):
        return False
    selected = draft_sheet_service.get_selected_sheet_draft(order_id)
    return isinstance(selected, dict) and snapshots_equal(selected, draft_record)


def _draft_record_is_authoritative_current_sheet(
    draft_record: dict[str, Any] | None,
) -> bool:
    if not isinstance(draft_record, dict):
        return False
    if not str(draft_record.get("id") or "").strip():
        return False
    if _draft_is_reparse_candidate_only(draft_record):
        return False
    if (draft_record.get("draft_sheet_json") or {}).get("adopted") is False:
        return False
    if draft_record.get("draft_state") == "saved":
        return _draft_record_is_selected_saved_sheet(draft_record)
    if _draft_record_has_forced_repair_mode(draft_record):
        return True
    draft_payload = (
        draft_record.get("draft_sheet_json")
        if isinstance(draft_record.get("draft_sheet_json"), dict)
        else draft_record
    )
    source = str((draft_payload or {}).get("source") or "").strip()
    edited_by = str(draft_record.get("edited_by") or "").strip()
    has_semantic_sheet_contract = _draft_record_has_semantic_sheet_contract(draft_record)
    if edited_by in _AUTO_REBUILT_DRAFT_EDITORS:
        return False
    if edited_by in _AUTHORITATIVE_CURRENT_SHEET_EDITORS:
        return True
    if source in _AUTHORITATIVE_CURRENT_SHEET_SOURCES:
        return True
    if source in _NON_AUTHORITATIVE_CURRENT_SHEET_SOURCES:
        return has_semantic_sheet_contract
    if has_semantic_sheet_contract:
        return True
    return apply_gate_service.has_clean_saved_draft(draft_record)


def _blank_quantity_values_in_sheet_payload(
    sheet_payload: dict[str, Any] | None,
) -> dict[str, Any] | None:
    if not isinstance(sheet_payload, dict):
        return None
    fields = [
        str(field).strip()
        for field in (sheet_payload.get("fields") or [])
        if str(field).strip()
    ]
    quantity_indexes = [
        idx for idx, field in enumerate(fields) if field.startswith("qty.")
    ]
    if not quantity_indexes:
        return dict(sheet_payload)
    blanked_rows: list[list[Any]] = []
    for row in (sheet_payload.get("rows") or []):
        if not isinstance(row, list):
            continue
        current = list(row)
        for idx in quantity_indexes:
            while len(current) <= idx:
                current.append("")
            current[idx] = ""
        blanked_rows.append(current)
    blanked = dict(sheet_payload)
    blanked["rows"] = blanked_rows
    return blanked


def _load_latest_quantity_preservation_source_draft(
    order_id: str,
    *,
    fallback_draft: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    if isinstance(fallback_draft, dict):
        if _draft_record_is_authoritative_current_sheet(fallback_draft):
            return fallback_draft
    normalized_order_id = str(order_id or "").strip()
    if not normalized_order_id:
        return fallback_draft if isinstance(fallback_draft, dict) else None
    selected = draft_sheet_service.get_selected_sheet_draft(normalized_order_id)
    return selected if _draft_record_is_authoritative_current_sheet(selected) else None


def _load_current_sheet_facility_template(
    facility_id: str | None,
    *,
    order_id: str | None = None,
    ocr_payload: dict[str, Any] | None = None,
    draft_template_id: str | None = None,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    facility_config, template, _template_id, _template_error = _resolve_effective_sheet_template(
        order_id=order_id,
        facility_id=facility_id,
        ocr_payload=ocr_payload,
        draft_template_id=draft_template_id,
        allow_workflow_resolution=False,
        log_context="Facility config lookup failed for current sheet template",
    )
    return facility_config, template


def _current_sheet_schema_snapshot_for_facility(
    facility_id: str | None,
    *,
    order_id: str | None = None,
    ocr_payload: dict[str, Any] | None = None,
    draft_template_id: str | None = None,
) -> dict[str, Any] | None:
    _facility_config, template = _load_current_sheet_facility_template(
        facility_id,
        order_id=order_id,
        ocr_payload=ocr_payload,
        draft_template_id=draft_template_id,
    )
    if not isinstance(template, dict):
        return None
    fields, _field_index = _build_sheet_fields_and_indexes(template)
    if not fields:
        return None
    return {
        "fields": fields,
        "header": _sheet_header_from_template(fields, template),
    }


def _resolve_draft_record_base_evidence_run(
    draft_record: dict[str, Any] | None,
) -> dict[str, Any] | None:
    if not isinstance(draft_record, dict):
        return None
    evidence_run_id = str(draft_record.get("base_evidence_run_id") or "").strip()
    if not evidence_run_id:
        return None
    evidence_run = get_ocr_evidence_run(evidence_run_id)
    return evidence_run if isinstance(evidence_run, dict) else None


def _resolve_evidence_run_template_resolution_id(
    evidence_run: dict[str, Any] | None,
) -> str | None:
    if not isinstance(evidence_run, dict):
        return None
    payload_json = evidence_run.get("payload_json")
    if not isinstance(payload_json, dict):
        return None
    resolution = payload_json.get("template_resolution")
    if not isinstance(resolution, dict):
        return None
    return (
        str(resolution.get("resolved_template_id") or resolution.get("template_id") or "").strip()
        or None
    )


def _persist_sheet_draft_with_base_evidence(
    *,
    order_id: str,
    draft_sheet_json: dict[str, Any],
    draft_state: str = "draft_ready",
    blockers: list[str] | None = None,
    warnings: list[str] | None = None,
    latest_patch_candidate_id: str | None = None,
    edited_by: str | None = None,
    evidence_run_override: dict[str, Any] | None = None,
    base_evidence_run_id_override: str | None = None,
    base_template_resolution_id_override: str | None = None,
    workflow_job_id: str | None = None,
    synchronous_write_input: dict[str, Any] | None = None,
    write_session: Any = None,
) -> dict[str, Any] | None:
    if isinstance(synchronous_write_input, dict):
        captured_evidence = synchronous_write_input.get("evidence")
        if not isinstance(captured_evidence, dict):
            return None
        if evidence_run_override is not None and evidence_run_override != captured_evidence:
            return None
        if base_evidence_run_id_override and base_evidence_run_id_override != captured_evidence.get("id"):
            return None
        evidence_run_override = captured_evidence
    base_evidence_run_id = str(base_evidence_run_id_override or "").strip() or None
    base_template_resolution_id = str(base_template_resolution_id_override or "").strip() or None
    template_version_id = None
    if not isinstance(evidence_run_override, dict) and base_evidence_run_id:
        evidence_run_override = get_ocr_evidence_run(base_evidence_run_id)
    if isinstance(evidence_run_override, dict):
        evidence_id = str(evidence_run_override.get("id") or "").strip()
        if not evidence_id or (base_evidence_run_id and base_evidence_run_id != evidence_id):
            return None
        base_evidence_run_id = evidence_id
        template_version_id = str(evidence_run_override.get("template_version_id") or "").strip() or None
        evidence_resolution_id = _resolve_evidence_run_template_resolution_id(evidence_run_override)
        if base_template_resolution_id and base_template_resolution_id != evidence_resolution_id:
            return None
        base_template_resolution_id = evidence_resolution_id
    if not isinstance(evidence_run_override, dict) or evidence_run_override.get("order_id") != order_id:
        return None
    captured_job_id = workflow_job_id or _workflow_ocr_job_id.get()
    if _workflow_ocr_attempt_id.get() is not None and not captured_job_id:
        return None
    if not captured_job_id and synchronous_write_input is None:
        return None
    return draft_sheet_service.persist_sheet_draft(
        order_id=order_id,
        draft_sheet_json=draft_sheet_json,
        base_evidence_run_id=base_evidence_run_id,
        template_version_id=template_version_id,
        base_template_resolution_id=base_template_resolution_id,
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


def _draft_payload_has_hakodate_evidence_projection(draft_record: dict[str, Any] | None) -> bool:
    if not isinstance(draft_record, dict):
        return False
    payload = draft_record.get("draft_sheet_json")
    if not isinstance(payload, dict):
        payload = draft_record
    projection = payload.get("hakodate_evidence_projection")
    if not isinstance(projection, dict):
        return False
    version = str(projection.get("version") or payload.get("hakodate_projection_version") or "").strip()
    if version and version != HAKODATE_EVIDENCE_PROJECTION_VERSION:
        return False
    metrics = projection.get("metrics")
    return str(payload.get("source") or "").strip() == "hakodate_ocr_evidence_sheet" and isinstance(metrics, dict)


def _rebase_draft_record_to_facility_schema(
    order_id: str,
    draft_record: dict[str, Any] | None,
    *,
    edited_by: str,
    synchronous_write_input: dict[str, Any] | None,
) -> dict[str, Any] | None:
    if not _synchronous_draft_input_matches(synchronous_write_input, draft_record):
        return None
    if not isinstance(draft_record, dict):
        return None
    if _draft_record_has_forced_repair_mode(draft_record):
        return draft_record
    draft_sheet_json = (
        draft_record.get("draft_sheet_json")
        if isinstance(draft_record.get("draft_sheet_json"), dict)
        else draft_record
    )
    if not isinstance(draft_sheet_json, dict):
        return draft_record
    rebase_required, rebuilt_sheet = _draft_record_requires_current_sheet_semantic_rebase(
        order_id,
        draft_record,
        evidence_run_override=synchronous_write_input["evidence"],
        synchronous_write_input=synchronous_write_input,
    )
    if not rebase_required:
        return draft_record
    clean_saved_draft = apply_gate_service.has_clean_saved_draft(draft_record)
    try:
        _explicit_draft_row_identities(draft_sheet_json, draft_sheet_json.get("rows") or [])
        _explicit_draft_row_identities({"row_ids": draft_sheet_json.get("row_ids")}, draft_sheet_json.get("rows") or [])
        if rebuilt_sheet is None:
            rebuilt_sheet = _build_fresh_semantic_sheet_for_draft_rebase(
                order_id, draft_record, evidence_run_override=synchronous_write_input["evidence"],
                synchronous_write_input=synchronous_write_input,
            )
        if not isinstance(rebuilt_sheet, dict):
            return None
        rebased_sheet = _merge_saved_draft_into_semantic_sheet(
            draft_sheet_json,
            rebuilt_sheet,
            append_unmatched_current_rows=(
                not _should_prune_unmatched_rows_on_semantic_refresh(draft_record)
            ),
            merge_current_warnings=not clean_saved_draft,
        )
    except ValueError as exc:
        if not str(exc).startswith("saved_draft_row_identity_"):
            raise
        blocked = deepcopy(draft_record)
        blocked["draft_state"] = "draft_blocked"
        blocked["blockers_json"] = [*list(blocked.get("blockers_json") or []), str(exc)]
        return blocked
    if not isinstance(rebased_sheet, dict):
        return draft_record
    if clean_saved_draft:
        rebased_sheet = dict(rebased_sheet)
        rebased_sheet["warnings"] = []
    evidence_run_override = synchronous_write_input["evidence"]
    current_blockers = [str(item).strip() for item in (draft_record.get("blockers_json") or []) if str(item).strip()]
    current_warnings = [str(item).strip() for item in (draft_record.get("warnings_json") or []) if str(item).strip()]
    next_blockers = _filter_blockers_for_semantic_refresh(current_blockers)
    next_warnings = (
        [str(item).strip() for item in (rebased_sheet.get("warnings") or []) if str(item).strip()]
        if not clean_saved_draft
        else []
    )
    if (
        draft_sheet_json.get("fields") == rebased_sheet.get("fields")
        and draft_sheet_json.get("header") == rebased_sheet.get("header")
        and draft_sheet_json.get("rows") == rebased_sheet.get("rows")
        and draft_sheet_json.get("row_ids") == rebased_sheet.get("row_ids")
        and draft_sheet_json.get("physical_menu_row_ids") == rebased_sheet.get("physical_menu_row_ids")
        and draft_sheet_json.get("physical_menu_row_count") == rebased_sheet.get("physical_menu_row_count")
        and current_blockers == next_blockers
        and current_warnings == next_warnings
    ):
        return draft_record
    persisted = _persist_sheet_draft_with_base_evidence(
        order_id=order_id,
        draft_sheet_json=rebased_sheet,
        draft_state=str(draft_record.get("draft_state") or "draft_ready").strip() or "draft_ready",
        blockers=next_blockers,
        warnings=next_warnings,
        latest_patch_candidate_id=str(draft_record.get("latest_patch_candidate_id") or "").strip() or None,
        edited_by=edited_by,
        evidence_run_override=evidence_run_override,
        base_evidence_run_id_override=str(draft_record.get("base_evidence_run_id") or "").strip() or None,
        base_template_resolution_id_override=str(draft_record.get("base_template_resolution_id") or "").strip() or None,
        synchronous_write_input=synchronous_write_input,
    )
    return persisted if isinstance(persisted, dict) else None


def _rebuild_current_sheet_for_facility_schema(
    order_id: str,
    *,
    edited_by: str,
    blank_quantities: bool = False,
    synchronous_write_input: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    if _workflow_ocr_job_id.get() is None:
        if synchronous_write_input is None:
            synchronous_write_input = _capture_synchronous_cache_write_input(order_id)
        if not isinstance(synchronous_write_input, dict):
            return None
        current_draft_before_rebuild = synchronous_write_input.get("draft")
    else:
        current_draft_before_rebuild = draft_sheet_service.get_selected_sheet_draft(order_id)
    quantity_preservation_draft = (
        current_draft_before_rebuild if isinstance(synchronous_write_input, dict)
        else _load_latest_quantity_preservation_source_draft(
            order_id, fallback_draft=current_draft_before_rebuild,
        )
    )
    current_draft_sheet = (
        quantity_preservation_draft.get("draft_sheet_json")
        if isinstance(quantity_preservation_draft, dict)
        and isinstance(quantity_preservation_draft.get("draft_sheet_json"), dict)
        else None
    )
    evidence_run_override = (
        synchronous_write_input["evidence"] if isinstance(synchronous_write_input, dict)
        else _resolve_draft_record_base_evidence_run(current_draft_before_rebuild)
    )
    if isinstance(synchronous_write_input, dict) and isinstance(quantity_preservation_draft, dict):
        rebuilt_sheet = _build_fresh_semantic_sheet_for_draft_rebase(
            order_id, quantity_preservation_draft,
            evidence_run_override=evidence_run_override,
            synchronous_write_input=synchronous_write_input,
        )
    else:
        rebuilt_sheet = _build_best_available_semantic_draft(
            order_id,
            use_saved_draft=False,
            evidence_run_override=evidence_run_override,
        )
    if not isinstance(rebuilt_sheet, dict):
        return None
    draft_sheet_to_persist = _merge_current_draft_quantity_values_into_semantic_sheet(
        current_draft_sheet, rebuilt_sheet,
    )
    if blank_quantities:
        draft_sheet_to_persist = _blank_quantity_values_in_sheet_payload(draft_sheet_to_persist)
    if not isinstance(draft_sheet_to_persist, dict):
        raise ValueError("saved_draft_row_identity_missing")
    clean_preservation_source = apply_gate_service.has_clean_saved_draft(
        quantity_preservation_draft
        if isinstance(quantity_preservation_draft, dict)
        else current_draft_before_rebuild
    )
    if clean_preservation_source:
        draft_sheet_to_persist = dict(draft_sheet_to_persist)
        draft_sheet_to_persist["warnings"] = []
    return _persist_sheet_draft_with_base_evidence(
        order_id=order_id,
        draft_sheet_json=draft_sheet_to_persist,
        draft_state="draft_ready",
        blockers=[],
        warnings=(
            []
            if clean_preservation_source
            else [
                str(item).strip()
                for item in (draft_sheet_to_persist.get("warnings") or [])
                if str(item).strip()
            ]
        ),
        edited_by=edited_by,
        evidence_run_override=evidence_run_override,
        base_evidence_run_id_override=(
            str((current_draft_before_rebuild or {}).get("base_evidence_run_id") or "").strip() or None
        ),
        base_template_resolution_id_override=(
            str((current_draft_before_rebuild or {}).get("base_template_resolution_id") or "").strip() or None
        ),
        synchronous_write_input=synchronous_write_input,
    )


def _current_sheet_context_uses_canonical_snapshot(
    *,
    refresh_draft_from_semantic: bool,
    upgrade_generic_from_sheet: bool,
    backfill_from_revision: bool,
) -> bool:
    return bool(refresh_draft_from_semantic and upgrade_generic_from_sheet and not backfill_from_revision)


def _build_fresh_semantic_sheet_for_draft_rebase(
    order_id: str,
    draft_record: dict[str, Any] | None,
    *,
    evidence_run_override: dict[str, Any] | None = None,
    synchronous_write_input: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    # Structural rebase is not OCR adoption: only the identity-checked merge may
    # supply quantities and remarks from the captured operator draft.
    if synchronous_write_input is None:
        from src.services.workflow_attempt_guard_service import capture_current_sheet_input, bind_current_sheet_input, validate_current_sheet_input
        captured = capture_current_sheet_input(order_id)
        if captured.get("sheet_source_unavailable"):
            raise ValueError(captured["sheet_source_unavailable"])
        with session_scope() as session:
            current = session.get(OrderSheetDraft, (captured.get("draft") or {}).get("id"))
            if current is None or draft_sheet_service._serialize_draft(current) != draft_record:
                raise ValueError("current_sheet_input_changed")
            if evidence_run_override is not None:
                evidence = session.get(OrderOcrEvidenceRun, (captured.get("evidence") or {}).get("id"))
                if evidence is None or ocr_evidence_service._serialize_evidence_run(evidence, include_payload=True) != evidence_run_override:
                    raise ValueError("synchronous_evidence_conflict")
        rebuilt_sheet, error = _build_hakodate_weekly_menu_base_sheet(order_id, processing_read_input=captured)
        if error:
            raise ValueError(error)
        with session_scope() as session:
            validate_current_sheet_input(session, order_id, bind_current_sheet_input(rebuilt_sheet, captured))
        return rebuilt_sheet
    if not _synchronous_draft_input_matches(synchronous_write_input, draft_record):
        raise ValueError("synchronous_input_missing")
    if evidence_run_override is not None and evidence_run_override != synchronous_write_input["evidence"]:
        raise ValueError("synchronous_evidence_conflict")
    rebuilt_sheet, error = _build_hakodate_weekly_menu_base_sheet(
        order_id, synchronous_write_input=synchronous_write_input,
    )
    if error:
        raise ValueError(error)
    return rebuilt_sheet if isinstance(rebuilt_sheet, dict) else None


def _draft_record_requires_current_sheet_semantic_rebase(
    order_id: str,
    draft_record: dict[str, Any] | None,
    *,
    evidence_run_override: dict[str, Any] | None = None,
    synchronous_write_input: dict[str, Any] | None = None,
) -> tuple[bool, dict[str, Any] | None]:
    if not isinstance(draft_record, dict):
        return False, None
    if _draft_record_is_selected_saved_sheet(draft_record):
        return False, None
    if _draft_record_has_forced_repair_mode(draft_record):
        return False, None
    draft_sheet_json = (
        draft_record.get("draft_sheet_json")
        if isinstance(draft_record.get("draft_sheet_json"), dict)
        else draft_record
    )
    if not isinstance(draft_sheet_json, dict):
        return False, None
    if str(draft_sheet_json.get("source") or "").strip() == "hakodate_ocr_evidence_sheet":
        return False, None
    if apply_gate_service.has_clean_saved_draft(draft_record):
        return False, None
    rebuilt_sheet = _build_fresh_semantic_sheet_for_draft_rebase(
        order_id, draft_record, evidence_run_override=evidence_run_override,
        synchronous_write_input=synchronous_write_input,
    )
    if not isinstance(rebuilt_sheet, dict):
        return False, None
    # Read paths must not rewrite blocked review drafts. Those rows are the
    # operator-facing review artifact until an explicit rebuild path replaces them.
    draft_state = str(draft_record.get("draft_state") or "").strip().lower()
    current_blockers = _dedupe_str_tokens(draft_record.get("blockers_json") or [])
    if draft_state == "auto_apply_blocked" or current_blockers:
        return False, rebuilt_sheet
    schema_rebase_required = _draft_requires_authoritative_schema_upgrade(
        draft_sheet_json,
        rebuilt_sheet,
    )
    if schema_rebase_required:
        return True, rebuilt_sheet
    return False, rebuilt_sheet


def _persisted_current_state_is_reusable(
    payload: dict[str, Any] | None,
    *,
    order_id: str,
    refresh_draft_from_semantic: bool,
) -> bool:
    if not isinstance(payload, dict):
        return False
    draft_id = str(payload.get("draft_id") or "").strip()
    if not draft_id:
        return False
    latest_draft = draft_sheet_service.get_selected_sheet_draft(order_id)
    if not _draft_record_is_authoritative_current_sheet(latest_draft):
        return False
    latest_draft_id = str((latest_draft or {}).get("id") or "").strip()
    if not latest_draft_id or latest_draft_id != draft_id:
        return False
    saved_payload = latest_draft.get("draft_sheet_json") or {}
    if any(not snapshots_equal(payload.get(key), saved_payload.get(key)) for key in ("fields", "rows", "row_ids")):
        return False
    latest_draft_template_version_id = str((latest_draft or {}).get("template_version_id") or "").strip() or None
    persisted_template_version_id = str(payload.get("template_version_id") or "").strip() or None
    if latest_draft_template_version_id and latest_draft_template_version_id != persisted_template_version_id:
        return False
    with session_scope() as session:
        order = session.get(Order, order_id)
        if not order:
            return False
        current_lines_updated_at = order.lines_updated_at
        current_facility_id = str(order.facility_code or "").strip() or None
        current_order_template_version_id = str(order.template_version_id or "").strip() or None
    if current_order_template_version_id and current_order_template_version_id != persisted_template_version_id:
        return False
    persisted_order_payload = payload.get("order_payload")
    persisted_lines_updated_at = _parse_iso_datetime_value(
        (persisted_order_payload or {}).get("lines_updated_at")
    )
    current_lines_updated_at_norm = _normalize_compare_timestamp(
        current_lines_updated_at.isoformat() if isinstance(current_lines_updated_at, datetime) else None
    )
    persisted_lines_updated_at_norm = _normalize_compare_timestamp(
        persisted_lines_updated_at.isoformat()
        if isinstance(persisted_lines_updated_at, datetime)
        else str(persisted_lines_updated_at or "").strip() or None
    )
    if current_lines_updated_at_norm != persisted_lines_updated_at_norm:
        return False
    latest_evidence = _resolve_active_ocr_evidence_run(order_id)
    latest_evidence_run_id = str((latest_evidence or {}).get("id") or "").strip() or None
    persisted_evidence_run_id = str(payload.get("base_evidence_run_id") or payload.get("evidence_run_id") or "").strip() or None
    if latest_evidence_run_id != persisted_evidence_run_id:
        return False
    current_schema = _current_sheet_schema_snapshot_for_facility(
        current_facility_id,
        order_id=order_id,
        draft_template_id=str((latest_draft or {}).get("base_template_resolution_id") or "").strip() or None,
    )
    if isinstance(current_schema, dict):
        persisted_fields = [
            str(field).strip()
            for field in (payload.get("fields") or [])
            if str(field).strip()
        ]
        current_fields = [
            str(field).strip()
            for field in (current_schema.get("fields") or [])
            if str(field).strip()
        ]
        persisted_header = [str(item) for item in (payload.get("header") or [])]
        current_header = [str(item) for item in (current_schema.get("header") or [])]
        if persisted_fields != current_fields or persisted_header != current_header:
            return False
    if refresh_draft_from_semantic:
        rebase_required, _rebuilt_sheet = _draft_record_requires_current_sheet_semantic_rebase(
            order_id,
            latest_draft,
        )
        if rebase_required:
            return False
    return True


def _resolve_current_sheet_context_week_id(
    *,
    order_id: str,
    order_payload: dict[str, Any] | None,
    draft_payload: dict[str, Any] | None,
    facility_id: str | None,
) -> str | None:
    payload = order_payload if isinstance(order_payload, dict) else {}
    for key in ("stored_week_value", "week_code", "week_value", "week"):
        if key in payload:
            return _normalize_sheet_week_value(payload[key])
    return None


def _blocked_current_sheet_context(order_id: str, reason: str) -> dict[str, Any]:
    return {
        "order_id": order_id, "resolved_week_id": None,
        "draft_id": None,
        "current_sheet_revision_id": _current_sheet_revision_id_from_artifact(
            fields=[], header=[], rows_payload=[], row_ids=[],
        ),
        "fields": [], "header": [], "rows": [], "row_ids": [],
        "blockers": [reason], "warnings": [],
        "draft_record": {"blockers_json": [reason]},
        "draft_payload": None, "has_persisted_draft": False,
        "authoritative_persisted_draft": False, "clean_saved_draft": False,
    }


def _unresolved_order_week_context(order_id: str) -> dict[str, Any] | None:
    with session_scope() as session:
        order = session.get(Order, order_id)
        if order is None or _normalize_sheet_week_value(order.week_code):
            return None
    return _blocked_current_sheet_context(order_id, "week_unresolved")


def _current_sheet_template_read_boundary(order_id: str) -> tuple[bool, dict[str, Any] | None]:
    unresolved = _unresolved_order_week_context(order_id)
    if unresolved is not None:
        return True, unresolved
    try:
        _read_order_authored_facility_config(order_id)
    except ValueError as exc:
        reason = str(exc)
        if reason == "order_not_found":
            return True, None
        return True, _blocked_current_sheet_context(order_id, reason)
    return False, None


def _build_current_sheet_context_uncached(
    order_id: str,
    *,
    refresh_draft_from_semantic: bool = True,
    upgrade_generic_from_sheet: bool = True,
    backfill_from_revision: bool = False,
    allow_state_mutation: bool = False,
) -> dict[str, Any] | None:
    normalized_order_id = str(order_id or "").strip()
    if not normalized_order_id:
        return None
    from src.services.workflow_attempt_guard_service import capture_current_sheet_input, bind_current_sheet_input
    publication_input = capture_current_sheet_input(normalized_order_id)
    stopped, blocked_context = _current_sheet_template_read_boundary(normalized_order_id)
    if stopped:
        return _bind_blocked_current_sheet_context(normalized_order_id, blocked_context, publication_input)
    if publication_input.get("sheet_source_unavailable"):
        return _bind_blocked_current_sheet_context(
            normalized_order_id,
            _blocked_current_sheet_context(normalized_order_id, publication_input["sheet_source_unavailable"]),
            publication_input,
        )
    synchronous_write_input = (
        _capture_synchronous_cache_write_input(normalized_order_id) if allow_state_mutation else None
    )
    if allow_state_mutation and synchronous_write_input is None:
        return _bind_blocked_current_sheet_context(normalized_order_id, _unresolved_order_week_context(normalized_order_id), publication_input)
    order_payload = get_order_by_id(normalized_order_id, allow_unresolved_menu_amount=True)
    latest_draft = (
        synchronous_write_input.get("draft") if isinstance(synchronous_write_input, dict)
        else draft_sheet_service.get_selected_sheet_draft(normalized_order_id)
    )
    if not _draft_record_is_authoritative_current_sheet(latest_draft):
        latest_draft = None
    current_record = latest_draft if isinstance(latest_draft, dict) else None
    if isinstance(current_record, dict) and refresh_draft_from_semantic:
        rebase_required, _rebuilt_sheet = _draft_record_requires_current_sheet_semantic_rebase(
            normalized_order_id,
            current_record,
            evidence_run_override=(
                synchronous_write_input["evidence"] if isinstance(synchronous_write_input, dict) else None
            ),
            synchronous_write_input=synchronous_write_input,
        )
        if rebase_required and allow_state_mutation:
            refreshed_record = _rebase_draft_record_to_facility_schema(
                normalized_order_id,
                current_record,
                edited_by="current-sheet-refresh",
                synchronous_write_input=synchronous_write_input,
            )
            if not isinstance(refreshed_record, dict):
                raise ValueError("current_sheet_materialization_rejected")
            identity_blockers = [item for item in (refreshed_record.get("blockers_json") or []) if isinstance(item, str) and item.startswith("saved_draft_row_identity_")]
            if identity_blockers:
                raise ValueError(identity_blockers[0])
            current_record = refreshed_record
    if current_record is None:
        try:
            initial = build_initial_sheet_draft(normalized_order_id)
        except ValueError as exc:
            return _bind_blocked_current_sheet_context(
                normalized_order_id, _blocked_current_sheet_context(normalized_order_id, str(exc)), publication_input,
            )
        if isinstance(initial, dict):
            current_record = _build_transient_draft_record(normalized_order_id, initial)
    if not isinstance(current_record, dict):
        return None

    draft_payload = (
        current_record.get("draft_sheet_json")
        if isinstance(current_record.get("draft_sheet_json"), dict)
        else current_record
    )
    if not isinstance(draft_payload, dict):
        return None

    selected_saved_sheet = _draft_record_is_selected_saved_sheet(current_record)
    if not selected_saved_sheet and upgrade_generic_from_sheet and _draft_fields_look_generic(draft_payload.get("fields")):
        semantic_current = build_initial_sheet_draft(normalized_order_id)
        if isinstance(semantic_current, dict) and not _draft_fields_look_generic(semantic_current.get("fields")):
            draft_payload = dict(semantic_current)

    materialized_record = _materialize_current_sheet_record(
        normalized_order_id,
        draft_record=current_record,
        draft_payload=draft_payload,
    )
    if not isinstance(materialized_record, dict):
        return None

    raw_source = str(
        draft_payload.get("source") or current_record.get("draft_state") or "draft"
    ).strip() or "draft"
    fields = (
        deepcopy(draft_payload.get("fields") or [])
        if selected_saved_sheet
        else [str(field).strip() for field in (draft_payload.get("fields") or []) if str(field).strip()]
    )
    rows = deepcopy(draft_payload.get("rows")) if isinstance(draft_payload.get("rows"), list) else []
    row_ids = deepcopy(draft_payload.get("row_ids")) if isinstance(draft_payload.get("row_ids"), list) else []
    warnings = _dedupe_str_tokens(
        list(draft_payload.get("warnings") or []) + list(current_record.get("warnings_json") or [])
    )
    blockers = _dedupe_str_tokens(current_record.get("blockers_json") or [])
    physical_source_missing = publication_input.get("physical_menu_entries") == []
    if physical_source_missing:
        blockers = _dedupe_str_tokens([*blockers, "current_sheet_source_unavailable"])
    try:
        quantity_field_identities_for_fields(
            publication_input["configured_input"]["facility"]["fax_template"], fields,
        )
    except QuantitySchemaError as exc:
        blockers = _dedupe_str_tokens([*blockers, str(exc)])
    clean_saved_draft = apply_gate_service.has_clean_saved_draft(current_record)
    facility_id = str((order_payload or {}).get("facility") or "").strip() or None
    template_version_id = (
        str(materialized_record.get("template_version_id") or "").strip()
        or str(current_record.get("template_version_id") or "").strip()
        or str((order_payload or {}).get("template_version_id") or "").strip()
        or None
    )
    resolved_week_id = _resolve_current_sheet_context_week_id(
        order_id=normalized_order_id,
        order_payload=order_payload,
        draft_payload=draft_payload,
        facility_id=facility_id,
    )
    if not resolved_week_id:
        raise ValueError("week_unresolved")
    header = list(draft_payload.get("header") or []) if isinstance(draft_payload.get("header"), list) else []
    if len(header) < len(fields) and not selected_saved_sheet:
        header.extend([_field_label(field) for field in fields[len(header) :]])
    has_authoritative_persisted_draft = bool(
        str(materialized_record.get("id") or "").strip()
        and _draft_record_is_authoritative_current_sheet(materialized_record)
    )
    source = raw_source
    if facility_id and fields and not _draft_fields_look_generic(fields) and not clean_saved_draft and not selected_saved_sheet:
        current_schema = _current_sheet_schema_snapshot_for_facility(
            facility_id,
            order_id=normalized_order_id,
            draft_template_id=str(current_record.get("base_template_resolution_id") or "").strip() or None,
        )
        schema_fields = [
            str(field).strip()
            for field in ((current_schema or {}).get("fields") or [])
            if str(field).strip()
        ]
        schema_header = list((current_schema or {}).get("header") or [])
        if schema_fields == fields and schema_header:
            header = schema_header
    menu_diagnostics = (
        dict(draft_payload.get("menu_diagnostics"))
        if isinstance(draft_payload.get("menu_diagnostics"), dict)
        else _build_monthly_menu_diagnostics(
            week_id=resolved_week_id,
            facility_id=facility_id,
        )
    )
    seed_source, enrichment_source = _split_sheet_source(raw_source)
    current_sheet_revision_id = _current_sheet_revision_id_from_artifact(
        draft_id=str(materialized_record.get("id") or "").strip() or None,
        fields=fields,
        header=header,
        rows_payload=rows,
        row_ids=row_ids,
    )
    return bind_current_sheet_input({
        "order_id": normalized_order_id,
        "order_payload": order_payload,
        "draft_record": materialized_record,
        "source_draft_record": current_record,
        "draft_payload": draft_payload,
        **({"sheet_unavailable": True} if physical_source_missing else {}),
        "draft_id": str(materialized_record.get("id") or "").strip() or None,
        "template_version_id": template_version_id,
        "source": source,
        "fields": fields,
        "header": header,
        "rows": rows,
        "row_ids": row_ids,
        "warnings": warnings,
        "blockers": blockers,
        "sheet_projection": (
            dict(draft_payload.get("sheet_projection"))
            if isinstance(draft_payload.get("sheet_projection"), dict)
            else _sheet_projection_status_payload(
                source=source,
                warnings=warnings,
                payload_mapping_block_reason=None,
                payload_rows_present=False,
            )
        ),
        "has_persisted_draft": bool(str(materialized_record.get("id") or "").strip()),
        "authoritative_persisted_draft": has_authoritative_persisted_draft,
        "clean_saved_draft": clean_saved_draft,
        "base_evidence_run_id": str(materialized_record.get("base_evidence_run_id") or "").strip() or None,
        "current_sheet_revision_id": current_sheet_revision_id,
        "resolved_week_id": resolved_week_id,
        "facility_id": facility_id,
        "menu_diagnostics": menu_diagnostics,
        "row_diagnostics": list(draft_payload.get("row_diagnostics") or [])
        if isinstance(draft_payload.get("row_diagnostics"), list)
        else [],
        "repair_mode": _draft_payload_repair_mode(draft_payload),
        "repair_metadata": (
            dict(draft_payload.get("repair_metadata"))
            if isinstance(draft_payload.get("repair_metadata"), dict)
            else {}
        ),
        "seed_source": seed_source,
        "enrichment_source": enrichment_source,
        "has_semantic_fields": bool(fields) and not _draft_fields_look_generic(fields),
    }, publication_input)


def _bind_blocked_current_sheet_context(order_id: str, context: dict[str, Any] | None, captured: dict[str, Any]) -> dict[str, Any] | None:
    if context is None:
        return None
    from src.services.workflow_attempt_guard_service import bind_current_sheet_input, validate_current_sheet_input
    selected = draft_sheet_service.get_selected_sheet_draft(order_id)
    if _draft_record_is_selected_saved_sheet(selected):
        payload = deepcopy(selected["draft_sheet_json"])
        context = dict(context)
        if captured.get("sheet_source_unavailable"):
            context["blockers"] = _dedupe_str_tokens([
                *context.get("blockers", []), captured["sheet_source_unavailable"],
            ])
        context.update({key: deepcopy(payload.get(key, [])) for key in ("fields", "header", "rows", "row_ids")})
        context.update(
            draft_id=selected["id"], draft_record=deepcopy(selected), source_draft_record=deepcopy(selected),
            draft_payload=payload, has_persisted_draft=True, authoritative_persisted_draft=True,
            template_version_id=selected["template_version_id"], base_evidence_run_id=selected["base_evidence_run_id"],
            sheet_unavailable=True, source=payload.get("source"),
            order_payload=get_order_by_id(order_id, allow_unresolved_menu_amount=True),
            facility_id=(captured.get("order") or {}).get("facility_code"),
            resolved_week_id=_normalize_sheet_week_value((captured.get("order") or {}).get("week_code")),
        )
        context["current_sheet_revision_id"] = _current_sheet_revision_id_from_artifact(
            draft_id=selected["id"], fields=context["fields"], header=context["header"],
            rows_payload=context["rows"], row_ids=context["row_ids"],
        )
    bound = bind_current_sheet_input(context, captured)
    with session_scope() as session:
        validate_current_sheet_input(session, order_id, bound)
    return bound


def _initial_saved_sheet_context(order_id, boundary_input):
    from src.services.initial_saved_import_service import sheet_context
    from src.services.workflow_attempt_guard_service import bind_current_sheet_input, validate_current_sheet_input

    context = sheet_context({"snapshot": {key: boundary_input[key] for key in ("order", "draft")}})
    context["order_payload"] = get_order_by_id(order_id, allow_unresolved_menu_amount=True)
    bound = bind_current_sheet_input(context, boundary_input)
    with session_scope() as session:
        validate_current_sheet_input(session, order_id, bound)
    return bound


def refresh_current_sheet_context(
    order_id: str,
    *,
    refresh_draft_from_semantic: bool = True,
    upgrade_generic_from_sheet: bool = True,
    backfill_from_revision: bool = False,
    publish_snapshot: bool = True,
) -> dict[str, Any] | None:
    normalized_order_id = str(order_id or "").strip()
    if not normalized_order_id:
        return None
    from src.services.workflow_attempt_guard_service import capture_current_sheet_input
    boundary_input = capture_current_sheet_input(normalized_order_id)
    if boundary_input.get("initial_saved_import") is not None:
        return _initial_saved_sheet_context(normalized_order_id, boundary_input)
    stopped, blocked_context = _current_sheet_template_read_boundary(normalized_order_id)
    if stopped:
        return _bind_blocked_current_sheet_context(normalized_order_id, blocked_context, boundary_input)
    context = _build_current_sheet_context_uncached(
        normalized_order_id,
        refresh_draft_from_semantic=refresh_draft_from_semantic,
        upgrade_generic_from_sheet=upgrade_generic_from_sheet,
        backfill_from_revision=backfill_from_revision,
        allow_state_mutation=True,
    )
    if (isinstance(context, dict) and context.get("blockers")
            and context.get("resolved_week_id") is None and context.get("draft_payload") is None):
        return context
    if publish_snapshot and _current_sheet_context_uses_canonical_snapshot(
        refresh_draft_from_semantic=refresh_draft_from_semantic,
        upgrade_generic_from_sheet=upgrade_generic_from_sheet,
        backfill_from_revision=backfill_from_revision,
    ):
        if isinstance(context, dict):
            persisted = order_current_state_service.persist_current_state(
                order_id=normalized_order_id,
                state_json=context,
                draft_id=str(context.get("draft_id") or "").strip() or None,
                evidence_run_id=str(context.get("base_evidence_run_id") or "").strip() or None,
                template_version_id=str(context.get("template_version_id") or "").strip() or None,
            )
            if persisted is None:
                raise ValueError("current_sheet_publication_rejected")
        else:
            from src.services.workflow_attempt_guard_service import bind_current_sheet_input
            order_current_state_service.delete_current_state(
                normalized_order_id,
                source_context=bind_current_sheet_input({"order_id": normalized_order_id, "sheet_unavailable": True}, boundary_input),
            )
    if isinstance(context, dict):
        from src.services.workflow_attempt_guard_service import validate_current_sheet_input
        with session_scope() as session:
            validate_current_sheet_input(session, normalized_order_id, context)
    else:
        from src.services.workflow_attempt_guard_service import bind_current_sheet_input, validate_current_sheet_input
        with session_scope() as session:
            validate_current_sheet_input(session, normalized_order_id, bind_current_sheet_input(
                {"order_id": normalized_order_id, "sheet_unavailable": True}, boundary_input,
            ))
    return context


def get_current_sheet_context(
    order_id: str,
    *,
    refresh_draft_from_semantic: bool = True,
    upgrade_generic_from_sheet: bool = True,
    backfill_from_revision: bool = False,
) -> dict[str, Any] | None:
    normalized_order_id = str(order_id or "").strip()
    if not normalized_order_id:
        return None
    from src.services.workflow_attempt_guard_service import capture_current_sheet_input
    boundary_input = capture_current_sheet_input(normalized_order_id)
    if boundary_input.get("initial_saved_import") is not None:
        return _initial_saved_sheet_context(normalized_order_id, boundary_input)
    stopped, blocked_context = _current_sheet_template_read_boundary(normalized_order_id)
    if stopped:
        return _bind_blocked_current_sheet_context(normalized_order_id, blocked_context, boundary_input)
    if _current_sheet_context_uses_canonical_snapshot(
        refresh_draft_from_semantic=refresh_draft_from_semantic,
        upgrade_generic_from_sheet=upgrade_generic_from_sheet,
        backfill_from_revision=backfill_from_revision,
    ):
        persisted_payload = order_current_state_service.get_current_state_payload(normalized_order_id)
        if _persisted_current_state_is_reusable(
            persisted_payload,
            order_id=normalized_order_id,
            refresh_draft_from_semantic=refresh_draft_from_semantic,
        ):
            from src.services.workflow_attempt_guard_service import validate_current_sheet_input
            with session_scope() as session:
                validate_current_sheet_input(session, normalized_order_id, persisted_payload)
            return persisted_payload
    context = _build_current_sheet_context_uncached(
        normalized_order_id,
        refresh_draft_from_semantic=refresh_draft_from_semantic,
        upgrade_generic_from_sheet=upgrade_generic_from_sheet,
        backfill_from_revision=backfill_from_revision,
        allow_state_mutation=False,
    )
    from src.services.workflow_attempt_guard_service import bind_current_sheet_input, validate_current_sheet_input
    with session_scope() as session:
        validate_current_sheet_input(session, normalized_order_id, context if isinstance(context, dict) else bind_current_sheet_input(
            {"order_id": normalized_order_id, "sheet_unavailable": True}, boundary_input,
        ))
    return context


def _materialize_current_sheet_record(
    order_id: str,
    *,
    draft_record: dict[str, Any] | None,
    draft_payload: dict[str, Any] | None,
) -> dict[str, Any] | None:
    if isinstance(draft_record, dict):
        materialized_record = dict(draft_record)
        if isinstance(draft_payload, dict):
            materialized_record["draft_sheet_json"] = dict(draft_payload)
        return materialized_record
    if isinstance(draft_payload, dict):
        return _build_transient_draft_record(order_id, draft_payload)
    return None


def flatten_current_sheet_payload(
    order_id: str,
    draft_payload: dict[str, Any],
    *,
    include_meta: bool = True,
) -> dict[str, Any]:
    current_sheet_context = draft_payload if isinstance(draft_payload.get("draft_record"), dict) else None
    draft_record = (
        current_sheet_context.get("draft_record")
        if isinstance(current_sheet_context, dict)
        else draft_payload
    )
    draft_json = (
        current_sheet_context.get("draft_payload")
        if isinstance(current_sheet_context, dict) and isinstance(current_sheet_context.get("draft_payload"), dict)
        else (draft_record.get("draft_sheet_json") if isinstance(draft_record.get("draft_sheet_json"), dict) else {})
    )
    current_fields = (
        list(current_sheet_context.get("fields") or [])
        if isinstance(current_sheet_context, dict) and isinstance(current_sheet_context.get("fields"), list)
        else list(draft_json.get("fields") or [])
    )
    current_header = (
        list(current_sheet_context.get("header") or [])
        if isinstance(current_sheet_context, dict) and isinstance(current_sheet_context.get("header"), list)
        else list(draft_json.get("header") or [])
    )
    current_rows = (
        list(current_sheet_context.get("rows") or [])
        if isinstance(current_sheet_context, dict) and isinstance(current_sheet_context.get("rows"), list)
        else list(draft_json.get("rows") or [])
    )
    current_row_ids = (
        list(current_sheet_context.get("row_ids") or [])
        if isinstance(current_sheet_context, dict) and isinstance(current_sheet_context.get("row_ids"), list)
        else list(draft_json.get("row_ids") or [])
    )
    current_source = (
        str(current_sheet_context.get("source") or "").strip()
        if isinstance(current_sheet_context, dict)
        else ""
    )
    if not current_source:
        current_source = apply_gate_service.canonical_sheet_source(
            draft_json.get("source") or draft_record.get("draft_state") or "draft",
            has_persisted_draft=bool(str((draft_record or {}).get("id") or "").strip())
            and apply_gate_service.sheet_fields_are_semantic(current_fields)
            and bool(current_rows),
        )
    warnings = [
        str(item).strip()
        for item in (
            list(draft_json.get("warnings") or [])
            + list(draft_record.get("warnings_json") or [])
        )
        if str(item).strip()
    ]
    deduped_warnings: list[str] = []
    for item in warnings:
        if item not in deduped_warnings:
            deduped_warnings.append(item)
    menu_diagnostics = (
        dict(current_sheet_context.get("menu_diagnostics") or {})
        if isinstance(current_sheet_context, dict) and isinstance(current_sheet_context.get("menu_diagnostics"), dict)
        else dict(draft_json.get("menu_diagnostics") or {})
        if isinstance(draft_json.get("menu_diagnostics"), dict)
        else {}
    )
    menu_codes = [
        str(item).strip()
        for item in (menu_diagnostics.get("order_codes") or [])
        if str(item).strip()
    ]
    for item in menu_codes:
        if item not in deduped_warnings:
            deduped_warnings.append(item)
    lightweight_blockers: list[str] = []
    for item in (
        list(draft_json.get("blockers") or [])
        + list(draft_record.get("blockers_json") or [])
        + list((current_sheet_context or {}).get("blockers") or [])
        + menu_codes
    ):
        normalized = str(item).strip()
        if normalized and normalized not in lightweight_blockers:
            lightweight_blockers.append(normalized)
    resolved_week_id = (
        str((current_sheet_context or {}).get("resolved_week_id") or "").strip()
        or str(draft_json.get("resolved_week_id") or draft_json.get("week_id") or "").strip()
        or None
    )
    order_payload = (
        current_sheet_context.get("order_payload")
        if isinstance(current_sheet_context, dict) and isinstance(current_sheet_context.get("order_payload"), dict)
        else get_order_by_id(order_id, allow_unresolved_menu_amount=True)
    )
    base_payload: dict[str, Any] = dict(draft_json)
    base_payload.update(
        {
            "id": (draft_record or {}).get("id"),
            "order_id": order_id,
            "current_sheet_revision_id": (
                str((current_sheet_context or {}).get("current_sheet_revision_id") or "").strip()
                or _current_sheet_revision_id(order_id=order_id)
            ),
            "draft_state": (
                str((draft_record or {}).get("draft_state") or base_payload.get("draft_state") or "draft_ready").strip()
                or "draft_ready"
            ),
            "base_evidence_run_id": (
                str((draft_record or {}).get("base_evidence_run_id") or base_payload.get("base_evidence_run_id") or "").strip()
                or None
            ),
            "base_template_resolution_id": (
                str((draft_record or {}).get("base_template_resolution_id") or base_payload.get("base_template_resolution_id") or "").strip()
                or None
            ),
            "latest_patch_candidate_id": (draft_record or {}).get("latest_patch_candidate_id"),
            "edited_by": (draft_record or {}).get("edited_by"),
            "edited_at": (draft_record or {}).get("edited_at"),
            "created_at": (draft_record or {}).get("created_at"),
            "fields": current_fields,
            "header": current_header,
            "rows": current_rows,
            "row_ids": current_row_ids,
            "source": current_source or str(base_payload.get("source") or "").strip() or "draft",
            "resolved_week_id": resolved_week_id,
            "week_id": (
                str(base_payload.get("week_id") or "").strip()
                or resolved_week_id
            ),
            "facility_id": (
                str(base_payload.get("facility_id") or "").strip()
                or str((order_payload or {}).get("facility") or "").strip()
                or str((current_sheet_context or {}).get("facility_id") or "").strip()
                or None
            ),
            "menu_diagnostics": menu_diagnostics,
            "row_diagnostics": list(draft_json.get("row_diagnostics") or []) if isinstance(draft_json.get("row_diagnostics"), list) else [],
            "repair_mode": str(draft_json.get("repair_mode") or "").strip() or None,
            "repair_metadata": dict(draft_json.get("repair_metadata") or {}) if isinstance(draft_json.get("repair_metadata"), dict) else {},
            "seed_source": str(draft_json.get("seed_source") or "").strip() or None,
            "enrichment_source": str(draft_json.get("enrichment_source") or "").strip() or None,
            "warnings": deduped_warnings,
            "blockers": lightweight_blockers,
        }
    )
    if not include_meta:
        return base_payload
    workflow = workflow_state_service.project_workflow_state(
        order_id,
        current_sheet_context=current_sheet_context,
    )
    if not isinstance(workflow, dict) or not isinstance(workflow.get("apply_gate"), dict):
        raise ValueError("current_sheet_apply_gate_unavailable")
    evidence = _resolve_active_ocr_evidence_run(order_id)
    apply_gate = workflow.get("apply_gate") if isinstance(workflow, dict) else None
    canonical_order_week_id = (
        str((order_payload or {}).get("persisted_week_value") or "").strip()
        or str((order_payload or {}).get("week_value") or "").strip()
        or str((order_payload or {}).get("week") or "").strip()
        or None
    )
    return {
        **base_payload,
        "resolved_week_id": (
            resolved_week_id
            or canonical_order_week_id
        ),
        "week_id": (
            str(base_payload.get("week_id") or "").strip()
            or resolved_week_id
            or canonical_order_week_id
        ),
        "warnings": deduped_warnings,
        "blockers": lightweight_blockers,
        "review_state": (
            str((workflow or {}).get("state") or draft_record.get("draft_state") or "draft_ready").strip()
            if isinstance(workflow, dict) or draft_record.get("draft_state")
            else "draft_ready"
        ),
        "workflow_state": workflow,
        "apply_gate": apply_gate,
        "apply_blockers": list((apply_gate or {}).get("apply_blockers") or []) if isinstance(apply_gate, dict) else [],
        "confirm_blockers": list((apply_gate or {}).get("confirm_blockers") or []) if isinstance(apply_gate, dict) else [],
        "confirm_warnings": list((apply_gate or {}).get("confirm_warnings") or []) if isinstance(apply_gate, dict) else [],
        "critical_decisions": list((workflow or {}).get("critical_decisions") or []) if isinstance(workflow, dict) else [],
        "candidate_resolution": (workflow or {}).get("candidate_resolution") if isinstance(workflow, dict) else None,
        "evidence_run_id": (evidence or {}).get("id") if isinstance(evidence, dict) else None,
        "evidence_capabilities": (
            (evidence or {}).get("capabilities_json")
            if isinstance(evidence, dict)
            else {}
        ),
        "evidence_degraded_reasons": list((evidence or {}).get("degraded_reasons_json") or []) if isinstance(evidence, dict) else [],
    }


def _authoritative_surface_payload_from_current_sheet_context(
    order_id: str,
    current_sheet_context: dict[str, Any] | None,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    if not isinstance(current_sheet_context, dict):
        return None, None
    draft_payload = (
        current_sheet_context.get("draft_payload")
        if isinstance(current_sheet_context.get("draft_payload"), dict)
        else None
    )
    draft_record = (
        current_sheet_context.get("draft_record")
        if isinstance(current_sheet_context.get("draft_record"), dict)
        else None
    )
    current_sheet_record = _materialize_current_sheet_record(
        order_id,
        draft_record=draft_record,
        draft_payload=draft_payload,
    )
    surface_payload = flatten_current_sheet_payload(order_id, current_sheet_context)
    if not isinstance(surface_payload, dict):
        return None, current_sheet_record
    fields = [
        str(field).strip()
        for field in (surface_payload.get("fields") or [])
        if str(field).strip()
    ]
    source = str(surface_payload.get("source") or "").strip()
    rows = surface_payload.get("rows") if isinstance(surface_payload.get("rows"), list) else None
    if not fields or not source or rows is None:
        return None, current_sheet_record
    base_evidence_run_id = str(current_sheet_context.get("base_evidence_run_id") or "").strip()
    if base_evidence_run_id:
        surface_payload["evidence_run_id"] = base_evidence_run_id
        surface_payload["base_evidence_run_id"] = base_evidence_run_id
        evidence = ocr_evidence_service.get_evidence_run(base_evidence_run_id)
        payload = evidence.get("payload_json") if isinstance(evidence, dict) else None
        execution = payload.get("_ocr_execution") if isinstance(payload, dict) else None
        if (isinstance(evidence, dict) and evidence.get("order_id") == order_id
                and isinstance(execution, dict) and execution.get("evidence_run_id") == base_evidence_run_id
                and isinstance(execution.get("job_id"), str) and execution["job_id"]):
            surface_payload["ocr_job_id"] = execution["job_id"]
        else:
            surface_payload["ocr_job_id"] = None
            surface_payload["ocr_job_binding_error"] = "sheet_ocr_execution_missing"
    else:
        surface_payload["ocr_job_id"] = None
    return surface_payload, current_sheet_record


def _current_sheet_revision_id(
    *,
    order_id: str,
    payload: dict[str, Any] | None = None,
) -> str | None:
    normalized_order_id = str(order_id or "").strip()
    if not normalized_order_id:
        return None
    context = get_current_sheet_context(
        normalized_order_id,
        refresh_draft_from_semantic=True,
        upgrade_generic_from_sheet=True,
        backfill_from_revision=False,
    )
    if not isinstance(context, dict) or not isinstance(context.get("draft_payload"), dict):
        return None
    return _current_sheet_revision_id_from_artifact(
        draft_id=context.get("draft_id"),
        fields=context.get("fields"),
        header=context.get("header"),
        rows_payload=context.get("rows"),
        row_ids=context.get("row_ids"),
    )


def _sheet_revision_conflict_detail(
    *,
    order_id: str,
    expected_revision_id: str | None,
    payload: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    expected = str(expected_revision_id or "").strip()
    current = _current_sheet_revision_id(order_id=order_id, payload=payload) or ""
    if not expected and not current:
        return None
    if expected == current:
        return None
    return {
        "error": "stale_revision_conflict",
        "expected_revision_id": expected or None,
        "current_revision_id": current or None,
    }


def _sheet_projection_status_payload(
    *,
    source: str,
    warnings: list[str],
    payload_mapping_block_reason: str | None,
    payload_rows_present: bool,
) -> dict[str, Any]:
    normalized_source = str(source or "").strip()
    normalized_reason = str(payload_mapping_block_reason or "").strip()
    warning_tokens = [str(item).strip() for item in (warnings or []) if str(item).strip()]
    if normalized_source.endswith("+ocr_payload"):
        return {
            "status": "applied",
            "reason_code": None,
            "reason_message": "",
        }
    if normalized_reason == "unresolved_template" or "sheet_payload_mapping_blocked_unresolved_template" in warning_tokens:
        return {
            "status": "blocked",
            "reason_code": "sheet_payload_mapping_blocked_unresolved_template",
            "reason_message": _review_reason_message("sheet_payload_mapping_blocked_unresolved_template"),
        }
    if normalized_reason == "numeric_review_required" or "sheet_payload_mapping_low_confidence" in warning_tokens:
        return {
            "status": "review_required",
            "reason_code": "sheet_payload_mapping_low_confidence",
            "reason_message": _review_reason_message("sheet_payload_mapping_low_confidence"),
        }
    if payload_rows_present and normalized_source == "weekly_menu":
        return {
            "status": "not_applied",
            "reason_code": "sheet_payload_not_projected",
            "reason_message": "OCR数量は取得できていますが、シートへの投影条件を満たさなかったため週次メニューの枠だけを表示しています。",
        }
    return {
        "status": "none",
        "reason_code": None,
        "reason_message": "",
    }


def _resolve_llm_review_baseline(
    *,
    order_id: str,
    payload: dict[str, Any],
    template: dict[str, Any],
    synchronous_write_input: dict[str, Any] | None = None,
) -> dict[str, Any]:
    captured_draft = (synchronous_write_input or {}).get("draft")
    current_sheet_context = (
        deepcopy(captured_draft.get("draft_sheet_json")) if isinstance(captured_draft, dict)
        else None
    ) if synchronous_write_input is not None else get_current_sheet_context(
        order_id,
        refresh_draft_from_semantic=True,
        upgrade_generic_from_sheet=True,
        backfill_from_revision=False,
    )
    if isinstance(captured_draft, dict) and isinstance(current_sheet_context, dict):
        current_sheet_context["draft_id"] = captured_draft["id"]
    if isinstance(current_sheet_context, dict):
        fields = [
            str(field).strip()
            for field in (current_sheet_context.get("fields") or [])
            if str(field).strip()
        ]
        rows = _sanitize_revision_rows(
            rows_payload=current_sheet_context.get("rows"),
            fields=fields,
        )
        row_ids = [
            str(item).strip()
            for item in (current_sheet_context.get("row_ids") or [])
            if str(item).strip()
        ]
        header = [str(cell or "").strip() for cell in (current_sheet_context.get("header") or [])]
        if fields and rows:
            if len(row_ids) < len(rows):
                row_ids.extend([f"row-{idx + 1}" for idx in range(len(row_ids), len(rows))])
            if len(header) < len(fields):
                header.extend([_field_label(field) for field in fields[len(header) :]])
            return {
                "fields": fields,
                "header": header,
                "rows": rows,
                "row_ids": row_ids[: len(rows)],
                "baseline_revision_id": str(current_sheet_context.get("draft_id") or "").strip() or None,
                "raw_output": _snapshot_raw_ocr_payload(payload),
                "baseline_source": "current_draft",
            }

    edited = payload.get("_edited_ocr")
    latest = None if synchronous_write_input is not None else _select_order_sheet_revision(order_id=order_id, payload=payload, exact_only=False)
    raw_output = edited.get("raw_output") if isinstance(edited, dict) else None
    if not isinstance(raw_output, dict):
        raw_output = _snapshot_raw_ocr_payload(payload)

    if isinstance(latest, dict):
        latest_llm_review = latest.get("llm_review")
        latest_output_payload = (
            latest_llm_review.get("output_payload")
            if isinstance(latest_llm_review, dict)
            else None
        )
        if isinstance(latest_output_payload, dict):
            raw_output = latest_output_payload
        fields = [str(field).strip() for field in (latest.get("fields") or []) if str(field).strip()]
        rows = _sanitize_revision_rows(rows_payload=latest.get("rows"), fields=fields)
        row_ids = [str(item).strip() for item in (latest.get("row_ids") or []) if str(item).strip()]
        header = [str(cell or "").strip() for cell in (latest.get("header") or [])]
        if len(row_ids) < len(rows):
            row_ids.extend([f"row-{idx + 1}" for idx in range(len(row_ids), len(rows))])
        if len(header) < len(fields):
            header.extend([_field_label(field) for field in fields[len(header) :]])
        return {
            "fields": fields,
            "header": header,
            "rows": rows,
            "row_ids": row_ids[: len(rows)],
            "baseline_revision_id": str(latest.get("revision_id") or "").strip() or None,
            "raw_output": raw_output,
            "baseline_source": "edited",
        }

    fields = _row_fields_from_template(template)
    rows = _extract_first_pass_rows_from_payload(payload, template)
    if not fields:
        width = max((len(row) for row in rows), default=0)
        fields = [f"col{idx + 1}" for idx in range(max(width, 1))]
    header = _sheet_header_from_template(fields, template)
    row_ids = [f"row-{idx + 1}" for idx in range(len(rows))]
    return {
        "fields": fields,
        "header": header,
        "rows": rows,
        "row_ids": row_ids,
        "baseline_revision_id": None,
        "raw_output": raw_output,
        "baseline_source": "yomitoku",
    }


def build_recoverable_ocr_sheet_payload(
    order_id: str,
    error_code: str,
    *,
    use_saved_draft: bool = True,
    evidence_run_override: dict[str, Any] | None = None,
    allow_current_surface_short_circuit: bool = True,
) -> tuple[dict[str, Any] | None, str | None]:
    # Compatibility arguments cannot authorize reconstruction from another source.
    return get_ocr_sheet(
        order_id, use_saved_draft=use_saved_draft,
        evidence_run_override=evidence_run_override,
    )


def get_ocr_sheet(
    order_id: str,
    *,
    use_saved_draft: bool = True,
    evidence_run_override: dict[str, Any] | None = None,
    prefer_order_lines: bool = True,
    synchronous_write_input: dict[str, Any] | None = None,
):
    with session_scope() as session:
        from src.services.initial_saved_import_service import get_binding
        from src.services.initial_saved_source_service import current_sheet_payload
        imported = get_binding(session, order_id)
        if imported is not None and evidence_run_override is None:
            return current_sheet_payload(imported["snapshot"]), None
        if session.get(Order, order_id) is None:
            return None, "order_not_found"
    if _unresolved_order_week_context(order_id) is not None:
        return None, "week_unresolved"
    try:
        if use_saved_draft and evidence_run_override is None:
            context = get_current_sheet_context(order_id)
            if not isinstance(context, dict):
                return None, "sheet_unavailable"
            if context.get("draft_payload") is None or context.get("sheet_unavailable"):
                return None, next(iter(context.get("blockers") or []), "sheet_unavailable")
            payload, _record = _authoritative_surface_payload_from_current_sheet_context(order_id, context)
            if payload is None:
                return None, "sheet_unavailable"
            gate = payload.get("apply_gate")
            if not isinstance(gate, dict) or any(type(gate.get(key)) is not bool for key in ("can_apply", "can_confirm")):
                return None, "current_sheet_apply_gate_unavailable"
            payload.update({key: gate[key] for key in ("can_apply", "can_confirm")})
            payload["apply_blocker_details"] = _review_reason_details(payload["apply_blockers"], severity="blocker")
            payload["confirm_blocker_details"] = _review_reason_details(payload["confirm_blockers"], severity="blocker")
            payload["confirm_warning_details"] = _review_reason_details(payload["confirm_warnings"], severity="warning")
            from src.services.workflow_attempt_guard_service import validate_current_sheet_input
            with session_scope() as session:
                validate_current_sheet_input(session, order_id, context)
            if synchronous_write_input is not None:
                captured = _capture_synchronous_cache_write_input(order_id)
                if captured is None or any(
                    not snapshots_equal(value, synchronous_write_input.get(key))
                    for key, value in captured.items()
                ):
                    return None, "synchronous_input_conflict"
            return payload, None if payload is not None else "sheet_unavailable"
        from src.services.order_workflow_v2_service import build_sheet_from_ocr_evidence
        projected, error = build_sheet_from_ocr_evidence(
            order_id, evidence_run_override=evidence_run_override,
            synchronous_write_input=synchronous_write_input,
        )
        return (deepcopy(projected["sheet"]), None) if projected is not None else (None, error)
    except ValueError as exc:
        return None, str(exc)


def export_ocr_sheet_label(
    order_id: str,
    *,
    output_path: str | Path | None = None,
    output_dir: str | Path | None = None,
):
    sheet, error = get_ocr_sheet(order_id)
    if error:
        return None, error
    if not isinstance(sheet, dict):
        return None, "sheet_missing"
    if output_path is not None:
        resolved_path = Path(output_path)
    else:
        if output_dir is not None:
            base_dir = Path(output_dir)
        else:
            base_dir = Path(__file__).resolve().parents[3] / "tests" / "fixtures" / "ocr_sheet_corpus" / "manual_labels"
        resolved_path = base_dir / f"{order_id}.expected_sheet.json"
    resolved_path.parent.mkdir(parents=True, exist_ok=True)
    resolved_path.write_text(
        json.dumps(sheet, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return {
        "order_id": order_id,
        "output_path": str(resolved_path),
        "sheet": sheet,
    }, None


def _resolve_reparse_current_sheet_baseline_rows(
    baseline: dict[str, Any] | None,
) -> tuple[list[str], list[str], list[list[str]], list[str], str]:
    if not isinstance(baseline, dict):
        return [], [], [], [], ""
    source = str(baseline.get("baseline_source") or "").strip() or "sheet"
    if source.endswith("_structure"):
        return [], [], [], [], source
    fields = [str(field).strip() for field in (baseline.get("fields") or []) if str(field).strip()]
    rows = [list(row) for row in (baseline.get("rows") or []) if isinstance(row, list)]
    if not fields or not rows:
        return [], [], [], [], source
    header = [str(cell or "").strip() for cell in (baseline.get("header") or [])]
    if len(header) < len(fields):
        header.extend([_field_label(field) for field in fields[len(header) :]])
    row_ids = [str(item).strip() for item in (baseline.get("row_ids") or []) if str(item).strip()]
    if len(row_ids) < len(rows):
        row_ids.extend([f"sheet-row-{idx + 1}" for idx in range(len(row_ids), len(rows))])
    return fields, header[: len(fields)], rows, row_ids[: len(rows)], source
