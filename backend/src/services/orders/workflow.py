"""OCR result reconciliation and evidence candidate switching."""

from typing import Any, Optional
from copy import deepcopy
from loguru import logger
from datetime import datetime, timezone
from sqlalchemy import delete
from src.db import session_scope
from src.models.order import Order, OrderLine
from src.models.document import OrderDocument
from src.models.order_workflow_state import OrderWorkflowState  # noqa: F401
from src.models.ocr_job import OcrJob
from src.services import config_service
from src.services import ocr_patch_candidate_service as patch_candidate_service
from src.services import workflow_state_service, candidate_resolution_service, critical_decision_service
from src.services.ocr_job_service import (
    update_job,
    get_job as get_ocr_job,
    get_job_request_mode,
    merge_own_job_metrics_patch,
)
from src.services.order_serialization_service import serialize_order
from src.services.workflow_attempt_guard_service import (
    nonworkflow_execution_context,
    current_nonworkflow_execution,
    advance_nonworkflow_order_input,
    processing_start_pdf_receipt,
    processing_start_configured_input,
    processing_start_read_input,
    is_selected_pdf_failure,
    _json_snapshot,
)
from .current_sheet import (
    _build_best_available_semantic_draft_with_error,
    _current_sheet_revision_id,
    _draft_payload_has_hakodate_evidence_projection,
    _draft_record_is_authoritative_current_sheet,
    _persist_sheet_draft_with_base_evidence,
    flatten_current_sheet_payload,
    get_current_sheet_context,
)
from .drafts import _build_transient_draft_record, _dedupe_str_tokens, get_latest_sheet_draft
from .hakodate import (
    _classify_owned_evidence_payload,
    _hakodate_canonical_payload_from_manifest_item,
    _hakodate_owned_source,
    _payload_has_current_hakodate_canonical_pipeline,
    _payload_has_hakodate_evidence_records,
    _payload_has_hakodate_target_cells,
    _validate_hakodate_owned_artifacts,
)
from .hakodate_assignment import build_order_hakodate_projected_sheet
from .ingest import (
    _capture_nonworkflow_order_execution,
    _captured_order_document_selection,
    _record_current_order_version,
    _require_native_initial_lines_replaceable,
    _snapshot_order_lines,
)
from .menu_position import LegacyOcrEvidenceFallbackDisabledError
from .order_config import _resolve_preferred_template_ids
from .pipeline_payload import (
    _get_template_resolution,
    _load_pipeline_output_once,
    _output_is_pending,
)
from .primitives import _make_line_id, _normalize_received_at, _parse_iso_datetime_value
from .projection import (
    _build_materialization_lines_from_sheet_rows,
    _materialization_identity_rows,
    _materialization_quantity_cell_issues,
)
from .repository import (
    _resolve_active_ocr_evidence_run,
    _save_order_ocr_cache,
    get_ocr_evidence_run,
    get_order_by_id,
    persist_ocr_evidence_run,
)
from .revisions import _current_sheet_revision_id_from_payload, _sheet_digest
from .runtime import (
    _capture_synchronous_cache_write_input,
    _captured_reparse_read_input,
    _extract_reparse_request_kwargs_from_job,
    _ocr_result_transaction,
    _update_reparse_job_progress,
    _workflow_attempt_write_fence,
    _workflow_ocr_attempt_id,
    _workflow_ocr_job_id,
    _workflow_ocr_revision,
    is_own_pending_ocr_result,
)


def ensure_hakodate_evidence_draft_current(
    order_id: str,
    *,
    edited_by: str | None = None,
    synchronous_write_input: dict[str, Any] | None = None,
) -> tuple[Optional[dict], Optional[str]]:
    """Keep visible sheet surfaces on the Hakodate evidence projection when it exists."""
    if not isinstance(synchronous_write_input, dict):
        return None, "synchronous_input_missing"
    selected_evidence = synchronous_write_input["evidence"]
    selected_payload = selected_evidence.get("payload_json")
    if not (
        isinstance(selected_payload, dict)
        and _payload_has_current_hakodate_canonical_pipeline(selected_payload)
        and _payload_has_hakodate_target_cells(selected_payload)
        and _payload_has_hakodate_evidence_records(selected_payload, order_id=order_id)
    ):
        return None, "hakodate_ocr_evidence_missing"
    current_draft = synchronous_write_input.get("draft")
    same_selected_source = (
        isinstance(current_draft, dict)
        and bool(selected_evidence.get("id"))
        and current_draft.get("base_evidence_run_id") == selected_evidence["id"]
        and bool(selected_evidence.get("template_version_id"))
        and current_draft.get("template_version_id") == selected_evidence["template_version_id"]
    )
    if same_selected_source and (
        _draft_record_is_authoritative_current_sheet(current_draft)
        or _draft_payload_has_hakodate_evidence_projection(current_draft)
    ):
        return current_draft, None

    switched_draft, switch_error = switch_draft_to_latest_evidence(
        order_id,
        edited_by=edited_by or "auto-hakodate-evidence-current-draft",
        synchronous_write_input=synchronous_write_input,
        evidence_run_override=selected_evidence,
    )
    if isinstance(switched_draft, dict):
        return switched_draft, None
    if switch_error and switch_error not in {"order_not_found", "facility_missing", "facility_not_found", "template_unresolved"}:
        return None, switch_error

    projected_bundle, projected_error = build_order_hakodate_projected_sheet(
        order_id,
        strategy="hakodate",
        evidence_run_override=selected_evidence,
        synchronous_write_input=synchronous_write_input,
    )
    draft_payload = (
        projected_bundle.get("projected_sheet")
        if isinstance(projected_bundle, dict) and isinstance(projected_bundle.get("projected_sheet"), dict)
        else None
    )
    if isinstance(draft_payload, dict):
        persisted = _persist_sheet_draft_with_base_evidence(
            order_id=order_id,
            draft_sheet_json=draft_payload,
            draft_state="draft_blocked" if draft_payload.get("blockers") else "draft_ready",
            blockers=[str(item).strip() for item in (draft_payload.get("blockers") or []) if str(item).strip()],
            warnings=[str(item).strip() for item in (draft_payload.get("warnings") or []) if str(item).strip()],
            evidence_run_override=selected_evidence,
            synchronous_write_input=synchronous_write_input,
            edited_by=edited_by or "auto-hakodate-evidence-current-draft",
        )
        if isinstance(persisted, dict):
            return persisted, None
    if projected_error in {"order_not_found", "facility_missing", "facility_not_found", "template_unresolved"}:
        return None, projected_error
    return None, "hakodate_current_sheet_sync_failed"


def _candidate_preview_signature(
    order_id: str,
    payload: dict[str, Any] | None,
) -> dict[str, Any] | None:
    if not isinstance(payload, dict):
        return None
    flattened = flatten_current_sheet_payload(order_id, payload, include_meta=False)
    if not isinstance(flattened, dict):
        return None
    return {
        "sheet_digest": _sheet_digest(
            fields=flattened.get("fields"),
            header=flattened.get("header"),
            rows_payload=flattened.get("rows"),
            row_ids=flattened.get("row_ids"),
        ),
        "source": str(flattened.get("source") or "").strip() or None,
        "draft_state": str(flattened.get("draft_state") or "").strip() or None,
        "warnings": tuple(_dedupe_str_tokens(flattened.get("warnings") or [])),
        "blockers": tuple(_dedupe_str_tokens(flattened.get("blockers") or [])),
    }


def resolve_candidate_evidence_preview_contract(
    order_id: str,
    *,
    candidate_evidence_run: dict[str, Any] | None = None,
    candidate_evidence_run_id: str | None = None,
    current_sheet_context: dict[str, Any] | None = None,
    current_sheet_context_supplied: bool = False,
) -> dict[str, Any]:
    normalized_order_id = str(order_id or "").strip()
    resolved_candidate_evidence_run_id = (
        str(candidate_evidence_run_id or "").strip()
        or str((candidate_evidence_run or {}).get("id") or "").strip()
        or None
    )
    resolved_candidate_evidence_run = (
        candidate_evidence_run
        if isinstance(candidate_evidence_run, dict)
        else get_ocr_evidence_run(resolved_candidate_evidence_run_id or "")
    )
    result: dict[str, Any] = {
        "order_id": normalized_order_id,
        "candidate_evidence_run_id": resolved_candidate_evidence_run_id,
        "status": "candidate_not_found",
        "error": "candidate_not_found",
        "previewable": False,
        "has_material_diff": False,
        "preview_draft": None,
        "draft_payload": None,
    }
    if not normalized_order_id or not isinstance(resolved_candidate_evidence_run, dict):
        return result

    current_context = (
        current_sheet_context
        if current_sheet_context_supplied or isinstance(current_sheet_context, dict)
        else get_current_sheet_context(
            normalized_order_id,
            refresh_draft_from_semantic=True,
            upgrade_generic_from_sheet=True,
            backfill_from_revision=False,
        )
    )
    current_base_evidence_run_id = (
        str((current_context or {}).get("base_evidence_run_id") or "").strip() or None
    )
    if current_base_evidence_run_id and current_base_evidence_run_id == resolved_candidate_evidence_run_id:
        return {
            **result,
            "status": "already_current",
            "error": "already_current",
        }

    draft_payload, build_error = _build_best_available_semantic_draft_with_error(
        normalized_order_id,
        use_saved_draft=False,
        evidence_run_override=resolved_candidate_evidence_run,
    )
    if not isinstance(draft_payload, dict):
        return {
            **result,
            "status": "candidate_preview_blocked",
            "error": build_error or "candidate_preview_unavailable",
        }

    transient = _build_transient_draft_record(normalized_order_id, draft_payload)
    if not isinstance(transient, dict):
        return {
            **result,
            "status": "candidate_preview_blocked",
            "error": "candidate_preview_unavailable",
            "draft_payload": draft_payload,
        }

    current_signature = _candidate_preview_signature(normalized_order_id, current_context)
    candidate_signature = _candidate_preview_signature(normalized_order_id, transient)
    if current_signature is not None and current_signature == candidate_signature:
        return {
            **result,
            "status": "already_current",
            "error": "already_current",
            "draft_payload": draft_payload,
        }

    return {
        **result,
        "status": "previewable",
        "error": None,
        "previewable": True,
        "has_material_diff": True,
        "preview_draft": transient,
        "draft_payload": draft_payload,
    }


def candidate_sheet_state(
    order_id: str,
    *,
    candidate_evidence_run_id: str | None,
    current_sheet_context: dict[str, Any] | None = None,
    current_sheet_context_supplied: bool = False,
) -> dict[str, Any]:
    normalized_candidate_evidence_run_id = str(candidate_evidence_run_id or "").strip() or None
    current_context = (
        current_sheet_context
        if current_sheet_context_supplied or isinstance(current_sheet_context, dict)
        else get_current_sheet_context(
            order_id,
            refresh_draft_from_semantic=True,
            upgrade_generic_from_sheet=True,
            backfill_from_revision=False,
        )
    )
    current_sheet_revision_id = (
        _current_sheet_revision_id_from_payload(current_context)
        or (None if current_sheet_context_supplied else _current_sheet_revision_id(order_id=order_id))
    )
    current_payload = (
        flatten_current_sheet_payload(order_id, current_context, include_meta=False)
        if isinstance(current_context, dict)
        else None
    )
    current_base_evidence_run_id = (
        str((current_context or {}).get("base_evidence_run_id") or "").strip()
        or str((current_payload or {}).get("base_evidence_run_id") or "").strip()
        or None
    )
    result: dict[str, Any] = {
        "candidate_evidence_run_id": normalized_candidate_evidence_run_id,
        "current_sheet_revision_id": current_sheet_revision_id or None,
        "current_base_evidence_run_id": current_base_evidence_run_id,
        "candidate_preview_available": False,
        "candidate_preview_error": "candidate_not_found" if not normalized_candidate_evidence_run_id else None,
        "candidate_has_meaningful_diff": False,
        "candidate_preview_draft": None,
    }
    if not normalized_candidate_evidence_run_id:
        return result
    contract = resolve_candidate_evidence_preview_contract(
        order_id,
        candidate_evidence_run_id=normalized_candidate_evidence_run_id,
        current_sheet_context=current_context,
        current_sheet_context_supplied=True,
    )
    result["candidate_preview_available"] = bool(contract.get("previewable"))
    result["candidate_preview_error"] = str(contract.get("error") or "").strip() or None
    result["candidate_has_meaningful_diff"] = bool(contract.get("has_material_diff"))
    preview_draft = contract.get("preview_draft") if isinstance(contract.get("preview_draft"), dict) else None
    if isinstance(preview_draft, dict):
        draft_payload = (
            preview_draft.get("draft_sheet_json")
            if isinstance(preview_draft.get("draft_sheet_json"), dict)
            else None
        )
        preview_base_evidence_run_id = (
            str(preview_draft.get("base_evidence_run_id") or "").strip()
            or str((draft_payload or {}).get("base_evidence_run_id") or "").strip()
            or normalized_candidate_evidence_run_id
            or None
        )
        if preview_base_evidence_run_id:
            preview_draft["base_evidence_run_id"] = preview_base_evidence_run_id
            if isinstance(draft_payload, dict):
                draft_payload["base_evidence_run_id"] = preview_base_evidence_run_id
        preview_draft["current_sheet_revision_id"] = current_sheet_revision_id or None
    result["candidate_preview_draft"] = preview_draft
    return result


def _list_latest_completed_ocr_outputs(
    order_id: str,
    *,
    not_before: datetime | None = None,
    limit: int = 5,
) -> list[tuple[str, dict[str, Any]]]:
    raise LegacyOcrEvidenceFallbackDisabledError(
        "legacy OCR output discovery is disabled; use the owned output reference"
    )


def _complete_ocr_rerun_in_session(session, order_id, job_id, evidence, *, error, metrics_patch, failure_metrics_override=False):
    if is_selected_pdf_failure(error) and evidence is not None:
        raise ValueError("selected_pdf_failure_cannot_adopt_evidence")
    if not _workflow_attempt_write_fence(session, job_id, order_id, source_failure=error):
        raise ValueError("reparse_attempt_superseded")
    job = session.get(OcrJob, job_id)
    if job is None:
        raise ValueError("ocr_job_not_found")
    if (job.metrics or {}).get("rerun_terminal_receipt") is not None:
        raise ValueError("ocr_rerun_already_terminal")
    evidence_id = evidence.get("id") if isinstance(evidence, dict) else None
    if not error and not evidence_id:
        raise ValueError("reparse_evidence_missing")
    execution = current_nonworkflow_execution()
    attempt = _workflow_ocr_attempt_id.get()
    revision = _workflow_ocr_revision.get()
    if attempt is not None:
        from src.services import order_workflow_v2_service
        completed, completion_error = order_workflow_v2_service.mark_ocr_run_completed(
            order_id, job_id=job_id, evidence_run_id=evidence_id, error=error,
            workflow_attempt_id=attempt, expected_revision=revision, write_session=session,
        )
        if completed is None or completion_error in {
            order_workflow_v2_service.WORKFLOW_REVISION_REQUIRED,
            order_workflow_v2_service.WORKFLOW_REVISION_CONFLICT,
        }:
            raise ValueError(completion_error or "workflow_completion_failed")
        if job.status not in {"done", "failed"}:
            raise ValueError(completion_error or "workflow_completion_failed")
        error = job.error_message if job.status == "failed" else None
    else:
        if not isinstance(execution, dict) or execution.get("job_id") != job_id:
            raise ValueError("ocr_execution_input_required")
        job.status = "failed" if error else "done"
        job.error_message = error
    job.updated_at = datetime.utcnow()
    metrics_patch = {
        key: value for key, value in metrics_patch.items()
        if not key.startswith(("workflow_", "nonworkflow_")) and key != "rerun_terminal_receipt"
    }
    metrics_patch["ocr_finished_at"] = job.updated_at.isoformat()
    started = _parse_iso_datetime_value((job.metrics or {}).get("ocr_started_at"))
    if started is not None:
        if started.tzinfo is not None:
            started = started.astimezone(timezone.utc).replace(tzinfo=None)
        metrics_patch["ocr_elapsed_seconds"] = round((job.updated_at - started).total_seconds(), 3)
    receipt = {
        "job_id": job_id, "order_id": order_id,
        "execution_id": execution.get("execution_id") if execution is not None else None,
        "workflow_attempt_id": attempt, "workflow_revision": revision,
        "evidence_run_id": evidence_id, "status": job.status, "error": error,
    }
    from src.services.ocr_failure_diagnostics import RECOGNITION_REJECTIONS
    from src.services.ocr_row_recovery_service import failure_details
    geometry_review = failure_details(error or "") is not None
    review_failure = (error in RECOGNITION_REJECTIONS and evidence_id
                      and metrics_patch.get("recognition_review")
                      and metrics_patch.get("recovery_action") == "review_recognition_cells")
    if not error or not review_failure:
        metrics_patch = {**metrics_patch, "recognition_review": None,
                         "recovery_action": metrics_patch.get("recovery_action"),
                         "error_user_message": metrics_patch.get("error_user_message")}
    job.metrics = {
        **merge_own_job_metrics_patch(job.metrics, metrics_patch, own_outcome=True),
        "evidence_run_id": evidence_id, "adopted": False,
        "status": job.status, "error": error,
        "processing_stage": "rejected_review_saved" if review_failure and not failure_metrics_override else metrics_patch.get("processing_stage", "validation" if error else "evidence_ready"),
        "result_state": ("review_required" if (review_failure or geometry_review) and not failure_metrics_override else "hard_failed") if error else metrics_patch.get("result_state", "evidence_ready"),
        "rerun_terminal_receipt": deepcopy(receipt),
    }
    session.flush()
    return deepcopy(job.metrics["rerun_terminal_receipt"])


def _persist_ocr_rerun_completion(
    order_id, job_id, own_payload, *, error=None, metrics_patch=None,
    project_sheet=False, output_reference=None, source="ocr-rerun-reconcile",
    schema_version="v2_evidence_rerun", producer_version="ocr_pipeline_rerun_reconcile",
):
    if is_selected_pdf_failure(error):
        own_payload = None
    from src.services.canonical_ocr_artifact_service import completion_analysis
    with completion_analysis(), _ocr_result_transaction() as session:
        if not _workflow_attempt_write_fence(session, job_id, order_id, source_failure=error):
            raise ValueError("reparse_attempt_superseded")
        job = session.get(OcrJob, job_id)
        if job is None or job.status in {"done", "completed", "success"} or (job.metrics or {}).get("rerun_terminal_receipt"):
            raise ValueError("ocr_rerun_already_terminal")
        execution = current_nonworkflow_execution()
        if not error and execution is not None and execution.get("ingest_ocr_mode") == "hakodate":
            _require_native_initial_lines_replaceable(session, session.get(Order, order_id))
        evidence = None
        if isinstance(own_payload, dict):
            evidence = persist_ocr_evidence_run(
                order_id, own_payload, schema_version=schema_version,
                producer_version=producer_version,
                status="diagnostic_only" if error else str(own_payload.get("status") or "ready"),
                source=source, workflow_job_id=job_id, refresh_workflow=False,
                result_disposition="rejected" if error else "pipeline_result",
                write_session=session,
            )
            if not isinstance(evidence, dict) or not evidence.get("id"):
                raise ValueError("evidence_persist_failed")
        if not error:
            if evidence is None:
                raise ValueError("reparse_pipeline_result_missing")
            cache_result = _save_order_ocr_cache(
                order_id, {**own_payload, "_ocr_execution": deepcopy(evidence["payload_json"]["_ocr_execution"])},
                job_id=job_id, augment_hakodate_artifacts=False,
                persist_evidence=False, refresh_workflow=False, write_session=session,
            )
            if cache_result is None:
                raise ValueError("reparse_cache_persist_failed")
            execution = current_nonworkflow_execution()
            if execution is not None and execution.get("ingest_ocr_mode") == "hakodate":
                order = session.get(Order, order_id)
                bundle, projection_error = build_order_hakodate_projected_sheet(
                    order_id, evidence_run_override=evidence, allow_artifact_repair=False)
                sheet = (bundle or {}).get("projected_sheet")
                if projection_error or not isinstance(sheet, dict) or sheet.get("blockers"):
                    raise ValueError(projection_error or "native_ingest_projection_blocked")
                original = processing_start_read_input()
                configured = original["configured_input"]
                from src.services.projection_versions import publish_assignment
                publish_assignment(session, order_id, evidence["id"], configured["facility"], bundle.get("assignment"))
                quantity_review = _materialization_quantity_cell_issues(fields=sheet.get('fields'),
                    rows_payload=sheet.get('rows'), template=configured['facility']['fax_template'])
                from src.services.sheet_quantity_value_service import pending_cells
                quantity_review.extend({
                    'row_index': item['row_index'], 'column_index': item['col_index'],
                    'field': item['field'], 'issue_code': 'review_required', 'severity': 'warning',
                    'source': 'ocr_original', 'raw': item['raw_text'], 'value': item['raw_text'],
                } for item in pending_cells(sheet))
                if quantity_review:
                    # Recognition text belongs to the editor. Do not turn an
                    # unreadable quantity into a failed OCR or a guessed number.
                    _, identity_issues = _materialization_identity_rows(fields=sheet.get('fields'),
                        rows_payload=sheet.get('rows'), template=configured['facility']['fax_template'],
                        existing_week_code=original['order']['week_code'])
                    if identity_issues:
                        raise ValueError('sheet_identity_review_required')
                    metrics_patch = {**(metrics_patch or {}), 'quantity_cell_review': quantity_review}
                else:
                    lines = _build_materialization_lines_from_sheet_rows(
                        fields=sheet.get("fields"), rows_payload=sheet.get("rows"),
                        cell_confidence_rows=sheet.get("cell_confidence_rows"),
                        cell_score_rows=sheet.get("cell_score_rows"),
                        cell_provenance_rows=sheet.get("cell_provenance_rows"),
                        received_at=_normalize_received_at(original["order"]["received_at"]),
                        date_policy=configured["policy"],
                        template=configured["facility"]["fax_template"], existing_week_code=original["order"]["week_code"])
                    session.execute(delete(OrderLine).where(OrderLine.order_id == order_id))
                    for line in lines:
                        session.add(OrderLine(id=_make_line_id(), order_id=order_id,
                            **{key: line.get(key) for key in ("date", "daypart", "menu_name", "diet_type", "area_id", "bag_type", "quantity_original", "quantity_corrected", "change_note")}))
                    order.lines_updated_at = datetime.utcnow()
                    advance_nonworkflow_order_input(session, execution, order)
            if project_sheet:
                captured = _captured_reparse_read_input(order_id, write_session=session)
                if captured is None:
                    raise ValueError("reparse_start_input_missing")
                projected_bundle, projected_error = build_order_hakodate_projected_sheet(
                    order_id, strategy="hakodate", evidence_run_override=evidence,
                )
                sheet = projected_bundle.get("projected_sheet") if isinstance(projected_bundle, dict) else None
                if projected_error or not isinstance(sheet, dict):
                    raise ValueError(projected_error or "hakodate_projected_sheet_unavailable")
                blockers = [str(item).strip() for item in sheet.get("blockers", []) if str(item).strip()]
                current_draft = captured.get("draft")
                draft = _persist_sheet_draft_with_base_evidence(
                    order_id=order_id, draft_sheet_json=sheet,
                    draft_state="draft_blocked" if blockers else "draft_ready",
                    blockers=blockers, warnings=sheet.get("warnings"),
                    latest_patch_candidate_id=(current_draft or {}).get("latest_patch_candidate_id"),
                    edited_by="rerun-ocr-evidence-hakodate", evidence_run_override=evidence,
                    workflow_job_id=job_id, write_session=session,
                )
                if not isinstance(draft, dict) or draft.get("base_evidence_run_id") != evidence["id"]:
                    raise ValueError("own_draft_evidence_lineage_mismatch")
                metrics_patch = {
                    **(metrics_patch or {}), "projected_sheet_blockers": blockers,
                    "new_evidence_available": False,
                    "processing_stage": "draft_blocked" if blockers else "evidence_ready",
                    "result_state": "draft_blocked" if blockers else "evidence_ready",
                }
        if output_reference is not None:
            job.output_reference = output_reference
        if isinstance(own_payload, dict):
            job.template_id = own_payload.get("template_id")
        from src.services.ocr_failure_diagnostics import recognition_failure_details, RECOGNITION_REJECTIONS
        if error in RECOGNITION_REJECTIONS and evidence is not None and isinstance(own_payload, dict):
            metrics_patch = {**(metrics_patch or {}), **recognition_failure_details(own_payload, evidence_run_id=evidence["id"])}
        execution = current_nonworkflow_execution()
        native_hard_failure = False
        if execution is not None and execution.get("ingest_ocr_mode") == "hakodate" and error:
            review = (own_payload or {}).get("hakodate_recognition_review") if isinstance(own_payload, dict) else None
            if evidence is not None and isinstance(review, dict) and review.get("cells"):
                _validate_hakodate_owned_artifacts(own_payload,
                    _hakodate_owned_source(processing_start_configured_input(), processing_start_pdf_receipt()), allow_review=True)
            else:
                from src.services.ocr_row_recovery_service import failure_details
                geometry_review = failure_details(error)
                native_hard_failure = geometry_review is None
                metrics_patch = {**(metrics_patch or {}), **(geometry_review or {
                    "processing_stage": "native_ingest_failed", "result_state": "hard_failed"})}
        receipt = _complete_ocr_rerun_in_session(
            session, order_id, job_id, evidence, error=error,
            metrics_patch=metrics_patch or {},
            failure_metrics_override=native_hard_failure,
        )
        if execution is not None and execution.get("ingest_ocr_mode") == "hakodate":
            from src.services.order_workflow_v2_service import complete_native_ingest_context
            complete_native_ingest_context(session, order_id, job_id,
                evidence.get("id") if evidence is not None else None, error)
            order = session.get(Order, order_id)
            source = execution["orders"][order_id]["document"]
            document = session.get(OrderDocument, source["id"])
            if (order is None or document is None or order.current_document_id != document.id
                    or document.storage_uri != execution["selected_pdf_receipt"]["storage_uri"]):
                raise ValueError("native_ingest_document_changed")
            document.status = "error" if error else "success"
            document.error_message = error
            if not error:
                row = session.get(OrderWorkflowState, order_id)
                secondary = deepcopy(row.secondary_actions_json or {})
                meta = dict(secondary.get("workflow_v2") or {})
                meta["initial_lines_receipt"] = {"document_id": document.id,
                    "evidence_run_id": evidence["id"], "lines": _snapshot_order_lines(session, order_id),
                    "lines_updated_at": _json_snapshot(order.lines_updated_at)}
                secondary["workflow_v2"] = meta
                row.secondary_actions_json = secondary
            _record_current_order_version(session, order, document)
            advance_nonworkflow_order_input(session, execution, order)
        result = deepcopy(evidence) if evidence is not None else {}
        result["terminal_receipt"] = receipt
    return result, receipt["error"]


def _reconcile_finished_ocr_rerun(order_id: str) -> bool:
    execution = current_nonworkflow_execution()
    if execution is None or execution.get("order_id") != order_id:
        return False
    job_id = execution.get("job_id")
    job = get_ocr_job(job_id)
    if not isinstance(job, dict) or job.get("order_id") != order_id or get_job_request_mode(job) != "ocr_rerun":
        return False
    metrics = job.get("metrics") or {}
    if metrics.get("workflow_attempt_id") is not None:
        return False
    receipt = metrics.get("rerun_terminal_receipt")
    if isinstance(receipt, dict):
        with session_scope() as session:
            if not _workflow_attempt_write_fence(session, job_id, order_id):
                return False
            current_job = session.get(OcrJob, job_id)
            return (
                receipt.get("job_id") == job_id
                and receipt.get("execution_id") == execution.get("execution_id")
                and current_job is not None and current_job.status == receipt.get("status")
                and (current_job.metrics or {}).get("rerun_terminal_receipt") == receipt
            )
    if job.get("status") in {"done", "completed", "success"}:
        return False
    output_ref = job.get("output_reference")
    payload = _load_pipeline_output_once(output_ref)
    if isinstance(payload, dict) and _output_is_pending(payload):
        return False
    state = _classify_owned_evidence_payload(payload) if isinstance(payload, dict) else {}
    error = None if state.get("persistable") else str(state.get("error") or "reparse_pipeline_result_missing")
    result, _error = _persist_ocr_rerun_completion(
        order_id, job_id, payload, error=error, output_reference=output_ref,
        metrics_patch={"request_mode": "ocr_rerun", "new_evidence_available": not bool(error)},
    )
    receipt = result.get("terminal_receipt")
    return (
        isinstance(receipt, dict) and receipt.get("job_id") == job_id
        and receipt.get("order_id") == order_id
        and receipt.get("execution_id") == execution.get("execution_id")
        and receipt.get("evidence_run_id") == result.get("id")
        and receipt.get("status") in {"done", "failed"}
    )


def reconcile_ocr_rerun_state(order_id: str) -> bool:
    return _reconcile_finished_ocr_rerun(order_id)


def _pending_request_matches(metrics, receipt):
    try:
        return _extract_reparse_request_kwargs_from_job({"metrics": metrics}) == receipt.get("request_kwargs")
    except ValueError:
        return False


def _resolve_message_id_for_ocr_job(job_id: str, *, order_id: str | None = None) -> str | None:
    execution_input = current_nonworkflow_execution()
    if execution_input is None or execution_input.get("job_id") != job_id or execution_input.get("order_id") != order_id:
        return None
    captured_order = execution_input.get("orders", {}).get(order_id, {}).get("order")
    return str(captured_order.get("message_id") or "").strip() or None if isinstance(captured_order, dict) else None


def _finalize_async_first_pass_side_effects(
    *,
    job_id: str,
    order_id: str | None,
    message_id: str | None,
) -> None:
    original = current_nonworkflow_execution()
    strict_native = isinstance(original, dict) and original.get("ingest_ocr_mode") == "hakodate"
    normalized_message_id = str(message_id or "").strip()
    if normalized_message_id:
        try:
            from src.services import ingest_job_service
            execution = current_nonworkflow_execution()
            settled = ingest_job_service.settle_ingest_ocr_terminal(execution) if isinstance(execution, dict) and execution.get("job_id") == job_id and execution.get("order_id") == order_id and (execution.get("ingest_lease") or {}).get("id") == normalized_message_id else None
        except Exception as exc:  # noqa: BLE001
            if strict_native:
                raise
            logger.warning(
                "Ingest job completion sync failed after OCR reconcile",
                job_id=job_id,
                message_id=normalized_message_id,
                error=str(exc),
            )
            settled = None
        if strict_native and settled is None:
            raise ValueError("native_ingest_settlement_missing")
        try:
            from src.services.uploaded_pdf_service import mark_uploaded_pdf_completed_by_message_id_if_ready, schedule_uploaded_pdf_retry
            uploaded = settled["lease"].get("uploaded_lease") if settled is not None else None
            if uploaded is not None and settled["status"] == "done":
                completed = mark_uploaded_pdf_completed_by_message_id_if_ready(normalized_message_id, lease=uploaded, completion=settled)
                if strict_native and completed is None:
                    raise ValueError("native_ingest_upload_settlement_refused")
            elif uploaded is not None and settled["status"] == "failed":
                rejected = schedule_uploaded_pdf_retry(uploaded["id"], lease=uploaded, worker_instance=uploaded["lease_owner"],
                    error_code="ingest_failed", error_message=settled["error"], terminal=True)
                if strict_native and rejected is None:
                    raise ValueError("native_ingest_upload_settlement_refused")
        except Exception as exc:  # noqa: BLE001
            if strict_native:
                raise
            logger.warning(
                "Uploaded PDF completion sync failed after OCR reconcile",
                job_id=job_id,
                message_id=normalized_message_id,
                error=str(exc),
            )
    # Native completion publishes workflow-v2 atomically with its evidence.
    # The legacy projection can open another fenced session while holding the
    # ingest locks, waiting on its own transaction and blocking operator edits.
    if order_id and not strict_native:
        try:
            workflow_state_service.refresh_workflow_state(order_id)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Workflow state refresh failed after OCR job reconciliation", order_id=order_id, error=str(exc))


def finalize_first_pass_side_effects(
    *,
    job_id: str,
    order_id: str | None,
    message_id: str | None,
) -> None:
    _finalize_async_first_pass_side_effects(
        job_id=job_id,
        order_id=order_id,
        message_id=message_id,
    )


def rerun_ocr_evidence_only(
    order_id: str,
    *,
    job_id: str | None = None,
    project_sheet: bool = True,
    refresh_workflow: bool = True,
    selected_document_id: str | None = None,
) -> tuple[Optional[dict], Optional[str]]:
    execution_input = current_nonworkflow_execution()
    if _workflow_ocr_attempt_id.get() is None and execution_input is None:
        if not job_id:
            return None, "workflow_job_required"
        try:
            execution_input = _capture_nonworkflow_order_execution(job_id, order_id, selected_document_id)
        except ValueError as exc:
            return None, str(exc)
    with nonworkflow_execution_context(execution_input):
        result, error = _rerun_ocr_evidence_only_with_input(
            order_id, job_id=job_id, project_sheet=project_sheet,
            refresh_workflow=refresh_workflow, selected_document_id=selected_document_id,
        )
        if error is None and is_own_pending_ocr_result(
            result, order_id=order_id, job_id=job_id,
            workflow_attempt_id=_workflow_ocr_attempt_id.get(), workflow_revision=_workflow_ocr_revision.get(),
            execution_id=(execution_input or {}).get("execution_id"),
        ):
            return result, None
        if isinstance(result, dict) and isinstance(result.get("terminal_receipt"), dict):
            return result, error
        if error:
            return _persist_ocr_rerun_completion(order_id, job_id, None, error=error)
        raise ValueError("ocr_rerun_terminal_receipt_missing")


def _rerun_ocr_evidence_only_with_input(
    order_id: str, *, job_id: str | None, project_sheet: bool,
    refresh_workflow: bool, selected_document_id: str | None,
) -> tuple[Optional[dict], Optional[str]]:
    normalized_order_id = str(order_id or "").strip()
    if not normalized_order_id:
        return None, "order_not_found"
    ocr_job_id = str(job_id or "").strip()
    if not ocr_job_id:
        return None, "workflow_job_required"
    with session_scope() as session:
        order_row = session.get(Order, normalized_order_id)
        if not isinstance(order_row, Order):
            return None, "order_not_found"
        document_uri, selected_document_metadata = _captured_order_document_selection(
            session,
            order_row,
            selected_document_id,
        )
        if selected_document_metadata.get("error"):
            return None, str(selected_document_metadata["error"])
        order = serialize_order(order_row, allow_unresolved_menu_amount=True)
    if not isinstance(order, dict):
        return None, "order_not_found"
    facility_id = str(order.get("facility") or "").strip() or None
    if not facility_id:
        return None, "facility_missing"
    document_uri = str(document_uri or "").strip()
    if not document_uri:
        return None, "document_not_found"

    workflow_template_version_id = str(order.get("template_version_id") or "").strip() or None
    with session_scope() as session:
        if not _workflow_attempt_write_fence(session, ocr_job_id, normalized_order_id):
            return None, "workflow_attempt_superseded"
    if _workflow_ocr_attempt_id.get() is None:
        update_job(
            ocr_job_id,
            status="running",
            input_reference=document_uri,
            error_message=None,
            order_id=normalized_order_id,
            template_version_id=workflow_template_version_id,
        )

    try:
        from src.services.storage_service import load_selected_pdf_bytes

        pdf_bytes = load_selected_pdf_bytes(document_uri)
    except Exception as exc:  # noqa: BLE001
        if is_selected_pdf_failure(exc):
            return _persist_ocr_rerun_completion(
                normalized_order_id, ocr_job_id, None, error=str(exc),
                metrics_patch={"processing_stage": "document_load", "result_state": "hard_failed"},
            )
        _update_reparse_job_progress(
            ocr_job_id,
            status="failed",
            processing_stage="document_load",
            result_state="hard_failed",
            error_message=f"document_load_failed:{exc}",
            metrics_patch={
                "error": "document_load_failed",
                "request_mode": "ocr_rerun",
                "confirmed_lines_retained": bool(order.get("lines_updated_at")),
            },
        )
        return None, "document_load_failed"

    facility_config = None
    try:
        facility_config = config_service.get_authored_facility_config(facility_id)
    except ValueError as exc:
        return None, str(exc)
    preferred_template_id, preferred_template_ids = _resolve_preferred_template_ids(facility_config)
    base_metrics_patch = {
        "request_mode": "ocr_rerun",
        "confirmed_lines_retained": bool(order.get("lines_updated_at")),
        **selected_document_metadata,
    }
    pipeline_metrics_patch = {
        **base_metrics_patch,
        "order_id": normalized_order_id,
        "facility_id": facility_id,
        "preferred_template_id": preferred_template_id,
        "preferred_template_ids": preferred_template_ids,
    }
    _update_reparse_job_progress(
        ocr_job_id,
        status="running",
        processing_stage="ocr_pipeline",
        result_state="processing",
        error_message=None,
        metrics_patch=base_metrics_patch,
    )

    def _hakodate_rerun_failure_payload(exc: Exception) -> dict[str, Any]:
        from src.services.hakodate_fixed_quad_registration_service import QuadEstimationError
        from src.hakodate_best_method_runtime.render_best_method_overlay_all_facilities import HakodateRecognizerCheckpointError
        from src.services.ocr_row_recovery_service import failure_details

        from src.services.gemini_fax import FaxRowMismatch, TemplateReviewRequired
        if isinstance(exc, FaxRowMismatch):
            return {"error": str(exc), "processing_stage": "fax_review",
                    "error_user_message": exc.description + "注文画面で原本と施設・対象週を確認し、必要な修正後にOCRを再実行してください。"}
        if isinstance(exc, TemplateReviewRequired):
            return {"error": "fax_template_review_required", "processing_stage": "template_review",
                    "fax_pending_reading": exc.reading, "fax_template_proposal": exc.proposal, "gemini_usage": exc.proposal["usage"], "recovery_action": "review_facility_template",
                    "error_user_message": "FAXと施設マスタの列が異なります。注文画面で列の変更案を確認してください。"}
        raw_message = str(exc).strip()
        if raw_message.startswith("fax_"):
            return {"error": raw_message, "processing_stage": "fax_review",
                    "error_user_message": "FAXと登録内容の対応を確認できません。Step1で原本・施設・週・献立を確認し、OCRを再実行してください。"}
        if isinstance(exc, HakodateRecognizerCheckpointError):
            return {
                "error": "hakodate_recognizer_failed_after_checkpoint",
                "error_detail": str(exc.__cause__) if exc.__cause__ is not None else raw_message,
                "processing_stage": "recognition",
                "recognition_checkpoint": deepcopy(exc.checkpoint_reference),
                "recovery_action": "review_recognition_cells",
                "error_user_message": "文字認識で停止しました。保存したセル画像から確認・訂正できます。",
            }
        if isinstance(exc, QuadEstimationError):
            return {
                "error": "quad_estimation_failed",
                "error_detail": raw_message,
                "error_user_message": "FAXの表外枠4点が自動判定の許容範囲を超えました。Step1.5で推定4点と許容範囲を目視確認し、OKまたは手動4点補正を行ってからOCRを再実行してください。",
                "recovery_action": "review_or_edit_quad",
                "processing_stage": "quad_estimation",
            }
        geometry_failure = failure_details(raw_message)
        if geometry_failure is not None and geometry_failure["error"] != "quad_estimation_failed":
            return geometry_failure
        if "template_version" in raw_message or "template" in raw_message:
            return {
                "error": "template_resolution_failed",
                "error_detail": raw_message,
                "error_user_message": "施設テンプレートを解決できませんでした。Step1で施設テンプレートと施設区分列を確認してください。",
                "recovery_action": "review_facility_template",
                "processing_stage": "template_resolution",
            }
        return {
            "error": "hakodate_live_rerun_failed",
            "error_detail": raw_message,
            "error_user_message": "箱館方式のOCR処理中に失敗しました。詳細を確認し、PDF・施設・週次・テンプレート設定を確認してから再実行してください。",
            "recovery_action": "review_ocr_error",
            "processing_stage": "hakodate_live_pipeline",
        }

    try:
        output = _hakodate_canonical_payload_from_manifest_item(
            order_id=normalized_order_id, facility_id=facility_id,
            item={"source": "live_order_facility_source_workbook"},
            document_uri_override=document_uri,
            pdf_bytes_override=pdf_bytes,
        )
    except Exception as exc:
        failure = _hakodate_rerun_failure_payload(exc)
        return _persist_ocr_rerun_completion(
            order_id, ocr_job_id, None, error=str(failure["error"]),
            metrics_patch={**pipeline_metrics_patch, **failure},
            source="ocr-rerun-hakodate",
        )
    if not isinstance(output, dict):
        return _persist_ocr_rerun_completion(
            order_id, ocr_job_id, None, error="hakodate_live_rerun_invalid_output",
            metrics_patch=pipeline_metrics_patch, source="ocr-rerun-hakodate",
        )
    state = _classify_owned_evidence_payload(output)
    error = None if state.get("persistable") else str(state.get("error") or "evidence_unusable")
    runtime_metrics = output.get("metrics") if isinstance(output.get("metrics"), dict) else {}
    overlay = output.get("hakodate_overlay")
    output_reference = overlay.get("uri") if isinstance(overlay, dict) else None
    try:
        return _persist_ocr_rerun_completion(
            order_id, ocr_job_id, output, error=error, project_sheet=project_sheet and not error,
            output_reference=output_reference, source="ocr-rerun-hakodate",
            schema_version="v2_hakodate_evidence_rerun", producer_version="hakodate_best_method_pipeline",
            metrics_patch={
                **pipeline_metrics_patch, **runtime_metrics, "hakodate_live_pipeline": True,
                **({"error_detail": state.get("message")} if error else {}),
                "new_evidence_available": not project_sheet and not error,
            },
        )
    except Exception as exc:
        # The caller transaction has rolled back before this diagnostic decision.
        return _persist_ocr_rerun_completion(
            order_id, ocr_job_id, output, error=str(exc),
            source="ocr-rerun-hakodate", metrics_patch=pipeline_metrics_patch,
            schema_version="v2_hakodate_evidence_rerun", producer_version="hakodate_best_method_pipeline",
        )


def switch_draft_to_latest_evidence(
    order_id: str,
    *,
    edited_by: str | None = None,
    synchronous_write_input: dict[str, Any] | None = None,
    evidence_run_override: dict[str, Any] | None = None,
    workflow_job_id: str | None = None,
) -> tuple[Optional[dict], Optional[str]]:
    captured_job_id = workflow_job_id or _workflow_ocr_job_id.get()
    if not captured_job_id:
        if synchronous_write_input is None:
            synchronous_write_input = _capture_synchronous_cache_write_input(order_id)
        if not isinstance(synchronous_write_input, dict):
            return None, "synchronous_input_missing"
        if evidence_run_override is not None and evidence_run_override != synchronous_write_input["evidence"]:
            return None, "synchronous_evidence_conflict"
        latest_evidence = synchronous_write_input["evidence"]
        current_draft = synchronous_write_input.get("draft")
    else:
        latest_evidence = evidence_run_override
        current_draft = get_latest_sheet_draft(order_id, backfill_from_revision=False, upgrade_generic_from_sheet=False)
    if not isinstance(latest_evidence, dict):
        return None, "evidence_not_found"
    latest_evidence_id = str(latest_evidence.get("id") or "").strip() or None
    if not latest_evidence_id:
        return None, "evidence_not_found"
    current_base_evidence_id = (
        str((current_draft or {}).get("base_evidence_run_id") or "").strip() or None
        if isinstance(current_draft, dict)
        else None
    )
    if current_base_evidence_id == latest_evidence_id and _draft_payload_has_hakodate_evidence_projection(current_draft):
        return current_draft, "already_current"

    latest_payload = latest_evidence.get("payload_json") if isinstance(latest_evidence, dict) else None
    if (
        isinstance(latest_payload, dict)
        and _payload_has_hakodate_target_cells(latest_payload)
        and _payload_has_hakodate_evidence_records(latest_payload, order_id=order_id)
    ):
        projected_bundle, projected_error = build_order_hakodate_projected_sheet(
            order_id,
            strategy="hakodate",
            evidence_run_override=latest_evidence,
            synchronous_write_input=synchronous_write_input,
        )
        if projected_error:
            return None, projected_error
        draft_payload = (
            projected_bundle.get("projected_sheet")
            if isinstance(projected_bundle, dict) and isinstance(projected_bundle.get("projected_sheet"), dict)
            else None
        )
    else:
        draft_payload, draft_error = _build_best_available_semantic_draft_with_error(
            order_id,
            use_saved_draft=False,
            evidence_run_override=latest_evidence,
        )
        if draft_error:
            return None, draft_error
    if not isinstance(draft_payload, dict):
        return None, "switch_draft_unavailable"

    persisted = _persist_sheet_draft_with_base_evidence(
        order_id=order_id,
        draft_sheet_json=draft_payload,
        draft_state="draft_blocked" if draft_payload.get("blockers") else "draft_ready",
        blockers=[str(item).strip() for item in (draft_payload.get("blockers") or []) if str(item).strip()],
        warnings=[str(item).strip() for item in (draft_payload.get("warnings") or []) if str(item).strip()],
        evidence_run_override=latest_evidence,
        edited_by=edited_by or "switch-evidence",
        synchronous_write_input=synchronous_write_input,
        workflow_job_id=captured_job_id,
    )
    if not isinstance(persisted, dict):
        return None, "switch_draft_failed"
    return persisted, None


def acknowledge_current_candidate_evidence(
    order_id: str,
    *,
    selected_by: str | None = None,
) -> tuple[Optional[dict], Optional[str]]:
    workflow_state = get_order_workflow_state(order_id, refresh=False)
    candidate_evidence_run_id = (
        str((workflow_state or {}).get("candidate_evidence_run_id") or "").strip()
        if isinstance(workflow_state, dict)
        else ""
    )
    if not candidate_evidence_run_id:
        return None, "candidate_not_found"
    decision = critical_decision_service.acknowledge_candidate_evidence(
        order_id,
        candidate_evidence_run_id,
        selected_by=selected_by or "operator",
    )
    if not isinstance(decision, dict):
        return None, "candidate_ack_failed"
    refreshed = workflow_state_service.refresh_workflow_state(
        order_id,
        include_candidate_preview=False,
    )
    if not isinstance(refreshed, dict):
        return None, "workflow_refresh_failed"
    return refreshed, None


def _acknowledge_current_candidate_after_authoritative_action(
    order_id: str,
    *,
    selected_by: str,
) -> Optional[dict]:
    workflow_state = get_order_workflow_state(order_id, refresh=True)
    candidate_evidence_run_id = (
        str((workflow_state or {}).get("candidate_evidence_run_id") or "").strip()
        if isinstance(workflow_state, dict)
        else ""
    )
    active_evidence_run_id = (
        str((workflow_state or {}).get("active_evidence_run_id") or "").strip()
        if isinstance(workflow_state, dict)
        else ""
    )
    acknowledgement_evidence_run_id = candidate_evidence_run_id or active_evidence_run_id
    if acknowledgement_evidence_run_id:
        decision = critical_decision_service.acknowledge_candidate_evidence(
            order_id,
            acknowledgement_evidence_run_id,
            selected_by=selected_by,
        )
        if not isinstance(decision, dict):
            raise RuntimeError("candidate_ack_failed")
        workflow_state = get_order_workflow_state(order_id, refresh=True)
    return workflow_state if isinstance(workflow_state, dict) else None


def get_candidate_draft_preview(order_id: str) -> tuple[Optional[dict], Optional[str]]:
    workflow_state = workflow_state_service.project_workflow_state(
        order_id, include_candidate_preview=False,
    )
    candidate_evidence_run_id = (
        str((workflow_state or {}).get("candidate_evidence_run_id") or "").strip()
        if isinstance(workflow_state, dict)
        else ""
    )
    if not candidate_evidence_run_id:
        return None, "candidate_not_found"

    state = candidate_sheet_state(
        order_id,
        candidate_evidence_run_id=candidate_evidence_run_id,
    )
    preview_error = str(state.get("candidate_preview_error") or "").strip() or None
    preview_draft = state.get("candidate_preview_draft")
    if not isinstance(preview_draft, dict):
        return None, preview_error or "candidate_preview_unavailable"
    return preview_draft, None


def get_order_workflow_state(order_id: str, *, refresh: bool = False) -> Optional[dict]:
    if refresh:
        _reconcile_finished_ocr_rerun(order_id)
        return workflow_state_service.refresh_workflow_state(order_id)
    state = workflow_state_service.get_workflow_state(order_id)
    if state is not None:
        return state


def get_latest_patch_candidate(order_id: str) -> Optional[dict]:
    return patch_candidate_service.get_latest_patch_candidate(order_id)


def apply_patch_candidate_to_draft(
    order_id: str,
    *,
    candidate_id: str | None = None,
    applied_by: str | None = None,
) -> tuple[Optional[dict], Optional[str]]:
    result, error = patch_candidate_service.apply_patch_candidate_to_draft(
        order_id=order_id,
        patch_candidate_id=candidate_id,
        edited_by=applied_by,
    )
    if result is not None and error is None:
        try:
            workflow_state_service.refresh_workflow_state(order_id)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Workflow state refresh failed after patch candidate apply", order_id=order_id, error=str(exc))
    return result, error


def get_order_candidate_resolution(order_id: str) -> Optional[dict]:
    state = get_order_workflow_state(order_id, refresh=False)
    if isinstance(state, dict):
        resolution = state.get("candidate_resolution")
        if isinstance(resolution, dict):
            return resolution
    order = get_order_by_id(order_id, allow_unresolved_menu_amount=True)
    evidence = _resolve_active_ocr_evidence_run(order_id)
    payload = evidence.get("payload_json") if isinstance(evidence, dict) else None
    return candidate_resolution_service.resolve_order_candidates(
        order_id=order_id,
        facility_code=str((order or {}).get("facility") or "").strip() or None,
        week_code=str((order or {}).get("week_value") or (order or {}).get("week") or "").strip() or None,
        received_at=(order or {}).get("received_at"),
        evidence_payload=payload if isinstance(payload, dict) else None,
        current_sheet_context=get_current_sheet_context(order_id),
    )


def _candidate_resolution_confidence_score(confidence: str | None) -> float | None:
    normalized = str(confidence or "").strip().lower()
    if normalized == "high":
        return 0.95
    if normalized == "medium":
        return 0.75
    if normalized == "low":
        return 0.45
    return None


def _candidate_column_mapping_is_payload_usable(
    resolution: dict[str, Any] | None,
    resolved_mapping: str | None,
) -> bool:
    if not isinstance(resolution, dict):
        return False
    normalized_mapping = str(resolved_mapping or "").strip()
    if not normalized_mapping:
        return False
    if ":" in normalized_mapping:
        return True
    if str(resolution.get("decision_source") or "").strip() == "position_fallback":
        return True
    for key in ("mapped_quantity_fields", "expected_quantity_fields"):
        value = resolution.get(key)
        if isinstance(value, list) and value:
            return True
    if resolution.get("partial_quantity_mapping") is not None:
        return True
    return False


def _augment_payload_with_candidate_resolution(
    order_id: str,
    payload: dict[str, Any] | None,
) -> dict[str, Any] | None:
    if not isinstance(payload, dict):
        return payload
    candidate_resolution = get_order_candidate_resolution(order_id)
    resolutions = (
        candidate_resolution.get("resolutions")
        if isinstance(candidate_resolution, dict)
        else None
    )
    if not isinstance(resolutions, dict):
        return payload

    augmented = dict(payload)

    template_resolution = resolutions.get("template")
    if isinstance(template_resolution, dict):
        template_gate_state = candidate_resolution_service.get_resolution_gate_state(template_resolution)
        resolved_template_id = str(template_gate_state.get("resolved_value") or "").strip()
        existing_template_resolution = _get_template_resolution(augmented)
        existing_template_id = (
            str((existing_template_resolution or {}).get("resolved_template_id") or "").strip()
            if isinstance(existing_template_resolution, dict)
            else ""
        )
        if resolved_template_id and not existing_template_id:
            merged_template_resolution = dict(existing_template_resolution or {})
            merged_template_resolution["resolved_template_id"] = resolved_template_id
            merged_template_resolution.setdefault("matched_template_id", resolved_template_id)
            augmented["template_resolution"] = merged_template_resolution
            if resolved_template_id and not str(augmented.get("template_id") or "").strip():
                augmented["template_id"] = resolved_template_id

    column_mapping_resolution = resolutions.get("column_mapping")
    if isinstance(column_mapping_resolution, dict):
        mapping_gate_state = candidate_resolution_service.get_resolution_gate_state(column_mapping_resolution)
        resolved_mapping = str(mapping_gate_state.get("resolved_value") or "").strip()
        resolved_mapping_is_payload_usable = _candidate_column_mapping_is_payload_usable(
            column_mapping_resolution,
            resolved_mapping,
        )
        existing_mapping_resolution = augmented.get("column_mapping_resolution")
        existing_mapping_resolution = (
            existing_mapping_resolution if isinstance(existing_mapping_resolution, dict) else {}
        )
        existing_mapping_value = str(
            existing_mapping_resolution.get("resolved_value")
            or existing_mapping_resolution.get("resolved_column_mapping_id")
            or ""
        ).strip()
        decision_source = str(column_mapping_resolution.get("decision_source") or "").strip()
        should_merge_mapping_metadata = not existing_mapping_value and (
            (
                decision_source == "position_fallback"
                and mapping_gate_state.get("status") in {"resolved", "blocked", "choice_required"}
            )
            or (
                mapping_gate_state.get("status") == "resolved"
                and resolved_mapping_is_payload_usable
            )
        )
        if should_merge_mapping_metadata:
            merged_mapping_resolution = dict(existing_mapping_resolution)
            if resolved_mapping and resolved_mapping_is_payload_usable:
                merged_mapping_resolution["resolved_value"] = resolved_mapping
                merged_mapping_resolution["resolved_column_mapping_id"] = resolved_mapping
            merged_mapping_resolution["blocked"] = bool(mapping_gate_state.get("blocked"))
            merged_mapping_resolution["blocked_reasons"] = list(mapping_gate_state.get("blocked_reasons") or [])
            merged_mapping_resolution["requires_user_choice"] = bool(mapping_gate_state.get("requires_user_choice"))
            if decision_source:
                merged_mapping_resolution["decision_source"] = decision_source
            score = _candidate_resolution_confidence_score(column_mapping_resolution.get("confidence"))
            if score is not None and not isinstance(merged_mapping_resolution.get("confidence"), (int, float)):
                merged_mapping_resolution["confidence"] = score
            candidates = column_mapping_resolution.get("candidates")
            if isinstance(candidates, list) and candidates:
                merged_mapping_resolution["candidates"] = candidates
                augmented["column_mapping_candidates"] = candidates
            for key in (
                "partial_quantity_mapping",
                "mapped_quantity_fields",
                "expected_quantity_fields",
                "evidence_ref",
            ):
                value = column_mapping_resolution.get(key)
                if value not in (None, [], {}):
                    merged_mapping_resolution[key] = value
            augmented["column_mapping_resolution"] = merged_mapping_resolution

    return augmented


def list_order_critical_decisions(order_id: str, *, refresh_workflow: bool = False) -> list[dict[str, Any]]:
    if refresh_workflow:
        get_order_workflow_state(order_id, refresh=True)
    return [
        item
        for item in critical_decision_service.list_decisions(order_id)
        if not critical_decision_service.is_internal_decision_type(
            str(item.get("decision_type") or "").strip() if isinstance(item, dict) else "",
        )
    ]
